"""One source-of-audio policy for Wave assets, jobs, physical reads and the index."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
from urllib.parse import urlsplit


TABLES = {
    "tracks", "audio_version_revisions", "audio_version_current", "wave_v2_audio_assets",
    "wave_v2_audio_aliases", "external_playback", "wave_v2_audio_provenance_epoch",
}
ORIGINS = {"yandex", "yandex_direct", "yandex_music", "yandex_music_direct", "ym_direct"}
KNOWN_AUDIO_LABELS = {
    "soundcloud", "soundcloud_go", "sc", "hitmo", "fkcensordata", "fkcensor",
    "telegram", "telegram_upload", "telegram_bot", "local", "manual", "upload",
    "vk", "vk_music",
}
MAX_LINK_ORIGINS = 2048


def _label(source):
    return source.strip().casefold().replace("-", "_").replace(" ", "_") if isinstance(source, str) else ""


def has_permitted_origin(source, audio_url=None):
    """Positive technical origin evidence, not a rights clearance."""
    return _label(source) in KNOWN_AUDIO_LABELS and not is_yandex_audio(source, audio_url)


def enabled():
    # The explicit metadata-only restriction is fail-closed independently of the
    # rollout flags. A Yandex catalogue/playlist ID is never consulted here.
    return os.getenv("BETA_YANDEX_METADATA_ONLY", "").strip() == "1"


def is_yandex_audio(source, audio_url=None):
    if _label(source) in ORIGINS:
        return True
    if isinstance(audio_url, str):
        try:
            url = urlsplit(audio_url.strip())
            host = (url.hostname or "").rstrip(".").lower()
        except ValueError:
            return False
        # A normal music.yandex.ru track/album URL is metadata, including when
        # retained as provenance for a remoderated track. Recognize actual CDNs.
        return (host == "music.yandex.net" or host.endswith(".music.yandex.net")
                or host in {"music.yandex.ru", "music.yandex.com"} and url.path.startswith(("/get-mp3/", "/download/"))
                or (host == "storage.yandex.net" or host.endswith(".storage.yandex.net")
                    or host == "yastatic.net" or host.endswith(".yastatic.net"))
                and url.path.startswith(("/get-music-", "/get-mp3/")))
    return False


@dataclass(frozen=True)
class Policy:
    active: bool
    tracks: frozenset = frozenset()
    tables: frozenset = frozenset()

    @property
    def moderation(self):
        return {"audio_version_current", "audio_version_revisions"} <= self.tables

    @property
    def inspectable(self):
        return {"id", "source", "file_hash", "file_path"} <= self.tracks

    def track_origin_sql(self, t):
        uri = f"{t}.source_url" if "source_url" in self.tracks else "NULL"
        return f"clap_is_yandex_audio({t}.source,{uri})"

    def track_permitted_origin_sql(self, t):
        uri = f"{t}.source_url" if "source_url" in self.tracks else "NULL"
        return f"clap_has_permitted_origin({t}.source,{uri})"

    def track_allowed_sql(self, t):
        """Inspect an actual track row, including those awaiting their first SHA."""
        if not self.active:
            return "1"
        if not self.inspectable:
            return "0"
        override = ""
        if self.moderation and "media_revision" in self.tracks:
            # The legacy tracks.source/source_url fields are deliberately kept
            # during replacement for catalogue metadata. A moderated *pinned*
            # copy has independent provenance. A historical Yandex digest is
            # checked separately below, including after a rollback.
            override = f""" OR EXISTS (
                SELECT 1 FROM audio_version_revisions r JOIN audio_version_current c
                  ON c.recording_id=r.recording_id AND c.revision=r.revision
                WHERE r.local_track_id={t}.id AND r.revision={t}.media_revision
                  AND r.fingerprint={t}.file_hash AND r.file_path={t}.file_path
                  AND (r.action='replace' OR (r.action='rollback' AND EXISTS (
                      SELECT 1 FROM audio_version_revisions approved
                      WHERE approved.recording_id=r.recording_id AND approved.fingerprint=r.fingerprint
                        AND approved.file_path=r.file_path AND approved.action='replace')))
                  AND NOT clap_is_yandex_audio(r.provider,r.source_page))"""
        known = f"({self.track_permitted_origin_sql(t)}{override})"
        if self.moderation:
            known += f" AND NOT {self.historical_sql(f'{t}.file_hash')}"
        return f"({known})"

    def historical_sql(self, digest):
        return f"""EXISTS (
            SELECT 1 FROM audio_version_revisions y
            WHERE y.action='initial' AND y.fingerprint={digest} AND y.provider='local'
              AND (CASE WHEN json_valid(y.track_audio) THEN json_extract(y.track_audio,'$.file_hash') END)=y.fingerprint
              AND clap_is_yandex_audio(
                  CASE WHEN json_valid(y.track_audio) THEN json_extract(y.track_audio,'$.source') END,
                  CASE WHEN json_valid(y.track_audio) THEN json_extract(y.track_audio,'$.source_url') END))"""

    def allowed_sql(self, recording, digest, path=None):
        """Exclude known prohibited bytes across IDs, legacy jobs and aliases.

        The caller still authorizes the binding/media_ref. This filter must not
        silently turn a failed binding into permission.
        """
        if not self.active:
            return "1"
        if not self.inspectable:
            return "0"
        terms = [
            f"""NOT EXISTS (SELECT 1 FROM tracks provenance_track
                WHERE provenance_track.file_hash={digest}
                  AND NOT {self.track_allowed_sql("provenance_track")})"""
        ]
        if self.moderation:
            terms.append(f"NOT {self.historical_sql(digest)}")
        if path is not None:
            # Also block an inventory/legacy alias to an identically stored
            # pathname when the forbidden catalogue copy has no stored SHA yet.
            # This comparison is only used on narrow authenticated reads/writes.
            terms.append(f"""NOT EXISTS (SELECT 1 FROM tracks provenance_path
                WHERE provenance_path.file_path={path} AND
                 (provenance_path.file_hash IS NULL OR provenance_path.file_hash<>({digest}))
                 AND NOT {self.track_allowed_sql("provenance_path")})""")
        return "(" + " AND ".join(terms) + ")"

    def authorized_sql(self, recording, digest):
        """Exact authority for non-remote operator jobs when the rule is enabled."""
        if not self.active:
            return "1"
        allowed = self.allowed_sql(recording, digest)
        if not self.inspectable:
            return "0"
        proofs = [f"""EXISTS (
           SELECT 1 FROM tracks t WHERE CAST(t.id AS TEXT)={recording}
             AND t.file_hash={digest} AND t.status='approved' AND t.file_path IS NOT NULL
             AND {self.track_allowed_sql('t')})"""]
        if {"wave_v2_audio_assets", "wave_v2_audio_aliases", "external_playback"} <= self.tables:
            proofs.append(f"""EXISTS (SELECT 1 FROM wave_v2_audio_assets aa
                  WHERE aa.recording_id=COALESCE((SELECT ma.recording_id FROM wave_v2_audio_aliases ma
                      WHERE ma.alias_id={recording}),{recording})
                    AND aa.audio_version_id={digest} AND aa.verification_status='confirmed'
                    AND ((aa.provider='local' AND EXISTS (SELECT 1 FROM tracks t
                      WHERE CAST(t.id AS TEXT)=aa.source_id AND t.file_hash={digest}
                        AND t.status='approved' AND t.file_path IS NOT NULL AND {self.track_allowed_sql('t')}))
                      OR EXISTS (SELECT 1 FROM external_playback ep WHERE ep.id=aa.recording_id
                        AND ep.source_id=aa.source_id AND ep.provider=aa.provider
                        AND ep.pending=0 AND ep.verified_duration>0
                        AND NOT clap_is_yandex_audio(ep.provider,NULL))))""")
        return f"({allowed} AND ({' OR '.join(proofs)}))"


def _from_rows(table_rows, col_rows):
    known = frozenset(r[0] for r in table_rows if r[0] in TABLES)
    cols = frozenset(r[1] for r in col_rows)
    return Policy(True, cols, known)


async def context(conn):
    if not enabled():
        return Policy(False)
    # Memoize only schema shape/UDF registration, never any audio permission
    # result, and only in the independently owned, live read scope.
    from backend.database import wave_read_memo
    memo = wave_read_memo(conn)
    schema_version = None
    if memo is not None:
        schema_version = (await conn.execute_fetchall("PRAGMA schema_version"))[0][0]
        previous = memo.get("clap_policy_schema")
        if previous is not None and previous[0] == schema_version:
            return previous[1]
    await conn.create_function("clap_is_yandex_audio", 2, is_yandex_audio, deterministic=True)
    await conn.create_function("clap_has_permitted_origin", 2, has_permitted_origin, deterministic=True)
    rows = await conn.execute_fetchall("SELECT name FROM sqlite_schema WHERE type='table'")
    policy = _from_rows(rows, await conn.execute_fetchall("PRAGMA table_info(tracks)"))
    if memo is not None:
        if (await conn.execute_fetchall("PRAGMA schema_version"))[0][0] == schema_version:
            memo["clap_policy_schema"] = (schema_version, policy)
    return policy


def sync_context(conn, *, force=False):
    if not (force or enabled()):
        return Policy(False)
    conn.create_function("clap_is_yandex_audio", 2, is_yandex_audio, deterministic=True)
    conn.create_function("clap_has_permitted_origin", 2, has_permitted_origin, deterministic=True)
    return _from_rows(conn.execute("SELECT name FROM sqlite_schema WHERE type='table'"),
                      conn.execute("PRAGMA table_info(tracks)"))


async def allowed(conn, recording_id, digest, *, path=None, require_authority=False, policy=None):
    policy = await context(conn) if policy is None else policy
    if not policy.active:
        return True
    # Resolve input via a CTE of parameters, not serializing into SQL.
    predicate = (policy.authorized_sql("x.rid", "x.digest") if require_authority else
                 policy.allowed_sql("x.rid", "x.digest", "x.path" if path else None))
    async with conn.execute(f"""
        WITH x(rid,digest,path) AS (VALUES(?,?,?)) SELECT ({predicate}) FROM x
    """, (recording_id, digest, path)) as rows:
        valid = bool((await rows.fetchone())[0])
    return valid and (not path or await path_permitted(conn, path, policy=policy))


def _no_prohibited_links(path, paths):
    try:
        display = Path(path).absolute()
        real = display.resolve(strict=True)
        if display != real or real.stat().st_nlink > 1:
            return False
    except (OSError, ValueError, RuntimeError):
        return False
    for other in paths:
        try:
            if real == Path(other).resolve(strict=False):
                return False
        except (OSError, ValueError, RuntimeError):
            continue
    return True


async def path_permitted(conn, path, *, policy=None):
    """Sealed file gate outside Play. Resolve only bounded denied local paths.

    Do not guess provenance for symlinks, shared inodes or unreadable files.
    The SQL snapshots still revalidate lease/asset/current digest separately.
    """
    policy = await context(conn) if policy is None else policy
    if not policy.active:
        return True
    if not policy.inspectable:
        return False
    async with conn.execute(f"""
        SELECT t.file_path FROM tracks t WHERE t.file_path IS NOT NULL
          AND {policy.track_origin_sql('t')} AND NOT {policy.track_allowed_sql('t')}
          LIMIT ?
    """, (MAX_LINK_ORIGINS+1,)) as rows:
        denied = await rows.fetchall()
    if len(denied) > MAX_LINK_ORIGINS:
        return False
    return await asyncio.to_thread(_no_prohibited_links, path, tuple(row[0] for row in denied))


async def track_allowed(conn, track_id):
    policy = await context(conn)
    if not policy.active:
        return True
    if not policy.inspectable:
        return False
    async with conn.execute(f"SELECT {policy.track_allowed_sql('t')} FROM tracks t WHERE t.id=?", (track_id,)) as rows:
        result = await rows.fetchone()
        return bool(result and result[0])


def epoch(conn, policy):
    if not policy.active or "wave_v2_audio_provenance_epoch" not in policy.tables:
        return None
    return conn.execute("SELECT revision FROM wave_v2_audio_provenance_epoch WHERE id=1").fetchone()[0]


async def migrate(conn):
    await conn.executescript("""
        CREATE TABLE IF NOT EXISTS wave_v2_audio_provenance_epoch (
          id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO wave_v2_audio_provenance_epoch(id,revision) VALUES(1,0);
        CREATE INDEX IF NOT EXISTS ix_wave_v2_provenance_history
            ON audio_version_revisions(fingerprint) WHERE action='initial';
    """)
    async with conn.execute("PRAGMA table_info(tracks)") as cursor:
        cols = {row[1] for row in await cursor.fetchall()}
    if not {"source", "file_hash", "file_path"} <= cols:
        return
    changes = [field for field in ("source", "source_url", "file_path", "file_hash", "status") if field in cols]
    changed = " OR ".join(f"NEW.{field} IS NOT OLD.{field}" for field in changes)
    fields = ",".join(changes)
    await conn.executescript(f"""
        CREATE INDEX IF NOT EXISTS ix_wave_v2_provenance_local_path ON tracks(file_path)
            WHERE file_path IS NOT NULL;
        CREATE TRIGGER IF NOT EXISTS wave_v2_provenance_track_edit
        AFTER UPDATE OF {fields} ON tracks WHEN {changed}
        BEGIN
          UPDATE wave_v2_audio_provenance_epoch SET revision=revision+1 WHERE id=1;
          UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_provenance_track_insert AFTER INSERT ON tracks
        WHEN NEW.file_hash IS NOT NULL OR NEW.file_path IS NOT NULL
        BEGIN
          UPDATE wave_v2_audio_provenance_epoch SET revision=revision+1 WHERE id=1;
          UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_provenance_track_delete AFTER DELETE ON tracks
        WHEN OLD.file_hash IS NOT NULL OR OLD.file_path IS NOT NULL
        BEGIN
          UPDATE wave_v2_audio_provenance_epoch SET revision=revision+1 WHERE id=1;
          UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_provenance_history_insert AFTER INSERT ON audio_version_revisions
        WHEN NEW.fingerprint IS NOT NULL
        BEGIN
          UPDATE wave_v2_audio_provenance_epoch SET revision=revision+1 WHERE id=1;
          UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_provenance_head_edit AFTER UPDATE ON audio_version_current
        BEGIN UPDATE wave_v2_audio_provenance_epoch SET revision=revision+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_provenance_head_delete AFTER DELETE ON audio_version_current
        BEGIN UPDATE wave_v2_audio_provenance_epoch SET revision=revision+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_profile_provenance_head_update AFTER UPDATE ON audio_version_current
        BEGIN UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1; END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_profile_provenance_head_insert AFTER INSERT ON audio_version_current
        BEGIN UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1; END;
        CREATE TRIGGER IF NOT EXISTS wave_v2_profile_provenance_head_delete AFTER DELETE ON audio_version_current
        BEGIN UPDATE wave_v2_profile_vector_revision SET rev=rev+1 WHERE singleton=1; END;
    """)
