"""Private, explicitly uploaded audio copies for the isolated web stage."""
from __future__ import annotations
import base64
import hashlib
import io
import os
import re
import wave
from pathlib import Path
from fastapi import Request, HTTPException, Query
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask
from mutagen import File as MediaFile
from PIL import Image
from web_stage import STAGE
from web_stage.store import connect

PREFIX="/api/web/music"
LOCAL_ID=1_000_000_000
MAX_FILE=64*1024*1024
MAX_OWNER_BYTES=512*1024*1024
MAX_TRACKS=200
FORMATS={"mp3":"audio/mpeg","flac":"audio/flac","wav":"audio/wav","ogg":"audio/ogg","m4a":"audio/mp4","aac":"audio/aac"}
SCHEMA="""CREATE TABLE IF NOT EXISTS web_local_audio (
 id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL,
 sha256 TEXT NOT NULL, filename TEXT NOT NULL, ext TEXT NOT NULL, mime TEXT NOT NULL,
 bytes INTEGER NOT NULL, title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT,
 duration REAL, track_no TEXT, year TEXT, artists TEXT, cover BLOB, cover_mime TEXT, lyrics TEXT,
 UNIQUE(uid,sha256)
);
CREATE TABLE IF NOT EXISTS web_local_cleanup (
 uid INTEGER NOT NULL, sha256 TEXT NOT NULL, ext TEXT NOT NULL, bytes INTEGER NOT NULL,
 device INTEGER NOT NULL, inode INTEGER NOT NULL, mtime INTEGER NOT NULL,
 PRIMARY KEY(uid,sha256,ext)
);"""

def initialize(path):
    with connect(path) as db:
        if db.execute("SELECT version FROM web_synthetic").fetchone()[0]!=1:
            raise RuntimeError("local media cannot use non-stage DB")
        db.executescript(SCHEMA)
    cleanup_pending(path)

def is_local_id(id):
    return id>=LOCAL_ID

def rootfor(path):
    root=STAGE/("media-"+path.stem)
    if root.resolve()!=root: raise RuntimeError("unsafe media path")
    return root

def filefor(path,row):
    owner=rootfor(path)/str(row["uid"])
    if owner.resolve()!=owner: raise RuntimeError("unsafe owner media path")
    digest=row["sha256"]
    ext=row["ext"]
    if not re.fullmatch(r"[a-f0-9]{64}",digest) or ext not in FORMATS: raise RuntimeError("invalid media record")
    f=owner/(digest+"."+ext)
    if f.resolve()!=f or (f.exists() and (not f.is_file() or f.stat().st_nlink!=1)): raise RuntimeError("unsafe media file")
    return f

def cleanup_pending(path,uid=None,digest=None,ext=None):
    """Retry only recorded private copies; never scan directories or delete replacements."""
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        rows=db.execute("SELECT * FROM web_local_cleanup WHERE (? IS NULL OR uid=?) AND (? IS NULL OR sha256=?) AND (? IS NULL OR ext=?) LIMIT 200",(uid,uid,digest,digest,ext,ext)).fetchall()
        pending=False
        for row in rows:
            key=(row["uid"],row["sha256"],row["ext"])
            if db.execute("SELECT 1 FROM web_local_audio WHERE uid=? AND sha256=? AND ext=?",key).fetchone():
                pending=True;continue
            try:
                f=filefor(path,row)
                if f.exists():
                    stat=f.stat()
                    if (stat.st_dev,stat.st_ino,stat.st_mtime_ns,stat.st_size)!=(row["device"],row["inode"],row["mtime"],row["bytes"]):
                        pending=True;continue
                    f.unlink(missing_ok=True)
            except (OSError,RuntimeError):
                pending=True;continue
            db.execute("DELETE FROM web_local_cleanup WHERE uid=? AND sha256=? AND ext=?",key)
        return not pending

def rowfor(path,uid,id):
    with connect(path) as db:
        row=db.execute("SELECT * FROM web_local_audio WHERE uid=? AND id=?",(uid,id-LOCAL_ID)).fetchone()
    if not row: raise HTTPException(404,"local_track_not_found")
    result=dict(row)
    with connect(path) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_local_likes'").fetchone():
            from web_stage.library_data import reaction_value
            result["reaction"]=reaction_value(db,uid,id)
    return result

def model(row):
    import json
    id=LOCAL_ID+row["id"]
    return dict(id=id,title=row["title"],artist=row["artist"],album=row["album"],duration=row["duration"],
                cover=f"{PREFIX}/local/{id}/cover" if row["cover"] else None,liked=row.get("reaction")=="like",reaction=row.get("reaction","neutral"),
                mode="local",track_no=row["track_no"],track_number=row["track_no"],year=row["year"],artists=json.loads(row["artists"] or "[]"),artist_id=row["artist"],album_id=("local:"+base64.urlsafe_b64encode((row["artist"]+chr(0)+row["album"]).encode()).decode().rstrip("=")) if row["album"] else None)

def signature(blob,ext):
    return ((ext=="wav" and blob[:4]==b"RIFF" and blob[8:12]==b"WAVE") or
            (ext=="flac" and blob[:4]==b"fLaC") or
            (ext=="ogg" and blob[:4]==b"OggS") or
            (ext=="m4a" and blob[4:8]==b"ftyp") or
            (ext in ("mp3","aac") and (blob[:3]==b"ID3" or (len(blob)>=2 and blob[0]==255 and blob[1]&224==224))))

def clean(value,limit=300):
    return re.sub(r"[\x00-\x1f\x7f]"," ",str(value or "")).strip()[:limit]

def parse(blob,filename,ext):
    import json
    if not signature(blob,ext): raise HTTPException(415,"invalid_audio_format")
    try:
        # AAC ADTS may be supported by filename hint in mutagen rather than auto-detection.
        raw=io.BytesIO(blob); raw.name=filename
        media=MediaFile(raw, easy=False)
        easy_raw=io.BytesIO(blob); easy_raw.name=filename
        easy=MediaFile(easy_raw,easy=True)
        if media is None or not media.info or not media.info.length or media.info.length<=0:
            raise ValueError("unrecognized audio")
        allowed={"mp3":{"mutagen.mp3"},"flac":{"mutagen.flac"},"wav":{"mutagen.wave"},"ogg":{"mutagen.oggvorbis","mutagen.oggopus","mutagen.oggflac","mutagen.oggspeex"},"m4a":{"mutagen.mp4"},"aac":{"mutagen.aac"}}
        if type(media).__module__ not in allowed[ext]: raise ValueError("audio extension mismatch")
        duration=round(float(media.info.length),3)
        if duration>24*3600: raise ValueError("duration")
    except Exception as exc:
        raise HTTPException(415,"unrecognized_audio") from None
    tags=getattr(easy,"tags",None) or {}
    rawtags=getattr(media,"tags",None) or {}
    def texts(key,raw_key=None):
        value=tags.get(key) if hasattr(tags,"get") else None
        if not value and raw_key and hasattr(rawtags,"get"):
            value=rawtags.get(raw_key)
            value=getattr(value,"text",value)
        if not value: return []
        if not isinstance(value,(list,tuple)): value=[value]
        return [clean(x) for x in value if clean(x)]
    title=(texts("title","TIT2") or [clean(Path(filename).stem) or "Untitled"])[0]
    artists=texts("artist","TPE1")
    if len(artists)==1:
        artists=[x.strip() for x in re.split(r"\s+(?:feat\.?|ft\.?)\s+|\s*;\s*",artists[0],flags=re.I) if x.strip()]
    artist=", ".join(artists) or "Unknown artist"
    album=(texts("album","TALB") or [None])[0]
    track=(texts("tracknumber","TRCK") or [None])[0]
    year=(texts("date","TDRC") or [None])[0]
    cover=None; mime=None
    candidates=[]
    if hasattr(rawtags,"getall"):
        candidates.extend(getattr(x,"data",b"") for x in rawtags.getall("APIC"))
    candidates.extend(getattr(x,"data",b"") for x in getattr(media,"pictures",[]))
    candidates.extend(bytes(x) for x in rawtags.get("covr",[]) if isinstance(x,bytes))
    for value in rawtags.get("metadata_block_picture",[]):
        try:
            from mutagen.flac import Picture
            candidates.append(Picture(base64.b64decode(value,validate=True)).data)
        except Exception: pass
    for data in candidates:
        try:
            if len(data)>4*1024*1024: continue
            with Image.open(io.BytesIO(data)) as im:
                if im.width*im.height>16_000_000 or im.format not in ("JPEG","PNG","WEBP"): continue
                fmt=im.format; im.verify()
            cover=data;mime={"JPEG":"image/jpeg","PNG":"image/png","WEBP":"image/webp"}[fmt];break
        except Exception: continue
    lyric=None
    if hasattr(rawtags,"getall"):
        synced=rawtags.getall("SYLT")
        if synced and getattr(synced[0],"format",None)==2:
            lyric="\n".join(f"[{ms//60000:02}:{(ms%60000)/1000:06.3f}]{text}" for text,ms in synced[0].text)
        if not lyric:
            unsynced=rawtags.getall("USLT")
            if unsynced: lyric=unsynced[0].text
    if not lyric:
        vals=rawtags.get("lyrics") or rawtags.get("unsyncedlyrics") or (rawtags.get("©lyr") if ext=="m4a" else None)
        if vals: lyric=str(vals[0] if isinstance(vals,list) else vals)
    lyric=str(lyric)[:16000] if lyric else None
    return dict(title=title,artist=artist,album=album,duration=duration,track_no=track,year=year,
                artists=json.dumps(artists,ensure_ascii=False),cover=cover,cover_mime=mime,lyrics=lyric)

def register_fold(db):
    db.create_function("web_fold",1,lambda value:str(value or "").casefold(),deterministic=True)

def local_tracks(path,uid,q="",offset=0,limit=100,*,artist=None,album=None,sort="recent"):
    with connect(path) as db:
        register_fold(db)
        order={"recent":"id DESC","title":"web_fold(title),id","artist":"web_fold(artist),web_fold(title),id","track":"CAST(track_no AS INTEGER),web_fold(title),id"}.get(sort)
        if not order:raise HTTPException(422,"invalid_sort")
        rows=db.execute(f"""SELECT * FROM web_local_audio WHERE uid=?
           AND (instr(web_fold(title),web_fold(?))>0 OR instr(web_fold(artist),web_fold(?))>0 OR instr(web_fold(album),web_fold(?))>0)
           AND (? IS NULL OR web_fold(artist)=web_fold(?) OR EXISTS(SELECT 1 FROM json_each(web_local_audio.artists) WHERE web_fold(value)=web_fold(?)))
           AND (? IS NULL OR web_fold(album)=web_fold(?))
           ORDER BY {order} LIMIT ? OFFSET ?""",(uid,q,q,q,artist,artist,artist,album,album,limit,offset)).fetchall()
        enriched=[]
        local_reactions=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_local_likes'").fetchone()
        for row in rows:
            r=dict(row)
            if local_reactions:
                from web_stage.library_data import reaction_value
                r["reaction"]=reaction_value(db,uid,LOCAL_ID+r["id"])
            enriched.append(model(r))
    return enriched

def prepare(path,uid,id):
    row=rowfor(path,uid,id)
    if not filefor(path,row).exists(): raise HTTPException(404,"local_audio_missing")
    return dict(track=model(row),url=f"{PREFIX}/stream/{id}",mime=row["mime"],expires=None,mode="local")

def stream(path,uid,id):
    row=rowfor(path,uid,id)
    f=filefor(path,row)
    if not f.exists(): raise HTTPException(404,"local_audio_missing")
    return FileResponse(f,media_type=row["mime"],headers={"Cache-Control":"private, no-store","Accept-Ranges":"bytes"},background=BackgroundTask(cleanup_pending,path,uid,row["sha256"],row["ext"]))

def install(app,path,user):
    @app.get(PREFIX+"/local")
    def list_local(request:Request,q:str=Query("",max_length=160),offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=100),sort:str=Query("recent",pattern="^(recent|title|artist)$")):
        u=user(request)
        rows=local_tracks(path,u["id"],q,offset,limit+1,sort=sort)
        return dict(tracks=rows[:limit],next_offset=offset+limit if len(rows)>limit else None)

    @app.post(PREFIX+"/local")
    async def upload(request:Request,filename:str=Query(min_length=1,max_length=255)):
        u=user(request)
        if "/" in filename or "\\" in filename or filename in (".","..") or filename!=clean(filename,255):
            raise HTTPException(400,"filename_must_be_basename")
        ext=Path(filename).suffix.lower().lstrip(".")
        if ext not in FORMATS: raise HTTPException(415,"unsupported_audio_format")
        try:
            if int(request.headers.get("content-length",0))>MAX_FILE: raise HTTPException(413,"file_too_large")
        except ValueError: raise HTTPException(400,"invalid_length")
        content=bytearray()
        async for chunk in request.stream():
            if len(content)+len(chunk)>MAX_FILE: raise HTTPException(413,"file_too_large")
            content.extend(chunk)
        blob=bytes(content)
        digest=hashlib.sha256(blob).hexdigest()
        with connect(path) as db:
            prior=db.execute("SELECT * FROM web_local_audio WHERE uid=? AND sha256=?",(u["id"],digest)).fetchone()
        if prior: return dict(track=model(dict(prior)),duplicate=True)
        from starlette.concurrency import run_in_threadpool
        metadata=await run_in_threadpool(parse,blob,filename,ext)
        f=filefor(path,dict(uid=u["id"],sha256=digest,ext=ext))
        made=False
        try:
            with connect(path) as db:
                db.execute("BEGIN IMMEDIATE")
                prior=db.execute("SELECT * FROM web_local_audio WHERE uid=? AND sha256=?",(u["id"],digest)).fetchone()
                if prior: return dict(track=model(dict(prior)),duplicate=True)
                count,size=db.execute("SELECT count(*),coalesce(sum(bytes),0) FROM web_local_audio WHERE uid=?",(u["id"],)).fetchone()
                pending_count,pending_size=db.execute("SELECT count(*),coalesce(sum(bytes),0) FROM web_local_cleanup WHERE uid=?",(u["id"],)).fetchone()
                if count+pending_count>=MAX_TRACKS or size+pending_size+len(blob)>MAX_OWNER_BYTES: raise HTTPException(413,"local_storage_limit")
                if f.exists(): raise HTTPException(409,"local_orphan")
                f.parent.mkdir(parents=True,exist_ok=True)
                # Revalidate after directory creation; only our private copy may be written.
                f=filefor(path,dict(uid=u["id"],sha256=digest,ext=ext))
                with f.open("xb") as out:
                    made=True;out.write(blob)
                rowid=db.execute("""INSERT INTO web_local_audio(uid,sha256,filename,ext,mime,bytes,title,artist,album,duration,
                       track_no,year,artists,cover,cover_mime,lyrics) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (u["id"],digest,filename,ext,FORMATS[ext],len(blob),*[metadata[k] for k in ("title","artist","album","duration","track_no","year","artists","cover","cover_mime","lyrics")])).lastrowid
                row=dict(db.execute("SELECT * FROM web_local_audio WHERE id=?",(rowid,)).fetchone())
        except Exception:
            if made: f.unlink(missing_ok=True)
            raise
        return dict(track=model(row),duplicate=False)

    @app.get(PREFIX+"/local/{id}/cover")
    def cover(request:Request,id:int):
        row=rowfor(path,user(request)["id"],id)
        if not row["cover"]: raise HTTPException(404,"cover_not_found")
        return Response(row["cover"],media_type=row["cover_mime"],headers={"Cache-Control":"private, no-store"})

    @app.delete(PREFIX+"/local/{id}")
    def delete(request:Request,id:int):
        u=user(request); row=rowfor(path,u["id"],id)
        f=filefor(path,row)
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM web_local_audio WHERE uid=? AND id=?",(u["id"],row["id"])).fetchone():
                raise HTTPException(404,"local_track_not_found")
            publicid=LOCAL_ID+row["id"]
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("web_local_likes","web_dislikes","web_plays"):
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE uid=? AND tid=?",(u["id"],publicid))
            if "web_local_playlist_tracks" in tables:
                db.execute("DELETE FROM web_local_playlist_tracks WHERE tid=? AND pid IN (SELECT id FROM user_playlists WHERE user_id=?)",(publicid,u["id"]))
            if f.exists():
                stat=f.stat()
                db.execute("INSERT OR REPLACE INTO web_local_cleanup(uid,sha256,ext,bytes,device,inode,mtime) VALUES(?,?,?,?,?,?,?)",(row["uid"],row["sha256"],row["ext"],stat.st_size,stat.st_dev,stat.st_ino,stat.st_mtime_ns))
            db.execute("DELETE FROM web_local_audio WHERE uid=? AND id=?",(u["id"],row["id"]))
        done=cleanup_pending(path,row["uid"],row["sha256"],row["ext"])
        return dict(ok=True,cleanup_pending=not done)
