"""Low-priority verification of permanent playback sources on a catalog copy."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import signal
import sqlite3
from threading import Event
from time import monotonic, time

from requests import RequestException

from backend import database as db, external_catalog as catalog
from backend import external_playback as playback, playback_memory as memory
from backend.artist_catalog_store import CATALOG_DB_PATH
from backend import playback_admission
from backend.playback_duration import recording_duration_ms


@dataclass
class BatchStats:
    counts: Counter = field(default_factory=Counter)
    search_seconds: float = 0
    elapsed_seconds: float = 0


def allow_background():
    load = playback.resolution_load()
    return (not any(load.values()) and not playback.preparation_load()["running"]
            and playback_admission.allow_background(kind="parser"))


async def wait(stop, seconds):
    deadline = monotonic() + seconds
    while not stop.is_set() and monotonic() < deadline:
        await asyncio.sleep(min(0.25, max(0, deadline - monotonic())))


def probe(track, provider, page, direct_only, stop):
    deadline = monotonic() + (playback.YANDEX_BUDGET if provider == "yandex" else 8)
    if provider == "yandex":
        result = playback._yandex_stream(track, deadline, stop=stop)
        if not result:
            return None, False, True
        token = playback._probe.set({"stop": stop, "deadline": deadline})
        checkpoint = playback.diag.selection_checkpoint.set(playback._checkpoint)
        try:
            if not playback._verify_mp3(result["url"], recording_duration_ms(track) / 1000):
                return None, False, False
        finally:
            playback.diag.selection_checkpoint.reset(checkpoint)
            playback._probe.reset(token)
        return dict(provider=provider, source_id=result["memory_source"][1],
                    page_url=result["memory_source"][2], format="mp3",
                    duration=result["memory_duration"], checked_at=int(time())), False, False
    result, review, transient = playback._probe_provider(
        track, provider, page, stop, deadline, prepare=True, direct_only=direct_only,
    )
    if not result:
        return None, review, transient
    source_id, permanent_page, _, _, *hls = result
    return dict(provider=provider, source_id=source_id, page_url=permanent_page,
                format="hls" if hls else "mp3", duration=track["duration"],
                checked_at=int(time())), False, False


async def verify(track, existing, stop, allow, *, reserve, interval, stats):
    previous = await playback.saved(playback.recording_key(track))
    pinned = playback._moderator_choice(previous)
    if pinned and not playback._source_matches_recording(track, previous):
        return "ambiguous"
    providers = [*playback.PROVIDERS]
    if playback._playable_yandex_id(track) and playback._yandex_token():
        providers.append("yandex")
    if pinned:
        providers = [previous["provider"]]
    else:
        providers.sort(key=lambda provider: provider != "soundcloud")
    found, review, failed = None, False, False
    for provider in providers:
        if stop.is_set():
            break
        while not stop.is_set() and not allow():
            await wait(stop, interval)
        if stop.is_set():
            break
        row = next((row for row in existing if row["provider"] == provider), None)
        page = previous["page_url"] if pinned else row["page_url"] if row else None
        if not page:
            page = playback._catalog_page(track, provider)
        pages = [page, None] if page and not pinned and provider != "yandex" else [page]
        for selected_page in pages:
            while not stop.is_set() and not allow():
                await wait(stop, interval)
            if stop.is_set():
                return "interrupted"
            started = monotonic()
            stats.counts["provider_attempts"] += 1
            try:
                source, ambiguous, transient = await asyncio.to_thread(
                    probe, track, provider, selected_page, bool(pinned), stop,
                )
            except (OSError, RuntimeError, ValueError, RequestException):
                source, ambiguous, transient = None, False, True
            finally:
                stats.search_seconds += monotonic() - started
            review |= ambiguous
            failed |= transient
            if source or transient or selected_page is None:
                break
            await wait(stop, interval)
        if stop.is_set():
            break
        if source:
            written = await memory.remember_verified(track, source)
            if written:
                stats.counts["verified_" + provider] += 1
                found = found or provider
                if not reserve or pinned:
                    break
            else:
                review = True
        cooldown = playback.soundcloud_cooldown_remaining() if provider == "soundcloud" else 0
        await wait(stop, max(interval * (2 if transient else 1), cooldown))
    return ("interrupted" if stop.is_set() else found or
            ("ambiguous" if review else "error" if failed else "not_found"))


async def run_batch(recordings, *, limit, stop, dry_run=True, state=None, retry_failed=False,
                    stale_days=None, reserve=False, interval=3, allow=allow_background):
    """Analyze normalized records. Checkpoint completed outcomes by exact identity and revision."""
    started = monotonic()
    stats = BatchStats()
    interval = max(1, interval)
    if limit < 1:
        raise ValueError("limit must be positive")
    if stale_days is not None and stale_days < 0:
        raise ValueError("stale_days must be non-negative")
    if not dry_run and not memory.enabled():
        raise ValueError("BETA_PLAYBACK_MEMORY must be enabled")
    unique = {}
    for track in recordings:
        if stop.is_set():
            break
        if (track.get("provider") not in {"yandex", "soundcloud", "hitmo"}
                or not all(isinstance(track.get(field), str) and track[field].strip()
                           for field in ("artist", "title"))
                or not isinstance(track.get("duration"), int) or track["duration"] <= 0
                or track.get("is_trailer")):
            stats.counts["invalid"] += 1
            continue
        track = {"url": None, "cover_url": None, **track}
        key = memory.identity(track)
        if not key:
            stats.counts["invalid"] += 1
        elif key in unique:
            stats.counts["duplicate"] += 1
            if Path(track.get("file_path") or ".").is_file():
                unique[key] = track
        else:
            unique[key] = track
    known = {}
    keys = list(unique)
    for offset in range(0, len(keys), 250):
        if stop.is_set():
            break
        known.update(await memory.known_many(keys[offset:offset + 250]))
    token = playback.client_native_hls.set(True)
    try:
        for key, track in unique.items():
            if stop.is_set() or stats.counts["processed"] >= limit:
                break
            existing = known.get(key, [])
            cutoff = time() - stale_days * 86400 if stale_days is not None else None
            previous = state.execute("SELECT outcome, checked_at FROM parser_state WHERE id=? AND revision=?",
                                     key).fetchone() if state else None
            if previous and not (retry_failed and previous[0] in {"error", "not_found", "ambiguous"}
                                 or cutoff is not None and previous[1] < cutoff):
                stats.counts["checkpointed"] += 1
                continue
            if Path(track.get("file_path") or ".").is_file():
                status = "local"
            elif existing and not (retry_failed and previous and previous[0] in
                                   {"error", "not_found", "ambiguous"}) and (
                                       cutoff is None or any(row["checked_at"] >= cutoff for row in existing)):
                status = "known"
            elif dry_run:
                status = "would_probe"
            else:
                while not stop.is_set() and not allow():
                    await wait(stop, interval)
                if stop.is_set():
                    break
                status = await verify(track, existing, stop, allow, reserve=reserve,
                                      interval=interval, stats=stats)
                if status == "interrupted":
                    break
            stats.counts[status] += 1
            stats.counts["processed"] += 1
            if state and not dry_run:
                state.execute("INSERT OR REPLACE INTO parser_state VALUES (?, ?, ?, ?)",
                              (*key, status, int(time())))
                state.commit()
            if not dry_run and status not in {"known", "local"}:
                await wait(stop, interval * (2 if status == "error" else 1))
    finally:
        playback.client_native_hls.reset(token)
    stats.counts["stopped"] = int(stop.is_set())
    stats.elapsed_seconds = monotonic() - started
    return stats


def select_records(conn, artist_id, ids):
    """Rank exact catalog records using aggregate listening, likes and playlist signals."""
    rows = conn.execute("""
        WITH candidates AS (
            SELECT c.yandex_track_id AS id, c.artist, c.title, c.duration_ms, c.track_id
            FROM artist_catalog_tracks c
            JOIN artist_catalog_bindings b USING (artist_key)
            WHERE (? IS NULL OR b.yandex_artist_id=?)
            UNION
            SELECT y.source_id, COALESCE(
                (SELECT group_concat(json_extract(value, '$.name'), ', ') FROM json_each(y.credits)),
                t.artist), COALESCE(y.title, t.title), COALESCE(y.duration_ms, t.duration * 1000), y.track_id
            FROM yandex_recordings y LEFT JOIN tracks t ON t.id=y.track_id
            WHERE ? IS NULL
        ), signals AS (
            SELECT track_id, SUM(weight) AS rank FROM (
                SELECT track_id, COUNT(*) * 4 AS weight FROM track_listen_history GROUP BY track_id
                UNION ALL SELECT track_id, COUNT(*) * 2 FROM likes GROUP BY track_id
                UNION ALL SELECT track_id, COUNT(DISTINCT playlist_id) FROM playlist_tracks GROUP BY track_id
            ) GROUP BY track_id
        )
        SELECT c.id, c.artist, c.title, c.duration_ms, t.file_path
        FROM candidates c
        LEFT JOIN tracks t ON t.id=c.track_id AND t.status='approved'
        LEFT JOIN signals s ON s.track_id=t.id
        WHERE c.duration_ms > 0 AND c.artist <> '' AND c.title <> ''
          AND (? = '[]' OR c.id IN (SELECT value FROM json_each(?)))
        ORDER BY s.rank DESC, c.id, c.artist, c.title
    """, (artist_id, artist_id, artist_id, json.dumps(ids), json.dumps(ids)))
    return [
        catalog._recording("yandex", source_id, artist, title, duration_ms=duration,
                           file_path=file_path)
        for source_id, artist, title, duration, file_path in rows
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-copy", required=True, type=Path)
    parser.add_argument("--state", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--artist-id")
    mode.add_argument("--ids", nargs="+")
    mode.add_argument("--popular", action="store_true")
    mode.add_argument("--input", type=Path, help="JSON array of normalized server recordings")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--stale-days", type=float)
    parser.add_argument("--reserve", action="store_true")
    parser.add_argument("--pause-file", type=Path, help="Pause before each provider request while this file exists")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.limit < 1 or args.stale_days is not None and args.stale_days < 0:
        parser.error("--limit must be positive and --stale-days must be non-negative")
    copy = args.db_copy.resolve(strict=True)
    if not copy.is_file() or any(Path(path).exists() and copy.samefile(path)
                                 for path in (CATALOG_DB_PATH, db.DB_PATH)):
        parser.error("Pass a separate SQLite copy")
    if args.apply and not args.state:
        parser.error("--apply requires --state to resume")
    if args.state or args.apply:
        protected = (copy, CATALOG_DB_PATH, Path(db.DB_PATH))
        for output in (args.state, Path(str(copy) + ".playback-parser.lock")):
            if any(output.resolve() == path.resolve() or
                   output.exists() and path.exists() and output.samefile(path) for path in protected):
                parser.error("Use a separate checkpoint path")
    db.DB_PATH = str(copy)
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())

    async def execute(state):
        if args.apply:
            async with db.get_db() as conn:
                await conn.executescript(playback.SCHEMA)
                await memory.migrate(conn)
        if args.input:
            recordings = json.loads(args.input.read_text(encoding="utf-8-sig"))
        else:
            with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as conn:
                recordings = select_records(conn, args.artist_id, args.ids or [])
        return await run_batch(
            recordings, limit=args.limit, stop=stop, dry_run=not args.apply, state=state,
            retry_failed=args.retry_failed, stale_days=args.stale_days, reserve=args.reserve,
            interval=args.interval,
            allow=lambda: not (args.pause_file and args.pause_file.exists()) and allow_background(),
        )

    lock = (closing(sqlite3.connect(str(copy) + ".playback-parser.lock", timeout=0))
            if args.apply else nullcontext())
    with lock as lease:
        if lease:
            lease.execute("BEGIN EXCLUSIVE")
        state_ctx = (closing(sqlite3.connect(args.state)) if args.apply else nullcontext())
        with state_ctx as state:
            if state:
                state.execute("""CREATE TABLE IF NOT EXISTS parser_state (
                    id TEXT, revision TEXT, outcome TEXT, checked_at INTEGER, PRIMARY KEY(id, revision)
                )""")
            stats = asyncio.run(execute(state))
    attempts = stats.counts["provider_attempts"]
    print(json.dumps({**stats.counts, "elapsed_seconds": round(stats.elapsed_seconds, 2),
                      "mean_search_seconds": round(stats.search_seconds / attempts, 2) if attempts else None}))


if __name__ == "__main__":
    main()
