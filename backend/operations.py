"""Shared activity counters and proxy maintenance for the bot and Mini App."""
import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone

from backend import database as db

log = logging.getLogger(__name__)
ONLINE_TTL = 45
SCHEMA = """
CREATE TABLE IF NOT EXISTS account_activity (
    telegram_id INTEGER PRIMARY KEY,
    active_at INTEGER NOT NULL,
    visible_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS account_activity_active ON account_activity(active_at);
CREATE INDEX IF NOT EXISTS account_activity_visible ON account_activity(visible_at);
CREATE TABLE IF NOT EXISTS daily_activity_snapshot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    amount INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS proxy_operations (
    key TEXT PRIMARY KEY,
    checked_at INTEGER,
    error TEXT,
    renewal_at INTEGER
);
CREATE TABLE IF NOT EXISTS proxy_reminders (
    key TEXT NOT NULL,
    renewal_at INTEGER NOT NULL,
    hours INTEGER NOT NULL,
    PRIMARY KEY (key, renewal_at, hours)
);
"""


async def mark_activity(telegram_id, *, visible=False, now=None):
    now = int(time.time()) if now is None else now
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT INTO account_activity VALUES (?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                active_at = max(account_activity.active_at, excluded.active_at),
                visible_at = max(account_activity.visible_at, excluded.visible_at)
        """, (telegram_id, now, now if visible else 0))
        await conn.commit()


async def online_count(now=None):
    now = int(time.time()) if now is None else now
    async with db.get_db() as conn, conn.execute(
        "SELECT count(*) FROM account_activity WHERE visible_at > ? AND visible_at > 0",
        (now - ONLINE_TTL,),
    ) as cursor:
        return (await cursor.fetchone())[0]


async def daily_active(now=None):
    now = int(time.time()) if now is None else now
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT INTO daily_activity_snapshot
            SELECT 1, (SELECT count(*) FROM account_activity WHERE active_at > ?), ?
            WHERE NOT EXISTS (SELECT 1 FROM daily_activity_snapshot WHERE updated_at > ?)
            ON CONFLICT(id) DO UPDATE SET amount = excluded.amount, updated_at = excluded.updated_at
        """, (now - 86400, now, now - 3600))
        await conn.commit()
        async with conn.execute("SELECT amount, updated_at FROM daily_activity_snapshot") as cursor:
            total, updated = await cursor.fetchone()
    return {"dau": total, "dau_updated_at": updated}


def configured_proxies():
    from backend.downloader import _load_proxies
    from backend.hitmo_parser import HITMO_PROXY

    result = {}
    if HITMO_PROXY:
        result["hitmo"] = ("Hitmo", HITMO_PROXY)
    for position, url in enumerate(dict.fromkeys(_load_proxies()), 1):
        key = "sc-" + hashlib.sha256(url.encode()).hexdigest()[:24]
        result[key] = (f"SoundCloud №{position}", url)
    return result


def probe_proxy(key, proxy):
    from requests import Session, exceptions
    from backend.hitmo_parser import HEADERS, HITMO_HOSTS, _BLOCK_MARKERS

    if key != "hitmo":
        from backend.downloader import _sc_ydl

        try:
            with _sc_ydl({"proxy": proxy, "quiet": True, "socket_timeout": 5,
                          "retries": 0, "extractor_retries": 0}) as downloader:
                results = downloader.extract_info("scsearch1:music", download=False)
                return None if any((results or {}).get("entries", ())) else "SoundCloud не вернул трек"
        except Exception as error:
            # The extractor can wrap URLs and credentials in exception messages.
            return f"Ошибка SoundCloud ({type(error).__name__})"

    target = HITMO_HOSTS[0] + "/search?q=music"
    try:
        with Session() as session:
            session.trust_env = False
            with session.get(target, headers=HEADERS, proxies={"http": proxy, "https": proxy},
                             timeout=(4, 5), stream=True) as response:
                if not response.ok:
                    return f"HTTP {response.status_code}"
                body = next(response.iter_content(chunk_size=4096), b"").decode(errors="ignore").lower()
                if any(marker in body for marker in _BLOCK_MARKERS):
                    return "Сервис заблокировал запрос"
    except exceptions.Timeout:
        return "Тайм-аут"
    except exceptions.ProxyError:
        return "Подключение через прокси не удалось"
    except (OSError, ValueError, exceptions.RequestException):
        return "Ошибка соединения"
    return None


async def proxy_statuses():
    proxies = configured_proxies()
    async with db.get_db() as conn, conn.execute("SELECT * FROM proxy_operations") as cursor:
        saved = {row["key"]: dict(row) for row in await cursor.fetchall()}
    return [dict(checked_at=None, error=None, renewal_at=None) | saved.get(key, {}) | {"key": key, "name": label}
            for key, (label, _) in proxies.items()]


async def set_deadline(key, renewal_at):
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT INTO proxy_operations(key, renewal_at) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET renewal_at = excluded.renewal_at
        """, (key, renewal_at))
        await conn.commit()


async def check_proxies():
    async def probe(key, url):
        try:
            error = await asyncio.wait_for(asyncio.to_thread(probe_proxy, key, url), 12)
        except TimeoutError:
            error = "Тайм-аут"
        return key, int(time.time()), error

    results = await asyncio.gather(*(probe(key, url) for key, (_, url) in configured_proxies().items()))
    if results:
        async with db.get_db() as conn:
            await conn.executemany("""
                INSERT INTO proxy_operations(key, checked_at, error) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET checked_at = excluded.checked_at, error = excluded.error
            """, results)
            await conn.commit()


async def send_due_reminders(send, now=None):
    now = int(time.time()) if now is None else now
    for proxy in await proxy_statuses():
        deadline = proxy["renewal_at"]
        if deadline is None:
            continue
        remaining = deadline - now
        for hours in (3, 2, 1):
            if not (hours - 1) * 3600 < remaining <= hours * 3600:
                continue
            async with db.get_db() as conn:
                cursor = await conn.execute("""
                    INSERT OR IGNORE INTO proxy_reminders (key, renewal_at, hours)
                    SELECT key, renewal_at, ? FROM proxy_operations WHERE key = ? AND renewal_at = ?
                """, (hours, proxy["key"], deadline))
                await conn.commit()
                claimed = cursor.rowcount == 1
            if claimed:
                due = datetime.fromtimestamp(deadline, timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
                try:
                    await send(f"Прокси {proxy['name']}. Обновите до {due}. Напоминание за {hours} ч.")
                except Exception as error:
                    log.warning("Не удалось отправить напоминание о прокси (%s)", type(error).__name__)


async def worker(send):
    next_probe = 0
    while True:
        try:
            await daily_active()
            await send_due_reminders(send)
            if time.monotonic() >= next_probe:
                await check_proxies()
                next_probe = time.monotonic() + 300
        except Exception as error:
            log.warning("Сбой фоновой проверки (%s)", type(error).__name__)
        await asyncio.sleep(30)
