"""Offline, explicitly supplied metadata manifest loader for isolated stage catalog.

No production reader, audio resolution, URL ingestion, credentials or user data.
The caller must review and authorize each real metadata manifest before import.
"""
from __future__ import annotations
import hashlib, json, re, sqlite3, time
from collections import Counter
from web_stage.catalog_transactions import Journal, initialize as init_journal, rollback as rollback_rows
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field, field_validator
from web_stage.store import connect
from web_stage.library_data import require_stage, validate_cover
from fastapi import HTTPException
from backend.artist_catalog_store import metadata_key

ID = Annotated[str, Field(min_length=1,max_length=96,pattern=r'^[A-Za-z0-9._:-]+$')]
Name = Annotated[str, Field(min_length=1,max_length=240)]

class Strict(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    @field_validator('*',mode='before')
    @classmethod
    def no_url_or_control(cls,v,info):
        if isinstance(v,str) and info.field_name != 'cover' and (re.search(r'://|[\x00-\x1f\x7f]',v) or not v.strip()):
            raise ValueError('invalid metadata string')
        return v

class Artist(Strict):
    id:ID; name:Name
class Album(Strict):
    id:ID; artist_id:ID; title:Name
    year:int|None=Field(default=None,ge=1850,le=2100)
    release_type:str=Field(default='album',pattern=r'^(album|single|ep|compilation|live)$')
    cover:str|None=Field(default=None,max_length=1500000)
class Recording(Strict):
    recording_id:ID; version_id:ID; source_id:ID; title:Name; artist_id:ID
    duration_ms:int=Field(ge=1,le=86400000)
    version_label:Name='original'
    credits:list[ID]=Field(default_factory=list,max_length=20)
class Membership(Strict):
    album_id:ID; recording_id:ID; version_id:ID
    disc:int=Field(default=1,ge=1,le=100); position:int=Field(ge=1,le=10000)
class CatalogManifest(Strict):
    schema_version:int=Field(ge=1,le=1)
    synthetic:bool
    artists:list[Artist]=Field(max_length=100000)
    albums:list[Album]=Field(max_length=200000)
    recordings:list[Recording]=Field(max_length=250000)
    memberships:list[Membership]=Field(max_length=500000)

SCHEMA="""
CREATE TABLE IF NOT EXISTS web_catalog_recordings(
 track_id INTEGER PRIMARY KEY REFERENCES tracks(id), recording_id TEXT NOT NULL,
 version_id TEXT NOT NULL, version_label TEXT NOT NULL, source_id TEXT NOT NULL UNIQUE,
 fingerprint TEXT NOT NULL, UNIQUE(recording_id,version_id));
CREATE INDEX IF NOT EXISTS web_catalog_recording_version ON web_catalog_recordings(recording_id,version_id);
"""

def initialize(db):
    for statement in SCHEMA.split(";"):
        if statement.strip():db.execute(statement)
    init_journal(db)

def metadata_for_track(db,tid):
    try:r=db.execute("SELECT recording_id,version_id,version_label FROM web_catalog_recordings WHERE track_id=?",(tid,)).fetchone()
    except sqlite3.OperationalError as ex:
        if 'no such table' not in str(ex):raise
        return {}
    return dict(r) if r else {}

def _unique(values,key):
    out={}
    for value in values:
        k=key(value)
        if k in out:raise ValueError('duplicate manifest identity')
        out[k]=value
    return out

def _guard_path(path, mode):
    if mode not in ('staging','preview'):raise ValueError('unsupported metadata mode')
    if path.resolve()!=path or not path.is_file() or path.stat().st_nlink!=1:raise RuntimeError('unsafe catalogue database path')
    if mode=='staging':
        from web_stage.staging import _MARKER,_MARKER_TEXT,_safe_file
        marker=path.parent/_MARKER
        _safe_file(path);_safe_file(marker)
        if path.name!='staging.sqlite3' or not marker.is_file() or marker.read_text(encoding='utf-8')!=_MARKER_TEXT:
            raise RuntimeError('dedicated stage marker required')

def _validate(manifest):
    artists=_unique(manifest.artists,lambda a:a.id)
    albums=_unique(manifest.albums,lambda a:a.id)
    versions=_unique(manifest.recordings,lambda r:(r.recording_id,r.version_id))
    _unique(manifest.recordings,lambda r:r.source_id)
    _unique(manifest.memberships,lambda m:(m.album_id,m.disc,m.position))
    # Names are existing artist-page keys. Never silently merge distinct source identities.
    _unique(manifest.artists,lambda a:metadata_key(a.name))
    for album in albums.values():
        if album.artist_id not in artists:raise ValueError('unknown album artist')
        if album.cover:validate_cover(album.cover)
    for r in versions.values():
        if r.artist_id not in artists or any(c not in artists for c in r.credits):raise ValueError('unknown recording artist')
    for m in manifest.memberships:
        if m.album_id not in albums or (m.recording_id,m.version_id) not in versions:raise ValueError('unknown membership')
    return artists,albums,versions

def _apply(db,manifest,validated):
    artists,albums,versions=validated
    digest=hashlib.sha256(manifest.model_dump_json().encode()).hexdigest()
    journal=Journal(db,digest)
    for a in artists.values():
        key=metadata_key(a.name)
        created=db.execute("INSERT OR IGNORE INTO artist_catalog_bindings(artist_key,artist_name,yandex_artist_id,yandex_artist_name,updated_at,attempted_at) VALUES(?,?,?,?,0,0)",(key,a.name,a.id,a.name))
        if created.rowcount:journal.record('artist_catalog_bindings',(key,))
        row=db.execute("SELECT artist_name,yandex_artist_id FROM artist_catalog_bindings WHERE artist_key=?",(key,)).fetchone()
        if row is None or tuple(row)!=(a.name,a.id):raise ValueError('artist binding conflict')
    for a in albums.values():
        key=metadata_key(artists[a.artist_id].name)
        cover=mime=None
        if a.cover:
            import base64
            header,value=a.cover.split(',',1); cover=base64.b64decode(value); mime=header[5:-7]
        created=db.execute("INSERT OR IGNORE INTO artist_catalog_albums(artist_key,album_id,title,year,release_type,cover,cover_mime) VALUES(?,?,?,?,?,?,?)",(key,a.id,a.title,a.year,a.release_type,cover,mime))
        if created.rowcount:journal.record('artist_catalog_albums',(key,a.id))
        row=db.execute("SELECT title,year,release_type,cover,cover_mime FROM artist_catalog_albums WHERE artist_key=? AND album_id=?",(key,a.id)).fetchone()
        if tuple(row)!=(a.title,a.year,a.release_type,cover,mime):raise ValueError('album binding conflict')
    ids={}; added=0
    for key,r in versions.items():
        fingerprint=hashlib.sha256(r.model_dump_json().encode()).hexdigest()
        existing=db.execute("SELECT track_id,fingerprint FROM web_catalog_recordings WHERE recording_id=? AND version_id=?",key).fetchone()
        if existing:
            if existing['fingerprint']!=fingerprint:raise ValueError('recording version conflict')
            ids[key]=existing['track_id'];continue
        if db.execute("SELECT 1 FROM yandex_recordings WHERE source_id=?",(r.source_id,)).fetchone():raise ValueError('source identity conflict')
        name=artists[r.artist_id].name
        tid=db.execute("INSERT INTO tracks(title,artist,duration,status,import_source) VALUES(?,?,?,'approved','staging_metadata')",(r.title,name,max(1,round(r.duration_ms/1000)))).lastrowid
        if tid>=1000000000:raise ValueError('catalog ID exceeds global namespace')
        journal.record('tracks',(tid,))
        ids[key]=tid;added+=1
        db.execute("INSERT INTO web_catalog_recordings VALUES(?,?,?,?,?,?)",(tid,*key,r.version_label,r.source_id,fingerprint))
        journal.record('web_catalog_recordings',(tid,))
        credits=[(c,artists[c].name) for c in dict.fromkeys([r.artist_id,*r.credits])]
        db.execute("INSERT INTO yandex_recordings(source_id,track_id,title,duration_ms,credits) VALUES(?,?,?,?,?)",(r.source_id,tid,r.title,r.duration_ms,json.dumps(credits,ensure_ascii=False)))
        journal.record('yandex_recordings',(r.source_id,))
    for m in manifest.memberships:
        a=albums[m.album_id];r=versions[(m.recording_id,m.version_id)];tid=ids[(m.recording_id,m.version_id)]
        key=metadata_key(artists[a.artist_id].name);name=artists[r.artist_id].name
        created=db.execute("INSERT OR IGNORE INTO artist_catalog_tracks(artist_key,album_id,disc,position,yandex_track_id,title,artist,duration_ms,track_id) VALUES(?,?,?,?,?,?,?,?,?)",(key,a.id,m.disc,m.position,r.source_id,r.title,name,r.duration_ms,tid))
        if created.rowcount:journal.record('artist_catalog_tracks',(key,a.id,m.disc,m.position))
        same=db.execute("SELECT track_id,yandex_track_id FROM artist_catalog_tracks WHERE artist_key=? AND album_id=? AND disc=? AND position=?",(key,a.id,m.disc,m.position)).fetchone()
        if tuple(same)!=(tid,r.source_id):raise ValueError('release membership conflict')
        created=db.execute("INSERT OR IGNORE INTO yandex_recording_releases(source_id,album_id,title) VALUES(?,?,?)",(r.source_id,a.id,a.title))
        if created.rowcount:journal.record('yandex_recording_releases',(r.source_id,a.id))
    # Do not publish any source URL/file path, or pretend metadata is playable.
    return {'synthetic':manifest.synthetic,'recordings':len(versions),'added':added,'albums':len(albums),'artists':len(artists),'memberships':len(manifest.memberships),'batch_id':journal.finish(),'duplicates':len(versions)-added}


def load(path, manifest:CatalogManifest, *, mode='staging', approved=False):
    _guard_path(path,mode)
    if not manifest.synthetic and (mode!='staging' or approved is not True):raise ValueError('reviewed real metadata requires explicit staging approval')
    validated=_validate(manifest)
    with connect(path) as db:
        require_stage(db,mode)
        db.execute('BEGIN IMMEDIATE'); initialize(db)
        return _apply(db,manifest,validated)


def _existing_conflicts(db,manifest,validated):
    """Count conflicting proposed entity rows without mutating catalogue data."""
    artists,albums,versions=validated;bad=Counter()
    for a in artists.values():
        key=metadata_key(a.name)
        rows=db.execute("SELECT artist_key,artist_name,yandex_artist_id FROM artist_catalog_bindings WHERE artist_key=? OR yandex_artist_id=?",(key,a.id)).fetchall()
        if any(tuple(row)!=(key,a.name,a.id) for row in rows):bad['artists']+=1
    for a in albums.values():
        key=metadata_key(artists[a.artist_id].name)
        cover=mime=None
        if a.cover:
            import base64
            header,value=a.cover.split(',',1);cover=base64.b64decode(value);mime=header[5:-7]
        row=db.execute("SELECT title,year,release_type,cover,cover_mime FROM artist_catalog_albums WHERE artist_key=? AND album_id=?",(key,a.id)).fetchone()
        if row and tuple(row)!=(a.title,a.year,a.release_type,cover,mime):bad['albums']+=1
    old_ids={}
    for key,r in versions.items():
        existing=db.execute("SELECT track_id,fingerprint,source_id FROM web_catalog_recordings WHERE recording_id=? AND version_id=?",key).fetchone()
        if existing:
            old_ids[key]=existing['track_id']
            if existing['fingerprint']!=hashlib.sha256(r.model_dump_json().encode()).hexdigest():bad['recordings']+=1
        elif db.execute("SELECT 1 FROM yandex_recordings WHERE source_id=?",(r.source_id,)).fetchone() or db.execute("SELECT 1 FROM web_catalog_recordings WHERE source_id=?",(r.source_id,)).fetchone():bad['recordings']+=1
    for m in manifest.memberships:
        a=albums[m.album_id];r=versions[(m.recording_id,m.version_id)]
        key=metadata_key(artists[a.artist_id].name)
        row=db.execute("SELECT track_id,yandex_track_id FROM artist_catalog_tracks WHERE artist_key=? AND album_id=? AND disc=? AND position=?",(key,a.id,m.disc,m.position)).fetchone()
        if row and tuple(row)!=(old_ids.get((m.recording_id,m.version_id)),r.source_id):bad['memberships']+=1
    return bad,old_ids

def dry_run(path,manifest:CatalogManifest,*,mode='staging',authorized_ids=()):
    """Run exact loader in a rolled-back transaction. Never commits schema or data.

    This reports actual conflict-free transferability for the supplied manifest;
    on conflicting existing bindings the transaction rejects at first conflict,
    so conflicts is a lower bound and conflicts_complete is false.
    """
    _guard_path(path,mode)
    artist_ids={a.id for a in manifest.artists};album_ids={a.id for a in manifest.albums}
    version_ids={(r.recording_id,r.version_id) for r in manifest.recordings}
    duplicate_keys=sum(len(v)-len(set(v)) for v in ([a.id for a in manifest.artists],[a.id for a in manifest.albums],[(r.recording_id,r.version_id) for r in manifest.recordings],[r.source_id for r in manifest.recordings],[(m.album_id,m.disc,m.position) for m in manifest.memberships],[metadata_key(a.name) for a in manifest.artists]))
    conflicts=sum(a.artist_id not in artist_ids for a in manifest.albums)+sum(r.artist_id not in artist_ids or any(c not in artist_ids for c in r.credits) for r in manifest.recordings)+sum(m.album_id not in album_ids or (m.recording_id,m.version_id) not in version_ids for m in manifest.memberships)
    covered={a.id for a in manifest.albums if a.cover}
    covered_version={(m.recording_id,m.version_id) for m in manifest.memberships if m.album_id in covered}
    report={'recordings':len(manifest.recordings),'artists':len(manifest.artists),'albums':len(manifest.albums),'memberships':len(manifest.memberships),'missing_cover':len(version_ids-covered_version),'without_audio':len(version_ids),'duplicates':duplicate_keys,'conflicts':conflicts,'conflicts_complete':True,'transferable':0,'estimated_db_bytes':path.stat().st_size,'estimated_seconds':0.0,'synthetic':manifest.synthetic}
    if conflicts or duplicate_keys:
        report['conflicts']+=duplicate_keys
        return report
    t=time.perf_counter()
    with connect(path) as db:
        require_stage(db,mode)
        db.execute('BEGIN IMMEDIATE')
        try:
            initialize(db)
            validated=_validate(manifest)
            bad,old_ids=_existing_conflicts(db,manifest,validated)
            available=set(authorized_ids)
            report['without_audio']=len(version_ids)-sum(tid in available for tid in old_ids.values())
            if bad:
                report.update(conflicts=sum(bad.values()),conflict_categories=dict(bad),duplicates=len(old_ids))
                return report
            result=_apply(db,manifest,validated)
            report.update(transferable=result['added'],duplicates=result['duplicates'])
            report['estimated_db_bytes']=db.execute('PRAGMA page_count').fetchone()[0]*db.execute('PRAGMA page_size').fetchone()[0]
        except (ValueError,sqlite3.IntegrityError,HTTPException) as ex:
            report.update(conflicts=1,conflicts_complete=False,conflict_reason=str(ex)[:160])
        finally:
            db.rollback()
            report['estimated_seconds']=round(time.perf_counter()-t,3)
    report['estimated_seconds']=round(time.perf_counter()-t,3)
    return report


def rollback_batch(path,batch_id,*,mode='staging',approved=False):
    _guard_path(path,mode)
    if mode=='staging' and approved is not True:raise ValueError('explicit isolated rollback approval required')
    with connect(path) as db:
        require_stage(db,mode)
        db.execute('BEGIN IMMEDIATE');initialize(db)
        return rollback_rows(db,batch_id)
