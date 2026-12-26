"""On-demand Mini App audio. Only recording metadata is persisted."""

import asyncio
import base64
import binascii
import hashlib
import json
import os
import re
from collections import Counter, OrderedDict
from contextlib import nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import datetime, timezone
from sqlite3 import OperationalError
from threading import BoundedSemaphore, Event
from time import monotonic, time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests

from backend import beta, database as db, external_catalog as catalog, external_streams as streams
from backend import playback_diagnostics as diag
from backend import playback_admission, playback_source_policy as policy, search_cache
from backend.playback_duration import durations_match, recording_duration_ms
from backend import playback_memory as memory
from backend import playback_rollout as rollout
from backend import visible_preparation as viewport
from backend.downloader import SoundCloudForbidden, SoundCloudUnavailable, soundcloud_cooldown_remaining
from backend.hitmo_parser import has_censored_label, playback_connections
from backend.artist_catalog_store import ArtistImportMatch, metadata_key

PROVIDERS = ("soundcloud", "hitmo")
CATALOG_PROVIDERS = (*PROVIDERS, "yandex", "vk")
STREAM_CACHE_TTL = 25
STREAM_CACHE_LIMIT = 256
RESOLUTION_LIMIT = 32
ACTIVE_RESOLUTIONS = 12
QUEUED_RESOLUTIONS = 96
QUEUE_BUDGET = 7.0
CLIENT_LIMIT = 256
CLIENTS_PER_RESOLUTION = 128
REQUESTS_PER_USER = 4
NEGATIVE_TTL = 3
SOURCE_HISTORY_LIMIT = 10000
REFRESH_LIMIT = 8
PLAY_BUDGET = 5.0
HITMO_PLAY_BUDGET = 16.0
HITMO_READY_TTL = 120
HITMO_PREPARE_BUDGET = 12.0
YANDEX_BUDGET = 6.0
FALLBACK_DELAY = 0.35
SAVED_SOUNDCLOUD_JOIN = 2.6
YANDEX_HEDGE_DELAY = 1.25
PROVIDER_SLOT_WAIT = 0.25
SAVED_PAGE_BUDGET = 4.5
CACHE_PAGE_BUDGET = 1.8
YANDEX_REFERENCE_BUDGET = .2
YANDEX_REFERENCE_LIMIT = 4
YANIX_PILOT_IDS = frozenset({"23090233", "39049415", "37388839", "71605950"})
_provider_slots = {provider: BoundedSemaphore(2) for provider in PROVIDERS}
_prepare_slots = {provider: BoundedSemaphore(1) for provider in PROVIDERS}
_yandex_slots = BoundedSemaphore(2)
_probe = ContextVar("external_playback_probe", default=None)
_candidate_observation = ContextVar("external_playback_candidates", default=None)
_candidate_writes = set()
_reserved_provider = ContextVar("external_playback_reserved_provider", default=None)
client_native_hls = ContextVar("external_playback_native_hls", default=False)


class _Admission:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.resolutions = asyncio.Semaphore(ACTIVE_RESOLUTIONS)
        self.providers = {name: asyncio.Semaphore(2) for name in (*PROVIDERS, "yandex")}
        self.provider_demand = Counter()
        self.source_reads = asyncio.Semaphore(8)
        self.reads_in_progress = {}
        self.source_workers = set()
        self.provider_workers = set()
        self.searches = {}
        self.references = {}
        self.clients = Counter()
        self.queued = 0
        self.active = 0


_admission = None


def _queued_playback():
    return os.getenv("BETA_PLAYBACK_QUEUE", "1") == "1"


def _admission_state():
    global _admission
    if _admission is None or _admission.loop is not asyncio.get_running_loop():
        _admission = _Admission()
    return _admission


async def _provider_work(provider, deadline, call, *args, **kwargs):
    if not _queued_playback():
        return await diag.in_thread(f"worker_wait_{provider}", call, *args, **kwargs)
    state = _admission_state()
    state.provider_demand[provider] += 1
    try:
        return await _admitted_provider_work(state, provider, deadline, call, *args, **kwargs)
    finally:
        state.provider_demand[provider] -= 1


async def _admitted_provider_work(state, provider, deadline, call, *args, **kwargs):
    gate = state.providers[provider]
    slot = _yandex_slots if provider == "yandex" else _provider_slots[provider]
    try:
        with diag.measure(f"slot_{provider}"):
            async with asyncio.timeout(max(0, deadline - monotonic())):
                await gate.acquire()
                try:
                    # Speculative work still uses the shared thread semaphore, without waiting.
                    while not slot.acquire(blocking=False):
                        await asyncio.sleep(.02)
                except BaseException:
                    gate.release()
                    raise
    except TimeoutError:
        diag.mark("provider_queue", f"{provider}_deadline")
        return None if provider == "yandex" else (None, False, "local_queue")

    def run():
        token = _reserved_provider.set(provider)
        try:
            return call(*args, **kwargs)
        finally:
            _reserved_provider.reset(token)

    worker = asyncio.create_task(diag.in_thread(f"worker_wait_{provider}", run))
    state.provider_workers.add(worker)

    def release(done):
        state.provider_workers.discard(done)
        slot.release()
        gate.release()
        if not done.cancelled():
            done.exception()

    worker.add_done_callback(release)
    # Cancelling a waiter must not free a slot while its blocking I/O is still running.
    return await asyncio.shield(worker)


def _hls_enabled():
    return client_native_hls.get() and os.getenv("BETA_SOUNDCLOUD_HLS") == "1"


def _recording_revision(track):
    yandex_id = catalog.yandex_track_id(track)
    identity = [track["artist"], track["title"], track["duration"], track.get("isrc"),
                track["provider"], track.get("source_id"), yandex_id or track.get("url")]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def _source_revision(row):
    if row and row["provider"]:
        source = tuple(row[field] for field in ("provider", "source_id", "page_url",
                                                "verified_duration", "moderated"))
        return (*source, _recording_revision(json.loads(row["recording"])))
    return None


def _source_matches_recording(track, row):
    if not row or not row["provider"]:
        return False
    stored = json.loads(row["recording"])
    if track.get("isrc") and stored.get("isrc") and track["isrc"].upper() != stored["isrc"].upper():
        return False
    identity = memory.identity(track)
    return (identity is not None and identity == memory.identity(stored)
            or all(track[field] == stored[field] for field in ("artist", "title", "duration")))


def _playback_revision(track):
    identity = memory.identity(track)
    if identity is None:
        return _recording_revision(track)
    return identity, (track.get("isrc") or "").upper()


def _stream_key(track, failed, row):
    # Admission and library revision are checked separately for every API request.
    # Provider URLs are resolved under the server's credentials, independent of Telegram users.
    token = _yandex_token() if _playable_yandex_id(track) and "yandex" not in failed else ""
    auth = hashlib.sha256(token.encode()).digest() if token else None
    routing = (_ordered_sources(), _expanded_recording(track), policy.pilot_artist(track),
               policy.hitmo_disabled(), rollout.yandex_audio_disabled(),
               os.getenv("BETA_YANDEX_HEDGE", "1") == "1")
    return (recording_key(track), failed, _playback_revision(track), _source_revision(row),
            _hls_enabled(), auth, policy.cache_revision(), routing)


def _checkpoint():
    probe = _probe.get()
    if probe and (probe["stop"].is_set() or monotonic() >= probe["deadline"]):
        raise TimeoutError("Play selection ended")
    return max(0.001, probe["deadline"] - monotonic()) if probe else None


def _needs_review():
    probe = _probe.get()
    if probe is not None:
        probe["review"] = True


def _identity_mismatch(track, candidate):
    if (has_censored_label(candidate["title"], track["title"])
            or has_censored_label(track["title"], candidate["title"])):
        return "version_label_conflict"
    if track.get("isrc") and candidate.get("isrc") and track["isrc"] != candidate["isrc"]:
        return "isrc_mismatch"
    match = ArtistImportMatch(track["artist"], track["title"], recording_duration_ms(track),
                              confirmed_only=True)
    return match.mismatch(candidate["title"], candidate["artist"])

_streams = OrderedDict()
_negative = OrderedDict()
_refreshes = {}
_pending_resolutions = {}
_resolution_waiters = Counter()
_suggestion_checks = {}
_preparing = None
_foreground = 0
_queue_preparing = False
_visible_misses = OrderedDict()
_visible_provider_until = {}
SCHEMA = """
CREATE TABLE IF NOT EXISTS external_playback (
    id TEXT PRIMARY KEY,
    recording TEXT NOT NULL,
    provider TEXT,
    source_id TEXT,
    page_url TEXT,
    cover_url TEXT,
    cover_priority INTEGER NOT NULL DEFAULT 0,
    pending INTEGER NOT NULL DEFAULT 0,
    moderated INTEGER NOT NULL DEFAULT 0,
    verified_duration INTEGER
);
CREATE TABLE IF NOT EXISTS external_recording_suggestions (
    recording_id TEXT NOT NULL REFERENCES external_playback(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    page_url TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (recording_id, page_url)
);
CREATE INDEX IF NOT EXISTS idx_moderated_library_playback
    ON external_playback(json_extract(recording, '$.source_id'))
    WHERE moderated=1 AND json_extract(recording, '$.provider')='library';
CREATE TABLE IF NOT EXISTS external_playback_verified_sources (
    recording_id TEXT NOT NULL REFERENCES external_playback(id) ON DELETE CASCADE,
    revision TEXT NOT NULL,
    provider TEXT NOT NULL,
    source_id TEXT NOT NULL,
    page_url TEXT NOT NULL,
    duration INTEGER NOT NULL,
    format TEXT NOT NULL,
    verified_at INTEGER NOT NULL,
    successes INTEGER NOT NULL DEFAULT 1,
    failures INTEGER NOT NULL DEFAULT 0,
    last_status TEXT NOT NULL DEFAULT 'verified',
    last_checked_at INTEGER NOT NULL,
    last_probe_ms INTEGER,
    PRIMARY KEY (recording_id, revision, provider)
);
CREATE INDEX IF NOT EXISTS idx_external_verified_recent
    ON external_playback_verified_sources(verified_at DESC);
""" + memory.SCHEMA

SUGGESTION_REASONS = {
    "admin_review": "Версия отправлена администратором на проверку.",
    "title": "РќР°Р·РІР°РЅРёРµ Р·Р°РїРёСЃРё РЅРµ СЃРѕРІРїР°РґР°РµС‚ СЃ РєР°СЂС‚РѕС‡РєРѕР№.",
    "credits": "РЎРѕСЃС‚Р°РІ РёСЃРїРѕР»РЅРёС‚РµР»РµР№ РЅРµ СЃРѕРІРїР°РґР°РµС‚ СЃ РєР°СЂС‚РѕС‡РєРѕР№.",
    "version": "РќРµ СЃРѕРІРїР°РґР°РµС‚ РІРµСЂСЃРёСЏ Р·Р°РїРёСЃРё.",
    "duration": "РќРµ СѓРґР°Р»РѕСЃСЊ РїРѕРґС‚РІРµСЂРґРёС‚СЊ СЃРѕРІРїР°РґРµРЅРёРµ РґР»РёС‚РµР»СЊРЅРѕСЃС‚Рё.",
    "stream": "РќРµ СѓРґР°Р»РѕСЃСЊ РїРѕРґС‚РІРµСЂРґРёС‚СЊ РїРѕР»РЅС‹Р№ РїРѕС‚РѕРє РґР»СЏ СЌС‚РѕР№ Р·Р°РїРёСЃРё.",
    "uncensored": "РџРѕР»РЅС‹Р№ РїРѕС‚РѕРє РЅР°Р№РґРµРЅ. РўСЂРµР±СѓРµС‚СЃСЏ РїРѕРґС‚РІРµСЂРґРёС‚СЊ, С‡С‚Рѕ Р·Р°РїРёСЃСЊ Р±РµР· Р·Р°РїРёРєРѕРІ.",
}


def suggestion_page(url):
    page = url.strip().rstrip("/")
    if streams.soundcloud_track_page(page) and page.split("/")[-1].lower() not in {
        "sets", "tracks", "albums", "reposts", "likes", "popular-tracks", "comments", "followers", "following",
    }:
        return "soundcloud", page
    if streams.hitmo_track_page(page):
        if urlsplit(page).path.startswith("/song/"):
            prefix, number = page.rsplit("/", 1)
            page = f"{prefix}/{int(number)}"
        return "hitmo", page
    raise ValueError("РЈРєР°Р¶РёС‚Рµ РїСѓР±Р»РёС‡РЅСѓСЋ СЃСЃС‹Р»РєСѓ РЅР° РѕС‚РґРµР»СЊРЅСѓСЋ Р·Р°РїРёСЃСЊ SoundCloud РёР»Рё Hitmo Р±РµР· РїР°СЂР°РјРµС‚СЂРѕРІ.")


def library_recording(track):
    return dict(provider="library", source_id=f'{track["id"]}:{track["media_revision"]}',
                artist=track["artist"], title=track["title"], duration=track["duration"], url=None)


async def library_recording_is_current(track):
    track_id, _ = track["source_id"].split(":")
    current = await db.get_track_by_id(int(track_id), approved_only=True)
    return bool(current and all(track.get(key) == value for key, value in library_recording(current).items()))


async def library_choices(ids):
    async with db.get_db(read_only=True) as conn, conn.execute("""
        SELECT t.id, e.recording FROM tracks t JOIN external_playback e
          ON json_extract(e.recording, '$.provider')='library'
          AND json_extract(e.recording, '$.source_id')=t.id || ':' || t.media_revision
          AND json_extract(e.recording, '$.title')=t.title
          AND json_extract(e.recording, '$.artist')=t.artist
          AND json_extract(e.recording, '$.duration') IS t.duration
        WHERE t.id IN (SELECT value FROM json_each(?)) AND t.status='approved'
          AND e.moderated=1 AND e.provider IN ('soundcloud', 'hitmo')
    """, (json.dumps(ids),)) as cursor:
        return {row["id"]: json.loads(row["recording"]) for row in await cursor.fetchall()}


def _legacy_recording_key(track):
    identity = [metadata_key(track["artist"]), metadata_key(track["title"]), track["duration"], track.get("isrc")]
    if not track["duration"]:
        identity.extend((track["provider"], track["source_id"]))
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def _catalog_recording_key(track):
    identity = [_legacy_recording_key(track), track["provider"], track.get("source_id"), track.get("url")]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def recording_key(track):
    if track["provider"] != "library" and (source_id := catalog.yandex_track_id(track)):
        return hashlib.sha256(f"yandex:track:{source_id}".encode()).hexdigest()
    return _catalog_recording_key(track)


def _signed_expiry(url):
    query = {key.lower(): values for key, values in parse_qs(urlsplit(url).query).items()}
    try:
        deadlines = [int(value) for key in ("expires", "exp") for value in query.get(key, ())]
        for prefix in ("x-amz-", "x-goog-"):
            if prefix + "expires" in query:
                date, = query[prefix + "date"]
                seconds, = query[prefix + "expires"]
                started = datetime.strptime(date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                deadlines.append(started.timestamp() + int(seconds))
        for policy in query.get("policy", ()):
            decoded = json.loads(base64.b64decode(policy.translate(str.maketrans("-_~", "+=/"))))
            deadlines.extend(int(statement["Condition"]["DateLessThan"]["AWS:EpochTime"])
                             for statement in decoded["Statement"])
        return min(deadlines) if deadlines else None
    except (ValueError, KeyError, TypeError, OverflowError, binascii.Error):
        return 0


def _stream_cache_lifetime(url, provider=None, *, hls=False):
    expires = _signed_expiry(url)
    if expires is None:
        if not hls and provider == "hitmo" and _hitmo_co_media(url):
            return HITMO_READY_TTL
        return 20 if hls else {"soundcloud": 20, "yandex": 15}.get(provider, STREAM_CACHE_TTL)
    ceiling = 300 if hls else {"soundcloud": 600, "hitmo": 480, "yandex": 60}.get(provider, 480)
    remaining = expires - time()
    return max(0, min(ceiling, remaining - (10 if remaining > 30 else 3)))


def _hitmo_co_media(url):
    from backend.hitmo_parser import HITMO_CANONICAL

    parsed = urlsplit(url)
    return (f"{parsed.scheme}://{parsed.netloc}" == HITMO_CANONICAL
            and parsed.path.startswith("/stream/"))


def _client_bound_url(url):
    fields = {name.lower() for name in parse_qs(urlsplit(url).query, keep_blank_values=True)}
    return bool(fields.intersection({"ip", "client_ip", "user_id", "session_id", "session_token"}))


def exact(track, candidate):
    duration = track["duration"]
    return bool(duration and candidate.get("duration") and durations_match(recording_duration_ms(track), recording_duration_ms(candidate))
                and _identity_mismatch(track, candidate) is None)


def _verify_mp3(url, duration, *, saved_hitmo=False):
    state = _probe.get()
    if state is None:
        return streams.verify_mp3_duration(url, duration)
    checks = state.setdefault("mp3_checks", {})
    key = (url, duration, saved_hitmo)
    if key in checks:
        diag.mark("verification_reused", "same_media_url")
    else:
        options = {"saved_hitmo": True} if saved_hitmo else {}
        checks[key] = streams.verify_mp3_duration(url, duration, **options)
    return checks[key]


def _playable_yandex_id(track):
    if rollout.yandex_audio_disabled():
        return None
    source_id = catalog.yandex_track_id(track)
    if policy.excluded("yandex", source_id):
        return None
    if _explicit_pilot(track):
        return None
    return source_id


def _explicit_pilot(track):
    return policy.pilot_artist(track) and bool(
        track.get("explicit") or re.search(r"\bexplicit\b", track["title"], re.I)
    )


def _result_allowed(track, result):
    if result.get("status") != "ready":
        return True
    if result["provider"] == "yandex" and not _playable_yandex_id(track):
        return False
    if result["provider"] == "hitmo" and policy.hitmo_disabled():
        return False
    source = result.get("memory_source")
    return not source or not policy.excluded(*source)



def _soundcloud(track, page, *, validate_recording=None):
    from backend import downloader

    if not streams.soundcloud_track_page(page) or policy.excluded("soundcloud", page=page):
        return None
    details = {}
    match = ArtistImportMatch(track["artist"], track["title"], recording_duration_ms(track), confirmed_only=True)
    with diag.measure("soundcloud_metadata_and_url"):
        match_status = downloader.inspect_soundcloud_metadata(page, match, details=details, include_streams=True)
    if policy.excluded("soundcloud", details.get("source_id")):
        diag.mark("soundcloud", "source_excluded")
        return None
    if validate_recording and details.get("source_title") and not validate_recording(details):
        return None
    if match_status != "match":
        if match_status != "mismatch" and _probe.get() is not None:
            raise SoundCloudUnavailable(match_status)
        reason = details.get("reason") or match_status
        if reason not in ("timeout", "http_403", "version_label_conflict", "title_mismatch",
                          "conflicting_artists", "missing_artists", "extra_artists", "mismatch"):
            reason = "metadata_or_stream_unavailable"
        diag.mark("soundcloud", reason)
        return None
    if details.get("source_title") and has_censored_label(track["title"], details["source_title"]):
        diag.mark("soundcloud", "version_label_conflict")
        return None
    source_duration = details.get("source_duration")
    if not durations_match(recording_duration_ms(track), round((source_duration or 0) * 1000)):
        diag.mark("soundcloud", "duration_mismatch")
        return None
    for url in details["progressive_urls"]:
        _checkpoint()
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.netloc == parsed.hostname
                and parsed.hostname.endswith((".sndcdn.com", ".soundcloud.com"))
                and not _client_bound_url(url)
                and _verify_mp3(url, recording_duration_ms(track) / 1000)):
            return details["source_id"] or page, page, url, catalog._cover(details["artwork"])
    probe = _probe.get()
    hls = details.get("hls_urls") if source_duration and _hls_enabled() else None
    if hls and not _client_bound_url(hls[0]) and not (probe and probe.get("hls_checked")):
        _checkpoint()
        if probe:
            probe["hls_checked"] = True
        started = monotonic()
        with diag.measure("soundcloud_hls_manifest"):
            lifetime = streams.verify_soundcloud_hls(hls[0], recording_duration_ms(track) / 1000,
                                                     lambda url: _stream_cache_lifetime(url, "soundcloud", hls=True),
                                                     source_duration=source_duration)
        if lifetime and started + lifetime > monotonic():
            return (details["source_id"] or page, page, hls[0], catalog._cover(details["artwork"]),
                    started + lifetime)
    diag.mark("soundcloud", "no_verified_full_stream" if details["progressive_urls"] or hls else "no_supported_full_format")
    return None


def _hitmo(track, page, image=None, *, validate_recording=None):
    if not streams.hitmo_track_page(page):
        return None
    if policy.excluded("hitmo", page=page):
        diag.mark("hitmo", "recording_mismatch")
        return None
    options = {}
    if validate_recording:
        options["validate_recording"] = validate_recording
    elif (state := _probe.get()) and state.get("direct_only"):
        expected_path = urlsplit(page).path.rstrip("/")

        def verify_page_metadata(html):
            matches = [item for item in catalog._hitmo_rows(html, page)
                       if urlsplit(item["url"]).path.rstrip("/") == expected_path]
            verified = not matches or any(
                _identity_mismatch(track, item) is None
                and (not item["duration"] or durations_match(recording_duration_ms(track), recording_duration_ms(item)))
                for item in matches
            )
            if not verified:
                diag.mark("hitmo", "recording_mismatch")
            return verified

        options["validate_metadata"] = verify_page_metadata
        if page.startswith(streams._HITMO_CANONICAL + "/track/"):
            options["verify_media_on_get"] = True
    url = streams._resolve_hitmo(page, **options)
    _checkpoint()
    verification = {"saved_hitmo": True} if url and _hitmo_co_media(url) and options.get("verify_media_on_get") else {}
    if url and not _client_bound_url(url) and _verify_mp3(url, recording_duration_ms(track) / 1000, **verification):
        return urlsplit(page).path.strip("/").split("/")[-1], page, url, image
    diag.mark("hitmo", "no_verified_full_stream" if url else "no_supported_full_format")
    return None


def _search_query(track):
    title = re.sub(r"\s*\(explicit\)", "", track["title"], flags=re.IGNORECASE).strip()
    return f"{track['artist']} {title}".casefold()


def _resolve(track, provider, page=None, *, skip_page=None, seen=None):
    probe = _soundcloud if provider == "soundcloud" else _hitmo
    if page:
        if not track["duration"]:
            return None
        if provider == "hitmo" and page == track["url"]:
            return probe(track, page, track.get("cover_url"))
        return probe(track, page)
    diag.mark("playback_memory_global_search", provider)
    with diag.measure(f"search_{provider}"):
        candidates, _ = catalog.search_page_sync(provider, _search_query(track), 0)
    _checkpoint()
    if track["provider"] == provider:
        candidates = [track, *candidates]
    return _ranked_probe(track, provider, candidates, seen if seen is not None else set(), skip_page)


def _ranked_probe(track, provider, candidates, seen, skip_page=None, *, trusted_profile=None):
    probe = _soundcloud if provider == "soundcloud" else _hitmo
    if not candidates:
        diag.mark(provider, "no_candidates")
    ranked = []
    preferred = set()
    if provider == "soundcloud" and os.getenv("PUBLIC_BETA") == "1":
        from backend.downloader import split_artists
        preferred = {policy.PROFILES[name.casefold()][0] for name in split_artists(track["artist"])
                     if name.casefold() in policy.PROFILES}
    rejected = set()
    for item in candidates:
        if item["url"] == skip_page or item["url"] in seen:
            continue
        reason = _identity_mismatch(track, item)
        if reason and trusted_profile and not item.get("credited_artist"):
            profile, artist = trusted_profile
            if (item.get("uploader_url") or "").rstrip("/").casefold() == profile.casefold():
                reason = _identity_mismatch(track, {**item, "artist": artist})
        if reason:
            rejected.add(reason)
            continue
        if not track["duration"] or not item.get("duration"):
            rejected.add("missing_duration")
            _needs_review()
            continue
        delta = abs(recording_duration_ms(item) - recording_duration_ms(track))
        if durations_match(recording_duration_ms(track), recording_duration_ms(item)):
            isrc_match = bool(track.get("isrc") and track["isrc"] == item.get("isrc"))
            uploader = urlsplit(item["url"]).path.strip("/").split("/", 1)[0].casefold()
            ranked.append((uploader not in preferred, not isrc_match, delta,
                           item["url"] != track["url"], -item.get("popularity", 0), item))
        else:
            rejected.add("duration_mismatch")
    for reason in sorted(rejected):
        diag.mark(provider, reason)
    ranked.sort(key=lambda row: row[:-1])
    if (observations := _candidate_observation.get()) is not None and len(observations[0]) < 32:
        for *_, card in ranked[:32]:
            if (candidate := memory.candidate_page(provider, card)) is not None:
                observations[0].add(candidate)
            if len(observations[0]) >= 32:
                break
    hitmo_network_error = None
    for *_, item in ranked:
        _checkpoint()
        url = item["url"]
        if url in seen:
            continue
        seen.add(url)
        try:
            result = probe(track, url) if provider == "soundcloud" else probe(track, url, item.get("cover_url"))
        except (requests.Timeout, requests.ConnectionError) as error:
            if provider != "hitmo":
                raise
            hitmo_network_error = error
            diag.mark("hitmo", "candidate_network_error")
            continue
        if result:
            return result
    if hitmo_network_error is not None:
        raise hitmo_network_error
    return None


def _soundcloud_scopes(track):
    from backend import downloader

    release = track.get("release") or {}
    if release.get("source") in {"yandex", "yandex_live"}:
        # Operator-confirmed mapping from a Yandex album ID to a public SoundCloud set.
        try:
            bindings = json.loads(os.getenv("BETA_SOUNDCLOUD_RELEASE_BINDINGS", "{}"))
        except ValueError:
            bindings = {}
        if isinstance(bindings, dict):
            page = bindings.get(str(release.get("id")))
            if isinstance(page, str) and re.fullmatch(
                    r"https://soundcloud\.com/[\w-]+/sets/[\w-]+/?", page, re.ASCII):
                yield "release", page.rstrip("/"), None
    scoped = set()
    if policy.enabled():
        for artist in downloader.split_artists(track["artist"]):
            if verified := policy.PROFILES.get(artist.casefold()):
                slug, _ = verified
                profile = "https://soundcloud.com/" + slug
                if slug == "ogbudek" and "будапеште" in track["title"].casefold():
                    yield "release", profile + "/sets/skuchayu-no-rabotayu", (profile, artist)
                scoped.add(profile)
                for section in ("tracks", "albums", "sets"):
                    yield "profile", profile + "/" + section, (profile, artist)
    page, artist = downloader._sc_trusted_page(track["artist"])
    if page and re.fullmatch(r"https://soundcloud\.com/[\w-]+/?", page, re.ASCII):
        profile = page.rstrip("/")
        if profile not in scoped:
            yield "profile", profile + "/tracks", (profile, artist)


def _catalog_page(track, provider):
    if provider != track["provider"]:
        return None
    valid_page = streams.hitmo_track_page if provider == "hitmo" else streams.soundcloud_track_page
    url = track.get("url")
    if url and valid_page(url):
        return url
    if not url and provider == "hitmo":
        source_id = track.get("source_id") or ""
        if re.fullmatch(r"hitmo:/track/[^/]+", source_id):
            page = streams._HITMO_CANONICAL + source_id.removeprefix("hitmo:")
            return page if valid_page(page) else None
        if re.fullmatch(r"hitmo:/song/[0-9]+", source_id):
            return "https://ru.hitmox.net" + source_id.removeprefix("hitmo:")
    return None


def _probe_provider(track, provider, page, stop, deadline, *, prepare=False, direct_only=False,
                    scopes=(), seen=None, cached_entry=None, probe_origin=None):
    from backend import downloader

    slot = _provider_slots[provider]
    reserved = _reserved_provider.get() == provider
    if prepare and not _prepare_slots[provider].acquire(blocking=False):
        return None, False, True
    with diag.measure(f"slot_{provider}"):
        if reserved:
            acquired = True
        elif prepare or stop.is_set():
            acquired = slot.acquire(blocking=False)
        else:
            acquired = slot.acquire(timeout=max(0, min(PROVIDER_SLOT_WAIT, deadline - monotonic())))
    if not acquired:
        if prepare:
            _prepare_slots[provider].release()
        diag.mark(provider, "busy")
        return None, False, True
    state = {"stop": stop, "deadline": deadline, "review": False, "direct_only": direct_only}
    token = _probe.set(state)
    io_token = diag.selection_checkpoint.set(_checkpoint)
    try:
        _checkpoint()
        if provider == "soundcloud" and soundcloud_cooldown_remaining():
            raise SoundCloudUnavailable(downloader._sc_cooldown_issue())
        connections = playback_connections() if provider == "hitmo" else nullcontext()
        with diag.measure(f"resolve_{provider}"), connections:
            transient = False
            defer_page = bool(scopes and policy.pilot_artist(track) and not policy.official_profile(page))
            if page and not defer_page and (direct_only or seen is None or page not in seen):
                if seen is not None:
                    seen.add(page)
                if result := _resolve(track, provider, page):
                    return result, False, False
            if direct_only or (prepare and page and not scopes):
                return None, False, False
            if scopes:
                for scope, listing, trusted_profile in scopes:
                    _checkpoint()
                    try:
                        with diag.measure(f"soundcloud_{scope}"):
                            if scope == "profile" and (policy.pilot_artist(track) or rollout.yandex_audio_disabled()):
                                candidates = catalog.cached_soundcloud_listing(listing)
                            else:
                                candidates = catalog.soundcloud_listing(listing)
                            result = _ranked_probe(track, provider, candidates, seen, trusted_profile=trusted_profile)
                    except (SoundCloudUnavailable, SoundCloudForbidden, requests.RequestException) as exc:
                        _mark_transient(provider, exc)
                        transient = True
                        continue
                    if result:
                        return result, False, False
                if defer_page and page and (result := _resolve(track, provider, page)):
                    return result, False, False
                if prepare and not policy.pilot_artist(track):
                    return None, state["review"], transient
            _checkpoint()
            if cached_entry and (not seen or cached_entry.page_url not in seen):
                cached_page = cached_entry.page_url
                state["direct_only"] = True
                state["deadline"] = min(deadline, monotonic() + CACHE_PAGE_BUDGET)
                try:
                    candidate = _resolve(track, provider, cached_page)
                    if candidate and str(candidate[0]) == cached_entry.source_id and _probe_media_allowed(provider, candidate):
                        if probe_origin is not None:
                            probe_origin["result"] = "search_cache"
                        return (*candidate[:3], candidate[3] or cached_entry.cover_url, *candidate[4:]), False, False
                except (requests.RequestException, SoundCloudForbidden, SoundCloudUnavailable,
                        RuntimeError, OSError, ValueError):
                    diag.mark("search_cache", "renewal_failed")
                finally:
                    state["direct_only"] = direct_only
                    state["deadline"] = deadline
                if seen is None:
                    seen = set()
                seen.add(cached_page)
                _checkpoint()
            options = {"skip_page": page} if page else {}
            if seen is not None:
                options["seen"] = seen
            result = _resolve(track, provider, None, **options)
            if result and probe_origin is not None:
                if _probe_media_allowed(provider, result):
                    probe_origin["result"] = "new_search"
                else:
                    result, transient = None, True
        return result, state["review"], transient
    except (requests.RequestException, SoundCloudForbidden, SoundCloudUnavailable, RuntimeError, OSError, ValueError) as exc:
        _mark_transient(provider, exc)
        return None, state["review"], True
    finally:
        diag.selection_checkpoint.reset(io_token)
        _probe.reset(token)
        if prepare:
            _prepare_slots[provider].release()
        if not reserved:
            slot.release()


def _mark_transient(provider, exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, (TimeoutError, requests.Timeout)):
        reason = "budget_elapsed"
    elif (isinstance(exc, SoundCloudUnavailable) and str(exc) in {"rate_limited", "http_429"}
          or status == 429):
        reason = "http_429"
    elif status in (401, 403) or isinstance(exc, SoundCloudForbidden):
        reason = "authorization_or_access_denied"
    elif status in (404, 410):
        reason = "source_missing"
    elif isinstance(exc, requests.ConnectionError):
        reason = "network_error"
    else:
        reason = "temporarily_unavailable"
    if reason in ("http_429", "budget_elapsed"):
        playback_admission.observe_provider_pressure(provider)
    diag.mark(provider, reason)


async def legacy_sources(track_ids):
    if not track_ids:
        return {}
    async with db.get_db(read_only=True) as conn, conn.execute(
        """SELECT s.track_id, s.provider, s.page_url, t.file_path
            FROM external_track_sources s JOIN tracks t ON t.id=s.track_id
            WHERE s.track_id IN (SELECT value FROM json_each(?))""", (json.dumps(track_ids),),
    ) as cursor:
        sources = {row["track_id"]: row for row in await cursor.fetchall()}
    if beta.admin_only() and (missing := set(track_ids) - sources.keys()):
        # Older backup snapshots retain public source pages in the tracks table.
        # The playback resolver still checks identity and duration before using them.
        async with db.get_db(read_only=True) as conn, conn.execute("""
            SELECT id AS track_id, source AS provider, source_url AS page_url, file_path
            FROM tracks WHERE id IN (SELECT value FROM json_each(?))
                AND status='approved' AND source_url IS NOT NULL
        """, (json.dumps(sorted(missing)),)) as cursor:
            for row in await cursor.fetchall():
                page = row["page_url"]
                if (row["provider"] == "soundcloud" and streams.soundcloud_track_page(page)
                        or row["provider"] == "hitmo" and streams.hitmo_track_page(page)):
                    sources[row["track_id"]] = row
    return sources


async def saved(track_id):
    return await _source_read(("saved", track_id), _read_saved, track_id)


async def _source_read(key, read, *args):
    if not _queued_playback():
        return await read(*args)
    state = _admission_state()
    task = state.reads_in_progress.get(key)
    if task is None:
        async def run():
            try:
                async with state.source_reads:
                    # Join only before taking a SQLite snapshot.
                    state.reads_in_progress.pop(key, None)
                    return await read(*args)
            finally:
                if state.reads_in_progress.get(key) is asyncio.current_task():
                    del state.reads_in_progress[key]

        task = asyncio.create_task(run())
        state.reads_in_progress[key] = task
        state.source_workers.add(task)

        def finish(done):
            state.source_workers.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
    return await asyncio.shield(task)


async def _read_saved(track_id):
    with diag.measure("saved_source_db"):
        async with db.get_db(read_only=True) as conn, conn.execute(
            "SELECT * FROM external_playback WHERE id=?", (track_id,),
        ) as cursor:
            return await cursor.fetchone()


async def _move_recording(old_id, track_id, *, keep_source):
    async with db.get_db() as conn:
        cursor = await conn.execute("""
            INSERT OR IGNORE INTO external_playback (
                id, recording, provider, source_id, page_url, cover_url, cover_priority,
                pending, moderated, verified_duration
            )
            SELECT ?, recording,
                   CASE WHEN ? OR moderated=1 THEN provider END,
                   CASE WHEN ? OR moderated=1 THEN source_id END,
                   CASE WHEN ? OR moderated=1 THEN page_url END,
                   cover_url, cover_priority, pending, moderated, verified_duration
            FROM external_playback WHERE id=?
        """, (track_id, keep_source, keep_source, keep_source, old_id))
        if cursor.rowcount:
            await conn.execute("UPDATE external_recording_suggestions SET recording_id=? WHERE recording_id=?",
                               (track_id, old_id))
            if keep_source:
                await conn.execute("UPDATE external_playback_verified_sources SET recording_id=? WHERE recording_id=?",
                                   (track_id, old_id))
            await conn.execute("DELETE FROM external_playback WHERE id=?", (old_id,))
        await conn.commit()
    return await _read_saved(track_id)


async def _saved_recording(track, track_id):
    return await _source_read(("recording", track_id, _playback_revision(track)),
                              _read_saved_recording, track, track_id)


async def _read_saved_recording(track, track_id):
    legacy_id = _legacy_recording_key(track)
    old_id = _catalog_recording_key(track)
    old = None
    with diag.measure("saved_source_db"):
        async with db.get_db(read_only=True) as conn:
            async with conn.execute(
                "SELECT * FROM external_playback WHERE id IN (?, ?)", (track_id, legacy_id),
            ) as cursor:
                rows = {row["id"]: row for row in await cursor.fetchall()}
            if track_id in rows:
                return rows[track_id]
            if old_id != track_id:
                yandex_id = catalog.yandex_track_id(track)
                async with conn.execute("""
                    SELECT id FROM external_playback
                    WHERE id<>? AND (id=? OR json_extract(recording, '$.yandex_track_id')=?
                        OR (json_extract(recording, '$.provider')='yandex'
                            AND json_extract(recording, '$.source_id')=?))
                    ORDER BY moderated DESC, verified_duration IS NULL, id<>? LIMIT 1
                """, (legacy_id, old_id, yandex_id, yandex_id, old_id)) as cursor:
                    old = await cursor.fetchone()
    if old:
        return await _move_recording(old["id"], track_id, keep_source=True)
    legacy = rows.get(legacy_id)
    if legacy and (legacy["moderated"] or legacy["pending"]) and (
        recording_key(json.loads(legacy["recording"])) == track_id
    ):
        return await _move_recording(legacy_id, track_id, keep_source=False)
    return None


async def saved_choices(track_ids):
    if not track_ids:
        return {}
    async with db.get_db(read_only=True) as conn, conn.execute("""
        SELECT id, cover_url, cover_priority FROM external_playback
        WHERE id IN (SELECT value FROM json_each(?))
    """, (json.dumps(track_ids),)) as cursor:
        return {row["id"]: row for row in await cursor.fetchall()}


async def _store(track, source, *, moderated=False, duration, media_format="mp3", probe_ms=None,
                 keep_primary=False):
    provider, source_id, page, _, image = source
    if policy.excluded(provider, source_id, page):
        return
    track_id = recording_key(track)
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT INTO external_playback (id, recording, provider, source_id, page_url,
                                           cover_url, cover_priority, pending, moderated, verified_duration)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET recording=excluded.recording,
                provider=excluded.provider, source_id=excluded.source_id,
                page_url=excluded.page_url, pending=excluded.pending, moderated=excluded.moderated,
                cover_url=CASE WHEN cover_priority < excluded.cover_priority
                              THEN excluded.cover_url ELSE cover_url END,
                cover_priority=max(cover_priority, excluded.cover_priority),
                verified_duration=excluded.verified_duration
            WHERE excluded.moderated=1 OR external_playback.provider='yandex' OR (external_playback.moderated=0
                AND (NOT ? OR external_playback.provider IS NULL))
        """, (track_id, json.dumps(track, ensure_ascii=False), provider, source_id,
              page, image, 2 if image else 0, 0, int(moderated), duration, keep_primary))
        if provider in PROVIDERS and source_id and page:
            await conn.execute("""
                INSERT INTO external_playback_verified_sources
                    (recording_id, revision, provider, source_id, page_url, duration, format,
                     verified_at, last_checked_at, last_probe_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, unixepoch(), unixepoch(), ?)
                ON CONFLICT(recording_id, revision, provider) DO UPDATE SET
                    source_id=excluded.source_id, page_url=excluded.page_url, duration=excluded.duration,
                    format=excluded.format, verified_at=excluded.verified_at,
                    last_checked_at=excluded.last_checked_at, last_status='verified',
                    last_probe_ms=excluded.last_probe_ms,
                    successes=CASE WHEN source_id=excluded.source_id AND page_url=excluded.page_url
                        THEN successes+1 ELSE 1 END,
                    failures=CASE WHEN source_id=excluded.source_id AND page_url=excluded.page_url
                        THEN failures ELSE 0 END
            """, (track_id, _recording_revision(track), provider, str(source_id), page, duration,
                  media_format, probe_ms))
            await conn.execute("""
                DELETE FROM external_playback_verified_sources WHERE rowid IN (
                    SELECT rowid FROM external_playback_verified_sources
                    ORDER BY verified_at DESC, rowid DESC LIMIT -1 OFFSET ?
                )
            """, (SOURCE_HISTORY_LIMIT,))
        if provider in ("soundcloud", "hitmo") and source_id and page:
            # Keep each verified variant in the same writer transaction.
            await _remember_verified_page(track, provider, source_id, page, duration, media_format, conn=conn)
        await conn.commit()
    if moderated:
        invalidate(track_id)


async def _remember_verified_page(track, provider, source_id, page, duration, media_format, *, conn=None):
    try:
        return await memory.remember_verified(track, dict(provider=provider, source_id=str(source_id),
            page_url=page, format=media_format, duration=duration), conn=conn)
    except OperationalError:
        # A telemetry/store lock must not block a verified stream.
        diag.mark("playback_memory", "storage_unavailable")
        return False


async def _saved_alternatives(track, providers):
    async with db.get_db() as conn, conn.execute("""
        SELECT provider, source_id, page_url, duration FROM external_playback_verified_sources
        WHERE recording_id=? AND revision=? AND verified_at >= unixepoch()-2592000
        ORDER BY verified_at DESC
    """, (recording_key(track), _recording_revision(track))) as cursor:
        return [row for row in await cursor.fetchall() if row["provider"] in providers]


async def _record_saved_failures(track, observations):
    async with db.get_db() as conn:
        await conn.executemany("""
            UPDATE external_playback_verified_sources
            SET failures=failures+1, last_status=?, last_probe_ms=?, last_checked_at=unixepoch()
            WHERE provider=? AND page_url=? AND recording_id=? AND revision=?
        """, [(*observation, recording_key(track), _recording_revision(track)) for observation in observations])
        await conn.commit()


def _moderator_choice(row):
    if (row and row["moderated"] and row["provider"] in PROVIDERS
            and not policy.excluded(row["provider"], row["source_id"], row["page_url"])):
        return row["provider"], row["source_id"], row["page_url"], row["verified_duration"]
    return None


def _honor_moderated_source(choice, result):
    if not choice:
        return result
    if result["status"] != "ready" or choice[:3] != result.get("memory_source"):
        # A transient failure is not permission to change a person's chosen version.
        return {"status": "pinned_unavailable"}
    return result


def moderation_stamp(row):
    choice = _moderator_choice(row)
    if choice:
        return hashlib.sha256(json.dumps(_source_revision(row)).encode()).hexdigest()
    return None


def _memory_source(provider, source_id, page, started, *, verified_duration=None):
    if provider == "yandex":
        if not re.fullmatch(r"[0-9]+", str(source_id)):
            return {}
    else:
        try:
            page_provider, page = suggestion_page(page)
        except (AttributeError, ValueError):
            return {}
        if provider != page_provider:
            return {}
        if provider == "hitmo":
            if str(source_id) != page.rsplit("/", 1)[-1]:
                return {}
        elif str(source_id).rstrip("/") == page:
            source_id = page
        elif not re.fullmatch(r"[0-9]+", str(source_id)):
            return {}
    return {"memory_source": (provider, str(source_id), page),
            "memory_checked": int(time()),
            "memory_duration": verified_duration,
            "memory_probe_ms": round((monotonic() - started) * 1000)}


@dataclass
class _Preparation:
    task: asyncio.Task
    stop: Event
    identity: tuple
    visible: viewport.Attempt | None
    kind: str = "next"
    key: tuple | None = None
    promoted: bool = False
    started_at: float = 0
    deadline: float = 0
    provider: str | None = None
    saved_soundcloud: bool = False


async def prepare(track, *, refresh_generation=None, visible=None, kind="next"):
    global _queue_preparing
    if visible is not None:
        kind = "visible"
    identity = (recording_key(track), _playback_revision(track), _hls_enabled())
    active = _preparing
    if active and active.identity == identity and not active.stop.is_set() and not refresh_generation:
        return await asyncio.shield(active.task)
    if not playback_admission.allow_background(kind=kind):
        return None
    if kind != "next" or refresh_generation:
        if viewport_busy():
            return None
        return await _start_preparation(track, identity, refresh_generation, visible, kind)

    if _queue_preparing:
        return None
    _queue_preparing = True
    try:
        active = _preparing
        if active and active.kind != "next" and not _foreground:
            if active.identity != identity and not active.promoted:
                active.stop.set()
            await asyncio.shield(active.task)
        if _preparing or _pending_resolutions or _foreground:
            return None
        return await _start_preparation(track, identity, None, None, kind)
    finally:
        _queue_preparing = False


def viewport_busy():
    return bool(_preparing or _foreground or _queue_preparing or _pending_resolutions)


def preparation_load():
    running = _preparing and not _preparing.promoted
    return {
        "running": int(bool(running)),
        "queued": int(bool(_queue_preparing and _preparing and _preparing.kind != "next")),
        "running_ms": round((monotonic() - _preparing.started_at) * 1000) if running else 0,
    }


def resolution_load():
    state = _admission_state()
    return {"active": state.active, "queued": state.queued, "clients": _foreground}


async def stop_pending_playback():
    state = _admission_state()
    tasks = set(_pending_resolutions.values()) | set(_refreshes.values()) | set(state.references.values())
    for search in tuple(state.searches.values()):
        search.stop.set()
        tasks.add(search.task)
    if _preparing:
        _preparing.stop.set()
        tasks.add(_preparing.task)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    remaining = state.source_workers | state.provider_workers
    if remaining:
        # Complete SQLite cleanup and let blocking probes release their slots.
        await asyncio.wait(remaining, timeout=2)


async def _start_preparation(track, identity, refresh_generation, visible, kind):
    global _preparing
    stop = Event()
    task = asyncio.create_task(_prepare_stream(track, stop, refresh_generation, visible, kind))
    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    _preparing = _Preparation(task, stop, identity, visible, kind=kind, started_at=monotonic())
    try:
        # A disconnected background caller must not cancel work joined by Play.
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if _preparing and _preparing.task is task and not _preparing.promoted:
            stop.set()
        raise


async def _prepare_stream(track, stop, refresh_generation, visible, kind):
    global _preparing
    try:
        track_id = recording_key(track)
        expanded = _expanded_recording(track)
        async def current_source():
            return await (_saved_recording(track, track_id) if expanded else saved(track_id))

        previous = await current_source()
        key = _stream_key(track, frozenset(), previous)
        _preparing.key = key
        cached = _streams.get(key)
        if refresh_generation and (not cached or cached[1]["generation"] != refresh_generation
                                   or not previous or cached[1]["provider"] != previous["provider"]):
            return None
        if not refresh_generation and cached and monotonic() < cached[0] and _result_allowed(track, cached[1]):
            return cached[1]["generation"]
        if _pending_resolutions or stop.is_set() or (visible and (
                _foreground and not _preparing.promoted
                or monotonic() < _visible_misses.get(key, 0)
                or monotonic() < _negative.get(key, 0))):
            return None
        scopes = ()
        compatible = _source_matches_recording(track, previous)
        if _moderator_choice(previous) and not compatible:
            return None
        ordered = (_ordered_sources() or policy.pilot_artist(track)) and not refresh_generation and not _moderator_choice(previous)
        known_source = None
        yandex_id = _playable_yandex_id(track) if _yandex_token() else None
        if not refresh_generation and not _moderator_choice(previous):
            sources = await memory.known(track)
            if expanded:
                sources = sorted(sources, key=lambda source: (
                    not source["plays"], source["last_probe_status"] is not None, source["provider"] != "soundcloud"))
            if ordered:
                sources = sorted(sources, key=lambda source: source["provider"] != "soundcloud")
            for source in sources:
                if policy.excluded(source["provider"], source["source_id"], source["page_url"]):
                    continue
                if not durations_match(recording_duration_ms(track), recording_duration_ms(source)):
                    continue
                if source["format"] == "hls" and not _hls_enabled():
                    continue
                if (source["provider"] in PROVIDERS and source["page_url"]
                        or source["provider"] == "yandex" and source["source_id"] == yandex_id):
                    known_source = source
                    break
        saved_hitmo = (kind == "next" and known_source and known_source["provider"] == "hitmo"
                       and not policy.pilot_artist(track))
        if ordered and not saved_hitmo and (not known_source or known_source["provider"] != "soundcloud"
                        or policy.pilot_artist(track) and not policy.official_profile(known_source["page_url"])):
            known_source = None
            provider, duration = "soundcloud", track["duration"]
            page = (previous["page_url"] if compatible and previous["provider"] == provider
                    else _catalog_page(track, provider))
            scopes = tuple(_soundcloud_scopes(track))
        elif known_source:
            provider, page = known_source["provider"], known_source["page_url"]
            duration = track["duration"]
        elif (compatible and previous["provider"] in PROVIDERS
                and previous["page_url"]):
            provider, page = previous["provider"], previous["page_url"]
            duration = previous["verified_duration"] or track["duration"]
        elif expanded and not refresh_generation and not _catalog_page(track, track["provider"]):
            provider, page, duration = "soundcloud", None, track["duration"]
            scopes = tuple(_soundcloud_scopes(track))
        elif not refresh_generation and yandex_id and track["provider"] == "yandex":
            provider, page, duration = "yandex", None, track["duration"]
        elif not refresh_generation:
            provider = track["provider"] if track["provider"] in PROVIDERS else PROVIDERS[0]
            page = _catalog_page(track, provider)
            duration = track["duration"]
            scopes = tuple(_soundcloud_scopes(track))
            if scopes:
                provider, page = "soundcloud", None
        else:
            return None
        if not duration or stop.is_set():
            return None
        if provider == "hitmo" and policy.hitmo_disabled():
            provider, page, known_source = "soundcloud", _catalog_page(track, "soundcloud"), None
            scopes = tuple(_soundcloud_scopes(track))
        attempts = [(provider, page, known_source, scopes, None)]
        cache_snapshot = None
        # The next-track lane still does one probe at a time. Only after its
        # existing saved/catalog choices, allow reissuing a known cache page.
        if (kind == "next" and policy.enabled() and not refresh_generation and provider in PROVIDERS
                and not (known_source or compatible or page or scopes or _moderator_choice(previous))):
            catalog_pages = tuple((p, page) for p in PROVIDERS if (page := _catalog_page(track, p)))
            pilot = catalog.yandex_track_id(track) in YANIX_PILOT_IDS and rollout.mode() != "off"
            if not catalog_pages and (cache_snapshot := await search_cache.begin(track)):
                scope = _search_scope(track, ordered=ordered, expanded=expanded, pilot=pilot)
                entries = await search_cache.read(cache_snapshot, scope=scope)
                eligible = (provider,) if ordered or expanded or pilot else (provider, *(
                    p for p in PROVIDERS if p != provider))
                for cached_provider in eligible:
                    entry = entries.get(cached_provider)
                    if entry and _cached_entry_allowed(track, entry):
                        attempts.insert(0, (cached_provider, entry.page_url, None, (), entry))
                        break
        if ordered:
            hitmo = next((row for row in sources if row["provider"] == "hitmo"
                          and row["page_url"] and durations_match(recording_duration_ms(track), recording_duration_ms(row))), None)
            hitmo_page = hitmo["page_url"] if hitmo else _catalog_page(track, "hitmo")
            if not hitmo_page and compatible and previous["provider"] == "hitmo":
                hitmo_page = previous["page_url"]
            if not saved_hitmo or hitmo_page != page:
                attempts.append(("hitmo", hitmo_page, hitmo, (), None))
            if yandex_id:
                attempts.append(("yandex", None, None, (), None))
        match = result = None
        transient = False
        prepared_cache = False
        for provider, page, known_source, scopes, cached_entry in attempts:
            if provider == "hitmo" and policy.hitmo_disabled():
                continue
            if (provider == "soundcloud" and soundcloud_cooldown_remaining()
                    and _hitmo_full_audio_budget(track, ())):
                continue
            if stop.is_set():
                return None
            if not _preparing.promoted and not playback_admission.allow_background(
                kind=kind, provider=provider
            ):
                continue
            if visible and (monotonic() < _visible_provider_until.get(provider, 0)
                            or provider == "soundcloud" and soundcloud_cooldown_remaining()):
                viewport.increment("provider_backoff")
                continue
            probe_started = monotonic()
            budget = YANDEX_BUDGET if provider == "yandex" else 2
            if ordered:
                budget = {"soundcloud": 5, "hitmo": 2, "yandex": 4}[provider]
            if provider == "hitmo" and page and _hitmo_full_audio_budget(track, ()):
                budget = HITMO_PREPARE_BUDGET
            # Only a single saved page can benefit from finishing the same probe.
            # Searches and provider races keep the short speculative join.
            _preparing.saved_soundcloud = bool(
                provider == "soundcloud" and page and not scopes and not refresh_generation
                and (known_source and known_source["plays"] or _moderator_choice(previous))
            )
            if _preparing.saved_soundcloud:
                budget = max(budget, SAVED_PAGE_BUDGET)
            if cached_entry:
                budget = min(budget, CACHE_PAGE_BUDGET)
            deadline = probe_started + budget
            _preparing.deadline = deadline
            _preparing.provider = provider
            token = viewport.probe.set(visible)
            try:
                if provider == "yandex":
                    result = await asyncio.wait_for(asyncio.to_thread(
                        _yandex_stream, track, deadline, stop=stop), budget)
                    match = None
                    transient = result is None
                else:
                    options = {"scopes": scopes, "seen": set()} if scopes else {}
                    if cached_entry or (kind == "next" and provider == "hitmo" and page
                            and (known_source or compatible and previous["page_url"] == page)):
                        options["direct_only"] = True
                    match, _, transient = await asyncio.wait_for(asyncio.to_thread(
                        _probe_provider, {**track, "duration": duration}, provider, page,
                        stop, deadline, prepare=True, **options), budget)
                    result = None
            except TimeoutError:
                match, result, transient = None, None, True
            finally:
                viewport.probe.reset(token)
            if match and known_source and str(match[0]) != known_source["source_id"]:
                match = None
            if match and cached_entry:
                if str(match[0]) != cached_entry.source_id or await search_cache.is_current(cache_snapshot) is False:
                    match = None
                else:
                    prepared_cache = True
                    match = (*match[:3], match[3] or cached_entry.cover_url, *match[4:])
            if match or result or (_preparing.promoted and _preparing.saved_soundcloud):
                break
        if visible and not stop.is_set() and not (match or result):
            _put_bounded(_visible_misses, key, monotonic() + 30)
            if transient:
                _visible_provider_until[provider] = monotonic() + 10
        if not (match or result) or _source_revision(await current_source()) != _source_revision(previous) or stop.is_set():
            return None
        cached = _streams.get(key)
        if not refresh_generation and cached and monotonic() < cached[0] and _result_allowed(track, cached[1]):
            return cached[1]["generation"]
        if result is not None:
            result = {**result, "generation": uuid4().hex, "memory_renewable": bool(known_source)}
            if not _cache_stream(key, result, track=track):
                return None
            if visible:
                visible.work_ms = round((monotonic() - probe_started) * 1000)
                viewport.prepared(result["generation"], _streams[key][0], visible)
            return result["generation"]
        source_id, page, url, cover, *hls = match
        if _moderator_choice(previous) and (source_id, page) != (previous["source_id"], previous["page_url"]):
            return None
        if refresh_generation and (
            not cached or cached[1]["generation"] != refresh_generation
            or (source_id, page) != (previous["source_id"], previous["page_url"])
            or bool(hls) != (cached[1].get("format") == "hls")
        ):
            return None
        if refresh_generation:
            await _store(track, (provider, source_id, page, url, cover), duration=duration,
                         keep_primary=True, media_format="hls" if hls else "mp3",
                         probe_ms=round((monotonic() - probe_started) * 1000))
            entry = _streams.get(key)
            if stop.is_set() or not entry or entry[1]["generation"] != refresh_generation:
                return None
        generation = uuid4().hex
        result = {"status": "ready", "provider": provider, "url": url, "cover_url": cover,
                  "duration": duration, "generation": generation,
                  **_memory_source(provider, source_id, page, probe_started)}
        if refresh_generation:
            result["background_refreshed"] = True
            result["refresh_source"] = key[3]
        if prepared_cache:
            result["search_cache_renewable"] = True
        elif not refresh_generation and not _moderator_choice(previous):
            result["prepared_source"] = (provider, source_id, page, url, cover)
        if hls:
            result["format"] = "hls"
        if not _cache_stream(key, result, hls[0] if hls else None, track=track):
            return None
        if visible:
            visible.work_ms = round((monotonic() - probe_started) * 1000)
            viewport.prepared(generation, _streams[key][0], visible)
        return generation
    except Exception:
        # A failed speculative probe must leave joined Play requests free to resolve normally.
        diag.mark("external", "preparation_failed")
        if visible:
            viewport.increment("preparation_errors")
        return None
    finally:
        if visible and stop.is_set():
            visible.cancelled = True
        stop.set()
        _preparing = None


def _cache_stream(key, result, hls_deadline=None, *, track=None):
    if (len(result["url"]) > 8192 or _client_bound_url(result["url"])
            or track is not None and not _result_allowed(track, result)):
        return False
    ttl = _stream_cache_lifetime(result["url"], result["provider"], hls=result.get("format") == "hls")
    if (track is not None and _expanded_recording(track)
            and not (result["provider"] == "hitmo" and _hitmo_co_media(result["url"]))):
        ttl = min(ttl, 60)
    if hls_deadline is not None:
        ttl = min(ttl, hls_deadline - monotonic())
    if ttl <= 0:
        return False
    _put_bounded(_streams, key, (monotonic() + ttl, result))
    return True


def prepared_lifetime_ms(generation):
    """Expose the remaining cache lifetime without exposing the prepared URL."""
    if generation:
        for expires_at, result in _streams.values():
            if result["generation"] == generation:
                return max(0, int((expires_at - monotonic()) * 1000))
    return 0


async def prepared_preview(track, generation, *, queued=False):
    """Call only after validating the caller and the external playback ticket."""
    expanded = _expanded_recording(track)
    if not generation or not (expanded or queued):
        return None
    track_id = recording_key(track)
    previous = await (_saved_recording(track, track_id) if expanded else saved(track_id))
    cached = _streams.get(_stream_key(track, frozenset(), previous))
    if not cached or cached[1]["generation"] != generation:
        return None
    expires, result = cached
    remaining = int((expires - monotonic()) * 1000)
    if remaining <= 3000 or not _result_allowed(track, result) or _client_bound_url(result["url"]):
        return None
    return {"url": result["url"], "format": result.get("format", "mp3"), "ready_for_ms": remaining,
            **({"duration_ms": recording_duration_ms(track)} if policy.enabled() else {})}


def _put_bounded(cache, key, value):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > STREAM_CACHE_LIMIT:
        cache.popitem(last=False)


def invalidate(track_id, *, generation=None):
    """Evict the rejected generation, or all variants after a source edit."""
    for key, (_, result) in list(_streams.items()):
        if key[0] == track_id and (generation is None or result["generation"] == generation):
            del _streams[key]
            diag.mark("stream_cache", "invalidated")
    if generation is None:
        for cache in (_negative, _visible_misses):
            for key in list(cache):
                if key[0] == track_id:
                    del cache[key]


def _schedule_refresh(key, track, expires_at, result):
    if ((_ordered_sources() and result["provider"] != "soundcloud")
            or _expanded_recording(track) or key[1] or key in _refreshes or len(_refreshes) >= REFRESH_LIMIT
            or not key[3] or result.get("refresh_source") != key[3]
            or result["provider"] not in PROVIDERS
            or "prepared_source" in result or expires_at - monotonic() < 4):
        return
    generation = result["generation"]

    async def refresh():
        try:
            await asyncio.sleep(max(0, expires_at - monotonic() - 6))
            await prepare(track, refresh_generation=generation)
        finally:
            _refreshes.pop(key, None)

    # A refresh can outlive the requesting HTTP diagnostic trace.
    context = copy_context()
    context.run(diag.stages.set, None)
    task = asyncio.create_task(refresh(), context=context)
    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    _refreshes[key] = task


def active_stream_count():
    now = monotonic()
    return sum(expires > now for expires, _ in _streams.values())


def cached_recording_ids():
    now = monotonic()
    return {key[0] for key, (expires_at, _) in _streams.items() if not key[1] and expires_at > now}


async def resolve(track, failed, *, rejected=None, refresh=False, user_id=None):
    global _foreground
    clients = _admission_state().clients
    if _queued_playback() and (_foreground >= CLIENT_LIMIT
                              or user_id is not None and clients[user_id] >= REQUESTS_PER_USER):
        diag.mark("resolution_queue", "client_limit")
        return {"status": "unavailable"}
    if user_id is not None:
        clients[user_id] += 1
    _foreground += 1
    result = None
    try:
        started = monotonic()
        with playback_admission.foreground():
            try:
                result = await _resolve_playback(track, failed, rejected=rejected, refresh=refresh)
                return result
            finally:
                playback_admission.observe_latency((monotonic() - started) * 1000)
    finally:
        _foreground -= 1
        if user_id is not None:
            clients[user_id] -= 1
            if not clients[user_id]:
                del clients[user_id]
        if ((policy.pilot_artist(track) or rollout.yandex_audio_disabled())
                and not (result or {}).get("source_pinned")):
            catalog.schedule_soundcloud_refresh(
                listing for _, listing, profile in _soundcloud_scopes(track) if profile
            )


def _hitmo_full_audio_budget(track, failed):
    from backend import hitmo_parser

    return (rollout.yandex_audio_disabled() and "hitmo" not in failed
            and not policy.hitmo_disabled() and bool(track.get("duration"))
            and hitmo_parser.HITMO_CANONICAL in hitmo_parser.HITMO_HOSTS)


async def _resolve_playback(track, failed, *, rejected=None, refresh=False):
    extended = _explicit_pilot(track) or rollout.yandex_audio_disabled()
    reserved_queue = min(QUEUE_BUDGET, 1.0) if extended and _queued_playback() else 0
    budget = 10.0 if extended else PLAY_BUDGET
    if _hitmo_full_audio_budget(track, failed):
        budget = HITMO_PLAY_BUDGET
    deadline = monotonic() + budget - reserved_queue
    track_id = recording_key(track)
    failed = frozenset(failed)
    renew_provider = None
    if rejected:
        rejected_failed, generation = rejected
        invalidate(track_id, generation=generation)
        if refresh:
            if memory.enabled() or policy.enabled():
                renew_provider = next(iter(failed.difference(rejected_failed)), None)
            failed = frozenset(rejected_failed)
            diag.mark("stream_refresh", "client")
    if "yandex" not in failed and _playable_yandex_id(track) and _yandex_token():
        deadline += YANDEX_BUDGET
    queue_budget = reserved_queue if extended else min(QUEUE_BUDGET, 15.0 - (deadline - monotonic()))
    client_deadline = deadline + queue_budget if _queued_playback() else deadline
    with diag.measure("saved_source"):
        previous = await _saved_recording(track, track_id)

    preparation = _preparing
    join_ms = 0
    if preparation and not preparation.stop.is_set():
        key = _stream_key(track, failed, previous)
        cached = _streams.get(key)
        if preparation.key == key and not (cached and cached[0] > monotonic()):
            preparation.promoted = True
            joined_at = monotonic()
            if preparation.visible:
                viewport.increment("play_during_preparation")
                diag.mark("visible_preparation", "joined")
            if preparation.provider == "yandex":
                join_deadline = preparation.deadline
            elif preparation.saved_soundcloud:
                join_deadline = min(preparation.deadline, joined_at + SAVED_SOUNDCLOUD_JOIN)
            else:
                join_deadline = joined_at + FALLBACK_DELAY
            remaining = max(0, min(deadline, join_deadline) - monotonic())
            try:
                with diag.measure("preparation_join"):
                    # A slow speculative probe must yield to the normal provider race.
                    await asyncio.wait_for(asyncio.shield(preparation.task), remaining)
            except TimeoutError:
                preparation.stop.set()
                if preparation.visible:
                    viewport.increment("join_fallback")
                    diag.mark("visible_preparation", "join_fallback")
                else:
                    diag.mark("queue_preparation", "join_fallback")
            join_ms = round((monotonic() - joined_at) * 1000)
            previous = await saved(track_id)
        elif not preparation.promoted:
            preparation.stop.set()

    while True:
        choice = _moderator_choice(previous)
        key = _stream_key(track, failed, previous)
        # invalidate() evicted the exact generation rejected by the browser;
        # if another request already reissued it, keep that newer result.
        cached = _streams.get(key)
        if cached:
            expires_at, result = cached
            if monotonic() < expires_at and _result_allowed(track, result):
                _streams.move_to_end(key)
                diag.mark("stream_cache", "hit")
                diag.mark("verification_reused", "full_stream")
                if result.pop("background_refreshed", False):
                    diag.mark("stream_refresh", "background")
                if source := result.get("prepared_source"):
                    # Atomically claim the prepared source before awaiting the write.
                    result = {field: value for field, value in result.items() if field != "prepared_source"}
                    _streams[key] = (expires_at, result)
                    await _store(track, source, duration=result["duration"], keep_primary=True,
                                 media_format=result.get("format", "mp3"))
                    current = await saved(track_id)
                    same_source = current and (current["provider"], current["source_id"], current["page_url"]) == source[:3]
                    source_changed = _source_revision(current) != _source_revision(previous)
                    if choice != _moderator_choice(current) or (source_changed and not same_source):
                        previous = current
                        diag.mark("stream_cache", "source_changed")
                        continue
                    if _streams.get(key) == (expires_at, result):
                        del _streams[key]
                        key = _stream_key(track, failed, current)
                        if key not in _streams:
                            if same_source:
                                result["refresh_source"] = key[3]
                            _put_bounded(_streams, key, (expires_at, result))
                result = _honor_moderated_source(choice, result)
                if result["status"] != "ready":
                    return result
                if result.get("search_cache_renewable") and previous is None:
                    await _remember_search_recording(track)
                _schedule_refresh(key, track, expires_at, result)
                if viewport.used(result["generation"], join_ms):
                    diag.mark("visible_preparation", "used")
                return {**{field: value for field, value in result.items() if field != "refresh_source"},
                        "reused": True, "memory_moderation": moderation_stamp(previous),
                        "source_pinned": bool(choice and choice[:3] == result.get("memory_source"))}
            del _streams[key]
            diag.mark("stream_cache", "expired")
        pending_key = key, renew_provider
        task = _pending_resolutions.get(pending_key)
        if key in _negative:
            if not refresh and monotonic() < _negative[key]:
                diag.mark("stream_cache", "negative_hit")
                return {"status": "not_found"}
            del _negative[key]
        diag.mark("stream_cache", "joined" if task else "miss")
        joined = task is not None
        work_stages = None
        if task is None:
            limit = ACTIVE_RESOLUTIONS + QUEUED_RESOLUTIONS if _queued_playback() else RESOLUTION_LIMIT
            if len(_pending_resolutions) >= limit:
                diag.mark("stream_cache", "busy")
                diag.mark("resolution_queue", "full")
                return {"status": "unavailable"}
            work_stages = [] if diag.stages.get() is not None else None
            task = asyncio.create_task(_resolve_shared(key, track, failed, previous, deadline, work_stages,
                                                       renew_provider=renew_provider, queue_budget=queue_budget))
            _pending_resolutions[pending_key] = task
            # Retrieve errors even when every waiting client disconnects.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        if _queued_playback() and _resolution_waiters[task] >= CLIENTS_PER_RESOLUTION:
            diag.mark("resolution_queue", "shared_client_limit")
            return {"status": "unavailable"}
        _resolution_waiters[task] += 1
        try:
            with diag.measure("shared_wait" if joined else "resolution_wait"):
                result = await asyncio.wait_for(asyncio.shield(task), max(0, client_deadline - monotonic()))
        except TimeoutError:
            diag.mark("external", "budget_elapsed")
            return {"status": "unavailable"}
        finally:
            _resolution_waiters[task] -= 1
            if not _resolution_waiters[task]:
                del _resolution_waiters[task]
                if (_queued_playback() or policy.enabled()) and not task.done():
                    if _pending_resolutions.get(pending_key) is task:
                        del _pending_resolutions[pending_key]
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if work_stages is not None:
                diag.extend(work_stages)
        current = await saved(track_id)
        if (choice == _moderator_choice(current)
                and (_source_revision(previous) == _source_revision(current)
                     or result.get("selected_source") == _source_revision(current))):
            if not _result_allowed(track, result):
                _streams.pop(key, None)
                return {"status": "unavailable"}
            result = _honor_moderated_source(choice, result)
            return {**{field: value for field, value in result.items() if field != "selected_source"},
                    "memory_moderation": moderation_stamp(current),
                    "source_pinned": bool(choice and choice[:3] == result.get("memory_source"))}
        previous = current
        diag.mark("stream_cache", "source_changed")
        if monotonic() >= client_deadline:
            return {"status": "unavailable"}


def _candidate_write_finished(task):
    _candidate_writes.discard(task)
    if not task.cancelled():
        error = task.exception()
        if error is not None:
            diag.mark("playback_memory", "storage_unavailable")


async def _resolve_shared(key, track, failed, previous, deadline, work_stages=None, *,
                          renew_provider=None, queue_budget=0):
    token = diag.stages.set(work_stages)
    admission = _admission_state() if _queued_playback() else None
    admitted = False
    try:
        if admission:
            queued_at = monotonic()
            admission.queued += 1
            try:
                with diag.measure("resolution_queue_wait"):
                    async with asyncio.timeout(queue_budget):
                        await admission.resolutions.acquire()
                admitted = True
                admission.active += 1
                deadline += min(queue_budget, monotonic() - queued_at)
            except TimeoutError:
                diag.mark("resolution_queue", "deadline")
                return {"status": "unavailable"}
            finally:
                admission.queued -= 1
        observations = [set(), None] if memory.enabled() else None
        candidate_token = _candidate_observation.set(observations)
        try:
            result = await _resolve_uncached(track, failed, previous, deadline, renew_provider=renew_provider)
        finally:
            _candidate_observation.reset(candidate_token)
            if observations and any(observations) and len(_candidate_writes) < 8:
                # Not on the first-audio path; bounded best-effort writes during resolution.
                ready = tuple(observations[0].copy())
                task = asyncio.create_task(memory.remember_candidates(track, ready, observations[1]))
                _candidate_writes.add(task)
                task.add_done_callback(_candidate_write_finished)
        if result["status"] == "ready":
            result["generation"] = uuid4().hex
            hls_deadline = result.pop("hls_deadline", None)
            signed_expiry = _signed_expiry(result["url"])
            if (_client_bound_url(result["url"]) or (hls_deadline is not None and hls_deadline <= monotonic())
                    or (signed_expiry is not None and signed_expiry <= time())):
                return {"status": "unavailable"}
            cacheable = result.pop("cacheable")
            selected = result.get("selected_source")
            current = await saved(key[0])
            if cacheable and _moderator_choice(current) == _moderator_choice(previous):
                current_key = _stream_key(track, failed, current)
                if current_key == key or (selected and current_key[3] == selected):
                    # Another eligible request may already have published a newer generation.
                    existing = _streams.get(current_key)
                    if not existing or existing[0] <= monotonic():
                        cached = {field: value for field, value in result.items() if field != "selected_source"}
                        if selected and current_key[3] and selected[:4] == current_key[3][:4]:
                            cached["refresh_source"] = current_key[3]
                        _cache_stream(current_key, cached, hls_deadline, track=track)
        elif result["status"] == "not_found" and not failed and previous is None:
            _put_bounded(_negative, key, monotonic() + NEGATIVE_TTL)
        return result
    finally:
        if admitted:
            admission.active -= 1
            admission.resolutions.release()
        diag.stages.reset(token)
        pending_key = key, renew_provider
        if _pending_resolutions.get(pending_key) is asyncio.current_task():
            del _pending_resolutions[pending_key]


def _ordered_sources():
    return (os.getenv("PUBLIC_BETA") == "1" and rollout.mode() != "off"
            and os.getenv("BETA_ORDERED_SOURCES") == "1")


def _expanded_recording(track):
    catalog_id = catalog.yandex_track_id(track)
    return catalog_id not in YANIX_PILOT_IDS and rollout.prefers_soundcloud(
        track, recording_key(track), catalog_id)


@dataclass
class _ProviderSearch:
    task: asyncio.Task
    stop: Event
    waiters: int = 0


def _search_scope(track, *, ordered=False, expanded=False, pilot=False, scopes=(), catalog_pages=()):
    # The key already describes normalized artist/title and duration. ISRC,
    # exact duration, media support and route constraints must match as well.
    return json.dumps([2, track.get("isrc"), recording_duration_ms(track), _hls_enabled(),
                       ordered, expanded, pilot, scopes, catalog_pages, bool(track.get("explicit"))],
                      separators=(",", ":"))


def _probe_media_allowed(provider, result):
    source_id, source_page, url, _, *hls = result
    expiry = _signed_expiry(url)
    return (not policy.excluded(provider, source_id, source_page)
            and not _client_bound_url(url) and (expiry is None or expiry > time())
            and (not hls or (_hls_enabled() and hls[0] > monotonic())))


def _cached_entry_allowed(track, entry):
    return not (policy.excluded(entry.provider, entry.source_id, entry.page_url)
                or not durations_match(recording_duration_ms(track), entry.duration * 1000)
                or (entry.format == "hls" and not _hls_enabled()))


async def _run_beta_probe(track, provider, page, stop, deadline, *, seen=None, direct_only=False,
                          scopes=(), cached_entry=None, protected=False):
    origin = {} if protected else None
    options = {"cached_entry": cached_entry, "probe_origin": origin} if protected else {}
    try:
        result, review, transient = await _provider_work(
            provider, deadline, _probe_provider, track, provider, page, stop, deadline,
            seen=seen, direct_only=direct_only, scopes=scopes, **options)
        if result and not _probe_media_allowed(provider, result):
            result, transient = None, True
        return monotonic(), result, review, transient, origin.get("result") if protected else "new_search"
    except Exception as error:
        # A failed provider cannot prevent the other provider from winning.
        _mark_transient(provider, error)
        return monotonic(), None, False, True, None


async def _shared_beta_probe(key, track, provider, page, deadline, *, seen=(), **options):
    searches = _admission_state().searches
    search = searches.get(key)
    if search is None:
        stop = Event()
        worker = asyncio.create_task(_run_beta_probe(
            track, provider, page, stop, deadline, seen=set(seen), **options))
        worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        search = searches[key] = _ProviderSearch(worker, stop)
    else:
        diag.mark("provider_search", "joined")
    search.waiters += 1
    try:
        return await asyncio.shield(search.task)
    finally:
        search.waiters -= 1
        if not search.waiters and searches.get(key) is search:
            del searches[key]
            if not search.task.done():
                search.stop.set()
                search.task.cancel()


def _cancel_provider_probes(tasks):
    # Blocking I/O observes its stop event/checkpoint; do not make a winning
    # Play wait for the other provider's socket to finish.
    for task in tasks:
        if not task.done():
            task.cancel()
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())


async def _renew_cached_pages(snapshot, scope, provider_policy, track, order, entries, seen, deadline,
                              renew_provider):
    # A balanced route may check all eligible cached pages before issuing any
    # global search; the client retry tests only the rejected provider first.
    page_deadline = min(deadline, monotonic() + CACHE_PAGE_BUDGET)
    pending = {}
    ready = False
    for provider in order:
        entry = entries.get(provider)
        if (not entry or (renew_provider and provider != renew_provider)
                or entry.page_url in seen[provider]):
            continue
        share = (snapshot.key, snapshot.generation, scope,
                 provider_policy, provider, entry.page_url, entry.source_id)
        task = asyncio.create_task(_shared_beta_probe(
            share, track, provider, entry.page_url, page_deadline, direct_only=True))
        pending[task] = provider, entry
    try:
        while pending:
            done, _ = await asyncio.wait(
                pending, timeout=max(0, page_deadline - monotonic()), return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for task in sorted(done, key=lambda task: task.result()[0]):
                provider, entry = pending.pop(task)
                _, candidate, _, _, _ = task.result()
                if candidate and str(candidate[0]) == entry.source_id:
                    ready = True
                    return provider, (*candidate[:3], candidate[3] or entry.cover_url, *candidate[4:])
                seen[provider].add(entry.page_url)
    finally:
        if not ready:
            for provider, entry in pending.values():
                seen[provider].add(entry.page_url)
        _cancel_provider_probes(pending)
    return None, None


async def _remember_search_recording(track):
    # Recents require a recording row. This is not a source verification, and
    # it cannot overwrite an existing moderator choice or recording.
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT OR IGNORE INTO external_playback (id, recording) VALUES (?, ?)
        """, (recording_key(track), json.dumps(track, ensure_ascii=False)))
        await conn.commit()


def _search_cache_entry(provider, result, track):
    source_id, page, _, cover, *hls = result
    return search_cache.Cached(provider, str(source_id), page, cover, track["duration"],
                               "hls" if hls else "mp3")


async def _search_reference(track, deadline):
    """Use only the exact linked Yandex metadata, never its audio."""
    source_id = catalog.yandex_track_id(track)
    native = (track["provider"] == "yandex" and track.get("duration_ms")
              and not (track.get("imported_card") or track.get("legacy_source")))
    if (native or not source_id or not rollout.yandex_audio_disabled()
            or os.getenv("BETA_EXTERNAL_YANDEX") != "1" or not _yandex_token()):
        return track, False
    budget = min(YANDEX_REFERENCE_BUDGET, deadline - monotonic())
    if budget <= 0:
        return track, False
    tasks = _admission_state().references
    task = tasks.get(source_id)
    if task is None:
        if len(tasks) >= YANDEX_REFERENCE_LIMIT:
            return track, False
        task = tasks[source_id] = asyncio.create_task(catalog.track_by_id(source_id))

        def finish(done):
            if tasks.get(source_id) is done:
                del tasks[source_id]
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
    try:
        with diag.measure("yandex_play_reference"):
            reference = await asyncio.wait_for(asyncio.shield(task), budget)
    except Exception:
        diag.mark("yandex_play_reference", "unavailable")
        return track, False
    if (not reference or reference.get("provider") != "yandex"
            or str(reference.get("source_id")) != str(source_id)
            or not (reference.get("artist") and reference.get("title") and reference.get("duration"))):
        return track, False
    if (_identity_mismatch(track, reference)
            or (recording_duration_ms(track) and not durations_match(
                recording_duration_ms(track), recording_duration_ms(reference)))):
        diag.mark("yandex_play_reference", "conflict")
        return track, True
    # Keep the original card identity and release binding. Only the matching
    # metadata changes; it is not evidence that the actual audio is uncensored.
    fields = ("artist", "title", "duration", "duration_ms", "isrc")
    merged = {**track, **{key: reference[key] for key in fields if reference.get(key)}}
    merged["explicit"] = bool(track.get("explicit") or reference.get("explicit"))
    diag.mark("yandex_play_reference", "exact")
    return merged, False


async def _resolve_uncached(track, failed, previous, deadline, *, renew_provider=None):
    started = monotonic()
    play_deadline = deadline
    has_yandex = "yandex" not in failed and _playable_yandex_id(track) and _yandex_token()
    if has_yandex:
        deadline -= YANDEX_BUDGET
    reusable = previous if (_source_matches_recording(track, previous)
                            and previous["provider"] in PROVIDERS) else None
    diag.mark("saved_source", "moderated" if reusable and reusable["moderated"] else "saved" if reusable else "missing")
    hydrated = {**track, "duration": (reusable and reusable["verified_duration"]) or track["duration"]}
    preferred = reusable["provider"] if reusable else track["provider"]
    pilot_id = catalog.yandex_track_id(track)
    expanded = _expanded_recording(track)
    ordered = (_ordered_sources() or policy.pilot_artist(track)) and not _moderator_choice(previous)
    # Ordered policy still governs known/verified sources, not a new provider race.
    first_qualified = policy.enabled() and not _moderator_choice(previous)
    saved_soundcloud = None
    prefer_soundcloud = expanded and not _moderator_choice(previous)
    if prefer_soundcloud:
        card_provider = track["provider"]
        preferred = (card_provider if card_provider in PROVIDERS and card_provider not in failed
                     and _catalog_page(track, card_provider) else "soundcloud")
    if ordered:
        preferred = "soundcloud"
    order = [provider for provider in PROVIDERS
             if provider not in failed and not (provider == "hitmo" and policy.hitmo_disabled())]
    order.sort(key=lambda provider: provider != preferred)
    running = {}
    stop = Event()
    review = False
    unavailable = bool(failed)
    result = None
    seen = {provider: set() for provider in order}
    soundcloud_scopes = ()
    origin = "new_search"
    launched = 0
    first_launch_at = None
    saved_failures = []
    memory_failures = []
    confirmed_match = False
    known_yandex_tried = False
    yandex_task = None
    yandex_stop = Event()
    yandex_result = None
    cache_snapshot = None
    cache_scope = ""
    cache_written = False
    cache_candidates = {}
    cache_entries = {}
    beta_generic = False
    parallel = False
    provider_policy = None

    async def resolve_yandex(*, hedge=False):
        fallback_deadline = min(play_deadline, monotonic() + YANDEX_BUDGET)
        request_stop = yandex_stop if hedge else Event()
        try:
            with diag.measure("resolve_yandex"):
                return await asyncio.wait_for(
                    _provider_work("yandex", fallback_deadline, _yandex_stream, track, fallback_deadline,
                                   stop=request_stop),
                    max(0, fallback_deadline - monotonic()),
                )
        except TimeoutError:
            diag.mark("yandex", "budget_elapsed")
            return None
        finally:
            request_stop.set()

    def start_next():
        nonlocal launched, first_launch_at
        provider = order.pop(0)
        page = (saved_soundcloud if provider == "soundcloud" else None) or _catalog_page(track, provider)
        if page in seen[provider]:
            page = None
        scopes = soundcloud_scopes if provider == "soundcloud" else ()
        if launched and parallel:
            diag.mark("provider_race", "parallel_launch")
        elif launched:
            diag.mark("provider_fallback", "hedge_elapsed" if running else "first_provider_failed")
            diag.mark("fallback_launch_delay", round((monotonic() - first_launch_at) * 1000))
        else:
            first_launch_at = monotonic()
        launched += 1
        diag.mark(provider, "started")
        if cache_snapshot:
            skipped = frozenset(seen[provider])
            entry = None if beta_generic else cache_entries.get(provider)
            # Routing exclusions and skipped pages matter to shared work.
            share = (cache_snapshot.key, cache_snapshot.generation, cache_scope,
                     provider_policy, provider, page, skipped, track["provider"] == provider,
                     metadata_key(hydrated["artist"]), metadata_key(hydrated["title"]),
                     recording_duration_ms(hydrated), hydrated.get("isrc"), bool(hydrated.get("explicit")),
                     (entry.page_url, entry.source_id) if entry else None)
            work = _shared_beta_probe(share, hydrated, provider, page, deadline, seen=skipped,
                                      scopes=scopes, cached_entry=entry, protected=not beta_generic)
        elif first_qualified:
            work = _run_beta_probe(hydrated, provider, page, stop, deadline, seen=seen[provider],
                                   scopes=scopes, protected=not beta_generic)
        else:
            work = _provider_work(provider, deadline, _probe_provider, hydrated, provider, page,
                                  stop, deadline, seen=seen[provider], scopes=scopes)
        running[asyncio.create_task(work)] = provider

    try:
        known = await memory.known(track)
        diag.mark("playback_memory", "known" if known else "unknown")
        candidates = []
        choice = _moderator_choice(previous)
        if reusable and reusable["provider"] in order and reusable["page_url"]:
            primary = (reusable["provider"], reusable["page_url"], reusable["source_id"], "primary")
            if choice:
                candidates.append(primary)
        else:
            primary = None
        known_candidates = {}
        for row in known:
            eligible = (row["provider"] in order or has_yandex and row["provider"] == "yandex")
            if eligible and not policy.excluded(row["provider"], row["source_id"], row["page_url"]) and (
                durations_match(recording_duration_ms(track), recording_duration_ms(row)) and
                (row["format"] != "hls" or _hls_enabled())
            ):
                known_candidates.setdefault((row["provider"], row["page_url"], row["source_id"]), row)
        candidates.extend((*key, "confirmed") for key, row in known_candidates.items() if row["plays"])
        if primary and not choice and not any(entry[:3] == primary[:3] for entry in candidates):
            # A previously selected verified page remains ahead of unplayed backups.
            candidates.append(primary)
        candidates.extend((*key, "verified") for key, row in known_candidates.items()
                          if not row["plays"] and not (primary and key == primary[:3]))
        pilot = (pilot_id in YANIX_PILOT_IDS and rollout.mode() != "off"
                 and not choice and not failed and not renew_provider)
        if pilot and _hls_enabled():
            candidates.sort(key=lambda entry: entry[0] != "soundcloud")
        elif (pilot or expanded and not choice) and has_yandex and not candidates and not primary and any(
                row["format"] == "hls" for row in known):
            # A browser without native HLS needs a playable alternative immediately.
            candidates.append(("yandex", f"https://music.yandex.ru/track/{pilot_id}", pilot_id, "renewal"))
        fast_saved_hitmo = (rollout.yandex_audio_disabled() and not policy.pilot_artist(track)
                            and not _hitmo_full_audio_budget(track, failed)
                            and not any(entry[0] == "soundcloud" for entry in candidates))
        if prefer_soundcloud and not renew_provider:
            def saved_priority(entry):
                row = known_candidates.get(entry[:3])
                return (entry[3] != "confirmed", row is not None and row["last_probe_status"] is not None,
                        entry[0] != "soundcloud")

            candidates.sort(key=saved_priority)
        if renew_provider == "yandex" and has_yandex and not any(item[0] == "yandex" for item in candidates):
            source_id = catalog.yandex_track_id(track)
            candidates.append(("yandex", f"https://music.yandex.ru/track/{source_id}", source_id, "renewal"))
        if renew_provider:
            candidates.sort(key=lambda item: (not (choice and item[3] == "primary"), item[0] != renew_provider))

        async def saved_candidates():
            for candidate in candidates:
                yield candidate
            if not (known or previous and not choice):
                return
            for row in await _saved_alternatives(track, order):
                if (durations_match(recording_duration_ms(track), recording_duration_ms(row))
                        and row["page_url"] not in seen[row["provider"]]):
                    yield row["provider"], row["page_url"], row["source_id"], "alternate"
                    if not memory.enabled():
                        return

        saved_deadline = min(deadline, monotonic() + SAVED_PAGE_BUDGET)
        if pilot and candidates and candidates[0][0] == "soundcloud":
            # Borrow from the fallback window without extending the overall deadline.
            saved_deadline = min(play_deadline, monotonic() + 8.0)
        async for provider, page, expected_id, priority in saved_candidates():
            if ordered and provider == "yandex":
                continue
            if policy.excluded(provider, expected_id, page):
                continue
            if (not choice and policy.pilot_artist(track) and provider == "soundcloud"
                    and not policy.official_profile(page)):
                saved_soundcloud = saved_soundcloud or page
                continue
            known_entry = known_candidates.get((provider, page, expected_id))
            if provider == "yandex":
                if known_yandex_tried or expected_id != catalog.yandex_track_id(track):
                    continue
                known_yandex_tried = True
                if fallback := await resolve_yandex():
                    await memory.failed_probes(track, memory_failures)
                    diag.mark("saved_source_used", priority)
                    diag.mark("provider_attempt_yandex", "ready")
                    diag.mark("playback_memory", "url_reissued")
                    diag.mark("resolved_via", "saved_yandex")
                    return {**fallback, "memory_renewable": True, "cacheable": not choice or choice[0] in failed}
                diag.mark("playback_memory", "saved_yandex_unavailable")
                if known_entry:
                    memory_failures.append((known_entry, "unavailable"))
                unavailable = True
                deadline = play_deadline
                saved_deadline = min(deadline, monotonic() + SAVED_PAGE_BUDGET)
                continue
            probe_deadline = saved_deadline
            if (provider == "hitmo" and urlsplit(page).netloc == urlsplit(streams._HITMO_CANONICAL).netloc
                    and _hitmo_full_audio_budget(track, failed)):
                # Direct page renewal still verifies the full recording before publishing its URL.
                probe_deadline = min(deadline, started + HITMO_PREPARE_BUDGET)
            if monotonic() >= probe_deadline:
                continue
            if page in seen[provider]:
                continue
            seen[provider].add(page)
            probe_started = monotonic()
            if (provider == "hitmo" and not choice and "soundcloud" in order
                    and (fast_saved_hitmo or priority != "confirmed")):
                # Give SoundCloud time to find a full stream when an unconfirmed page stalls.
                probe_deadline = min(probe_deadline, saved_deadline, probe_started + 1.8)
            try:
                with diag.measure("saved_page_probe"):
                    result, needs_review, transient = await asyncio.wait_for(_provider_work(provider, probe_deadline,
                        _probe_provider, hydrated, provider, page, stop, probe_deadline, direct_only=True),
                        max(0, probe_deadline - monotonic()))
                review |= needs_review
                unavailable |= bool(transient)
                if result and expected_id is not None and str(result[0]) != expected_id:
                    result = None
                    status = "source_id_changed"
                    diag.mark("saved_page_probe", "source_id_changed")
                elif result:
                    origin = "saved_page"
                    confirmed_match = priority == "confirmed"
                    diag.mark("saved_source_used", priority)
                    if confirmed_match:
                        diag.mark("playback_memory", "url_reissued")
                    break
                else:
                    diag.mark("provider_fallback", "saved_page_failed")
                    if transient == "local_queue":
                        continue
                    status = "transient" if transient else "stream_not_verified"
            except TimeoutError:
                diag.mark("saved_page_probe", "budget_elapsed")
                unavailable = True
                status = "timeout"
            saved_failures.append((status, round((monotonic() - probe_started) * 1000), provider, page))
            if known_entry:
                memory_failures.append((known_entry, status))
        observations = _candidate_observation.get()
        if not result and not choice and observations is not None and deadline - monotonic() >= 1.5:
            # At most one persisted candidate per attempt, no media URL reuse. Keep the
            # first ordinary lookup responsive by giving this check only a small window.
            recheck_order = [value for value in order if not (ordered and value == "hitmo")]
            candidate = await memory.retry_candidate(track, recheck_order)
            if candidate is not None:
                provider, expected_id, page = (candidate["provider"], candidate["source_id"], candidate["page_url"])
                restricted_profile = (provider == "soundcloud" and policy.pilot_artist(track)
                                      and not policy.official_profile(page))
                if not restricted_profile and page not in seen[provider] and monotonic() < deadline:
                    seen[provider].add(page)
                    probe_deadline = min(deadline, monotonic() + 0.65)
                    # Set prior to await so a cancellation does not trigger a retry storm.
                    observations[1] = (provider, page, "deferred")
                    try:
                        with diag.measure("candidate_page_probe"):
                            result, needs_review, transient = await asyncio.wait_for(_provider_work(
                                provider, probe_deadline, _probe_provider, hydrated, provider, page, stop,
                                probe_deadline, direct_only=True), max(0, probe_deadline - monotonic()))
                        review |= needs_review
                        unavailable |= bool(transient)
                        if result and (result[1] != page or (str(result[0]) != expected_id and
                            not (provider == "soundcloud" and expected_id == page))):
                            result = None
                        observations[1] = (provider, page, "verified" if result else
                                           "temporarily_unavailable" if transient else "not_verified")
                        if result:
                            origin = "candidate_revalidated"
                    except TimeoutError:
                        observations[1] = (provider, page, "temporarily_unavailable")
        if not result and order:
            diag.mark("playback_memory_fallback", "known_failed_or_ineligible" if candidates else "no_saved_source")
        if not result and "soundcloud" in order:
            soundcloud_scopes = tuple(_soundcloud_scopes(track))
            if soundcloud_scopes:
                order.sort(key=lambda provider: provider != "soundcloud")
        catalog_pages = tuple((p, page) for p in PROVIDERS if (page := _catalog_page(track, p)))
        generic_search = (not reusable and not candidates and not soundcloud_scopes
                          and not any(p in order for p, _ in catalog_pages))
        # Keep the existing balanced cache/persistence lane separate from the
        # racing decision so ordered fresh verification and scopes survive.
        beta_generic = bool(not result and policy.enabled() and generic_search and not (
            ordered or choice or expanded or pilot or not order))
        parallel = first_qualified and len(order) > 1
        if not result and order and policy.enabled() and not choice:
            cache_snapshot = await search_cache.begin(track)
        if cache_snapshot:
            cache_scope = _search_scope(track, ordered=ordered, expanded=expanded, pilot=pilot,
                                        scopes=soundcloud_scopes, catalog_pages=catalog_pages)
            provider_policy = (frozenset(order), failed, bool(has_yandex), policy.cache_revision())
            entries = await search_cache.read(cache_snapshot, scope=cache_scope)
            cache_entries = {p: entry for p, entry in entries.items() if _cached_entry_allowed(hydrated, entry)}
            if first_qualified or renew_provider:
                provider, result = await _renew_cached_pages(
                    cache_snapshot, cache_scope, provider_policy, hydrated, order, cache_entries, seen,
                    deadline, renew_provider)
                if result:
                    origin = "search_cache"
                diag.mark("search_cache", "hit" if result else "miss_or_renewal_failed")
        if first_qualified and not result and order:
            hydrated, reference_conflict = await _search_reference(hydrated, deadline)
            if reference_conflict:
                review = True
                order.clear()
            elif cache_snapshot:
                reference_scope = _search_scope(hydrated, ordered=ordered, expanded=expanded, pilot=pilot,
                                                scopes=soundcloud_scopes, catalog_pages=catalog_pages)
                if reference_scope != cache_scope:
                    cache_scope = reference_scope
                    entries = await search_cache.read(cache_snapshot, scope=cache_scope)
                    cache_entries = {p: entry for p, entry in entries.items() if _cached_entry_allowed(hydrated, entry)}
                    provider, result = await _renew_cached_pages(
                        cache_snapshot, cache_scope, provider_policy, hydrated, order, cache_entries, seen,
                        deadline, renew_provider)
                    if result:
                        origin = "search_cache"
        demand = _admission_state().provider_demand
        if not parallel and not ordered and generic_search and _queued_playback() and order and demand[order[0]] >= 2:
            order.sort(key=lambda provider: demand[provider])
        fallback_at = monotonic() + FALLBACK_DELAY
        hedge_at = (monotonic() + YANDEX_HEDGE_DELAY
                    if has_yandex and (ordered or (track["provider"] == "yandex" or expanded) and not candidates) and not choice
                    and os.getenv("BETA_YANDEX_HEDGE", "1") == "1" else float("inf"))
        if parallel and not result and monotonic() < deadline:
            while order:
                start_next()
        while not result and (order or running):
            now = monotonic()
            if now >= deadline:
                break
            if order and (not running or now >= fallback_at):
                if running and generic_search and _queued_playback() and demand[order[0]] >= 2:
                    fallback_at = now + .1
                else:
                    start_next()
            if yandex_task is None and now >= hedge_at:
                diag.mark("provider_fallback", "yandex_hedge")
                diag.mark("yandex_fallback_delay", round((now - started) * 1000))
                yandex_task = asyncio.create_task(resolve_yandex(hedge=True))
            wake_at = min(deadline, fallback_at) if order else deadline
            if yandex_task is None:
                wake_at = min(wake_at, hedge_at)
            pending = set(running)
            if yandex_task and not yandex_task.done():
                pending.add(yandex_task)
            await asyncio.wait(pending, timeout=max(0, wake_at - monotonic()),
                               return_when=asyncio.FIRST_COMPLETED)
            completed = [task for task in running if task.done()]
            if first_qualified:
                completed.sort(key=lambda task: task.result()[0])
            # Preserve the measured completion order even if both tasks woke us.
            for task in completed:
                provider = running.pop(task)
                if first_qualified or cache_snapshot:
                    _, result, needs_review, transient, match_origin = task.result()
                else:
                    result, needs_review, transient = task.result()
                    match_origin = None
                if result and match_origin == "new_search":
                    cache_candidates[provider] = result
                if transient != "local_queue":
                    diag.mark(f"provider_attempt_{provider}", "ready" if result else "unavailable" if transient else "no_match")
                review |= needs_review
                unavailable |= bool(transient)
                if result:
                    origin = match_origin or origin
                    break
            if result:
                # The winner needn't wait for the second probe; retain it only
                # if it finished during this same race.
                if cache_snapshot:
                    for done in completed:
                        if done in running:
                            alternate_provider = running[done]
                            _, alternate, _, _, alternate_origin = done.result()
                            if alternate and alternate_origin == "new_search":
                                cache_candidates[alternate_provider] = alternate
                break
            if yandex_task and yandex_task.done():
                yandex_result = yandex_task.result()
            if yandex_result and (not ordered or not running and not order):
                break
        if not result and yandex_task and yandex_result is None:
            yandex_result = await yandex_task
    except TimeoutError:
        unavailable = True
    finally:
        stop.set()
        yandex_stop.set()
        if yandex_task:
            _cancel_provider_probes((yandex_task,))
        _cancel_provider_probes(running)

    cache_match = bool(result and origin == "search_cache")
    managed = bool(result and cache_snapshot and (cache_match or cache_candidates.get(provider) == result))
    if cache_snapshot and result:
        if cache_candidates:
            cache_written = await search_cache.store(
                cache_snapshot, [_search_cache_entry(p, match, hydrated)
                                 for p, match in cache_candidates.items()], scope=cache_scope)
        # A currently valid in-flight probe cannot be published after a
        # committed recording edit invalidates its captured generation.
        if managed and (cache_match or not cache_written) and await search_cache.is_current(cache_snapshot) is False:
            return {"status": "unavailable"}
    if not result and monotonic() >= deadline:
        diag.mark("external", "budget_elapsed")
        unavailable = True
    if saved_failures:
        with diag.measure("saved_source_write_db"):
            await _record_saved_failures(track, saved_failures)
    await memory.failed_probes(track, memory_failures)
    if result:
        source_id, url_page, url, cover, *hls = result
        if origin == "new_search" and _catalog_page(track, provider) == url_page:
            origin = "catalog_page"
        diag.mark("resolved_via", origin)
        # Keep the moderator's choice for future launches even when a temporary fallback plays.
        same_primary = reusable and (provider, str(source_id), url_page) == (
            reusable["provider"], reusable["source_id"], reusable["page_url"])
        # A fresh full-audio probe on the established ordered route keeps the
        # server's independent verified history. Cache hits themselves never
        # promote a page or bypass the moderator. Balanced searches stay cache-only.
        if managed and (cache_match or not ordered):
            if previous is None:
                await _remember_search_recording(track)
        elif not (confirmed_match and same_primary):
            with diag.measure("source_write_db"):
                await _store(track, (provider, source_id, url_page, url, cover), duration=hydrated["duration"],
                             keep_primary=bool(failed), media_format="hls" if hls else "mp3",
                             probe_ms=round((monotonic() - started) * 1000))
        if reusable and reusable["moderated"] and provider == reusable["provider"] and reusable["page_url"] == url_page:
            async with db.get_db() as conn:
                await conn.execute("""
                    UPDATE external_playback SET pending=0
                    WHERE id=? AND provider=? AND source_id=? AND page_url=? AND verified_duration IS ?
                      AND moderated=1 AND pending=1
                      AND NOT EXISTS (SELECT 1 FROM external_recording_suggestions
                                      WHERE recording_id=external_playback.id AND reason='admin_review')
                """, (recording_key(track), provider, reusable["source_id"], url_page, reusable["verified_duration"]))
                await conn.commit()
        diag.mark(provider, "ready")
        choice = _moderator_choice(previous)
        media = {"format": "hls", "hls_deadline": hls[0]} if hls else {}
        return {"status": "ready", "provider": provider, "url": url, "cover_url": cover, **media,
                **_memory_source(provider, source_id, url_page, started),
                "memory_renewable": origin == "saved_page",
                "search_cache_renewable": managed and (cache_match or cache_written),
                "duration": hydrated["duration"],
                "selected_source": (provider, source_id, url_page, hydrated["duration"], 0,
                                    _recording_revision(track)),
                "cacheable": not choice or choice[0] in failed
                or bool(reusable and (provider, url_page) == (choice[0], choice[2]))}
    if yandex_result:
        diag.mark("provider_attempt_yandex", "ready")
        diag.mark("resolved_via", "yandex_hedge")
        return {**yandex_result, "cacheable": True}
    if has_yandex and not known_yandex_tried and yandex_task is None and monotonic() < play_deadline:
        diag.mark("provider_fallback", "primary_budget" if unavailable else "primary_no_match")
        diag.mark("yandex_fallback_delay", round((monotonic() - started) * 1000))
        fallback = await resolve_yandex()
        if fallback:
            diag.mark("provider_attempt_yandex", "ready")
            diag.mark("resolved_via", "yandex_fallback")
            return {**fallback, "cacheable": not _moderator_choice(previous)}
    if unavailable:
        return {"status": "unavailable"}
    if not review:
        diag.mark("external", "not_found")
        return {"status": "not_found"}
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT INTO external_playback (id, recording, pending) VALUES (?, ?, 1)
            ON CONFLICT(id) DO UPDATE SET pending=1
            WHERE external_playback.page_url IS ?
        """, (recording_key(track), json.dumps(track, ensure_ascii=False), previous and previous["page_url"]))
        await conn.commit()
    diag.mark("external", "review")
    return {"status": "review"}


def _yandex_token():
    return (os.getenv("YANDEX_MUSIC_TOKEN") or os.getenv("YANDEX_TOKEN") or "").strip()


def _yandex_stream(track, deadline, *, stop=None):
    from yandex_music import Client
    from backend.downloader import _YandexDirectRequest

    def timeout():
        remaining = deadline - monotonic()
        if remaining <= 0 or (stop and stop.is_set()):
            raise TimeoutError
        return remaining

    started = monotonic()
    with diag.measure("yandex_identity"):
        track_id = _playable_yandex_id(track)
        if not track_id:
            return None
    expected = track["duration"]
    reserved = _reserved_provider.get() == "yandex"
    with diag.measure("slot_yandex"):
        acquired = expected and (reserved or _yandex_slots.acquire(blocking=False))
    if not acquired:
        diag.mark("yandex", "busy_or_no_duration")
        return None
    try:
        with diag.measure("yandex_client"):
            request = _YandexDirectRequest()
            request.playback_timeout = timeout
            client = Client(_yandex_token(), request=request)
        viewport.count_io("provider_http_calls")
        with diag.measure("search_yandex"):
            rows = client.tracks([track_id], timeout=timeout()) or ()
        item = next((row for row in rows if row and str(row.id) == track_id), None)
        if not item or not item.available:
            diag.mark("yandex", "recording_unavailable" if item else "recording_missing")
            diag.mark("provider_attempt_yandex", "no_match")
            return None
        if getattr(item, "explicit", False) is True and not _playable_yandex_id({**track, "explicit": True}):
            diag.mark("yandex", "explicit_recording")
            return None
        if not durations_match(recording_duration_ms(track), item.duration_ms):
            diag.mark("yandex", "duration_mismatch")
            diag.mark("provider_attempt_yandex", "no_match")
            return None
        if isinstance(getattr(item, "title", None), str):
            metadata = catalog._yandex_recording(item)
            if not metadata or (mismatch := _identity_mismatch(track, metadata)):
                diag.mark("yandex", mismatch if metadata else "invalid_recording_metadata")
                diag.mark("provider_attempt_yandex", "no_match")
                return None
        viewport.count_io("provider_http_calls")
        with diag.measure("yandex_formats"):
            versions = item.get_download_info(timeout=timeout()) or ()
        full = max((version for version in versions if version.codec == "mp3" and version.preview is False),
                   key=lambda version: version.bitrate_in_kbps, default=None)
        if full is None:
            diag.mark("yandex", "no_full_mp3")
            diag.mark("provider_attempt_yandex", "no_match")
            return None
        viewport.count_io("provider_http_calls")
        with diag.measure("yandex_url"):
            url = full.get_direct_link(timeout=timeout())
        with diag.measure("yandex_full_stream"):
            target = urlsplit(url)
            if (target.scheme != "https" or not target.hostname or target.username or target.password
                    or _client_bound_url(url)):
                return None
        timeout()
        diag.mark("yandex", "ready")
        return {"status": "ready", "provider": "yandex", "url": url, "cover_url": track.get("cover_url"),
                "duration": expected,
                **_memory_source("yandex", track_id, f"https://music.yandex.ru/track/{track_id}", started,
                                 verified_duration=item.duration_ms / 1000)}
    except Exception as error:
        _mark_transient("yandex", error)
        diag.mark("provider_attempt_yandex", "unavailable")
        return None
    finally:
        if not reserved:
            _yandex_slots.release()


async def card_details(track):
    release = track.get("release")
    artists = track.get("artists")
    yandex_id = catalog.yandex_track_id(track)
    if yandex_id:
        try:
            metadata = await catalog.track_by_id(yandex_id)
        except Exception:
            metadata = None
        if metadata:
            artists = metadata["artists"]
            source_release = metadata["release"]
            release = release or source_release
            if release and not release.get("cover_url") and release["source"] != "vk":
                if source_release and source_release["id"] == release["id"] and source_release["cover_url"]:
                    release = {**release, "cover_url": source_release["cover_url"]}
                elif not metadata["recording_cover_url"]:
                    try:
                        album = await catalog.album(release["id"])
                        if any(e["external"]["source_id"] == yandex_id for e in album["tracks"]):
                            release = {**release, "cover_url": album["cover_url"]}
                    except Exception:
                        pass
        recording_cover = (metadata and metadata["recording_cover_url"]) or track.get("recording_cover_url")
        image = recording_cover or (release and release.get("cover_url"))
        return dict(cover_url=image or track.get("cover_url"), verified=bool(image),
                    recording_cover_url=recording_cover, artists=artists, release=release)

    image, verified = await _artwork_by_name(track)
    return dict(cover_url=image or (release and release.get("cover_url")),
                recording_cover_url=image, verified=verified, artists=artists, release=release)


async def artwork(track):
    details = await card_details(track)
    return details["cover_url"], details["verified"]


async def _artwork_by_name(track):
    track_id = recording_key(track)
    row = await _saved_recording(track, track_id)
    if row and row["cover_priority"] == 3:
        return row["cover_url"], True
    try:
        candidates, _ = await catalog.search_page("yandex", f"{track['artist']} {track['title']}", 0)
    except Exception:
        candidates = []
    matches = [item for item in candidates if exact(track, item)]
    preferred = matches[0].get("cover_url") if len(matches) == 1 else None
    image = preferred or (row["cover_url"] if row else None) or track.get("cover_url")
    if image:
        priority = 3 if preferred else 1
        async with db.get_db() as conn:
            await conn.execute("""
                INSERT INTO external_playback (id, recording, cover_url, cover_priority) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET cover_url=excluded.cover_url, cover_priority=excluded.cover_priority
                WHERE excluded.cover_priority > external_playback.cover_priority
            """, (track_id, json.dumps(track, ensure_ascii=False), image, priority))
            await conn.commit()
    return image, bool(preferred)


async def request_source_review(track, provider, page):
    key = recording_key(track)
    async with db.get_db() as conn:
        await conn.execute("""
            INSERT INTO external_playback (id, recording, pending) VALUES (?, ?, 1)
            ON CONFLICT(id) DO UPDATE SET pending=1
        """, (key, json.dumps(track, ensure_ascii=False)))
        await conn.execute("""
            INSERT INTO external_recording_suggestions (recording_id, provider, page_url, reason)
            VALUES (?, ?, ?, 'admin_review')
            ON CONFLICT(recording_id, page_url) DO UPDATE SET reason=excluded.reason
        """, (key, provider, page))
        await conn.commit()


async def pending():
    async with db.get_db() as conn, conn.execute(
        """SELECT e.id, e.recording, (SELECT json_group_array(json_object(
                   'provider', s.provider, 'url', s.page_url, 'reason', s.reason))
               FROM external_recording_suggestions s WHERE s.recording_id=e.id) AS suggestions
           FROM external_playback e WHERE e.pending=1 OR (e.moderated=0 AND EXISTS (
               SELECT 1 FROM external_recording_suggestions s WHERE s.recording_id=e.id))
           ORDER BY e.rowid LIMIT 100""",
    ) as cursor:
        return [{"id": row["id"], **json.loads(row["recording"]), "suggestions": [
            {**item, "reason": SUGGESTION_REASONS[item["reason"]]}
            for item in json.loads(row["suggestions"])
        ]} for row in await cursor.fetchall()]


_STRICT_VERSION_LABEL = re.compile(r"\b(?:explicit|clean|live|remix|СЂРµРјРёРєСЃ|skit|СЃРєРёС‚)\b", re.I)


def _check_suggestion(track, provider, page):
    slot = _provider_slots[provider]
    if not slot.acquire(blocking=False):
        return None, "retry"
    state = {"stop": Event(), "deadline": monotonic() + 15}
    token = _probe.set(state)
    io_token = diag.selection_checkpoint.set(_checkpoint)
    reason = "stream"
    expected_labels = set(_STRICT_VERSION_LABEL.findall(track["title"].casefold()))

    def matches(candidate):
        nonlocal reason
        observed_labels = set(_STRICT_VERSION_LABEL.findall(candidate["title"].casefold()))
        mismatch = _identity_mismatch(track, candidate)
        if observed_labels != expected_labels or mismatch in {"version_label_conflict", "isrc_mismatch"}:
            reason = "version"
        elif mismatch in {"conflicting_artists", "missing_artists", "extra_artists"}:
            reason = "credits"
        elif mismatch:
            reason = "title"
        elif not exact(track, candidate):
            reason = "duration"
        else:
            reason = "stream"
            return True
        return False

    def soundcloud_matches(details):
        return (details["source_page"].rstrip("/") == page and matches(dict(
            title=details["source_title"], artist=details.get("source_artist") or "",
            duration=details.get("source_duration"))))

    def hitmo_matches(html):
        candidates = [item for item in catalog._hitmo_rows(html, page)
                      if item["url"].rstrip("/") == page]
        # Some song pages omit credits or duration. Use the same provider's indexed metadata
        # for this exact page when the direct response does not contain a complete row.
        if not any(item.get("duration") for item in candidates):
            indexed, _ = catalog.search_page_sync("hitmo", _search_query(track), 0)
            candidates.extend(item for item in indexed if item["url"].rstrip("/") == page)
        if not any(matches(item) for item in candidates if item.get("duration")):
            return None
        from backend import hitmo_parser

        if urlsplit(page).netloc == urlsplit(streams._HITMO_CANONICAL).netloc:
            return html if hitmo_parser._mp3_from_page(html, page) else None
        if hitmo_parser.BS4_AVAILABLE:
            soup = hitmo_parser.BeautifulSoup(html, "html.parser")
            for link in soup.select("a[href]"):
                if link["href"].rstrip("/") not in {page, urlsplit(page).path}:
                    continue
                node = link.find_parent(class_="track")
                if node and hitmo_parser._mp3_from_page(str(node), page):
                    return str(node)
        # A page with several audio embeds cannot safely be bound by taking its first link.
        links = set(hitmo_parser.RE_MP3_LINK.findall(html))
        if len(links) == 1:
            return html
        return None

    try:
        if not track["duration"]:
            return None, "duration"
        if provider == "soundcloud":
            result = _soundcloud(track, page, validate_recording=soundcloud_matches)
        else:
            result = _hitmo(track, page, validate_recording=hitmo_matches)
        return (result, "uncensored" if result else reason)
    except (requests.RequestException, SoundCloudForbidden, SoundCloudUnavailable, OSError, RuntimeError) as exc:
        _mark_transient(provider, exc)
        return None, "retry"
    finally:
        diag.selection_checkpoint.reset(io_token)
        _probe.reset(token)
        slot.release()


async def suggest(track, provider, page):
    track_id = recording_key(track)
    row = await _saved_recording(track, track_id)
    if _moderator_choice(row):
        return {"status": "approved"}
    key = track_id, page
    task = _suggestion_checks.get(key)
    if task is None:
        task = asyncio.create_task(_save_suggestion(track, track_id, provider, page))
        _suggestion_checks[key] = task

        def finish(done):
            _suggestion_checks.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
    return await asyncio.shield(task)


async def _save_suggestion(track, track_id, provider, page):
    lookup = "SELECT reason FROM external_recording_suggestions WHERE recording_id=? AND page_url=?"
    async with db.get_db() as conn, conn.execute(lookup, (track_id, page)) as cursor:
        previous = await cursor.fetchone()
    if previous:
        return {"status": "review", "reason": SUGGESTION_REASONS[previous["reason"]]}
    _, reason = await asyncio.to_thread(_check_suggestion, track, provider, page)
    async with db.get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute("SELECT * FROM external_playback WHERE id=?", (track_id,)) as cursor:
            if _moderator_choice(await cursor.fetchone()):
                return {"status": "approved"}
        if reason == "retry":
            return {"status": "retry"}
        await conn.execute("INSERT OR IGNORE INTO external_playback (id, recording) VALUES (?, ?)",
                           (track_id, json.dumps(track, ensure_ascii=False)))
        await conn.execute("""INSERT OR IGNORE INTO external_recording_suggestions
                              (recording_id, provider, page_url, reason) VALUES (?, ?, ?, ?)""",
                           (track_id, provider, page, reason))
        async with conn.execute(lookup, (track_id, page)) as cursor:
            stored = await cursor.fetchone()
        await conn.commit()
    return {"status": "review", "reason": SUGGESTION_REASONS[stored["reason"]]}


async def approve(track_id, provider, page, duration=None):
    if provider not in PROVIDERS:
        return False
    row = await saved(track_id)
    if not row:
        return False
    track = json.loads(row["recording"])
    if track_id != recording_key(track):
        row = await _saved_recording(track, recording_key(track))
        if not row or not row["pending"]:
            return False
    async with db.get_db() as conn, conn.execute(
        "SELECT 1 FROM external_recording_suggestions WHERE recording_id=? LIMIT 1", (row["id"],),
    ) as cursor:
        has_suggestion = bool(await cursor.fetchone())
    if not row["pending"] and (not has_suggestion or row["moderated"]):
        return False
    if track["provider"] == "library" and not await library_recording_is_current(track):
        return False
    hydrated = {**track, "duration": track["duration"] or duration}
    if not hydrated["duration"]:
        return False
    if has_suggestion:
        try:
            checked_provider, page = suggestion_page(page)
        except ValueError:
            return False
        if provider != checked_provider:
            return False
        result, _ = await asyncio.to_thread(_check_suggestion, hydrated, provider, page)
    elif provider == "hitmo":
        candidates, _ = await catalog.search_page("hitmo", _search_query(track), 0)
        if not any(item["url"] == page and (exact(hydrated, item) or (
            not item.get("duration") and _identity_mismatch(hydrated, item) is None
        )) for item in [track, *candidates]):
            return False
    if not has_suggestion:
        result = await asyncio.to_thread(_resolve, hydrated, provider, page)
    if not result:
        return False
    source_id, source_page, url, image, *_ = result
    await _store(track, (provider, source_id, source_page, url, image),
                 moderated=True, duration=hydrated["duration"], media_format="hls" if result[4:] else "mp3")
    return True
