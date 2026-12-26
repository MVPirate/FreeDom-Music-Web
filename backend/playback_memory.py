"""Durable recording sources. Media URLs never enter this store."""

import hashlib
import json
import os
import re
from sqlite3 import OperationalError
import unicodedata
from time import time
from urllib.parse import urlsplit

from backend import database as db, external_catalog as catalog, external_streams as streams
from backend import playback_diagnostics as diag
from backend.playback_duration import durations_match, recording_duration_ms
from backend import playback_source_policy

SCHEMA = """
CREATE TABLE IF NOT EXISTS playback_memory_sources (
    recording_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    provider TEXT NOT NULL,
    source_id TEXT NOT NULL,
    page_url TEXT NOT NULL,
    format TEXT NOT NULL,
    duration INTEGER NOT NULL,
    recording_title TEXT NOT NULL,
    checked_at INTEGER NOT NULL,
    last_played_at INTEGER NOT NULL,
    plays INTEGER NOT NULL DEFAULT 1,
    errors INTEGER NOT NULL DEFAULT 0,
    last_probe_ms INTEGER,
    last_probe_status TEXT,
    last_status TEXT NOT NULL DEFAULT 'playing',
    last_attempt TEXT NOT NULL,
    PRIMARY KEY (recording_id, revision, provider, source_id, format)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS playback_memory_receipts (
    attempt TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    played INTEGER NOT NULL,
    stable INTEGER NOT NULL,
    failed INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_playback_memory_receipts_expiry
    ON playback_memory_receipts(expires_at);
CREATE TABLE IF NOT EXISTS playback_memory_candidates (
    recording_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    provider TEXT NOT NULL,
    source_id TEXT NOT NULL,
    page_url TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    last_checked INTEGER,
    last_status TEXT NOT NULL DEFAULT 'candidate',
    PRIMARY KEY (recording_id, revision, provider, page_url)
) WITHOUT ROWID;
"""


async def source_counts():
    if not enabled():
        return None
    async with db.get_db() as conn:
        try:
            async with conn.execute(
                "SELECT COUNT(DISTINCT recording_id), COUNT(*) FILTER (WHERE plays > 0) "
                "FROM playback_memory_sources"
            ) as cursor:
                recordings, confirmed = await cursor.fetchone()
        except OperationalError as error:
            if "no such table" not in str(error):
                raise
            return None
    return {"recordings": recordings, "confirmed_sources": confirmed}


async def repair_probe_status(conn):
    """Repair legacy statuses only where a surviving receipt proves success."""
    await conn.execute("""
        UPDATE playback_memory_sources AS source
        SET last_status=(SELECT CASE receipt.stable WHEN 1 THEN 'stable' ELSE 'playing' END
                         FROM playback_memory_receipts AS receipt WHERE receipt.attempt=source.last_attempt)
        WHERE source.plays>0 AND source.last_status NOT IN ('stable', 'playing')
          AND EXISTS (SELECT 1 FROM playback_memory_receipts AS receipt
                      WHERE receipt.attempt=source.last_attempt AND receipt.played=1 AND receipt.failed=0)
    """)


async def migrate(conn):
    """Upgrade an existing playback memory table before serving requests."""
    await conn.execute("BEGIN IMMEDIATE")
    async with conn.execute("PRAGMA table_info(playback_memory_sources)") as cursor:
        if not any(row["name"] == "last_probe_status" for row in await cursor.fetchall()):
            await conn.execute("ALTER TABLE playback_memory_sources ADD COLUMN last_probe_status TEXT")
    await repair_probe_status(conn)
    await conn.commit()


def enabled():
    return os.getenv("BETA_PLAYBACK_MEMORY", "1") == "1"


def identity(track):
    """Only existing catalog bindings or a provider's own identifier establish identity."""
    provider = track["provider"]
    yandex_id = catalog.yandex_track_id(track) if provider != "library" else None
    source_id = str(track.get("source_id") or "")
    if provider == "hitmo":
        match = re.fullmatch(r"(?:hitmo:/song/)?([0-9]+)", source_id)
        if match:
            source_id = str(int(match[1]))
    if provider == "soundcloud" and streams.soundcloud_track_page(track.get("url") or ""):
        # Search cards use sc:permalink; legacy local cards only carry the final slug.
        source_id = "sc:" + urlsplit(track["url"]).path.strip("/").lower()
    authority = ("yandex", yandex_id) if yandex_id else (provider, source_id)
    if not authority[1]:
        return None

    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()

    def normalize(value):
        return " ".join(unicodedata.normalize("NFC", value).casefold().split())

    version = (normalize(track["artist"]), normalize(track["title"]), track["duration"],
               "" if yandex_id else (track.get("isrc") or "").upper())
    return digest(authority), digest(version)


def candidate_page(provider, card):
    # A public, metadata-matched page is only a candidate, never proof of a full stream.
    from backend.external_playback import suggestion_page

    if provider not in {"soundcloud", "hitmo"}:
        return None
    try:
        page_provider, page = suggestion_page(card.get("url") or "")
    except (AttributeError, ValueError):
        return None
    if provider != page_provider:
        return None
    source_id = str(card.get("source_id") or "")
    if provider == "hitmo":
        source_id = page.rsplit("/", 1)[-1]
        if not re.fullmatch(r"[\w-]{1,250}", source_id):
            return None
    elif not re.fullmatch(r"[0-9]+", source_id):
        source_id = page  # SoundCloud search often only supplies the canonical permalink.
    if playback_source_policy.excluded(provider, source_id, page):
        return None
    return provider, source_id, page


async def retry_candidate(track, providers):
    if not enabled() or not providers or (key := identity(track)) is None:
        return None
    try:
        async with db.get_db(read_only=True) as conn, conn.execute(
            '''SELECT c.provider, c.source_id, c.page_url
               FROM playback_memory_candidates c
               WHERE c.recording_id=? AND c.revision=?
                 AND c.provider IN (SELECT value FROM json_each(?))
                 AND (c.last_checked IS NULL OR c.last_checked < unixepoch()-21600)
                 AND NOT EXISTS (SELECT 1 FROM playback_memory_sources s
                   WHERE s.recording_id=c.recording_id AND s.revision=c.revision
                     AND s.provider=c.provider AND s.page_url=c.page_url)
               ORDER BY c.last_checked IS NOT NULL, c.last_seen DESC, c.page_url
               LIMIT 8''', (*key, json.dumps(providers))
        ) as cursor:
            for row in await cursor.fetchall():
                if not playback_source_policy.excluded(row["provider"], row["source_id"], row["page_url"]):
                    return row
    except OperationalError:
        diag.mark("playback_memory", "storage_unavailable")
    return None


async def remember_candidates(track, discovered, checked):
    if not enabled() or (key := identity(track)) is None or not (discovered or checked):
        return
    try:
        async with db.get_db() as conn:
            await conn.executemany('''
                INSERT INTO playback_memory_candidates
                    (recording_id, revision, provider, source_id, page_url, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, unixepoch(), unixepoch())
                ON CONFLICT DO UPDATE SET last_seen=unixepoch()
            ''', [(*key, provider, source_id, page) for provider, source_id, page in discovered
                  if not playback_source_policy.excluded(provider, source_id, page)])
            if checked:
                provider, page, outcome = checked
                await conn.execute('''
                    UPDATE playback_memory_candidates SET last_checked=unixepoch(), last_status=?
                    WHERE recording_id=? AND revision=? AND provider=? AND page_url=?''',
                    (outcome, *key, provider, page))
            await conn.commit()
    except OperationalError:
        diag.mark("playback_memory", "storage_unavailable")


async def known(track):
    key = identity(track)
    if key is None:
        return []
    return (await known_many((key,))).get(key, [])


async def known_many(keys):
    """Fetch sources for a batch of memory identities without looking up streams."""
    keys = list(dict.fromkeys(keys))
    if not enabled() or not keys:
        return {}
    found = {}
    try:
        with diag.measure("playback_memory_db"):
            async with db.get_db(read_only=True) as conn, conn.execute("""
                SELECT s.* FROM json_each(?) AS id
                JOIN playback_memory_sources s ON s.recording_id=json_extract(id.value, '$[0]')
                                               AND s.revision=json_extract(id.value, '$[1]')
                ORDER BY CASE WHEN plays > 0 AND last_status IN ('stable', 'playing')
                                      AND last_probe_status IS NULL THEN 0
                              WHEN plays > 0 THEN 1 ELSE 2 END,
                         last_probe_ms IS NULL, last_probe_ms, plays DESC, last_played_at DESC,
                         provider, source_id, format
            """, (json.dumps(keys),)) as cursor:
                for row in await cursor.fetchall():
                    if playback_source_policy.excluded(row["provider"], row["source_id"], row["page_url"]):
                        continue
                    found.setdefault((row["recording_id"], row["revision"]), []).append(row)
    except OperationalError:
        diag.mark("playback_memory", "storage_unavailable")
    return found


async def failed_probes(track, observations):
    key = identity(track)
    if not observations or key is None:
        return
    try:
        async with db.get_db() as conn:
            await conn.executemany("""
                UPDATE playback_memory_sources
                SET errors=errors+1,
                    last_status=CASE WHEN plays=0 THEN ? ELSE last_status END,
                    last_probe_status=?,
                    checked_at=max(checked_at, unixepoch())
                WHERE recording_id=? AND revision=? AND provider=? AND source_id=?
                  AND page_url=? AND last_attempt=? AND format=? AND last_status=?
            """, [(status, status, *key, row["provider"], row["source_id"], row["page_url"],
                    row["last_attempt"], row["format"], row["last_status"]) for row, status in observations])
            await conn.commit()
    except OperationalError:
        diag.mark("playback_memory", "storage_unavailable")
        return
    diag.mark("playback_memory", "source_temporarily_unavailable")


async def remember_verified(track, source, *, conn=None):
    """Persist an exact server-verified public source without claiming a play."""
    from backend import external_playback as playback

    if not enabled() or (key := identity(track)) is None:
        return False
    provider, source_id = source["provider"], str(source["source_id"])
    page, media_format, duration = source["page_url"], source["format"], source["duration"]
    if (media_format not in {"mp3", "hls"} or media_format == "hls" and provider != "soundcloud"
            or not durations_match(recording_duration_ms(track), recording_duration_ms(source))
            or playback_source_policy.excluded(provider, source_id, page)):
        return False
    if provider == "yandex":
        if source_id != playback._playable_yandex_id(track) or page != f"https://music.yandex.ru/track/{source_id}":
            return False
    else:
        try:
            page_provider, page = playback.suggestion_page(page)
        except (AttributeError, ValueError):
            return False
        if provider != page_provider:
            return False
        if provider == "hitmo":
            if source_id != page.rsplit("/", 1)[-1]:
                return False
        elif source_id != page and not re.fullmatch(r"[0-9]+", source_id):
            return False
    async def write(conn):
        async with conn.execute("SELECT * FROM external_playback WHERE id=?",
                                (playback.recording_key(track),)) as cursor:
            choice = playback._moderator_choice(await cursor.fetchone())
        if choice and (provider, source_id, page) != choice[:3]:
            return False
        async with conn.execute("""
            INSERT INTO playback_memory_sources
                (recording_id, revision, provider, source_id, page_url, format, duration, recording_title,
                 checked_at, last_played_at, plays, last_status, last_attempt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'verified', '')
            ON CONFLICT DO UPDATE SET checked_at=excluded.checked_at, page_url=excluded.page_url,
                duration=excluded.duration, last_status='verified', last_probe_status=NULL
            WHERE plays=0 AND checked_at<=excluded.checked_at
        """, (*key, provider, source_id, page, media_format, duration, track["title"],
              int(source.get("checked_at", time())))) as cursor:
            changed = cursor.rowcount > 0
        return changed

    if conn is not None:
        return await write(conn)
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        changed = await write(conn)
        await conn.commit()
        return changed


async def confirm(attempt, event, current_moderation):
    """Called only with a server-issued, user-bound receipt and a fixed event name."""
    if playback_source_policy.excluded(*attempt["source"]):
        return False
    attempt_id = attempt["attempt"]
    key = (*attempt["identity"], *attempt["source"][:2], attempt["format"])
    played = event in ("playing", "stable")
    stable = event == "stable"
    failed = not played
    new_source = False
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        now = int(time())
        if attempt["expires"] < now:
            return False
        async with conn.execute("SELECT * FROM external_playback WHERE id=?", (attempt["id"],)) as cursor:
            if attempt["moderation"] != current_moderation(await cursor.fetchone()):
                return False
        async with conn.execute("SELECT * FROM playback_memory_receipts WHERE attempt=?", (attempt_id,)) as cursor:
            prior = await cursor.fetchone()
        if prior and not prior["failed"] and prior["played"] and played:
            # Repair a status previously overwritten by a speculative probe for this receipt.
            await conn.execute("""
                UPDATE playback_memory_sources SET last_status=?
                WHERE recording_id=? AND revision=? AND provider=? AND source_id=? AND format=?
                  AND last_attempt=? AND last_status NOT IN ('playing', 'stable')
            """, ("stable" if prior["stable"] else "playing", *key, attempt_id))
        if prior and (prior["failed"] or event == "playing" and prior["played"] or stable and prior["stable"]):
            await conn.commit()
            return False
        await conn.execute("""
            INSERT INTO playback_memory_receipts VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(attempt) DO UPDATE SET played=max(played, excluded.played),
                stable=max(stable, excluded.stable), failed=max(failed, excluded.failed)
        """, (attempt_id, attempt["expires"], played, stable, failed))
        if played and not (prior and prior["played"]):
            async with conn.execute("""
                INSERT INTO playback_memory_sources
                    (recording_id, revision, provider, source_id, format, page_url, duration,
                     recording_title, checked_at, last_played_at, last_probe_ms, last_status, last_attempt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO UPDATE SET plays=plays+1, last_played_at=max(last_played_at, excluded.last_played_at)
                RETURNING plays
            """, (*key, attempt["source"][2], attempt["duration"], attempt["title"], attempt["checked"], now,
                  attempt["probe_ms"], event, attempt_id)) as cursor:
                new_source = (await cursor.fetchone())[0] == 1
        await conn.execute("""
            UPDATE playback_memory_sources
            SET errors=errors+?,
                last_status=CASE WHEN last_attempt<=? THEN ? ELSE last_status END,
                page_url=CASE WHEN last_attempt<=? AND ? THEN ? ELSE page_url END,
                duration=CASE WHEN last_attempt<=? AND ? THEN ? ELSE duration END,
                checked_at=CASE WHEN last_attempt<=? AND ? THEN ? ELSE checked_at END,
                last_probe_ms=CASE WHEN last_attempt<=? AND ? THEN ? ELSE last_probe_ms END,
                last_probe_status=CASE WHEN last_attempt<=? AND ? THEN NULL ELSE last_probe_status END,
                last_attempt=max(last_attempt, ?)
            WHERE recording_id=? AND revision=? AND provider=? AND source_id=? AND format=?
        """, (failed, attempt_id, event, attempt_id, played, attempt["source"][2],
              attempt_id, played, attempt["duration"], attempt_id, played, attempt["checked"],
              attempt_id, played, attempt["probe_ms"], attempt_id, played, attempt_id, *key))
        await conn.execute("""
            DELETE FROM playback_memory_receipts WHERE attempt IN (
                SELECT attempt FROM playback_memory_receipts WHERE expires_at < ?
                ORDER BY expires_at LIMIT 32
            )
        """, (now,))
        await conn.commit()
    diag.mark("playback_memory_report", "confirmed" if played else event)
    if new_source:
        diag.mark("playback_memory_report", "source_saved")
    return True
