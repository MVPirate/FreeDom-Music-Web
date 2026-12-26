"""Published snapshot of the Yandex Music chart selected in the Mini App."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from uuid import uuid4
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.database import get_db
from backend.parser import (
    _ordered_yandex_objects, get_yandex_client, parse_yandex_import, yandex_sync_url,
)

logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS yandex_trends_download (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    requested INTEGER NOT NULL DEFAULT 0,
    batch_id TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS yandex_trends_batches (
    batch_id TEXT PRIMARY KEY REFERENCES mini_playlist_imports(id) ON DELETE CASCADE
);
"""
try:
    TIMEZONE = ZoneInfo("Asia/Yekaterinburg")
except ZoneInfoNotFoundError:
    TIMEZONE = timezone(timedelta(hours=5), "Asia/Yekaterinburg")


def canonical_url(value):
    value = value.strip()
    parsed = urlsplit(value)
    if (parsed.scheme in {"http", "https"} and parsed.netloc == "music.yandex.ru"
            and parsed.path.rstrip("/") == "/chart"):
        return "https://music.yandex.ru/chart"
    return yandex_sync_url(value)


def fetch_entries(url, *, for_import=False):
    source_total = None
    if url == "https://music.yandex.ru/chart":
        from backend.artist_catalog import read_source_track, recording_values

        client = get_yandex_client()
        chart = client.chart("russia", timeout=15)
        if not chart or not chart.chart:
            raise ValueError("Яндекс не вернул чарт.")
        tracks = []
        for source_id, item in _ordered_yandex_objects(client, chart.chart):
            try:
                track = read_source_track(item, 1, len(tracks) + 1)
            except (AttributeError, ValueError):
                continue
            if track.id == source_id:
                tracks.append({
                    "source_id": source_id, "artist": track.artist, "title": track.display_title,
                    "duration": round((track.duration_ms or 0) / 1000),
                    "recording": recording_values(track), "releases": [],
                })
            if len(tracks) == 100:
                break
    else:
        tracks, _, _, source_total = parse_yandex_import(url, include_total=True)
    entries = []
    seen = set()
    for track in tracks:
        ident = str(track["source_id"])
        if ident.isascii() and ident.isdecimal() and ident not in seen:
            seen.add(ident)
            entries.append(track if for_import else {
                "source_id": ident, "artist": track["artist"], "title": track["title"],
            })
        if len(entries) == 100:
            break
    if not entries and source_total != 0:
        raise ValueError("Яндекс не вернул ни одного трека. Проверьте доступность плейлиста.")
    return entries


async def get_snapshot():
    async with get_db() as conn, conn.execute(
        "SELECT source_url, entries, revision FROM yandex_trends WHERE id = 1"
    ) as cursor:
        row = await cursor.fetchone()
    return dict(row, entries=json.loads(row["entries"])) if row else {"source_url": "", "entries": []}


async def set_source(value):
    url = canonical_url(value)
    entries = await asyncio.to_thread(fetch_entries, url)
    async with get_db() as conn:
        await conn.execute("""
            INSERT INTO yandex_trends(id, source_url, entries) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET source_url = excluded.source_url, entries = excluded.entries,
                revision = yandex_trends.revision + 1,
                checked_on = CASE WHEN yandex_trends.source_url != excluded.source_url THEN ''
                                 ELSE yandex_trends.checked_on END
            WHERE yandex_trends.source_url != excluded.source_url OR yandex_trends.entries != excluded.entries
        """, (url, json.dumps(entries, ensure_ascii=False)))
        await conn.commit()
    return {"source_url": url, "count": len(entries)}


async def request_download():
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if not await (await conn.execute("SELECT id FROM yandex_trends")).fetchone():
            raise ValueError("Сначала сохраните ссылку на чарт или плейлист.")
        await conn.execute("""
            INSERT INTO yandex_trends_download(id, requested) VALUES (1, 1)
            ON CONFLICT(id) DO UPDATE SET requested = 1, error = NULL
            WHERE NOT EXISTS (SELECT 1 FROM mini_playlist_import_items
                              WHERE batch_id = yandex_trends_download.batch_id AND state = 'queued')
        """)
        await conn.commit()


async def download_status():
    async with get_db() as conn, conn.execute("""
        SELECT d.requested, d.error,
            COUNT(*) FILTER (WHERE i.state = 'queued') AS queued,
            COUNT(*) FILTER (WHERE i.state = 'done' AND t.status = 'pending'
                AND w.reason IS NULL AND r.token IS NULL AND COALESCE(t.file_path, '') != '') AS moderation,
            COUNT(*) FILTER (WHERE i.state = 'done' AND t.status = 'pending'
                AND (w.reason IS NOT NULL OR r.token IS NOT NULL)) AS waiting,
            COUNT(*) FILTER (WHERE i.state = 'done' AND w.reason IS NULL AND r.token IS NULL
                AND (t.status IS NULL OR t.status = 'failed'
                     OR (t.status = 'pending' AND COALESCE(t.file_path, '') = ''))) AS failed
        FROM yandex_trends_download d
        LEFT JOIN mini_playlist_import_items i ON i.batch_id = d.batch_id
        LEFT JOIN tracks t ON t.id = i.track_id
        LEFT JOIN yandex_import_wait w ON w.track_id = t.id
        LEFT JOIN yandex_import_retries r ON r.track_id = t.id
        WHERE d.id = 1 GROUP BY d.id
    """) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else dict(requested=False, queued=0, moderation=0, waiting=0, failed=0, error=None)


async def queue_missing(conn, admin_id, entries, now):
    from backend.database import _find_yandex_track, _bind_import_recording

    pending = []
    for track in entries:
        source_id = track["source_id"]
        match = await _find_yandex_track(conn, source_id)
        if match:
            await _bind_import_recording(conn, source_id, match["id"])
            continue
        rows = await (await conn.execute("""
            SELECT t.file_path, w.reason, r.token FROM yandex_import_submissions s
            JOIN tracks t ON t.id = s.track_id
            LEFT JOIN yandex_import_wait w ON w.track_id = t.id
            LEFT JOIN yandex_import_retries r ON r.track_id = t.id
            WHERE s.source_id = ? AND t.status = 'pending'
        """, (source_id,))).fetchall()
        if not any(row["reason"] or row["token"] or (row["file_path"] and os.path.isfile(row["file_path"]))
                   for row in rows):
            pending.append(track)
    if not pending:
        return None
    batch_id = uuid4().hex
    await conn.execute("""
        INSERT INTO mini_playlist_imports(id, user_id, title, total, duplicates, unavailable,
                                          created, started, destination_title)
        VALUES (?, ?, 'Тренды Яндекс.Музыки', ?, 0, 0, ?, ?, 'Тренды Яндекс.Музыки')
    """, (batch_id, admin_id, len(pending), now, now))
    await conn.execute("INSERT INTO yandex_trends_batches VALUES (?)", (batch_id,))
    await conn.executemany("""
        INSERT INTO mini_playlist_import_items(batch_id, position, source_id, metadata, state, reserved)
        VALUES (?, ?, ?, ?, 'queued', 1)
    """, ((batch_id, position, track["source_id"], json.dumps(track, ensure_ascii=False))
          for position, track in enumerate(pending)))
    return batch_id


async def refresh_due(now, admin_id=None):
    now = now.astimezone(TIMEZONE)
    today = now.date().isoformat()
    async with get_db() as conn:
        row = await (await conn.execute("SELECT * FROM yandex_trends WHERE id = 1")).fetchone()
    status = await download_status()
    manual = bool(admin_id and status["requested"])
    scheduled = bool(row and now.hour >= 3 and row["checked_on"] != today)
    if not row or status["queued"] or not (scheduled or manual):
        return False
    if admin_id:
        from backend.database import save_yandex_metadata

        tracks = await asyncio.to_thread(fetch_entries, row["source_url"], for_import=True)
        await save_yandex_metadata(tracks, None)
        entries = [{key: track[key] for key in ("source_id", "artist", "title")} for track in tracks]
    else:
        entries = await asyncio.to_thread(fetch_entries, row["source_url"])
    serialized = json.dumps(entries, ensure_ascii=False)
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cursor = await conn.execute(
            """UPDATE yandex_trends SET entries = ?, revision = revision + 1, checked_on = ?
               WHERE id = 1 AND revision = ?""",
            (serialized, today if scheduled else row["checked_on"], row["revision"]),
        )
        if cursor.rowcount != 1:
            return False
        batch_id = await queue_missing(conn, admin_id, tracks, now.timestamp()) if admin_id else None
        if admin_id:
            await conn.execute("""
                INSERT INTO yandex_trends_download(id, batch_id) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET batch_id = excluded.batch_id, error = NULL,
                    requested = CASE WHEN ? THEN 0 ELSE yandex_trends_download.requested END
            """, (batch_id, manual))
        await conn.commit()
        return bool(batch_id or serialized != row["entries"])


async def worker():
    from backend import beta
    from backend.config import ADMIN_ID
    from backend.database import get_user

    while True:
        try:
            if beta.downloads_paused():
                await asyncio.sleep(5)
                continue
            user = await get_user(ADMIN_ID) if ADMIN_ID else None
            if not user and (await download_status())["requested"]:
                raise ValueError("Откройте бота администратором и отправьте /start.")
            if await refresh_due(datetime.now(TIMEZONE), user["id"] if user else None):
                logger.info("Тренды Яндекс.Музыки обновлены")
        except Exception as exc:
            logger.warning("Не удалось обновить тренды Яндекс.Музыки: %s", type(exc).__name__)
            message = str(exc) if isinstance(exc, ValueError) else "Не удалось загрузить тренды. Попробуйте позже."
            try:
                async with get_db() as conn:
                    await conn.execute("""
                        INSERT INTO yandex_trends_download(id, error) VALUES (1, ?)
                        ON CONFLICT(id) DO UPDATE SET requested = 0, error = excluded.error
                    """, (message,))
                    await conn.commit()
            except Exception:
                logger.exception("Не удалось сохранить статус загрузки трендов")
            await asyncio.sleep(60)
        await asyncio.sleep(5)


async def catalog_tracks(source_ids):
    if not source_ids:
        return {}
    placeholders = ",".join("?" for _ in source_ids)
    async with get_db() as conn, conn.execute(f"""
        SELECT y.source_id, t.id, t.artist, t.title, t.duration, t.quality_status, t.file_path
        FROM yandex_recordings y JOIN tracks t ON t.id = y.track_id
        WHERE y.source_id IN ({placeholders}) AND t.status = 'approved'
          AND COALESCE(t.file_path, '') != ''
    """, tuple(source_ids)) as cursor:
        return {row["source_id"]: {key: row[key] for key in row.keys() if key != "file_path"}
                for row in await cursor.fetchall() if os.path.isfile(row["file_path"])}
