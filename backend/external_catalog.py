import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from functools import lru_cache
from time import monotonic, time
from urllib.parse import urlencode, urljoin, urlsplit

from backend import beta, external_streams, playback_source_policy
from backend import playback_diagnostics as diag
from backend.artist_catalog_store import metadata_key
from backend.yandex_metadata import client_options, metadata_url, metadata_request_options

PAGE_SIZE = 12


class ArtistNotFound(Exception):
    pass


class AmbiguousArtist(Exception):
    pass


def enabled():
    return external_streams.enabled() and beta.search_enabled()


def _cover(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
            return url
    except ValueError:
        pass
    return None


def _recording(provider, source_id, artist, title, *, duration_ms=None, url=None, image=None, **extra):
    return dict(provider=provider, source_id=source_id, artist=artist, title=title,
                duration=round(duration_ms / 1000) if duration_ms else None,
                duration_ms=duration_ms, url=url, cover_url=_cover(image), **extra)


def _soundcloud(query, page=0):
    from backend import downloader

    start = page * PAGE_SIZE
    entries = downloader._sc_search(query, start + PAGE_SIZE + 1)
    return _soundcloud_recordings(entries[start:start + PAGE_SIZE]), len(entries) > start + PAGE_SIZE


@lru_cache(maxsize=128)
def _soundcloud_listing(page_url, minute):
    from backend import downloader

    diag.mark("catalog_candidates", "miss")
    return _soundcloud_recordings(downloader._sc_candidate_listing(page_url), listing=True)


def soundcloud_listing(page_url):
    return _soundcloud_listing(page_url, int(time() // 1800))


_scheduled_profile_refresh = None
_profile_retry_after = {}
_profile_metadata = {}


def cached_soundcloud_listing(page):
    stored = _profile_metadata.get(page)
    return stored[1] if stored and stored[0] > monotonic() else ()


def schedule_soundcloud_refresh(pages):
    from backend import playback_admission

    global _scheduled_profile_refresh
    if (_scheduled_profile_refresh and not _scheduled_profile_refresh.done()
            or not playback_admission.allow_background(kind="parser", provider="soundcloud")):
        return
    page = next((page for page in pages if _profile_retry_after.get(page, 0) <= monotonic()), None)
    if not page:
        return

    async def refresh():
        from backend.downloader import SoundCloudUnavailable, soundcloud_cooldown_remaining

        deadline = monotonic() + 15

        def checkpoint():
            remaining = deadline - monotonic()
            if remaining <= 0 or not playback_admission.allow_background(kind="parser", provider="soundcloud"):
                raise TimeoutError
            return remaining

        if soundcloud_cooldown_remaining():
            _profile_retry_after[page] = monotonic() + 60
            return
        token = diag.selection_checkpoint.set(checkpoint)
        try:
            candidates = await asyncio.to_thread(soundcloud_listing, page)
            if len(_profile_metadata) >= 128 and page not in _profile_metadata:
                _profile_metadata.pop(next(iter(_profile_metadata)))
            _profile_metadata[page] = (monotonic() + 1800, candidates)
            _profile_retry_after[page] = monotonic() + 1800
        except (SoundCloudUnavailable, TimeoutError):
            _profile_retry_after[page] = monotonic() + 30
        finally:
            diag.selection_checkpoint.reset(token)

    _scheduled_profile_refresh = asyncio.create_task(refresh())


def _soundcloud_recordings(entries, *, listing=False):
    from backend import downloader

    found = []
    for item in entries:
        url = item.get("webpage_url") or item.get("permalink_url") or item.get("url") or ""
        duration = item.get("duration")
        artist = downloader._sc_track_artist(item)
        title = item.get("title")
        if external_streams.soundcloud_track_page(url) and artist and title:
            duration_ms = round(duration * 1000) if type(duration) in (float, int) and 0 < duration <= 86400 else None
            popularity = item.get("playback_count") or item.get("view_count")
            entry = _recording("soundcloud", "sc:" + urlsplit(url).path.strip("/").lower(),
                               artist, title, duration_ms=duration_ms, url=url,
                               image=item.get("thumbnail"), soundcloud_page=url,
                               uploader_verified=item.get("uploader_is_verified") is True,
                               popularity=popularity if type(popularity) is int and popularity > 0 else 0)
            if listing:
                entry.update(uploader_url=item.get("uploader_url"),
                             credited_artist=bool(item.get("artists") or item.get("artist")))
            found.append(entry)
    return found


def _yandex_client():
    from yandex_music import Client

    token = (os.getenv("YANDEX_MUSIC_TOKEN") or os.getenv("YANDEX_TOKEN") or "").strip()
    return Client(token or None, **client_options())


def _yandex_recording(item):
    from backend import artist_catalog

    try:
        track = artist_catalog.read_source_track(item, 1, 1)
    except (AttributeError, ValueError):
        return None
    release = None
    for album in getattr(item, "albums", None) or []:
        try:
            album_id = artist_catalog.source_id(album.id)
        except (AttributeError, ValueError):
            continue
        credit = getattr((getattr(album, "artists", None) or [None])[0], "name", None)
        release = _release(album_id, credit or track.artist, getattr(album, "cover_uri", None))
        break
    return {**_yandex_track(track, release), "releases": [], "explicit": bool(getattr(item, "explicit", False)),
            "recording": artist_catalog.recording_values(track)}


def _release(album_id, artist, cover_uri):
    from backend.artist_catalog import cover_url

    return dict(id=album_id, artist=artist, source="yandex_live", cover_url=cover_url(cover_uri))


def _yandex_track(track, release):
    artists = {}
    for artist_id, name in track.credits:
        artists.setdefault(artist_id, dict(id=artist_id, artist=name))
    return _recording("yandex", track.id, track.artist, track.display_title,
                      duration_ms=track.duration_ms, image=track.image_url or (release and release["cover_url"]),
                      isrc=track.isrc, url=f"https://music.yandex.ru/track/{track.id}",
                      artists=list(artists.values()), release=release,
                      recording_cover_url=track.image_url)


def yandex_track_id(track):
    from backend.artist_catalog import source_id, yandex_path_id

    value = track.get("yandex_track_id") or (track.get("source_id") if track["provider"] == "yandex" else None)
    if value:
        try:
            return source_id(value)
        except ValueError:
            pass
    return yandex_path_id(track.get("url") or "", r"/(?:album/[0-9]+/)?track/([0-9]+)/?")


@lru_cache(maxsize=256)
def _track_by_id(track_id, minute):
    for item in _yandex_client().tracks([track_id], timeout=5) or []:
        if str(getattr(item, "id", "")) == track_id:
            return _yandex_recording(item)
    return None


async def track_by_id(track_id):
    return await asyncio.to_thread(_track_by_id, track_id, int(time() // 60))


def _yandex_artist(item):
    from backend.artist_catalog import cover_url, source_id, source_name

    return dict(id=source_id(item.id), artist=source_name(item.name),
                cover_url=cover_url(getattr(getattr(item, "cover", None), "uri", None)))


@lru_cache(maxsize=32)
def _artist_covers(ids, bucket):
    client = _yandex_client()
    covers = {}
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        for item in client.artists(list(batch), timeout=2) or ():
            image = _yandex_artist(item)
            if image["id"] in batch and image["cover_url"]:
                covers[image["id"]] = image["cover_url"]
    return covers


TRENDING_ARTIST_PORTRAITS = {
    "GUF": "16485602/766e71ca.p.158454",
    "Баста": "20855185/79321e08.p.41191",
    "FRIENDLY THUG 52 NGG": "17681324/7e300dbc.p.12666124",
    "Скриптонит": "12799091/657f8c79.p.3246342",
    "9 грамм": "16464214/2b8155ab.p.1969823",
    "Miyagi & Эндшпиль": "16406615/8725acce.p.4611844",
}


_artist_portraits = {}


def known_artist_cover(name):
    if name in _artist_portraits:
        return "/api/artist_cover?" + urlencode({"artist": name})
    portrait = TRENDING_ARTIST_PORTRAITS.get(name)
    return f"https://music-avatars.music.yandex.net/get-music-content/{portrait}/300x300" if portrait else None


def cached_artist_portrait(name):
    return _artist_portraits.get(name)


def _fetch_artist_portrait(name):
    import requests

    url = known_artist_cover(name)
    if not url or name in _artist_portraits:
        return
    with requests.get(url, timeout=10, stream=True) as response:
        if response.status_code != 200 or response.headers.get("Content-Type") != "image/jpeg":
            return
        image = bytearray()
        for chunk in response.iter_content(chunk_size=16384):
            image.extend(chunk)
            if len(image) > 512 * 1024:
                return
        if image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9"):
            _artist_portraits[name] = bytes(image)


async def trending_artist_covers(artists):
    pending = []
    for artist in artists:
        if artist["has_custom_cover"]:
            continue
        cover = known_artist_cover(artist["artist"])
        if cover:
            artist["cover_url"] = cover
        else:
            pending.append(artist)
    if not pending:
        return
    minute = int(time() // 60)

    async def resolve(artist):
        if artist.get("id") or artist["has_custom_cover"]:
            return
        try:
            artist["id"] = await asyncio.to_thread(_resolve_artist_id, "", artist["artist"], minute)
        except Exception:
            return

    try:
        async with asyncio.timeout(2.5):
            await asyncio.gather(*(resolve(artist) for artist in pending[:6]))
            ids = tuple(sorted({artist["id"] for artist in pending
                                if artist.get("id") and not artist["has_custom_cover"]}))
            if ids:
                covers = await asyncio.to_thread(_artist_covers, ids, minute // 10)
                for artist in pending:
                    if not artist["has_custom_cover"]:
                        artist["cover_url"] = covers.get(artist.get("id"))
    except Exception:
        # A temporary upstream error must not hide the locally ranked artists.
        return


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _yandex_album(item):
    from backend.artist_catalog import cover_url, has_title_suffix, source_id, source_name

    artists = getattr(item, "artists", None) or []
    credit = ", ".join(source_name(row.name) for row in artists)
    title = source_name(item.title)
    version = (getattr(item, "version", None) or "").strip()
    if version and not has_title_suffix(title, version):
        title += f" ({version})"
    return dict(album_id=source_id(item.id), title=title, artist=credit or "Яндекс Музыка",
                credit=credit, year=getattr(item, "year", None), cover_url=cover_url(getattr(item, "cover_uri", None)),
                track_count=_count(getattr(item, "track_count", None)), release_type=getattr(item, "type", None),
                source="yandex_live")


def _yandex_search(query, page, kind):
    client = _yandex_client()
    # Bound connection attempts without also shortening the response budget.
    response = client.search(query, type_=kind, page=page, timeout=(0.65, 4.0))
    section = getattr(response, kind + "s", None)
    rows = getattr(section, "results", None) or []
    convert = {"track": _yandex_recording, "artist": _yandex_artist, "album": _yandex_album}[kind]
    return _convert_rows(rows, convert), bool(rows and (page + 1) * section.per_page < section.total)


def _convert_rows(rows, convert):
    found = []
    for row in rows:
        try:
            item = convert(row)
        except (AttributeError, ValueError):
            continue
        if item:
            found.append(item)
    return found


def _hitmo_rows(html, host):
    from backend import hitmo_parser as hitmo

    rows = {}
    if hitmo.BS4_AVAILABLE:
        soup = hitmo.BeautifulSoup(html, "html.parser")
        if urlsplit(host).hostname == "hitmo.co" and urlsplit(host).path.startswith("/track/"):
            artist = soup.select_one(".full-track__info-item-content._artist")
            title = soup.select_one("h1")
            duration = hitmo.track_duration_seconds(html)
            if artist and title:
                artist_name = artist.get_text(" ", strip=True)
                headline = title.get_text(" ", strip=True)
                prefix = artist_name + " - "
                if headline.startswith(prefix):
                    rows[host] = (artist_name, headline[len(prefix):],
                                  duration * 1000 if duration is not None else None, None)
        for link in soup.select("a.track__info-l[href], .track a[href], a.muzmo-track__title[href]"):
            if not re.search(r"/(?:song|tracks?)/", urlsplit(link["href"]).path):
                continue
            node = link.find_parent(class_=["track", "muzmo-track"]) or link
            title = node.select_one(".track__title, .muzmo-track__title")
            artist = node.select_one(".track__desc, .track__artist, .muzmo-track__artist")
            if not (title and artist):
                continue
            duration = node.select_one(".track__fulltime, .track__time, .track__duration, .short-track__time")
            clock = re.fullmatch(r"(\d+):([0-5]\d)", duration.get_text(strip=True)) if duration else None
            image = node.find("img")
            art = node.select_one(".track__img[style]")
            background = re.search(r"""url\(\s*['"]?([^'")]+)""", art["style"]) if art else None
            image_url = background[1].strip() if background else (
                image.get("data-src") or image.get("src") if image else None
            )
            url = urljoin(host, link["href"])
            rows[url] = (artist.get_text(" ", strip=True), title.get_text(" ", strip=True),
                         (int(clock[1]) * 60 + int(clock[2])) * 1000 if clock else None,
                         urljoin(host, image_url or node["data-track-poster"])
                         if image_url or node.get("data-track-poster") else None)
    if not hitmo.BS4_AVAILABLE:
        for href, body in hitmo.RE_CAND_ANCHOR.findall(html):
            title = re.search(r'class="[^"]*\btrack__title\b[^"]*"[^>]*>(.*?)</\w+>', body, re.S)
            artist = re.search(r'class="[^"]*\btrack__desc\b[^"]*"[^>]*>(.*?)</\w+>', body, re.S)
            if title and artist:
                rows[urljoin(host, href)] = (hitmo._clean_html(artist[1]), hitmo._clean_html(title[1]), None, None)
    for url, text in hitmo._extract_candidates(html, host).items():
        parts = re.split(r"\s+[-–—]\s+", text, maxsplit=1)
        if len(parts) == 2:
            rows.setdefault(url, (*parts, None, None))
    found = []
    for url, (artist, title, duration_ms, image) in rows.items():
        if urlsplit(url).hostname == urlsplit(hitmo.HITMO_CANONICAL).hostname:
            title = re.sub(rf"^{re.escape(artist)}\s+[-–—]\s+", "", title, count=1, flags=re.I)
        kind, path = hitmo.candidate_url_key(url)
        if kind == "hitmo" and _cover(url) and artist and title:
            found.append(_recording("hitmo", "hitmo:" + path, artist, title,
                                    duration_ms=duration_ms, url=url, image=image))
    return found


def _hitmo(query, page=0):
    from backend import hitmo_parser as hitmo

    if playback_source_policy.hitmo_disabled():
        return [], False

    with hitmo.playback_session() as session:
        for host in hitmo._alive_hosts():
            checkpoint = diag.selection_checkpoint.get()
            read_timeout = 8 if host == hitmo.HITMO_CANONICAL else 5
            timeout = min(read_timeout, checkpoint()) if checkpoint else (3, read_timeout)
            if host == hitmo.HITMO_CANONICAL and page:
                return [], False
            path = hitmo.search_url(host, query, page)
            response, issue = hitmo._get(session, path, timeout=timeout)
            if host == hitmo.HITMO_CANONICAL and response is not None and response.status_code == 404:
                return [], False
            if response is None or response.status_code != 200:
                if issue == "http_429" or (response is not None and response.status_code == 429):
                    diag.mark("hitmo", "http_429")
                # The search deadline applies to one query, which can be slower than other queries.
                if host != hitmo.HITMO_CANONICAL or issue != "timeout":
                    hitmo._mark_down(host, issue or "search unavailable")
                continue
            rows = _hitmo_rows(response.text, host)
            if not rows and hitmo._looks_blocked(response.text):
                hitmo._mark_down(host, "search blocked")
                continue
            return rows, bool(rows and re.search(rf"[?&;]page={page + 2}(?!\d)", response.text))
    raise RuntimeError("Hitmo search unavailable")


PROVIDERS = {
    "soundcloud": _soundcloud, "hitmo": _hitmo,
    "yandex": lambda query, page: _yandex_search(query, page, "track"),
    "artists": lambda query, page: _yandex_search(query, page, "artist"),
    "albums": lambda query, page: _yandex_search(query, page, "album"),
}


@lru_cache(maxsize=128)
def _search_provider(provider, query, page, minute):
    diag.mark("catalog_candidates", "miss")
    return PROVIDERS[provider](query, page)


def search_page_sync(provider, query, page):
    if provider in ("soundcloud", "hitmo"):
        query = " ".join(query.split()).casefold()
    return _search_provider(provider, query, page, int(time() // 60))


async def search_page(provider, query, page):
    return await asyncio.to_thread(search_page_sync, provider, query, page)


async def search(query):
    pages = await asyncio.gather(*(search_page(provider, query, 0) for provider in ("soundcloud", "yandex")),
                                 return_exceptions=True)
    return [track for result in pages if not isinstance(result, BaseException)
            for track in result[0][:8] if track["duration"]]


def _resolve_artist_id(artist_id, name, minute):
    if artist_id:
        return str(int(artist_id))
    candidates, _ = _search_provider("artists", name, 0, minute)
    exact = {artist["id"] for artist in candidates if metadata_key(artist["artist"]) == metadata_key(name)}
    if not exact:
        raise ArtistNotFound
    if len(exact) > 1:
        raise AmbiguousArtist
    return exact.pop()


def _unique_recordings(rows):
    by_id = {}
    for row in rows:
        by_id.setdefault(row["source_id"], row)
    return list(by_id.values())


def _artist_overview(artist_id, client):
    import requests
    from yandex_music import BriefInfo

    response = requests.get(metadata_url(f"/artists/{artist_id}"), timeout=5, **metadata_request_options())
    if response.status_code == 404:
        raise ArtistNotFound
    response.raise_for_status()
    result = response.json()["result"]
    brief = BriefInfo.de_json(result, client)
    popular = brief.popular_tracks if isinstance(result.get("popularTracks"), list) else None
    return brief.artist, popular


@lru_cache(maxsize=128)
def _artist_profile(artist_id, minute):
    client = _yandex_client()
    try:
        item, popular = _artist_overview(artist_id, client)
    except ArtistNotFound:
        raise
    except Exception:
        item = popular = None
    if str(getattr(item, "id", "")) != artist_id:
        popular = None
        item = next((row for row in client.artists([artist_id], timeout=5)
                     if str(row.id) == artist_id), None)
        if item is None:
            raise ArtistNotFound
    profile = _yandex_artist(item)
    profile["track_count"] = _count(getattr(getattr(item, "counts", None), "tracks", None))
    tracks = None if popular is None else _unique_recordings(_convert_rows(popular, _yandex_recording))
    if popular and not tracks:
        tracks = None
    return profile, tracks


_artist_requests = {}


async def _artist_request(call, *args):
    key = (asyncio.get_running_loop(), call, args)
    task = _artist_requests.get(key)
    if task is None:
        if len(_artist_requests) >= 128:
            raise RuntimeError("Too many pending artist catalog requests")
        task = asyncio.create_task(asyncio.to_thread(call, *args))
        _artist_requests[key] = task

        def finish(done):
            del _artist_requests[key]
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
    return await asyncio.shield(task)


@lru_cache(maxsize=128)
def _related_artists(artist_id, bucket):
    import requests
    from backend.artist_catalog import source_id, source_name, cover_url
    if not str(artist_id).isdigit():
        return ()
    response = requests.get(metadata_url(f"/artists/{artist_id}"), timeout=5, **metadata_request_options())
    response.raise_for_status()
    result = response.json()["result"]
    if str(result["artist"]["id"]) != str(artist_id):
        return ()
    seen = {str(artist_id)}
    artists = []
    for item in result.get("similarArtists") or result.get("similar") or []:
        if not isinstance(item, dict) or not item.get("name") or not str(item.get("id")).isdigit():
            continue
        key = source_id(item["id"])
        if key in seen:
            continue
        seen.add(key)
        artists.append(dict(id=key, artist=source_name(item["name"]), external=True,
                            cover_url=cover_url((item.get("cover") or {}).get("uri"))))
        if len(artists) == 10:
            break
    return tuple(artists)


async def related_artists(artist_id, name):
    key = await _artist_request(_resolve_artist_id, artist_id, name, int(time() // 60))
    return await _artist_request(_related_artists, key, int(time() // 1800))


async def artist_profile(artist_id, name):
    minute = int(time() // 60)
    artist_id = await _artist_request(_resolve_artist_id, artist_id, name, minute)
    profile, popular = await _artist_request(_artist_profile, artist_id, minute)
    if profile["track_count"] is None:
        try:
            _, _, total = await _artist_request(_artist_page, artist_id, "tracks", 0, minute)
        except Exception:
            total = None
        profile = {**profile, "track_count": total}
    return profile, popular


@lru_cache(maxsize=128)
def _artist_page(artist_id, section, page, minute, page_size=PAGE_SIZE):
    client = _yandex_client()
    method = client.artists_tracks if section == "tracks" else client.artists_direct_albums
    response = method(artist_id, page=page, page_size=page_size, timeout=5)
    rows = getattr(response, section)
    pager = response.pager
    convert = _yandex_recording if section == "tracks" else _yandex_album
    items = _convert_rows(rows, convert)
    if section == "tracks":
        items = _unique_recordings(items)
    total = _count(getattr(pager, "total", None))
    per_page = _count(getattr(pager, "per_page", None)) or page_size
    more = (page + 1) * per_page < total if total is not None else len(rows) >= per_page
    return items, more, total


_artist_first_pages = {}


async def artist_page(artist_id, name, section, page, *, refresh=False, preview=False):
    minute = int(time() // 60)
    artist_id = await _artist_request(_resolve_artist_id, artist_id, name, minute)
    if preview:
        if section != "albums" or page != 0:
            raise ValueError("Album preview must start on page zero")
        items, more, total = await _artist_request(_artist_page, artist_id, section, 0, minute, 3)
        return items[:3], more or len(items) > 3, total
    if section != "tracks" or page:
        return await _artist_request(_artist_page, artist_id, section, page, minute)
    cached = _artist_first_pages.get(artist_id)
    if cached and not refresh and monotonic() - cached[0] < 1800:
        return cached[1]
    result = await _artist_request(_artist_page, artist_id, section, page, minute)
    _artist_first_pages.pop(artist_id, None)
    if len(_artist_first_pages) >= 128:
        _artist_first_pages.pop(next(iter(_artist_first_pages)))
    _artist_first_pages[artist_id] = (monotonic(), result)
    return result


async def warm_artist_pages(artists):
    for offset in range(0, len(artists), 2):
        batch = artists[offset:offset + 2]
        await asyncio.gather(*(artist_page(row.get("id"), row["artist"], "tracks", 0, refresh=True)
                               for row in batch),
                             *(asyncio.to_thread(_fetch_artist_portrait, row["artist"]) for row in batch),
                             return_exceptions=True)


@lru_cache(maxsize=128)
def _album(album_id, minute):
    from backend.artist_catalog import CatalogSource

    client = _yandex_client()
    method = getattr(client, "albums_with_tracks", None) or client.album_with_tracks
    item = method(album_id, timeout=5)
    confirmed = CatalogSource.release(album_id, item, item)
    album = _yandex_album(item)
    album["tracks"] = [
        dict(disc=track.disc, position=track.position, title=track.display_title, artist=track.artist,
             duration_ms=track.duration_ms, track=None,
             external=_yandex_track(track, _release(album_id, album["artist"], confirmed.cover_url)))
        for track in confirmed.tracks
    ]
    return album


async def album(album_id):
    return await asyncio.to_thread(_album, album_id, int(time() // 60))


def pack(track, user_id, secret, *, scope="search-result", ttl=600):
    body = json.dumps([user_id, int(time()) + ttl, track], ensure_ascii=False, separators=(",", ":")).encode()
    payload = base64.urlsafe_b64encode(body).decode()
    signature = hmac.new(secret.encode(), (scope + ":").encode() + payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def unpack(ticket, user_id, secret, *, scope="search-result"):
    payload, _, signature = ticket.partition(".")
    expected = hmac.new(secret.encode(), (scope + ":").encode() + payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        owner, expires, track = json.loads(base64.urlsafe_b64decode(payload))
        return track if owner == user_id and expires >= time() else None
    except (ValueError, TypeError):
        return None
