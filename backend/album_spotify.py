"""Match administrator-supplied Spotify links to Yandex album entries."""

import hashlib
import json
import os
import re
from urllib.parse import urlsplit

import requests

from backend import database as db, external_catalog as catalog
from backend.external_playback import _identity_mismatch
from backend.playback_duration import durations_match, recording_duration_ms


ID = re.compile(r"[A-Za-z0-9]{22}")
ALBUM_PATH = re.compile(r"/(?:intl-[a-zA-Z-]+/)?album/([A-Za-z0-9]{22})/?")
MAX_TRACKS = 100


class AlbumMismatch(ValueError):
    pass


def enabled():
    return os.getenv("BETA_SPOTIFY_ALBUM_LINKS") == "1"


def album_id_from_url(value):
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if url.scheme == "https" and url.netloc.lower() == "open.spotify.com":
        if match := ALBUM_PATH.fullmatch(url.path):
            return match[1]
    return None


def settings():
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    market = os.getenv("SPOTIFY_MARKET", "").upper()
    if client_id and secret and re.fullmatch(r"[A-Z]{2}", market):
        return client_id, secret, market
    return None


def fetch_album(album_id, client_id, secret, market):
    response = requests.post(
        "https://accounts.spotify.com/api/token", auth=(client_id, secret),
        data={"grant_type": "client_credentials"}, timeout=5, allow_redirects=False,
    )
    response.raise_for_status()
    headers = {"Authorization": "Bearer " + response.json()["access_token"]}
    endpoint = f"https://api.spotify.com/v1/albums/{album_id}"
    response = requests.get(endpoint, headers=headers, params={"market": market},
                            timeout=5, allow_redirects=False)
    response.raise_for_status()
    album = response.json()
    total = album["total_tracks"]
    if album["id"] != album_id or not 1 <= total <= MAX_TRACKS:
        raise AlbumMismatch("Не удалось подтвердить альбом из 1–100 треков.")
    page = album["tracks"]
    tracks = list(page["items"])
    for _ in range(2):
        if not page["next"] or not 0 < len(tracks) < total:
            break
        response = requests.get(
            endpoint + "/tracks", headers=headers,
            params={"market": market, "offset": len(tracks), "limit": 50},
            timeout=5, allow_redirects=False,
        )
        response.raise_for_status()
        page = response.json()
        if not page["items"]:
            break
        tracks.extend(page["items"])
    if len(tracks) != total or page["next"]:
        raise AlbumMismatch("Не удалось получить полный состав альбома Spotify.")
    return album, tracks


def track_key(track):
    source_id = catalog.yandex_track_id(track)
    if source_id:
        fields = [source_id, track["artist"], track["title"], recording_duration_ms(track)]
        return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
    return None


def credit(item):
    return ", ".join(artist["name"] for artist in item["artists"])


def match_tracks(yandex, spotify, tracks):
    source = {"artist": yandex.get("credit") or yandex["artist"], "title": yandex["title"]}
    if _identity_mismatch(source, {"artist": credit(spotify), "title": spotify["name"]}):
        raise AlbumMismatch("Название или исполнитель альбома Spotify отличаются от Яндекс Музыки.")
    originals = [entry["external"] for entry in yandex["tracks"]]
    if not 1 <= len(originals) <= MAX_TRACKS:
        raise AlbumMismatch("Поддерживаются релизы от 1 до 100 треков.")
    candidates = {}
    for item in tracks:
        track_id = item.get("id") or ""
        if (ID.fullmatch(track_id) and not item.get("is_local") and not item.get("restrictions")
                and item.get("is_playable") is not False):
            candidates[track_id] = dict(title=item["name"], artist=credit(item),
                                        duration_ms=item["duration_ms"], explicit=item.get("explicit"))
    pairs = [
        (key, spotify_id)
        for original in originals
        if (key := track_key(original))
        for spotify_id, candidate in candidates.items()
        if _identity_mismatch(original, candidate) is None
        and (original.get("explicit") is None or candidate["explicit"] is None
             or original["explicit"] == candidate["explicit"])
        and durations_match(recording_duration_ms(original), recording_duration_ms(candidate))
    ]
    return {
        key: spotify_id for key, spotify_id in pairs
        if sum(left == key for left, _ in pairs) == 1
        and sum(right == spotify_id for _, right in pairs) == 1
    }


async def store(album_id, links):
    async with db.get_db() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS spotify_album_links (
                album_id TEXT PRIMARY KEY, links TEXT NOT NULL
            )
        """)
        await conn.execute(
            "INSERT INTO spotify_album_links VALUES (?, ?) "
            "ON CONFLICT(album_id) DO UPDATE SET links = excluded.links",
            (album_id, json.dumps(links)),
        )
        await conn.commit()


async def decorate(album_id, entries):
    if not enabled():
        return entries
    async with db.get_db(read_only=True) as conn:
        async with conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spotify_album_links'"
        ) as cursor:
            if not await cursor.fetchone():
                return entries
        async with conn.execute("SELECT links FROM spotify_album_links WHERE album_id = ?", (album_id,)) as cursor:
            row = await cursor.fetchone()
    if not row:
        return entries
    links = json.loads(row[0])
    result = []
    for entry in entries:
        external = entry.get("external")
        if not entry.get("track") and external:
            recording = {**external, **{field: entry[field] for field in ("artist", "title", "duration_ms")
                                        if entry.get(field)}}
            spotify_id = links.get(track_key(recording))
            if spotify_id and ID.fullmatch(spotify_id):
                entry = {**entry, "external": {**external, "spotify_url": f"https://open.spotify.com/track/{spotify_id}"}}
        result.append(entry)
    return result
