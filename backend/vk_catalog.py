"""Match VK release entries to verified recordings in the shared catalog."""

import json
import re

from backend.artist_catalog_store import BIND_RECORDING_SQL, artist_credit_keys, metadata_key

EXPLICIT = re.compile(r"\s*\(explicit\)$", re.IGNORECASE)
VK_RELEASE_SUFFIX = re.compile(r"\s*\(Array\)$", re.IGNORECASE)


def recording_match(track, entry, confirmed_credits=()):
    from backend.artist_catalog import DURATION_TOLERANCE_MS

    title, artist, duration, _ = entry
    track_duration = track.get("duration") or 0
    explicit = track.get("vk_explicit")
    flagged = bool(EXPLICIT.search(title))
    if explicit is not flagged or not duration or not track_duration:
        return False
    return (metadata_key(EXPLICIT.sub("", title)) == metadata_key(EXPLICIT.sub("", track["title"]))
            and artist_credit_keys(artist, confirmed_credits) == artist_credit_keys(track["artist"], confirmed_credits)
            and abs(duration - track_duration * 1000) <= DURATION_TOLERANCE_MS)


async def match_recordings(conn, tracks):
    releases = {}
    matches = {}
    for track in tracks:
        if not (track["source_id"].startswith("vk:") and (release := track.get("vk_release"))):
            continue
        title = VK_RELEASE_SUFFIX.sub("", release).strip()
        if not title:
            continue
        if title not in releases:
            async with conn.execute("""
                SELECT DISTINCT e.title, e.artist, e.duration_ms, e.yandex_track_id, r.credits
                FROM artist_catalog_albums a
                JOIN artist_catalog_tracks e USING (artist_key, album_id)
                JOIN yandex_recordings r ON r.source_id = e.yandex_track_id
                WHERE a.title = ?
            """, (title,)) as cursor:
                releases[title] = [
                    (row[:4], {metadata_key(name) for _, name in json.loads(row[4])})
                    for row in await cursor.fetchall()
                ]
        recording_ids = {
            entry[3] for entry, credits in releases[title] if recording_match(track, entry, credits)
        }
        if len(recording_ids) == 1:
            matches[track["source_id"]] = recording_ids.pop()
    return matches


async def bind(conn, recording_id, track_id):
    """Use the verified Yandex ID and retain an existing approved association."""
    if not recording_id:
        return
    async with conn.execute("SELECT status FROM tracks WHERE id = ?", (track_id,)) as cursor:
        row = await cursor.fetchone()
    if row and row[0] == "approved":
        await conn.execute(BIND_RECORDING_SQL, (track_id, recording_id, track_id))
