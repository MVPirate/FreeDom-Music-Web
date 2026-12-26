"""Public beta settings and feedback shared by the API and bot."""

import asyncio
import os
import shutil
import tempfile
from pathlib import Path
from time import time
from uuid import UUID

from backend import database as db
from backend.config import ADMIN_ID, test_registration_reset_allowed


SCHEMA = """
CREATE TABLE IF NOT EXISTS beta_admission (
    telegram_id INTEGER PRIMARY KEY,
    requested_at REAL NOT NULL,
    admitted_at REAL
);
CREATE INDEX IF NOT EXISTS beta_admission_pending
    ON beta_admission(requested_at, telegram_id) WHERE admitted_at IS NULL;
CREATE TABLE IF NOT EXISTS beta_admission_notifications (
    telegram_id INTEGER PRIMARY KEY REFERENCES beta_admission(telegram_id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS beta_admission_queue_notification
    AFTER INSERT ON beta_admission
    BEGIN
        INSERT INTO beta_admission_notifications(telegram_id) VALUES (NEW.telegram_id);
    END;
CREATE TABLE IF NOT EXISTS beta_auto_admission_notifications (
    telegram_id INTEGER PRIMARY KEY REFERENCES beta_admission(telegram_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS support_contact (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    telegram_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS beta_feedback (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    text TEXT NOT NULL,
    created REAL NOT NULL,
    UNIQUE (user_id, request_id)
);
CREATE INDEX IF NOT EXISTS beta_feedback_rate ON beta_feedback(user_id, created);
CREATE TABLE IF NOT EXISTS beta_link_checks (
    user_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    requested REAL NOT NULL,
    lease_until REAL NOT NULL,
    batch_id TEXT,
    PRIMARY KEY (user_id, url, requested)
);
CREATE INDEX IF NOT EXISTS beta_link_check_lease ON beta_link_checks(lease_until);
CREATE TABLE IF NOT EXISTS beta_import_destinations (
    preview_id TEXT NOT NULL REFERENCES mini_playlist_imports(id) ON DELETE CASCADE,
    destination TEXT NOT NULL,
    batch_id TEXT NOT NULL REFERENCES mini_playlist_imports(id) ON DELETE CASCADE,
    PRIMARY KEY (preview_id, destination)
);
CREATE TABLE IF NOT EXISTS beta_offline_quota (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (user_id, track_id)
);
CREATE TABLE IF NOT EXISTS beta_offline_sends (
    topic_id INTEGER NOT NULL REFERENCES telegram_topics(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL,
    PRIMARY KEY (topic_id, track_id)
);
CREATE TABLE IF NOT EXISTS beta_offline_pending (
    topic_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    PRIMARY KEY (topic_id, track_id),
    FOREIGN KEY (topic_id, track_id) REFERENCES beta_offline_sends(topic_id, track_id) ON DELETE CASCADE
);
"""

AUTO_ADMISSION_LIMIT = 100
OFFLINE_DAY_LIMIT = 100
OFFLINE_BETA_LIMIT = 500
FEEDBACK_MAX_LENGTH = 2000
FEEDBACK_PER_HOUR = 5
admission_write_lock = asyncio.Lock()


def enabled():
    return os.getenv("PUBLIC_BETA", "0") == "1"


def admin_only():
    return enabled() and os.getenv("BETA_ADMIN_ONLY", "0") == "1"


def search_enabled():
    return enabled() and os.getenv("BETA_AUDIO_SEARCH", "0") == "1"


ADMISSION_MESSAGE = "Закрытая бета. Запишитесь через /start, приглашения выдаём волнами."


def admission_required():
    return enabled() and os.getenv("BETA_INVITE_ONLY", "0") == "1"


def preinvited(telegram_id):
    return telegram_id == ADMIN_ID or str(telegram_id) in {
        part.strip() for part in os.getenv("BETA_INVITE_IDS", "").split(",")
    }


async def admission_record(conn, telegram_id):
    async with conn.execute(
        "SELECT admitted_at FROM beta_admission WHERE telegram_id = ?", (telegram_id,),
    ) as cursor:
        return await cursor.fetchone()


async def admission_status(telegram_id):
    if admin_only():
        return "admitted" if ADMIN_ID and telegram_id == ADMIN_ID else "maintenance"
    if not admission_required() or preinvited(telegram_id):
        return "admitted"
    if telegram_id is None:
        return "open_telegram"
    async with db.get_db() as conn:
        row = await admission_record(conn, telegram_id)
    if row is None:
        return "not_requested"
    return "admitted" if row["admitted_at"] is not None else "waiting"


async def stream_admitted(user_id):
    if admin_only():
        account = await db.get_user_by_internal_id(user_id)
        return bool(ADMIN_ID and account and account["telegram_id"] == ADMIN_ID)
    if not admission_required():
        return True
    async with db.get_db() as conn, conn.execute("""
        SELECT u.telegram_id, a.admitted_at FROM users u
        LEFT JOIN beta_admission a USING (telegram_id) WHERE u.id = ?
    """, (user_id,)) as cursor:
        row = await cursor.fetchone()
    return bool(row and (row["admitted_at"] is not None or preinvited(row["telegram_id"])))


async def request_admission(telegram_id, *, subscription_confirmed=False):
    if admin_only():
        return await admission_status(telegram_id)
    if not admission_required() or preinvited(telegram_id):
        return "admitted"
    # Keep a burst of new registrations from opening competing SQLite writers.
    async with admission_write_lock:
        async with db.get_db() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await admission_record(conn, telegram_id)
            if row is None:
                await conn.execute("""
                    INSERT OR IGNORE INTO beta_admission(telegram_id, requested_at) VALUES (?, ?)
                """, (telegram_id, time()))
            admitted = row is not None and row["admitted_at"] is not None
            if subscription_confirmed and not admitted:
                preinvites = {
                    int(value) for raw in os.getenv("BETA_INVITE_IDS", "").split(",")
                    if (value := raw.strip()).isascii() and value.isdecimal() and len(value) <= 16
                }
                async with conn.execute(
                    "SELECT telegram_id FROM beta_admission WHERE admitted_at IS NOT NULL"
                ) as cursor:
                    occupied = preinvites | {entry[0] async for entry in cursor}
                occupied.discard(ADMIN_ID)
                if len(occupied) < AUTO_ADMISSION_LIMIT:
                    await conn.execute(
                        "UPDATE beta_admission SET admitted_at=? WHERE telegram_id=?",
                        (time(), telegram_id),
                    )
                    await conn.execute(
                        "INSERT INTO beta_auto_admission_notifications VALUES (?)", (telegram_id,),
                    )
                    await conn.execute(
                        "DELETE FROM beta_admission_notifications WHERE telegram_id=?", (telegram_id,),
                    )
                    admitted = True
            await conn.commit()
    return "admitted" if admitted else "waiting"


async def reset_test_admission(telegram_id):
    async with admission_write_lock, db.get_db() as conn:
        if not test_registration_reset_allowed(telegram_id):
            return False
        # The notification is removed by the foreign key cascade.
        await conn.execute("DELETE FROM beta_admission WHERE telegram_id=?", (telegram_id,))
        await conn.commit()
        return True


async def pending_admission():
    async with db.get_db() as conn, conn.execute("""
        SELECT telegram_id, COUNT(*) OVER () AS total FROM beta_admission
        WHERE admitted_at IS NULL ORDER BY requested_at, telegram_id LIMIT 10
    """) as cursor:
        pending = await cursor.fetchall()
    return ([row["telegram_id"] for row in pending], pending[0]["total"] if pending else 0)


async def support_id():
    async with db.get_db() as conn, conn.execute("SELECT telegram_id FROM support_contact") as cursor:
        row = await cursor.fetchone()
        return row[0] if row else None


async def set_support(telegram_id):
    async with db.get_db() as conn:
        await conn.execute(
            "INSERT INTO support_contact VALUES (1, ?) "
            "ON CONFLICT(slot) DO UPDATE SET telegram_id=excluded.telegram_id", (telegram_id,),
        )
        await conn.commit()


async def next_auto_admission_notice():
    async with db.get_db() as conn, conn.execute(
        "SELECT telegram_id FROM beta_auto_admission_notifications ORDER BY rowid LIMIT 1"
    ) as cursor:
        row = await cursor.fetchone()
        return row[0] if row else None


async def next_admission_notice():
    async with db.get_db() as conn, conn.execute("""
        SELECT a.telegram_id FROM beta_admission_notifications n
        JOIN beta_admission a USING (telegram_id)
        ORDER BY a.requested_at, a.telegram_id LIMIT 1
    """) as cursor:
        row = await cursor.fetchone()
    return row[0] if row else None


async def finish_admission_notice(telegram_id, *, automatic=False):
    table = "beta_auto_admission_notifications" if automatic else "beta_admission_notifications"
    async with db.get_db() as conn:
        await conn.execute(f"DELETE FROM {table} WHERE telegram_id = ?", (telegram_id,))
        await conn.commit()


async def admit_wave(first_id, size):
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute("""
            SELECT telegram_id FROM beta_admission WHERE admitted_at IS NULL
            ORDER BY requested_at, telegram_id LIMIT ?
        """, (size,)) as cursor:
            ids = [row[0] for row in await cursor.fetchall()]
        if not ids or ids[0] != first_id:
            return []
        await conn.executemany("UPDATE beta_admission SET admitted_at=? WHERE telegram_id=?",
                               ((time(), telegram_id) for telegram_id in ids))
        await conn.commit()
    return ids


def offline_pilot_ids():
    return tuple(int(part) for value in os.getenv("BETA_OFFLINE_PILOT_IDS", "").split(",")
                 if (part := value.strip()).isascii() and part.isdecimal())


def offline_allowed(telegram_id):
    return not enabled() or telegram_id in offline_pilot_ids()


def pause_marker():
    return Path(db.DB_PATH).resolve().parent / "pause-downloads"


def downloads_paused(*paths):
    marker = pause_marker()
    if marker.exists():
        return True
    if not enabled():
        return False
    minimum_free = 2 * 1024 ** 3
    try:
        return any(shutil.disk_usage(path).free < minimum_free for path in
                   (*paths, marker.parent, tempfile.gettempdir()))
    except OSError:
        return True


class FeedbackError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


async def submit_feedback(user_id, request_id, message):
    try:
        request_id = str(UUID(request_id))
    except ValueError as exc:
        raise FeedbackError("Не удалось распознать отправку. Попробуйте ещё раз.") from exc
    message = message.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not 10 <= len(message) <= FEEDBACK_MAX_LENGTH:
        raise FeedbackError(f"В обращении должно быть от 10 до {FEEDBACK_MAX_LENGTH} символов.")
    if any(ord(char) < 32 and char not in "\n\t" for char in message):
        raise FeedbackError("Удалите управляющие символы из обращения.")

    now = time()
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute(
            "SELECT text FROM beta_feedback WHERE user_id = ? AND request_id = ?", (user_id, request_id)
        ) as cursor:
            previous = await cursor.fetchone()
        if previous:
            if previous["text"] != message:
                raise FeedbackError("Эта отправка уже сохранена с другим текстом.", 409)
            return
        async with conn.execute(
            "SELECT COUNT(*) FROM beta_feedback WHERE user_id = ? AND created > ?", (user_id, now - 3600)
        ) as cursor:
            count = (await cursor.fetchone())[0]
        if count >= FEEDBACK_PER_HOUR:
            raise FeedbackError("За час можно отправить до пяти обращений. Попробуйте позже.", 429)
        await conn.execute(
            "INSERT INTO beta_feedback(user_id, request_id, text, created) VALUES (?, ?, ?, ?)",
            (user_id, request_id, message, now),
        )
        await conn.commit()


async def feedback_export():
    async with db.get_db() as conn, conn.execute("""
        SELECT u.telegram_id, f.text FROM beta_feedback f JOIN users u ON u.id = f.user_id
        ORDER BY f.id
    """) as cursor:
        lines = [f"{row['telegram_id']} — {row['text'].replace(chr(10), chr(10) + '    ')}"
                 async for row in cursor]
    return ("\n\n".join(lines) + "\n" if lines else "Обращений пока нет.\n").encode("utf-8")
