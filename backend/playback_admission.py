"""Cooperative background admission and short cross-process foreground leases."""
import os
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, time

PRIORITIES = ("play", "recovery", "next", "wave_start", "visible", "wave", "page", "parser")
LEASE_SECONDS = 60
_active = 0
_denials = Counter()
_provider_until = {}
_pressure_until = 0


def _directory():
    value = os.getenv("BETA_PLAYBACK_ADMISSION_DIR")
    return Path(value) if value else None


@contextmanager
def foreground():
    global _active
    directory = _directory()
    marker = directory / f"play-{os.getpid()}" if directory else None
    _active += 1
    try:
        if marker:
            try:
                marker.touch()
            except OSError:
                _denials["signal_io"] += 1
        yield
    finally:
        _active -= 1
        if marker and not _active:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                _denials["signal_io"] += 1


def observe_provider_pressure(provider, *, seconds=15):
    if provider in ("soundcloud", "hitmo", "yandex"):
        _provider_until[provider] = max(_provider_until.get(provider, 0), monotonic() + seconds)


def observe_latency(milliseconds):
    global _pressure_until
    if milliseconds >= 5000:
        _pressure_until = monotonic() + 10


def _shared_busy():
    directory = _directory()
    if directory is None:
        return False
    try:
        for marker in directory.iterdir():
            if marker.name.startswith("play-"):
                try:
                    if time() - marker.stat().st_mtime < LEASE_SECONDS:
                        return True
                except FileNotFoundError:
                    continue
        return False
    except OSError:
        return True


def _low_memory():
    try:
        with open("/proc/meminfo", encoding="ascii") as info:
            for line in info:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) < 128 * 1024
    except OSError:
        pass
    return False


def allow_background(*, kind, provider=None):
    if kind not in PRIORITIES[2:]:
        raise ValueError("Invalid background kind")
    now = monotonic()
    reason = None
    if os.getenv("BETA_PLAYBACK_BACKGROUND", "1") != "1":
        reason = "disabled"
    elif _active or kind == "parser" and _shared_busy():
        reason = "foreground"
    elif _provider_until.get(provider, 0) > now:
        reason = "provider_cooldown"
    elif kind in PRIORITIES[4:] and now < _pressure_until:
        reason = "latency"
    elif kind in PRIORITIES[4:] and (
        (hasattr(os, "getloadavg") and os.getloadavg()[0] >= (os.cpu_count() or 1))
        or _low_memory()
    ):
        reason = "host_pressure"
    if reason:
        _denials[reason] += 1
    return reason is None


def snapshot():
    return {
        "foreground": _active,
        "parser_signal_configured": _directory() is not None,
        "parser_deferred": _shared_busy(),
        "denials": dict(_denials),
    }
