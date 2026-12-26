import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import RLock
from time import monotonic
from urllib.parse import urlsplit


PROFILES = {
    "yanix": ("yanixofficial", "Yanix"),
    "og buda": ("ogbudek", "OG Buda"),
    "163onmyneck": ("163onme", "163ONMYNECK"),
}
PILOT_IDS = {"4462686", "5880813", "7194299"}
SEEDS = frozenset({
    ("soundcloud", "1065730321"),
    ("yandex", "30213000"),
    ("yandex", "112892660"),
    ("yandex", "119296541"),
    ("hitmo", "28554623"),
})
SCHEMA = """
CREATE TABLE IF NOT EXISTS playback_quality_confirmations (
    provider TEXT NOT NULL, source_id TEXT NOT NULL, reviewer INTEGER NOT NULL,
    confirmed_at INTEGER NOT NULL DEFAULT (unixepoch()), PRIMARY KEY(provider, source_id)
);
CREATE TABLE IF NOT EXISTS playback_source_exclusions (
    provider TEXT NOT NULL CHECK(provider IN ('soundcloud', 'hitmo', 'yandex')),
    source_id TEXT NOT NULL,
    excluded INTEGER NOT NULL CHECK(excluded IN (0, 1)),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(provider, source_id)
);
CREATE TABLE IF NOT EXISTS playback_source_exclusion_pages (
    provider TEXT NOT NULL,
    source_id TEXT NOT NULL,
    page_url TEXT NOT NULL,
    PRIMARY KEY(provider, source_id, page_url),
    FOREIGN KEY(provider, source_id) REFERENCES playback_source_exclusions(provider, source_id)
);
"""
_lock = RLock()
_snapshot = ("", 0, (SEEDS, frozenset()))


def enabled():
    return os.getenv("PUBLIC_BETA") == "1"


def pilot_artist(track):
    from backend.downloader import split_artists

    names = {name.casefold() for name in split_artists(track.get("artist") or "")}
    ids = {str(artist.get("id")) for artist in track.get("artists") or ()}
    return bool(enabled() and (names.intersection(PROFILES) or ids.intersection(PILOT_IDS)))


def official_profile(page):
    slug = urlsplit(page or "").path.strip("/").split("/", 1)[0].casefold()
    return next((profile for profile in PROFILES.values() if profile[0] == slug), None)


def invalidate():
    global _snapshot
    with _lock:
        _snapshot = (_snapshot[0], 0, _snapshot[2])


def _excluded():
    global _snapshot
    from backend import database

    path = str(database.DB_PATH)
    with _lock:
        current_path, expires, sources = _snapshot
        if current_path == path and expires > monotonic():
            return sources
        try:
            with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True,
                                         timeout=.05)) as conn:
                decisions = conn.execute(
                    "SELECT provider, source_id, excluded FROM playback_source_exclusions"
                ).fetchall()
                pages = frozenset(conn.execute("""
                    SELECT p.provider, p.page_url FROM playback_source_exclusion_pages p
                    JOIN playback_source_exclusions e USING (provider, source_id)
                    WHERE e.excluded=1
                """))
            sources = (SEEDS - {(p, i) for p, i, blocked in decisions if not blocked}) | {
                (p, i) for p, i, blocked in decisions if blocked
            }
            sources = sources, pages
        except sqlite3.Error:
            if current_path != path:
                sources = SEEDS, frozenset()
        _snapshot = (path, monotonic() + 1, sources)
        return sources


def hitmo_disabled():
    return os.getenv("BETA_DISABLE_HITMO") == "1"


def excluded(provider, source_id=None, page=None):
    if provider == "hitmo" and hitmo_disabled():
        return True
    key = str(source_id or "")
    if provider == "hitmo" and not key.isdecimal():
        key = urlsplit(page or key.removeprefix("hitmo:")).path.rstrip("/").rsplit("/", 1)[-1]
    if not enabled():
        # This Hitmo source was already rejected outside the beta before the migration.
        return (provider, key) == ("hitmo", "28554623")
    ids, pages = _excluded()
    return (provider, key) in ids or bool(page and (provider, page.rstrip("/").lower()) in pages)


def cache_revision():
    return hash(_excluded()) if enabled() else None


async def seed(conn):
    if enabled():
        await conn.executemany(
            "INSERT OR IGNORE INTO playback_source_exclusions(provider, source_id, excluded) VALUES (?, ?, 1)",
            sorted(SEEDS),
        )
        invalidate()


async def set_excluded(provider, source_id, blocked, page=None):
    from backend import database

    if not enabled() or provider not in {"soundcloud", "hitmo", "yandex"} or not re.fullmatch(r"[0-9]{1,24}", source_id):
        return False
    if page and (provider != "soundcloud" or not re.fullmatch(
        r"https://soundcloud\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", page
    )):
        return False
    async with database.get_db() as conn:
        await conn.execute("""
            INSERT INTO playback_source_exclusions(provider, source_id, excluded) VALUES (?, ?, ?)
            ON CONFLICT(provider, source_id) DO UPDATE SET excluded=excluded.excluded, updated_at=unixepoch()
        """, (provider, source_id, int(blocked)))
        if page:
            await conn.execute("""
                INSERT OR IGNORE INTO playback_source_exclusion_pages(provider, source_id, page_url)
                VALUES (?, ?, ?)
            """, (provider, source_id, page.rstrip("/").lower()))
        await conn.commit()
    invalidate()
    return True
