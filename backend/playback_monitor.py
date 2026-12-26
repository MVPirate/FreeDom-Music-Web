"""Bounded playback monitoring. Durations use monotonic clocks in their own process."""
from bisect import bisect_right
from collections import Counter, OrderedDict, defaultdict, deque
from re import search
from time import monotonic, time

PERIODS = (300, 900, 3600, 86400)
CANCELLED = {"paused", "superseded", "closed"}
INCOMPLETE = {"aborted", "observation_timeout", "next_unavailable", "wave_empty"}
PROVIDERS = {"soundcloud", "soundcloud_hls", "hitmo", "yandex", "soundcloud_widget"}
PROBES = {"provider_attempt_" + provider: provider for provider in ("soundcloud", "hitmo", "yandex")}
STAGES = {
    "telegram_user", "account_db", "track_db", "external_access", "stream_access", "channel",
    "beta_gate", "audio_cache_lookup", "saved_source_db", "saved_source_write_db", "source_write_db",
    "saved_page_probe", "playback_memory_db", "resolution_wait", "shared_wait", "preparation_join", "verify_mp3", "ffprobe",
    "soundcloud_metadata_and_url", "soundcloud_hls_manifest", "hitmo_url", "yandex_url",
    "yandex_identity", "yandex_client", "yandex_formats", "yandex_full_stream",
    "search_soundcloud", "search_hitmo", "search_yandex", "resolve_yandex",
    "resolve_soundcloud", "resolve_hitmo", "fallback_launch_delay", "yandex_fallback_delay",
    "wave_recommendations", "wave_playback_cards", "local_file_check", "server_eq",
    "wave_catalog_read", "wave_artist_reads", "wave_preferences", "wave_catalog_sources",
    "wave_credits", "wave_external_cards", "wave_rank",
    "resolution_queue_wait", "slot_soundcloud", "slot_hitmo", "slot_yandex",
}
MIN_ALERT = 20
MIN_P99 = 100
queue_preparations = Counter(ready=0, used=0, cancelled=0, active_local=0)


def add_resource_alerts(report):
    alerts = report["alerts"]
    visible = report["preparation"]["visible"]
    # Used generations are a lower bound while prepared links remain available.
    finished = visible["prepared"] - visible["ready_unused"]
    if finished >= MIN_ALERT and visible["used"] / finished < .2:
        alerts.append({"kind": "preparation"})
    load = report["preparation"]["background"]
    if load["queued"] and load["running_ms"] >= 5000:
        alerts.append({"kind": "backlog"})
    cache = report["audio_cache"]
    if cache.get("storage_unavailable"):
        alerts.append({"kind": "storage_unavailable"})
    if cache.get("enabled") and "bytes" in cache:
        if cache["bytes"] >= cache["limit_bytes"] * .95:
            alerts.append({"kind": "cache_full"})
    free = cache.get("free_bytes")
    if free is not None and free <= cache.get("reserve_bytes", 2 * 1024**3):
        alerts.append({"kind": "disk"})


def public_recording(track):
    # Only catalog metadata, never request text, URLs, tickets or user identifiers.
    def field(name):
        value = track.get(name)
        if not isinstance(value, str) or search(r"(?i)://|www\.|t\.me/|tgwebapp|initdata|[?&]\w+=", value):
            return ""
        return " ".join(value[:160].split())

    return {"title": field("title"), "artist": field("artist")}


def distribution(values):
    if not values:
        return None
    values = sorted(values)
    count = len(values)

    def percentile(p):
        return values[(count * p + 99) // 100 - 1]

    mid = count // 2
    median = values[mid] if count % 2 else (values[mid - 1] + values[mid]) / 2
    return {"n": count, "mean": round(sum(values) / count, 1), "median": median,
            "p95": percentile(95), "p99": percentile(99) if count >= MIN_P99 else None}


def summarize(rows, *, thresholds=False):
    states = Counter(row["state"] for row in rows)
    times = [row["start_ms"] for row in rows if row["start_ms"] is not None]
    completed = states["success"] + states["error"]
    result = {
        "attempts": len(rows), "successful": states["success"], "errors": states["error"],
        "cancelled": states["cancelled"], "incomplete": states["incomplete"],
        "success_percent": round(100 * states["success"] / completed, 1) if completed else None,
        "duration": distribution(times),
    }
    if thresholds:
        times.sort()
        result["threshold_percent"] = {
            name: round(100 * count / len(times), 1) if times else None
            for name, count in (
                ("within_500", bisect_right(times, 500)), ("within_1000", bisect_right(times, 1000)),
                ("within_2000", bisect_right(times, 2000)), ("over_3000", len(times) - bisect_right(times, 3000)),
                ("over_5000", len(times) - bisect_right(times, 5000)),
            )
        }
    return result


def _last(events, names, after=-1):
    return next((event[1] for event in reversed(events) if event[0] in names and event[1] >= after), None)


def _classify(row, requests):
    events = row["events"]
    tags = {name: value for name, _, *values in events for value in values if isinstance(value, str)}
    media = tags.get("link_received") or tags.get("media")
    related = [request for request, _ in requests]
    last_api = next((request for request in reversed(related) if request["route"] == "external"), None)
    delivery = next((value for name, value, *_ in reversed(last_api["stages"]) if name == "delivery"), None) if last_api else None
    local_delivery = next((value for request in reversed(related)
                           if request["route"] in ("local_media", "ios_eq", "local_lookup")
                           for name, value, *_ in reversed(request["stages"]) if name == "delivery"), None)
    widget = media == "widget" or any(event[0] == "widget_play" for event in events)
    provider = "soundcloud_widget" if widget else media if media in PROVIDERS else "unknown"
    if media == "audio_cache":
        source = "audio_cache"
    elif provider != "unknown":
        source = "cached_url" if delivery == "cached_url" else provider
    elif media == "trailer" or row.get("source") == "trailer":
        source = "trailer"
    elif media in ("local_file", "local_route"):
        if local_delivery == "external_redirect":
            source = "legacy_external"
        elif local_delivery == "local_file" or media == "local_file":
            source = "local_file"
        else:
            source = "local_route"
    elif media == "external_url":
        source = "legacy_external"
    else:
        source = "unknown"
    state = ("success" if row["outcome"] == "started" else "cancelled" if row["outcome"] in CANCELLED
             else "incomplete" if row["outcome"] in INCOMPLETE else "error")
    played = position = None
    assigned = _last(events, {"source_assigned", "widget_src"})
    if state == "success":
        played = _last(events, {"playing", "widget_play"}, assigned if assigned is not None else -1)
        position = _last(events, {"position_advanced"}, played if played is not None else -1)
    wait = next((ms for name, ms, *_ in events if name == "waiting" and
                 (assigned is None or ms >= assigned) and played is not None and ms <= played), None)
    startup_buffer = played - wait if wait is not None else None
    play_call = _last(events, {"play_call"}, assigned if assigned is not None else -1)
    trigger = tags.get("trigger")
    mode = ("recovery" if row["action"] == "recovery" or "retry_mode" in tags
            else "automatic" if trigger == "ended" else "manual")
    preparation = tags.get("preparation_result")
    if last_api and ["visible_preparation", "used"] in last_api["stages"]:
        preparation = "used"
    selection = row.get("selection", "unknown")
    item = {
        "source": source, "provider": provider, "client": row.get("platform", "unknown"),
        "selection": selection, "mode": mode,
        "preparation": ("prepared" if preparation == "used" else
                        "unprepared" if preparation in ("no_plan", "cache_miss") else "unknown"),
        "outcome": row["outcome"], "wave": row["action"] == "wave",
        "adoption": [event[2] for event in events if event[0] == "buffer_adoption"],
        "state": state, "start_ms": played, "position_ms": position, "startup_buffer_ms": startup_buffer,
        "api_ms": [], "server_api_ms": [], "network_overhead_ms": [], "search_ms": [], "provider_search_ms": [],
        "cache": Counter(), "probes": [],
        "admission_ms": [], "provider_slot_ms": [], "soundcloud_ms": [], "hitmo_ms": [], "yandex_ms": [],
        "mp3_probe_ms": [], "hls_probe_ms": [],
    }
    starts = {event[2]: event[1] for event in events if event[0].endswith("_api_request")}
    headers = {event[2]: event[1] for event in events if event[0].endswith("_api_headers")}
    responses = {event[2]: event[1] for event in events if event[0].endswith("_api_response")}
    failures = {event[2][0]: event[1] for event in events if event[0].endswith("_api_failure")}
    detail = []
    by_part = {request["part"]: (request, metadata) for request, metadata in requests
               if request["route"] != "external_confirmation"}
    metadata = None
    for part in dict.fromkeys([*starts, *by_part]):
        request, name = by_part.get(part, (None, None))
        if name and (name["title"] or name["artist"]):
            metadata = name
        steps = []
        request_cache = []
        request_probes = {}
        if part in starts and part in responses:
            duration = responses[part] - starts[part]
            if duration >= 0:
                item["api_ms"].append(duration)
                steps.append(("api_client", duration))
        if part in starts and part in failures and failures[part] >= starts[part]:
            steps.append(("api_error_wait", failures[part] - starts[part]))
        if request:
            if request["route"] in ("external", "local_lookup", "wave"):
                item["server_api_ms"].append(request["ms"])
                steps.append(("api_server", request["ms"]))
            else:
                steps.append(("media_server", request["ms"]))
            if part in starts and part in headers:
                overhead = headers[part] - starts[part] - request["ms"]
                if overhead >= 0:
                    item["network_overhead_ms"].append(overhead)
                    steps.append(("network_overhead", overhead))
            for stage, value, *_ in request["stages"]:
                if stage in STAGES and type(value) is int:
                    steps.append((stage, value))
                    if stage in ("resolution_wait", "shared_wait"):
                        item["search_ms"].append(value)
                    if stage in ("search_soundcloud", "search_hitmo", "search_yandex"):
                        item["provider_search_ms"].append(value)
                    if stage == "saved_page_probe":
                        item["cache"]["saved_page_probe"] += 1
                    if stage == "resolution_queue_wait":
                        item["admission_ms"].append(value)
                    if stage in ("slot_soundcloud", "slot_hitmo", "slot_yandex"):
                        item["provider_slot_ms"].append(value)
                    if stage in ("resolve_soundcloud", "resolve_hitmo", "resolve_yandex"):
                        item[stage.removeprefix("resolve_") + "_ms"].append(value)
                    if stage == "verify_mp3":
                        item["mp3_probe_ms"].append(value)
                    if stage == "soundcloud_hls_manifest":
                        item["hls_probe_ms"].append(value)
                if stage == "resolution_queue" and value in ("full", "deadline", "client_limit", "shared_client_limit"):
                    item["cache"]["queue_" + value] += 1
                if stage == "provider_queue":
                    item["cache"]["provider_queue_deadline"] += 1
                if stage in ("soundcloud", "hitmo", "yandex") and value == "http_429":
                    item["cache"]["provider_429"] += 1
                if stage == "playback_memory" and value in ("known", "unknown"):
                    item["cache"]["memory_" + value] += 1
                if stage == "stream_cache" and value in ("hit", "miss", "expired", "joined", "negative_hit", "invalidated"):
                    item["cache"][value] += 1
                    request_cache.append(value)
                if stage == "stream_refresh" and value == "client":
                    item["cache"]["recheck"] += 1
                if stage == "playback_memory" and value == "url_reissued":
                    item["cache"]["known_reissued"] += 1
                if stage == "playback_memory_global_search":
                    item["cache"]["global_search"] += 1
                if stage == "audio_cache" and value in ("hit", "miss"):
                    item["cache"]["audio_" + value] += 1
                    request_cache.append("audio_" + value)
                if stage in PROBES and value in ("ready", "unavailable", "no_match"):
                    request_probes[PROBES[stage]] = value
            item["probes"].extend(request_probes.items())
        if steps or request_cache:
            detail.append({"part": part, "route": request["route"] if request else next(
                (event[0].split("_api_")[0] for event in events
                 if event[0].endswith("_api_request") and event[2] == part), "unknown"),
                "steps": steps, "cache": request_cache})
    slow = None
    elapsed = row["ms"] if state == "error" else played
    if elapsed is not None and elapsed > 3000:
        slow = {"recording": metadata, "track_id": row.get("track_id"), "requests": detail,
                "client_steps": {key: value for key, value in {
                    "select": _last(events, {"select"}), "source_assigned": assigned, "play_call": play_call,
                    "before_api": min(starts.values()) if starts else None,
                    "startup_buffer": startup_buffer, "playing": played, "position_advanced": position,
                }.items() if value is not None},
                "cache": dict(item["cache"]), "source": source, "provider": provider, "client": item["client"],
                "start_ms": played, "elapsed_ms": elapsed, "state": state}
    return item, slow


class PlaybackMonitor:
    def __init__(self, *, capacity=12000, clock=monotonic, wall_clock=time):
        self.clock = clock
        self.wall_clock = wall_clock
        self.rows = deque()
        self.slow = deque(maxlen=150)
        self.requests = OrderedDict()
        self.seen = set()
        self.capacity = capacity
        self.discarded_at = None
        self.started_at = clock()
        self.samples = 0
        self.rate_limited = 0

    def request(self, record, metadata):
        run = record["run"]
        now = self.clock()
        self._prune_requests(now)
        _, records = self.requests.pop(run, (now, []))
        if len(records) < 12:
            records.append((record, metadata))
        self.requests[run] = now, records
        if len(self.requests) > 768:
            self.requests.popitem(last=False)

    def _prune_requests(self, now):
        while self.requests and next(iter(self.requests.values()))[0] <= now - 120:
            self.requests.popitem(last=False)

    def _prune(self, now):
        while self.rows and self.rows[0][0] <= now - PERIODS[-1]:
            _, key, _ = self.rows.popleft()
            self.seen.discard(key)

    def add(self, report):
        now = self.clock()
        self._prune(now)
        if report["id"] in self.seen:
            return
        self._prune_requests(now)
        _, requests = self.requests.pop(report["id"], (now, []))
        if report["action"] == "buffer":
            row, slow = {"buffer_ms": report["ms"], "buffer_complete": report["outcome"] == "buffered"}, None
        else:
            row, slow = _classify(report, requests)
            if row["state"] == "success" and row["preparation"] == "prepared" and row["source"] == "local_file":
                queue_preparations["used"] += 1
        self.seen.add(report["id"])
        self.rows.append((now, report["id"], row))
        if len(self.rows) > self.capacity:
            self.discarded_at, key, _ = self.rows.popleft()
            self.seen.discard(key)
        if slow:
            self.samples += 1
            self.slow.append((now, {"sample": self.samples, "at": int(self.wall_clock()), **slow}))

    def capture(self, period):
        now = self.clock()
        self._prune(now)
        cutoff = now - period
        rows = []
        for stamp, _, row in reversed(self.rows):
            if stamp <= cutoff:
                break
            rows.append(row)
        details = {
            "period": period, "as_of": int(self.wall_clock()),
            "slow": [item.copy() for stamp, item in reversed(self.slow) if stamp > cutoff][:12],
            "coverage_seconds": min(period, int(now - self.started_at)),
            "rate_limited_since_start": self.rate_limited,
            "truncated": self.discarded_at is not None and self.discarded_at > cutoff,
        }
        return rows, details

    def snapshot(self, period):
        return self.aggregate(self.capture(period))

    @staticmethod
    def aggregate(captured):
        samples, details = captured
        rows, stalls = [], []
        for row in samples:
            (stalls if "buffer_ms" in row else rows).append(row)
        groups = {}
        for dimension in ("source", "provider", "client", "selection", "mode", "preparation"):
            by_key = defaultdict(list)
            for row in rows:
                by_key[row[dimension]].append(row)
            groups[dimension] = {key: summarize(values) for key, values in by_key.items()}
        cache = Counter()
        probes = defaultdict(Counter)
        for row in rows:
            cache.update(row["cache"])
            for provider, outcome in row["probes"]:
                probes[provider][outcome] += 1
        metrics = {
            key: distribution([value for row in rows for value in row[key]])
            for key in ("api_ms", "server_api_ms", "network_overhead_ms", "search_ms", "provider_search_ms",
                        "admission_ms", "provider_slot_ms", "soundcloud_ms", "hitmo_ms", "yandex_ms",
                        "mp3_probe_ms", "hls_probe_ms")
        }
        for key in ("position_ms", "startup_buffer_ms"):
            metrics[key] = distribution([row[key] for row in rows if row[key] is not None])
        metrics["rebuffer_ms"] = distribution([row["buffer_ms"] for row in stalls if row["buffer_complete"]])
        wave_rows = [row for row in rows if row["wave"]]
        adoption = [entry for row in rows for entry in row["adoption"]]
        metrics["wave_position_ms"] = distribution([row["position_ms"] for row in wave_rows
                                                     if row["position_ms"] is not None])
        metrics["adopted_buffer_ms"] = distribution([ms for reason, ms in adoption
                                                       if reason == "buffer_used"])
        totals = summarize(rows, thresholds=True)
        totals["failure_reasons"] = dict(Counter(row["outcome"] for row in rows if row["state"] == "error"))
        totals["buffer_adoption"] = dict(Counter(reason for reason, _ in adoption))
        totals["wave"] = summarize(wave_rows)
        lookups = cache["hit"] + cache["miss"] + cache["expired"]
        totals["url_cache_hit_percent"] = round(cache["hit"] * 100 / lookups, 1) if lookups else None
        alerts = []
        if totals["duration"] and totals["duration"]["n"] >= MIN_ALERT and totals["duration"]["p95"] > 5000:
            alerts.append({"kind": "latency"})
        if totals["successful"] + totals["errors"] >= MIN_ALERT and totals["success_percent"] < 90:
            alerts.append({"kind": "errors"})
        for provider, summary in groups["provider"].items():
            elapsed = summary["duration"]
            completed = summary["errors"] + summary["successful"]
            if provider != "unknown" and ((elapsed and elapsed["n"] >= MIN_ALERT and elapsed["p95"] > 5000)
                                          or (completed >= MIN_ALERT and summary["success_percent"] < 90)):
                alerts.append({"kind": "provider", "provider": provider})
        for provider, outcomes in probes.items():
            count = sum(outcomes.values())
            if count >= MIN_ALERT and outcomes["unavailable"] / count > .3:
                alerts.append({"kind": "provider_probe", "provider": provider})
        return {**details, "totals": totals, "groups": groups, "timings": metrics, "cache": dict(cache),
                "provider_probes": dict(probes), "alerts": alerts, "buffer_count": len(stalls)}


monitor = PlaybackMonitor()
