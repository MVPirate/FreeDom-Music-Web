"""Beta point awards, eligibility and journal classification."""
import json
import os
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe

from backend import beta, database as db
from backend.artist_catalog_store import metadata_key
from backend.beta_import import TIMEZONE

SCHEMA = """
CREATE TABLE IF NOT EXISTS economy_awards (
    kind TEXT NOT NULL, subject TEXT NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
    amount INTEGER NOT NULL CHECK(amount > 0), awarded_at TEXT NOT NULL, evidence TEXT,
    PRIMARY KEY(kind, subject)
);
CREATE INDEX IF NOT EXISTS economy_awards_limits ON economy_awards(kind, user_id, awarded_at);
CREATE TABLE IF NOT EXISTS economy_manual_uploads (
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id), amount INTEGER NOT NULL CHECK(amount IN (5,15)),
    file_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS economy_referrals (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS economy_referral_listens (
    user_id INTEGER NOT NULL REFERENCES economy_referrals(user_id),
    recording TEXT NOT NULL, PRIMARY KEY(user_id, recording)
);
CREATE TABLE IF NOT EXISTS economy_listen_sessions (
    user_id INTEGER PRIMARY KEY REFERENCES economy_referrals(user_id),
    recording TEXT NOT NULL, token TEXT NOT NULL, started_at TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS economy_journal AS
SELECT t.*,
       CASE
         WHEN reason GLOB 'playlist_transfer_*' OR reason GLOB 'sell_playlist_*' THEN 'transfer'
         WHEN reason GLOB 'buy_playlist_*' THEN 'legacy_playlist_debit'
         WHEN amount < 0 THEN 'burn'
         WHEN amount > 0 THEN 'mint'
         ELSE 'zero'
       END AS kind
FROM transactions t;
"""

AWARD_SQL = """
INSERT INTO economy_awards(kind,subject,user_id,amount,awarded_at,evidence)
VALUES (?,?,?,?,?,?) ON CONFLICT(kind,subject) DO NOTHING
"""
LIMIT_SQL = """
SELECT COUNT(*) FROM economy_awards WHERE kind=? AND user_id=? AND awarded_at>=?
"""
LEVEL_SQL = "UPDATE users SET level = CASE " + " ".join(
    f"WHEN xp >= {threshold} THEN '{name}'" for threshold, name in db.LEVEL_THRESHOLDS
) + " ELSE level END WHERE id=?"

THEME_PRICES = {"dark": 0, "light": 50, "blue": 50}
NEW_DECORATION_PRICES = {"vinyl": 80, "neon": 150, "equalizer": 280, "cassette": 450}


def decoration_catalog():
    value = os.getenv("BETA_COSMETICS_TRANSITION_AT", "")
    transition = datetime.fromisoformat(value) if value else None
    if transition is not None and transition.tzinfo is None:
        raise ValueError("BETA_COSMETICS_TRANSITION_AT must include a UTC offset")
    new_prices = transition is not None and datetime.now(timezone.utc) >= transition
    return {key: dict(item, price=NEW_DECORATION_PRICES[key] if new_prices else item["price"])
            for key, item in db.PROFILE_DECORATIONS.items()}


def stamp(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def calendar_bounds(now):
    day = now.astimezone(TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    return stamp(day), stamp(day - timedelta(days=day.weekday()))


async def one(conn, sql, args=()):
    async with conn.execute(sql, args) as rows:
        return await rows.fetchone()


def credit_entries(kind, subject, user_id, amount, awarded_at):
    return (
        (db.POINTS_WITH_XP_SQL, (amount, amount, user_id)),
        ("INSERT INTO transactions(user_id,amount,reason,created_at) VALUES (?,?,?,?)",
         (user_id, amount, f"{kind}:{subject}", awarded_at)),
        (LEVEL_SQL, (user_id,)),
    )


async def award(conn, kind, subject, user_id, amount, now, evidence=None):
    """Call inside an IMMEDIATE transaction alongside the domain change."""
    awarded_at = stamp(now)
    inserted = await conn.execute(AWARD_SQL, (kind, str(subject), user_id, amount, awarded_at, evidence))
    if inserted.rowcount:
        for sql, args in credit_entries(kind, subject, user_id, amount, awarded_at):
            await conn.execute(sql, args)
    return bool(inserted.rowcount)


async def manual_candidate(conn, track_id):
    return await one(conn, """
        SELECT m.user_id,m.amount,t.artist,t.title,t.file_path
        FROM economy_manual_uploads m JOIN tracks t ON t.id=m.track_id
        WHERE t.id=? AND t.status='pending' AND t.file_hash=m.file_hash
          AND t.uploaded_by=m.user_id AND t.import_source='telegram' AND t.source='telegram'
          AND t.source_url IS NULL AND t.file_path IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM external_track_sources WHERE track_id=t.id)
          AND NOT EXISTS (SELECT 1 FROM yandex_recordings WHERE track_id=t.id)
        """, (track_id,))


async def approve_manual_upload(conn, candidate, track_id, admin_id, now):
    if (await one(conn, LIMIT_SQL, ("manual_upload", candidate["user_id"], calendar_bounds(now)[0])))[0] >= 3:
        return False
    return await award(conn, "manual_upload", recording_identity(candidate["artist"], candidate["title"]),
                       candidate["user_id"], candidate["amount"], now, f"{track_id}:{admin_id}")


async def enroll_referral(telegram_id, referrer_tg_id):
    """Attribute a first /start before admission can defer the welcome flow."""
    if telegram_id == referrer_tg_id:
        return False
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        referrer = await one(conn, "SELECT id FROM users WHERE telegram_id=?", (referrer_tg_id,))
        if not referrer:
            return False
        created = await conn.execute(
            "INSERT INTO users(telegram_id,referrer_id) VALUES (?,?) ON CONFLICT(telegram_id) DO NOTHING",
            (telegram_id, referrer["id"]),
        )
        if not created.rowcount:
            return False
        await conn.execute("INSERT INTO economy_referrals VALUES (?,CURRENT_TIMESTAMP)", (created.lastrowid,))
        await conn.commit()
        return True


async def active_referral(conn, user_id, now):
    referral = await one(conn, """
        SELECT r.started_at,u.referrer_id,u.telegram_id,a.admitted_at
        FROM economy_referrals r JOIN users u ON u.id=r.user_id
        LEFT JOIN beta_admission a ON a.telegram_id=u.telegram_id
        WHERE r.user_id=? AND u.referrer_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM economy_awards WHERE kind='referral' AND subject=CAST(r.user_id AS TEXT))
        """, (user_id,))
    if not referral:
        return None
    started = datetime.fromisoformat(referral["started_at"]).replace(tzinfo=timezone.utc)
    if beta.admission_required() and not beta.preinvited(referral["telegram_id"]):
        if referral["admitted_at"] is None:
            return None
        started = max(started, datetime.fromtimestamp(referral["admitted_at"], timezone.utc))
    if now < started + timedelta(days=14):
        return {"started_at": stamp(started), "referrer_id": referral["referrer_id"]}
    return None


async def activate_referral(conn, user_id, now):
    referral = await active_referral(conn, user_id, now)
    if not referral:
        return
    listens = await one(conn, "SELECT COUNT(*) FROM economy_referral_listens WHERE user_id=?", (user_id,))
    if listens[0] < 10:
        return
    async with conn.execute("""
        SELECT created_at FROM transactions
        WHERE user_id=? AND reason='daily_bonus' AND created_at>=? AND created_at<?
        """, (user_id, referral["started_at"], stamp(now + timedelta(seconds=1)))) as rows:
        dates = {datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc).astimezone(TIMEZONE).date()
                 for row in await rows.fetchall()}
    if len(dates) < 3:
        return
    referrer_id = referral["referrer_id"]
    count = await one(conn, """
        SELECT COUNT(*),COUNT(CASE WHEN created_at>? THEN 1 END)
        FROM transactions WHERE user_id=? AND amount>0
          AND (reason GLOB 'referral_from_[0-9]*' OR reason GLOB 'referral:[0-9]*')
        """, (stamp(now - timedelta(days=30)), referrer_id))
    if count[0] >= 20 or count[1] >= 5:
        return
    if await award(conn, "referral", user_id, referrer_id, 60, now):
        await conn.execute("UPDATE users SET referrals_count=referrals_count+1 WHERE id=?", (referrer_id,))


def recording_identity(artist, title):
    return json.dumps([metadata_key(artist), metadata_key(title)], ensure_ascii=False)


async def is_manual_candidate(track_id):
    async with db.get_db() as conn:
        return bool(await manual_candidate(conn, track_id))


async def referral_listening(user_id):
    async with db.get_db() as conn:
        return bool(await active_referral(conn, user_id, datetime.now(timezone.utc)))


async def start_listen(user_id, recording):
    now = datetime.now(timezone.utc)
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if not await active_referral(conn, user_id, now):
            return None
        token = token_urlsafe(24)
        await conn.execute("""
            INSERT INTO economy_listen_sessions VALUES (?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET recording=excluded.recording,token=excluded.token,
                                               started_at=excluded.started_at
            """, (user_id, recording, token, stamp(now)))
        await conn.commit()
        return token


async def finish_listen(user_id, token):
    now = datetime.now(timezone.utc)
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if not await active_referral(conn, user_id, now):
            return False
        session = await one(conn, """
            SELECT recording FROM economy_listen_sessions
            WHERE user_id=? AND token=? AND ? >= datetime(started_at,'+30 seconds')
              AND ? < datetime(started_at,'+2 hours')
            """, (user_id, token, stamp(now), stamp(now)))
        if not session:
            return False
        await conn.execute("DELETE FROM economy_listen_sessions WHERE user_id=?", (user_id,))
        await conn.execute("INSERT OR IGNORE INTO economy_referral_listens VALUES (?,?)", (user_id, session[0]))
        await activate_referral(conn, user_id, now)
        await conn.commit()
        return True


async def weekly_playlist(playlist_id, admin_id):
    now = datetime.now(timezone.utc)
    _, week = calendar_bounds(now)
    cutoff = stamp(datetime.fromisoformat(week).replace(tzinfo=timezone.utc) - timedelta(weeks=3))
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        row = await one(conn, """
            SELECT p.user_id FROM user_playlists p WHERE p.id=? AND p.is_public=1
              AND p.original_playlist_id IS NULL AND (SELECT COUNT(DISTINCT pt.track_id)
                FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id AND t.status='approved'
                WHERE pt.playlist_id=p.id)>=15
            """, (playlist_id,))
        if not row:
            raise ValueError("Нужен публичный авторский плейлист с 15 разными одобренными треками.")
        subject = f"{week[:10]}:{playlist_id}"
        if await one(conn, "SELECT 1 FROM economy_awards WHERE kind='weekly_playlist' AND subject=?", (subject,)):
            return False
        if (await one(conn, """
            SELECT COUNT(*) FROM economy_awards WHERE kind='weekly_playlist' AND awarded_at>=?
            """, (week,)))[0] >= 3:
            raise ValueError("На этой неделе уже выбраны 3 победителя.")
        if (await one(conn, LIMIT_SQL, ("weekly_playlist", row["user_id"], cutoff)))[0]:
            raise ValueError("Автор уже побеждал в текущем четырёхнедельном периоде.")
        paid = await award(conn, "weekly_playlist", subject, row["user_id"], 100, now, str(admin_id))
        await conn.commit()
        return paid


async def beta_help(telegram_id, subject, kind, evidence, admin_id):
    now = datetime.now(timezone.utc)
    _, week = calendar_bounds(now)
    amount = {"bug": 30, "suggestion": 50}[kind]
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        user = await one(conn, "SELECT id FROM users WHERE telegram_id=?", (telegram_id,))
        if not user:
            raise ValueError("Пользователь не найден.")
        if await one(conn, "SELECT 1 FROM economy_awards WHERE kind='beta_help' AND subject=?", (subject,)):
            return False
        total = await one(conn, """
            SELECT COALESCE(SUM(amount),0) FROM economy_awards
            WHERE kind='beta_help' AND user_id=? AND awarded_at>=?
            """, (user["id"], week))
        if total[0] + amount > 150:
            raise ValueError("Превышен недельный лимит помощи с бетой.")
        paid = await award(conn, "beta_help", subject, user["id"], amount, now,
                           f"{admin_id}:{kind}:{evidence}")
        await conn.commit()
        return paid
