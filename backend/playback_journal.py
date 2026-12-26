"""Persistent, bounded analytics for interactive Play attempts (no identities or URLs)."""
import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend import database as db
from backend import playback_monitor

SCHEMA = """
CREATE TABLE IF NOT EXISTS tide_playback_journal (
    id TEXT PRIMARY KEY NOT NULL,
    first_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    state TEXT NOT NULL,
    outcome TEXT NOT NULL,
    screen TEXT NOT NULL,
    source TEXT NOT NULL,
    recording_key TEXT,
    track_id INTEGER,
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    last_stage TEXT NOT NULL,
    time_to_position_ms INTEGER,
    skipped INTEGER NOT NULL,
    interrupted INTEGER NOT NULL,
    related TEXT NOT NULL,
    timeline TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tide_playback_journal_first ON tide_playback_journal(first_at);
CREATE TABLE IF NOT EXISTS tide_playback_journal_meta (
    id INTEGER PRIMARY KEY CHECK(id=1),
    started_at INTEGER NOT NULL,
    last_prune_at INTEGER NOT NULL
);
INSERT OR IGNORE INTO tide_playback_journal_meta VALUES (1, unixepoch(), 0);
"""
_RETENTION = 30 * 86400
try:
    MOSCOW = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:  # Minimal Windows images have no IANA database.
    MOSCOW = timezone(timedelta(hours=3), "MSK")
SCREENS = {"home", "search", "playlists", "profile", "admin", "artists", "artist", "albums",
           "history", "wave", "unknown", "main", "market", "likes", "player", "library"}
SOURCES = {"soundcloud", "soundcloud_hls", "soundcloud_widget", "yandex", "hitmo",
           "audio_cache", "local", "external", "trailer", "unknown", "local_file",
           "local_route", "external_url", "widget"}
REASONS = {
    "no_final_report": "Приложение не сообщило, чем закончилась попытка",
    "position_not_confirmed": "Движение позиции не подтверждено",
    "observation_timeout": "Приложение не подтвердило старт за время наблюдения",
    "http_403": "В доступе отказано",
    "http_404": "Источник не найден",
    "request_timeout": "Ответ не пришёл вовремя",
    "network_error": "Ошибка сети",
    "paused": "Пауза до старта",
    "superseded": "Выбрана другая запись",
    "closed": "Плеер закрыт",
    "wave_empty": "Нет подходящих записей в Волне",
    "wave_skipped": "Волна перешла к другой записи",
    "wave_skip_limit": "Волна достигла лимита пропусков",
    "review": "Запись требует проверки",
    "not_found": "Подходящая запись не найдена",
    "unavailable": "Источник недоступен",
    "no_match": "Провайдер не вернул подходящую версию",
    "autoplay_denied": "Устройство не разрешило автоматический запуск",
    "unsupported_media": "Устройство не поддержало формат",
    "duration_mismatch": "Не совпала длительность",
    "media_error_after_play": "Ошибка потока после старта",
    "loading": "Окончательный результат пока не получен",
    "started": "Позиция начала двигаться",
}
PROVIDERS = {"soundcloud", "soundcloud_hls", "hitmo", "yandex"}


def related_events(row, server_rows):
    events = []
    for request in server_rows:
        for stage, reason, *_ in request["stages"]:
            provider = stage.removeprefix("provider_attempt_")
            if stage.startswith("provider_attempt_") and provider in PROVIDERS and reason in (
                "ready", "unavailable", "no_match",
            ):
                events.append({"provider": provider, "code": reason, "request_part": request["part"]})
    for name, elapsed, *values in row["events"]:
        value = values[0] if values else None
        if name == "wave_skip":
            events.append({"provider": "", "code": value[0], "stage": name, "ms": value[1]})
        elif name == "provider_fallback" and isinstance(value, list):
            events.append({"provider": value[0], "code": value[1], "stage": name, "ms": elapsed})
        elif name.endswith("_api_failure"):
            events.append({"provider": "", "code": value[1], "stage": name, "ms": elapsed, "request_part": value[0]})
        elif name == "post_start_interrupt":
            events.append({"provider": "", "code": value, "stage": name, "ms": elapsed})
    return events[-48:]


async def record(row, server_rows=(), *, now=None):
    if row["action"] == "buffer":
        return
    now = int(time.time()) if now is None else now
    outcome = row["outcome"]
    state = "failed"
    events = row["events"]
    interrupted = any(item[0] == "post_start_interrupt" for item in events)
    skipped = outcome == "wave_skipped" or any(item[0] == "wave_skip" for item in events)
    playing = False
    position = None
    provider = row.get("source", "unknown")
    for name, elapsed, *values in events:
        if name in {"source_assigned", "widget_src"} and position is None:
            playing = False
        if name in {"playing", "widget_play"}:
            playing = True
        if name == "position_advanced" and playing and position is None:
            position = elapsed
        if name in {"link_received", "media"} and values[0] in SOURCES:
            if values[0] in PROVIDERS or provider not in PROVIDERS:
                provider = values[0]
    if outcome == "loading":
        state = "pending"
    elif outcome == "started":
        state = "successful" if position is not None else "incomplete"
        if position is None:
            outcome = "position_not_confirmed"
    elif outcome in playback_monitor.CANCELLED:
        state = "cancelled"
    elif outcome in playback_monitor.INCOMPLETE:
        state = "incomplete"
    elif skipped:
        state = "skipped"
    names = playback_monitor.public_recording(row)
    track_id = row.get("track_id")
    key = row.get("recording_key") or (f"local:{track_id}" if track_id else None)
    rank = 0 if state == "pending" else 2 if interrupted else 1
    related = related_events(row, server_rows)
    timeline = [[name, ms, values[0]] if name == "media_first_byte" else [name, ms]
                for name, ms, *values in events]
    async with db.get_db() as conn:
        if interrupted:
            async with conn.execute("SELECT related FROM tide_playback_journal WHERE id=?", (row["id"],)) as cursor:
                previous = await cursor.fetchone()
                if previous:
                    previous_events = json.loads(previous[0])
                    related = (previous_events + [item for item in related if item not in previous_events])[-48:]
        if track_id and not (names["artist"] and names["title"]):
            async with conn.execute("SELECT artist,title FROM tracks WHERE id=? AND status='approved'", (track_id,)) as cursor:
                track = await cursor.fetchone()
                if track:
                    names = playback_monitor.public_recording(dict(track))
        # Catch both lost responses/retries and a keepalive sending an earlier checkpoint after the final result.
        await conn.execute("""
            INSERT INTO tide_playback_journal VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                updated_at=excluded.updated_at, priority=excluded.priority, duration_ms=excluded.duration_ms,
                state=excluded.state, outcome=excluded.outcome, screen=excluded.screen, source=excluded.source,
                recording_key=COALESCE(excluded.recording_key,tide_playback_journal.recording_key),
                track_id=COALESCE(excluded.track_id,tide_playback_journal.track_id),
                artist=COALESCE(NULLIF(excluded.artist,''),tide_playback_journal.artist),
                title=COALESCE(NULLIF(excluded.title,''),tide_playback_journal.title),
                last_stage=excluded.last_stage, time_to_position_ms=excluded.time_to_position_ms,
                skipped=max(tide_playback_journal.skipped,excluded.skipped),
                interrupted=max(tide_playback_journal.interrupted,excluded.interrupted),
                related=CASE WHEN excluded.related='[]' THEN tide_playback_journal.related ELSE excluded.related END,
                timeline=excluded.timeline
            WHERE excluded.priority>tide_playback_journal.priority OR
                (excluded.priority=tide_playback_journal.priority AND
                 excluded.duration_ms>tide_playback_journal.duration_ms)
        """, (row["id"], now, now, rank, row["ms"], state, outcome, row.get("screen", "unknown"),
              provider, key, track_id, names["artist"], names["title"], events[-1][0], position,
              skipped, interrupted, json.dumps(related, separators=(",", ":")), json.dumps(timeline, separators=(",", ":"))))
        async with conn.execute("""
            UPDATE tide_playback_journal_meta SET last_prune_at=? WHERE id=1 AND last_prune_at<=?
        """, (now, now - 3600)) as prune:
            if prune.rowcount:
                await conn.execute("DELETE FROM tide_playback_journal WHERE first_at<?", (now - _RETENTION,))
        await conn.commit()


_GROUPS = {
    "failed": "state='failed'",
    "skipped": "skipped=1",
    "incomplete": "state='incomplete' OR (state='pending' AND updated_at<=?)",
    "pending": "state='pending' AND updated_at>?",
    "cancelled": "state='cancelled'",
    "slow": "state='successful' AND time_to_position_ms>2000",
    "successful": "state='successful'",
    "interrupted": "interrupted=1",
}
_TIMED_GROUPS = {"incomplete", "pending"}


def _item(row, cutoff):
    result = dict(row)
    if result["state"] == "pending" and result["updated_at"] <= cutoff:
        result.update(state="incomplete", outcome="no_final_report")
    result.pop("updated_at")
    result["timeline"] = json.loads(result["timeline"])
    result["related"] = json.loads(result["related"])
    for item in result["related"]:
        item["reason"] = REASONS.get(item["code"], "См. технический код")
    result["reason"] = REASONS.get(result["outcome"], "Причина не установлена · см. технический код")
    return result


async def query(start, end, *, screen=None, source=None, track="", group=None, limit=15, offset=0, now=None):
    now = int(time.time()) if now is None else now
    start = max(start, now - _RETENTION)
    filters = ["first_at>=?", "first_at<?"]
    args = [start, end]
    for name, value in (("screen", screen), ("source", source)):
        if value:
            filters.append(f"{name}=?")
            args.append(value)
    if track:
        # SQLite's builtin lower() is ASCII-only; a casefold UDF handles Cyrillic too.
        filters.append("instr(casefold(artist || ' ' || title),?) > 0")
        args.append(track.casefold())
    where = " AND ".join(filters)
    cutoff = now - 90
    async with db.get_db(read_only=True) as conn:
        await conn.create_function("casefold", 1, str.casefold, deterministic=True)
        counters = ", ".join(f"SUM(CASE WHEN {sql} THEN 1 ELSE 0 END) AS {key}" for key, sql in _GROUPS.items())
        async with conn.execute("SELECT COUNT(*) AS attempts, " + counters +
                                " FROM tide_playback_journal WHERE " + where,
                                (cutoff, cutoff, *args)) as cursor:
            counts = {key: value or 0 for key, value in dict(await cursor.fetchone()).items()}
        async with conn.execute("SELECT started_at FROM tide_playback_journal_meta WHERE id=1") as cursor:
            started_at = (await cursor.fetchone())[0]
        if group is None:
            items = []
        else:
            expr = _GROUPS[group]
            after = [cutoff] if group in _TIMED_GROUPS else []
            async with conn.execute(f"""
                SELECT first_at,updated_at,duration_ms,state,outcome,screen,source,track_id,recording_key,
                    artist,title,last_stage,time_to_position_ms,skipped,interrupted,related,timeline
                FROM tide_playback_journal WHERE {where} AND ({expr})
                ORDER BY first_at DESC,id LIMIT ? OFFSET ?
            """, (*args, *after, limit, offset)) as cursor:
                items = [_item(row, cutoff) for row in await cursor.fetchall()]
    return {"start_at": start, "end_at": end, "started_at": started_at, "counts": counts, "items": items}


async def daily(start, end):
    report = await query(start, end)
    where = "first_at>=? AND first_at<? AND (state='failed' OR skipped=1 OR interrupted=1 OR state='incomplete' OR (state='pending' AND updated_at<=?))"
    args = (report["start_at"], end, int(time.time()) - 90)
    async with db.get_db(read_only=True) as conn:
        async with conn.execute("SELECT COUNT(DISTINCT recording_key) FROM tide_playback_journal WHERE " + where, args) as cur:
            report["problem_recordings"] = (await cur.fetchone())[0]
        async with conn.execute("""
            SELECT outcome,COUNT(*) AS total FROM tide_playback_journal WHERE """ + where +
            " GROUP BY outcome ORDER BY total DESC,outcome LIMIT 5", args) as cur:
            report["reasons"] = [
                {"code": "no_final_report" if row["outcome"] == "loading" else row["outcome"],
                 "count": row["total"]} for row in await cur.fetchall()
            ]
        async with conn.execute("""
            SELECT MIN(artist) AS artist,MIN(title) AS title,COUNT(*) AS total FROM tide_playback_journal WHERE """
            + where + " AND recording_key IS NOT NULL GROUP BY recording_key ORDER BY total DESC,recording_key LIMIT 5", args) as cur:
            report["recordings"] = [dict(row) for row in await cur.fetchall()]
    return report


def preview_window(now):
    current = datetime.fromtimestamp(now, MOSCOW)
    end = current.replace(hour=5, minute=0, second=0, microsecond=0)
    if current < end:
        end -= timedelta(days=1)
    return int((end-timedelta(days=1)).timestamp()), int(end.timestamp()), int((end+timedelta(days=1)).timestamp())
