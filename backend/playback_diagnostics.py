"""Request-local playback timings. Only fixed labels and numeric values are recorded."""

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic, perf_counter
from urllib.parse import unquote

from starlette.requests import Request


stages = ContextVar("playback_stages", default=None)
selection_checkpoint = ContextVar("playback_selection_checkpoint", default=None)
recording = ContextVar("playback_diagnostic_recording", default=None)
RUN_ID = re.compile(r"[a-f0-9]{32}")
_ID = re.compile(RUN_ID.pattern + r"\.[1-9][0-9]{0,3}")
_MEDIA = re.compile(r"/api/stream/[0-9]+(?:/equalized|/lab)?")
_AUDIO_CACHE = "/api/playback/audio-cache"
_LOOKUP = re.compile(r"/api/get_stream_url/[0-9]+")

VERSION = 1
MAX_BODY = 8192
MAX_EVENTS = 48
MAX_MS = 120000
_ACTIONS = frozenset("play next previous resume wave recovery eq_change repeat buffer".split())
_SOURCES = frozenset("local external trailer".split())
_REASONS = frozenset("""
    loading wave_skipped started paused superseded closed observation_timeout widget_error_or_duration_mismatch
    wave_timeout startup_budget review not_found unavailable aborted next_unavailable wave_skip_limit
    wave_empty api_rejected request_timeout autoplay_denied unsupported_media network_error
    request_or_media_failed metadata_timeout playing_timeout metadata_error duration_mismatch
    media_error_after_play queue_changed different_selection expired play_arrived_first playback_changed
    external local cache_miss no_plan pending ready skipped used missing foreign invalidated
    ended button media-session error startup_budget cache_ready looked_up fresh signed_local
    soundcloud hitmo yandex soundcloud_hls soundcloud_widget ios_server_eq plain_after_eq audio_cache
    lookup list prepared_local retry trailer ios_server_eq_resume resume_existing refresh fallback
    local_file local_route external_url widget user player buffered interrupted
    buffer_used buffer_missing buffer_expired buffer_mismatch buffer_unready buffer_equalizer
""".split())
_STAGES = frozenset("""
    intent select preparation preparation_result ready_result source_assigned play_call
    loadedmetadata loadeddata canplay playing metadata_ready loadeddata_ready canplay_ready position_advanced
    waiting stalled media_error seeking seeked seek link_received trigger wave_skip
    widget_duration_verified widget_play widget_src media media_request eq_fallback stream_refresh provider_fallback
    local_fallback external_api_request external_api_headers external_api_response external_api_failure
    local_api_request local_api_headers local_api_response local_api_failure
    wave_api_request wave_api_headers wave_api_response wave_api_failure
    wave_prepared_selection buffer_adoption
    next_prepare_started next_prepare_used next_prepare_discarded retry_mode buffer_start buffer_end post_start_interrupt media_first_byte
""".split())
_PARTS = frozenset(("media_request", *(f"{group}_api_{step}"
                                     for group in ("external", "local", "wave")
                                     for step in ("request", "headers", "response"))))
_PAIRS = frozenset(("wave_skip", "external_api_failure", "local_api_failure", "wave_api_failure"))
_OPTIONAL_PAIR = frozenset(("stream_refresh", "provider_fallback"))
_LABELS = frozenset("""
    preparation preparation_result ready_result link_received trigger media eq_fallback local_fallback
    next_prepare_started next_prepare_used next_prepare_discarded retry_mode seek post_start_interrupt
""".split())


def _integer(value, low=0, high=MAX_MS):
    return type(value) is int and low <= value <= high


def _label(value, choices):
    return type(value) is str and value in choices


def _reason(value):
    return _label(value, _REASONS) or (type(value) is str and re.fullmatch(r"http_[45][0-9]{2}", value))


def _event_value(stage, values):
    if stage == "media_first_byte":
        return len(values) == 1 and _integer(values[0])
    if stage == "buffer_adoption":
        return (len(values) == 1 and type(values[0]) is list and len(values[0]) == 2
                and _label(values[0][0], ("buffer_used", "buffer_missing", "buffer_expired",
                                          "buffer_mismatch", "buffer_unready", "buffer_equalizer"))
                and _integer(values[0][1], high=120000))
    if stage in _PARTS or stage == "media_error":
        return len(values) == 1 and _integer(values[0], 1, 4 if stage == "media_error" else 9999)
    if stage in _LABELS:
        return len(values) == 1 and _reason(values[0])
    if stage in _PAIRS or stage in _OPTIONAL_PAIR:
        if len(values) != 1:
            return False
        value = values[0]
        if stage in _OPTIONAL_PAIR and _reason(value):
            return True
        if type(value) is not list or len(value) != 2:
            return False
        left, right = value
        if stage == "wave_skip":
            return _reason(left) and _integer(right)
        if stage in _PAIRS:
            return _integer(left, 1, 9999) and _reason(right)
        return _label(left, ("soundcloud", "hitmo", "yandex")) and _reason(right)
    return not values


def valid_client(row):
    if type(row) is not dict or set(row) - {
        "id", "action", "source", "selection", "events", "ms", "outcome", "platform", "track_id",
        "screen", "recording_key", "artist", "title",
    }:
        return False
    trace = row.get("id")
    if not (type(trace) is str and RUN_ID.fullmatch(trace) and _label(row.get("action"), _ACTIONS)
            and _reason(row.get("outcome")) and _integer(row.get("ms"))):
        return False
    if "source" in row and not _label(row["source"], _SOURCES):
        return False
    if "selection" in row and not _label(row["selection"], ("first", "repeat")):
        return False
    if "platform" in row and not _label(row["platform"], ("ios", "android", "desktop", "unknown")):
        return False
    if "track_id" in row and not _integer(row["track_id"], 1, 2**53 - 1):
        return False
    if "screen" in row:
        from backend.playback_journal import SCREENS
        if not _label(row["screen"], SCREENS):
            return False
    if "recording_key" in row and not (type(row["recording_key"]) is str and
                                       re.fullmatch(r"[a-f0-9]{64}", row["recording_key"])):
        return False
    if any(field in row and (type(row[field]) is not str or len(row[field]) > 160)
           for field in ("artist", "title")):
        return False
    events = row.get("events")
    if type(events) is not list or not 1 <= len(events) <= MAX_EVENTS:
        return False
    previous = 0
    for event in events:
        if not (type(event) is list and len(event) in (2, 3) and _label(event[0], _STAGES)
                and _integer(event[1], previous, row["ms"])):
            return False
        if not _event_value(event[0], event[2:]):
            return False
        previous = event[1]
    if row["action"] == "buffer":
        return row["outcome"] in ("buffered", "interrupted") and events == [
            ["buffer_start", 0], ["buffer_end", row["ms"]],
        ]
    interrupts = [event for event in events if event[0] == "post_start_interrupt"]
    if interrupts and (row["outcome"] != "started" or len(interrupts) != 1 or interrupts[0] != events[-1]):
        return False
    return row["outcome"] not in ("buffered", "interrupted")


class RecentPlayback:
    """Bounded per-worker diagnostics. No user identifiers or media URLs."""

    def __init__(self, *, capacity=512, ttl=1800, per_minute=240, clock=monotonic):
        self.records = deque(maxlen=capacity)
        self.admissions = deque()
        self.ttl = ttl
        self.per_minute = per_minute
        self.clock = clock

    def _prune(self, now):
        while self.records and self.records[0][0] <= now - self.ttl:
            self.records.popleft()
        while self.admissions and self.admissions[0] <= now - 60:
            self.admissions.popleft()

    def admit(self):
        now = self.clock()
        self._prune(now)
        if len(self.admissions) >= self.per_minute:
            return False
        self.admissions.append(now)
        return True

    def add(self, row):
        now = self.clock()
        self._prune(now)
        self.records.append((now, row))

    def recent(self):
        self._prune(self.clock())
        return [row for _, row in self.records]


client_reports = RecentPlayback(per_minute=120)
server_reports = RecentPlayback()


def _distribution(values):
    if not values:
        return None
    values = sorted(values)
    return {"n": len(values), "p50": values[(len(values) * 50 + 99) // 100 - 1],
            "p95": values[(len(values) * 95 + 99) // 100 - 1], "max": values[-1]}


def snapshot(run=None, limit=20):
    clients = list({row["id"]: row for row in client_reports.recent()}.values())
    server = server_reports.recent()
    groups = defaultdict(list)
    routes = defaultdict(list)
    server_stages = defaultdict(lambda: defaultdict(list))
    server_paths = Counter()
    for row in clients:
        trigger = next((value for name, _, *values in row["events"] if name == "trigger" for value in values), None)
        groups[(row["action"], row.get("source"), row.get("selection"), trigger)].append(row)
    for row in server:
        routes[row["route"]].append(row["ms"])
        stages_by_label = {name: value for name, value, *_ in row["stages"] if isinstance(value, str)}
        path = stages_by_label.get("resolved_via") or stages_by_label.get("delivery")
        if stages_by_label.get("stream_cache") == "joined":
            path = "shared_resolution"
        if path:
            server_paths[path] += 1
        for name, value, *_ in row["stages"]:
            if type(value) is int:
                server_stages[row["route"]][name].append(value)
    aggregates = []
    for (action, source, selection, trigger), rows in groups.items():
        playing = []
        advanced = []
        preparation = Counter()
        for row in rows:
            events = row["events"]
            if row["outcome"] == "started":
                # The last media attempt is the one that actually advanced.
                playing.extend([ms for name, ms, *_ in events if name in ("playing", "widget_play")][-1:])
                advanced.extend([ms for name, ms, *_ in events if name == "position_advanced"][-1:])
            preparation.update([value for name, _, *values in events
                                if name == "preparation_result" for value in values][-1:])
        aggregates.append({"action": action, "source": source, "selection": selection, "trigger": trigger,
                           "outcomes": dict(Counter(row["outcome"] for row in rows)),
                           "preparation": dict(preparation),
                           "playing_ms": _distribution(playing), "position_ms": _distribution(advanced)})
    if run:
        clients = [row for row in clients if row["id"] == run]
        server = [row for row in server if row["run"] == run]
    else:
        recent_ids = dict.fromkeys([row["id"] for row in clients[-limit:]]
                                  + [row["run"] for row in server[-limit:]])
        clients = clients[-limit:]
        server = [row for row in server if row["run"] in recent_ids][-limit * 8:]
    return {"version": VERSION, "retention_seconds": client_reports.ttl,
            "client": clients, "server": server,
            "aggregates": {"client": aggregates,
                           "server_paths": dict(server_paths),
                           "server_ms": {route: _distribution(values) for route, values in routes.items()},
                           "server_stage_ms": {route: {stage: _distribution(values) for stage, values in timings.items()}
                                               for route, timings in server_stages.items()}}}


def request_trace(scope):
    if scope["type"] != "http":
        return None, None
    path, method = scope["path"], scope["method"]
    if method == "POST" and path == "/api/playback/external":
        return "external", Request(scope).headers.get("X-Playback-Diagnostics")
    if method == "POST" and path == "/api/playback/external/confirm":
        return "external_confirmation", Request(scope).headers.get("X-Playback-Diagnostics")
    if method == "GET" and path == "/api/wave":
        return "wave", Request(scope).headers.get("X-Playback-Diagnostics")
    if method == "GET" and _LOOKUP.fullmatch(path):
        return "local_lookup", Request(scope).headers.get("X-Playback-Diagnostics")
    if method in ("GET", "HEAD") and (_MEDIA.fullmatch(path) or path == _AUDIO_CACHE):
        route = "audio_cache_media" if path == _AUDIO_CACHE else "ios_eq" if path.endswith("/equalized") else "local_media"
        return route, Request(scope).query_params.get("playback_diag")
    return None, None


class Middleware:
    def __init__(self, app, *, logger):
        self.app = app
        self.logger = logger

    async def __call__(self, scope, receive, send):
        route, trace = request_trace(scope)
        if not trace or not _ID.fullmatch(trace) or not server_reports.admit():
            return await self.app(scope, receive, send)

        events = []
        token = stages.set(events)
        metadata_token = recording.set(None)
        started = perf_counter()
        reported = False
        media_route = route in ("local_media", "ios_eq", "audio_cache_media") and scope["method"] == "GET"
        header_status = None
        header_ms = None

        def report(status, elapsed=None):
            nonlocal reported
            reported = True
            run, part = trace.split(".")
            record = {"id": trace, "run": run, "part": int(part), "route": route, "status": status,
                      "ms": round((perf_counter() - started) * 1000) if elapsed is None else elapsed,
                      "stages": events[:MAX_EVENTS]}
            server_reports.add(record)
            from backend import playback_monitor
            playback_monitor.monitor.request(record, recording.get())
            if Request(scope).headers.get("X-Playback-Monitor") != "1":
                self.logger.info("playback_diag %s", json.dumps(record, separators=(",", ":")))

        async def send_with_timing(message):
            nonlocal header_ms, header_status
            kind = message["type"]
            if kind == "http.response.start":
                header_status = message["status"]
                header_ms = round((perf_counter() - started) * 1000)
                if not media_route or header_status not in (200, 206):
                    report(header_status, header_ms)
            elif media_route and not reported and header_status in (200, 206) and kind == "http.response.body":
                if message.get("body"):
                    _append(events, ["first_media_bytes_app", round((perf_counter() - started) * 1000)])
                    report(header_status, header_ms)
                elif not message.get("more_body"):
                    report(header_status, header_ms)
            await send(message)

        try:
            await self.app(scope, receive, send_with_timing)
        except asyncio.CancelledError:
            if not reported:
                report("cancelled")
            raise
        finally:
            if not reported:
                # A path-send / empty-body extension may leave the first bytes unobservable.
                report("no_response" if header_status is None else header_status, header_ms)
            stages.reset(token)
            recording.reset(metadata_token)


def describe_recording(track):
    if stages.get() is not None:
        from backend.playback_monitor import public_recording
        recording.set(public_recording(track))


class RedactStreamQuery(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            if isinstance(target, str):
                path = target.partition("?")[0]
                if _MEDIA.fullmatch(unquote(path)) or unquote(path) == _AUDIO_CACHE:
                    record.args = (client, method, path, version, status)
        return True


def _append(events, entry):
    if events is not None and len(events) < MAX_EVENTS:
        events.append(entry)


def mark(label, reason):
    _append(stages.get(), [label, reason])


def extend(entries):
    events = stages.get()
    if events is not None:
        events.extend(entries[:max(0, MAX_EVENTS - len(events))])


async def in_thread(label, call, *args, **kwargs):
    events = stages.get()
    if events is None:
        return await asyncio.to_thread(call, *args, **kwargs)
    queued = perf_counter()

    def run():
        _append(events, [label, round((perf_counter() - queued) * 1000)])
        return call(*args, **kwargs)

    return await asyncio.to_thread(run)


@contextmanager
def measure(label):
    events = stages.get()
    if events is None:
        yield
        return
    started = perf_counter()
    outcome = None
    try:
        yield
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as error:
        status = getattr(error, "status_code", None)
        outcome = status if _integer(status, 400, 599) else "failed"
        raise
    finally:
        elapsed = round((perf_counter() - started) * 1000)
        _append(events, [label, elapsed] if outcome is None else [label, elapsed, outcome])
