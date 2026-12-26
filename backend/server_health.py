"""Host resource readings for the Linux VPS."""

import os
import shutil
import threading
import time
from collections import deque
from math import ceil
from pathlib import Path


_cpu_lock = threading.Lock()
_last_cpu_sample = None
_last_cpu_percent = None
_PROC = Path("/proc")
API_WINDOW_SECONDS = 300
_api_samples = deque(maxlen=50_000)


def _prune_api_samples(now):
    while _api_samples and _api_samples[0][0] <= now - API_WINDOW_SECONDS:
        _api_samples.popleft()


def _record_api_response(start, status):
    now = time.monotonic()
    _prune_api_samples(now)
    _api_samples.append((now, (now - start) * 1000, status))


def api_snapshot():
    _prune_api_samples(time.monotonic())
    count = len(_api_samples)
    latencies = sorted(sample[1] for sample in _api_samples)
    errors = sum(500 <= sample[2] <= 599 for sample in _api_samples)
    return {
        "window_seconds": API_WINDOW_SECONDS,
        "requests": count,
        "p95_ms": round(latencies[ceil(count * 0.95) - 1], 1) if count else None,
        "errors_5xx": errors,
        "error_percent": round(100 * errors / count, 2) if count else None,
        "sample_limit_reached": count == _api_samples.maxlen,
    }


class ApiResponseMetrics:
    """Measure API response headers without buffering bodies or counting audio transfers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or not path.startswith("/api/")
                or path in {"/api/admin/server-health", "/api/healthz"}
                or path.startswith(("/api/stream/", "/api/stream_trailer/"))):
            return await self.app(scope, receive, send)

        start = time.monotonic()
        recorded = False

        async def record_headers(message):
            nonlocal recorded
            if message["type"] == "http.response.start":
                _record_api_response(start, message["status"])
                recorded = True
            await send(message)

        try:
            await self.app(scope, receive, record_headers)
        except Exception:
            if not recorded:
                _record_api_response(start, 500)
            raise


def _read_cpu(proc):
    global _last_cpu_sample, _last_cpu_percent
    with _cpu_lock:
        try:
            with (proc / "stat").open(encoding="utf-8") as file:
                counters = [int(value) for value in file.readline().split()[1:9]]
            if len(counters) < 5:
                return None
        except (OSError, ValueError):
            return None
        current = (time.monotonic(), sum(counters), counters[3] + counters[4], counters[4])
        previous = _last_cpu_sample
        if previous is not None and current[0] - previous[0] < 1:
            return _last_cpu_percent
        _last_cpu_sample = current
        _last_cpu_percent = None
        if previous is not None and current[0] - previous[0] <= 30:
            total = current[1] - previous[1]
            idle = current[2] - previous[2]
            io_wait = current[3] - previous[3]
            if 0 <= io_wait <= idle <= total and total:
                _last_cpu_percent = {
                    "used_percent": round(100 * (total - idle) / total, 1),
                    "io_wait_percent": round(100 * io_wait / total, 1),
                }
        return _last_cpu_percent


def _read_memory(proc):
    try:
        fields = {}
        for line in (proc / "meminfo").read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition(":")
            if name in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                fields[name] = int(value.split()[0]) * 1024
        memory = _capacity(fields["MemTotal"], fields["MemAvailable"])
        swap = _capacity(fields["SwapTotal"], fields["SwapFree"])
        return memory, swap
    except (OSError, ValueError, KeyError, IndexError):
        return None, None


def _capacity(total, available, used=None):
    used = total - available if used is None else used
    return {
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": available,
        "used_percent": round(100 * used / total, 1) if total else 0,
    }


def snapshot(storage_path, *, proc=_PROC):
    cpu = _read_cpu(proc)
    if cpu is None:
        cpu = {"used_percent": None, "io_wait_percent": None}
    memory, swap = _read_memory(proc)
    try:
        total, used, free = shutil.disk_usage(storage_path)
        disk = _capacity(total, free, used)
    except OSError:
        disk = None
    try:
        load_average = [round(value, 2) for value in os.getloadavg()]
    except (AttributeError, OSError):
        load_average = None
    return {
        "sampled_at": int(time.time()),
        "cpu": {**cpu, "cores": os.cpu_count()},
        "memory": memory,
        "swap": swap,
        "disk": disk,
        "load_average": load_average,
    }
