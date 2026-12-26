"""On-demand lyrics lookup; source identity is independent of audio transport."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
import re
import time

from backend import external_catalog
from backend.artist_catalog_store import ArtistImportMatch, metadata_key, requires_exact_metadata

_EXPLICIT = re.compile(r"[\[(]\s*explicit\s*[\])]", re.I)
_STAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_OFFSET = re.compile(r"\[offset:([+-]?\d{1,9})\]", re.I)
_LYRIC_META = re.compile(r"^\[[a-z]+:.*\]$", re.I)
_TIMEOUT = (0.85, 4.0)
_TOTAL_TIMEOUT = 25.0
_MAX_WORK = 3
_MAX_CACHE = 72


class LyricsUnavailable(Exception):
    """Retryable provider error or unusable provider response."""


class LyricsBusy(LyricsUnavailable):
    """All lyric-specific worker slots are occupied."""


@dataclass(frozen=True)
class Query:
    title: str
    artist: str
    yandex_id: str = ""
    duration: float = 0
    isrc: str = ""
    album: str = ""


def exact_id(value: str) -> str:
    # IDs enter from trusted provider metadata or the app's selected catalog row;
    # some Yandex album entries provide an id:album identifier.
    if re.fullmatch(r"[1-9][0-9]{0,17}(?::[1-9][0-9]{0,17})?", value or ""):
        return value.split(":", 1)[0]
    return ""


def parse_lrc(raw: str) -> list:
    offset = _OFFSET.search(raw)
    shift = int(offset[1]) / 1000 if offset else 0
    lines = []
    for line in raw.splitlines():
        content = _STAMP.sub("", line).strip()
        if not content or _LYRIC_META.fullmatch(content):
            continue
        for match in _STAMP.finditer(line):
            seconds = int(match[2])
            if seconds >= 60:
                continue
            at = int(match[1]) * 60 + seconds + float("0." + (match[3] or "0"))
            lines.append({"time": max(0, at - shift), "text": content})
    return sorted(lines, key=lambda row: row["time"])


def _isrc(value):
    key = re.sub(r"[\s-]", "", value or "").upper()
    return key if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", key) else ""


def _credit(value):
    # The catalog matcher understands collaborative separators and GUF/Гуф.
    return re.sub(r"\s+(?:feat\.?|ft\.?|featuring)\s+", ", ", value, flags=re.I)


def _choose(query, candidates):
    if not query.artist.strip() or not query.title.strip():
        return None
    identity = ArtistImportMatch(artist=_credit(query.artist), title=query.title,
                                 duration_ms=round(query.duration * 1000) or None)
    if requires_exact_metadata(query.title) and not query.duration:
        return None
    desired_isrc, desired_album = _isrc(query.isrc), metadata_key(query.album)
    ranked = {}
    for track in candidates:
        track_id = exact_id(str(getattr(track, "id", "")))
        title = getattr(track, "title", "") or ""
        version = getattr(track, "version", "") or ""
        artists = ", ".join(getattr(a, "name", "") or "" for a in getattr(track, "artists", []) or [])
        if not track_id or not title or not artists:
            continue
        if version and not metadata_key(title).endswith(f"({metadata_key(version)})"):
            title = f"{title} ({version})"
        if not identity.matches(title, artists):
            continue
        explicit = getattr(track, "explicit", None)
        if _EXPLICIT.search(query.title) and explicit is False and not _EXPLICIT.search(title):
            continue
        actual_isrc = _isrc(getattr(track, "isrc", ""))
        if desired_isrc and actual_isrc and desired_isrc != actual_isrc:
            continue
        ms = getattr(track, "duration_ms", 0) or 0
        delta = abs(ms / 1000 - query.duration) if ms and query.duration else 0
        if query.duration and (not ms or delta > 4):
            continue
        albums = {metadata_key(getattr(a, "title", "")) for a in getattr(track, "albums", []) or []}
        rank = (bool(desired_isrc and desired_isrc == actual_isrc),
                bool(desired_album and desired_album in albums), -delta)
        if track_id not in ranked or rank > ranked[track_id][0]:
            ranked[track_id] = (rank, track)
    ordered = sorted(ranked.values(), key=lambda item: item[0], reverse=True)
    if len(ordered) > 1:
        best, runner_up = ordered[0][0], ordered[1][0]
        if best[:2] == runner_up[:2] and best[2] - runner_up[2] < 1.5:
            return None
    return ordered[0][1] if ordered else None


def _missing():
    return {"lines": [], "synced": False}


def fetch(query: Query):
    from yandex_music.exceptions import NotFoundError

    client = external_catalog._yandex_client()
    track_id = exact_id(query.yandex_id)
    selected = None
    if not track_id:
        # Search only when the original Yandex recording identity isn't available.
        # Removing UI warning labels here doesn't affect strict comparison above.
        title = _EXPLICIT.sub("", query.title).strip()
        result = client.search(f"{query.artist} {title}", type_="track", timeout=_TIMEOUT)
        if result is None:
            raise LyricsUnavailable("no search response")
        selected = _choose(query, getattr(getattr(result, "tracks", None), "results", None) or [])
        if selected is None:
            return _missing()
        track_id = exact_id(str(selected.id))
    flags = getattr(selected, "lyrics_info", None)
    formats = ("LRC", "TEXT")
    if flags:
        availability = (getattr(flags, "has_available_sync_lyrics", None), getattr(flags, "has_available_text_lyrics", None))
        formats = tuple(format_ for format_, flag in zip(formats, availability) if flag is not False)
    temporary = False
    for format_ in formats:
        try:
            manifest = client.tracks_lyrics(track_id, format_=format_, timeout=_TIMEOUT)
        except NotFoundError:
            continue
        except Exception:
            temporary = True
            continue
        if not manifest or not getattr(manifest, "download_url", None):
            temporary = True
            continue
        try:
            binary = client.request.retrieve(manifest.download_url, timeout=_TIMEOUT)
            if len(binary) > 256_000:
                raise LyricsUnavailable("lyric body too large")
            raw = binary.decode("utf-8-sig")
        except Exception:
            temporary = True
            continue
        lines = parse_lrc(raw)
        if not lines and format_ == "TEXT":
            lines = [{"text": line.strip()} for line in raw.splitlines()
                     if line.strip() and not _LYRIC_META.fullmatch(line.strip())]
        if lines:
            return {"lines": lines, "synced": "time" in lines[0]}
        temporary = True
    if temporary:
        raise LyricsUnavailable("no usable lyric body")
    return _missing()


def _key(query):
    if track_id := exact_id(query.yandex_id):
        return ("yandex", track_id)
    return ("metadata", metadata_key(query.title), metadata_key(query.artist),
            round(query.duration, 1), _isrc(query.isrc), metadata_key(query.album))


class LyricsService:
    def __init__(self):
        # Do not compete for the default asyncio pool used by other app work.
        self._pool = ThreadPoolExecutor(max_workers=_MAX_WORK, thread_name_prefix="lyrics")
        self._inflight = {}
        self._cache = OrderedDict()

    async def lookup(self, query: Query):
        key = _key(query)
        if cached := self._cache.get(key):
            expires, value = cached
            if time.monotonic() < expires:
                self._cache.move_to_end(key)
                return value
            del self._cache[key]
        active = self._inflight.get(key)
        if active is None:
            if len(self._inflight) >= _MAX_WORK:
                raise LyricsBusy("lyrics are busy")
            active = asyncio.get_running_loop().run_in_executor(self._pool, fetch, query)
            self._inflight[key] = active
            active.add_done_callback(lambda future: self._complete(key, future))
        # One waiter exiting must not cancel work shared with another player
        # instance. Outstanding workers are capped even after a timeout.
        return await asyncio.wait_for(asyncio.shield(active), timeout=_TOTAL_TIMEOUT)

    def _complete(self, key, future):
        self._inflight.pop(key, None)
        with suppress(Exception, asyncio.CancelledError):
            data = future.result()
            ttl = 180 if data["lines"] else 30
            self._cache[key] = (time.monotonic() + ttl, data)
            self._cache.move_to_end(key)
            while len(self._cache) > _MAX_CACHE:
                self._cache.popitem(last=False)


service = LyricsService()

