"""SQLite scheduling and publication for shared beta recording searches."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.playback_duration import matching_duration_ms
from backend import database as db


DAY_LIMIT = 100
BETA_LIMIT = 500
PORTION = 20
LEASE = 720
ATTEMPTS = 3
try:
    TIMEZONE = ZoneInfo("Asia/Yekaterinburg")
except ZoneInfoNotFoundError:
    TIMEZONE = timezone(timedelta(hours=5))

SCHEMA = """
CREATE TABLE IF NOT EXISTS beta_trusted_importers (
    telegram_id INTEGER PRIMARY KEY,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS beta_batches (
    id TEXT PRIMARY KEY REFERENCES mini_playlist_imports(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    size INTEGER NOT NULL,
    turn INTEGER NOT NULL DEFAULT 0,
    work_turn INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS beta_one_search ON beta_batches(user_id)
    WHERE state IN ('waiting', 'active');
DROP INDEX IF EXISTS beta_one_import;
CREATE TABLE IF NOT EXISTS beta_recording_jobs (
    source_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    token TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS beta_job_dispatch ON beta_recording_jobs(state, retry_at, lease_until);
CREATE INDEX IF NOT EXISTS beta_job_track ON beta_recording_jobs(track_id);
CREATE TABLE IF NOT EXISTS beta_job_health (
    source_id TEXT PRIMARY KEY REFERENCES beta_recording_jobs(source_id) ON DELETE CASCADE,
    retry_reason TEXT,
    finished_at REAL,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS beta_job_health_finished ON beta_job_health(finished_at);
CREATE TABLE IF NOT EXISTS beta_recording_review (
    source_id TEXT PRIMARY KEY REFERENCES beta_recording_jobs(source_id) ON DELETE CASCADE,
    timeouts INTEGER NOT NULL DEFAULT 0,
    reason TEXT
);
INSERT OR IGNORE INTO beta_recording_review(source_id, timeouts)
    SELECT j.source_id, 1 FROM beta_recording_jobs j JOIN beta_job_health h USING (source_id)
    WHERE j.state IN ('queued', 'working') AND h.retry_reason = 'timeout';
CREATE TABLE IF NOT EXISTS beta_quota (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    day TEXT NOT NULL,
    batch_id TEXT REFERENCES beta_batches(id) ON DELETE SET NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (user_id, source_id)
);
CREATE INDEX IF NOT EXISTS beta_quota_day ON beta_quota(user_id, day);
CREATE INDEX IF NOT EXISTS beta_quota_batch ON beta_quota(batch_id, state);
CREATE TABLE IF NOT EXISTS playlist_recording_rewards (
    source_id TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS beta_item_source ON mini_playlist_import_items(source_id, state);
"""


def settings():
    return {
        "daily": DAY_LIMIT,
        "total": BETA_LIMIT,
        "active": max(1, int(os.getenv("BETA_ACTIVE_IMPORTERS", "10"))),
        "jobs": max(1, int(os.getenv("BETA_UNIQUE_TASKS", "50"))),
    }


def waiting_message(limit):
    return (f"Сейчас все {limit} мест на импорт заняты. Мы сохранили твою заявку. "
            "Поиск новых треков начнётся, когда освободится место. Пока можешь послушать музыку из каталога.")


async def one(conn, sql, args=()):
    async with conn.execute(sql, args) as cursor:
        return await cursor.fetchone()


async def rows(conn, sql, args=()):
    async with conn.execute(sql, args) as cursor:
        return await cursor.fetchall()


async def trusted_importer(telegram_id):
    async with db.get_db() as conn:
        return await one(conn, "SELECT notified FROM beta_trusted_importers WHERE telegram_id = ?", (telegram_id,))


async def has_trusted_import(conn, user_id):
    return bool(await one(conn, """
        SELECT 1 FROM users u JOIN beta_trusted_importers t USING (telegram_id) WHERE u.id = ?
    """, (user_id,)))


async def trusted_importer_ids():
    async with db.get_db() as conn:
        return [row[0] for row in await rows(conn, "SELECT telegram_id FROM beta_trusted_importers ORDER BY telegram_id")]


async def set_trusted_importer(telegram_id, granted):
    async with db.get_db() as conn:
        if granted:
            cursor = await conn.execute("INSERT OR IGNORE INTO beta_trusted_importers(telegram_id) VALUES (?)",
                                        (telegram_id,))
        else:
            cursor = await conn.execute("DELETE FROM beta_trusted_importers WHERE telegram_id = ?", (telegram_id,))
        await conn.commit()
        return bool(cursor.rowcount)


async def mark_trusted_importer_notified(telegram_id):
    async with db.get_db() as conn:
        await conn.execute("UPDATE beta_trusted_importers SET notified = 1 WHERE telegram_id = ?", (telegram_id,))
        await conn.commit()


async def quota_usage(conn, user_id, day):
    return await one(conn, """
        SELECT COUNT(*) AS total, COALESCE(SUM(day = ?), 0) AS today
        FROM beta_quota WHERE user_id = ? AND state IN ('reserved', 'spent')
    """, (day, user_id))


async def quota_remaining(user_id):
    day = datetime.now(TIMEZONE).date().isoformat()
    async with db.get_db() as conn:
        if await has_trusted_import(conn, user_id):
            return None
        usage = await quota_usage(conn, user_id, day)
    total = max(0, BETA_LIMIT - usage["total"])
    return min(total, max(0, DAY_LIMIT - usage["today"])), total


async def select_search_tracks(conn, user_id, missing):
    from backend import beta

    if not missing:
        return set()
    if not beta.enabled() or await has_trusted_import(conn, user_id):
        return {track["source_id"] for track in missing}

    day = datetime.fromtimestamp(time(), TIMEZONE).date().isoformat()
    usage = await quota_usage(conn, user_id, day)
    remaining = max(0, min(DAY_LIMIT - usage["today"], BETA_LIMIT - usage["total"]))
    previous = {row[0] for row in await rows(conn, "SELECT source_id FROM beta_quota WHERE user_id=?", (user_id,))}
    ordered = sorted(missing, key=lambda track: track.get("added_at", 0), reverse=True)
    selected = {track["source_id"] for track in ordered if track["source_id"] in previous}
    new = [track["source_id"] for track in ordered if track["source_id"] not in previous]
    return selected.union(new[:remaining])


async def active_for(conn, user_id):
    return await one(conn, """
        SELECT b.id FROM mini_playlist_imports b
        LEFT JOIN beta_batches a ON a.id = b.id
        WHERE b.user_id = ? AND b.started IS NOT NULL AND (
            a.state IN ('waiting', 'active') OR (
                a.id IS NULL AND EXISTS (SELECT 1 FROM mini_playlist_import_items i
                    WHERE i.batch_id = b.id AND i.state = 'queued')
                AND NOT EXISTS (SELECT 1 FROM yandex_trends_batches t WHERE t.batch_id = b.id)
            )
        )
        ORDER BY b.started DESC LIMIT 1
    """, (user_id,))


async def has_search_work():
    async with db.get_db() as conn:
        return bool(await one(conn, """
            SELECT 1 FROM beta_batches WHERE state IN ('waiting','active') LIMIT 1
        """))


async def queue_health():
    now = time()
    async with db.get_db() as conn:
        oldest = (await one(conn, """
            SELECT MIN(b.started) FROM beta_batches a JOIN mini_playlist_imports b USING (id)
            WHERE a.state IN ('waiting','active')
        """))[0]
        outcomes = dict(await rows(conn, """
            SELECT outcome, COUNT(*) FROM beta_job_health WHERE finished_at > ? GROUP BY outcome
        """, (now - 900,)))
        reasons = dict(await rows(conn, """
            SELECT COALESCE(h.retry_reason, 'unknown'), COUNT(*) FROM beta_recording_jobs j
            LEFT JOIN beta_job_health h USING (source_id)
            WHERE j.state = 'queued' AND j.retry_at > ?
            GROUP BY COALESCE(h.retry_reason, 'unknown')
        """, (now,)))
    return {
        "oldest_active_seconds": max(0, int(now - oldest)) if oldest is not None else None,
        "window_seconds": 900,
        "ready": outcomes.get("ready", 0),
        "failed": outcomes.get("failed", 0),
        "retry_reasons": reasons,
    }


async def refresh_batches(conn):
    await conn.execute("""
        UPDATE beta_batches SET state = CASE
            WHEN EXISTS (SELECT 1 FROM mini_playlist_import_items i WHERE i.batch_id = beta_batches.id
                         AND i.state IN ('beta_wait', 'beta_reserved')) THEN
                CASE WHEN state = 'review' THEN 'waiting' ELSE state END
            WHEN EXISTS (SELECT 1 FROM mini_playlist_import_items i WHERE i.batch_id = beta_batches.id
                         AND i.state = 'beta_review') THEN 'review'
            ELSE 'done' END
        WHERE state IN ('waiting', 'active', 'review')
    """)


async def link(conn, batch_id, position, track_id, user_id, playlist_id):
    from backend import vk_catalog, vk_releases

    recording = await one(conn, """
        SELECT json_extract(metadata, '$.catalog_recording_id'), source_id FROM mini_playlist_import_items
        WHERE batch_id = ? AND position = ? AND source_id LIKE 'vk:%'
    """, (batch_id, position))
    if recording:
        await vk_catalog.bind(conn, recording[0], track_id)
        await vk_releases.link_track(conn, recording[1], track_id)

    if playlist_id is None:
        neighbors = await rows(conn, """
            SELECT position, track_id FROM mini_playlist_import_items
            WHERE batch_id = ? AND state = 'done' AND track_id IS NOT NULL ORDER BY position
        """, (batch_id,))
        before = [row["track_id"] for row in neighbors if row["position"] > position]
        after = [row["track_id"] for row in neighbors if row["position"] < position]
        if not before and not after:
            after = [row[0] for row in await db._ordered_likes(conn, user_id)]
        await db._insert_import_like(conn, user_id, track_id, after, before=before)
    else:
        await db._apply_import_destination(conn, track_id, user_id, playlist_id, position)
    await conn.execute("""
        UPDATE mini_playlist_import_items SET state = 'done', track_id = ? WHERE batch_id = ? AND position = ?
    """, (track_id, batch_id, position))


async def settle(conn, source_id, track_id=None, *, charge=False, final=True):
    from backend.mini_playlist_import import record_activity

    await cancel_closed_destinations(conn)
    job = await one(conn, "SELECT state FROM beta_recording_jobs WHERE source_id = ?", (source_id,))
    reviewed = job is not None and job["state"] == "review"
    waiters = await rows(conn, """
        SELECT i.batch_id, i.position, i.state, b.user_id, b.playlist_id
        FROM mini_playlist_import_items i JOIN mini_playlist_imports b ON b.id = i.batch_id
        WHERE i.source_id = ? AND (i.state IN ('beta_wait','beta_reserved','beta_review') OR
            (? AND i.state = 'limited' AND EXISTS (
                SELECT 1 FROM beta_batches a WHERE a.id = i.batch_id AND a.state <> 'cancelled'
            )))
    """, (source_id, track_id is not None))
    for waiter in waiters:
        batch, position, state, user_id, playlist = waiter
        if track_id is not None:
            await link(conn, batch, position, track_id, user_id, playlist)
        elif final and (state != "beta_wait" or reviewed):
            await conn.execute("""
                UPDATE mini_playlist_import_items SET state = 'beta_failed' WHERE batch_id = ? AND position = ?
            """, (batch, position))
    if track_id is not None:
        if charge or waiters:
            batch_id = waiters[0]["batch_id"] if waiters else None
            await record_activity(conn, source_id, track_id, batch_id, published=charge)
    if charge and track_id is not None:
        await conn.execute("UPDATE beta_quota SET state = 'spent' WHERE source_id = ? AND state = 'reserved'",
                           (source_id,))
        await conn.execute("UPDATE beta_quota SET state = 'release_spent' WHERE source_id = ? AND state = 'release_reserved'",
                           (source_id,))
    await refund_release(conn, "source_id = ?", (source_id,))
    await conn.execute("DELETE FROM beta_quota WHERE source_id = ? AND state = 'reserved'", (source_id,))
    now = time()
    outcome = "ready" if track_id is not None else "failed"
    await conn.execute("""
        INSERT INTO beta_job_health(source_id, finished_at, outcome)
        SELECT source_id, ?, ? FROM beta_recording_jobs
        WHERE source_id = ? AND state IN ('queued','working','review')
        ON CONFLICT(source_id) DO UPDATE SET
            finished_at = excluded.finished_at, outcome = excluded.outcome, retry_reason = NULL
    """, (now, outcome, source_id))
    await conn.execute("""
        UPDATE beta_recording_jobs SET state = ?, track_id = ?, token = NULL, lease_until = 0, retry_at = ?
        WHERE source_id = ?
    """, ("done" if track_id is not None else "failed", track_id, now + 900, source_id))
    await conn.execute("DELETE FROM beta_recording_review WHERE source_id = ?", (source_id,))
    await refresh_batches(conn)


async def refund_release(conn, predicate, args=()):
    reservations = await rows(conn, f"""
        DELETE FROM beta_quota WHERE state = 'release_reserved' AND ({predicate}) RETURNING user_id, day
    """, args)
    for user_id, day in reservations:
        await db._refund_downloads(conn, user_id, 1, day)


async def moderation_result(conn, submitted_id, published_id):
    row = await one(conn, "SELECT source_id FROM beta_recording_jobs WHERE track_id = ? AND state = 'review'",
                    (submitted_id,))
    if row:
        await settle(conn, row["source_id"], published_id, charge=published_id == submitted_id)


async def cancel_closed_destinations(conn):
    await conn.execute("""
        UPDATE beta_batches SET state = 'cancelled' WHERE state IN ('active','waiting','review') AND EXISTS (
            SELECT 1 FROM mini_playlist_imports b WHERE b.id = beta_batches.id AND b.playlist_id IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM user_playlists p WHERE p.id = b.playlist_id AND p.user_id = b.user_id)
        )
    """)
    await conn.execute("""
        UPDATE mini_playlist_import_items SET state = 'beta_cancelled' WHERE state IN ('beta_wait','beta_reserved','beta_review')
        AND batch_id IN (SELECT id FROM beta_batches WHERE state = 'cancelled')
    """)
    await release_cancelled_reservations(conn)


async def release_cancelled_reservations(conn):
    # Another destination for the same account may still be waiting on this reservation.
    await conn.execute("""
        UPDATE beta_quota AS q SET batch_id = (
            SELECT a.id FROM beta_batches a JOIN mini_playlist_import_items i ON i.batch_id = a.id
            WHERE a.user_id = q.user_id AND i.source_id = q.source_id
              AND i.state IN ('beta_reserved','beta_review')
            ORDER BY a.id LIMIT 1
        )
        WHERE q.state IN ('reserved','release_reserved')
          AND q.batch_id IN (SELECT id FROM beta_batches WHERE state = 'cancelled')
          AND EXISTS (
              SELECT 1 FROM beta_batches a JOIN mini_playlist_import_items i ON i.batch_id = a.id
              WHERE a.user_id = q.user_id AND i.source_id = q.source_id
                AND i.state IN ('beta_reserved','beta_review')
          )
    """)
    await conn.execute("""
        DELETE FROM beta_quota WHERE state = 'reserved'
        AND batch_id IN (SELECT id FROM beta_batches WHERE state = 'cancelled')
    """)
    await refund_release(conn, "batch_id IN (SELECT id FROM beta_batches WHERE state = 'cancelled')")


async def promote(conn, *, paused):
    from backend import beta

    await cancel_closed_destinations(conn)
    await conn.execute("""
        DELETE FROM beta_recording_jobs WHERE state = 'queued' AND NOT EXISTS (
            SELECT 1 FROM mini_playlist_import_items i WHERE i.source_id = beta_recording_jobs.source_id
            AND i.state = 'beta_reserved'
        )
    """)
    await refresh_batches(conn)
    if paused:
        return
    config = settings()
    now = time()
    day = datetime.fromtimestamp(now, TIMEZONE).date().isoformat()
    count = (await one(conn, "SELECT COUNT(*) FROM beta_batches WHERE state = 'active'"))[0]
    await conn.execute("""
        UPDATE beta_batches SET state = 'active' WHERE id IN (
            SELECT a.id FROM beta_batches a JOIN mini_playlist_imports b ON b.id = a.id
            WHERE a.state = 'waiting' ORDER BY b.started, a.id LIMIT ?
        )
    """, (max(0, config["active"] - count) if beta.enabled() else -1,))
    # Keep quotas and retry timestamps, but count only work the workers can run now.
    occupied = (await one(conn, """
        SELECT COUNT(*) FROM beta_recording_jobs
        WHERE state = 'working' OR (state = 'queued' AND retry_at <= ?)
    """, (now,)))[0]
    active = await rows(conn, """
        SELECT a.id, a.user_id, a.turn, t.telegram_id IS NOT NULL AS trusted,
               SUM(i.state = 'beta_wait') AS waiting,
               SUM(CASE WHEN i.state = 'beta_reserved' AND
                    (j.state = 'working' OR (j.state = 'queued' AND j.retry_at <= ?))
                    THEN 1 ELSE 0 END) AS reserved
        FROM beta_batches a JOIN mini_playlist_import_items i ON i.batch_id = a.id
        JOIN users u ON u.id = a.user_id
        LEFT JOIN beta_trusted_importers t ON t.telegram_id = u.telegram_id
        LEFT JOIN beta_recording_jobs j ON j.source_id = i.source_id
        WHERE a.state = 'active' GROUP BY a.id
        ORDER BY a.turn, waiting, a.id
    """, (now,))
    turn = (await one(conn, "SELECT COALESCE(MAX(turn), 0) FROM beta_batches"))[0]
    # Give each batch one place before any gets the next place in its portion.
    for offset in range(PORTION):
        progressed = False
        for batch in active:
            if not batch["waiting"] or batch["reserved"] + offset >= PORTION:
                continue
            result = await admit_one(conn, batch, now, day, occupied < config["jobs"])
            if result is None:
                continue
            occupied += result
            progressed = True
            turn += 1
            await conn.execute("UPDATE beta_batches SET turn = ? WHERE id = ?", (turn, batch["id"]))
        if not progressed:
            break
    await refresh_batches(conn)


def is_vk_recording(source_id):
    return source_id.startswith("vk:")


def recording_provider(source_id):
    if is_vk_recording(source_id):
        return "vk"
    return "soundcloud" if source_id.startswith("sc:") else "yandex"


async def find_catalog_track(conn, track):
    source_id = track["source_id"]
    provider = recording_provider(source_id)
    if provider == "yandex":
        return await db._find_yandex_track(conn, source_id, exact=True)

    if recording_id := track.get("catalog_recording_id"):
        confirmed = await db._find_yandex_track(conn, recording_id, exact=True)
        if confirmed:
            return confirmed

    from backend.external_streams import enabled
    saved = await one(conn, """
        SELECT t.id, t.file_path,
               EXISTS(SELECT 1 FROM external_track_sources WHERE track_id=t.id) AS external_source
        FROM beta_recording_jobs j
        JOIN tracks t ON t.id = j.track_id
        WHERE j.source_id = ? AND j.state = 'done' AND t.status = 'approved'
    """, (source_id,))
    if saved and (saved["file_path"] and Path(saved["file_path"]).is_file()
                  or saved["external_source"] and enabled()):
        return saved

    if provider != "vk":
        return None

    linked = await rows(conn, """
        SELECT DISTINCT t.id, t.file_path FROM vk_catalog_entries e
        JOIN tracks t ON t.id = e.track_id AND t.status = 'approved'
        WHERE e.source_id = ?
    """, (source_id,))
    available = [row for row in linked if row["file_path"] and Path(row["file_path"]).is_file()]
    if len(available) == 1:
        return available[0]

    if not track["duration"]:
        return None
    from backend.artist_catalog import DURATION_TOLERANCE_MS
    from backend.artist_catalog_store import metadata_key

    candidates = await rows(conn, """
        SELECT id, file_path, artist, title FROM tracks
        WHERE status = 'approved' AND artist_norm = ? AND title_norm = ? AND duration > 0
          AND ABS(duration * 1000 - ?) <= ?
    """, (db.norm_key(db.normalize_artist(track["artist"])), db.norm_key(track["title"]),
          track["duration"] * 1000, matching_duration_ms(DURATION_TOLERANCE_MS)))
    matches = [
        row for row in candidates
        if row["file_path"] and Path(row["file_path"]).is_file()
        and metadata_key(row["title"]) == metadata_key(track["title"])
        and metadata_key(row["artist"]) == metadata_key(track["artist"])
    ]
    return matches[0] if len(matches) == 1 else None


async def admit_one(conn, batch, now, day, has_capacity):
    from backend import beta
    from backend.mini_playlist_import import record_activity

    item = await one(conn, """
        SELECT i.*, j.state AS job_state, j.retry_at, j.track_id AS review_id, b.playlist_id
        FROM mini_playlist_import_items i JOIN mini_playlist_imports b ON b.id = i.batch_id
        LEFT JOIN beta_recording_jobs j ON j.source_id = i.source_id
        WHERE i.batch_id = ? AND i.state = 'beta_wait'
          AND (? OR j.state IN ('queued','working','review'))
        ORDER BY json_extract(i.metadata, '$.added_at') DESC, i.position
        LIMIT 1
    """, (batch["id"], has_capacity))
    if item is None:
        return None
    source, user_id = item["source_id"], batch["user_id"]
    match = await find_catalog_track(conn, json.loads(item["metadata"]))
    if match:
        await link(conn, batch["id"], item["position"], match["id"], user_id, item["playlist_id"])
        await record_activity(conn, source, match["id"], batch["id"])
        return 0
    existing = await one(conn, "SELECT state FROM beta_quota WHERE user_id = ? AND source_id = ?", (user_id, source))
    job = item["job_state"]
    if job == "failed" and item["retry_at"] > now:
        await conn.execute("""
            UPDATE mini_playlist_import_items SET state = 'beta_failed' WHERE batch_id = ? AND position = ?
        """, (batch["id"], item["position"]))
        return 0
    if not existing:
        if beta.enabled():
            allowed = batch["trusted"]
            if not allowed:
                usage = await quota_usage(conn, user_id, day)
                allowed = usage["total"] < BETA_LIMIT and usage["today"] < DAY_LIMIT
            reservation_day, reservation_state = day, "reserved"
        else:
            allowed, reservation_day = await db._reserve_downloads(conn, user_id, 1)
            reservation_state = "release_reserved"
        if not allowed:
            await conn.execute("UPDATE mini_playlist_import_items SET state = 'limited' WHERE batch_id = ? AND position = ?",
                               (batch["id"], item["position"]))
            return 0
        await conn.execute("INSERT INTO beta_quota VALUES (?, ?, ?, ?, ?)",
                           (user_id, source, reservation_day, batch["id"], reservation_state))
    await conn.execute("""
        UPDATE mini_playlist_import_items SET state = ?, track_id = ? WHERE batch_id = ? AND position = ?
    """, ("beta_review" if job == "review" else "beta_reserved", item["review_id"] if job == "review" else None,
          batch["id"], item["position"]))
    if job in {"queued", "working", "review"}:
        return 0
    await conn.execute("""
        INSERT INTO beta_recording_jobs(source_id, state) VALUES (?, 'queued')
        ON CONFLICT(source_id) DO UPDATE SET state = 'queued', attempts = 0, retry_at = 0, track_id = NULL
    """, (source,))
    return 1


async def claim(*, paused=False):
    if paused:
        return None
    now = time()
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        # An album contribution may publish while the playlist candidate is still on review.
        concurrent = await one(conn, """
            SELECT j.source_id, y.track_id, j.track_id AS pending_id
            FROM beta_recording_jobs j JOIN yandex_recordings y ON y.source_id=j.source_id
            JOIN tracks t ON t.id=y.track_id WHERE j.state='review' AND t.status='approved'
              AND y.track_id <> j.track_id LIMIT 1
        """)
        if concurrent:
            exact = await db._find_yandex_track(conn, concurrent["source_id"], exact=True)
            if exact:
                await settle(conn, concurrent["source_id"], exact["id"])
                await conn.execute("UPDATE tracks SET status='rejected' WHERE id=? AND status='pending'",
                                   (concurrent["pending_id"],))
                obsolete = await take_obsolete_review_audio(conn, concurrent["pending_id"])
                await conn.commit()
                if obsolete:
                    discard_review_audio(obsolete)
                return None
        await conn.execute("""
            DELETE FROM beta_recording_jobs WHERE state = 'working' AND lease_until <= ?
            AND NOT EXISTS (SELECT 1 FROM mini_playlist_import_items i
                WHERE i.source_id = beta_recording_jobs.source_id AND i.state = 'beta_reserved')
        """, (now,))
        for expired in await rows(conn, """
            SELECT source_id FROM beta_recording_jobs WHERE state = 'working' AND lease_until <= ? AND attempts >= ?
        """, (now, ATTEMPTS)):
            await settle(conn, expired["source_id"])
        await promote(conn, paused=False)
        item = await one(conn, """
            SELECT j.source_id, j.attempts, i.metadata, a.id AS batch_id FROM beta_recording_jobs j
            JOIN mini_playlist_import_items i ON i.source_id = j.source_id AND i.state = 'beta_reserved'
            JOIN beta_batches a ON a.id = i.batch_id
            WHERE (j.state = 'queued' AND j.retry_at <= ?) OR (j.state = 'working' AND j.lease_until <= ?)
            ORDER BY a.work_turn, a.size, json_extract(i.metadata, '$.added_at') DESC, i.position, j.rowid LIMIT 1
        """, (now, now))
        if not item:
            await conn.commit()
            return None
        source_id = item["source_id"]
        match = await find_catalog_track(conn, json.loads(item["metadata"]))
        if match:
            await settle(conn, source_id, match["id"])
            await conn.commit()
            return None
        token = uuid4().hex
        await conn.execute("""
            UPDATE beta_recording_jobs SET state = 'working', token = ?, lease_until = ?, attempts = attempts + 1
            WHERE source_id = ?
        """, (token, now + LEASE, source_id))
        await conn.execute("""
            UPDATE beta_batches SET work_turn = (SELECT COALESCE(MAX(work_turn), 0) + 1 FROM beta_batches)
            WHERE id = ?
        """, (item["batch_id"],))
        await conn.commit()
        return {**json.loads(item["metadata"]), "token": token, "attempt": item["attempts"] + 1}


async def complete(job, audio=None, *, approved=False, retry=0, retry_reason="unknown", external_source=None):
    """Finalize one fenced attempt. Return whether the database now owns its audio."""
    source = job["source_id"]
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        claimed = await one(conn, """
            SELECT j.attempts, COALESCE(r.timeouts, 0) AS timeouts
            FROM beta_recording_jobs j LEFT JOIN beta_recording_review r USING (source_id)
            WHERE source_id = ? AND state = 'working'
            AND token = ? AND lease_until > ?
        """, (source, job["token"], time()))
        if not claimed:
            return False
        await cancel_closed_destinations(conn)
        member = await one(conn, """
            SELECT b.user_id FROM mini_playlist_import_items i JOIN mini_playlist_imports b ON b.id = i.batch_id
            WHERE i.source_id = ? AND i.state = 'beta_reserved' LIMIT 1
        """, (source,))
        match = await find_catalog_track(conn, job)
        provider = recording_provider(source)
        has_audio = bool(member and audio and Path(audio[0]).is_file())
        timed_out = retry_reason == "timeout"
        retry_still_pending = retry_reason == "job_busy" and bool(claimed["timeouts"])
        manual_reason = None
        if member and not match and not has_audio and not external_source:
            if retry_reason == "not_found":
                manual_reason = "not_found"
            elif timed_out:
                await conn.execute("""
                    INSERT INTO beta_recording_review(source_id, timeouts) VALUES (?, 1)
                    ON CONFLICT(source_id) DO UPDATE SET timeouts = timeouts + 1
                """, (source,))
                if claimed["timeouts"]:
                    manual_reason = "two_timeouts"
            elif claimed["timeouts"] and not retry_still_pending:
                await conn.execute("DELETE FROM beta_recording_review WHERE source_id = ?", (source,))
        if match:
            await settle(conn, source, match["id"])
        elif member and (has_audio or manual_reason or external_source):
            path, url, bitrate, duration = audio if has_audio else (None, None, 0, 0)
            if external_source:
                duration = job["duration"]
            cursor = await conn.execute(db.INSERT_PENDING_TRACK_SQL, (
                job["title"], job["artist"], path, None, db._import_audio_source(url) if has_audio else provider,
                url, member["user_id"],
                bitrate, duration, job["duration"], provider, None, 0,
                db.norm_key(db.normalize_artist(job["artist"])), db.norm_key(job["title"]),
            ))
            track_id = cursor.lastrowid
            if external_source:
                await conn.execute("INSERT INTO external_track_sources VALUES (?, ?, ?)",
                                   (track_id, *external_source))
            if provider == "yandex":
                await conn.execute("INSERT INTO yandex_import_submissions VALUES (?, ?)", (track_id, source))
            if manual_reason:
                await conn.execute("""
                    INSERT INTO beta_recording_review(source_id, reason) VALUES (?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET reason = excluded.reason
                """, (source, manual_reason))
            await conn.execute("""
                UPDATE beta_recording_jobs SET state = 'review', track_id = ?, token = NULL, lease_until = 0
                WHERE source_id = ?
            """, (track_id, source))
            await conn.execute("""
                UPDATE mini_playlist_import_items SET state = 'beta_review', track_id = ?
                WHERE source_id = ? AND state = 'beta_reserved'
            """, (track_id, source))
            if approved or external_source:
                published = await db._update_track_status(conn, track_id, "approved", None)
                if external_source and published != track_id:
                    await conn.execute("DELETE FROM external_track_sources WHERE track_id=?", (track_id,))
            await refresh_batches(conn)
            await conn.commit()
            return has_audio
        elif member and (timed_out or retry_still_pending or (retry and claimed["attempts"] < ATTEMPTS)):
            await conn.execute("""
                UPDATE beta_recording_jobs SET state = 'queued', token = NULL, lease_until = 0, retry_at = ?,
                    attempts = attempts - ?
                WHERE source_id = ?
            """, (time() + (retry or 60), int(retry_still_pending), source))
            await conn.execute("""
                INSERT INTO beta_job_health(source_id, retry_reason) VALUES (?, ?)
                ON CONFLICT(source_id) DO UPDATE SET retry_reason = excluded.retry_reason
            """, (source, retry_reason))
        else:
            await settle(conn, source)
        await conn.commit()
        return False


async def manual_review_details(track_id):
    async with db.get_db() as conn:
        return await one(conn, """
            SELECT j.source_id, r.reason FROM beta_recording_jobs j JOIN beta_recording_review r USING (source_id)
            WHERE j.track_id = ? AND j.state = 'review' AND r.reason IS NOT NULL
        """, (track_id,))


async def unclaim(job):
    async with db.get_db() as conn:
        await conn.execute("""
            UPDATE beta_recording_jobs SET state = 'queued', token = NULL, lease_until = 0,
                attempts = MAX(0, attempts - 1)
            WHERE source_id = ? AND token = ? AND state = 'working'
        """, (job["source_id"], job["token"]))
        await conn.commit()


async def cancel(user_id, batch_id):
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        row = await one(conn, "SELECT state FROM beta_batches WHERE id = ? AND user_id = ?", (batch_id, user_id))
        if not row:
            return False
        if row["state"] in {"active", "waiting", "review"}:
            await conn.execute("UPDATE beta_batches SET state = 'cancelled' WHERE id = ?", (batch_id,))
            await conn.execute("""
                UPDATE mini_playlist_import_items SET state = 'beta_cancelled' WHERE batch_id = ?
                AND state IN ('beta_wait','beta_reserved','beta_review')
            """, (batch_id,))
            await release_cancelled_reservations(conn)
            await conn.execute("""
                DELETE FROM beta_recording_jobs WHERE state = 'queued' AND NOT EXISTS (
                    SELECT 1 FROM mini_playlist_import_items i WHERE i.source_id = beta_recording_jobs.source_id
                    AND i.state = 'beta_reserved'
                )
            """)
        await conn.commit()
        return True


async def owns_files(directory, *, check_lease=False):
    paths = [str(file) for file in directory.rglob("*.mp3") if file.is_file()]
    async with db.get_db() as conn:
        if check_lease and await one(conn, """
            SELECT 1 FROM beta_recording_jobs WHERE token = ? AND state = 'working' AND lease_until > ?
        """, (directory.name, time())):
            return True
        if not paths:
            return False
        sql = "SELECT 1 FROM tracks WHERE file_path IN (" + ",".join("?" for _ in paths) + ") LIMIT 1"
        return bool(await one(conn, sql, paths))


async def take_obsolete_review_audio(conn, track_id):
    root = Path(__file__).resolve().parents[1] / "uploads" / "beta-recordings"
    row = await one(conn, """
        SELECT t.file_path FROM tracks t WHERE t.id=? AND t.status='rejected' AND t.file_path<>''
        AND NOT EXISTS (SELECT 1 FROM tracks other WHERE other.file_path=t.file_path AND other.id<>t.id)
    """, (track_id,))
    if not row:
        return None
    audio = Path(row["file_path"]).resolve()
    if not audio.is_relative_to(root) or audio.suffix.lower() != ".mp3":
        return None
    await conn.execute("UPDATE tracks SET file_path=NULL WHERE id=?", (track_id,))
    return audio


def discard_review_audio(audio):
    try:
        audio.unlink(missing_ok=True)
    except OSError:
        # The worker's startup scan can remove the unowned file later.
        pass
