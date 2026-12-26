"""Admission and aggregate diagnostics for speculative viewport preparation."""

import os
from collections import Counter, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic


BATCH_SIZE = 4
_user_until = OrderedDict()
_active = False
_next_batch = 0.0
_ready = OrderedDict()
_counts = Counter()
_lock = Lock()
_observed = None
probe = ContextVar("visible_preparation_probe", default=None)


def enabled():
    return os.getenv("BETA_VISIBLE_PREPARATION", "1") == "1"


def overloaded():
    get_load = getattr(os, "getloadavg", None)
    if get_load is None:
        return False
    try:
        return get_load()[0] >= .9 * (os.cpu_count() or 1)
    except OSError:
        return False


def admit(user_id):
    global _active, _next_batch
    now = monotonic()
    if _active or now < _next_batch or now < _user_until.get(user_id, 0):
        increment("batches_throttled")
        return False
    _active = True
    _next_batch = now + 1
    _user_until[user_id] = now + 4
    _user_until.move_to_end(user_id)
    if len(_user_until) > 1024:
        _user_until.popitem(last=False)
    return True


def release():
    global _active
    _active = False


def increment(metric, amount=1):
    with _lock:
        _counts[metric] += amount


@dataclass
class Attempt:
    work_ms: int = 0
    cancelled: bool = False
    calls: Counter = field(default_factory=Counter)
    used: bool = False


@contextmanager
def observe(attempt):
    global _observed
    _observed = attempt
    try:
        yield
    finally:
        _observed = None


def count_io(kind):
    attempt = probe.get()
    if attempt is not None:
        with _lock:
            attempt.calls[kind] += 1
            _counts[kind] += 1
            if attempt.used:
                _counts["used_" + kind] += 1


def prepared(generation, expires_at, attempt):
    increment("prepared")
    _ready[generation] = expires_at, attempt
    _prune()
    if len(_ready) > 256:
        _ready.popitem(last=False)


def _prune():
    now = monotonic()
    for generation, (expires_at, _) in list(_ready.items()):
        if expires_at <= now:
            del _ready[generation]


def used(generation, join_ms):
    _prune()
    entry = _ready.pop(generation, None)
    if entry is None:
        return False
    _, attempt = entry
    with _lock:
        attempt.used = True
        _counts["used"] += 1
        _counts["estimated_saved_ms"] += max(0, attempt.work_ms - join_ms)
        for kind, count in attempt.calls.items():
            _counts["used_" + kind] += count
    return True


def snapshot():
    _prune()
    with _lock:
        result = dict(_counts)
        result["ready_unused"] = len(_ready)
        result["active_batches"] = int(_active)
        for kind in ("provider_http_calls", "ffprobe_invocations"):
            pending = sum(attempt.calls[kind] for _, attempt in _ready.values())
            if _observed and not _observed.used and all(attempt is not _observed for _, attempt in _ready.values()):
                pending += _observed.calls[kind]
            result["pending_" + kind] = pending
            result["unused_" + kind] = _counts[kind] - _counts["used_" + kind] - pending
        for key in ("scheduled", "prepared", "cancelled", "used", "play_during_preparation", "join_fallback",
                    "estimated_saved_ms", "provider_backoff", "batches_throttled", "provider_http_calls",
                    "ffprobe_invocations", "used_provider_http_calls", "used_ffprobe_invocations"):
            result.setdefault(key, 0)
    return result
