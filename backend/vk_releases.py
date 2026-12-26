"""Official VK albums in the shared artist catalog."""

import json
from collections import defaultdict

from backend.artist_catalog_store import metadata_key
from backend.vk_artwork import vk_album_cover, vk_image_url
from backend.vk_catalog import VK_RELEASE_SUFFIX, recording_match


SCHEMA = """
CREATE TABLE IF NOT EXISTS vk_catalog_albums (
    album_id TEXT PRIMARY KEY,
    artist_key TEXT NOT NULL,
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    cover_url TEXT
);
CREATE INDEX IF NOT EXISTS vk_albums_artist ON vk_catalog_albums(artist_key, title);
CREATE TABLE IF NOT EXISTS vk_catalog_entries (
    album_id TEXT NOT NULL REFERENCES vk_catalog_albums(album_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    duration INTEGER NOT NULL,
    explicit INTEGER,
    track_id INTEGER REFERENCES tracks(id) ON DELETE SET NULL,
    PRIMARY KEY (album_id, position)
);
CREATE INDEX IF NOT EXISTS vk_entries_source ON vk_catalog_entries(source_id);
CREATE INDEX IF NOT EXISTS vk_entries_track ON vk_catalog_entries(track_id);
"""


def release_item(item, owner, album_id):
    album = item.get("album")
    if (item.get("is_official") is not True or not isinstance(album, dict)
            or (str(album.get("owner_id")), str(album.get("id"))) != (owner, album_id)):
        return None
    title = album.get("title")
    title = VK_RELEASE_SUFFIX.sub("", title).strip() if isinstance(title, str) else ""
    if metadata_key(title) in {"unnamed", "без названия"}:
        title = ""
    main = item.get("main_artists")
    credits = {
        str(artist["id"]): artist["name"].strip() for artist in main
        if isinstance(artist, dict) and artist.get("id") and isinstance(artist.get("name"), str)
        and artist["name"].strip()
    } if isinstance(main, list) else {}
    year = album.get("year")
    return dict(album_id=f"vk:{int(owner)}:{int(album_id)}", title=title, credits=credits,
                cover_url=vk_album_cover(item), year=year if type(year) is int and 1900 <= year <= 2100 else None)


def confirm_release(tracks, candidates, total):
    """Only publish a complete official album with a consistent principal artist."""
    if not tracks or len(tracks) != total or len(candidates) != total or any(x is None for x in candidates):
        return None
    if len({track["source_id"] for track in tracks}) != total:
        return None
    first = candidates[0]
    if any(x["album_id"] != first["album_id"] for x in candidates):
        return None
    titles = {metadata_key(x["title"]): x["title"] for x in candidates if x["title"]}
    if len(titles) != 1:
        return None
    common = set(first["credits"]).intersection(*(set(x["credits"]) for x in candidates[1:]))
    if len(common) != 1:
        return None
    artist_id = common.pop()
    artist = first["credits"][artist_id]
    if any(metadata_key(x["credits"][artist_id]) != metadata_key(artist) for x in candidates):
        return None
    return dict(album_id=first["album_id"], title=next(iter(titles.values())), artist=artist,
                year=first["year"], cover_url=next((x["cover_url"] for x in candidates if x["cover_url"]), None))


async def equivalent_yandex_albums(conn, album, tracks):
    """Return full release matches, retaining versions and per-position credits."""
    async with conn.execute("""
        SELECT e.album_id, e.title, e.artist, e.duration_ms, e.yandex_track_id, r.credits
        FROM artist_catalog_albums a
        JOIN artist_catalog_tracks e USING (artist_key, album_id)
        LEFT JOIN yandex_recordings r ON r.source_id = e.yandex_track_id
        WHERE a.artist_key = ? AND a.title = ?
          AND (a.year IS NULL OR ? IS NULL OR a.year = ?)
        ORDER BY e.album_id, e.disc, e.position
    """, (metadata_key(album["artist"]), album["title"], album["year"], album["year"])) as cursor:
        groups = defaultdict(list)
        for row in await cursor.fetchall():
            groups[row[0]].append(row)
    return {
        album_id: [row[4] for row in entries]
        for album_id, entries in groups.items()
        if len(entries) == len(tracks)
        and all(row[5] is not None and recording_match(track, row[1:5], {metadata_key(name) for _, name in json.loads(row[5])})
                for track, row in zip(tracks, entries))
    }


async def register(conn, tracks):
    if not tracks or not (album := tracks[0].get("vk_album")):
        return
    matches = await equivalent_yandex_albums(conn, album, tracks)
    if matches:
        # The same sequence can be listed under several Yandex release IDs.
        # Prefer the release with the most already verified local recordings.
        async with conn.execute("""
            SELECT album_id, COUNT(t.id) FROM artist_catalog_tracks e
            LEFT JOIN tracks t ON t.id = e.track_id AND t.status = 'approved'
            WHERE e.artist_key = ? GROUP BY album_id
        """, (metadata_key(album["artist"]),)) as cursor:
            ready = dict(await cursor.fetchall())
        album_id = max(matches, key=lambda key: ready.get(key, 0))
        for track, recording_id in zip(tracks, matches[album_id]):
            track["catalog_recording_id"] = recording_id
        return
    await conn.execute("""
        INSERT INTO vk_catalog_albums(album_id, artist_key, artist, title, year, cover_url)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(album_id) DO UPDATE SET
            cover_url = COALESCE(excluded.cover_url, cover_url), year = COALESCE(year, excluded.year)
    """, (album["album_id"], metadata_key(album["artist"]), album["artist"], album["title"],
          album["year"], vk_image_url(album["cover_url"])))
    await conn.execute("""
        DELETE FROM vk_catalog_entries WHERE album_id = ? AND position > ?
    """, (album["album_id"], len(tracks)))
    await conn.executemany("""
        INSERT INTO vk_catalog_entries(album_id, position, source_id, title, artist, duration, explicit)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(album_id, position) DO UPDATE SET
            track_id = CASE WHEN source_id = excluded.source_id THEN track_id ELSE (
                SELECT track_id FROM beta_recording_jobs WHERE source_id = excluded.source_id AND state = 'done'
            ) END,
            source_id = excluded.source_id, title = excluded.title, artist = excluded.artist,
            duration = excluded.duration, explicit = excluded.explicit
    """, [(album["album_id"], pos, track["source_id"], track["title"], track["artist"],
           track["duration"], track.get("vk_explicit")) for pos, track in enumerate(tracks, 1)])


async def link_track(conn, source_id, track_id):
    await conn.execute("""
        UPDATE vk_catalog_entries SET track_id = ? WHERE source_id = ?
          AND (track_id IS NULL OR NOT EXISTS (
              SELECT 1 FROM tracks WHERE id = vk_catalog_entries.track_id AND status = 'approved'
          ))
    """, (track_id, source_id))


async def merged_releases(conn, artist_key):
    """Map VK releases to Yandex releases discovered after the first VK import."""
    async with conn.execute("""
        SELECT v.* FROM vk_catalog_albums v WHERE v.artist_key = ?
          AND EXISTS (SELECT 1 FROM artist_catalog_albums a
                      WHERE a.artist_key = v.artist_key AND a.title = v.title)
    """, (artist_key,)) as cursor:
        albums = await cursor.fetchall()
    merged = {}
    for album in albums:
        async with conn.execute("""
            SELECT title, artist, duration, explicit FROM vk_catalog_entries
            WHERE album_id = ? ORDER BY position
        """, (album["album_id"],)) as cursor:
            tracks = [
                dict(title=title, artist=artist, duration=duration,
                     vk_explicit=None if explicit is None else bool(explicit))
                for title, artist, duration, explicit in await cursor.fetchall()
            ]
        match = await equivalent_yandex_albums(conn, album, tracks)
        if len(match) == 1:
            merged[album["album_id"]] = next(iter(match))
    return merged


async def entries(conn, album_id):
    async with conn.execute("""
        SELECT 1 AS disc, e.position, e.title, e.artist, e.duration * 1000 AS duration_ms,
               t.id, t.title AS local_title, t.artist AS local_artist, t.quality_status, t.file_path
        FROM vk_catalog_entries e
        LEFT JOIN tracks t ON t.id = e.track_id AND t.status = 'approved'
        WHERE e.album_id = ? ORDER BY e.position
    """, (album_id,)) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def fill_availability(conn, rows, vk_album_ids):
    for album_id in vk_album_ids:
        for index, row in enumerate(await entries(conn, album_id)):
            if rows[index]["id"] is None and row["id"] is not None:
                rows[index].update({key: row[key] for key in ("id", "local_title", "local_artist",
                                                            "quality_status", "file_path")})
    return rows
