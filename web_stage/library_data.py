"""Stage-local user data backed by the existing account, playlist and likes tables."""
import base64, binascii, json, time, sqlite3
from datetime import datetime, timezone, timedelta
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from fastapi import Request, HTTPException, Query
from web_stage.store import connect

PREFIX="/api/web/data"
VISIBLE="t.status='approved' AND (coalesce(t.import_source,'')!='web_local' OR t.uploaded_by=?)"
SCHEMA="""
CREATE TABLE IF NOT EXISTS web_playlist_meta(pid INTEGER PRIMARY KEY,description TEXT NOT NULL DEFAULT '',cover TEXT,version INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS web_local_likes(uid INTEGER NOT NULL,tid INTEGER NOT NULL,created REAL NOT NULL,PRIMARY KEY(uid,tid));
CREATE TABLE IF NOT EXISTS web_local_playlist_tracks(pid INTEGER NOT NULL,tid INTEGER NOT NULL,position INTEGER NOT NULL,PRIMARY KEY(pid,tid));
CREATE INDEX IF NOT EXISTS web_local_playlist_pos ON web_local_playlist_tracks(pid,position);
CREATE TRIGGER IF NOT EXISTS web_local_playlist_insert AFTER INSERT ON web_local_playlist_tracks BEGIN INSERT INTO web_playlist_meta(pid,version) VALUES(new.pid,1) ON CONFLICT(pid) DO UPDATE SET version=version+1; END;
CREATE TRIGGER IF NOT EXISTS web_local_playlist_delete AFTER DELETE ON web_local_playlist_tracks BEGIN INSERT INTO web_playlist_meta(pid,version) VALUES(old.pid,1) ON CONFLICT(pid) DO UPDATE SET version=version+1; END;
CREATE TRIGGER IF NOT EXISTS web_local_playlist_update AFTER UPDATE OF position ON web_local_playlist_tracks BEGIN INSERT INTO web_playlist_meta(pid,version) VALUES(new.pid,1) ON CONFLICT(pid) DO UPDATE SET version=version+1; END;
CREATE TABLE IF NOT EXISTS web_dislikes(uid INTEGER NOT NULL,tid INTEGER NOT NULL,created REAL NOT NULL,PRIMARY KEY(uid,tid));
CREATE TABLE IF NOT EXISTS web_saved(uid INTEGER NOT NULL,kind TEXT NOT NULL,entity TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(uid,kind,entity));
CREATE TABLE IF NOT EXISTS web_history_privacy(uid INTEGER PRIMARY KEY,enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS web_plays(uid INTEGER NOT NULL,play_id TEXT NOT NULL,tid INTEGER NOT NULL,started REAL NOT NULL,updated REAL NOT NULL,position REAL NOT NULL,duration REAL DEFAULT 0,completed INTEGER DEFAULT 0,skipped INTEGER DEFAULT 0,context TEXT NOT NULL, PRIMARY KEY(uid,play_id));
CREATE TABLE IF NOT EXISTS web_play_events(uid INTEGER NOT NULL,event_id TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(uid,event_id));
CREATE INDEX IF NOT EXISTS web_plays_owner_time ON web_plays(uid,started DESC);
CREATE INDEX IF NOT EXISTS web_playlist_position ON playlist_tracks(playlist_id,position,id);
CREATE TRIGGER IF NOT EXISTS web_playlist_update AFTER UPDATE OF title ON user_playlists BEGIN
 INSERT INTO web_playlist_meta(pid,version) VALUES(new.id,1) ON CONFLICT(pid) DO UPDATE SET version=version+1;
END;
CREATE TRIGGER IF NOT EXISTS web_playlist_add_track AFTER INSERT ON playlist_tracks BEGIN
 INSERT INTO web_playlist_meta(pid,version) VALUES(new.playlist_id,1) ON CONFLICT(pid) DO UPDATE SET version=version+1;
END;
CREATE TRIGGER IF NOT EXISTS web_playlist_remove_track AFTER DELETE ON playlist_tracks BEGIN
 INSERT INTO web_playlist_meta(pid,version) VALUES(old.playlist_id,1) ON CONFLICT(pid) DO UPDATE SET version=version+1;
END;
CREATE TRIGGER IF NOT EXISTS web_playlist_move_track AFTER UPDATE OF position ON playlist_tracks BEGIN
 INSERT INTO web_playlist_meta(pid,version) VALUES(new.playlist_id,1) ON CONFLICT(pid) DO UPDATE SET version=version+1;
END;
"""
def require_stage(db, mode):
    marker = "web_staging" if mode == "staging" else "web_synthetic"
    markers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('web_staging','web_synthetic')")}
    if markers != {marker} or [r[0] for r in db.execute("SELECT version FROM " + marker)] != [1]:
        raise RuntimeError("Not the expected isolated stage database")

def init(path, mode="preview"):
    with connect(path) as db:
        require_stage(db,mode)
        db.executescript(SCHEMA)
        from web_stage.account_sync import initialize
        initialize(db)
        from web_stage.catalog_stage import initialize as initialize_catalog
        initialize_catalog(db)

def denied(code=404,msg="not_found"):raise HTTPException(code,msg)
LOCAL_OFFSET=1000000000
def local_table(db):return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_local_audio'").fetchone())
def track_visible(db,uid,id):
    if id>=LOCAL_OFFSET:
        if not local_table(db):return None
        row=db.execute("SELECT * FROM web_local_audio WHERE uid=? AND id=?",(uid,id-LOCAL_OFFSET)).fetchone()
        if row:
            t=dict(row);t["id"]=id;return t
        return None
    return db.execute("SELECT t.* FROM tracks t WHERE t.id=? AND "+VISIBLE,(id,uid)).fetchone()
def track(db,uid,id):
    t=track_visible(db,uid,id)
    if not t:denied()
    return t

def reaction_value(db,uid,id):
    if id>=LOCAL_OFFSET:
        if db.execute("SELECT 1 FROM web_local_likes WHERE uid=? AND tid=?",(uid,id)).fetchone():return "like"
        return "dislike" if db.execute("SELECT 1 FROM web_dislikes WHERE uid=? AND tid=?",(uid,id)).fetchone() else "neutral"
    if db.execute("SELECT 1 FROM likes WHERE user_id=? AND track_id=?",(uid,id)).fetchone():return "like"
    return "dislike" if db.execute("SELECT 1 FROM web_dislikes WHERE uid=? AND tid=?",(uid,id)).fetchone() else "neutral"

def recent_favorites(db,uid,q):
    """Recent means when the account liked a track, not when catalog ID was minted.

    Owner-pilot import materialized source-order likes in one batch (position ASC).
    Keep that batch together in its original order, while subsequent likes/re-likes
    sort by their own event time. No data migration or rewriting existing likes.
    """
    pilot_time=None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_owner_pilot'").fetchone():
        owner=db.execute("SELECT 1 FROM web_owner_pilot WHERE owner_uid=?",(uid,)).fetchone()
        if owner:
            pilot_time=db.execute("SELECT max(julianday(t.created_at)) FROM web_owner_likes_map m JOIN tracks t ON t.id=m.track_id WHERE t.uploaded_by=? AND t.import_source='web_local'",(uid,)).fetchone()[0]
    if pilot_time is not None:
        # Import inserted each like immediately after its new track. The verified
        # live batch has identical track/like timestamps for all 876 rows. Group
        # these original rows; a subsequent re-like gets a fresh event timestamp.
        original="m.track_id IS NOT NULL AND t.uploaded_by=l.user_id AND t.import_source='web_local' AND l.created_at=t.created_at"
        query="SELECT t.id,t.title,t.artist,t.duration,CASE WHEN "+original+" THEN ? ELSE coalesce(julianday(l.created_at),0) END liked_at,CASE WHEN "+original+" THEN 1 ELSE 0 END batch_rank,CASE WHEN "+original+" THEN coalesce(l.position,t.id) ELSE -l.rowid END liked_order FROM likes l JOIN tracks t ON t.id=l.track_id LEFT JOIN web_owner_likes_map m ON m.track_id=t.id WHERE l.user_id=? AND "+VISIBLE+" AND instr(fold(t.title||' '||t.artist),fold(?))>0"
        args=[pilot_time,uid,uid,q]
    else:
        query="SELECT t.id,t.title,t.artist,t.duration,coalesce(julianday(l.created_at),0) liked_at,0 batch_rank,-l.rowid liked_order FROM likes l JOIN tracks t ON t.id=l.track_id WHERE l.user_id=? AND "+VISIBLE+" AND instr(fold(t.title||' '||t.artist),fold(?))>0"
        args=[uid,uid,q]
    if local_table(db):
        query+=" UNION ALL SELECT a.id+1000000000 id,a.title,a.artist,a.duration,2440587.5+l.created/86400.0 liked_at,0 batch_rank,-l.rowid liked_order FROM web_local_likes l JOIN web_local_audio a ON a.id=l.tid-1000000000 WHERE l.uid=? AND a.uid=? AND instr(fold(a.title||' '||a.artist),fold(?))>0"
        args.extend((uid,uid,q))
    return query,args,"liked_at DESC,batch_rank,liked_order,id"

def set_reaction(db,uid,id,value):
    track(db,uid,id)
    if value not in ("like","dislike","neutral"):denied(422)
    if id>=LOCAL_OFFSET:
        if value!="like":db.execute("DELETE FROM web_local_likes WHERE uid=? AND tid=?",(uid,id))
        db.execute("DELETE FROM web_dislikes WHERE uid=? AND tid=?",(uid,id))
        if value=="like":db.execute("INSERT OR IGNORE INTO web_local_likes VALUES(?,?,?)",(uid,id,time.time()))
        if value=="dislike":db.execute("INSERT INTO web_dislikes VALUES(?,?,?)",(uid,id,time.time()))
        return {"reaction":value,"liked":value=="like"}
    # Keep the canonical likes table, and synchronize an existing system favorites playlist.
    # Do not implicitly create system playlists; the legacy UI creates one when needed.
    if value=="like":
        db.execute("DELETE FROM web_dislikes WHERE uid=? AND tid=?",(uid,id))
        db.execute("INSERT OR IGNORE INTO likes(user_id,track_id,position,created_at) VALUES(?,?,coalesce((SELECT max(position)+1 FROM likes WHERE user_id=?),0),strftime('%Y-%m-%d %H:%M:%f','now'))",(uid,id,uid))
        db.execute("""INSERT INTO playlist_tracks(playlist_id,track_id,position)
         SELECT p.id,?,l.position FROM user_playlists p JOIN likes l ON l.user_id=p.user_id AND l.track_id=?
         WHERE p.user_id=? AND p.is_system=1 AND NOT EXISTS(SELECT 1 FROM playlist_tracks pt WHERE pt.playlist_id=p.id AND pt.track_id=?)""",(id,id,uid,id))
    else:
        db.execute("DELETE FROM likes WHERE user_id=? AND track_id=?",(uid,id))
        db.execute("DELETE FROM playlist_tracks WHERE track_id=? AND playlist_id IN(SELECT id FROM user_playlists WHERE user_id=? AND is_system=1)",(id,uid))
        if value=="dislike":db.execute("INSERT OR IGNORE INTO web_dislikes(uid,tid,created) VALUES(?,?,?)",(uid,id,time.time()))
        else:db.execute("DELETE FROM web_dislikes WHERE uid=? AND tid=?",(uid,id))
    return {"reaction":value,"liked":value=="like"}

def track_model(db,uid,t,playable_ids=None):
    v=reaction_value(db,uid,t["id"])
    cover="/api/web/music/local/"+str(t["id"])+"/cover" if t["id"]>=LOCAL_OFFSET and t.get("cover") else None
    result=dict(id=t["id"],title=t["title"],artist=t["artist"],duration=t["duration"],cover=cover,liked=v=="like",reaction=v,artist_id=t["artist"])
    if playable_ids is not None:
        result.update(mode="staging",playable=t["id"] in playable_ids)
        if t["id"]<LOCAL_OFFSET and t["id"] in playable_ids and t["import_source"]=="web_local" and t["uploaded_by"]==uid:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_owner_likes_map'").fetchone() and db.execute("SELECT 1 FROM web_owner_likes_map WHERE track_id=? AND audio_available=1",(t["id"],)).fetchone():
                result["cover"]=f"/api/web/music/owner-cover/{t['id']}"
    if t["id"]>=LOCAL_OFFSET:
        result.update(mode="local",album=t.get("album"),year=t.get("year"),track_no=t.get("track_no"),artists=json.loads(t.get("artists") or "[]"))
    else:
        from web_stage.catalog_stage import metadata_for_track
        result.update(metadata_for_track(db,t["id"]))
        info=db.execute("SELECT a.album_id,a.title,b.artist_name,a.year,a.cover IS NOT NULL has_cover,c.position FROM artist_catalog_tracks c JOIN artist_catalog_albums a ON a.artist_key=c.artist_key AND a.album_id=c.album_id JOIN artist_catalog_bindings b ON b.artist_key=a.artist_key WHERE c.track_id=? ORDER BY c.position LIMIT 1",(t["id"],)).fetchone()
        if info:
            aid=base64.urlsafe_b64encode((info["artist_name"]+"\0"+info["album_id"]).encode()).decode().rstrip("=")
            result.update(album=info["title"],album_id=aid,year=info["year"],track_number=info["position"],artist_id=info["artist_name"],cover=result["cover"] or (f"/api/web/music/catalog/album-cover/{aid}" if info["has_cover"] else None))
    return result

def playlist(db,uid,pid,write=False,version=None):
    row=db.execute("""SELECT p.*,coalesce(m.version,0) version,coalesce(m.description,'') description,m.cover
      FROM user_playlists p LEFT JOIN web_playlist_meta m ON m.pid=p.id WHERE p.id=? AND p.user_id=?""",(pid,uid)).fetchone()
    if not row:denied()
    if write and (row["is_system"] or row["original_playlist_id"]):denied(403,"read_only_playlist")
    if version is not None and row["version"]!=version:denied(409,"playlist_version_conflict")
    return dict(row)

def playlist_result(db,uid,pid,detail=True,offset=0,limit=200,*,playable_ids=None):
    p=playlist(db,uid,pid)
    global_sql="SELECT t.id tid,pt.position,pt.id sequence,t.duration FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id WHERE pt.playlist_id=? AND "+VISIBLE
    args=[pid,uid]
    if local_table(db):
        global_sql+=" UNION ALL SELECT l.tid,l.position,l.tid sequence,a.duration FROM web_local_playlist_tracks l JOIN web_local_audio a ON a.id=l.tid-1000000000 WHERE l.pid=? AND a.uid=?"
        args.extend((pid,uid))
    count,dur=db.execute("SELECT count(*),coalesce(sum(duration),0) FROM ("+global_sql+")",args).fetchone()
    result={k:p[k] for k in ("id","title","description","cover","version")}
    result.update(count=count,duration=dur,covers=[])
    if local_table(db):
        result["covers"]=["/api/web/music/local/"+str(r[0])+"/cover" for r in db.execute("SELECT l.tid FROM web_local_playlist_tracks l JOIN web_local_audio a ON a.id=l.tid-1000000000 WHERE l.pid=? AND a.uid=? AND a.cover IS NOT NULL ORDER BY l.position LIMIT 4",(pid,uid))]
    for row in db.execute("""SELECT b.artist_name,a.album_id,min(pt.position) pos FROM playlist_tracks pt
        JOIN tracks t ON t.id=pt.track_id JOIN artist_catalog_tracks c ON c.track_id=t.id
        JOIN artist_catalog_albums a ON a.artist_key=c.artist_key AND a.album_id=c.album_id
        JOIN artist_catalog_bindings b ON b.artist_key=a.artist_key
        WHERE pt.playlist_id=? AND a.cover IS NOT NULL AND """+VISIBLE+" GROUP BY b.artist_name,a.album_id ORDER BY pos LIMIT 4",(pid,uid)):
        aid=base64.urlsafe_b64encode((row["artist_name"]+"\0"+row["album_id"]).encode()).decode().rstrip("=")
        url=f"/api/web/music/catalog/album-cover/{aid}"
        if url not in result["covers"] and len(result["covers"])<4:result["covers"].append(url)
    if detail:
        rows=db.execute(global_sql+" ORDER BY position,sequence LIMIT ? OFFSET ?",(*args,limit,offset))
        result.update(tracks=[track_model(db,uid,track(db,uid,r["tid"]),playable_ids) for r in rows],offset=offset,limit=limit,total=count)
    return result

def validate_cover(value):
    if value is None or value=="":return None
    if not isinstance(value,str) or len(value)>1_500_000:denied(422,"invalid_cover")
    try:
        h,d=value.split(",",1);raw=base64.b64decode(d,validate=True)
        okay=(h=="data:image/png;base64" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or (h=="data:image/jpeg;base64" and raw.startswith(b"\xff\xd8\xff")) or (h=="data:image/webp;base64" and raw[:4]==b"RIFF" and raw[8:12]==b"WEBP")
        if not okay or len(raw)>1_000_000:raise ValueError()
        from PIL import Image
        from io import BytesIO
        with Image.open(BytesIO(raw)) as im:
            if im.width*im.height>4_000_000:raise ValueError()
            im.verify()
    except Exception:denied(422,"invalid_cover")
    return value

def new_playlist(db,uid,title,description="",cover=None):
    title=title.strip()
    if not title:denied(422,"empty_title")
    pid=db.execute("INSERT INTO user_playlists(user_id,title) VALUES(?,?)",(uid,title)).lastrowid
    db.execute("INSERT INTO web_playlist_meta(pid,description,cover) VALUES(?,?,?)",(pid,description,validate_cover(cover)))
    return pid

def add_tracks(db,uid,pid,ids,version=None):
    playlist(db,uid,pid,True,version)
    ids=list(dict.fromkeys(ids))
    for id in ids:track(db,uid,id)
    pos=max(db.execute("SELECT coalesce(max(position)+1,0) FROM playlist_tracks WHERE playlist_id=?",(pid,)).fetchone()[0],db.execute("SELECT coalesce(max(position)+1,0) FROM web_local_playlist_tracks WHERE pid=?",(pid,)).fetchone()[0])
    added=0
    for id in ids:
        if id>=LOCAL_OFFSET:
            if db.execute("INSERT OR IGNORE INTO web_local_playlist_tracks VALUES(?,?,?)",(pid,id,pos)).rowcount:pos+=1;added+=1
            continue
        if db.execute("INSERT INTO playlist_tracks(playlist_id,track_id,position) SELECT ?,?,? WHERE NOT EXISTS(SELECT 1 FROM playlist_tracks WHERE playlist_id=? AND track_id=?)",(pid,id,pos,pid,id)).rowcount:
            pos+=1;added+=1
    return added

class Body(BaseModel):model_config=ConfigDict(extra="forbid",strict=True)
class New(Body):
    request_id:str|None=Field(default=None,min_length=8,max_length=96);title:str=Field(min_length=1,max_length=120);description:str=Field(default="",max_length=2000);cover:str|None=None
class Patch(Body):
    version:int=Field(ge=0);title:str|None=Field(default=None,min_length=1,max_length=120);description:str|None=Field(default=None,max_length=2000);cover:str|None=None
class TrackIds(Body):
    track_ids:list[int]=Field(min_length=0,max_length=10000);version:int=Field(ge=0)
class Copy(Body):request_id:str|None=Field(default=None,min_length=8,max_length=96);title:str|None=Field(default=None,min_length=1,max_length=120)
class Reaction(Body):reaction:Literal["like","dislike","neutral"]
class Active(Body):active:bool
class Privacy(Body):enabled:bool
class Event(Body):
    event_id:str=Field(min_length=1,max_length=96);play_id:str=Field(min_length=1,max_length=96);track_id:int=Field(gt=0)
    event:Literal["playing","progress","ended","skipped"];position:float=Field(ge=0,le=86400)
    context:Literal["search","album","playlist","wave","favorites","library","artist","queue","local","unknown"]="unknown"

def history_enabled(db,uid):
    r=db.execute("SELECT enabled FROM web_history_privacy WHERE uid=?",(uid,)).fetchone()
    return r is None or bool(r[0])

def install(app,path,identity,check,*,mode="preview"):
    init(path,mode)
    def user(req,db):return identity(req,db)[0]["id"]
    def begin(req,db):
        db.execute("BEGIN IMMEDIATE")
        return user(req,db)
    def playable():
        if mode!='staging':return None
        callback=getattr(app.state,'catalog_playable_ids',None)
        return callback() if callback is not None else set()
    def playlist_view(db,uid,pid,detail=True,offset=0,limit=200):
        return playlist_result(db,uid,pid,detail,offset,limit,playable_ids=playable() if detail else None)
    from web_stage.account_sync import sync_response, replay_playlist, save_playlist_request
    @app.get(PREFIX+"/sync")
    def sync(req:Request):
        with connect(path) as db:
            # Snapshot revision and plan together, including time-driven expiry.
            db.execute("BEGIN")
            u,_=identity(req,db)
            return sync_response(req,db,u)
    @app.get(PREFIX+"/profile/stats")
    def profile_stats(req:Request):
        with connect(path) as db:
            db.execute("BEGIN")
            uid=user(req,db)
            plays_sql="SELECT p.tid,t.title,t.artist,p.duration FROM web_plays p JOIN tracks t ON t.id=p.tid WHERE p.uid=? AND "+VISIBLE
            args=[uid,uid]
            likes_sql="SELECT l.track_id FROM likes l JOIN tracks t ON t.id=l.track_id WHERE l.user_id=? AND "+VISIBLE
            like_args=[uid,uid]
            if local_table(db):
                plays_sql+=" UNION ALL SELECT p.tid,a.title,a.artist,p.duration FROM web_plays p JOIN web_local_audio a ON a.id=p.tid-1000000000 WHERE p.uid=? AND a.uid=?"
                args.extend((uid,uid))
                likes_sql+=" UNION ALL SELECT l.tid FROM web_local_likes l JOIN web_local_audio a ON a.id=l.tid-1000000000 WHERE l.uid=? AND a.uid=?"
                like_args.extend((uid,uid))
            totals=db.execute("SELECT count(*),count(DISTINCT tid),coalesce(sum(duration),0) FROM ("+plays_sql+")",args).fetchone()
            artists=[dict(r) for r in db.execute("SELECT artist name,count(*) plays,round(sum(duration),2) seconds FROM ("+plays_sql+") GROUP BY artist ORDER BY seconds DESC,plays DESC,name LIMIT 5",args)]
            tracks=[dict(r) for r in db.execute("SELECT tid id,title,artist,count(*) plays,round(sum(duration),2) seconds FROM ("+plays_sql+") GROUP BY tid,title,artist ORDER BY seconds DESC,plays DESC,id LIMIT 5",args)]
            likes=db.execute("SELECT count(*) FROM ("+likes_sql+")",like_args).fetchone()[0]
            playlists=db.execute("SELECT count(*) FROM user_playlists WHERE user_id=? AND coalesce(is_system,0)=0",(uid,)).fetchone()[0]
            return dict(listening_seconds=round(totals[2],2),listened_tracks=totals[1],plays=totals[0],likes=likes,playlists=playlists,top_artists=artists,top_tracks=tracks,history_enabled=history_enabled(db,uid))
    @app.get(PREFIX+"/library")
    def library(req:Request,category:Literal["tracks","likes","dislikes","playlists","artists","albums"]="tracks",q:str=Query("",max_length=160),sort:Literal["title","recent","artist"]="title",offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=200),saved_only:bool=False):
        with connect(path) as db:
            uid=user(req,db);db.create_function("fold",1,lambda s:(s or "").casefold(),deterministic=True)
            if category=="playlists":
                where="user_id=? AND is_system=0 AND instr(fold(title),fold(?))>0";args=(uid,q)
                total=db.execute("SELECT count(*) FROM user_playlists WHERE "+where,args).fetchone()[0]
                order="id DESC" if sort=="recent" else "fold(title),id"
                ids=db.execute("SELECT id FROM user_playlists WHERE "+where+" ORDER BY "+order+" LIMIT ? OFFSET ?",(*args,limit,offset))
                items=[playlist_view(db,uid,r[0],False) for r in ids]
            elif category in ("artists","albums"):
                if category=="artists":
                    query="SELECT DISTINCT t.artist id,t.artist name FROM tracks t WHERE "+VISIBLE+" AND instr(fold(t.artist),fold(?))>0";args=(uid,q)
                    order="fold(name)"
                else:
                    query="""SELECT DISTINCT a.album_id raw_id,a.title,b.artist_name artist FROM artist_catalog_albums a JOIN artist_catalog_bindings b ON b.artist_key=a.artist_key WHERE instr(fold(a.title||' '||b.artist_name),fold(?))>0"""
                    args=(q,);order="fold(title)"
                if saved_only:
                    db.create_function("albumkey",2,lambda a,b:base64.urlsafe_b64encode((a+"\0"+b).encode()).decode().rstrip("="),deterministic=True)
                    entity="q.id" if category=="artists" else "albumkey(q.artist,q.raw_id)"
                    query="SELECT q.* FROM ("+query+") q WHERE EXISTS(SELECT 1 FROM web_saved w WHERE w.uid=? AND w.kind=? AND w.entity="+entity+")"
                    args=(*args,uid,category)
                total=db.execute("SELECT count(*) FROM ("+query+")",args).fetchone()[0]
                items=[dict(r) for r in db.execute(query+" ORDER BY "+order+" LIMIT ? OFFSET ?",(*args,limit,offset))]
                for x in items:
                    if category=="albums":x["id"]=base64.urlsafe_b64encode((x["artist"]+"\0"+x.pop("raw_id")).encode()).decode().rstrip("=")
                    x["active"]=bool(db.execute("SELECT 1 FROM web_saved WHERE uid=? AND kind=? AND entity=?",(uid,category,x["id"])).fetchone())
            else:
                where=VISIBLE+" AND instr(fold(t.title||' '||t.artist),fold(?))>0";args=[uid,q]
                if category=="likes":where+=" AND EXISTS(SELECT 1 FROM likes WHERE user_id=? AND track_id=t.id)";args.append(uid)
                if category=="dislikes":where+=" AND EXISTS(SELECT 1 FROM web_dislikes WHERE uid=? AND tid=t.id) AND NOT EXISTS(SELECT 1 FROM likes WHERE user_id=? AND track_id=t.id)";args.extend((uid,uid))
                order={"recent":"t.id DESC","artist":"fold(t.artist),fold(t.title),t.id","title":"fold(t.title),t.id"}[sort]
                query="SELECT t.id,t.title,t.artist,t.duration FROM tracks t WHERE "+where
                if local_table(db):
                    local="a.uid=? AND instr(fold(a.title||' '||a.artist),fold(?))>0";args.extend((uid,q))
                    if category=="likes":local+=" AND EXISTS(SELECT 1 FROM web_local_likes WHERE uid=? AND tid=a.id+1000000000)";args.append(uid)
                    if category=="dislikes":local+=" AND EXISTS(SELECT 1 FROM web_dislikes WHERE uid=? AND tid=a.id+1000000000) AND NOT EXISTS(SELECT 1 FROM web_local_likes WHERE uid=? AND tid=a.id+1000000000)";args.extend((uid,uid))
                    query+=" UNION ALL SELECT a.id+1000000000 id,a.title,a.artist,a.duration FROM web_local_audio a WHERE "+local
                if category=="likes" and sort=="recent":query,args,order=recent_favorites(db,uid,q)
                total=db.execute("SELECT count(*) FROM ("+query+")",args).fetchone()[0]
                order=order.replace("t.","")
                available=playable()
                items=[track_model(db,uid,track(db,uid,r["id"]),available) for r in db.execute("SELECT * FROM ("+query+") ORDER BY "+order+" LIMIT ? OFFSET ?",(*args,limit,offset))]
            return dict(items=items,total=total,offset=offset,limit=limit)
    @app.get(PREFIX+"/playlists")
    def list_playlists(req:Request,offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=200)):
        return library(req,"playlists","","recent",offset,limit)
    @app.post(PREFIX+"/playlists")
    def create(req:Request,body:New):
        with connect(path) as db:
            uid=begin(req,db)
            prev=replay_playlist(db,uid,"create",body)
            if prev is not None:return playlist_view(db,uid,prev)
            pid=new_playlist(db,uid,body.title,body.description,body.cover)
            save_playlist_request(db,uid,"create",body,pid)
            return playlist_view(db,uid,pid)
    @app.get(PREFIX+"/playlists/{id}")
    def detail(req:Request,id:int,offset:int=Query(0,ge=0),limit:int=Query(200,ge=1,le=500)):
        with connect(path) as db:return playlist_view(db,user(req,db),id,True,offset,limit)
    @app.patch(PREFIX+"/playlists/{id}")
    def update(req:Request,id:int,body:Patch):
        with connect(path) as db:
            uid=begin(req,db);playlist(db,uid,id,True,body.version)
            changes=body.model_fields_set
            if body.title is not None:
                if not body.title.strip():denied(422,"empty_title")
                db.execute("UPDATE user_playlists SET title=? WHERE id=? AND title!=?",(body.title.strip(),id,body.title.strip()))
            db.execute("INSERT OR IGNORE INTO web_playlist_meta(pid) VALUES(?)",(id,))
            if "description" in changes:db.execute("UPDATE web_playlist_meta SET description=coalesce(?,''),version=version+1 WHERE pid=?",(body.description,id))
            if "cover" in changes:db.execute("UPDATE web_playlist_meta SET cover=?,version=version+1 WHERE pid=?",(validate_cover(body.cover),id))
            return playlist_view(db,uid,id)
    @app.delete(PREFIX+"/playlists/{id}")
    def delete(req:Request,id:int,version:int=Query(ge=0)):
        with connect(path) as db:
            uid=begin(req,db);playlist(db,uid,id,True,version)
            db.execute("DELETE FROM web_local_playlist_tracks WHERE pid=?",(id,));db.execute("DELETE FROM playlist_tracks WHERE playlist_id=?",(id,));db.execute("DELETE FROM user_playlists WHERE id=? AND user_id=?",(id,uid));db.execute("DELETE FROM web_playlist_meta WHERE pid=?",(id,))
            return {"ok":True}
    @app.post(PREFIX+"/playlists/{id}/tracks")
    def add(req:Request,id:int,body:TrackIds):
        with connect(path) as db:
            uid=begin(req,db);add_tracks(db,uid,id,body.track_ids,body.version)
            return playlist_view(db,uid,id)
    @app.put(PREFIX+"/playlists/{id}/order")
    def reorder(req:Request,id:int,body:TrackIds):
        with connect(path) as db:
            uid=begin(req,db);playlist(db,uid,id,True,body.version)
            current=[r[0] for r in db.execute("SELECT track_id tid,position FROM playlist_tracks WHERE playlist_id=? UNION ALL SELECT tid,position FROM web_local_playlist_tracks WHERE pid=? ORDER BY position",(id,id))]
            if len(current)!=len(body.track_ids) or sorted(current)!=sorted(body.track_ids) or len(set(current))!=len(current):denied(409,"playlist_membership_mismatch")
            db.executemany("UPDATE playlist_tracks SET position=? WHERE playlist_id=? AND track_id=?",((i,id,t) for i,t in enumerate(body.track_ids) if t<LOCAL_OFFSET))
            db.executemany("UPDATE web_local_playlist_tracks SET position=? WHERE pid=? AND tid=?",((i,id,t) for i,t in enumerate(body.track_ids) if t>=LOCAL_OFFSET))
            return playlist_view(db,uid,id)
    @app.delete(PREFIX+"/playlists/{id}/tracks/{track_id}")
    def remove(req:Request,id:int,track_id:int,version:int=Query(ge=0)):
        with connect(path) as db:
            uid=begin(req,db);playlist(db,uid,id,True,version);db.execute("DELETE FROM playlist_tracks WHERE playlist_id=? AND track_id=?",(id,track_id));db.execute("DELETE FROM web_local_playlist_tracks WHERE pid=? AND tid=?",(id,track_id));return playlist_view(db,uid,id)
    @app.post(PREFIX+"/playlists/{id}/copy")
    def copy(req:Request,id:int,body:Copy):
        with connect(path) as db:
            uid=begin(req,db)
            prev=replay_playlist(db,uid,"copy:"+str(id),body)
            if prev is not None:return playlist_view(db,uid,prev)
            p=playlist(db,uid,id)
            dst=new_playlist(db,uid,body.title or (p["title"]+" (copy)")[:120],p["description"],p["cover"])
            rows=db.execute("SELECT track_id tid,position FROM playlist_tracks WHERE playlist_id=? UNION ALL SELECT tid,position FROM web_local_playlist_tracks WHERE pid=? ORDER BY position",(id,id))
            add_tracks(db,uid,dst,[r[0] for r in rows if track_visible(db,uid,r[0])])
            save_playlist_request(db,uid,"copy:"+str(id),body,dst)
            return playlist_view(db,uid,dst)
    @app.get(PREFIX+"/reactions")
    def get_reactions(req:Request):
        with connect(path) as db:
            uid=user(req,db);r={str(x[0]):"dislike" for x in db.execute("SELECT tid FROM web_dislikes WHERE uid=?",(uid,))};r.update({str(x[0]):"like" for x in db.execute("SELECT track_id FROM likes WHERE user_id=?",(uid,))});r.update({str(x[0]):"like" for x in db.execute("SELECT tid FROM web_local_likes WHERE uid=?",(uid,))});return {"reactions":r}
    @app.put(PREFIX+"/reactions/{id}")
    def reaction(req:Request,id:int,body:Reaction):
        with connect(path) as db:return set_reaction(db,begin(req,db),id,body.reaction)
    @app.get(PREFIX+"/history/privacy")
    def get_privacy(req:Request):
        with connect(path) as db:return {"enabled":history_enabled(db,user(req,db))}
    @app.put(PREFIX+"/history/privacy")
    def set_privacy(req:Request,body:Privacy):
        with connect(path) as db:
            uid=begin(req,db);db.execute("INSERT INTO web_history_privacy VALUES(?,?) ON CONFLICT(uid) DO UPDATE SET enabled=excluded.enabled",(uid,body.enabled));return {"enabled":body.enabled}
    @app.post(PREFIX+"/history")
    def event(req:Request,body:Event):
        with connect(path) as db:
            uid=begin(req,db);t=track(db,uid,body.track_id)
            if not history_enabled(db,uid):return {"ok":True,"recorded":False}
            now=time.time();pos=min(body.position,float(t["duration"] or 86400))
            if db.execute("SELECT 1 FROM web_play_events WHERE uid=? AND event_id=?",(uid,body.event_id)).fetchone():return {"ok":True,"duplicate":True}
            p=db.execute("SELECT * FROM web_plays WHERE uid=? AND play_id=?",(uid,body.play_id)).fetchone()
            if p is None and body.event!="playing":denied(409,"play_not_started")
            if p and p["tid"]!=body.track_id:denied(409,"play_track_conflict")
            db.execute("INSERT INTO web_play_events VALUES(?,?,?)",(uid,body.event_id,now))
            if p is None:
                db.execute("INSERT INTO web_plays(uid,play_id,tid,started,updated,position,context) VALUES(?,?,?,?,?,?,?)",(uid,body.play_id,body.track_id,now,now,pos,body.context))
                if body.track_id<LOCAL_OFFSET:db.execute("""INSERT INTO track_listen_history(user_id,track_id,last_listened_at) VALUES(?,?,?) ON CONFLICT(user_id,track_id) DO UPDATE SET last_listened_at=max(last_listened_at,excluded.last_listened_at)""",(uid,body.track_id,int(now)))
            elif not(p["completed"] or p["skipped"]):
                # Count only forward playback time bounded by elapsed wall clock, not a seek.
                advance=min(max(0,pos-p["position"]),max(0,now-p["updated"]+0.5),60)
                db.execute("UPDATE web_plays SET updated=?,position=?,duration=duration+?,completed=?,skipped=? WHERE uid=? AND play_id=?",(now,pos,advance,body.event=="ended",body.event=="skipped",uid,body.play_id))
            return {"ok":True,"recorded":True}
    @app.get(PREFIX+"/history")
    def history(req:Request,offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=200)):
        with connect(path) as db:
            uid=user(req,db);today=datetime.now(timezone.utc).date();items=[];available=playable()
            where="p.uid=? AND (EXISTS(SELECT 1 FROM tracks t WHERE t.id=p.tid AND "+VISIBLE+")"
            args=[uid,uid]
            if local_table(db):where+=" OR EXISTS(SELECT 1 FROM web_local_audio a WHERE a.uid=? AND a.id=p.tid-1000000000)";args.append(uid)
            where+=")"
            total=db.execute("SELECT count(*) FROM web_plays p WHERE "+where,args).fetchone()[0]
            for p in db.execute("SELECT p.* FROM web_plays p WHERE "+where+" ORDER BY p.started DESC LIMIT ? OFFSET ?",(*args,limit,offset)):
                day=datetime.fromtimestamp(p["started"],timezone.utc).date()
                items.append(dict(play_id=p["play_id"],track_id=p["tid"],track=track_model(db,uid,track(db,uid,p["tid"]),available),started_at=p["started"],position=p["position"],duration=p["duration"],completed=bool(p["completed"]),skipped=bool(p["skipped"]),context=p["context"],group="today" if day==today else "yesterday" if day==today-timedelta(days=1) else "earlier"))
            return dict(items=items,total=total,offset=offset,limit=limit)
    @app.delete(PREFIX+"/history/{play_id}")
    def delete_play(req:Request,play_id:str):
        with connect(path) as db:
            uid=begin(req,db);p=db.execute("SELECT tid FROM web_plays WHERE uid=? AND play_id=?",(uid,play_id)).fetchone()
            if not p:denied()
            db.execute("DELETE FROM web_plays WHERE uid=? AND play_id=?",(uid,play_id))
            latest=db.execute("SELECT max(started) FROM web_plays WHERE uid=? AND tid=?",(uid,p[0])).fetchone()[0]
            if latest is None:db.execute("DELETE FROM track_listen_history WHERE user_id=? AND track_id=?",(uid,p[0]))
            else:db.execute("UPDATE track_listen_history SET last_listened_at=? WHERE user_id=? AND track_id=?",(int(latest),uid,p[0]))
            return {"ok":True}
    @app.delete(PREFIX+"/history")
    def clear(req:Request,confirm:bool=False):
        if not confirm:denied(422,"confirm_required")
        with connect(path) as db:
            uid=begin(req,db);db.execute("DELETE FROM web_plays WHERE uid=?",(uid,));db.execute("DELETE FROM track_listen_history WHERE user_id=?",(uid,));return {"ok":True}
    def saved(req,kind,id,active=None):
        with connect(path) as db:
            uid=begin(req,db) if active is not None else user(req,db)
            if len(id)>200:denied(422)
            if kind=="artists":
                if not db.execute("SELECT 1 FROM tracks t WHERE "+VISIBLE+" AND t.artist=? LIMIT 1",(uid,id)).fetchone():denied()
            else:
                try:a,b=base64.urlsafe_b64decode(id+"="*((-len(id))%4)).decode().split("\0",1)
                except Exception:denied()
                if not db.execute("SELECT 1 FROM artist_catalog_albums a JOIN artist_catalog_bindings b ON a.artist_key=b.artist_key WHERE b.artist_name=? AND a.album_id=?",(a,b)).fetchone():denied()
            if active is True:db.execute("INSERT OR IGNORE INTO web_saved VALUES(?,?,?,?)",(uid,kind,id,time.time()))
            elif active is False:db.execute("DELETE FROM web_saved WHERE uid=? AND kind=? AND entity=?",(uid,kind,id))
            return {"active":bool(db.execute("SELECT 1 FROM web_saved WHERE uid=? AND kind=? AND entity=?",(uid,kind,id)).fetchone())}
    @app.get(PREFIX+"/artists/{id}/follow")
    def get_artist(req:Request,id:str):return saved(req,"artists",id)
    @app.put(PREFIX+"/artists/{id}/follow")
    def set_artist(req:Request,id:str,body:Active):return saved(req,"artists",id,body.active)
    @app.get(PREFIX+"/albums/{id}/save")
    def get_album(req:Request,id:str):return saved(req,"albums",id)
    @app.put(PREFIX+"/albums/{id}/save")
    def set_album(req:Request,id:str,body:Active):return saved(req,"albums",id,body.active)
