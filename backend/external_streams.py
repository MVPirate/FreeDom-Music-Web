import asyncio
import json
import os
import re
import subprocess
from contextlib import asynccontextmanager, nullcontext
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from urllib.parse import urljoin, urlsplit

from requests import RequestException, Timeout, get
from yt_dlp.networking.exceptions import RequestError

from backend import beta, database as db, hitmo_parser
from backend import playback_diagnostics as diag
from backend import playback_source_policy
from backend.visible_preparation import count_io
from backend.artist_catalog_store import ArtistImportMatch
from backend.playback_duration import matching_duration_seconds

SCHEMA = """
CREATE TABLE IF NOT EXISTS external_track_sources (
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    page_url TEXT NOT NULL
);
"""

def enabled():
    return beta.enabled() and os.getenv("BETA_EXTERNAL_STREAMS") == "1"


_HITMO_CANONICAL = hitmo_parser.HITMO_CANONICAL


def _hitmo_origin(parsed):
    return f"{parsed.scheme}://{parsed.netloc}"


def _hitmo_origins():
    return {_HITMO_CANONICAL, *hitmo_parser.HITMO_ALBUM_MIRRORS, *hitmo_parser.HITMO_HOSTS}


def hitmo_track_page(page):
    parsed = urlsplit(page)
    return (parsed.scheme == "https" and _hitmo_origin(parsed) in _hitmo_origins()
            and not parsed.query and not parsed.fragment
            and bool(re.fullmatch(
                r"/track/[^/]+/?" if _hitmo_origin(parsed) == _HITMO_CANONICAL
                else r"/song/[0-9]+/?", parsed.path)))


def _hitmo_media(session, media):
    if not media:
        return None
    parsed = urlsplit(media)
    if parsed.scheme != "https" or _hitmo_origin(parsed) not in _hitmo_origins():
        return None
    paths = ("/stream/",) if _hitmo_origin(parsed) == _HITMO_CANONICAL else ("/get/music/", "/download/")
    if not parsed.path.startswith(paths):
        return None
    checkpoint = diag.selection_checkpoint.get()
    timeout = min(8, checkpoint()) if checkpoint else (5, 8)
    with session.head(media, allow_redirects=False, timeout=timeout) as response:
        if checkpoint and (response.status_code in {403, 429} or response.status_code >= 500):
            if response.status_code in {403, 429}:
                hitmo_parser._mark_down(_hitmo_origin(parsed), f"http_{response.status_code}")
            response.raise_for_status()
        if response.status_code == 200 and response.headers.get("Content-Type", "").startswith("audio/"):
            return media
        target = urljoin(media, response.headers.get("Location", ""))
        destination = urlsplit(target)
        if response.status_code in {301, 302, 307, 308} and destination.scheme == "https":
            if re.fullmatch(r"cdn[0-9]+\.deliciousoranges\.com", destination.netloc):
                return target
            if (destination.path == parsed.path
                    and re.fullmatch(r"s[0-9]+\.deliciouspeaches\.com", destination.netloc)):
                return target
    return None


def _hitmo_recording_media(html, page):
    """Bind the media to the requested song when recommendations share the page."""
    if _hitmo_origin(urlsplit(page)) == _HITMO_CANONICAL:
        return hitmo_parser._mp3_from_page(html, page)
    if hitmo_parser.BS4_AVAILABLE:
        soup = hitmo_parser.BeautifulSoup(html, "html.parser")
        path = urlsplit(page).path.rstrip("/")
        matches = set()
        for link in soup.select("a[href]"):
            href = urlsplit(urljoin(page, link["href"]))
            if href.netloc != urlsplit(page).netloc or href.path.rstrip("/") != path:
                continue
            row = link.find_parent(class_="track")
            if row:
                if media := hitmo_parser._mp3_from_page(str(row), page):
                    matches.add(media)
        if matches:
            return matches.pop() if len(matches) == 1 else None
        if _hitmo_origin(urlsplit(page)) != _HITMO_CANONICAL:
            primary = soup.select('.track a.track__title[href=""]')
            if len(primary) == 1:
                return hitmo_parser._mp3_from_page(str(primary[0].find_parent(class_="track")), page)
    links = {urljoin(page, link) for link in hitmo_parser.RE_MP3_LINK.findall(html)}
    links.update(urljoin(page, link) for link in re.findall(r'data-url="([^"]+)"', html)
                 if "download" in link.lower() or "/get/music/" in link.lower())
    return links.pop() if len(links) == 1 else None


def _resolve_hitmo(page, *, validate_recording=None, validate_metadata=None, verify_media_on_get=False):
    if not hitmo_track_page(page) or playback_source_policy.excluded("hitmo", page=page):
        return None
    origin = _hitmo_origin(urlsplit(page))
    direct_origin = os.getenv("HITMO_PAGE_ORIGIN", "").strip().rstrip("/")
    if origin == hitmo_parser.HITMO_LEGACY and direct_origin in _hitmo_origins() - {_HITMO_CANONICAL}:
        page = direct_origin + urlsplit(page).path
        if playback_source_policy.excluded("hitmo", page=page):
            return None
    try:
        with diag.measure("hitmo_url"), hitmo_parser.playback_session() as session:
            checkpoint = diag.selection_checkpoint.get()
            if not checkpoint:
                if _hitmo_origin(urlsplit(page)) == hitmo_parser.HITMO_LEGACY:
                    return _hitmo_media(session, hitmo_parser._extract_mp3_url(session, page))
                response, _ = hitmo_parser._get(session, page)
                if response is None:
                    return None
                with response:
                    if response.status_code != 200 or hitmo_parser._looks_blocked(response.text):
                        return None
                    return _hitmo_media(session, _hitmo_recording_media(response.text, page))
            host = _hitmo_origin(urlsplit(page))
            if hitmo_parser._host_in_cooldown(host):
                raise RequestException("Hitmo cooldown")
            if validate_recording:
                response = session.get(page, headers=hitmo_parser.HEADERS, timeout=min(8, checkpoint()),
                                       allow_redirects=False)
                issue = None
            else:
                response, issue = hitmo_parser._get(session, page, timeout=min(8, checkpoint()))
            if response is None:
                if issue == "http_429":
                    diag.mark("hitmo", "http_429")
                raise RequestException(issue)
            with response:
                if response.status_code in {404, 410}:
                    return None
                if response.status_code != 200 or hitmo_parser._looks_blocked(response.text):
                    if response.status_code == 429:
                        diag.mark("hitmo", "http_429")
                    if response.status_code in {403, 429} or response.status_code == 200:
                        hitmo_parser._mark_down(host, f"page_{response.status_code}")
                    raise RequestException("Hitmo page unavailable")
                if validate_metadata and not validate_metadata(response.text):
                    return None
                markup = validate_recording(response.text) if validate_recording else response.text
                if not markup:
                    return None
                media = (hitmo_parser._mp3_from_page(markup, page) if validate_recording
                         else _hitmo_recording_media(markup, page))
                if verify_media_on_get and media:
                    parsed = urlsplit(media)
                    if _hitmo_origin(parsed) == _HITMO_CANONICAL and parsed.path.startswith("/stream/"):
                        return media
                return _hitmo_media(session, media)
    except RequestException as error:
        diag.mark("hitmo_url", "timeout" if isinstance(error, Timeout) else "request_failed")
        if diag.selection_checkpoint.get():
            raise
        return None


def _find_exact_hitmo(job):
    duration = job["duration"]
    if not duration:
        return None
    match = ArtistImportMatch(job["artist"], job["title"], duration * 1000, confirmed_only=True)
    try:
        with hitmo_parser._make_session() as session:
            for page, markup in hitmo_parser._iter_matches(session, job["artist"], job["title"], {},
                                                           candidate_match=match):
                if not hitmo_track_page(page) or playback_source_policy.excluded("hitmo", page=page):
                    continue
                source_duration = hitmo_parser.track_duration_seconds(markup)
                if (source_duration is not None and abs(source_duration - duration) <= matching_duration_seconds()
                        and _hitmo_media(session, hitmo_parser._mp3_from_page(markup, page))):
                    return ("hitmo", page)
    except RequestException:
        return None
    return None


def soundcloud_track_page(page):
    return bool(re.fullmatch(r"https://soundcloud\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", page))


def _soundcloud_hls_resource(url):
    if re.search(r"[\\\s\x00-\x1f]", url):
        return False
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == parsed.hostname
            and (parsed.hostname == "playback.media-streaming.soundcloud.cloud"
                 or parsed.hostname.endswith(".sndcdn.com"))
            and not parsed.fragment and not re.search(r"preview|snippet|drm", parsed.path, re.I))


def verify_soundcloud_hls(url, duration, cache_lifetime, *, source_duration=None):
    """Accept only a bounded, unencrypted, complete fMP4 media playlist."""
    if not _soundcloud_hls_resource(url) or not cache_lifetime(url):
        return None
    checkpoint = diag.selection_checkpoint.get()
    timeout = min(3, checkpoint()) if checkpoint else 3
    tolerance = matching_duration_seconds(min(3, max(1, duration * .05)))
    try:
        count_io("provider_http_calls")
        with get(url, stream=True, allow_redirects=False, timeout=timeout) as response:
            if response.status_code != 200:
                return None
            body = bytearray()
            for chunk in response.iter_content(chunk_size=4096):
                if checkpoint:
                    checkpoint()
                body.extend(chunk)
                if len(body) > 65536:
                    return None
        lines = [line.strip() for line in body.decode("utf-8").splitlines() if line.strip()]
        if not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST":
            return None
        total, segment_duration, segments = 0.0, None, 0
        lifetime = cache_lifetime(url)
        init_seen = False
        for line in lines[1:-1]:
            if line.startswith("#EXTINF:"):
                stamp = re.fullmatch(r"#EXTINF:(\d+(?:\.\d+)?),.*", line)
                if not init_seen or segment_duration is not None or not stamp:
                    return None
                segment_duration = float(stamp[1])
                if not 0 < segment_duration <= 60:
                    return None
            elif (init := re.fullmatch(r'#EXT-X-MAP:URI="([^"]+)"', line)):
                if init_seen or segment_duration is not None:
                    return None
                init_seen = True
                resource = urljoin(url, init[1])
                if not _soundcloud_hls_resource(resource):
                    return None
                lifetime = min(lifetime, cache_lifetime(resource))
            elif not line.startswith("#"):
                resource = urljoin(url, line)
                if segment_duration is None or not _soundcloud_hls_resource(resource):
                    return None
                lifetime = min(lifetime, cache_lifetime(resource))
                total += segment_duration
                segments += 1
                segment_duration = None
            elif not re.fullmatch(
                    r"#EXT-X-(?:VERSION:\d+|TARGETDURATION:\d+|MEDIA-SEQUENCE:0|"
                    r"PLAYLIST-TYPE:VOD|INDEPENDENT-SEGMENTS)", line):
                return None
        if (segments and segment_duration is None and lifetime > 0
                and abs(total - duration) <= tolerance
                and abs(total - (source_duration or duration)) <= tolerance):
            return lifetime
    except (RequestException, UnicodeError, ValueError):
        return None
    return None


def _find_exact_soundcloud(job):
    from backend import downloader

    duration = job["duration"]
    if not duration:
        return None
    match = ArtistImportMatch(job["artist"], job["title"], duration * 1000, confirmed_only=True)
    try:
        seed = job.get("soundcloud_page")
        entries = [{"webpage_url": seed}] if seed else downloader._sc_search(f"{job['artist']} {job['title']}", 6)
        for entry in entries:
            page = entry.get("webpage_url") or entry.get("permalink_url") or entry.get("url") or ""
            if not soundcloud_track_page(page):
                continue
            details = {}
            result = downloader.inspect_soundcloud_metadata(page, match, details=details)
            if result != "match":
                label = details.get("source_title", "")
                title = re.sub(r"\s*\(CC[- ]BY(?: 4\.0)?\)\s*$", "", label, flags=re.IGNORECASE)
                if (details.get("reason") != "title_mismatch" or title == label
                        or not match.matches(title, details.get("source_artist", ""))):
                    continue
            if (details.get("source_has_full_format")
                    and abs((details.get("source_duration") or 0) - duration) <= matching_duration_seconds()):
                return ("soundcloud", page)
    except downloader.SoundCloudUnavailable:
        return None
    return None


def _declared_mp3_duration(prefix, size):
    """Read a MPEG-1 Layer III Xing/Info duration when its byte count matches the response."""
    offset = 0
    if prefix.startswith(b"ID3"):
        if len(prefix) < 10 or prefix[5] & 16 or any(byte & 128 for byte in prefix[6:10]):
            return None
        offset = 10 + sum(byte << shift for byte, shift in zip(prefix[6:10], (21, 14, 7, 0)))
    header = prefix[offset:offset + 4]
    if len(header) != 4 or header[0] != 255 or header[1] & 254 != 250:
        return None
    rate_index = (header[2] >> 2) & 3
    bitrate_index = header[2] >> 4
    if rate_index == 3 or bitrate_index in (0, 15):
        return None
    rate = (44100, 48000, 32000)[rate_index]
    bitrate = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)[bitrate_index]
    next_frame = offset + 144000 * bitrate // rate + ((header[2] >> 1) & 1)
    if len(prefix) < next_frame + 4 or prefix[next_frame] != 255 or prefix[next_frame + 1] & 254 != 250:
        return None
    side_info = 17 if header[3] >> 6 == 3 else 32
    marker = offset + 4 + side_info + (0 if header[1] & 1 else 2)
    if len(prefix) < marker + 16 or prefix[marker:marker + 4] not in (b"Xing", b"Info"):
        return None
    flags = int.from_bytes(prefix[marker + 4:marker + 8], "big")
    frames = int.from_bytes(prefix[marker + 8:marker + 12], "big")
    audio_bytes = int.from_bytes(prefix[marker + 12:marker + 16], "big")
    if flags & 3 != 3 or not frames or audio_bytes != size - offset:
        return None
    duration = frames * 1152 / rate
    if not 32000 <= audio_bytes * 8 / duration <= 322000:
        return None
    return duration


def verify_mp3_duration(url, duration, *, saved_hitmo=False):
    with diag.measure("verify_mp3"):
        host = urlsplit(url).netloc
        checkpoint = diag.selection_checkpoint.get()
        relay = hitmo_parser.relay_target(url) and hitmo_parser._MIRROR_RELAY_CONFIG.is_file()
        if relay:
            saved_hitmo = True
        if (checkpoint or relay) and (host in {"ru.hitmox.net", "ru.hitmoxx.net", "hitmo.co"} or re.fullmatch(
                r"(?:cdn[0-9]+\.deliciousoranges|s[0-9]+\.deliciouspeaches)\.com", host)):
            connection = hitmo_parser.playback_session() if saved_hitmo else nullcontext()
            with TemporaryDirectory() as directory, connection as session:
                media = Path(directory) / "track.mp3"
                limit = 24 * 1024 * 1024
                remaining = checkpoint() if checkpoint else 12
                read_budget = 5 if relay else 4 if host == urlsplit(_HITMO_CANONICAL).netloc else 2
                fetch = session.get if session else get
                with fetch(url, stream=True, allow_redirects=False,
                         headers={"Accept-Encoding": "identity"},
                         timeout=(min(2, remaining), min(read_budget, remaining))) as response:
                    response.raise_for_status()
                    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                        return False
                    length = response.headers.get("Content-Length", "")
                    if length and (not length.isdecimal() or not 0 < int(length) <= limit):
                        return False
                    if saved_hitmo and not response.headers.get("Content-Type", "").startswith("audio/"):
                        return False
                    size = 0
                    chunks = response.iter_content(chunk_size=16384)
                    with media.open("wb") as target:
                        if saved_hitmo and length:
                            prefix = next(chunks, b"")
                            if checkpoint:
                                checkpoint()
                            declared = _declared_mp3_duration(prefix, int(length))
                            if declared is not None:
                                tolerance = matching_duration_seconds(min(3, max(1, duration * .05)))
                                if abs(declared - duration) <= tolerance:
                                    diag.mark("verify_mp3_method", "frame_count")
                                    return True
                            target.write(prefix)
                            size = len(prefix)
                        for chunk in chunks:
                            if checkpoint:
                                checkpoint()
                            size += len(chunk)
                            if size > limit:
                                return False
                            target.write(chunk)
                    if not size or (length and size != int(length)):
                        return False
                return _verify_mp3_duration(str(media), duration, local=True)
        return _verify_mp3_duration(url, duration)


def _verify_mp3_duration(url, duration, *, local=False):
    checkpoint = diag.selection_checkpoint.get()
    timeout = min(12, checkpoint()) if checkpoint else 12
    tolerance = matching_duration_seconds(min(3, max(1, duration * .05))) if checkpoint else matching_duration_seconds()
    try:
        with diag.measure("ffprobe"):
            count_io("ffprobe_invocations")
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-protocol_whitelist", "file" if local else "https,tls,tcp",
                 "-select_streams", "a:0", "-show_entries", "stream=codec_name:format=duration",
                 "-of", "json", url],
                capture_output=True, text=True, check=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        audio = json.loads(result.stdout)
        valid = bool(audio.get("streams") and audio["streams"][0].get("codec_name") == "mp3"
                     and abs(float(audio["format"]["duration"]) - duration) <= tolerance)
        if not valid:
            diag.mark("ffprobe", "codec_or_duration_mismatch")
        return valid
    except subprocess.TimeoutExpired:
        diag.mark("ffprobe", "timeout")
        if checkpoint:
            raise TimeoutError("Audio probe timed out") from None
        return False
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        diag.mark("ffprobe", "probe_failed")
        if checkpoint:
            raise RequestException("Audio probe unavailable") from None
        return False


async def find_exact_source(job):
    source = await asyncio.to_thread(_find_exact_soundcloud, job)
    if source:
        return source
    return await asyncio.to_thread(_find_exact_hitmo, job)


async def widget_page(track_id):
    source = await saved_source(track_id) if enabled() else None
    if source and source["provider"] == "soundcloud" and soundcloud_track_page(source["page_url"]):
        return source["page_url"]
    return None


@lru_cache(maxsize=256)
def _widget_identity(page, hour):
    from backend import downloader

    with downloader._sc_ydl({"quiet": True, "socket_timeout": 4, "extractor_retries": 0}) as ydl:
        extractor = ydl.get_info_extractor("Soundcloud")
        extractor.initialize()
        info = extractor._call_api(extractor._resolv_url(page), None, headers=extractor._HEADERS)
    if info.get("kind") == "track" and info.get("sharing") != "private":
        return str(info["id"]), (info.get("user") or {}).get("username")
    return None


async def verified_widget_source(page):
    from backend import downloader

    if not soundcloud_track_page(page):
        return None
    try:
        identity = await asyncio.wait_for(asyncio.to_thread(_widget_identity, page, int(time() // 3600)), 4)
    except (downloader.SoundCloudUnavailable, TimeoutError, ValueError, KeyError, OSError, RequestError,
            downloader.yt_dlp.utils.ExtractorError):
        return None
    if identity and not playback_source_policy.excluded("soundcloud", identity[0]):
        return identity
    return None


async def saved_source(track_id):
    async with db.get_db() as conn, conn.execute(
        """SELECT provider, page_url FROM external_track_sources WHERE track_id=?
           UNION ALL
           SELECT provider, page_url FROM imported_track_sources WHERE track_id=?
           LIMIT 1""", (track_id, track_id),
    ) as cursor:
        return await cursor.fetchone()


async def playback_url(track_id):
    source = await saved_source(track_id) if enabled() else None
    if not source:
        return None
    if source["provider"] == "hitmo":
        return await asyncio.to_thread(_resolve_hitmo, source["page_url"])
    return None


async def approve_hitmo(track_id, page, admin_id):
    if not enabled() or not hitmo_track_page(page) or not await asyncio.to_thread(_resolve_hitmo, page):
        return None
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute("""
            SELECT t.original_duration FROM tracks t JOIN beta_recording_jobs j ON j.track_id=t.id
            WHERE t.id=? AND t.status='pending' AND j.state='review'
        """, (track_id,)) as cursor:
            track = await cursor.fetchone()
        if not track:
            return None
        await conn.execute("INSERT INTO external_track_sources VALUES (?, 'hitmo', ?)", (track_id, page))
        await conn.execute("UPDATE tracks SET duration=original_duration WHERE id=?", (track_id,))
        published = await db._update_track_status(conn, track_id, "approved", admin_id)
        if published != track_id:
            await conn.execute("DELETE FROM external_track_sources WHERE track_id=?", (track_id,))
        await conn.commit()
        return published


@asynccontextmanager
async def delivery_file(track):
    path = track.get("file_path")
    if path and Path(path).is_file():
        yield path
        return
    source = await saved_source(track["id"])
    if not source:
        yield None
        return

    from backend.downloader import download_track_smart

    duration = track.get("original_duration") or track.get("duration") or 0
    if not duration:
        yield None
        return
    match = ArtistImportMatch(track["artist"], track["title"], duration * 1000, confirmed_only=True)
    with TemporaryDirectory(prefix="fdm-track-delivery-") as directory:
        path, issue, _ = await download_track_smart(
            {**track, "duration_ms": duration * 1000}, uploads_dir=Path(directory),
            candidate_match=match, validate_match=True, add_fallback_cover=False,
        )
        if path and not issue and match.confirmed and Path(path).is_file():
            yield path
            return
        yield None
