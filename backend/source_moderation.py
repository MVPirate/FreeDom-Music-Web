
import json
import re
import secrets
from time import time
from urllib.parse import urlsplit

from backend import database as db, playback_source_policy as policy

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_moderation_tickets (
  reviewer INTEGER NOT NULL, recording_id TEXT NOT NULL, token TEXT NOT NULL UNIQUE,
  provider TEXT NOT NULL, source_id TEXT NOT NULL, page TEXT NOT NULL,
  recording TEXT NOT NULL, expires INTEGER NOT NULL,
  PRIMARY KEY(reviewer,recording_id)
);
CREATE INDEX IF NOT EXISTS idx_source_moderation_expires ON source_moderation_tickets(expires);
CREATE TABLE IF NOT EXISTS source_moderation_labels (
  provider TEXT NOT NULL, source_id TEXT NOT NULL, recording TEXT NOT NULL,
  PRIMARY KEY(provider,source_id)
);
CREATE TABLE IF NOT EXISTS source_moderation_verdicts (
  reviewer INTEGER NOT NULL, provider TEXT NOT NULL, source_id TEXT NOT NULL,
  verdict TEXT NOT NULL, created_at INTEGER NOT NULL,
  PRIMARY KEY(reviewer,provider,source_id,verdict)
);
"""


class StaleReview(Exception):
    pass


def public_page(provider, value):
    """Only known canonical public track pages, never delivery URLs or credentials."""
    if not value:
        return None
    try:
        page = urlsplit(value)
        if page.scheme != "https" or page.username or page.password or page.port is not None:
            return None
    except ValueError:
        return None
    host = page.hostname
    if provider == "soundcloud" and host == "soundcloud.com" and re.fullmatch(
        r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", page.path
    ):
        return "https://soundcloud.com" + page.path.rstrip("/")
    if provider == "hitmo" and host in {"hitmo.co", "ru.hitmoxx.net", "ru.hitmox.net"} and re.fullmatch(
        r"/(?:track|song)/[A-Za-z0-9_/-]+", page.path
    ):
        return f"https://{host}{page.path.rstrip('/')}"
    return None


def label(track):
    result = {key: track[key] for key in ("artist", "title", "duration", "version", "id",
              "duration_ms", "explicit", "provider", "source_id", "isrc", "yandex_track_id")
              if key in track}
    url, provider = track.get("url"), track.get("provider")
    if provider == "yandex" and url and re.fullmatch(
        r"https://music\.yandex\.ru/(?:album/[0-9]+/)?track/[0-9]+/?", url
    ):
        result["url"] = url
    elif url and public_page(provider, url) == url.rstrip("/"):
        result["url"] = url
    else:
        result["url"] = None
    return result


def exclusion_label(row):
    raw = row.pop("recording_json", None)
    if raw:
        try:
            recording = json.loads(raw)
            row.update({key: recording.get(key) for key in ("artist", "title", "duration", "version")})
        except (ValueError, AttributeError):
            pass
    row["reason"] = "Версия исключена правилами проверки или администратором"
    return row


async def issue(reviewer, recording_id, track, provider, source_id, page):
    now = int(time())
    token = secrets.token_urlsafe(27)
    payload = json.dumps(label(track), ensure_ascii=False)
    async with db.get_db() as conn:
        await conn.execute("DELETE FROM source_moderation_tickets WHERE expires < ?", (now,))
        await conn.execute("""
            INSERT INTO source_moderation_tickets VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(reviewer,recording_id) DO UPDATE SET token=excluded.token,
              provider=excluded.provider,source_id=excluded.source_id,page=excluded.page,
              recording=excluded.recording,expires=excluded.expires
        """, (reviewer, recording_id, token, provider, source_id, page, payload, now+900))
        await conn.execute("INSERT OR IGNORE INTO source_moderation_labels VALUES(?,?,?)",
                           (provider, source_id, payload))
        await conn.commit()
    return token


async def record(reviewer, token, verdict):
    now = int(time())
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute(
            """SELECT recording_id,provider,source_id,page,recording FROM source_moderation_tickets
               WHERE reviewer=? AND token=? AND expires>=?""", (reviewer, token, now)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or policy.excluded(row["provider"], row["source_id"], row["page"]):
            raise StaleReview()
        written = await conn.execute("INSERT OR IGNORE INTO source_moderation_verdicts VALUES(?,?,?,?,?)",
                                     (reviewer, row["provider"], row["source_id"], verdict, now))
        if written.rowcount and verdict in {"has_bleeps", "review"}:
            await conn.execute("""
                INSERT INTO external_playback (id, recording, pending) VALUES(?,?,1)
                ON CONFLICT(id) DO UPDATE SET pending=1""", (row["recording_id"], row["recording"]))
            await conn.execute("""
                INSERT INTO external_recording_suggestions (recording_id,provider,page_url,reason)
                VALUES (?,?,?,'admin_review') ON CONFLICT(recording_id,page_url)
                DO UPDATE SET reason=excluded.reason""", (row["recording_id"], row["provider"], row["page"]))
        await conn.commit()
