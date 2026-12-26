"""Short-lived search results; independent of playback confirmation and media URLs."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from sqlite3 import OperationalError
from time import time

from backend import database as db, playback_diagnostics as diag
from backend.artist_catalog_store import metadata_key


TTL_SECONDS = 24 * 60 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS search_cache (
    artist_key TEXT NOT NULL,
    title_key TEXT NOT NULL,
    duration_key INTEGER NOT NULL,
    scope TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('soundcloud', 'hitmo')),
    source_id TEXT NOT NULL,
    page_url TEXT NOT NULL,
    cover_url TEXT,
    duration INTEGER NOT NULL,
    format TEXT NOT NULL CHECK (format IN ('mp3', 'hls')),
    recorded_at REAL NOT NULL,
    PRIMARY KEY (artist_key, title_key, duration_key, scope, provider)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS search_cache_age ON search_cache(recorded_at);
CREATE TABLE IF NOT EXISTS search_cache_generations (
    artist_key TEXT NOT NULL,
    title_key TEXT NOT NULL,
    duration_key INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    PRIMARY KEY (artist_key, title_key, duration_key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS search_cache_track_edits (
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    duration INTEGER NOT NULL,
    PRIMARY KEY (artist, title, duration)
) WITHOUT ROWID;
"""

_KEY_WHERE = "artist_key=? AND title_key=? AND duration_key=?"
_EDIT_FIELDS = ("artist", "title", "duration", "original_duration", "version_note",
                "media_revision", "source", "source_url", "status")


async def migrate(conn):
    """Use plain SQLite triggers so bot, API, and synchronous edits all participate."""
    await conn.executescript(SCHEMA)
    async with conn.execute("PRAGMA table_info(tracks)") as cursor:
        columns = {row["name"] for row in await cursor.fetchall()}
    if not {"artist", "title", "duration"} <= columns:
        return
    fields = [name for name in _EDIT_FIELDS if name in columns]
    changed = " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in fields)
    event = """
        INSERT INTO search_cache_track_edits(artist, title, duration)
        VALUES (OLD.artist, OLD.title, OLD.duration)
        ON CONFLICT(artist, title, duration) DO NOTHING;
    """
    await conn.execute("BEGIN IMMEDIATE")
    for operation, when in (
        (f"UPDATE OF {', '.join(fields)}", f"OLD.duration > 0 AND ({changed})"),
        ("DELETE", "OLD.duration > 0"),
    ):
        label = "update" if operation.startswith("UPDATE") else "delete"
        await conn.execute(f"DROP TRIGGER IF EXISTS search_cache_track_{label}")
        await conn.execute(f"""
            CREATE TRIGGER search_cache_track_{label}
            AFTER {operation} ON tracks WHEN OLD.artist IS NOT NULL AND OLD.title IS NOT NULL AND ({when})
            BEGIN {event} END
        """)
    await conn.commit()


def key(track):
    artist = metadata_key(track["artist"])
    title = metadata_key(track["title"])
    duration = track["duration"]
    if not artist or not title or not isinstance(duration, (int, float)) or not 0 < duration < 2**31:
        return None
    seconds = round(duration)
    return (artist, title, seconds) if seconds else None


@dataclass(frozen=True)
class Snapshot:
    key: tuple[str, str, int]
    generation: int


@dataclass(frozen=True)
class Cached:
    provider: str
    source_id: str
    page_url: str
    cover_url: str | None
    duration: int
    format: str = "mp3"
    recorded_at: float | None = None


async def _generation(conn, lookup_key):
    async with conn.execute(
        f"SELECT generation FROM search_cache_generations WHERE {_KEY_WHERE}", lookup_key
    ) as cursor:
        row = await cursor.fetchone()
    return row[0] if row else 0


async def _invalidate_keys(conn, keys):
    if not keys:
        return
    await conn.executemany("""
        INSERT INTO search_cache_generations(artist_key, title_key, duration_key, generation)
        VALUES (?, ?, ?, 1)
        ON CONFLICT(artist_key, title_key, duration_key) DO UPDATE SET generation = generation + 1
    """, keys)
    await conn.executemany(f"DELETE FROM search_cache WHERE {_KEY_WHERE}", keys)


async def _has_track_edits(conn):
    async with conn.execute("SELECT 1 FROM search_cache_track_edits LIMIT 1") as cursor:
        return await cursor.fetchone() is not None


async def _apply_track_edits(conn):
    # A SQLite writer lock prevents a change from slipping between the guard and an upsert.
    # Canonicalize OLD metadata with precisely the same Unicode normalization as lookups.
    async with conn.execute("SELECT artist, title, duration FROM search_cache_track_edits") as cursor:
        edits = {key(row) for row in await cursor.fetchall()}
    if edits:
        edits.discard(None)
        await _invalidate_keys(conn, edits)
        await conn.execute("DELETE FROM search_cache_track_edits")


@asynccontextmanager
async def _view():
    async with db.get_db(read_only=True) as conn:
        await conn.execute("BEGIN")
        if not await _has_track_edits(conn):
            yield conn
            return
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await _apply_track_edits(conn)
        yield conn
        await conn.commit()


async def _current_library_card(conn, track):
    if track.get("provider") != "library":
        return True
    track_id, _, revision = str(track.get("source_id") or "").partition(":")
    if not track_id.isdecimal() or not revision.isdecimal():
        return False
    async with conn.execute("""
        SELECT artist, title, duration, media_revision FROM tracks WHERE id=? AND status='approved'
    """, (int(track_id),)) as cursor:
        row = await cursor.fetchone()
    return (row is not None and row["media_revision"] == int(revision)
            and all(row[name] == track.get(name) for name in ("artist", "title", "duration")))


async def begin(track):
    """Capture the invalidation generation before any cacheable provider work begins."""
    lookup_key = key(track)
    if lookup_key is None:
        return None
    try:
        async with _view() as conn:
            if await _current_library_card(conn, track):
                return Snapshot(lookup_key, await _generation(conn, lookup_key))
    except OperationalError:
        diag.mark("search_cache", "storage_unavailable")
    return None


async def is_current(snapshot):
    """False means invalidated, while None means the cache could not answer."""
    if snapshot is None:
        return None
    try:
        async with _view() as conn:
            return await _generation(conn, snapshot.key) == snapshot.generation
    except OperationalError:
        diag.mark("search_cache", "storage_unavailable")
        return None


async def read(snapshot, scope=""):
    if snapshot is None:
        return {}
    try:
        async with _view() as conn:
            if await _generation(conn, snapshot.key) != snapshot.generation:
                return {}
            async with conn.execute(f"""
                SELECT provider, source_id, page_url, cover_url, duration, format, recorded_at
                FROM search_cache WHERE {_KEY_WHERE} AND scope=? AND recorded_at>?
            """, (*snapshot.key, scope, time() - TTL_SECONDS)) as cursor:
                return {row["provider"]: Cached(*row) for row in await cursor.fetchall()}
    except OperationalError:
        diag.mark("search_cache", "storage_unavailable")
        return {}


async def store(snapshot, entries, scope=""):
    """Atomically persist a batch of already-validated results if the snapshot is still current."""
    if snapshot is None:
        return False
    now = time()
    entries = [(entry, now if entry.recorded_at is None else entry.recorded_at) for entry in entries]
    fresh = [
        (*snapshot.key, scope, entry.provider, str(entry.source_id), entry.page_url, entry.cover_url,
         entry.duration, entry.format, recorded_at)
        for entry, recorded_at in entries
        if now - TTL_SECONDS < recorded_at
    ]
    if not fresh:
        return False
    try:
        async with db.get_db() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await _apply_track_edits(conn)
            current = await _generation(conn, snapshot.key) == snapshot.generation
            if current:
                await conn.execute("DELETE FROM search_cache WHERE recorded_at <= ?", (now - TTL_SECONDS,))
                await conn.executemany("""
                    INSERT INTO search_cache
                        (artist_key, title_key, duration_key, scope, provider, source_id, page_url,
                         cover_url, duration, format, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(artist_key, title_key, duration_key, scope, provider) DO UPDATE SET
                        source_id=excluded.source_id, page_url=excluded.page_url, cover_url=excluded.cover_url,
                        duration=excluded.duration, format=excluded.format, recorded_at=excluded.recorded_at
                    WHERE excluded.recorded_at >= search_cache.recorded_at
                """, fresh)
            await conn.commit()
            return current
    except OperationalError:
        diag.mark("search_cache", "storage_unavailable")
        return False


async def invalidate_search_cache(track_id, *, _conn=None, _edited=False):
    """Invalidate a library track, or consume its OLD key inside an existing edit."""
    if _conn is None:
        async with db.get_db() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await invalidate_search_cache(track_id, _conn=conn)
            await conn.commit()
        return
    await _apply_track_edits(_conn)
    if not _edited:
        async with _conn.execute(
            "SELECT artist, title, duration FROM tracks WHERE id=?", (track_id,)
        ) as cursor:
            track = await cursor.fetchone()
        if track is not None and (lookup_key := key(track)) is not None:
            await _invalidate_keys(_conn, (lookup_key,))
