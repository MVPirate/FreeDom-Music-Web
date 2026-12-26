"""Isolated synthetic import job adapter; external provider parsing is never invoked."""
import json,re,time,secrets,threading,sqlite3
from hashlib import sha256
from urllib.parse import urlsplit,parse_qs
from fastapi import Request, HTTPException, BackgroundTasks
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from web_stage.store import connect
from web_stage.library_data import new_playlist,playlist,add_tracks,denied
PREFIX="/api/web/data/imports"
SCHEMA="""
CREATE TABLE IF NOT EXISTS web_import_jobs(id TEXT PRIMARY KEY,uid INTEGER NOT NULL,provider TEXT NOT NULL,title TEXT NOT NULL,total INTEGER NOT NULL,track_ids TEXT NOT NULL,status TEXT NOT NULL,playlist_id INTEGER,added INTEGER DEFAULT 0,duplicates INTEGER DEFAULT 0,not_found INTEGER DEFAULT 0,review INTEGER DEFAULT 0,errors INTEGER DEFAULT 0,cursor INTEGER DEFAULT 0,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS web_import_jobs_uid ON web_import_jobs(uid,created DESC)
"""
def init(path,mode="preview"):
    with connect(path) as db:
        marker="web_staging" if mode=="staging" else "web_synthetic"
        if not db.execute(f"SELECT version FROM {marker}").fetchone():raise RuntimeError("Not an isolated database")
        if mode=="staging" and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_synthetic'").fetchone():raise RuntimeError("Synthetic import state forbidden in staging")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        columns={r["name"] for r in db.execute("PRAGMA table_info(web_import_jobs)")}
        for column,kind in (("synthetic","INTEGER NOT NULL DEFAULT 1"),("source_key","TEXT"),("preview_json","TEXT"),("lease_token","TEXT"),("lease_until","REAL NOT NULL DEFAULT 0"),("start_key","TEXT")):
            if column not in columns:db.execute(f"ALTER TABLE web_import_jobs ADD COLUMN {column} {kind}")

def valid_url(provider,url):
    # Existing provider identifier/host behavior is retained; no fetch/parse of live playlists.
    try:
        p=urlsplit(url)
        if p.scheme!="https" or p.username or p.password or p.port not in (None,443):return False
        from backend.parser import is_yandex_import_url,is_vk_import_url
        return is_yandex_import_url(url) if provider=="yandex" else is_vk_import_url(url)
    except ValueError:return False

def fixture(provider,url):
    """Provider boundary: local preview only; no network credentials or external I/O."""
    if not valid_url(provider,url):denied(422,"invalid_provider_playlist_url")
    parsed=urlsplit(url)
    designated=(provider=="yandex" and parsed.hostname=="music.yandex.ru" and parsed.path.rstrip("/")=="/users/demo/playlists/1") or (provider=="vk" and parsed.hostname=="vk.com" and parsed.path.rstrip("/")=="/music/playlist/0_1")
    if not designated or parsed.fragment or set(parse_qs(parsed.query))-{"fixture_count"}:
        denied(503,"external_import_unconfigured")
    # Explicit fixture count parameter allows synthetic large playlist tests.
    try: count=int(parse_qs(urlsplit(url).query).get("fixture_count",["5"])[0])
    except ValueError:denied(422,"invalid_fixture_count")
    if not 1<=count<=10000:denied(422,"invalid_fixture_count")
    return [101+i%5 for i in range(count)]
class LegacyImportAdapter:
    """Prepared boundary to actual Mini App import methods, disabled by default.

    A future isolated staging composition must explicitly inject this adapter after
    configuring authorized providers and a separate worker; no legacy worker gets
    started by importing this module or installing local preview routes.
    """
    def __init__(self,path,*,authorized=False,service=None,canceller=None):
        self.path=path
        self.authorized=authorized
        self.service=service
        self.canceller=canceller

    def _checked(self):
        from pathlib import Path
        from web_stage import database
        if not self.authorized or Path(database.DB_PATH).resolve()!=self.path.resolve():
            denied(503,"external_import_unconfigured")
        with connect(self.path) as db:
            if not db.execute("SELECT version FROM web_synthetic").fetchone():denied(503,"import_isolation")
        if self.service is None:
            from backend import mini_playlist_import
            self.service=mini_playlist_import
        if self.canceller is None:
            from backend import beta_import
            self.canceller=beta_import.cancel
        return self.service

    async def preview(self,uid,provider,url):
        if not valid_url(provider,url):denied(422,"invalid_provider_playlist_url")
        return await self._checked().preview(uid,url)

    async def start(self,uid,id,pid,title):
        svc=self._checked()
        if pid is not None:
            with connect(self.path) as db:playlist(db,uid,pid,True)
        return await svc.start(uid,id,pid,title,report_existing=True)

    async def status(self,uid,id=None):
        return await self._checked().statuses(uid,id)

    async def cancel(self,uid,id):
        self._checked()
        if not await self.canceller(uid,id):denied()
        return await self.service.statuses(uid,id)

def result(row):
    return {**{k:row[k] for k in ("id","title","total","status","playlist_id","added","duplicates","not_found","review","errors","provider")},"cover":None,"synthetic":bool(row["synthetic"]),"processed":row["cursor"],"preview_tracks":[{k:v for k,v in item.items() if k!="source_id"} for item in json.loads(row["preview_json"] or "[]")]}
def find(db,uid,id):
    row=db.execute("SELECT * FROM web_import_jobs WHERE uid=? AND id=?",(uid,id)).fetchone()
    if not row:denied()
    return row
# Persistent lease is the authority across processes; registry only avoids redundant
# threads locally. A short immediate transaction fences each batch against expiry,
# cancellation, or a replacement worker. Cursor and playlist writes commit together.
LEASE_SECONDS=30
_active_jobs=set()
_active_jobs_lock=threading.Lock()

def claim(path,uid,id):
    token=secrets.token_urlsafe(24);now=time.time()
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        find(db,uid,id)
        changed=db.execute("""UPDATE web_import_jobs SET lease_token=?,lease_until=?
          WHERE uid=? AND id=? AND status='running' AND (lease_token IS NULL OR lease_until<=?)""",(token,now+LEASE_SECONDS,uid,id,now)).rowcount
    return token if changed else None

def release(path,uid,id,token):
    with connect(path) as db:
        db.execute("UPDATE web_import_jobs SET lease_token=NULL,lease_until=0 WHERE uid=? AND id=? AND lease_token=?",(uid,id,token))

def process(path,uid,id):
    key=(path.resolve(),uid,id)
    with _active_jobs_lock:
        if key in _active_jobs:return
        _active_jobs.add(key)
    token=None
    try:
        token=claim(path,uid,id)
        if token:_process_batches(path,uid,id,token)
    except sqlite3.OperationalError:
        # A busy/unavailable DB is resumable, not proof of completion. Poll/restart
        # obtains the durable cursor once the lease expires or is released.
        pass
    finally:
        if token:
            try:release(path,uid,id,token)
            except sqlite3.OperationalError:pass
        with _active_jobs_lock:_active_jobs.discard(key)

def _process_batches(path,uid,id,token):
    while True:
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE");row=find(db,uid,id);now=time.time()
            if row["status"]!="running" or row["lease_token"]!=token or row["lease_until"]<=now:return
            ids=json.loads(row["track_ids"]);batch=ids[row["cursor"]:row["cursor"]+100]
            # Renew under the write lock before touching membership; another worker
            # cannot claim while this transaction owns the lock, even on clock expiry.
            db.execute("UPDATE web_import_jobs SET lease_until=? WHERE uid=? AND id=? AND lease_token=?",(now+LEASE_SECONDS,uid,id,token))
            added=dups=missing=errors=0
            reviewed=json.loads(row["preview_json"] or "[]")
            for ordinal,tid in enumerate(batch,row["cursor"]):
                # Revalidate previously approved exact metadata immediately before adding.
                # Legacy stage4 jobs without source_id retain prior persisted match.
                if tid is not None and not row["synthetic"] and ordinal<len(reviewed) and reviewed[ordinal].get("source_id"):
                    from web_stage.approved_import import match_item
                    current,_=match_item(db,row["provider"],reviewed[ordinal])
                    if current!=tid:tid=None
                if tid is None:missing+=1;continue
                try:
                    n=add_tracks(db,uid,row["playlist_id"],[tid]);added+=n;dups+=1-n
                except HTTPException as e:
                    if e.status_code==404:missing+=1
                    else:errors+=1
            cursor=row["cursor"]+len(batch)
            complete=cursor>=len(ids)
            db.execute("""UPDATE web_import_jobs SET cursor=?,added=added+?,duplicates=duplicates+?,not_found=not_found+?,errors=errors+?,status=?,lease_token=?,lease_until=?
              WHERE uid=? AND id=? AND status='running' AND lease_token=?""",(cursor,added,dups,missing,errors,"completed" if complete else "running",None if complete else token,0 if complete else time.time()+LEASE_SECONDS,uid,id,token))
            if complete:return
        time.sleep(.025)
class Preview(BaseModel):
    model_config=ConfigDict(extra="forbid")
    provider:Literal["yandex","vk"];url:str=Field(max_length=1000)
class Start(BaseModel):
    model_config=ConfigDict(extra="forbid")
    preview_id:str=Field(max_length=96);playlist_id:int|None=None;title:str|None=Field(default=None,min_length=1,max_length=120)
def install(app,path,identity,check,mode="preview",import_source=None):
    init(path,mode)
    if mode=="staging":
        from web_stage.approved_import import ApprovedPlaylistSource
        import_source=import_source or ApprovedPlaylistSource.load(path)
        if import_source.path!=path:raise RuntimeError("import source database mismatch")
    def user(req,db):return identity(req,db)[0]["id"]
    def begin(req,db):db.execute("BEGIN IMMEDIATE");return user(req,db)
    @app.post(PREFIX+"/preview")
    def preview(req:Request,body:Preview):
        with connect(path) as db:
            uid=begin(req,db)
            if mode=="preview":
                ids=fixture(body.provider,body.url);title="Demo playlist ("+body.provider+")"
                source_key=None;items=[];synthetic=1
            elif mode=="staging":
                if not valid_url(body.provider,body.url):denied(422,"invalid_provider_playlist_url")
                approved=import_source.preview(body.provider,body.url,db)
                ids=approved["ids"];title=approved["title"];source_key=approved["source_key"];items=approved["items"];synthetic=0
                existing=db.execute("SELECT * FROM web_import_jobs WHERE uid=? AND source_key=? ORDER BY created DESC LIMIT 1",(uid,source_key)).fetchone()
                if existing:return result(existing)
            else:denied(503,"external_import_unconfigured")
            id=secrets.token_urlsafe(18)
            review=sum(1 for item in items if item["status"]=="review")
            db.execute("""INSERT INTO web_import_jobs(id,uid,provider,title,total,track_ids,status,created,synthetic,source_key,preview_json,review)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(id,uid,body.provider,title,len(ids),json.dumps(ids),"preview",time.time(),synthetic,source_key,json.dumps(items,ensure_ascii=False),review))
            return result(find(db,uid,id))
    @app.post(PREFIX)
    def start(req:Request,body:Start,bg:BackgroundTasks):
        with connect(path) as db:
            uid=begin(req,db);r=find(db,uid,body.preview_id)
            start_key=sha256(json.dumps([body.playlist_id,body.title],ensure_ascii=False).encode()).hexdigest()
            if r["status"]!="preview":
                # Staging repeated confirmation cannot create another playlist.
                # Preserve the old preview contract (409) for previous tests.
                if mode=="staging" and r["playlist_id"] is not None and body.playlist_id in (None,r["playlist_id"]) and (r["start_key"] is None or r["start_key"]==start_key):
                    if r["status"]=="running":bg.add_task(process,path,uid,r["id"])
                    return result(r)
                denied(409,"already_started")
            pid=body.playlist_id
            if pid is None:pid=new_playlist(db,uid,body.title or r["title"])
            else:playlist(db,uid,pid,True)
            db.execute("UPDATE web_import_jobs SET playlist_id=?,status='running',start_key=?,lease_token=NULL,lease_until=0 WHERE id=? AND uid=?",(pid,start_key,r["id"],uid))
            bg.add_task(process,path,uid,r["id"])
            return result(find(db,uid,r["id"]))
    @app.get(PREFIX)
    def list_jobs(req:Request,bg:BackgroundTasks):
        with connect(path) as db:
            uid=user(req,db)
            rows=db.execute("SELECT * FROM web_import_jobs WHERE uid=? ORDER BY created DESC LIMIT 50",(uid,)).fetchall()
            # Resume interrupted previously-authorized processing after restart.
            for row in rows:
                if row["status"]=="running":bg.add_task(process,path,uid,row["id"])
            return {"items":[result(r) for r in rows]}
    @app.get(PREFIX+"/{id}")
    def details(req:Request,id:str,bg:BackgroundTasks):
        with connect(path) as db:
            uid=user(req,db);row=find(db,uid,id)
            if row["status"]=="running":bg.add_task(process,path,uid,id)
            return result(row)
    @app.post(PREFIX+"/{id}/cancel")
    def cancel(req:Request,id:str):
        with connect(path) as db:
            uid=begin(req,db);r=find(db,uid,id)
            if r["status"] in ("running","preview"):db.execute("UPDATE web_import_jobs SET status='cancelled',lease_token=NULL,lease_until=0 WHERE id=? AND uid=?",(id,uid))
            return result(find(db,uid,id))
    @app.post(PREFIX+"/{id}/retry")
    def retry(req:Request,id:str,bg:BackgroundTasks):
        with connect(path) as db:
            uid=begin(req,db);r=find(db,uid,id)
            if r["status"]=="completed" and mode=="staging" and (r["not_found"] or r["errors"]) and r["playlist_id"] is not None:
                playlist(db,uid,r["playlist_id"],True)
                fresh=import_source.preview_by_key(r["source_key"],db)
                if fresh["ids"]==json.loads(r["track_ids"]) and not r["errors"]:denied(409,"no_new_matches")
                # Retry in same playlist; previous successful additions remain, are
                # counted as duplicates in this attempt, and are never duplicated.
                review=sum(1 for item in fresh["items"] if item["status"]=="review")
                db.execute("""UPDATE web_import_jobs SET track_ids=?,preview_json=?,review=?,cursor=0,added=0,duplicates=0,not_found=0,errors=0,status='running',lease_token=NULL,lease_until=0 WHERE uid=? AND id=?""",(json.dumps(fresh["ids"]),json.dumps(fresh["items"],ensure_ascii=False),review,uid,id))
                bg.add_task(process,path,uid,id)
                return result(find(db,uid,id))
            if r["status"] not in ("cancelled","error","running"):denied(409,"not_retryable")
            if r["playlist_id"] is None:
                db.execute("UPDATE web_import_jobs SET status='preview' WHERE uid=? AND id=?",(uid,id))
            else:
                playlist(db,uid,r["playlist_id"],True)
                db.execute("UPDATE web_import_jobs SET status='running' WHERE uid=? AND id=?",(uid,id))
                bg.add_task(process,path,uid,id)
            return result(find(db,uid,id))
