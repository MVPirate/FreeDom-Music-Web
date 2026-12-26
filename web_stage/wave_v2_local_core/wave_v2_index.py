"""Shared, version-bound CLAP retrieval; NumPy is optional until enabled.

Background SQLite polls publish immutable snapshots. Small catalogs use exact
cosine; larger ones use trained spherical IVF and exact scores within probed
lists. Weak centroid affinity falls back to exact within the configured cap.
No query opens SQLite. Callers must revalidate hit IDs/audio versions before
hydrating and must apply normal admission, availability and diversity policy.
"""
from __future__ import annotations

import asyncio
import math
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from collections import OrderedDict
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import MappingProxyType

DIM = 512
DEFAULT_MAX_RECORDS = 50_000
MAX_RECORDS = 162_356
logger = logging.getLogger(__name__)
MAX_QUERY_VECTORS = 8
MAX_HITS = 180
MAX_EXCLUSIONS = 3_000
MAX_VECTOR_LOOKUP = 1024
MAX_RANK_MATH_CACHE = 1024
MAX_OVERLAY = 512
REFRESH_SECONDS = 60
FULL_RECONCILE_SECONDS = 900
SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_wave_v2_vector_created
ON wave_v2_vectors(model_id, strategy, segmentation_version, created_at DESC);
"""


def _np():
    import numpy
    return numpy


def available():
    try:
        _np()
        return True
    except ImportError:
        return False


from . import wave_v2_audio_provenance as provenance


@dataclass(frozen=True)
class Neighbor:
    recording_id: str
    audio_version: str
    similarity: float


@dataclass(frozen=True)
class SearchStats:
    corpus_records: int
    scanned_records: int
    exact_queries: int
    ann_queries: int


class _RankMathCache:
    """Immutable normalized vector math only. Never caches source permission."""

    def __init__(self):
        self.lock = threading.Lock()
        self.revision = -1
        self.values = OrderedDict()
        self.hits = self.misses = 0

    def advance(self, revision):
        with self.lock:
            if revision > self.revision:
                self.revision = revision
                self.values.clear()

    def normalize(self, revision, pair, row):
        from .wave_v2_rank import _normalize_vector_values
        with self.lock:
            if revision == self.revision and pair in self.values:
                self.hits += 1
                self.values.move_to_end(pair)
                return self.values[pair]
            self.misses += 1
        # Same Python float conversion and numerical arithmetic as the original
        # get_vectors() followed by rank._vec(). Work takes place in rank CPU.
        value = _normalize_vector_values(tuple(map(float, row)))
        with self.lock:
            # Old in-flight snapshot references may finish; never let them
            # repopulate the newer snapshot's cache or evict current vectors.
            if revision == self.revision:
                value = self.values.setdefault(pair, value)
                self.values.move_to_end(pair)
                while len(self.values) > MAX_RANK_MATH_CACHE:
                    self.values.popitem(last=False)
        return value

    def status(self):
        with self.lock:
            return {"entries":len(self.values),"capacity":MAX_RANK_MATH_CACHE,
                    "hits":self.hits,"misses":self.misses}


@dataclass(frozen=True)
class RankVectorRef:
    """Private request-local reference to an immutable exact index vector.

    A caller must first check the current audio pair in SQLite. This reference
    only avoids repeated numerical conversion; it is not proof of permission.
    """
    _revision: int
    _pair: tuple[str,str]
    _row: object
    _cache: _RankMathCache

    def normalized(self):
        return self._cache.normalize(self._revision,self._pair,self._row)


@dataclass(frozen=True)
class _Rows:
    ids: tuple[str, ...]
    versions: tuple[str, ...]
    timestamps: tuple[int, ...]
    matrix: object
    positions: object
    centers: object = None
    offsets: tuple[int, ...] = ()


@dataclass(frozen=True)
class _Snapshot:
    revision: int
    source: tuple | None = None
    base: _Rows | None = None
    overlay: _Rows | None = None
    watermark: int = -1
    complete_at: float = -math.inf
    watermark_count: int = 0
    provenance_epoch: int | None = None


def _normalized(matrix):
    np = _np()
    n = np.linalg.norm(matrix, axis=-1, keepdims=True)
    return matrix / np.maximum(n, 1e-12)


def _dots(matrix, query):
    # Avoid BLAS thread fan-out on a public API and do not copy IVF ranges.
    return _np().einsum("ij,j->i", matrix, query, optimize=False)


def _coarse(matrix):
    """Fit bounded deterministic spherical k-means on sampled corpus rows."""
    np = _np()
    n, d = matrix.shape
    clusters = min(96, max(12, round(math.sqrt(n) / 2)))
    rng = np.random.default_rng(20261222)
    training = matrix[rng.choice(n, min(n, 4096), replace=False)]
    centers = np.empty((clusters, d), dtype=np.float32)
    centers[0] = training[0]
    best_cosine = _dots(training, centers[0])
    # Farthest-first initialization prevents multiple centroids on a common mode.
    for i in range(1, clusters):
        centers[i] = training[best_cosine.argmin()]
        best_cosine = np.maximum(best_cosine, _dots(training, centers[i]))
    for _ in range(5):
        similarity = np.einsum("ij,kj->ik", training, centers, optimize=False)
        labels = similarity.argmax(axis=1)
        updated = np.zeros_like(centers)
        np.add.at(updated, labels, training)
        norms = np.linalg.norm(updated, axis=1)
        usable = norms > 1e-8
        centers[usable] = updated[usable] / norms[usable, None]
    labels = np.empty(n, dtype=np.int16)
    for start in range(0, n, 2048):
        batch = matrix[start:start + 2048]
        labels[start:start + len(batch)] = np.einsum("ij,kj->ik", batch, centers, optimize=False).argmax(axis=1)
    order = np.argsort(labels, kind="stable")
    offsets = tuple(map(int, np.r_[0, np.cumsum(np.bincount(labels, minlength=clusters))]))
    centers.flags.writeable = False
    return order, centers, offsets


def _pack(records, dimension, exact_threshold):
    np = _np()
    ids, versions, timestamps = [], [], []
    # Callers pass a bounded list or sized values view. Fill a single dense
    # allocation rather than retaining a Python list of normalized arrays.
    matrix = np.empty((len(records), dimension), dtype=np.float32)
    seen = set()
    for ident, version, values, created in records:
        if ident in seen:
            continue
        vector = np.frombuffer(values, dtype="<f4") if isinstance(values, bytes) and len(values) == 4 * dimension else (
            np.asarray(values, dtype=np.float32) if not isinstance(values, bytes) else None)
        if vector is None or vector.shape != (dimension,) or not np.isfinite(vector).all():
            continue
        norm = np.linalg.norm(vector)
        if not .999 <= norm <= 1.001:
            continue
        seen.add(ident)
        ids.append(ident)
        versions.append(version)
        timestamps.append(created)
        matrix[len(ids)-1] = vector if norm == 1 else vector / norm
    matrix = matrix[:len(ids)]
    centers, offsets = None, ()
    if len(matrix) > exact_threshold:
        order, centers, offsets = _coarse(matrix)
        matrix = matrix[order]
        ids, versions, timestamps = ([values[i] for i in order] for values in (ids, versions, timestamps))
    matrix.flags.writeable = False
    positions = MappingProxyType({ident: i for i, ident in enumerate(ids)})
    return _Rows(tuple(ids), tuple(versions), tuple(timestamps), matrix, positions, centers, offsets)


def _rowiter(rows):
    if rows is not None:
        yield from zip(rows.ids, rows.versions, rows.matrix, rows.timestamps)


def _top(matrix, query, *, offset, rows, blocked, limit):
    np = _np()
    scores = _dots(matrix, query)
    # Reserve room for exclusions without sorting the whole catalog.
    budget = min(len(scores), limit + len(blocked))
    if not budget:
        return []
    if budget < len(scores):
        threshold = np.partition(scores, len(scores) - budget)[len(scores) - budget]
        above = np.flatnonzero(scores > threshold)
        equal = np.flatnonzero(scores == threshold)
        if len(above) + len(equal) > budget:
            equal = sorted(equal, key=lambda local_i: rows.ids[offset + local_i])[:budget-len(above)]
        local = np.concatenate((above, np.asarray(equal, dtype=np.intp)))
    else:
        local = range(len(scores))
    choices = [(float(scores[i]), rows.ids[offset + i], rows.versions[offset + i])
               for i in local if rows.ids[offset + i] not in blocked]
    return sorted(choices, key=lambda t: (-t[0], t[1]))[:limit]


class VectorIndex:
    def __init__(self, *, dimension=DIM, exact_threshold=2048, max_records=DEFAULT_MAX_RECORDS):
        if (not 4 <= dimension <= DIM or not 1 <= exact_threshold <= MAX_RECORDS
                or not 1 <= max_records <= MAX_RECORDS):
            raise ValueError("invalid index bounds")
        self.dimension = dimension
        self.exact_threshold = exact_threshold
        self.max_records = max_records
        self._snapshot = _Snapshot(0)
        self._update = threading.Lock()
        self.refresh_failures = 0
        self.capacity_overflow = 0
        self._rank_math_cache = _RankMathCache()

    def _publish(self, snapshot):
        self._snapshot = snapshot
        self._rank_math_cache.advance(snapshot.revision)

    @property
    def revision(self):
        return self._snapshot.revision

    @property
    def count(self):
        state = self._snapshot
        return _count(state)

    def capacity_status(self):
        return {"configured_cap": self.max_records, "supported_cap": MAX_RECORDS,
                "indexed_records": self.count, "capacity_exceeded": bool(self.capacity_overflow),
                "eligible_rows_at_least": self.capacity_overflow or None,
                "refresh_failures": self.refresh_failures,
                "rank_math_cache":self._rank_math_cache.status()}

    def replace(self, records):
        """Install a bounded local inventory; rows are (ID, version, vector[, timestamp])."""
        selected = [(str(row[0]), str(row[1]), row[2], int(row[3]) if len(row) == 4 else 0)
                    for row in islice(records, self.max_records + 1)]
        if len(selected) > self.max_records:
            raise ValueError("index inventory exceeds configured cap")
        with self._update:
            packed = _pack(selected, self.dimension, self.exact_threshold)
            self._publish(_Snapshot(self._snapshot.revision + 1, None, packed))
            self.capacity_overflow = 0

    def matches(self, db_path, strategy="A"):
        return _matches(self._snapshot, db_path, strategy)

    def get_vectors(self, recording_ids, *, versioned=False, db_path=None, strategy="A"):
        """Return at most 1024 vectors from the current immutable snapshot; no SQL."""
        snap = self._snapshot
        if db_path is not None and not _matches(snap, db_path, strategy):
            return {}
        answer = {}
        for ident in dict.fromkeys(str(i) for i in islice(recording_ids, MAX_VECTOR_LOOKUP)):
            for rows in (snap.overlay, snap.base):
                if rows is not None and (idx := rows.positions.get(ident)) is not None:
                    key = (ident, rows.versions[idx]) if versioned else ident
                    answer[key] = tuple(map(float, rows.matrix[idx]))
                    break
        return answer

    def get_rank_refs(self, recording_ids, *, db_path=None, strategy="A"):
        """Versioned refs for rank only; ANN seed retrieval stays get_vectors.

        No audio/permission I/O. Only use after a fresh current-pair check.
        The immutable row remains stable across an atomic snapshot replacement.
        """
        snap = self._snapshot
        if db_path is not None and not _matches(snap,db_path,strategy):
            return {}
        self._rank_math_cache.advance(snap.revision)
        answer = {}
        for ident in dict.fromkeys(str(i) for i in islice(recording_ids, MAX_VECTOR_LOOKUP)):
            for rows in (snap.overlay,snap.base):
                if rows is not None and (idx := rows.positions.get(ident)) is not None:
                    pair = (ident,rows.versions[idx])
                    answer[pair] = RankVectorRef(snap.revision,pair,rows.matrix[idx],self._rank_math_cache)
                    break
        return answer

    def search(self, queries, *, limit=48, exclude=(), exact=False, with_stats=False,
               db_path=None, strategy="A", cancel_event=None):
        """Find independent audio candidates ranked by max cosine across 1–8 queries."""
        if not 1 <= limit <= MAX_HITS:
            raise ValueError("invalid candidate limit")
        snap = self._snapshot
        if snap.base is None or db_path is not None and not _matches(snap, db_path, strategy):
            return ([], SearchStats(0, 0, 0, 0)) if with_stats else []
        np = _np()
        vectors = list(islice(queries, MAX_QUERY_VECTORS + 1))
        if len(vectors) > MAX_QUERY_VECTORS:
            raise ValueError("too many query vectors")
        blocked = set(map(str, islice(exclude, MAX_EXCLUSIONS + 1)))
        if len(blocked) > MAX_EXCLUSIONS:
            raise ValueError("too many exclusions")
        replaced = set(snap.overlay.ids) if snap.overlay is not None else set()
        base_blocked = blocked | replaced
        collected = {}
        exact_queries = ann_queries = scanned = 0
        base = snap.base
        for query in vectors:
            if cancel_event is not None and cancel_event.is_set():
                return ([], SearchStats(_count(snap),scanned,exact_queries,ann_queries)) if with_stats else []
            v = np.asarray(query, dtype=np.float32)
            if v.shape != (self.dimension,) or not np.isfinite(v).all():
                continue
            scale = np.abs(v).max()
            if not scale:
                continue
            v = _normalized(v / scale)
            centers = None if exact or base.centers is None else _dots(base.centers, v)
            if centers is None or float(centers.max()) < .33:
                exact_queries += 1
                scanned += len(base.ids)
                hits = _top(base.matrix, v, offset=0, rows=base, blocked=base_blocked, limit=limit)
            else:
                ann_queries += 1
                # Probe multiple trained lists, with a stricter budget for
                # well-separated queries and more probes near cluster boundaries.
                order = np.argsort(-centers, kind="stable")
                clear = centers[order[0]] - centers[order[1]] >= .14
                fraction = .28 if clear else .58
                nprobe = max(6, math.ceil(len(order) * fraction))
                hits = []
                rows_scanned = 0
                for i in order[:nprobe]:
                    if cancel_event is not None and cancel_event.is_set():
                        return ([], SearchStats(_count(snap),scanned+rows_scanned,exact_queries,ann_queries)) if with_stats else []
                    start, end = base.offsets[i:i+2]
                    rows_scanned += end - start
                    hits.extend(_top(base.matrix[start:end], v, offset=start, rows=base,
                                     blocked=base_blocked, limit=limit))
                scanned += rows_scanned
                if len(hits) < limit and rows_scanned < len(base.ids):
                    # Heavy exclusions or unbalanced buckets must not shorten results.
                    exact_queries += 1
                    ann_queries -= 1
                    scanned += len(base.ids)
                    hits = _top(base.matrix, v, offset=0, rows=base, blocked=base_blocked, limit=limit)
            if snap.overlay is not None:
                rows = snap.overlay
                scanned += len(rows.ids)
                hits.extend(_top(rows.matrix, v, offset=0, rows=rows, blocked=blocked, limit=limit))
            for score, ident, version in sorted(hits, key=lambda t: (-t[0], t[1]))[:limit]:
                if ident not in collected or score > collected[ident].similarity:
                    collected[ident] = Neighbor(ident, version, max(-1., min(1., score)))
        result = sorted(collected.values(), key=lambda hit: (-hit.similarity, hit.recording_id))[:limit]
        stats = SearchStats(_count(snap), scanned, exact_queries, ann_queries)
        return (result, stats) if with_stats else result

    async def candidates(self, queries, *, limit=48, exclude=(), db_path=None, strategy="A"):
        # Keep the owning rank job admitted until bounded native ANN work has
        # actually stopped. Cancellation checkpoints between probes/queries
        # avoid spending CPU on the rest of an abandoned recommendation.
        stop = threading.Event()
        worker = asyncio.create_task(asyncio.to_thread(self.search, queries, limit=limit, exclude=exclude,
                                                        db_path=db_path, strategy=strategy,cancel_event=stop))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if worker.done() and not worker.cancelled():
                worker.exception()
            raise

    def _refresh(self, db_path, strategy, *, force, model_id, segmentation_version):
        path = Path(db_path).expanduser().resolve()
        source = (str(path), strategy, model_id, segmentation_version, provenance.enabled())
        with self._update:
            old = self._snapshot
            new_source = old.source != source
            if new_source and old.base is not None:
                # A DB/model change can never serve the previous source's data.
                self._publish(_Snapshot(old.revision + 1, source))
                old = self._snapshot
            now = time.monotonic()
            full = force or old.base is None or now - old.complete_at >= FULL_RECONCILE_SECONDS
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.5)) as conn:
                conn.execute("BEGIN")
                policy = provenance.sync_context(conn)
                current_epoch = provenance.epoch(conn, policy)
                if policy.active and (current_epoch is None or current_epoch != old.provenance_epoch):
                    # An audio-only origin change can deactivate rows without
                    # inserting any new vector. Never use an append-only refresh
                    # to carry that now-prohibited vector forward.
                    full = True
                args = (model_id, strategy, segmentation_version)
                if not full:
                    extras = _load(conn, args, max(0, old.watermark + 1), MAX_OVERLAY + 1, policy=policy)
                    same_count = _timestamp_count(conn, args, old.watermark)
                    if same_count != old.watermark_count:
                        tied = _load(conn, args, max(0, old.watermark), MAX_OVERLAY + 1,
                                     max_created=old.watermark, policy=policy)
                    else:
                        tied = []
                    raw = extras + tied
                    if len(raw) > MAX_OVERLAY:
                        full = True
                    # The immutable base already owns an O(1) ID lookup.
                    # No full-catalog dictionary allocation for one update.
                    known = {}
                    for ident in {row[0] for row in raw}:
                        for rows in (old.overlay, old.base):
                            if rows is not None and (i := rows.positions.get(ident)) is not None:
                                known[ident] = (rows.versions[i], rows.timestamps[i])
                                break
                    change = [row for row in raw if row[0] not in known or
                              row[1] != known[row[0]][0] or row[3] > known[row[0]][1]]
                    overlay_keys = set(old.overlay.ids if old.overlay is not None else ())
                    change_keys = {row[0] for row in change}
                    if len(overlay_keys | change_keys) > MAX_OVERLAY or _count(old) + len(change_keys - known.keys()) > self.max_records:
                        full = True
                    if not full and not change:
                        if same_count != old.watermark_count:
                            self._publish(_Snapshot(old.revision, source, old.base, old.overlay,
                                                       old.watermark, old.complete_at, same_count, current_epoch))
                        return False
                if full:
                    raw = _load(conn, args, 0, self.max_records + 1, policy=policy)
                    if len(raw) > self.max_records:
                        # Do not publish a silently truncated catalog. Metadata
                        # ranking remains available; explicit admin diagnostic
                        # and logs reveal the capacity gate. Conservative raw
                        # eligible-row limit includes any duplicate alias rows.
                        if not self.capacity_overflow:
                            logger.error("Wave CLAP index capacity exceeded: at least %d eligible rows; configured cap %d",
                                         len(raw), self.max_records)
                        self.capacity_overflow = len(raw)
                        self._publish(_Snapshot(old.revision + 1, source))
                        raise ValueError("eligible vector rows exceed configured index capacity")
                watermark = max((row[3] for row in raw), default=-1)
                if not full:
                    watermark = max(old.watermark, watermark)
                at_watermark = _timestamp_count(conn, args, watermark)
            if full:
                base = _pack(raw, self.dimension, self.exact_threshold)
                self._publish(_Snapshot(old.revision + 1, source, base, None,
                                           watermark, now, at_watermark, current_epoch))
                self.capacity_overflow = 0
                return True
            existing = {ident: (ident, version, values, created)
                        for ident, version, values, created in _rowiter(old.overlay)}
            newest = {}
            for row in change:
                newest.setdefault(row[0], row)
            existing.update(newest)
            overlay = _pack(existing.values(), self.dimension, self.max_records)
            self._publish(_Snapshot(old.revision + 1, source, old.base, overlay,
                                       watermark, old.complete_at, at_watermark, current_epoch))
            return True

    async def refresh(self, db_path, *, strategy="A", force=False, model_id=None, segmentation_version=None):
        """Run off-request, preserving usable snapshots on transient DB failure."""
        if strategy not in {"A", "B", "C"}:
            raise ValueError("unsupported vector strategy")
        if model_id is None or segmentation_version is None:
            from web_stage.wave_v2_rehearsal import MODEL_ID, SEGMENTATION_VERSION
            model_id = MODEL_ID if model_id is None else model_id
            segmentation_version = SEGMENTATION_VERSION if segmentation_version is None else segmentation_version
        return await asyncio.to_thread(self._refresh, db_path, strategy, force=force,
                                       model_id=model_id, segmentation_version=segmentation_version)

    async def refresh_loop(self, db_path, *, strategy="A"):
        while True:
            try:
                await self.refresh(db_path, strategy=strategy)
            except Exception:
                self.refresh_failures += 1
            await asyncio.sleep(REFRESH_SECONDS)


def _matches(snap, db_path, strategy):
    return bool(snap.base is not None and snap.source and snap.source[:2] ==
                (str(Path(db_path).expanduser().resolve()), strategy)
                and (len(snap.source) < 5 or snap.source[4] == provenance.enabled()))


def _count(snap):
    if snap.base is None:
        return 0
    return len(snap.base.ids) + sum(ident not in snap.base.positions for ident in snap.overlay.ids) if snap.overlay else len(snap.base.ids)


def _timestamp_count(conn, args, created):
    return conn.execute(
        """SELECT COUNT(*) FROM wave_v2_vectors
           WHERE model_id=? AND strategy=? AND segmentation_version=? AND created_at=?""",
        (*args, created),
    ).fetchone()[0]


def _load(conn, args, min_created, limit, *, max_created=2**63 - 1, policy=None):
    if policy is None:
        policy = provenance.sync_context(conn)
    # A provider's metadata recording is not its audio source. When using an
    # exact local file, also test the physical path (an alias can predate SHA).
    path = """(SELECT pt.file_path FROM tracks pt WHERE pt.id=CAST(
                CASE WHEN a.provider='local' THEN a.source_id
                     WHEN a.recording_id IS NULL THEN v.recording_id ELSE NULL END AS INTEGER))"""
    qualified = policy.allowed_sql("COALESCE(a.recording_id,v.recording_id)", "v.audio_version", path)
    page = "NOT clap_is_yandex_audio(a.provider,a.source_page)" if policy.active else "1"
    # Audio-version equality and the *current* provider/source are both needed.
    # An unbound legacy vector is only accepted for its exact approved local ID.
    return conn.execute(
        f"""SELECT COALESCE(a.recording_id,v.recording_id), v.audio_version, v.vector, v.created_at
             FROM wave_v2_vectors v
             LEFT JOIN wave_v2_audio_aliases al ON al.alias_id=v.recording_id
             LEFT JOIN wave_v2_audio_assets a ON a.recording_id=COALESCE(al.recording_id,v.recording_id)
             WHERE v.model_id=? AND v.strategy=? AND v.segmentation_version=?
               AND v.created_at>=? AND v.created_at<=? AND {qualified} AND {page} AND (
                 (a.verification_status='confirmed' AND a.audio_version_id=v.audio_version AND (
                   (a.provider='local' AND EXISTS (
                      SELECT 1 FROM tracks t WHERE t.id=CAST(a.source_id AS INTEGER)
                        AND CAST(t.id AS TEXT)=a.source_id AND t.file_hash=v.audio_version AND t.status='approved'))
                   OR ((a.provider IN ('soundcloud','hitmo') OR (a.provider='local' AND a.source_id LIKE 'upload:%')) AND EXISTS (
                      SELECT 1 FROM external_playback p WHERE p.id=a.recording_id AND p.provider=a.provider
                        AND p.source_id=a.source_id AND p.verified_duration>0 AND p.pending=0))))
                 OR (a.recording_id IS NULL AND al.alias_id IS NULL AND EXISTS (
                    SELECT 1 FROM tracks t WHERE t.id=CAST(v.recording_id AS INTEGER)
                     AND CAST(t.id AS TEXT)=v.recording_id AND t.file_hash=v.audio_version AND t.status='approved')))
             ORDER BY v.created_at DESC,v.recording_id,v.audio_version DESC LIMIT ?""",
        (*args, min_created, max_created, limit),
    ).fetchall()


def _configured_capacity():
    try:
        value = int(os.getenv("WAVE_V2_INDEX_MAX_RECORDS", str(DEFAULT_MAX_RECORDS)))
        if not 1 <= value <= MAX_RECORDS:
            raise ValueError
        return value
    except ValueError:
        logger.error("Invalid WAVE_V2_INDEX_MAX_RECORDS; using safe default %d", DEFAULT_MAX_RECORDS)
        return DEFAULT_MAX_RECORDS


DEFAULT_INDEX = VectorIndex(max_records=_configured_capacity())
