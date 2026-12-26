"""Persistent handoff from the Mini App to the bot's playlist import workers."""

import asyncio
import json
import logging
from hashlib import sha256
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

from backend import beta, beta_import, external_streams, database as db, vk_catalog, vk_releases
from backend.parser import (
    VkPlaylistUnavailable, YandexPlaylistTooLarge, YandexPlaylistUnavailable,
    is_vk_import_url, is_yandex_import_url, parse_vk_playlist, parse_yandex_import, vk_import_enabled, yandex_sync_url,
)


logger = logging.getLogger(__name__)
queue_snapshot = None
_start_loop = None
_start_lock = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS mini_playlist_imports (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    total INTEGER NOT NULL,
    duplicates INTEGER NOT NULL,
    unavailable INTEGER NOT NULL,
    preview TEXT,
    created REAL NOT NULL,
    started REAL,
    playlist_id INTEGER,
    destination_title TEXT,
    quota_date TEXT
);
CREATE INDEX IF NOT EXISTS mini_playlist_import_owner
    ON mini_playlist_imports(user_id, started DESC);
CREATE TABLE IF NOT EXISTS mini_playlist_import_items (
    batch_id TEXT NOT NULL REFERENCES mini_playlist_imports(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    metadata TEXT NOT NULL,
    state TEXT NOT NULL,
    track_id INTEGER,
    reserved INTEGER NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, position)
);
CREATE INDEX IF NOT EXISTS mini_playlist_import_dispatch
    ON mini_playlist_import_items(state, lease_until, batch_id);
CREATE INDEX IF NOT EXISTS mini_playlist_import_track ON mini_playlist_import_items(track_id);
CREATE TABLE IF NOT EXISTS imported_track_sources (
    source_id TEXT PRIMARY KEY,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    page_url TEXT NOT NULL,
    cover_url TEXT
);
CREATE INDEX IF NOT EXISTS imported_track_sources_track ON imported_track_sources(track_id);
CREATE TABLE IF NOT EXISTS imported_track_card_details (
    source_id TEXT PRIMARY KEY REFERENCES imported_track_sources(source_id) ON DELETE CASCADE,
    metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS playlist_import_activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    source TEXT NOT NULL,
    published INTEGER NOT NULL
);
"""


IMPORT_ACTIVITY_INSERT = """
    INSERT OR IGNORE INTO playlist_import_activity(event_key, title, artist, source, published)
    SELECT ?, title, artist, ?, ? FROM tracks WHERE id=? AND status='approved'
"""


def activity_values(source_id, track_id, batch_id, published):
    key = f"published:{track_id}" if published else f"existing:{batch_id}:{track_id}"
    source = beta_import.recording_provider(source_id)
    return key, source, published, track_id


async def record_activity(conn, source_id, track_id, batch_id, *, published=False):
    await conn.execute(IMPORT_ACTIVITY_INSERT, activity_values(source_id, track_id, batch_id, published))


async def recent_activity(*, before=None, after=None, limit=30):
    query = "SELECT id, title, artist, source, published FROM playlist_import_activity"
    if after is not None:
        query += " WHERE id > ? ORDER BY id ASC LIMIT ?"
        args = (after, limit)
    elif before is not None:
        query += " WHERE id < ? ORDER BY id DESC LIMIT ?"
        args = (before, limit)
    else:
        query += " ORDER BY id DESC LIMIT ?"
        args = (limit,)
    async with db.get_db() as conn, conn.execute(query, args) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


class ImportErrorMessage(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def saves_link_cards():
    return beta.enabled()


async def preview(user_id, url):
    async with db.get_db() as conn:
        active = await beta_import.active_for(conn, user_id)
    if active and not saves_link_cards():
        return {"id": active["id"], "started": True, "blocked": True}
    if is_vk_import_url(url):
        if not vk_import_enabled():
            raise ImportErrorMessage("Импорт из VK Музыки сейчас выключен.", 503)
        result = await beta_preview(user_id, url.strip(), vk=True)
    else:
        url = url.strip()
        if not (beta.enabled() and is_yandex_import_url(url)):
            try:
                url = yandex_sync_url(url)
            except ValueError as exc:
                raise ImportErrorMessage("Вставьте ссылку Яндекс Музыки или VK Музыки из меню «Поделиться».") from exc
        result = await beta_preview(user_id, url)
    if not beta.enabled() and not result.get("started"):
        remaining = (await db.check_download_limit(user_id))["remaining"]
        allowed = result["search"] if remaining is None else min(result["search"], remaining)
        result["limited"] = result["search"] - allowed
        result["search"] = allowed
    return result


async def beta_preview(user_id, url, *, vk=False):
    cache_key = "vk:" + sha256(url.encode()).hexdigest() if vk else url
    now = time()
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("""
            DELETE FROM beta_link_checks WHERE requested < ? AND lease_until <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM beta_import_destinations d JOIN beta_batches a ON a.id = d.batch_id
                  WHERE d.preview_id = beta_link_checks.batch_id AND a.state IN ('waiting','active','review')
              )
        """, (now - 3600, now))
        async with conn.execute("""
            SELECT check_row.batch_id, check_row.lease_until, b.title, b.total, b.duplicates,
                   b.unavailable, b.started, b.preview
            FROM beta_link_checks check_row LEFT JOIN mini_playlist_imports b ON b.id = check_row.batch_id
            WHERE check_row.user_id = ? AND check_row.url = ?
              AND (check_row.lease_until > ? OR (check_row.requested > ? AND b.id IS NOT NULL))
            ORDER BY check_row.requested DESC LIMIT 1
        """, (user_id, cache_key, now, now - 300)) as cursor:
            previous = await cursor.fetchone()
        if previous:
            if previous["lease_until"] > now:
                raise ImportErrorMessage("Эта ссылка уже проверяется. Попробуйте через несколько секунд.", 409)
            if previous["started"] is not None and not previous["preview"]:
                return {"id": previous["batch_id"], "started": True}
            entries = json.loads(previous["preview"])
            result = await beta_preview_result(conn, user_id, previous["batch_id"], previous["title"],
                                               previous["total"], entries, previous["duplicates"],
                                               previous["unavailable"])
            return await preview_likes_status(conn, result)
        current = await beta_import.one(conn, """
            SELECT l.batch_id FROM beta_link_checks l
            JOIN beta_import_destinations d ON d.preview_id = l.batch_id
            JOIN beta_batches a ON a.id = d.batch_id
            WHERE l.user_id = ? AND l.url = ? AND a.state IN ('waiting','active','review')
            ORDER BY l.requested DESC LIMIT 1
        """, (user_id, cache_key))
        if current:
            batch = await beta_import.one(conn, "SELECT * FROM mini_playlist_imports WHERE id = ?", (current[0],))
            entries = json.loads(batch["preview"])
            result = await beta_preview_result(conn, user_id, batch["id"], batch["title"], batch["total"],
                                               entries, batch["duplicates"], batch["unavailable"])
            return await preview_likes_status(conn, result)
        async with conn.execute("""
            SELECT SUM(user_id = ? AND requested > ?), SUM(lease_until > ?)
            FROM beta_link_checks WHERE (url LIKE 'vk:%') = ?
        """, (user_id, now - 60, now, vk)) as cursor:
            recent, active = await cursor.fetchone()
        if (recent or 0) >= 5 or (active or 0) >= 2:
            raise ImportErrorMessage("Слишком много проверок ссылок. Попробуйте чуть позже.", 429)
        await conn.execute("INSERT INTO beta_link_checks VALUES (?, ?, ?, ?, NULL)", (user_id, cache_key, now, now + 180))
        await conn.commit()
    # Keep the server-wide slot while the thread finishes, even if the HTTP caller disconnects.
    task = asyncio.create_task(complete_beta_preview(user_id, url, now, cache_key=cache_key, vk=vk))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(lambda result: result.exception() if not result.cancelled() else None)
        raise


async def complete_beta_preview(user_id, url, requested, *, cache_key, vk):
    batch_id = None
    try:
        async with db.get_db() as conn:
            active = await beta_import.active_for(conn, user_id)
        if active and not saves_link_cards():
            return {"id": active["id"], "started": True, "blocked": True}
        result = await fetch_preview(user_id, url, vk=vk) if vk else await fetch_preview(user_id, url)
        if not result.get("blocked"):
            batch_id = result["id"]
        return result
    finally:
        async with db.get_db() as conn:
            await conn.execute("""
                UPDATE beta_link_checks SET batch_id = ?, lease_until = 0
                WHERE user_id = ? AND url = ? AND requested = ?
            """, (batch_id, user_id, cache_key, requested))
            await conn.commit()


async def preview_likes_status(conn, preview):
    row = await beta_import.one(conn, """
        SELECT batch_id FROM beta_import_destinations WHERE preview_id = ? AND destination = 'playlist:None'
    """, (preview["id"],))
    if row:
        preview["likes_status_id"] = row[0]
    return preview


async def beta_preview_result(conn, user_id, batch_id, title, total, entries, duplicates, unavailable):
    if saves_link_cards():
        return dict(id=batch_id, title=title, total=total, ready=len(entries), search=0, limited=0,
                    duplicates=duplicates, unavailable=unavailable, metadata_only=True,
                    source=beta_import.recording_provider(entries[0]["source_id"]) if entries else "yandex")
    missing = [item for item in entries if not await beta_import.find_catalog_track(conn, item)]
    result = dict(id=batch_id, title=title, total=total, ready=len(entries) - len(missing), limited=0,
                  duplicates=duplicates, unavailable=unavailable,
                  source=beta_import.recording_provider(entries[0]["source_id"]) if entries else "yandex")
    selected = await beta_import.select_search_tracks(conn, user_id, missing)
    return dict(result, search=len(selected), limited=len(missing) - len(selected), beta_search=True,
                search_order="recent" if entries and all(item.get("added_at") for item in entries) else "source")


async def fetch_preview(user_id, url, *, vk=False):
    if vk:
        try:
            tracks, title, total = await asyncio.to_thread(parse_vk_playlist, url, include_total=True)
        except VkPlaylistUnavailable as exc:
            raise ImportErrorMessage(str(exc)) from None
        except (RuntimeError, ConnectionError) as exc:
            raise ImportErrorMessage(str(exc), 503) from None
        return await save_preview(user_id, tracks, title, total, vk=True)

    try:
        tracks, title, _, total = await asyncio.to_thread(
            parse_yandex_import, url, include_total=True, max_playlist_tracks=None if beta.enabled() else 500,
        )
    except YandexPlaylistTooLarge as exc:
        raise ImportErrorMessage("За одну проверку можно прочитать плейлист из 500 треков или меньше.") from exc
    except YandexPlaylistUnavailable as exc:
        raise ImportErrorMessage("Плейлист закрыт или недоступен. Разрешите доступ по ссылке и попробуйте снова.") from exc
    except Exception as exc:
        logger.warning("Yandex Mini App playlist preview failed", exc_info=True)
        raise ImportErrorMessage("Яндекс Музыка сейчас не отвечает. Попробуйте проверить ссылку позже.", 503) from exc
    return await save_preview(user_id, tracks, title, total)


async def save_preview(user_id, tracks, title, total, *, vk=False):
    if not tracks:
        message = "В плейлисте нет треков." if not total else "Не удалось прочитать треки. Проверьте доступ к плейлисту."
        raise ImportErrorMessage(message)

    by_id = {}
    for track in tracks:
        by_id.setdefault(track["source_id"], track)
    unique = list(by_id.values())
    if not all(track.get("added_at") for track in unique):
        for track in unique:
            track.pop("added_at", None)
    yandex_tracks = [track for track in unique if beta_import.recording_provider(track["source_id"]) == "yandex"]
    if yandex_tracks:
        await db.save_yandex_metadata(yandex_tracks, None)
    batch_id = uuid4().hex
    async with db.get_db() as conn:
        if vk:
            recordings = await vk_catalog.match_recordings(conn, unique)
            for track in unique:
                if recording_id := recordings.get(track["source_id"]):
                    track["catalog_recording_id"] = recording_id
        result = await beta_preview_result(conn, user_id, batch_id, title, total, unique,
                                           len(tracks) - len(unique), max(0, total - len(tracks)))
        await conn.execute("BEGIN IMMEDIATE")
        active = await beta_import.active_for(conn, user_id)
        if active and not saves_link_cards():
            return {"id": active["id"], "started": True, "blocked": True}
        now = time()
        await conn.execute("DELETE FROM mini_playlist_imports WHERE started IS NULL AND created < ?", (now - 3600,))
        await conn.execute("""
            INSERT INTO mini_playlist_imports(id, user_id, title, total, duplicates, unavailable, preview, created)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (batch_id, user_id, title, total, len(tracks) - len(unique), max(0, total - len(tracks)),
              json.dumps(unique), now))
        await conn.commit()

    return result


def _import_start_lock():
    global _start_loop, _start_lock
    loop = asyncio.get_running_loop()
    if _start_loop is not loop:
        _start_loop, _start_lock = loop, asyncio.Lock()
    return _start_lock


async def start(user_id, batch_id, playlist_id, new_title, *, report_existing=False):
    async with _import_start_lock(), db.get_db() as conn:
        # Serialize starts in this process before opening a SQLite worker thread.
        # The transaction still coordinates with the bot/API in other processes.
        await conn.execute("PRAGMA busy_timeout=30000")
        await conn.execute("BEGIN IMMEDIATE")
        active = await beta_import.active_for(conn, user_id)
        if active and not saves_link_cards():
            return (active["id"], True) if report_existing else active["id"]
        async with conn.execute("SELECT * FROM mini_playlist_imports WHERE id = ? AND user_id = ?",
                                (batch_id, user_id)) as cursor:
            batch = await cursor.fetchone()
        if not batch or (batch["started"] is None and batch["created"] < time() - 3600):
            raise ImportErrorMessage("Проверка устарела. Проверьте ссылку снова.", 404)
        preview_id = batch_id
        destination_key = f"new:{new_title}" if new_title else f"playlist:{playlist_id}"
        previous = await beta_import.one(conn, """
            SELECT batch_id FROM beta_import_destinations WHERE preview_id = ? AND destination = ?
        """, (preview_id, destination_key))
        if previous:
            return (previous["batch_id"], True) if report_existing else previous["batch_id"]
        if batch["started"] is not None:
            if not batch["preview"]:
                return (batch_id, True) if report_existing else batch_id
            if batch["created"] < time() - 3600:
                raise ImportErrorMessage("Проверка устарела. Проверьте ссылку снова.", 404)
            batch_id = uuid4().hex
            await conn.execute("""
                INSERT INTO mini_playlist_imports(id, user_id, title, total, duplicates, unavailable, preview, created)
                SELECT ?, user_id, title, total, duplicates, unavailable, preview, created
                FROM mini_playlist_imports WHERE id = ?
            """, (batch_id, preview_id))

        playlist_title = "Лайки"
        if playlist_id is not None:
            async with conn.execute("""
                SELECT title FROM user_playlists
                WHERE id = ? AND user_id = ? AND is_system = 0 AND original_playlist_id IS NULL
            """, (playlist_id, user_id)) as cursor:
                row = await cursor.fetchone()
            if not row:
                raise ImportErrorMessage("Плейлист недоступен. Выберите другое место сохранения.", 404)
            playlist_title = row["title"]

        tracks = json.loads(batch["preview"])
        if saves_link_cards():
            await stage_metadata_import(conn, batch_id, preview_id, destination_key, playlist_id,
                                        playlist_title, new_title, user_id, tracks)
            await conn.commit()
            return (batch_id, False) if report_existing else batch_id
        await vk_releases.register(conn, tracks)
        entries = [(track, await beta_import.find_catalog_track(conn, track)) for track in tracks]
        missing = [track for track, match in entries if match is None]
        selected = await beta_import.select_search_tracks(conn, user_id, missing)
        if new_title:
            playlist = await db.create_user_playlist(user_id, new_title, conn=conn)
            playlist_id, playlist_title = playlist["id"], playlist["title"]

        await conn.execute("""
            UPDATE mini_playlist_imports
            SET started = ?, playlist_id = ?, destination_title = ?, quota_date = ?, preview = ?
            WHERE id = ?
        """, (time(), playlist_id, playlist_title, None, json.dumps(tracks), batch_id))
        await conn.execute("INSERT INTO beta_import_destinations VALUES (?, ?, ?)",
                           (preview_id, destination_key, batch_id))
        if missing:
            await conn.execute("INSERT INTO beta_batches(id, user_id, state, size) VALUES (?, ?, ?, ?)",
                               (batch_id, user_id, "waiting" if selected else "done", len(selected)))
        destination = playlist_id if playlist_id is not None else "liked"
        liked_after = []
        existing_tracks = {}
        offset = 0
        if playlist_id is not None:
            async with conn.execute("""
                SELECT COALESCE(MAX(position) + 1, 0) FROM (
                    SELECT position FROM playlist_tracks WHERE playlist_id = ?
                    UNION ALL
                    SELECT i.position FROM mini_playlist_import_items i
                    JOIN mini_playlist_imports b ON b.id = i.batch_id
                    WHERE b.playlist_id = ? AND i.state NOT IN ('limited', 'closed')
                )
            """, (playlist_id, playlist_id)) as cursor:
                offset = (await cursor.fetchone())[0]
        for position, (track, match) in enumerate(entries, start=offset):
            track_id = None
            reserved = 0
            if match:
                track_id = match["id"]
                if beta_import.is_vk_recording(track["source_id"]):
                    await vk_catalog.bind(conn, track.get("catalog_recording_id"), track_id)
                    await vk_releases.link_track(conn, track["source_id"], track_id)
                elif beta_import.recording_provider(track["source_id"]) == "yandex":
                    await db._bind_import_recording(conn, track["source_id"], track_id)
                await db._apply_import_destination(conn, track_id, user_id, destination, position, liked_after)
                liked_after.append(track_id)
                state = "done"
                existing_tracks.setdefault(track_id, track["source_id"])
            else:
                state = "beta_wait" if track["source_id"] in selected else "limited"
            await conn.execute("""
                INSERT INTO mini_playlist_import_items
                    (batch_id, position, source_id, metadata, state, track_id, reserved)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (batch_id, position, track["source_id"], json.dumps(track), state, track_id, reserved))
        if existing_tracks:
            await conn.executemany(IMPORT_ACTIVITY_INSERT, (
                activity_values(source_id, track_id, batch_id, False)
                for track_id, source_id in existing_tracks.items()
            ))
        if selected:
            await beta_import.promote(conn, paused=beta.downloads_paused())
        await conn.commit()
        return (batch_id, False) if report_existing else batch_id


async def stage_metadata_import(conn, batch_id, preview_id, destination_key, playlist_id, playlist_title,
                                new_title, user_id, tracks):
    await vk_releases.register(conn, tracks)
    if new_title:
        playlist = await db.create_user_playlist(user_id, new_title, conn=conn)
        playlist_id, playlist_title = playlist["id"], playlist["title"]
    offset = 0
    if playlist_id is not None:
        offset = (await beta_import.one(conn, """
            SELECT COALESCE(MAX(position) + 1, 0) FROM (
                SELECT position FROM playlist_tracks WHERE playlist_id=?
                UNION ALL
                SELECT i.position FROM mini_playlist_import_items i
                JOIN mini_playlist_imports b ON b.id=i.batch_id WHERE b.playlist_id=?
            )
        """, (playlist_id, playlist_id)))[0]
    await conn.execute("""
        UPDATE mini_playlist_imports SET started=?, playlist_id=?, destination_title=? WHERE id=?
    """, (time(), playlist_id, playlist_title, batch_id))
    await conn.execute("INSERT INTO beta_import_destinations VALUES (?, ?, ?)",
                       (preview_id, destination_key, batch_id))
    await conn.executemany("""
        INSERT INTO mini_playlist_import_items(batch_id, position, source_id, metadata, state)
        VALUES (?, ?, ?, ?, 'metadata_wait')
    """, ((batch_id, position, track["source_id"], json.dumps(track))
          for position, track in enumerate(tracks, start=offset)))


async def import_card(conn, track, *, external=False):
    source_id = track["source_id"]
    provider = track["provider"] if external else beta_import.recording_provider(source_id)
    if external:
        page = track.get("url") or ""
        cover = track.get("recording_cover_url") or track.get("cover_url")
    elif provider == "vk":
        _, owner, audio = source_id.split(":")
        page = f"https://vk.com/audio{owner}_{audio}"
        cover = track.get("vk_cover_url")
    elif provider == "soundcloud":
        page = track.get("url") or f"https://soundcloud.com/{source_id.removeprefix('sc:')}"
        cover = track.get("cover_url")
    else:
        page = f"https://music.yandex.ru/track/{source_id}"
        cover = (track.get("recording") or [None] * 5)[4]
    existing = await beta_import.one(conn, """
        SELECT t.id FROM imported_track_sources s JOIN tracks t ON t.id=s.track_id
        WHERE s.source_id=? AND t.status='approved'
    """, (source_id,))
    if existing is None and (not external or provider == "yandex"):
        existing = await beta_import.find_catalog_track(conn, track)
    if existing:
        track_id = existing["id"]
    else:
        cursor = await conn.execute("""
            INSERT INTO tracks(title, artist, duration, original_duration, source, source_url, status,
                               import_source, artist_norm, title_norm)
            VALUES (?, ?, ?, ?, ?, ?, 'approved', 'link_metadata', ?, ?)
        """, (track["title"], track["artist"], track["duration"], track["duration"], provider, page,
              db.norm_key(db.normalize_artist(track["artist"])), db.norm_key(track["title"])))
        track_id = cursor.lastrowid
    await conn.execute("""
        INSERT INTO imported_track_sources VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET track_id=excluded.track_id,
            page_url=excluded.page_url, cover_url=COALESCE(excluded.cover_url, cover_url)
    """, (source_id, track_id, provider, page, cover))
    if provider == "vk" and not external:
        await vk_releases.link_track(conn, source_id, track_id)
    if external:
        metadata = {key: track[key] for key in
                    ("isrc", "artists", "release", "recording_cover_url", "yandex_track_id") if track.get(key)}
        await conn.execute("""
            INSERT INTO imported_track_card_details VALUES (?, ?)
            ON CONFLICT(source_id) DO UPDATE SET metadata=json_patch(metadata, excluded.metadata)
        """, (source_id, json.dumps(metadata)))
    return track_id


async def save_external_card(track):
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        track_id = await import_card(conn, track, external=True)
        await conn.commit()
        return track_id


async def saved_card_ids(source_ids):
    if not source_ids:
        return {}
    async with db.get_db(read_only=True) as conn:
        rows = await beta_import.rows(conn, """
            SELECT s.source_id, s.track_id FROM imported_track_sources s
            JOIN tracks t ON t.id=s.track_id AND t.status='approved'
            WHERE s.source_id IN (SELECT value FROM json_each(?))
        """, (json.dumps(list(source_ids)),))
    return {row["source_id"]: row["track_id"] for row in rows}


async def card_sources(track_ids):
    async with db.get_db(read_only=True) as conn:
        rows = await beta_import.rows(conn, """
            SELECT s.track_id, s.provider, s.source_id, s.page_url AS url, s.cover_url,
                   t.duration, t.file_path, d.metadata
            FROM imported_track_sources s JOIN tracks t ON t.id=s.track_id
            LEFT JOIN imported_track_card_details d ON d.source_id=s.source_id
            WHERE s.track_id IN (SELECT value FROM json_each(?))
            ORDER BY s.source_id
        """, (json.dumps(track_ids),))
    sources = {}
    for row in rows:
        source = dict(row)
        metadata = source.pop("metadata")
        source["url"] = source["url"] or None
        sources[row["track_id"]] = {**source, **json.loads(metadata or "{}")}
    return sources


async def process_metadata_portion(*, owner_telegram_id=None):
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        batch = await beta_import.one(conn, """
            SELECT b.id, b.user_id, b.playlist_id
            FROM mini_playlist_imports b
            WHERE EXISTS (SELECT 1 FROM mini_playlist_import_items i
                          WHERE i.batch_id=b.id AND i.state='metadata_wait')
              AND (? IS NULL OR b.user_id IN (SELECT id FROM users WHERE telegram_id=?))
            ORDER BY b.started, b.id LIMIT 1
        """, (owner_telegram_id, owner_telegram_id))
        if batch is None:
            return False
        batch_id, user_id, playlist_id = batch
        items = await beta_import.rows(conn, """
            SELECT position, metadata FROM mini_playlist_import_items
            WHERE batch_id=? AND state='metadata_wait' ORDER BY position LIMIT ?
        """, (batch_id, beta_import.PORTION))
        destinations = await beta_import.one(conn, """
            SELECT 1 FROM user_playlists WHERE id=? AND user_id=? AND is_system=0
        """, (playlist_id, user_id)) if playlist_id is not None else True
        if not destinations:
            await conn.execute("""
                UPDATE mini_playlist_import_items SET state='closed' WHERE batch_id=? AND state='metadata_wait'
            """, (batch_id,))
            await conn.commit()
            return True
        liked_after = []
        if playlist_id is None:
            liked_after = [row[0] for row in await beta_import.rows(conn, """
                SELECT DISTINCT i.track_id FROM mini_playlist_import_items i
                JOIN likes l ON l.track_id=i.track_id AND l.user_id=?
                WHERE i.batch_id=? AND i.state='metadata_done' ORDER BY l.position DESC
                LIMIT 1
            """, (user_id, batch_id))]
        for position, metadata in items:
            track = json.loads(metadata)
            track_id = await import_card(conn, track)
            destination = playlist_id if playlist_id is not None else "liked"
            await db._apply_import_destination(conn, track_id, user_id, destination, position, liked_after)
            liked_after.append(track_id)
            await conn.execute("""
                UPDATE mini_playlist_import_items SET state='metadata_done', track_id=?
                WHERE batch_id=? AND position=?
            """, (track_id, batch_id, position))
            await record_activity(conn, track["source_id"], track_id, batch_id)
        await conn.commit()
        return True


async def metadata_worker(*, owner_telegram_id=None):
    while True:
        try:
            if await process_metadata_portion(owner_telegram_id=owner_telegram_id):
                await asyncio.sleep(0)
                continue
        except Exception:
            logger.exception("Could not save an import portion")
        await asyncio.sleep(2)


async def statuses(user_id, batch_id=None, *, limit=-1):
    async with db.get_db() as conn:
        async with conn.execute("""
            SELECT id, title, total, duplicates, unavailable, started, playlist_id, destination_title,
                EXISTS (SELECT 1 FROM mini_playlist_import_items i WHERE i.batch_id=b.id
                        AND i.state IN ('metadata_wait', 'metadata_done')) AS metadata_only,
                (playlist_id IS NULL OR EXISTS (
                    SELECT 1 FROM user_playlists p WHERE p.id = b.playlist_id AND p.user_id = b.user_id
                )) AS destination_exists
            FROM mini_playlist_imports b
            WHERE user_id = ? AND started IS NOT NULL AND (? IS NULL OR id = ?)
              AND NOT EXISTS (SELECT 1 FROM yandex_trends_batches c WHERE c.batch_id = b.id)
            ORDER BY started DESC, id DESC LIMIT ?
        """, (user_id, batch_id, batch_id, limit)) as cursor:
            batches = [dict(row) for row in await cursor.fetchall()]
        for batch in batches:
            state = await beta_import.one(conn, "SELECT state FROM beta_batches WHERE id = ?", (batch["id"],))
            if state:
                batch["search_state"] = state[0]
            elif beta.search_enabled():
                active = await beta_import.active_for(conn, user_id)
                if active:
                    batch["active_batch_id"] = active[0]
            counts = dict(ready=0, queued=0, moderation=0, waiting=0, limited=0, failed=0)
            async with conn.execute("""
                SELECT i.state, t.id, t.title, t.artist, t.duration, t.status, t.file_path, w.reason,
                    EXISTS (SELECT 1 FROM external_track_sources WHERE track_id=t.id) AS external_source,
                    j.state AS job_state, j.retry_at, j.lease_until,
                    EXISTS (SELECT 1 FROM likes l WHERE l.user_id = ? AND l.track_id = t.id) AS liked,
                    EXISTS (SELECT 1 FROM playlist_tracks p WHERE p.playlist_id = ? AND p.track_id = t.id) AS in_playlist
                FROM mini_playlist_import_items i
                LEFT JOIN yandex_recordings y ON y.source_id = i.source_id
                LEFT JOIN tracks linked ON linked.id = i.track_id
                LEFT JOIN tracks t ON t.id = CASE WHEN linked.status = 'approved' THEN linked.id
                    ELSE COALESCE(y.track_id, linked.id) END
                LEFT JOIN yandex_import_wait w ON w.track_id = t.id
                LEFT JOIN beta_recording_jobs j ON j.source_id = i.source_id
                WHERE i.batch_id = ?
            """, (user_id, batch["playlist_id"], batch["id"])) as cursor:
                for row in await cursor.fetchall():
                    member = row["liked"] if batch["playlist_id"] is None else row["in_playlist"]
                    if row["state"] == "metadata_wait":
                        counts["queued"] += 1
                    elif row["state"] == "metadata_done" and member and row["status"] == "approved":
                        counts["ready"] += 1
                        if batch["total"] == 1:
                            batch["ready_track"] = {key: row[key] for key in ("id", "title", "artist", "duration")}
                    elif row["state"] == "limited":
                        counts["limited"] += 1
                    elif row["state"] == "closed":
                        counts["closed"] = counts.get("closed", 0) + 1
                    elif row["state"] in {"beta_wait", "beta_reserved", "beta_review", "beta_cancelled"}:
                        if row["state"] == "beta_wait":
                            key = "moderation" if row["job_state"] == "review" else "admission"
                        elif row["state"] == "beta_review":
                            key = "moderation"
                        elif row["state"] == "beta_cancelled":
                            key = "cancelled"
                        elif row["job_state"] == "working" and row["lease_until"] > time():
                            key = "working"
                        else:
                            key = "waiting" if row["retry_at"] > time() else "queued"
                        counts[key] = counts.get(key, 0) + 1
                    elif member and row["status"] == "approved" and (
                        row["file_path"] and Path(row["file_path"]).is_file()
                        or row["external_source"] and external_streams.enabled()
                    ):
                        counts["ready"] += 1
                        if batch["total"] == 1:
                            batch["ready_track"] = {key: row[key] for key in ("id", "title", "artist", "duration")}
                    elif row["state"] == "queued":
                        counts["queued"] += 1
                    elif row["status"] == "pending" and row["reason"]:
                        counts["waiting"] += 1
                    elif row["status"] == "pending" and row["file_path"] and Path(row["file_path"]).is_file():
                        counts["moderation"] += 1
                    else:
                        counts["failed"] += 1
            batch.update(counts=counts, can_open=bool(counts["ready"]) and bool(batch["destination_exists"]))
            batch["in_progress"] = batch.get("search_state") in {"waiting", "active"} or any(
                counts.get(key, 0) for key in ("admission", "queued", "working", "waiting")
            )
            if batch.get("search_state") == "waiting":
                batch["active_limit"] = beta_import.settings()["active"]
                batch["paused"] = beta.downloads_paused()
    return batches


async def current(user_id):
    async with db.get_db() as conn:
        active = await beta_import.one(conn, """
            SELECT b.id FROM mini_playlist_imports b WHERE b.user_id=? AND EXISTS (
                SELECT 1 FROM mini_playlist_import_items i WHERE i.batch_id=b.id AND i.state='metadata_wait'
            ) ORDER BY b.started DESC, b.id DESC LIMIT 1
        """, (user_id,))
        if active is None:
            active = await beta_import.active_for(conn, user_id)
    batches = await statuses(user_id, active["id"] if active else None, limit=1)
    return batches[0] if batches else None


async def pending_items():
    async with db.get_db() as conn, conn.execute("""
        SELECT i.batch_id, i.position, i.metadata, b.user_id, b.playlist_id, b.destination_title, b.quota_date,
               EXISTS (SELECT 1 FROM yandex_trends_batches c WHERE c.batch_id = b.id) AS trends_import
        FROM mini_playlist_import_items i JOIN mini_playlist_imports b ON b.id = i.batch_id
        WHERE i.state = 'queued' AND i.lease_until <= ?
          AND (NOT ? OR EXISTS (SELECT 1 FROM yandex_trends_batches c WHERE c.batch_id = b.id))
        ORDER BY b.started, i.batch_id, i.position
    """, (time(), beta.enabled())) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def queue_counts(*, detailed=False):
    global queue_snapshot
    now = monotonic()
    if queue_snapshot and queue_snapshot[0] == db.DB_PATH and now - queue_snapshot[1] < 5:
        counts = queue_snapshot[2]
        return counts if detailed else {key: counts[key] for key in ("waiting", "working")}
    timestamp = time()
    async with db.get_db() as conn, conn.execute("""
        SELECT status, COUNT(*) FROM (
            SELECT MAX(CASE
                WHEN i.state = 'beta_wait' THEN 0
                WHEN j.state = 'working' AND j.lease_until > ? THEN 3
                WHEN j.state = 'queued' AND j.retry_at > ? THEN 1
                ELSE 2 END) AS status
            FROM mini_playlist_import_items i LEFT JOIN beta_recording_jobs j ON j.source_id = i.source_id
            WHERE i.state IN ('beta_wait','beta_reserved')
            GROUP BY i.source_id
        )
        GROUP BY status
    """, (timestamp, timestamp)) as cursor:
        grouped = dict(await cursor.fetchall())
    counts = {key: grouped.get(index, 0) for index, key in enumerate(("admission", "deferred", "queued", "working"))}
    counts["waiting"] = counts["admission"] + counts["deferred"] + counts["queued"]
    queue_snapshot = (db.DB_PATH, now, counts)
    return counts if detailed else {key: counts[key] for key in ("waiting", "working")}


async def claim_item(key):
    now = time()
    async with db.get_db() as conn:
        async with conn.execute("""
            UPDATE mini_playlist_import_items SET lease_until = ?
            WHERE batch_id = ? AND position = ? AND state = 'queued' AND lease_until <= ?
            RETURNING reserved
        """, (now + 720, *key, now)) as cursor:
            row = await cursor.fetchone()
        await conn.commit()
        return row["reserved"] if row is not None else None


async def refund_item(key, user_id, quota_date):
    async with db.get_db() as conn:
        async with conn.execute("""
            UPDATE mini_playlist_import_items SET reserved = 0
            WHERE batch_id = ? AND position = ? AND reserved = 1 RETURNING reserved
        """, key) as cursor:
            refund = await cursor.fetchone()
        if refund:
            await db._refund_downloads(conn, user_id, 1, quota_date)
        await conn.commit()


async def release_item(key):
    async with db.get_db() as conn:
        await conn.execute("""
            UPDATE mini_playlist_import_items SET lease_until = 0
            WHERE batch_id = ? AND position = ? AND state = 'queued'
        """, key)
        await conn.commit()


async def finish_item(key):
    async with db.get_db() as conn:
        await conn.execute("""
            UPDATE mini_playlist_import_items SET state = 'done', reserved = 0, lease_until = 0
            WHERE batch_id = ? AND position = ?
        """, key)
        await conn.commit()



def read_item_metadata(row):
    return json.loads(row["metadata"])


async def vk_artwork_metadata(track_id):
    async with db.get_db() as conn:
        row = await beta_import.one(conn, """
            SELECT metadata FROM mini_playlist_import_items
            WHERE track_id = ? AND state = 'done' AND source_id LIKE 'vk:%'
              AND json_type(metadata, '$.vk_cover_url') IS NOT NULL
            ORDER BY json_extract(metadata, '$.vk_cover_url') IS NULL, rowid DESC
            LIMIT 1
        """, (track_id,))
    return json.loads(row["metadata"]) if row else None
