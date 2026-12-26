"""Bounded MP3 cache populated exclusively from operator-authorized masters."""

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
from collections import Counter, OrderedDict
from contextlib import closing, suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import monotonic, time

from starlette.responses import Response, StreamingResponse
from mutagen.mp3 import MP3
from mutagen import MutagenError

HEX = re.compile(r"[0-9a-f]{64}")
CHUNK = 64 * 1024
MAX_FILE = 32 * 1024 * 1024
MAX_AGE = 7 * 86400
MAX_ENTRIES = 4096
HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


@dataclass(frozen=True)
class Master:
    digest: str
    size: int
    expires: int
    seconds: float


def fingerprint(stat):
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class AudioCache:
    def __init__(self, root, masters, limit, reserve):
        self.root, self.masters = Path(root), Path(masters)
        self.limit, self.reserve = limit, reserve
        self.counts = Counter()
        self.lock = Lock()
        self.popular = OrderedDict()
        self.corrupt = OrderedDict()
        self.verified = OrderedDict()
        self.filling = None
        self.next_fill_at = 0

    def count(self, name, value=1):
        with self.lock:
            self.counts[name] += value

    def master(self, revision):
        if not HEX.fullmatch(revision):
            return None
        try:
            with (self.masters / (revision + ".json")).open("rb") as manifest:
                data = json.loads(manifest.read(4096))
            entry = Master(data["sha256"], int(data["bytes"]), int(data["expires"]), float(data["seconds"]))
            if (data["format"] == "mp3" and HEX.fullmatch(entry.digest)
                    and 0 < entry.size <= min(MAX_FILE, self.limit) and entry.expires > time()
                    and math.isfinite(entry.seconds) and entry.seconds > 0):
                return entry
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass
        return None

    def path(self, revision, master):
        return self.root / f"{revision}-{master.digest}.mp3"

    def ready(self, revision, master):
        path = self.path(revision, master)
        try:
            with path.open("rb") as audio:
                state = os.fstat(audio.fileno())
                stamp = fingerprint(state)
                if state.st_size == master.size:
                    with self.lock:
                        approved = self.verified.get(path) == stamp
                    if approved or hashlib.file_digest(audio, "sha256").hexdigest() == master.digest:
                        with self.lock:
                            self.verified[path] = stamp
                            self.verified.move_to_end(path)
                            if len(self.verified) > 512:
                                self.verified.popitem(last=False)
                        return path, stamp
            with self.lock:
                self.counts["corrupt"] += 1
                self.corrupt[path] = fingerprint(path.stat())
                self.corrupt.move_to_end(path)
                if len(self.corrupt) > 1024:
                    self.corrupt.popitem(last=False)
        except OSError:
            pass
        return None

    def lookup(self, revision, duration):
        master = self.master(revision)
        if master and duration and abs(master.seconds - duration) <= 2 and self.ready(revision, master):
            return master
        return None

    def entries(self):
        for path in self.root.glob("*.mp3"):
            revision, _, digest = path.stem.partition("-")
            if not HEX.fullmatch(revision) or not HEX.fullmatch(digest):
                continue
            with suppress(FileNotFoundError):
                yield path, path.stat(), revision, digest

    def prune(self, incoming=0):
        for path in self.root.glob("*.part"):
            revision, _, digest = path.stem.partition("-")
            if HEX.fullmatch(revision) and HEX.fullmatch(digest):
                path.unlink(missing_ok=True)
        with self.lock:
            recent = {key: count for key, (last, count) in self.popular.items()
                      if monotonic() - last <= 3600}
            corrupt = dict(self.corrupt)
        entries = []
        deadline = time() - MAX_AGE
        for path, state, revision, digest in self.entries():
            master = self.master(revision)
            stale = (master is None or master.digest != digest or master.size != state.st_size
                     or corrupt.get(path) == fingerprint(state) or state.st_mtime < deadline)
            entries.append((not stale, recent.get(revision, 0), state.st_mtime, path, state.st_size))
        total = sum(size for _, _, _, _, size in entries)
        count = len(entries) + bool(incoming)
        free = shutil.disk_usage(self.root).free
        for active, _, _, path, size in sorted(entries):
            if not active or count > MAX_ENTRIES or total + incoming > self.limit or free - incoming < self.reserve:
                try:
                    path.unlink()
                except OSError:
                    continue
                total -= size
                count -= 1
                free = shutil.disk_usage(self.root).free
                self.count("evictions")
        return count <= MAX_ENTRIES and total + incoming <= self.limit and free - incoming >= self.reserve

    def maintain(self, revision=None, busy=None):
        # A separate metadata lock coordinates workers and survives abrupt process exit.
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.root / ".writer.sqlite3", timeout=0)) as writer:
                writer.execute("BEGIN EXCLUSIVE")
                if revision is None:
                    self.prune()
                else:
                    self.fill(revision, busy)
        except (OSError, sqlite3.Error):
            self.count("maintenance_errors")

    def fill(self, revision, busy=None):
        master = self.master(revision)
        if not master or self.ready(revision, master) or busy and busy():
            return
        if not self.prune(master.size):
            self.count("capacity_skips")
            return
        target = self.path(revision, master)
        temporary = target.with_suffix(".part")
        digest = hashlib.sha256()
        try:
            with (self.masters / (master.digest + ".mp3")).open("rb") as source, temporary.open("xb") as dest:
                remaining = master.size
                while remaining:
                    if busy and busy():
                        self.count("yielded_to_play")
                        return
                    chunk = source.read(min(remaining, CHUNK))
                    if not chunk:
                        break
                    digest.update(chunk)
                    dest.write(chunk)
                    self.count("master_bytes", len(chunk))
                    remaining -= len(chunk)
                if remaining or source.read(1) or digest.hexdigest() != master.digest:
                    self.count("invalid_masters")
                    return
            if self.master(revision) != master:
                return
            try:
                if abs(MP3(temporary).info.length - master.seconds) > 0.5:
                    raise ValueError("Unexpected MP3 duration")
            except (MutagenError, ValueError):
                self.count("invalid_masters")
                return
            os.replace(temporary, target)
            self.count("fills")
        finally:
            temporary.unlink(missing_ok=True)

    def listened(self, revision, busy):
        now = monotonic()
        with self.lock:
            last, count = self.popular.pop(revision, (0, 0))
            count = min(count + 1, 1000) if now - last <= 3600 else 1
            self.popular[revision] = now, count
            if len(self.popular) > 1024:
                self.popular.popitem(last=False)
        if count >= 2 and now >= self.next_fill_at and (self.filling is None or self.filling.done()):
            self.next_fill_at = now + 5
            self.filling = asyncio.create_task(asyncio.to_thread(self.maintain, revision, busy))

    async def maintenance_loop(self):
        while True:
            await asyncio.to_thread(self.maintain)
            await asyncio.sleep(60)

    def snapshot(self):
        try:
            files = list(self.entries())
            disk = self.root
            while not disk.exists() and disk != disk.parent:
                disk = disk.parent
            free = shutil.disk_usage(disk).free
        except OSError:
            return {"enabled": True, "storage_unavailable": True}
        with self.lock:
            return {**self.counts, "enabled": True, "entries": len(files), "limit_bytes": self.limit,
                    "bytes": sum(state.st_size for _, state, _, _ in files),
                    "free_bytes": free, "reserve_bytes": self.reserve}


@lru_cache(maxsize=1)
def configured():
    root = os.getenv("BETA_AUDIO_CACHE_DIR")
    masters = os.getenv("BETA_AUDIO_MASTERS_DIR")
    if os.getenv("BETA_AUDIO_CACHE") == "1" and root and masters:
        try:
            root, masters = Path(root).resolve(), Path(masters).resolve()
            if root == masters or root in masters.parents or masters in root.parents:
                return None
            limit = int(os.getenv("BETA_AUDIO_CACHE_BYTES", str(3 * 1024**3)))
            reserve = int(os.getenv("BETA_AUDIO_CACHE_RESERVE", str(5 * 1024**3)))
            if limit > 0 and reserve > 0:
                return AudioCache(root, masters, limit, reserve)
        except (ValueError, OSError):
            pass
    return None


def byte_range(value, size):
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if not match or not any(match.groups()):
        return None
    start, end = match.groups()
    if not start:
        return (max(0, size - int(end)), size - 1) if int(end) else None
    first = int(start)
    last = min(size - 1, int(end)) if end else size - 1
    return (first, last) if first <= last else None


class AudioResponse(Response):
    """Pin one immutable file for the entire response, including concurrent eviction."""

    def __init__(self, cache, entry, master, started):
        super().__init__()
        self.cache, self.entry, self.master, self.started = cache, entry, master, started

    async def __call__(self, scope, receive, send):
        if self.master.expires <= time():
            await Response(status_code=404, headers=HEADERS)(scope, receive, send)
            return
        path, expected = self.entry
        try:
            file = path.open("rb")
        except OSError:
            await Response(status_code=404, headers=HEADERS)(scope, receive, send)
            return
        with file:
            if fingerprint(os.fstat(file.fileno())) != expected:
                await Response(status_code=404, headers=HEADERS)(scope, receive, send)
                return
            size = self.master.size
            etag = f'"{self.master.digest}"'
            headers = {**HEADERS, "Accept-Ranges": "bytes", "ETag": etag}
            request = dict(scope["headers"])
            value = request.get(b"range")
            bounds = (0, size - 1)
            status = 200
            if value and scope["method"] == "GET" and request.get(b"if-range", etag.encode()) == etag.encode():
                bounds = byte_range(value.decode("latin-1"), size)
                if bounds is None:
                    headers["Content-Range"] = f"bytes */{size}"
                    await Response(status_code=416, headers=headers)(scope, receive, send)
                    return
                status = 206
                headers["Content-Range"] = f"bytes {bounds[0]}-{bounds[1]}/{size}"
            length = bounds[1] - bounds[0] + 1
            headers["Content-Length"] = str(length)
            if scope["method"] == "HEAD":
                await Response(headers=headers, media_type="audio/mpeg")(scope, receive, send)
                return
            file.seek(bounds[0])
            sent = 0

            def chunks():
                remaining = length
                while remaining:
                    chunk = file.read(min(remaining, CHUNK))
                    if not chunk:
                        raise OSError("Cached audio truncated during delivery")
                    remaining -= len(chunk)
                    yield chunk

            async def measured_send(message):
                nonlocal sent
                await send(message)
                if payload := message.get("body"):
                    if not sent:
                        self.cache.count("first_body_samples")
                        self.cache.count("first_body_total_us", int((monotonic() - self.started) * 1_000_000))
                    sent += len(payload)
                    self.cache.count("served_bytes", len(payload))

            try:
                await StreamingResponse(chunks(), status_code=status, headers=headers,
                                        media_type="audio/mpeg")(scope, receive, measured_send)
            finally:
                if sent != length:
                    self.cache.count("incomplete_responses")
