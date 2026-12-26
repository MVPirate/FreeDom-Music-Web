"""Operator-only, isolated one-owner reviewed favorites metadata import.

No production access, paths, source URLs, audio bytes, history or tariff writes.
Only a separately reviewed sanitized manifest and an already verified staging owner.
"""
from __future__ import annotations
import argparse, hashlib, json, os, re, secrets
from pathlib import Path
from pydantic import BaseModel,ConfigDict,Field,field_validator
from web_stage.staging import StagingConfig
from web_stage.store import connect
from web_stage.library_data import require_stage

class Item(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    source_id:str=Field(pattern=r'^owner-like:[0-9a-f]{64}$')
    title:str=Field(min_length=1,max_length=512)
    artist:str=Field(min_length=1,max_length=512)
    duration_ms:int|None=Field(ge=1,le=86400000)
    audio_available:bool
    @field_validator('title','artist')
    @classmethod
    def safe_text(cls,v):
        if not v.strip() or re.search(r'://|[\x00-\x1f\x7f]',v):raise ValueError('unsafe metadata text')
        return v
class Manifest(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    schema_version:int=Field(ge=1,le=1)
    items:list[Item]=Field(min_length=1,max_length=2000)


def _hash(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()

def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS web_owner_pilot(owner_telegram_id INTEGER NOT NULL, owner_uid INTEGER NOT NULL, batch_id TEXT NOT NULL)''')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS web_owner_pilot_singleton ON web_owner_pilot((1))')
    db.execute('''CREATE TABLE IF NOT EXISTS web_owner_likes_map(source_id TEXT PRIMARY KEY, track_id INTEGER UNIQUE NOT NULL, audio_available INTEGER NOT NULL, fingerprint TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS web_owner_likes_journal(batch_id TEXT PRIMARY KEY, manifest_digest TEXT NOT NULL, item_count INTEGER NOT NULL, audio_count INTEGER NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS web_owner_likes_rows(track_id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL, track_fingerprint TEXT NOT NULL)''')

def _config(config):
    if not isinstance(config,StagingConfig) or len(config.allowed_ids)!=1 or config.admin_ids!=config.allowed_ids:
        raise ValueError('verified singleton staging owner configuration required')
    return config.verify_files(),next(iter(config.allowed_ids))

def _owner(db,tid):
    # Account must have already been admitted via the service's verified login.
    # Never create an account from an operator-supplied identity.
    row=db.execute('''SELECT u.id FROM users u JOIN web_access a ON a.uid=u.id
        JOIN beta_admission b ON b.telegram_id=u.telegram_id
        WHERE u.telegram_id=? AND a.blocked=0 AND b.admitted_at IS NOT NULL''',(tid,)).fetchone()
    if row is None:raise ValueError('owner must first sign in to staging')
    return row[0]

def _track_hash(db,track_id):
    row=db.execute('SELECT * FROM tracks WHERE id=?',(track_id,)).fetchone()
    if row is None:raise ValueError('imported track missing')
    return _hash(dict(row))

def _manifest_digest(items):
    # Preserve playlist/favorites order supplied by reviewed projection.
    return _hash([i.model_dump() for i in items])

def _mapping(db):
    return [{'source_id':r[0],'track_id':r[1],'audio_available':bool(r[2])} for r in db.execute('SELECT source_id,track_id,audio_available FROM web_owner_likes_map ORDER BY track_id')]

def _validate(manifest,expected_count,expected_audio):
    items=manifest.items;ids=[i.source_id for i in items]
    if len(items)!=expected_count or sum(i.audio_available for i in items)!=expected_audio:
        raise ValueError('manifest count differs from reviewed owner pilot')
    if len(set(ids))!=len(ids):raise ValueError('duplicate opaque source identity')
    if any(i.audio_available and i.duration_ms is None for i in items):raise ValueError('audio-backed card requires reviewed duration')
    return items

def import_owner_likes(config,manifest,*,dry_run=True,expected_count=876,expected_audio=864):
    path,tid=_config(config);items=_validate(manifest,expected_count,expected_audio);digest=_manifest_digest(items)
    with connect(path) as db:
        require_stage(db,'staging');db.execute('BEGIN IMMEDIATE');uid=_owner(db,tid)
        try:
            _schema(db)
            markers=db.execute('SELECT owner_telegram_id,owner_uid,batch_id FROM web_owner_pilot').fetchall()
            if markers:
                if len(markers)!=1 or tuple(markers[0])[:2]!=(tid,uid):raise ValueError('owner pilot scope mismatch')
                batch=markers[0]['batch_id']
                journal=db.execute('SELECT manifest_digest,item_count,audio_count FROM web_owner_likes_journal WHERE batch_id=?',(batch,)).fetchone()
                if journal is None or tuple(journal)!=(digest,expected_count,expected_audio):raise ValueError('different owner pilot manifest: rollback or separate approval required')
                mapping=_mapping(db)
                if len(mapping)!=expected_count:raise ValueError('existing owner pilot mapping incomplete')
                for item,entry in zip(items,mapping):
                    row=db.execute('''SELECT m.fingerprint,t.uploaded_by,t.import_source FROM web_owner_likes_map m JOIN tracks t ON t.id=m.track_id WHERE m.source_id=? AND m.track_id=?''',(item.source_id,entry['track_id'])).fetchone()
                    if row is None or tuple(row)!=(_hash(item.model_dump()),uid,'web_local') or entry['source_id']!=item.source_id or entry['audio_available']!=item.audio_available:
                        raise ValueError('existing owner pilot mapping changed')
                liked=db.execute('SELECT count(*) FROM likes l JOIN web_owner_likes_map m ON m.track_id=l.track_id WHERE l.user_id=?',(uid,)).fetchone()[0]
                # Preserve subsequent user unlikes or other account changes; rerun is read-only.
                return {'batch_id':batch,'added':0,'items':len(mapping),'audio_available':expected_audio,'unavailable':expected_count-expected_audio,'currently_liked':liked,'dry_run':dry_run},mapping
            if any(db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone() for table in ('web_owner_likes_map','web_owner_likes_journal','web_owner_likes_rows')):
                raise ValueError('orphaned pilot tables: abort')
            batch=secrets.token_urlsafe(18)
            db.execute('INSERT INTO web_owner_pilot VALUES(?,?,?)',(tid,uid,batch))
            db.execute('INSERT INTO web_owner_likes_journal VALUES(?,?,?,?)',(batch,digest,expected_count,expected_audio))
            # Canonical existing likes table. No unrelated or derived playlist edits;
            # pre-existing favorites remain in their exact state and relative order.
            cols={r[1] for r in db.execute('PRAGMA table_info(likes)')}
            pos=db.execute('SELECT coalesce(max(position)+1,0) FROM likes WHERE user_id=?',(uid,)).fetchone()[0] if 'position' in cols else None
            for item in items:
                duration=None if item.duration_ms is None else max(1,round(item.duration_ms/1000))
                track_id=db.execute("INSERT INTO tracks(title,artist,duration,status,import_source,uploaded_by) VALUES(?,?,?,'approved','web_local',?)",(item.title,item.artist,duration,uid)).lastrowid
                if not 0<track_id<1_000_000_000:raise ValueError('invalid owner pilot track namespace')
                db.execute('INSERT INTO web_owner_likes_map VALUES(?,?,?,?)',(item.source_id,track_id,int(item.audio_available),_hash(item.model_dump())))
                db.execute('INSERT INTO web_owner_likes_rows VALUES(?,?,?)',(track_id,batch,_track_hash(db,track_id)))
                if pos is None:db.execute('INSERT INTO likes(user_id,track_id) VALUES(?,?)',(uid,track_id))
                else:
                    db.execute('INSERT INTO likes(user_id,track_id,position) VALUES(?,?,?)',(uid,track_id,pos));pos+=1
            mapping=_mapping(db)
            return {'batch_id':batch,'added':len(mapping),'items':len(mapping),'audio_available':expected_audio,'unavailable':expected_count-expected_audio,'currently_liked':len(mapping),'dry_run':dry_run},mapping
        finally:
            if dry_run:db.rollback()

def rollback_owner_likes(config,*,batch_id,dry_run=True):
    """Explicit maintenance rollback; refuse if user created new dependencies."""
    path,tid=_config(config)
    with connect(path) as db:
        require_stage(db,'staging');db.execute('BEGIN IMMEDIATE');uid=_owner(db,tid)
        try:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_owner_pilot'").fetchone():raise ValueError('owner pilot not installed')
            marker=db.execute('SELECT owner_telegram_id,owner_uid,batch_id FROM web_owner_pilot').fetchall()
            if len(marker)!=1 or tuple(marker[0])!=(tid,uid,batch_id):raise ValueError('owner pilot rollback scope mismatch')
            ids=[dict(r) for r in db.execute('SELECT * FROM web_owner_likes_rows WHERE batch_id=?',(batch_id,))]
            journal=db.execute('SELECT item_count FROM web_owner_likes_journal WHERE batch_id=?',(batch_id,)).fetchone()
            if journal is None or len(ids)!=journal[0] or len(_mapping(db))!=len(ids):raise ValueError('pilot journal incomplete')
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            refs={'playlist_tracks':'track_id','track_listen_history':'track_id','web_plays':'tid','web_dislikes':'tid','artist_catalog_tracks':'track_id','yandex_recordings':'track_id','vk_catalog_entries':'track_id','web_catalog_recordings':'track_id'}
            for row in ids:
                track_id=row['track_id']
                if _track_hash(db,track_id)!=row['track_fingerprint']:raise ValueError('imported track changed; rollback refused')
                if db.execute('SELECT 1 FROM likes WHERE track_id=? AND user_id!=?',(track_id,uid)).fetchone():raise ValueError('other account reference; rollback refused')
                for table,col in refs.items():
                    if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE {col}=? LIMIT 1',(track_id,)).fetchone():raise ValueError('new user/catalogue dependency; rollback refused')
                if 'web_import_jobs' in tables and db.execute('SELECT 1 FROM web_import_jobs j,json_each(j.track_ids) e WHERE e.value=? LIMIT 1',(track_id,)).fetchone():raise ValueError('new import dependency; rollback refused')
            for row in ids:
                track_id=row['track_id']
                db.execute('DELETE FROM likes WHERE user_id=? AND track_id=?',(uid,track_id))
                db.execute('DELETE FROM web_owner_likes_map WHERE track_id=?',(track_id,))
                db.execute('DELETE FROM web_owner_likes_rows WHERE track_id=? AND batch_id=?',(track_id,batch_id))
                db.execute('DELETE FROM tracks WHERE id=? AND uploaded_by=? AND import_source=\'web_local\'',(track_id,uid))
            db.execute('DELETE FROM web_owner_likes_journal WHERE batch_id=?',(batch_id,))
            db.execute('DELETE FROM web_owner_pilot WHERE batch_id=? AND owner_uid=?',(batch_id,uid))
            return {'batch_id':batch_id,'removed':len(ids),'dry_run':dry_run}
        finally:
            if dry_run:db.rollback()

def _private_file(config,path,*,existing):
    p=Path(path)
    if not p.is_absolute() or p.resolve()!=p or p.parent!=config.data_dir or p.suffix.lower()!='.json':raise ValueError('explicit JSON in dedicated staging data directory required')
    if p.exists():
        stat=p.stat()
        if not p.is_file() or stat.st_nlink!=1 or (os.name!='nt' and stat.st_mode&0o077):raise ValueError('private regular JSON required')
        if stat.st_size>2*1024*1024:raise ValueError('manifest too large')
    elif existing:raise ValueError('manifest absent')
    return p

def write_mapping(config,path,mapping):
    # This file never leaves the server. Safe repeat after crash; no clobbering.
    path=_private_file(config,path,existing=False);body=json.dumps({'schema_version':1,'items':mapping},ensure_ascii=False,separators=(',',':')).encode('utf-8')
    if path.exists():
        if path.read_bytes()!=body:raise ValueError('mapping output exists with different contents')
        return
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as f:f.write(body);f.flush();os.fsync(f.fileno())

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest');parser.add_argument('--mapping-out');parser.add_argument('--rollback-batch')
    parser.add_argument('--apply',action='store_true',help='explicitly commit reviewed owner-only operation; otherwise dry run')
    args=parser.parse_args();cfg=StagingConfig.from_env()
    if args.rollback_batch:
        if args.manifest or args.mapping_out:parser.error('rollback is separate from import')
        report=rollback_owner_likes(cfg,batch_id=args.rollback_batch,dry_run=not args.apply)
    else:
        if not args.manifest:parser.error('manifest required')
        if args.apply and not args.mapping_out:parser.error('server-only mapping output required for commit')
        if args.mapping_out:
            _private_file(cfg,args.mapping_out,existing=False)
            if Path(args.mapping_out)==Path(args.manifest):parser.error('mapping output must differ from input')
        manifest=Manifest.model_validate_json(_private_file(cfg,args.manifest,existing=True).read_bytes())
        report,mapping=import_owner_likes(cfg,manifest,dry_run=not args.apply)
        if args.apply:write_mapping(cfg,args.mapping_out,mapping)
    print(json.dumps(report,separators=(',',':')))

if __name__=='__main__':main()
