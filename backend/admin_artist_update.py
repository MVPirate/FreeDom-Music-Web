"""Metadata refresh for local artist pages, one artist at a time."""

import asyncio
import json
import logging
import re
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

from backend import artist_catalog, artist_import, beta, database as db
from backend.artist_catalog_store import matches_artist_page, metadata_key, split_artist_credits
from backend.parser import get_yandex_client
from yandex_music.exceptions import BadRequestError, NetworkError, NotFoundError

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_artist_updates (
    artist_key TEXT PRIMARY KEY,
    artist_name TEXT NOT NULL,
    artist_id TEXT,
    state TEXT NOT NULL,
    token TEXT,
    lease_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS admin_artist_update_details (
    artist_key TEXT PRIMARY KEY REFERENCES admin_artist_updates(artist_key) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT '',
    candidates TEXT NOT NULL DEFAULT '{}',
    failed_releases TEXT NOT NULL DEFAULT '[]',
    retries INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    cooldown INTEGER NOT NULL DEFAULT 0
);
"""


async def enqueue(*, retry_problematic=False):
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute(
            "SELECT COUNT(*) FROM admin_artist_updates WHERE state IN ('queued','working')"
        ) as cursor:
            pending = (await cursor.fetchone())[0]
        if pending:
            return pending, False
        if retry_problematic:
            await conn.execute("""
                UPDATE admin_artist_update_details SET retries=0, retry_at=0, cooldown=0
                WHERE artist_key IN (SELECT artist_key FROM admin_artist_updates WHERE state IN ('error','manual'))
            """)
            cursor = await conn.execute("""
                UPDATE admin_artist_updates
                SET state = 'queued', token = NULL, lease_until = 0,
                    artist_id = COALESCE((
                        SELECT b.yandex_artist_id FROM artist_catalog_bindings b
                        WHERE b.artist_key = admin_artist_updates.artist_key
                    ), artist_id)
                WHERE state IN ('error', 'manual')
            """)
            await conn.commit()
            return cursor.rowcount, True
        async with conn.execute("SELECT artist_key, artist_name, yandex_artist_id FROM artist_catalog_bindings") as cursor:
            artists = {key: (name, artist_id) for key, name, artist_id in await cursor.fetchall()}
        async with conn.execute("SELECT DISTINCT artist FROM tracks WHERE status='approved'") as cursor:
            for row in await cursor.fetchall():
                for name in split_artist_credits(row[0], artists):
                    if key := metadata_key(name):
                        artists.setdefault(key, (name, None))
        await conn.execute("DELETE FROM admin_artist_updates")
        await conn.executemany("""
            INSERT INTO admin_artist_updates(artist_key,artist_name,artist_id,state) VALUES (?, ?, ?, 'queued')
        """, ((key, name, artist_id) for key, (name, artist_id) in artists.items()))
        await conn.commit()
        return len(artists), True


def confirmed_candidates(artist_key):
    with closing(artist_catalog.connect(Path(db.DB_PATH), False)) as conn:
        keys = set(artist_catalog.load_bindings(conn)) | {artist_key}
        evidence = {}
        for track_id, credit, source_id, credits in conn.execute("""
            SELECT t.id,t.artist,y.source_id,y.credits FROM yandex_recordings y
            JOIN tracks t ON t.id=y.track_id WHERE t.status='approved'
        """):
            if not str(source_id).isdecimal() or not matches_artist_page(credit, artist_key, keys):
                continue
            for artist_id, name in json.loads(credits):
                if str(artist_id).isdecimal() and metadata_key(name) == artist_key:
                    evidence.setdefault(str(artist_id), {})[track_id] = source_id
    return {artist_id: sorted(set(tracks.values())) for artist_id, tracks in evidence.items()}


def refresh_artist(job):
    artist_id = job["artist_id"]
    evidence = {}
    if not artist_id:
        job["stage"] = "Поиск страницы"
        evidence = confirmed_candidates(job["artist_key"])
        if len(evidence) > 1:
            return "manual", "Подтверждённые треки указывают на разные страницы.", evidence
        if evidence:
            artist_id = next(iter(evidence))
        else:
            client = get_yandex_client()
            result = artist_catalog.CatalogSource(client, delay=0.35).request(
                client.search, job["artist_name"], type_="artist", timeout=15,
            )
            candidates = {
                str(artist.id) for artist in getattr(getattr(result, "artists", None), "results", ()) or ()
                if metadata_key(getattr(artist, "name", "")) == job["artist_key"] and str(artist.id).isdecimal()
            }
            for candidate in candidates:
                evidence.setdefault(candidate, [])
            if len(evidence) > 1:
                reason = "Несколько подходящих страниц."
            elif evidence:
                reason = "Страница найдена по имени. Нужен подтверждённый трек."
            else:
                reason = "Поиск не подтвердил страницу."
            return "manual", reason, evidence
    job["stage"] = "Чтение дискографии"
    plan = artist_import.read_plan(artist_id, job["artist_name"], metadata_only=True,
                                   only_releases=set(job.get("failed_releases") or ()))
    job["stage"] = "Сохранение каталога"
    if plan.tracks:
        artist_import.enqueue_plan(plan, metadata_only=True)
    job["failed_releases"] = plan.incomplete
    warning = ""
    if plan.skipped_tracks:
        warning = f"Пропущено неполных записей в дополнительном списке треков: {plan.skipped_tracks}."
    if plan.incomplete:
        reason = "Не удалось получить состав релизов. ID: " + ", ".join(plan.incomplete)
        return "error", f"{reason}. {warning}" if warning else reason, {}
    return "done", warning, {}


def failure_details(job, error):
    # Never write an exception's raw text: provider errors may contain request URLs.
    message = str(error)
    if isinstance(error, NetworkError) and re.search(r"\bHTTP\s+429\b|\(429\):", message):
        return "Яндекс ограничил частоту (HTTP 429).", 180
    if isinstance(error, (NotFoundError, BadRequestError)):
        stage = getattr(error, "catalog_stage", None) or job.get("stage", "Запрос к Яндексу")
        if isinstance(error, NotFoundError):
            return f"{stage}: Яндекс не нашёл запрошенный ресурс (NotFoundError).", 0
        return f"{stage}: {type(error).__name__}.", 0
    if isinstance(error, (NetworkError, TimeoutError, ConnectionError)):
        return "Временная сетевая ошибка.", 30
    reasons = [
        ("Источник вернул неполную страницу", "Неполная страница каталога."),
        ("Источник вернул некорректную пагинацию", "Некорректная пагинация."),
        ("Каталог изменился или вернулся не полностью", "Пагинация изменилась во время обхода."),
        ("Источник вернул неполный состав релиза", "Источник вернул неполный состав релиза."),
        ("Источник не вернул состав релиза", "Источник не вернул состав релиза."),
        ("Источник не вернул запрошенный релиз", "Источник не вернул запрошенный релиз."),
        ("Источник не вернул подтверждённого артиста", "Источник не подтвердил ID артиста."),
        ("Яндекс Музыка вернула пустой каталог", "Яндекс вернул пустые списки релизов и треков."),
        ("Ранее непустая дискография вернулась пустой", "Ранее непустая дискография вернулась пустой."),
        ("Артист уже связан", "Этот ID уже привязан к другой локальной странице."),
        ("ID Яндекс Музыки уже связан", "Этот ID уже привязан к другой локальной странице."),
        ("У этой страницы уже есть другой ID", "У локальной страницы уже есть другой ID Яндекса."),
        ("Некорректный ID в ответе источника", "Источник вернул некорректный ID."),
        ("Источник вернул запись без названия или имени", "Источник вернул запись без названия или имени."),
        ("Яндекс Музыка вернула трек без полных метаданных", "Источник вернул трек без полных метаданных."),
        ("Каталог успел обновиться", "Каталог изменился во время сохранения. Повторите задачу."),
    ]
    for prefix, reason in reasons:
        if message.startswith(prefix):
            release = re.search(r"релиз[а]? (\d+)\b", message)
            return reason + (f" ID релиза: {release[1]}." if release else ""), 0
    if isinstance(error, ValueError):
        if re.fullmatch(r"В каталоге нет пригодных треков\. Пропущено неполных записей: [0-9]+\.", message):
            return message, 0
        if re.fullmatch(r"Запись [0-9]+ повторяется в каталоге\.", message):
            return message, 0
        trace = error.__traceback__
        while trace and trace.tb_next:
            trace = trace.tb_next
        if trace:
            code = trace.tb_frame.f_code
            return f"{job.get('stage', 'Обновление страницы')}: ValueError ({Path(code.co_filename).name}, {code.co_name}, строка {trace.tb_lineno}).", 0
    return f"{job.get('stage', 'Обновление страницы')}: {type(error).__name__}.", 0


async def problems(*, include_warnings=False):
    async with db.get_db() as conn, conn.execute("""
        SELECT a.artist_key,a.artist_name,a.state,d.reason,d.candidates FROM admin_artist_updates a
        LEFT JOIN admin_artist_update_details d ON d.artist_key=a.artist_key
        WHERE a.state IN ('manual','error') OR (? AND a.state='done' AND d.reason != '')
        ORDER BY a.state='done', a.state, a.artist_key
    """, (include_warnings,)) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


def review_token(key, candidates):
    return sha256(f"{key}\n{candidates}".encode()).hexdigest()[:20]


async def choose_artist(name, artist_id, *, expected_token=None):
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        key = name if expected_token else metadata_key(name)
        async with conn.execute("""
            SELECT d.candidates FROM admin_artist_updates a JOIN admin_artist_update_details d USING(artist_key)
            WHERE a.artist_key=? AND a.state='manual'
        """, (key,)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return False
        if expected_token and review_token(key, row[0]) != expected_token:
            return False
        candidates = json.loads(row[0])
        if candidates and artist_id not in candidates:
            return False
        async with conn.execute("""
            SELECT 1 FROM artist_catalog_bindings
            WHERE (artist_key = ? AND yandex_artist_id != ?)
               OR (artist_key != ? AND yandex_artist_id = ?)
        """, (key, artist_id, key, artist_id)) as cursor:
            if await cursor.fetchone():
                return False
        await conn.execute("UPDATE admin_artist_updates SET artist_id=?,state='queued' WHERE artist_key=?",
                           (artist_id, key))
        await conn.execute("DELETE FROM admin_artist_update_details WHERE artist_key=?", (key,))
        await conn.commit()
        return True


async def status():
    async with db.get_db() as conn:
        async with conn.execute("SELECT state, COUNT(*) FROM admin_artist_updates GROUP BY state") as cursor:
            return dict(await cursor.fetchall())


async def claim():
    now = time()
    async with db.get_db() as conn, conn.execute("""
        UPDATE admin_artist_updates SET state='working', token=?, lease_until=?
        WHERE artist_key=(
            SELECT a.artist_key FROM admin_artist_updates a
            LEFT JOIN admin_artist_update_details d USING(artist_key)
            WHERE (a.state='queued' AND COALESCE(d.retry_at,0)<=?)
               OR (a.state='working' AND a.lease_until<=?) ORDER BY a.artist_key LIMIT 1
        ) AND NOT EXISTS (SELECT 1 FROM admin_artist_updates WHERE state='working' AND lease_until>?)
          AND NOT EXISTS (SELECT 1 FROM admin_artist_update_details WHERE cooldown=1 AND retry_at>?)
        RETURNING *
    """, (uuid4().hex, now + 180, now, now, now, now)) as cursor:
        row = await cursor.fetchone()
        await cursor.fetchall()
        details = None
        if row:
            async with conn.execute("SELECT failed_releases FROM admin_artist_update_details WHERE artist_key=?",
                                    (row["artist_key"],)) as detail_cursor:
                details = await detail_cursor.fetchone()
        await conn.commit()
        return dict(row, failed_releases=json.loads(details[0]) if details else []) if row else None


async def run_next():
    job = await claim()
    if not job:
        return False
    work = asyncio.create_task(asyncio.to_thread(refresh_artist, job))
    try:
        while not work.done():
            done, _ = await asyncio.wait({work}, timeout=30)
            if not done:
                async with db.get_db() as conn:
                    await conn.execute("UPDATE admin_artist_updates SET lease_until=? WHERE token=?",
                                       (time() + 180, job["token"]))
                    await conn.commit()
        result, reason, candidates = work.result()
        delay = 0
        if result == "error":
            logger.warning("Admin Update: artist %s: %s", job["artist_key"], reason)
    except Exception as exc:
        reason, delay = failure_details(job, exc)
        logger.warning("Admin Update: artist %s: %s", job["artist_key"], reason)
        candidates = {}
        result = "error"
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute("""
            SELECT COALESCE(d.retries,0) FROM admin_artist_updates a
            LEFT JOIN admin_artist_update_details d USING(artist_key) WHERE a.token=?
        """, (job["token"],)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return True
        retries = row[0]
        retry = bool(delay and retries < 2)
        cooldown = delay == 180
        await conn.execute("""
            INSERT INTO admin_artist_update_details(artist_key,reason,candidates,retries,retry_at,cooldown,failed_releases)
            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(artist_key) DO UPDATE SET
              reason=excluded.reason,candidates=excluded.candidates,retries=excluded.retries,
              retry_at=excluded.retry_at,cooldown=excluded.cooldown,failed_releases=excluded.failed_releases
        """, (job["artist_key"], reason, json.dumps(candidates), retries + retry,
              time() + delay * (retries + 1) if retry or cooldown else 0, cooldown,
              json.dumps(job["failed_releases"])))
        await conn.execute("UPDATE admin_artist_updates SET state=?, token=NULL, lease_until=0 WHERE token=?",
                           ("queued" if retry else result, job["token"]))
        await conn.commit()
    return True


async def worker(uploads):
    from backend.beta_import import has_search_work

    while True:
        try:
            if not beta.downloads_paused(uploads) and not await has_search_work() and await run_next():
                continue
        except Exception:
            logger.exception("Admin Update worker")
        await asyncio.sleep(10)
