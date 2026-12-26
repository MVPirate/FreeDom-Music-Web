"""Source artwork for VK playlist tracks."""

import io
import os
import re
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

VK_IMAGE_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:userapi\.com|vkuseraudio\.net|vkuseraudio\.com)")


def vk_image_url(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(char) < 33 for char in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and VK_IMAGE_HOST.fullmatch(parts.netloc.lower()) and parts.path:
            return value
    except ValueError:
        pass
    return None


def vk_album_cover(item):
    album = item.get("album")
    thumb = album.get("thumb") if isinstance(album, dict) else None
    if isinstance(thumb, dict):
        for size in (600, 300, 270, 1200, 135, 68, 34):
            if cover := vk_image_url(thumb.get(f"photo_{size}")):
                return cover
    return None


def exact_yandex_cover(track, client):
    from backend.artist_catalog import DURATION_TOLERANCE_MS, cover_url
    from backend.artist_catalog_store import metadata_key
    from backend.parser import _yandex_artist_name

    duration = int(track.get("duration") or 0) * 1000
    if not duration:
        return None
    artist, title = track["artist"], track["title"]
    result = client.search(f"{artist} {title}", type_="track", timeout=5)
    candidates = getattr(getattr(result, "tracks", None), "results", None) or []
    covers = set()
    for candidate in candidates:
        candidate_duration = getattr(candidate, "duration_ms", None)
        candidate_title = candidate.title
        version = getattr(candidate, "version", None)
        if isinstance(version, str) and version.strip():
            version = version.strip()
            if not candidate_title.casefold().endswith(f"({version})".casefold()):
                candidate_title = f"{candidate_title} ({version})"
        if (not candidate_duration or abs(candidate_duration - duration) > DURATION_TOLERANCE_MS
                or metadata_key(candidate_title) != metadata_key(title)
                or metadata_key(_yandex_artist_name(candidate)) != metadata_key(artist)):
            continue
        uri = getattr(candidate, "cover_uri", None)
        if not uri:
            albums = getattr(candidate, "albums", None) or []
            covers.update(cover_url(getattr(album, "cover_uri", None)) for album in albums)
            if not albums:
                covers.add(None)
        else:
            covers.add(cover_url(uri))
    return covers.pop() if len(covers) == 1 else None


def download_artwork(url):
    from PIL import Image, ImageOps
    from backend.artist_catalog import MAX_COVER_BYTES, cover_url
    import requests

    if not url or (not vk_image_url(url) and cover_url(url) != url):
        return None
    try:
        with requests.get(url, stream=True, allow_redirects=False, timeout=(3, 5)) as response:
            if response.status_code != 200:
                return None
            raw = response.raw.read(MAX_COVER_BYTES + 1, decode_content=True)
        if len(raw) > MAX_COVER_BYTES:
            return None
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > 16_000_000:
                return None
            image = ImageOps.exif_transpose(image)
            image.thumbnail((600, 600))
            output = io.BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=88)
            return output.getvalue()
    except Exception:
        # Artwork is optional. Do not log exceptions that might contain a signed URL.
        return None


def resolve_artwork(track):
    from backend.parser import get_yandex_client

    if artwork := download_artwork(vk_image_url(track.get("vk_cover_url"))):
        return artwork
    try:
        url = exact_yandex_cover(track, get_yandex_client())
    except Exception:
        return None
    return download_artwork(url)


def cache_jpeg(path: Path, data: bytes):
    """Publish a complete file and let an existing cover win a concurrent write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(data)
            pending.close()
            with suppress(FileExistsError):
                if os.name == "nt":
                    temporary.rename(path)
                else:
                    path.hardlink_to(temporary)
        finally:
            temporary.unlink(missing_ok=True)
