"""Tide demand and explicit licensed localization. No remote audio fetches here."""
from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime, time as wall_time, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TOKEN = re.compile(r"[0-9a-f]{32}\Z")
REV = re.compile(r"[0-9a-f]{64}\Z")
LIMIT = 100
ALBUM_LIMIT = 500
GIB = 1024 ** 3
LEASE = 150
TERMINAL = ("done", "skipped", "failed", "cancelled")
SCHEMA = """
CREATE TABLE IF NOT EXISTS demand_recordings (
    key TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL, version TEXT,
    album_key TEXT, album TEXT, cover TEXT, local_id INTEGER, duration REAL, revision TEXT
);
CREATE TABLE IF NOT EXISTS demand_events (
    user_id INTEGER NOT NULL, token TEXT NOT NULL, kind TEXT NOT NULL,
    ts INTEGER NOT NULL, recording TEXT, query TEXT,
    PRIMARY KEY (user_id, token, kind)
);
CREATE INDEX IF NOT EXISTS demand_events_time ON demand_events(ts);
CREATE TABLE IF NOT EXISTS demand_play_local (
    user_id INTEGER NOT NULL, token TEXT NOT NULL, ts INTEGER NOT NULL,
    local_at_play INTEGER NOT NULL CHECK(local_at_play IN (0,1)),
    PRIMARY KEY (user_id, token)
);
CREATE INDEX IF NOT EXISTS demand_play_local_time ON demand_play_local(ts);
CREATE TABLE IF NOT EXISTS demand_state (key TEXT PRIMARY KEY, value INTEGER);
CREATE TABLE IF NOT EXISTS demand_jobs (
    id TEXT PRIMARY KEY, nonce TEXT UNIQUE NOT NULL, ts INTEGER NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS demand_items (
    job TEXT NOT NULL, row_key TEXT NOT NULL, position INTEGER NOT NULL, revision TEXT,
    state TEXT NOT NULL, reason TEXT, estimated INTEGER NOT NULL DEFAULT 0,
    used INTEGER NOT NULL DEFAULT 0, owner TEXT, lease_until INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(job,row_key)
);
CREATE INDEX IF NOT EXISTS demand_items_state ON demand_items(state, lease_until);
"""

def clock():
    name = os.environ.get("TIDE_STATS_TIMEZONE", "Europe/Moscow")
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        return timezone(timedelta(hours=3)), "Europe/Moscow (UTC+3)"

def period_bounds(period, now=None):
    zone, label = clock()
    current = datetime.fromtimestamp(time.time() if now is None else now, zone)
    date = current.date()
    if period not in {"today", "yesterday", "7", "30"}:
        raise ValueError("period")
    start = date - timedelta(days={"today": 0, "yesterday": 1, "7": 6, "30": 29}[period])
    stop = date if period == "yesterday" else date + timedelta(days=1)
    return int(datetime.combine(start, wall_time(), zone).timestamp()), int(datetime.combine(stop, wall_time(), zone).timestamp()), label

def safe_query(query):
    if not isinstance(query, str):
        return None
    query = " ".join(query.split())
    if not re.fullmatch(r"[\w .,'’&+()!?-]{1,80}", query, re.UNICODE) or re.search(r"\d{7}", query):
        return None
    return query.casefold()

def _short(v, n=180):
    return " ".join(v.split())[:n] if isinstance(v, str) else None

class Store:
    def __init__(self, path):
        self.path = Path(path)
        fd=os.open(self.path,os.O_CREAT | os.O_WRONLY,0o600)
        os.close(fd)
        # One-time DDL; BEGIN IMMEDIATE below serializes state transitions across workers.
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            # The six-column demand_events schema remains compatible with
            # 111's positional INSERT during a code-only rollback.

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def event(self, user_id, token, kind, recording=None, query=None, now=None, *, local_at_play=None):
        if not TOKEN.fullmatch(token) or kind not in {"search", "search_match", "search_click", "play", "failure"}:
            return False
        key = recording and recording["key"]
        if kind in {"search_match", "search_click", "play", "failure"} and not key:
            return False
        stamp = int(time.time() if now is None else now)
        with self.connect(True) as db:
            if key:
                db.execute("""
                    INSERT INTO demand_recordings VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET
                    album_key=coalesce(demand_recordings.album_key,excluded.album_key),
                    title=coalesce(nullif(excluded.title,''),demand_recordings.title),
                    artist=coalesce(nullif(excluded.artist,''),demand_recordings.artist),
                    version=coalesce(excluded.version,demand_recordings.version),
                    album=coalesce(demand_recordings.album,excluded.album),
                    cover=coalesce(excluded.cover,demand_recordings.cover),
                    local_id=coalesce(excluded.local_id,demand_recordings.local_id),
                    duration=coalesce(excluded.duration,demand_recordings.duration),
                    revision=coalesce(excluded.revision,demand_recordings.revision)
                """, (key, _short(recording.get("title")) or "", _short(recording.get("artist")) or "",
                      _short(recording.get("version")), recording.get("album_key"),
                      _short(recording.get("album")), recording.get("cover"),
                      recording.get("local_id"), recording.get("duration"), recording.get("revision")))
            before = db.total_changes
            db.execute("INSERT OR IGNORE INTO demand_events VALUES (?,?,?,?,?,?)",
                       (user_id, token, kind, stamp, key, safe_query(query) if kind == "search" else None))
            created = db.total_changes > before
            if created and kind == "play" and isinstance(local_at_play,bool):
                db.execute("INSERT OR IGNORE INTO demand_play_local VALUES (?,?,?,?)",
                           (user_id, token, stamp, int(local_at_play)))
            db.execute("INSERT OR IGNORE INTO demand_state VALUES ('first_seen',?)", (stamp,))
            return created

    @staticmethod
    def _ranking_metric(sort):
        sorts = {"plays": "plays DESC, searches DESC, listeners DESC",
                 "searches": "searches DESC, plays DESC, listeners DESC",
                 "listeners": "listeners DESC, plays DESC, searches DESC"}
        if sort not in sorts:
            raise ValueError("sort")
        metric = """
            COUNT(DISTINCT CASE WHEN kind IN ('search_match','search_click') THEN e.user_id || ':' || e.token END) AS searches,
            COUNT(DISTINCT CASE WHEN kind='play' THEN e.user_id || ':' || e.token END) AS plays,
            COUNT(DISTINCT CASE WHEN kind='play' THEN e.user_id END) AS listeners,
            COUNT(DISTINCT CASE WHEN kind='failure' THEN e.user_id || ':' || e.token END) AS errors,
            COUNT(DISTINCT CASE WHEN kind='search_click' THEN e.user_id || ':' || e.token END) AS clicks
        """
        return sorts[sort], metric

    def rank_page(self, period="today", sort="plays", *, offset=0, now=None):
        start, stop, _ = period_bounds(period, now)
        sort_sql, metric = self._ranking_metric(sort)
        with self.connect() as db:
            return [dict(row) for row in self._rank_page(db, start, stop, sort_sql, metric, offset)]

    @staticmethod
    def _rank_page(db, start, stop, sort_sql, metric, offset=0):
        return db.execute(f"""SELECT r.*, {metric} FROM demand_recordings r
            JOIN demand_events e ON e.recording=r.key AND e.ts>=? AND e.ts<?
            WHERE e.kind!='search_match' OR NOT EXISTS (
                 SELECT 1 FROM demand_events c WHERE c.user_id=e.user_id AND c.token=e.token AND c.kind='search_click')
            GROUP BY r.key ORDER BY {sort_sql},r.key LIMIT ? OFFSET ?""",
            (start, stop, LIMIT, offset)).fetchall()

    def recent_job_states(self, keys):
        if not keys:
            return {}
        markers = ','.join('?' for _ in keys)
        with self.connect() as db:
            items = db.execute(f"""SELECT i.row_key,i.state FROM demand_items i
                JOIN demand_jobs j ON j.id=i.job WHERE i.row_key IN ({markers})
                ORDER BY j.ts DESC,i.rowid DESC LIMIT 2000""", keys)
            latest = {}
            for row in items:
                latest.setdefault(row["row_key"], row["state"])
            return latest

    def report(self, period="today", sort="plays", now=None):
        start, stop, zone = period_bounds(period, now)
        sort_sql, metric = self._ranking_metric(sort)
        today_start, today_stop, _ = period_bounds("today", now)
        with self.connect() as db:
            tracks = self._rank_page(db, start, stop, sort_sql, metric)
            local_counts = db.execute("""SELECT COALESCE(SUM(local_at_play=1),0),
                COALESCE(SUM(local_at_play=0),0), COALESCE(SUM(local_at_play IS NULL),0)
                FROM demand_events e LEFT JOIN demand_play_local l
                  ON l.user_id=e.user_id AND l.token=e.token AND l.ts=e.ts
                WHERE e.kind='play' AND e.ts>=? AND e.ts<?""",
                (today_start,today_stop)).fetchone()
            albums = db.execute(f"""SELECT album_key,MAX(album) AS album, MAX(cover) AS cover,
                COUNT(DISTINCT r.key) AS tracks, {metric} FROM demand_recordings r
                JOIN demand_events e ON e.recording=r.key AND e.ts>=? AND e.ts<?
                WHERE album_key IS NOT NULL AND (e.kind!='search_match' OR NOT EXISTS (
                     SELECT 1 FROM demand_events c WHERE c.user_id=e.user_id AND c.token=e.token AND c.kind='search_click'))
                GROUP BY album_key
                ORDER BY {sort_sql},album_key LIMIT ?""", (start, stop, LIMIT)).fetchall()
            counts = db.execute("""SELECT COUNT(*),COUNT(query) FROM demand_events
                WHERE kind='search' AND ts>=? AND ts<?""", (start, stop)).fetchone()
            missed = db.execute("""SELECT query,COUNT(*) AS count FROM demand_events
                WHERE kind='search' AND query IS NOT NULL AND ts>=? AND ts<?
                GROUP BY query ORDER BY count DESC,query LIMIT 20""", (start, stop)).fetchall()
            actual = db.execute("""SELECT COUNT(DISTINCT recording) FROM demand_events
                WHERE ts>=? AND ts<? AND recording IS NOT NULL""", (start, stop)).fetchone()[0]
            first = db.execute("SELECT value FROM demand_state WHERE key='first_seen'").fetchone()
            items = db.execute("""SELECT i.row_key,i.state FROM demand_items i
                JOIN demand_jobs j ON j.id=i.job ORDER BY j.ts DESC,i.rowid DESC LIMIT 2000""").fetchall()
        latest = {}
        for row in items:
            latest.setdefault(row["row_key"], row["state"])
        return dict(tracks=[{**dict(t), "rank": i, "job_state": latest.get(t["key"])} for i,t in enumerate(tracks, 1)],
                    albums=[{**dict(a), "rank": i} for i,a in enumerate(albums, 1)],
                    total_tracks=actual, search_sessions=counts[0], no_matches_count=counts[1],
                    no_matches=list(map(dict, missed)), first_seen=first[0] if first else None,
                    today_downloaded_plays=local_counts[0], today_not_downloaded_plays=local_counts[1],
                    today_unknown_plays=local_counts[2],
                    zone=zone, updated_at=int(time.time() if now is None else now))

    def recording(self, key):
        with self.connect() as db:
            row = db.execute("SELECT * FROM demand_recordings WHERE key=?", (key,)).fetchone()
            return dict(row) if row else None

    def album_recordings(self, key):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM demand_recordings WHERE album_key=? ORDER BY key LIMIT ?",
                              (key, ALBUM_LIMIT + 1)).fetchall()
        if len(rows) > ALBUM_LIMIT:
            raise ValueError("album_too_large")
        return list(map(dict, rows))

    def enqueue(self, nonce, items, *, now=None):
        if not TOKEN.fullmatch(nonce) or not items or len(items) > ALBUM_LIMIT:
            raise ValueError("invalid_job")
        now = int(time.time() if now is None else now)
        with self.connect(True) as db:
            old = db.execute("SELECT id FROM demand_jobs WHERE nonce=?", (nonce,)).fetchone()
            if old:
                return old[0]
            active = db.execute("SELECT 1 FROM demand_items WHERE state IN ('queued','running') LIMIT 1").fetchone()
            if active:
                raise RuntimeError("active_job")
            job = uuid.uuid4().hex
            db.execute("INSERT INTO demand_jobs VALUES (?,?,?,0)", (job,nonce,now))
            db.executemany("""INSERT INTO demand_items(job,row_key,position,revision,state,reason,estimated)
                VALUES (?,?,?,?,?,?,?)""",
                           [(job,i["key"],j,i.get("revision"),"skipped" if i.get("reason") else "queued",
                             i.get("reason"),i.get("bytes",0)) for j,i in enumerate(items)])
            return job

    def job(self, job=None):
        with self.connect() as db:
            found = db.execute("SELECT * FROM demand_jobs WHERE id=?", (job,)).fetchone() if job else db.execute(
                "SELECT * FROM demand_jobs ORDER BY ts DESC,rowid DESC LIMIT 1").fetchone()
            if not found:
                return None
            rows = db.execute("""SELECT i.row_key,i.state,i.reason,i.estimated,i.used,r.title,r.artist
                                 FROM demand_items i JOIN demand_recordings r ON r.key=i.row_key
                                 WHERE i.job=? ORDER BY i.position""", (found["id"],)).fetchall()
            return {k: found[k] for k in ("id","ts","cancelled")} | {
                "items": list(map(dict,rows)),
                "counts": {s: sum(r["state"] == s for r in rows) for s in (*TERMINAL,"running","queued")},
                "used": sum(r["used"] for r in rows), "estimated": sum(r["estimated"] for r in rows),
            }

    def claim(self, now=None):
        now = int(time.time() if now is None else now)
        with self.connect(True) as db:
            db.execute("""UPDATE demand_items SET state=CASE
                            WHEN EXISTS(SELECT 1 FROM demand_jobs j WHERE j.id=job AND cancelled=1)
                            THEN 'cancelled' ELSE 'queued' END, owner=NULL, lease_until=0
                          WHERE state='running' AND lease_until<=?""", (now,))
            if db.execute("SELECT 1 FROM demand_items WHERE state='running' LIMIT 1").fetchone():
                return None
            row = db.execute("""SELECT i.*,r.duration FROM demand_items i JOIN demand_jobs j ON j.id=i.job
                                JOIN demand_recordings r ON r.key=i.row_key
                                WHERE i.state='queued' AND j.cancelled=0 ORDER BY j.ts,i.position LIMIT 1""").fetchone()
            if not row:
                return None
            owner = uuid.uuid4().hex
            db.execute("""UPDATE demand_items SET state='running',owner=?,lease_until=?
                          WHERE job=? AND row_key=?""", (owner, now+LEASE,row["job"],row["row_key"]))
            return dict(row) | {"owner": owner}

    def abandoned(self, item):
        with self.connect() as db:
            row = db.execute("""SELECT j.cancelled,i.owner,i.lease_until FROM demand_items i JOIN demand_jobs j
                                ON j.id=i.job WHERE i.job=? AND i.row_key=?""", (item["job"],item["row_key"])).fetchone()
            return not row or bool(row["cancelled"]) or row["owner"] != item["owner"] or row["lease_until"] <= time.time()

    def cancel(self, job):
        with self.connect(True) as db:
            found = db.execute("UPDATE demand_jobs SET cancelled=1 WHERE id=?", (job,)).rowcount
            db.execute("UPDATE demand_items SET state='cancelled' WHERE job=? AND state='queued'", (job,))
            return bool(found)

    def settle(self, item, state, reason=None, used=0, publish=None):
        assert state in TERMINAL or state == "queued"
        with self.connect(True) as db:
            row = db.execute("""SELECT i.owner, j.cancelled, i.lease_until FROM demand_items i
                                JOIN demand_jobs j ON j.id=i.job WHERE i.job=? AND i.row_key=?""",
                             (item["job"],item["row_key"])).fetchone()
            if not row or row["owner"] != item["owner"] or row["lease_until"] <= time.time():
                return False
            if row["cancelled"]:
                state, reason, used, publish = "cancelled", None, 0, None
            if publish:
                publish()
            db.execute("""UPDATE demand_items SET state=?,reason=?,used=?,owner=NULL,lease_until=0
                          WHERE job=? AND row_key=?""", (state,reason,used,item["job"],item["row_key"]))
            return True

    def prune(self, now=None):
        now = int(time.time() if now is None else now)
        with self.connect(True) as db:
            db.execute("DELETE FROM demand_events WHERE ts<?", (now - 45*86400,))
            db.execute("DELETE FROM demand_play_local WHERE ts<?", (now - 45*86400,))
            db.execute("""DELETE FROM demand_items WHERE job IN (SELECT id FROM demand_jobs WHERE ts<?)
                          AND state NOT IN ('queued','running')""", (now - 45*86400,))
            db.execute("""DELETE FROM demand_jobs WHERE ts<? AND NOT EXISTS
                          (SELECT 1 FROM demand_items WHERE job=id)""", (now - 45*86400,))

PATH = Path(__file__).with_name("tide_demand.sqlite3")
@lru_cache(maxsize=1)
def configured():
    return Store(PATH)

def license_master(cache, revision, duration):
    """The operator authorizes exact bytes; provider accessibility is never authorization."""
    if not cache or not revision or not REV.fullmatch(revision):
        return None
    path = cache.masters / (revision + ".json")
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as file:
            raw = json.loads(file.read(4096))
        if (raw.get("recording_revision") != revision or
                any(raw.get(name) is not True for name in ("storage_allowed", "service_use_allowed",
                                                           "full_recording", "uncensored_verified")) or
                not _short(raw.get("rights_reference"), 120)):
            return None
        master = cache.master(revision)
        if not master or master.digest != raw.get("sha256") or not duration or abs(master.seconds-duration)>2:
            return None
        src = cache.masters / (master.digest + ".mp3")
        if src.is_symlink() or not src.is_file() or src.stat().st_size != master.size:
            return None
        return master
    except (OSError,ValueError,TypeError):
        return None

@lru_cache(maxsize=1)
def durable_cache():
    from backend.audio_cache import AudioCache, configured as prior
    old = prior()
    if not old:
        return None
    root = old.root.with_name(old.root.name + "-licensed")
    if root.is_symlink() or root in old.masters.parents or old.masters in root.parents:
        return None
    return AudioCache(root, old.masters, old.limit, old.reserve)

def readable_local_file(path):
    try:
        file = Path(path)
        # Reject sockets/pipes and empty or unreadable files without consuming audio.
        if not file.is_file():
            return False
        with file.open("rb") as media:
            return bool(media.read(1))
    except OSError:
        return False


def durable_ready(cache, revision, duration):
    permitted = license_master(cache, revision, duration)
    if permitted:
        pair = cache.ready(revision, permitted)
        if pair:
            return permitted,pair
    return None

def capacity(cache, need):
    try:
        location = cache.root if cache.root.is_dir() else cache.root.parent
        existing = sum(stat.st_size for _,stat,*_ in cache.entries()) if cache.root.is_dir() else 0
        return (existing + need <= cache.limit and
                shutil.disk_usage(location).free - need >= cache.reserve)
    except OSError:
        return False

def run_one(store, cache, item, busy=lambda: False):
    rev, duration = item["revision"], item["duration"]
    if busy():
        return store.settle(item,"queued")
    if durable_ready(cache,rev,duration):
        return store.settle(item,"skipped","already_local")
    master = license_master(cache,rev,duration)
    if not master:
        return store.settle(item,"skipped","not_authorized")
    if not capacity(cache,master.size):
        return store.settle(item,"failed","space")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return store.settle(item,"failed","decoder_unavailable")
    part = None
    try:
        cache.root.mkdir(mode=0o700,parents=False,exist_ok=True)
        for old in cache.root.glob(".demand-*.part"):
            if not old.is_symlink() and time.time()-old.stat().st_mtime > LEASE*2:
                old.unlink(missing_ok=True)
        part = cache.root / (".demand-" + item["owner"] + ".part")
        src = cache.masters / (master.digest + ".mp3")
        out = cache.path(rev,master)
        digest = hashlib.sha256()
        total = 0
        with src.open("rb") as source, part.open("xb") as target:
            for chunk in iter(lambda:source.read(64*1024),b""):
                if store.abandoned(item):
                    return store.settle(item,"cancelled")
                if busy():
                    return store.settle(item,"queued")
                if total+len(chunk) > master.size:
                    return store.settle(item,"failed","integrity")
                if shutil.disk_usage(cache.root).free - len(chunk) < cache.reserve:
                    return store.settle(item,"failed","space")
                target.write(chunk)
                digest.update(chunk)
                total += len(chunk)
            target.flush()
            os.fsync(target.fileno())
        if total != master.size or digest.hexdigest() != master.digest:
            return store.settle(item,"failed","integrity")
        from mutagen.mp3 import MP3
        from mutagen import MutagenError
        try:
            if abs(MP3(part).info.length-master.seconds) > 0.5:
                return store.settle(item,"failed","duration")
        except (MutagenError,ValueError):
            return store.settle(item,"failed","decode")
        command = [ffmpeg,"-nostdin","-v","error","-xerror","-threads","1","-i",str(part),"-map","0:a:0","-f","null","-"]
        if os.name == "posix" and (nice := shutil.which("nice")):
            command = [nice,"-n","15",*command]
        child = subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic()+40
            while child.poll() is None:
                if store.abandoned(item):
                    return store.settle(item,"cancelled")
                if busy():
                    return store.settle(item,"queued")
                if time.monotonic() > deadline:
                    return store.settle(item,"failed","decode_timeout")
                time.sleep(.15)
            if child.returncode:
                return store.settle(item,"failed","decode")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        if license_master(cache,rev,duration) != master:
            return store.settle(item,"skipped","not_authorized")
        def publish():
            os.replace(part,out)
            if os.name == "posix":
                fd=os.open(cache.root,os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        return store.settle(item,"done",used=master.size,publish=publish)
    except (OSError,ValueError):
        return store.settle(item,"failed","io")
    finally:
        if part is not None:
            part.unlink(missing_ok=True)
