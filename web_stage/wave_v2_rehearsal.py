"""Offline Wave V2 compatibility rehearsal, not imported by the web runtime.

Only synthetic markers and generated fixtures; no production vectors, profiles,
workers, job queues, ranking, or feature activation.
"""
from __future__ import annotations
import hashlib, math, re, struct
from web_stage.library_data import require_stage

MODEL_ID='laion/larger_clap_music_and_speech@195c3a3e68faebb3e2088b9a79e79b43ddbda76b'
SEGMENTATION_VERSION=1
STRATEGIES=frozenset({'A','B','C'})
VECTOR=struct.Struct('<512f')
SAFE=re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}')


def unpack_vector(body: bytes):
    if not isinstance(body,bytes) or len(body)!=VECTOR.size:raise ValueError('expected 512 little-endian float32 values')
    v=VECTOR.unpack(body)
    if not all(map(math.isfinite,v)) or abs(math.hypot(*v)-1)>0.001:raise ValueError('expected finite L2-normalized vector')
    return v


def migrate(db):
    require_stage(db,'preview')
    # Explicit transaction under caller ownership, so no implicit DDL commit.
    db.execute('CREATE TABLE IF NOT EXISTS web_wave_rehearsal_schema(version INTEGER PRIMARY KEY CHECK(version=1))')
    db.execute('INSERT OR IGNORE INTO web_wave_rehearsal_schema VALUES(1)')
    db.execute('''CREATE TABLE IF NOT EXISTS web_wave_rehearsal_assets(
       recording_id TEXT NOT NULL, metadata_version TEXT NOT NULL, audio_version TEXT NOT NULL,
       track_id INTEGER NOT NULL UNIQUE REFERENCES tracks(id),
       PRIMARY KEY(recording_id,audio_version), UNIQUE(recording_id,metadata_version)) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS web_wave_rehearsal_vectors(
       recording_id TEXT NOT NULL, audio_version TEXT NOT NULL, model_id TEXT NOT NULL,
       strategy TEXT NOT NULL, segmentation_version INTEGER NOT NULL,
       vector BLOB NOT NULL CHECK(length(vector)=2048),
       PRIMARY KEY(recording_id,audio_version,model_id,strategy,segmentation_version),
       FOREIGN KEY(recording_id,audio_version) REFERENCES web_wave_rehearsal_assets(recording_id,audio_version)) WITHOUT ROWID''')


def rollback(db):
    require_stage(db,'preview')
    for table in ('web_wave_rehearsal_vectors','web_wave_rehearsal_assets','web_wave_rehearsal_schema'):
        db.execute('DROP TABLE IF EXISTS '+table)


def synthetic_audio_sha(recording_id,metadata_version):
    return hashlib.sha256(f'isolated-fixture:{recording_id}:{metadata_version}'.encode()).hexdigest()


def bind_synthetic(db,track_id):
    require_stage(db,'preview')
    row=db.execute('SELECT recording_id,version_id FROM web_catalog_recordings WHERE track_id=?',(track_id,)).fetchone()
    if not row:raise ValueError('unknown recording card')
    r,v=row
    if not r.startswith('synthetic-wave-') or not SAFE.fullmatch(r) or not SAFE.fullmatch(v):raise ValueError('not a designated synthetic fixture')
    sha=synthetic_audio_sha(r,v)
    db.execute('INSERT OR IGNORE INTO web_wave_rehearsal_assets VALUES(?,?,?,?)',(r,v,sha,track_id))
    same=db.execute('SELECT track_id FROM web_wave_rehearsal_assets WHERE recording_id=? AND audio_version=?',(r,sha)).fetchone()
    if same is None or same[0]!=track_id:raise ValueError('version binding conflict')
    return r,sha


def put_synthetic(db,recording_id,audio_version,body,*,model_id=MODEL_ID,strategy='A',segmentation_version=SEGMENTATION_VERSION):
    require_stage(db,'preview')
    if model_id!=MODEL_ID or strategy not in STRATEGIES or type(segmentation_version) is not int or segmentation_version!=SEGMENTATION_VERSION:
        raise ValueError('unsupported vector contract')
    unpack_vector(body)
    match=db.execute('SELECT metadata_version FROM web_wave_rehearsal_assets WHERE recording_id=? AND audio_version=?',(recording_id,audio_version)).fetchone()
    if match is None or audio_version!=synthetic_audio_sha(recording_id,match[0]):raise ValueError('unapproved synthetic audio version')
    key=(recording_id,audio_version,model_id,strategy,segmentation_version)
    db.execute('INSERT OR IGNORE INTO web_wave_rehearsal_vectors VALUES(?,?,?,?,?,?)',(*key,body))
    if db.execute('SELECT vector FROM web_wave_rehearsal_vectors WHERE (recording_id,audio_version,model_id,strategy,segmentation_version)=(?,?,?,?,?)',key).fetchone()[0]!=body:
        raise ValueError('conflicting vector replay')
    return True
