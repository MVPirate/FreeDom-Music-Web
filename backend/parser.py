"""Парсер плейлистов FreeDom Music Bot: VK, Яндекс.Музыка, Spotify, SoundCloud."""
from __future__ import annotations
from datetime import datetime

import os
import re
import logging
from typing import Dict, List, Literal, Optional, Tuple
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv
from yandex_music import Client, Playlist
from backend.yandex_metadata import client_options
from yandex_music.exceptions import BadRequestError, YandexMusicError, UnauthorizedError, NotFoundError

logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger = logging.getLogger(__name__)

load_dotenv()

SourceType = Literal["vk", "yandex", "spotify", "soundcloud"]
TrackDict = Dict[str, str]

_yandex_client = None

def get_yandex_client() -> Client:
    global _yandex_client
    if _yandex_client is None:
        token = os.getenv("YANDEX_TOKEN")
        if not token: raise ValueError("Не задана переменная окружения YANDEX_TOKEN.")
        try:
            _yandex_client = Client(token, **client_options()).init()
            logger.info("Клиент Яндекс.Музыки успешно инициализирован и закэширован.")
        except UnauthorizedError as exc:
            raise ValueError("Токен Яндекс.Музыки недействителен или просрочен.") from exc
        except YandexMusicError as exc:
            raise ValueError(f"Ошибка инициализации клиента Яндекс.Музыки: {exc}")
    return _yandex_client

_VK_HOSTS = {"vk.com", "www.vk.com", "m.vk.com", "vk.ru", "www.vk.ru", "m.vk.ru"}
_VK_PATH_PLAYLIST = re.compile(r"^/music/(?:playlist|album)/(-?\d+)_(\d+)(?:_([0-9A-Za-z]+))?/?$", re.IGNORECASE)
_VK_AUDIO_PLAYLIST = re.compile(r"audio_playlist(-?\d+)_(\d+)(?:_([0-9A-Za-z]+))?", re.IGNORECASE)

_YANDEX_HOST_RE = re.compile(r"^(?:www\.)?music\.yandex\.(?:ru|com|by|kz|ua|uz)$", re.IGNORECASE)
_YANDEX_ALBUM = re.compile(r"^/album/(\d+)/?", re.IGNORECASE)
_YANDEX_TRACK = re.compile(r"^/(?:album/\d+/)?track/(\d+)/?$", re.IGNORECASE)
_YANDEX_USER_PLAYLIST = re.compile(r"^/users/([^/]+)/playlists/(\d+)/?", re.IGNORECASE)
_YANDEX_LK_PLAYLIST = re.compile(r"^/playlists/lk\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?", re.IGNORECASE)
_YANDEX_UUID_PLAYLIST = re.compile(r"^/playlists/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?", re.IGNORECASE)

_SPOTIFY_HOSTS = {"open.spotify.com"}
_SPOTIFY_PLAYLIST = re.compile(r"^/(?:intl-[a-z]+/)?playlist/([A-Za-z0-9]+)(?:/.*)?$", re.IGNORECASE)

def _getenv_token(name: str) -> str: return (os.getenv(name) or "").strip()

def _parse_url(url: str):
    raw = (url or "").strip()
    if not raw: raise ValueError("Ссылка на плейлист пустая")
    if "://" not in raw: raw = "https://" + raw
    parsed = urlparse(raw)
    return parsed, (parsed.netloc or "").lower(), parsed.path or ""

def _vk_ids(url: str) -> Optional[tuple[str, str, Optional[str]]]:
    parsed, host, path = _parse_url(url)
    if parsed.scheme not in {"https", "http"} or host not in _VK_HOSTS: return None
    match = _VK_PATH_PLAYLIST.match(path)
    if match: return match.groups()
    blob = f"{path}?{parsed.query}#{parsed.fragment}"
    match = _VK_AUDIO_PLAYLIST.search(unquote(blob))
    if match: return match.groups()
    return None

def _yandex_target(url: str) -> Optional[tuple[str, tuple[str, ...]]]:
    parsed, host, path = _parse_url(url)
    if parsed.scheme not in {"https", "http"} or not _YANDEX_HOST_RE.fullmatch(host): return None
    track = _YANDEX_TRACK.fullmatch(path)
    if track: return "track", (track.group(1),)
    album = _YANDEX_ALBUM.fullmatch(path)
    if album: return "album", (album.group(1),)
    user_pl = _YANDEX_USER_PLAYLIST.fullmatch(path)
    if user_pl: return "user_playlist", (user_pl.group(1), user_pl.group(2))
    lk_pl = _YANDEX_LK_PLAYLIST.fullmatch(path)
    if lk_pl: return "lk_playlist", (lk_pl.group(1),)
    uuid_pl = _YANDEX_UUID_PLAYLIST.fullmatch(path)
    if uuid_pl: return "uuid_playlist", (uuid_pl.group(1),)
    return None


def is_yandex_import_url(url: str) -> bool:
    try:
        return _yandex_target(url) is not None
    except ValueError:
        return False

def _spotify_id(url: str) -> Optional[str]:
    _parsed, host, path = _parse_url(url)
    if host not in _SPOTIFY_HOSTS: return None
    match = _SPOTIFY_PLAYLIST.match(path)
    if match: return match.group(1)
    return None

def detect_source(url: str) -> SourceType:
    try:
        if "soundcloud.com" in url: return "soundcloud"
        if _vk_ids(url) is not None: return "vk"
        if _yandex_target(url) is not None: return "yandex"
        if _spotify_id(url) is not None: return "spotify"
    except ValueError: pass
    raise ValueError(f"Невалидная ссылка на плейлист: {url!r}. Ожидается VK, Яндекс.Музыка, Spotify или SoundCloud.")

def _track(title: str, artist: str, duration: int = 0) -> TrackDict:
    return {"title": (title or "").strip(), "artist": (artist or "").strip(), "duration": duration}

class VkPlaylistUnavailable(ValueError):
    pass


def is_vk_import_url(url: str) -> bool:
    try:
        return _vk_ids(url) is not None
    except ValueError:
        return False


def vk_import_enabled() -> bool:
    return _getenv_token("VK_PLAYLIST_IMPORT_ENABLED").lower() in {"1", "true", "yes", "on"}


def vk_playlist_page(service, session, owner_id, playlist_id, access_key, offset, timeout):
    from vkpymusic.vk_api import VkApiRequestBuilder

    request = VkApiRequestBuilder.build_req_get(owner_id, 100, offset, playlist_id, access_key)
    if not access_key:
        request.params.pop("access_key", None)
    service.fill_user_agent_and_token(request)
    response = session.get(request.url, headers=request.headers, params=request.params,
                           impersonate="chrome110", timeout=timeout, allow_redirects=False)
    payload = response.json()
    error = payload.get("error")
    if isinstance(error, dict) and error.get("error_code") in {15, 18, 30, 200, 201, 203}:
        raise VkPlaylistUnavailable("Плейлист VK закрыт или недоступен.")
    data = payload.get("response")
    if response.status_code != 200 or error or not isinstance(data, dict):
        raise ConnectionError("VK Музыка сейчас недоступна.")
    return data


def parse_vk_playlist(url: str, *, service=None, include_total=False):
    from time import monotonic
    from backend.vk_artwork import vk_album_cover
    from backend.vk_releases import confirm_release, release_item

    ids = _vk_ids(url)
    if ids is None or int(ids[1]) == 0:
        raise VkPlaylistUnavailable("Нужна ссылка на плейлист или альбом VK Музыки.")
    if not vk_import_enabled():
        raise RuntimeError("Импорт из VK Музыки сейчас выключен.")
    try:
        from curl_cffi.requests import Session
        from vkpymusic import Service
    except ImportError:
        raise RuntimeError("Импорт из VK Музыки сейчас недоступен.") from None
    if service is None:
        token, user_agent = _getenv_token("VK_TOKEN"), _getenv_token("VK_USER_AGENT")
        if not token or not user_agent:
            raise RuntimeError("Импорт из VK Музыки сейчас недоступен.")
        service = Service(user_agent, token)

    owner, playlist, key = ids
    deadline = monotonic() + 40
    offset = 0
    tracks = []
    release_items = []
    total = None
    title = "Импорт из VK Музыки"
    try:
        proxy = _getenv_token("VK_PROXY")
        with Session(**({"proxy": proxy} if proxy else {})) as session:
            while total is None or offset < total:
                timeout = min(12, deadline - monotonic())
                if timeout <= 0:
                    raise TimeoutError
                page = vk_playlist_page(service, session, int(owner), int(playlist), key, offset, timeout)
                items = page["items"]
                count = page["count"]
                if not isinstance(items, list) or type(count) is not int or count < offset + len(items):
                    raise ValueError
                if total is None:
                    total = count
                    playlist_info = page.get("playlist")
                    if isinstance(playlist_info, dict) and playlist_info.get("title"):
                        title = str(playlist_info["title"])
                if count != total or (not items and offset < total):
                    raise ValueError
                for item in items:
                    artist = (item.get("artist") or "").strip()
                    name = (item.get("title") or "").strip()
                    if not artist or not name or item.get("id") is None or item.get("owner_id") is None:
                        continue
                    subtitle = (item.get("subtitle") or "").strip()
                    if subtitle and not name.casefold().endswith((f"({subtitle})".casefold(), f"[{subtitle}]".casefold())):
                        name = f"{name} ({subtitle})"
                    duration = int(item.get("duration") or 0)
                    source_id = f"vk:{int(item['owner_id'])}:{int(item['id'])}"
                    release_items.append(release_item(item, owner, playlist))
                    album = item.get("album")
                    album_title = album.get("title") if isinstance(album, dict) else None
                    explicit = item.get("is_explicit")
                    tracks.append(dict(title=name, artist=artist, duration=duration, source_id=source_id,
                                       vk_cover_url=vk_album_cover(item),
                                       vk_release=album_title if isinstance(album_title, str) else None,
                                       vk_explicit=explicit if isinstance(explicit, bool) else None))
                offset += len(items)
    except VkPlaylistUnavailable:
        raise VkPlaylistUnavailable("Плейлист VK закрыт или недоступен.") from None
    except Exception:
        raise ConnectionError("Не удалось полностью прочитать плейлист VK Музыки. Попробуйте позже.") from None
    if album := confirm_release(tracks, release_items, total):
        tracks[0]["vk_album"] = album
        title = album["title"]
    return (tracks, title, total) if include_total else (tracks, title)


def _yandex_artist_name(track: object) -> str:
    names_fn = getattr(track, "artists_name", None)
    if callable(names_fn):
        names = [name for name in names_fn() if name]
        if names: return ", ".join(names)
    artists = getattr(track, "artists", None) or []
    names = [getattr(artist, "name", "") for artist in artists if getattr(artist, "name", None)]
    return ", ".join(names)

class YandexPlaylistTooLarge(ValueError):
    pass


class YandexPlaylistUnavailable(ValueError):
    pass


def yandex_sync_url(url: str) -> str:
    try:
        parsed, host, path = _parse_url(url)
    except ValueError as exc:
        raise ValueError("Вставьте ссылку на плейлист Яндекс Музыки.") from exc
    if parsed.scheme not in {"https", "http"} or not _YANDEX_HOST_RE.fullmatch(host):
        raise ValueError("Автосинхронизация поддерживает только плейлисты Яндекс Музыки.")
    for pattern in (_YANDEX_USER_PLAYLIST, _YANDEX_LK_PLAYLIST, _YANDEX_UUID_PLAYLIST):
        match = pattern.fullmatch(path)
        if match:
            if pattern is _YANDEX_USER_PLAYLIST:
                owner, kind = match.groups()
                if not re.fullmatch(r"[\w.-]+", owner, flags=re.ASCII):
                    break
                path = f"/users/{owner}/playlists/{kind}"
            else:
                path = path.lower().rstrip("/")
            return f"https://music.yandex.ru{path}"
    raise ValueError("Нужна ссылка на плейлист Яндекс Музыки. Проверьте ссылку в меню «Поделиться».")


def _fetch_yandex_sync_playlist(client: Client, url: str):
    target, parts = _yandex_target(url)
    try:
        if target == "user_playlist":
            owner, kind = parts
            playlist = client.users_playlists(kind=kind, user_id=owner, timeout=15)
        else:
            uuid = f"lk.{parts[0]}" if target == "lk_playlist" else parts[0]
            if hasattr(client, "playlist"):
                playlist = client.playlist(uuid, timeout=15)
            else:
                # The same endpoint through the request helper in older SDK releases.
                playlist = Playlist.de_json(client.request.get(f"{client.base_url}/playlist/{uuid}", timeout=15), client)
    except (NotFoundError, BadRequestError, UnauthorizedError) as exc:
        raise YandexPlaylistUnavailable("Плейлист закрыт или недоступен. Проверьте доступ по ссылке.") from exc
    if not playlist or getattr(playlist, "visibility", None) == "private" or getattr(playlist, "available", None) is False:
        raise YandexPlaylistUnavailable("Плейлист закрыт или недоступен. Проверьте доступ по ссылке.")
    return playlist


def _ordered_yandex_objects(client: Client, playlist) -> list[tuple[str, object]]:
    entries = []
    full_tracks = {}
    for short in playlist.tracks or []:
        track = getattr(short, "track", None) or short
        track_id = getattr(short, "id", None) or getattr(short, "track_id", None) or getattr(track, "id", None)
        if track_id is None:
            continue
        track_id = str(track_id)
        entries.append(track_id)
        if getattr(track, "title", None) and _yandex_artist_name(track):
            full_tracks[track_id] = track

    missing = list(dict.fromkeys(tid for tid in entries if tid not in full_tracks))
    for offset in range(0, len(missing), 100):
        try:
            tracks = client.tracks(missing[offset:offset + 100], timeout=15) or []
        except NotFoundError:
            continue
        for track in tracks:
            if track and getattr(track, "id", None) is not None:
                full_tracks[str(track.id)] = track

    return [(track_id, full_tracks.get(track_id)) for track_id in entries]


def _ordered_yandex_tracks(client: Client, playlist) -> list[dict]:
    tracks = []
    for track_id, track in _ordered_yandex_objects(client, playlist):
        title = getattr(track, "title", None)
        duration = (getattr(track, "duration_ms", None) or 0) // 1000
        tracks.append({**_track(title, _yandex_artist_name(track), duration), "source_id": track_id})
    return tracks


def parse_yandex_import(url: str, *, include_total=False, max_playlist_tracks=None, include_metadata_gaps=False):
    """Read track and release metadata without requesting audio."""
    from backend import artist_catalog as catalog, fkcensor

    target = _yandex_target(url)
    if target is None:
        raise ValueError("Вставьте ссылку Яндекс Музыки на трек, альбом или плейлист.")
    kind, parts = target
    client = get_yandex_client()
    release = None
    if kind == "track":
        try:
            rows = client.tracks([parts[0]], timeout=15) or []
        except NotFoundError:
            rows = []
        item = next((item for item in rows if item and str(item.id) == parts[0]), None)
        objects = [(parts[0], item)]
        title = "Трек Яндекс Музыки"
    elif kind == "album":
        get_album = getattr(client, "albums_with_tracks", None) or client.album_with_tracks
        album = get_album(parts[0], timeout=15)
        release = catalog.CatalogSource.release(parts[0], album, album)
        objects = [(str(item.id), item) for volume in album.volumes for item in volume]
        title = release.title
    else:
        canonical_url = yandex_sync_url(url)
        playlist = _fetch_yandex_sync_playlist(client, canonical_url)
        if max_playlist_tracks is not None and max(
            len(playlist.tracks or ()), getattr(playlist, "track_count", None) or 0
        ) > max_playlist_tracks:
            raise YandexPlaylistTooLarge(max_playlist_tracks)
        objects = _ordered_yandex_objects(client, playlist)
        title = playlist.title or "Плейлист Яндекс Музыки"

    added_at = {}
    if (include_total or max_playlist_tracks is not None) and kind not in {"track", "album"}:
        for entry in playlist.tracks or ():
            # Yandex's playlist TrackShort uses timestamp for the addition time.
            value = getattr(entry, "added_at", None) or getattr(entry, "timestamp", None)
            if not isinstance(value, str):
                continue
            try:
                date = datetime.fromisoformat(value)
                if date.tzinfo is not None:
                    track_id = str(getattr(entry, "id", None) or getattr(entry, "track_id", None))
                    added_at.setdefault(track_id, date.timestamp())
            except ValueError:
                continue
    tracks = []
    for track_id, item in objects:
        try:
            track = catalog.read_source_track(item, 1, len(tracks) + 1)
        except (AttributeError, ValueError):
            replacement = fkcensor.lookup_recording(track_id)
            if replacement is None:
                if include_metadata_gaps:
                    tracks.append({"source_id": track_id, "artist": "", "title": "", "duration": 0})
                continue
            title_hint = getattr(item, "title", None)
            version_hint = getattr(item, "version", None)
            warning = getattr(item, "content_warning", None) or ("Explicit" if getattr(item, "explicit", False) else "")
            duration_hint = getattr(item, "duration_ms", None)
            track = catalog.CatalogTrack(
                1, len(tracks) + 1, track_id,
                (title_hint.strip() if isinstance(title_hint, str) else "") or replacement.title,
                (version_hint.strip() if isinstance(version_hint, str) else "") or replacement.version,
                warning.strip() if isinstance(warning, str) else "", replacement.credits,
                duration_hint if type(duration_hint) is int and duration_hint > 0 else replacement.duration_ms,
                None, catalog.cover_url(getattr(item, "cover_uri", None)) or catalog.cover_url(replacement.cover_uri),
            )
        if track.id != track_id:
            if include_metadata_gaps:
                tracks.append({"source_id": track_id, "artist": "", "title": "", "duration": 0})
            continue
        albums = []
        placements = []
        for album in getattr(item, "albums", []) or []:
            album_id = str(getattr(album, "id", ""))
            if not album_id.isdecimal():
                continue
            album_title = getattr(album, "title", None)
            image = catalog.cover_url(getattr(album, "cover_uri", None))
            albums.append((album_id, album_title, image))
            placement = getattr(album, "track_position", None)
            disc, index = getattr(placement, "volume", None), getattr(placement, "index", None)
            if album_title and type(disc) is int and disc > 0 and type(index) is int and index > 0:
                release_kind = getattr(album, "type", None) or getattr(album, "meta_type", None)
                placements.append((album_id, album_title, getattr(album, "year", None), release_kind, image, disc, index))
        if release and not any(album_id == release.id for album_id, _, _ in albums):
            albums.append((release.id, release.title, release.cover_url))
        image = catalog.cover_url(getattr(item, "cover_uri", None)) or next(
            (cover for _, _, cover in albums if cover), None,
        )
        tracks.append({
            **_track(track.display_title, track.artist, round((track.duration_ms or 0) / 1000)),
            "source_id": track.id, "recording": catalog.recording_values(track, image), "releases": albums,
        })
        if track_id in added_at:
            tracks[-1]["added_at"] = added_at[track_id]
        if placements:
            tracks[-1]["album_placements"] = placements
    if include_total:
        total = len(objects) if kind in {"track", "album"} else max(
            len(playlist.tracks or ()), getattr(playlist, "track_count", None) or 0
        )
        return tracks, title, release, total
    return tracks, title, release


def parse_yandex_playlist(url: str, *, for_sync: bool = False) -> Tuple[List[Dict[str, str]], str]:
    if for_sync:
        url = yandex_sync_url(url)
        client = get_yandex_client()
        playlist = _fetch_yandex_sync_playlist(client, url)
        if not playlist.tracks and getattr(playlist, "track_count", 0):
            raise RuntimeError("Яндекс Музыка не вернула список треков.")
        return _ordered_yandex_tracks(client, playlist), playlist.title or "Плейлист Яндекс Музыки"

    client = get_yandex_client()
    RE_LK_UUID = re.compile(r"music\.yandex\.[a-z]+/playlists/lk\.([0-9a-f\-]{36})", re.IGNORECASE)
    RE_PUBLIC_UUID = re.compile(r"music\.yandex\.[a-z]+/playlists/([0-9a-f\-]{36})", re.IGNORECASE)
    RE_USER_PLAYLIST = re.compile(r"music\.yandex\.[a-z]+/users/([^/]+)/playlists/([^/?#]+)", re.IGNORECASE)

    match_lk = RE_LK_UUID.search(url)
    match_public = RE_PUBLIC_UUID.search(url)
    match_user = RE_USER_PLAYLIST.search(url)
    playlist = None
    playlist_title = "Импорт из Яндекса"

    if match_lk or match_public:
        playlist_uuid = match_lk.group(1) if match_lk else match_public.group(1)
        try:
            user_playlists = client.users_playlists_list()
        except Exception as exc:
            raise ValueError(f"Нет доступа к списку плейлистов: {exc}")
        target = None
        for pl in user_playlists or []:
            if getattr(pl, "playlist_uuid", None) == playlist_uuid:
                target = pl
                break
        if target is None: raise ValueError(f"Плейлист с UUID {playlist_uuid} не найден.")
        
        playlist_title = getattr(target, "title", "Импорт из Яндекса")
        
        try:
            playlist = client.users_playlists(kind=target.kind, user_id=target.uid)
        except Exception:
            playlist = target
    elif match_user:
        owner_login = match_user.group(1)
        kind = match_user.group(2)
        try:
            playlist = client.users_playlists(kind=kind, user_id=owner_login)
            playlist_title = getattr(playlist, "title", "Импорт из Яндекса")
        except NotFoundError:
            raise ValueError(f"Плейлист не найден: /users/{owner_login}/playlists/{kind}")
    else:
        raise ValueError(f"Не удалось распознать URL плейлиста: {url}")

    if playlist is None: raise ValueError(f"Плейлист не найден или недоступен: {url}")

    track_list = playlist.tracks or []
    tracks = []
    track_ids = []
    for t in track_list:
        tid = getattr(t, 'id', None) or getattr(t, 'track_id', None)
        if not tid and hasattr(t, 'track'): tid = getattr(t.track, 'id', None)
        if tid: track_ids.append(str(tid))
            
    if track_ids:
        try:
            full_tracks = client.tracks(track_ids)
            for ft in full_tracks:
                if ft and getattr(ft, 'title', None):
                    dur = int(ft.duration_ms / 1000) if getattr(ft, 'duration_ms', None) else 0
                    tracks.append(_track(str(ft.title), _yandex_artist_name(ft), dur))
            return tracks, playlist_title
        except Exception as e:
            logger.warning(f"Ошибка пакетной загрузки: {e}. Включаю медленный режим...")

    for track_short in track_list:
        title = getattr(track_short, "title", None)
        artists = getattr(track_short, "artists", None)
        dur_ms = getattr(track_short, "duration_ms", 0)
        if (not title or not artists) and hasattr(track_short, "fetch_track"):
            try:
                full = track_short.fetch_track()
                title = getattr(full, "title", title)
                artists = getattr(full, "artists", artists)
                dur_ms = getattr(full, "duration_ms", dur_ms)
            except Exception: pass
        artist_name = getattr(artists[0], "name", "Unknown") if artists else "Unknown"
        if title: tracks.append(_track(title, artist_name, int(dur_ms / 1000) if dur_ms else 0))
    return tracks, playlist_title

    for track_short in track_list:
        title = getattr(track_short, "title", None)
        artists = getattr(track_short, "artists", None)
        dur_ms = getattr(track_short, "duration_ms", 0)
        if (not title or not artists) and hasattr(track_short, "fetch_track"):
            try:
                full = track_short.fetch_track()
                title = getattr(full, "title", title)
                artists = getattr(full, "artists", artists)
                dur_ms = getattr(full, "duration_ms", dur_ms)
            except Exception: pass
        artist_name = getattr(artists[0], "name", "Unknown") if artists else "Unknown"
        if title: tracks.append(_track(title, artist_name, int(dur_ms / 1000) if dur_ms else 0))
    return tracks, playlist_title

def parse_spotify_playlist(url: str) -> Tuple[List[TrackDict], str]:
    playlist_id = _spotify_id(url)
    if playlist_id is None: raise ValueError(f"Невалидная ссылка на плейлист Spotify: {url!r}")
    logger.warning("Парсер Spotify пока не реализован.")
    return [], "Импорт из Spotify"

def parse_playlist(url: str) -> Tuple[List[TrackDict], str]:
    source = detect_source(url)
    if source == "vk": return parse_vk_playlist(url)
    if source == "yandex": return parse_yandex_playlist(url)
    if source == "soundcloud": return [], "Импорт из SoundCloud"
    return parse_spotify_playlist(url)

def parse_single_track(url: str) -> dict | None:
    """Пытается распарсить одиночную ссылку на трек (SoundCloud, VK, Yandex)."""
    
    # 1. Проверяем Яндекс.Музыку (через официальную библиотеку)
    match_yandex = re.search(r"music\.yandex\.[a-z]+/(?:album/\d+/)?track/(\d+)", url, re.IGNORECASE)
    if match_yandex:
        track_id = match_yandex.group(1)
        try:
            client = get_yandex_client()
            tracks = client.tracks([track_id])
            if tracks and len(tracks) > 0:
                track = tracks[0]
                return {
                    "title": track.title,
                    "artist": _yandex_artist_name(track),
                    "duration": int(track.duration_ms / 1000) if track.duration_ms else 0,
                    "source": "yandex"
                }
        except Exception as e:
            logger.error(f"Ошибка парсинга Яндекс трека: {e}")
            return None

    # 2. Проверяем ВКонтакте (требуется VK_TOKEN)
    match_vk = re.search(r"audio(-?\d+)_(\d+)", url)
    if match_vk:
        token = _getenv_token("VK_TOKEN")
        if not token:
            logger.warning("Попытка скачать трек из ВК без токена.")
            return None # Без токена не сможем получить название
            
        owner_id, audio_id = match_vk.group(1), match_vk.group(2)
        try:
            import vk_api
            session = vk_api.VkApi(token=token)
            api = session.get_api()
            audio_info = api.audio.getById(audios=f"{owner_id}_{audio_id}")
            if audio_info:
                track = audio_info[0]
                return {
                    "title": track.get("title", "Unknown"),
                    "artist": track.get("artist", "Unknown"),
                    "duration": track.get("duration", 0),
                    "source": "vk"
                }
        except Exception as e:
            logger.error(f"Ошибка парсинга ВК трека: {e}")
            return None

    # 3. Защита от YouTube
    if "youtube.com" in url or "youtu.be" in url:
        return None
        
    # 4. Проверяем SoundCloud через yt-dlp
    import yt_dlp
    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'extract_flat': True, 'noplaylist': True}) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info: return None
            
            if 'entries' in info and info['entries']:
                return None
                
            return {
                "title": info.get("title", "Unknown"),
                "artist": info.get("uploader", info.get("artist", "Unknown")),
                "duration": info.get("duration", 0),
                "source": "soundcloud"
            }
    except Exception:
        return None
