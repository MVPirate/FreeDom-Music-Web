"""Verify sources from an administrator-supplied public album."""

import asyncio
import json
import re
from threading import Event
from time import monotonic
from urllib.parse import urlsplit

from backend import database as db, external_catalog as catalog, external_playback as playback
from backend import external_streams, hitmo_parser, playback_source_policy
from backend import playback_admission, playback_diagnostics as diag, playback_memory as memory
from backend.playback_duration import durations_match, recording_duration_ms


PAGE = re.compile(r"https://soundcloud\.com/[\w-]+/sets/[\w-]+/?", re.ASCII)
MAX_TRACKS = 100
MAX_HTML_BYTES = 2 * 1024 * 1024
job = {}
task = None


def source_page(value):
    page = value.strip().rstrip("/")
    if PAGE.fullmatch(page):
        return "soundcloud", page
    try:
        url = urlsplit(page)
    except ValueError:
        return None
    origin = f"{url.scheme}://{url.netloc}"
    if (origin in {*hitmo_parser.HITMO_ALBUM_MIRRORS, hitmo_parser.HITMO_CANONICAL, *hitmo_parser.HITMO_HOSTS}
            and url.scheme == "https" and not url.query and not url.fragment
            and re.fullmatch(r"/album/[a-zA-Z0-9_-]+", url.path)):
        return "hitmo", page
    return None


def hitmo_listing(page):
    url = urlsplit(page)
    if source_page(page) != ("hitmo", page) or playback_source_policy.hitmo_disabled():
        return []
    checkpoint = diag.selection_checkpoint.get()
    with hitmo_parser.playback_session() as session, session.get(
        page, headers=hitmo_parser.HEADERS, timeout=(3, 5), allow_redirects=False, stream=True,
    ) as response:
        if response.status_code != 200:
            return []
        html = bytearray()
        for chunk in response.iter_content(chunk_size=16384):
            if checkpoint:
                checkpoint()
            html.extend(chunk)
            if len(html) > MAX_HTML_BYTES:
                return []
    return [item for item in catalog._hitmo_rows(html.decode("utf-8", errors="replace"), page)
            if external_streams.hitmo_track_page(item["url"])
            and urlsplit(item["url"]).netloc == url.netloc]


async def save_status(status):
    async with db.get_db() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS soundcloud_album_links (
                album_id TEXT PRIMARY KEY, status TEXT NOT NULL
            )
        """)
        await conn.execute("""
            INSERT INTO soundcloud_album_links VALUES (?, ?)
            ON CONFLICT(album_id) DO UPDATE SET status=excluded.status
        """, (status["album_id"], json.dumps(status)))
        await conn.commit()


async def saved_status(album_id):
    async with db.get_db(read_only=True) as conn:
        async with conn.execute("""
            SELECT 1 FROM sqlite_master WHERE type='table' AND name='soundcloud_album_links'
        """) as cursor:
            if not await cursor.fetchone():
                return {"state": "idle"}
        async with conn.execute("SELECT status FROM soundcloud_album_links WHERE album_id=?", (album_id,)) as cursor:
            row = await cursor.fetchone()
    return json.loads(row[0]) if row else {"state": "idle"}


async def wait_for_background(provider="soundcloud"):
    deadline = monotonic() + 120
    while not playback_admission.allow_background(kind="parser", provider=provider):
        if monotonic() >= deadline:
            raise TimeoutError
        await asyncio.sleep(2)


async def match_album(album_id, page, status):
    try:
        provider = status.get("provider", "soundcloud")
        previous = await saved_status(album_id)
        if previous.get("verified_set"):
            status["verified_set"] = previous["verified_set"]
        album = await catalog.album(album_id)
        tracks = [entry["external"] for entry in album["tracks"]]
        if not tracks or len(tracks) > MAX_TRACKS:
            status.update(state="failed", reason="album_size")
            return
        status["total"] = len(tracks)
        await wait_for_background(provider)
        deadline = monotonic() + 15

        def checkpoint():
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            return remaining

        token = diag.selection_checkpoint.set(checkpoint)
        try:
            listing = hitmo_listing if provider == "hitmo" else catalog.soundcloud_listing
            candidates = await asyncio.to_thread(listing, page)
        finally:
            diag.selection_checkpoint.reset(token)
        if provider == "hitmo" and not 0 < len(candidates) <= MAX_TRACKS:
            status.update(state="failed", reason="source_album")
            return
        used = set()
        token = playback.client_native_hls.set(True)
        try:
            order = {}
            for track in tracks:
                await wait_for_background(provider)
                matches = {item["url"] for item in candidates if item.get("url") not in used
                           and playback._identity_mismatch(track, item) is None
                           and durations_match(recording_duration_ms(track), recording_duration_ms(item))}
                saved = False
                if len(matches) == 1:
                    candidate = next(iter(matches))
                    if sum(playback._identity_mismatch(t, item) is None for t in tracks
                           for item in candidates if item["url"] == candidate) != 1:
                        status["unmatched"] += 1
                        continue
                    order[key(track["title"])] = next(i for i,t in enumerate(candidates) if t["url"] == candidate)
                    saved = any(row["provider"] == provider and row["page_url"] == candidate and row["plays"] > 0
                                for row in await memory.known(track))
                    if saved:
                        used.add(candidate)
                        status["matched"] += 1
                        continue
                    result, _, _ = await asyncio.to_thread(
                        playback._probe_provider, track, provider, candidate,
                        Event(), monotonic() + (20 if provider == "hitmo" else 7),
                        prepare=True, direct_only=True,
                    )
                    if result:
                        source_id, source_page, _, _, *hls = result
                        saved = await memory.remember_verified(track, {
                            "provider": provider, "source_id": source_id, "page_url": source_page,
                            "format": "hls" if hls else "mp3", "duration": track["duration"],
                            "duration_ms": recording_duration_ms(track),
                        })
                        if saved:
                            used.add(candidate)
                status["matched" if saved else "unmatched"] += 1
            if provider == "soundcloud" and used and len(candidates) <= MAX_TRACKS:
                await verify_extras(status, tracks, candidates, order, used)
        finally:
            playback.client_native_hls.reset(token)
        status["state"] = "done"
    except Exception:
        status.update(state="failed", reason="provider_or_background")
    finally:
        try:
            await save_status(status)
        except Exception:
            status.update(state="failed", reason="status_storage")

def key(title):
    return re.sub(r"[^\w]+", "", re.sub(r"\s*\(explicit\)$", "", title.casefold()))


async def verify_extras(status, tracks, candidates, order, used):
    previous = status.get("verified_set", {})
    extras = dict(previous.get("extras", {}))
    for i, item in enumerate(candidates):
        if item["url"] in used or key(item["title"]) in order:
            continue
        name = key(item["title"])
        status["total"] += 1
        status["unmatched"] += 1
        if (not name or not item.get("duration") or not item.get("credited_artist")
                or item.get("uploader_url") != status["page"].split("/sets/")[0]
                or not any(key(t["artist"]) == key(item["artist"]) for t in tracks)
                or sum(key(t["title"]) == name for t in candidates) != 1
                or any(key(t["title"]) == name or playback._identity_mismatch(t, item) is None for t in tracks)):
            continue
        await wait_for_background()
        result, _, _ = await asyncio.to_thread(
            playback._probe_provider, item, "soundcloud", item["url"], Event(), monotonic()+8,
            prepare=True, direct_only=True)
        if not result:
            continue
        sid, url, _, _, *hls = result
        sid = str(sid)
        if not sid.isdecimal() or url != item["url"]:
            continue
        track = {**item, "source_id": "sc:" + sid}
        if any(row["page_url"] == url and str(row["source_id"]) == sid and row["plays"] > 0
               for row in await memory.known(track)) or await memory.remember_verified(track, dict(provider="soundcloud", source_id=sid,
                page_url=url, format="hls" if hls else "mp3", duration=item["duration"],
                duration_ms=recording_duration_ms(item))):
            extras[sid] = track
            order[name] = i
            status["matched"] += 1
            status["unmatched"] -= 1
    status["verified_set"] = dict(extras=extras, order=order, base=len(tracks))


async def supplement(album_id, rows, artist, user=None, sign=None):
    snapshot = (await saved_status(album_id)).get("verified_set", {})
    if not snapshot:
        return rows
    result = list(rows)
    order = snapshot["order"]
    names = [key(r["title"]) for r in rows]
    for sid, track in snapshot["extras"].items():
        name = key(track["title"])
        if name in names or playback.policy.excluded("soundcloud", sid, track["url"]):
            continue
        recording = dict(track, release=dict(id=album_id, artist=artist, source="yandex"))
        if sign:
            recording, = await sign([recording], user)
        result.append(dict(disc=1, title=track["title"], artist=track["artist"],
                           duration_ms=track["duration_ms"], track=None, external=recording))
        names.append(name)
    if len({r["disc"] for r in result}) > 1:
        return rows
    slots = [i for i,n in enumerate(names) if n in order and names.count(n)==1]
    ordered = sorted((result[i] for i in slots), key=lambda r: order[key(r["title"])])
    for i, row in zip(slots, ordered):
        result[i] = row
    return [dict(row, position=i) for i,row in enumerate(result, 1)]


async def counts(albums):
    if not albums:
        return albums
    async with db.get_db(read_only=True) as conn:
        async with conn.execute("SELECT 1 FROM sqlite_master WHERE name='soundcloud_album_links'") as cur:
            if not await cur.fetchone():
                return albums
        ids = [str(a["album_id"]) for a in albums]
        async with conn.execute("SELECT album_id,status FROM soundcloud_album_links WHERE album_id IN (" +
                                ",".join("?" for _ in ids) + ")", ids) as cur:
            sets = {i: json.loads(s).get("verified_set", {}) for i,s in await cur.fetchall()}
    result = []
    for album in albums:
        info = sets.get(str(album["album_id"]))
        if info and album.get("track_count") == info["base"]:
            titles = {key(t["title"]) for sid,t in info["extras"].items()
                      if not playback.policy.excluded("soundcloud", sid, t["url"])}
            album = dict(album, track_count=info["base"] + len(titles))
        result.append(album)
    return result
