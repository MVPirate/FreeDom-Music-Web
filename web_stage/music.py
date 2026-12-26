"""Authenticated, local-only web adapter to the existing catalog/database.
Synthetic audio is generated here, never fetched from real providers.
"""
import asyncio
import time
from collections import OrderedDict
from contextlib import nullcontext
import base64
import functools
import io
import math
import re
import struct
import wave
from pathlib import Path
from array import array
from web_stage import local_media
from fastapi import Request, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from web_stage import database
from web_stage.store import connect
from backend.playback_duration import durations_match

PREFIX = "/api/web/music"
FIXTURE_DURATION = 24
FIXTURES = [
    (101, "everybodysgonnawannadancewithme", "Studio 01"),
    (102, "Black FlaG3", "Studio 01"),
    (103, "What Up Gangsta", "Studio 01"),
    (104, "Урбан", "Studio 02"),
    (105, "Long title with wide glyphs Wfj — музыка", "Studio 02"),
]
FIXTURE_IDS = set(range(1, 10)) | {x[0] for x in FIXTURES}

def seed(path):
    """Only invoked for the explicitly synthetic stage database."""
    with connect(path) as db:
        if db.execute("SELECT version FROM web_synthetic").fetchone()[0] != 1:
            raise RuntimeError("Not a stage database")
        db.executemany("INSERT OR IGNORE INTO tracks(id,title,artist,status,duration) VALUES(?,?,?,'approved',?)",
                       [(id,title,artist,FIXTURE_DURATION) for id,title,artist in FIXTURES])
        db.execute("UPDATE tracks SET duration=? WHERE id BETWEEN 1 AND 9 AND (duration IS NULL OR duration=0)",(FIXTURE_DURATION,))
        for key,name,artistid,albumid,title,ids in [
            ("studio 01","Studio 01","stage-studio1","stage-album1","Studio Sessions", [101,102,103]),
            ("studio 02","Studio 02","stage-studio2","stage-album2","Urban Sessions", [104,105]),
        ]:
            db.execute("INSERT OR IGNORE INTO artist_catalog_bindings(artist_key,artist_name,yandex_artist_id,yandex_artist_name,updated_at,attempted_at) VALUES(?,?,?,?,1,1)",(key,name,artistid,name))
            db.execute("INSERT OR IGNORE INTO artist_catalog_albums(artist_key,album_id,title,year,release_type) VALUES(?,?,?,2026,'album')",(key,albumid,title))
            for pos,id in enumerate(ids,1):
                track=db.execute("SELECT title,artist FROM tracks WHERE id=?",(id,)).fetchone()
                db.execute("INSERT OR IGNORE INTO artist_catalog_tracks(artist_key,album_id,disc,position,yandex_track_id,title,artist,duration_ms,track_id) VALUES(?,?,1,?,?,?,?,?,?)",(key,albumid,pos,"stage-track"+str(id),track["title"],track["artist"],FIXTURE_DURATION*1000,id))
        # Existing synthetic playlist rows stay intact; add actual playlist membership only.
        db.execute("""INSERT INTO playlist_tracks(playlist_id,track_id,position)
          SELECT p.id, p.user_id, 0 FROM user_playlists p JOIN tracks t ON t.id=p.user_id
          WHERE p.user_id BETWEEN 1 AND 9 AND coalesce(p.is_system,0)=0 AND NOT EXISTS
          (SELECT 1 FROM playlist_tracks pt WHERE pt.playlist_id=p.id AND pt.track_id=p.user_id)""")

def track_model(row, liked, disliked=(),*,mode="preview",playable=None):
    row=dict(row)
    return dict(id=row["id"], title=row["title"], artist=row["artist"],
                duration=row.get("duration") or None, cover=row.get("cover"), album=row.get("album"),album_id=row.get("album_id"),artist_id=row.get("artist_id") or row["artist"],track_number=row.get("track_number"),year=row.get("year"), liked=row["id"] in liked, reaction="like" if row["id"] in liked else "dislike" if row["id"] in disliked else "neutral", mode=mode,playable=playable,recording_id=row.get("recording_id"),version_id=row.get("version_id"),version_label=row.get("version_label"),rights_reference=row.get("rights_reference"))

def album_id(artist,id):
    return base64.urlsafe_b64encode((artist+"\0"+id).encode()).decode().rstrip("=")

def decode_album(value):
    try:
        a,b=base64.urlsafe_b64decode(value+"="*((-len(value))%4)).decode().split("\0",1)
        if not a or not b: raise ValueError()
        return a,b
    except Exception:
        raise HTTPException(404,"album_not_found") from None

@functools.lru_cache(maxsize=14)
def _cached_audio(track_id):
    """Audible test signal, not a catalog recording. Frequency varies and is beat-modulated."""
    rate=16000
    buff=io.BytesIO()
    # All oscillator frequencies are integral; each waveform has a one-second period.
    # Only generate one period, then copy and apply the end fades to the actual ends.
    one=array("h",(int(((1+.6*math.sin(2*math.pi*2*i/rate))/1.6)*
        (math.sin(2*math.pi*(110+11*(track_id%12))*i/rate)*.45+
         math.sin(2*math.pi*55*i/rate)*.35)*10000) for i in range(rate)))
    samples=one*FIXTURE_DURATION
    fade_count=rate//20
    for i in range(fade_count):
        samples[i]=int(samples[i]*i/fade_count)
        samples[-1-i]=int(samples[-1-i]*(i+1)/fade_count)
    import sys
    if sys.byteorder!="little":samples.byteswap()
    with wave.open(buff,"wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(samples.tobytes())
    return buff.getvalue()

from threading import RLock
_audio_lock=RLock()
def synthetic_audio(track_id):
    # lru_cache may double-compute concurrent misses; serialize the cache entry point.
    with _audio_lock:return _cached_audio(track_id)
synthetic_audio.cache_clear=_cached_audio.cache_clear
synthetic_audio.cache_info=_cached_audio.cache_info
def media_response(data,request):
    total=len(data)
    headers={"Accept-Ranges":"bytes","Cache-Control":"private, no-store"}
    value=request.headers.get("range")
    status=200
    if value:
        m=re.fullmatch(r"bytes=(\d*)-(\d*)",value)
        if not m or not any(m.groups()): return Response(status_code=416,headers={**headers,"Content-Range":f"bytes */{total}"})
        first,last=m.groups()
        if first:
            start=int(first); end=min(total-1,int(last)) if last else total-1
        else:
            start=max(0,total-int(last)); end=total-1
        if start>end or start>=total: return Response(status_code=416,headers={**headers,"Content-Range":f"bytes */{total}"})
        data=data[start:end+1]; status=206
        headers["Content-Range"]=f"bytes {start}-{end}/{total}"
    headers["Content-Length"]=str(len(data))
    return Response(b"" if request.method=="HEAD" else data,status_code=status,media_type="audio/wav",headers=headers)

class Reaction(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    liked: bool

# The legacy search_cache is provider candidate storage, not a catalog page cache.
# Reuse its transactional revision invalidation pattern, never its media URL rows.
class _PublicPages:
    def __init__(self):
        self.entries=OrderedDict();self.lock=asyncio.Lock();self.hits=0;self.misses=0;self.metrics={}
    def observe(self,**samples):
        for key,value in samples.items():
            count,total,maximum=self.metrics.get(key,(0,0,0))
            self.metrics[key]=(count+1,total+value,max(maximum,value))
    def profile(self):
        return {"hits":self.hits,"misses":self.misses,"pages":len(self.entries),**{key:{"count":count,"mean_ms":total/count,"max_ms":maximum} for key,(count,total,maximum) in self.metrics.items()}}
    async def get(self,key,loader):
        def hit():
            value=self.entries.get(key)
            if value and time.monotonic()-value[0]<600:
                self.entries.move_to_end(key);self.hits+=1;return value[1]
        if (value:=hit()) is not None:return value
        # Bounded global miss lane coalesces identical requests and prevents
        # unbounded legacy album ranking workers under distinct-query bursts.
        async with self.lock:
            if (value:=hit()) is not None:return value
            self.misses+=1;value=await loader()
            self.entries[key]=(time.monotonic(),value)
            while len(self.entries)>128:self.entries.popitem(last=False)
            return value


def _initialize_public_pages(path,mode):
    with connect(path) as db:
        from web_stage.library_data import require_stage
        require_stage(db,mode)
        from web_stage.catalog_stage import initialize
        initialize(db)
        db.execute("CREATE TABLE IF NOT EXISTS web_public_catalog_revision (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)")
        db.execute("INSERT OR IGNORE INTO web_public_catalog_revision VALUES(1,0)")
        for table in ("tracks","artist_catalog_bindings","artist_catalog_albums","artist_catalog_tracks","vk_catalog_albums","vk_catalog_entries","web_catalog_recordings"):
            for event in ("INSERT","UPDATE","DELETE"):
                operation=event
                if table=="tracks" and event=="UPDATE":
                    operation="UPDATE OF id,title,artist,duration,status,download_count"
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS web_public_rev_{table}_{event.lower()} AFTER {operation} ON {table}
                    BEGIN UPDATE web_public_catalog_revision SET revision=revision+1 WHERE id=1; END""")
        db.execute("CREATE INDEX IF NOT EXISTS web_public_track_status_id ON tracks(status,id DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS web_public_artist_track ON artist_catalog_tracks(track_id)")
        db.execute("CREATE INDEX IF NOT EXISTS web_public_vk_track ON vk_catalog_entries(track_id)")

def install(app,path,identity,check,*,mode="preview",external=None,staging_music=None,metadata_search=None):
    if mode not in ("preview","local","external","staging"): raise ValueError("invalid music mode")
    if mode=="staging":
        from web_stage.staging_music import StagingMusic
        staging_music=staging_music or StagingMusic.load(path)
        if staging_music.path!=path:raise RuntimeError("staging audio database mismatch")
    else:local_media.initialize(path)
    if mode!="local":_initialize_public_pages(path,mode)
    public_pages=_PublicPages()
    owner_uid=getattr(staging_music,"owner_uid",None) if mode=="staging" else None
    app.state.public_music_pages=public_pages
    # The legacy catalog helpers bind globally in the local stage process.
    def user(request,db=None):
        if Path(database.DB_PATH).resolve()!=path.resolve():
            raise HTTPException(503,"catalog_isolation")
        with (connect(path) if db is None else nullcontext(db)) as db:
            u,_=identity(request,db)
            if owner_uid is not None and u["id"]!=owner_uid:raise HTTPException(403,"access_denied")
            return u
    def decorate(rows,db=None):
        if not rows:return []
        rows=[dict(t) for t in rows]
        ids=[t["id"] for t in rows]
        marks=",".join("?" for _ in ids)
        with (connect(path) if db is None else nullcontext(db)) as db:
            entries=db.execute(f"""SELECT e.track_id,a.title AS album,a.year,b.artist_name,e.album_id,e.position,
                a.cover IS NOT NULL has_cover FROM artist_catalog_tracks e
                JOIN artist_catalog_albums a USING(artist_key,album_id)
                JOIN artist_catalog_bindings b USING(artist_key) WHERE e.track_id IN ({marks})
                ORDER BY CASE WHEN lower(a.release_type)='single' THEN 0 ELSE 1 END,a.year,e.album_id""",ids)
            metadata={}
            for e in entries:metadata.setdefault(e["track_id"],dict(e))
            vk=db.execute(f"""SELECT e.track_id,a.title AS album,a.year,a.artist AS artist_name,e.album_id,e.position
                 FROM vk_catalog_entries e JOIN vk_catalog_albums a USING(album_id) WHERE e.track_id IN ({marks})""",ids)
            for e in vk:metadata.setdefault(e["track_id"],dict(e,has_cover=False))
            identities={}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_catalog_recordings'").fetchone():
                identities={r["track_id"]:dict(r) for r in db.execute(f"SELECT track_id,recording_id,version_id,version_label FROM web_catalog_recordings WHERE track_id IN ({marks})",ids)}
        for t in rows:
            t.update(identities.get(t["id"],{}))
            e=metadata.get(t["id"])
            if e:
                aid=album_id(e["artist_name"],e["album_id"])
                t.update(album=e["album"],year=e["year"],artist_id=e["artist_name"],album_id=aid,track_number=e["position"],
                    cover=f"{PREFIX}/catalog/album-cover/{aid}" if e["has_cover"] else None)
        return rows
    def allowed_ids():
        if mode=="staging":
            values=staging_music.available_ids()
            if external is not None and external.enabled and external.proxy is not None:
                values.update(external.proxy.rules)
            return values
        if mode=="preview":return FIXTURE_IDS
        return set()
    if mode=="staging":app.state.catalog_playable_ids=allowed_ids
    def models(rows,likes,disliked):
        result=[]
        for t in rows:
            t=dict(t);source_mode=mode;playable=False
            if mode=="staging":
                try:
                    t["rights_reference"]=staging_music.asset(t["id"]).rights_reference
                    playable=True
                    if owner_uid is not None and t["id"] in staging_music.private:t["cover"]=f"{PREFIX}/owner-cover/{t['id']}"
                except HTTPException:
                    if external is not None and external.enabled and external.proxy is not None and t["id"] in external.proxy.rules:
                        source_mode="external";playable=True
            elif mode=="preview":playable=t["id"] in FIXTURE_IDS
            result.append(track_model(t,likes,disliked,mode=source_mode,playable=playable))
        return result
    def album_model(artist,a,local_cover=False):
        aid=album_id(artist,a["album_id"])
        return dict(id=aid,title=a["title"],artist=artist,year=a.get("year"),
                    cover=f"{PREFIX}/catalog/album-cover/{aid}" if local_cover else None,
                    count=a.get("track_count"),available_count=a.get("available_count"))
    def album_models(artist,albums):
        from backend.artist_catalog_store import metadata_key
        with connect(path) as db:
            covers={r[0] for r in db.execute("SELECT album_id FROM artist_catalog_albums WHERE artist_key=? AND cover IS NOT NULL",(metadata_key(artist),))}
        return [album_model(artist,a,a["album_id"] in covers) for a in albums]
    def dislikes(uid):
        with connect(path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_dislikes'").fetchone(): return set()
            return {r[0] for r in db.execute("SELECT tid FROM web_dislikes WHERE uid=?",(uid,))}
    async def approved(id):
        row=await database.get_track_by_id(id,approved_only=True)
        if not row: raise HTTPException(404,"track_not_found")
        return row
    async def available(id):
        row=await approved(id)
        # No external media or local path lookup. This adapter may only use generated fixtures.
        if id not in FIXTURE_IDS or not durations_match((row.get("duration") or 0)*1000,FIXTURE_DURATION*1000):
            raise HTTPException(503,"source_unavailable_in_local_stage")
        return row

    @app.get(PREFIX+"/mode")
    def music_mode(request:Request):
        user(request)
        return dict(mode=mode,external_enabled=mode in ("external","staging") and external is not None and external.enabled and (mode!="staging" or external.proxy is not None),authorized_assets=len(staging_music.available_ids()) if mode=="staging" else 0,metadata_sources=list(app.state.metadata_search.enabled))

    @app.get(PREFIX+"/credits")
    def music_credits(request:Request):
        user(request)
        return {"items":staging_music.credits() if mode=="staging" else []}

    @app.get(PREFIX+"/owner-cover/{id}")
    def owner_cover(request:Request,id:int):
        u=user(request)
        if owner_uid is None or u["id"]!=owner_uid:raise HTTPException(404,"cover_not_found")
        with connect(path) as db:
            row=db.execute("SELECT 1 FROM tracks WHERE id=? AND status='approved' AND import_source='web_local' AND uploaded_by=?",(id,owner_uid)).fetchone()
        if not row:raise HTTPException(404,"cover_not_found")
        return Response(staging_music.cover(id),media_type="image/jpeg",headers={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"})

    def private_user(request):
        u=user(request)
        if mode!="local": raise HTTPException(503,"local_media_mode_required")
        return u
    if mode!="staging":local_media.install(app,path,private_user)
    from web_stage import offline_grants
    offline_grants.install(app,path,user,mode,staging_music)
    from web_stage import external_adapter
    external_adapter.install(app,user,mode,external)
    from web_stage import metadata_search as metadata_api
    if metadata_search is None and mode in ("preview","staging"):
        metadata_search=metadata_api.configured_snapshot(mode=mode)
    def owner_metadata_models(u,proposals):
        if mode!='staging' or owner_uid is None or u['id']!=owner_uid:return {}
        if not proposals:return {}
        ids=list({proof[0] for _,proof in proposals});marks=','.join('?' for _ in ids)
        with connect(path) as db:
            rows={r['id']:dict(r) for r in db.execute(f"""SELECT t.id,t.title,t.artist,t.duration FROM tracks t
                JOIN web_owner_likes_map m ON m.track_id=t.id
                WHERE t.id IN ({marks}) AND t.status='approved' AND t.import_source='web_local'
                AND t.uploaded_by=? AND m.audio_available=1""",(*ids,owner_uid))}
            liked={r[0] for r in db.execute(f"SELECT track_id FROM likes WHERE user_id=? AND track_id IN ({marks})",(owner_uid,*ids))}
            disliked={r[0] for r in db.execute(f"SELECT tid FROM web_dislikes WHERE uid=? AND tid IN ({marks})",(owner_uid,*ids))}
        result={}
        for card,(tid,ident,digest) in proposals:
            r=rows.get(tid)
            if r is None or r['title']!=card['title'] or r['artist']!=', '.join(card['artists']) or not r['duration'] or not card['duration_ms'] or abs(r['duration']*1000-card['duration_ms'])>1000:continue
            if tid not in staging_music.private or staging_music.identities.get(tid)!=ident or staging_music.asset_sha256.get(tid)!=digest:continue
            try:asset=staging_music.asset(tid)
            except HTTPException:continue
            if not durations_match(asset.duration*1000,card['duration_ms']):continue
            r.update(cover=f"{PREFIX}/owner-cover/{tid}",rights_reference=asset.rights_reference)
            result[card['key']]=track_model(r,liked,disliked,mode='staging',playable=True)
        return result
    metadata_api.install(app,path,user,metadata_search,mode=mode,owner_models=owner_metadata_models)

    @app.get(PREFIX+"/search")
    async def search(request:Request,q:str=Query(default="",max_length=160),offset:int=Query(0,ge=0,le=10000),
                     limit:int=Query(50,ge=1,le=100),category:str=Query("all",pattern="^(all|tracks|artists|albums|playlists)$")):
        started=time.perf_counter()
        q=q.strip()
        if mode=="local":
            u=user(request)
            tracks=local_media.local_tracks(path,u["id"],q,offset,limit+1)
            with connect(path) as db:
                local_media.register_fold(db)
                names=[r[0] for r in db.execute("""SELECT DISTINCT artist FROM web_local_audio WHERE uid=? AND instr(web_fold(artist),web_fold(?))>0 ORDER BY artist LIMIT ? OFFSET ?""",(u["id"],q,limit+1,offset))]
                albums=[dict(r) for r in db.execute("""SELECT DISTINCT album AS title,artist FROM web_local_audio WHERE uid=? AND album IS NOT NULL AND (instr(web_fold(album),web_fold(?))>0 OR instr(web_fold(artist),web_fold(?))>0) ORDER BY album,artist LIMIT ? OFFSET ?""",(u["id"],q,q,limit+1,offset))]
                playlists=[dict(r) for r in db.execute("SELECT id,title FROM user_playlists WHERE user_id=? AND instr(web_fold(title),web_fold(?))>0 ORDER BY id LIMIT ? OFFSET ?",(u["id"],q,limit+1,offset))]
            sizes={"tracks":len(tracks),"artists":len(names),"albums":len(albums),"playlists":len(playlists)}
            more=any(s>limit for s in sizes.values()) if category=="all" else sizes[category]>limit
            return dict(tracks=tracks[:limit] if category in ("all","tracks") else [],artists=[dict(id=n,name=n) for n in names[:limit]] if category in ("all","artists") else [],
                albums=[dict(id="local:"+album_id(t["artist"],t["title"]),title=t["title"],artist=t["artist"]) for t in albums[:limit]] if category in ("all","albums") else [],
                playlists=playlists[:limit] if category in ("all","playlists") else [],next_offset=offset+limit if more else None)
        want=lambda name:category in ("all",name)
        # Auth is always fresh; only public metadata crosses users. Revision
        # read occurs after auth, with no user IDs in the cache key or payload.
        with connect(path) as db:
            u=user(request,db)
            revision=None if category=="playlists" else db.execute("SELECT revision FROM web_public_catalog_revision WHERE id=1").fetchone()[0]
        authorized=time.perf_counter()
        async def load_public():
            tracks=[];artists=[];albums=[]
            words=[w for w in re.sub(r'[^\w\s]',' ',q).split() if len(w)>=2]
            expression=" AND ".join('"'+w+'"*' for w in words)
            with connect(path) as db:
                if want("tracks"):
                    if q and words:
                        tracks=[dict(t) for t in db.execute("""SELECT t.id,t.title,t.artist,t.duration FROM tracks_fts f
                            JOIN tracks t ON t.id=f.rowid WHERE tracks_fts MATCH ? AND t.status='approved'
                            ORDER BY t.download_count DESC,t.id LIMIT ? OFFSET ?""",(expression,limit+1,offset))]
                    elif not q:
                        tracks=[dict(t) for t in db.execute("SELECT id,title,artist,duration FROM tracks WHERE status='approved' ORDER BY id DESC LIMIT ? OFFSET ?",(limit+1,offset))]
                    tracks=decorate(tracks,db)
                if want("artists"):
                    if not q and mode=="staging":
                        rows=db.execute("SELECT artist_name FROM artist_catalog_bindings ORDER BY artist_key LIMIT ? OFFSET ?",(limit+1,offset))
                    elif not q:
                        rows=db.execute("SELECT DISTINCT artist FROM tracks WHERE status='approved' ORDER BY artist LIMIT ? OFFSET ?",(limit+1,offset))
                    elif words:
                        rows=db.execute("""SELECT DISTINCT t.artist FROM tracks_fts f JOIN tracks t ON t.id=f.rowid
                            WHERE tracks_fts MATCH ? AND t.status='approved' ORDER BY t.artist LIMIT ? OFFSET ?""",(expression,limit+1,offset))
                    else:rows=()
                    artists=[dict(id=r[0],name=r[0]) for r in rows]
                if want("albums") and not q:
                    albums=[dict(r) for r in db.execute("""SELECT a.album_id,a.title,b.artist_name AS artist FROM artist_catalog_albums a
                        JOIN artist_catalog_bindings b USING(artist_key) ORDER BY a.title LIMIT ? OFFSET ?""",(limit+1,offset))]
            if want("albums") and q:
                # Preserve actual legacy title/credit/year and VK alias ranking.
                albums=(await database.search_catalog_albums(q,limit=min(offset+limit+1,1000)))[offset:offset+limit+1]
            # Never keep raw DB provider paths/URLs or user data in this cache.
            return tracks,artists,[album_model(a["artist"],a) for a in albums]
        for _ in range(2):
            # Playlist-only query text is private and never enters public cache keys.
            if category=="playlists":tracks,artists,albums=[],[],[]
            elif owner_uid is not None:tracks,artists,albums=await load_public()
            else:tracks,artists,albums=await public_pages.get((revision,q,offset,limit,category),load_public)
            public_done=time.perf_counter()
            likes=set();disliked=set();playlists=[]
            with connect(path) as db:
                db.execute("BEGIN")
                latest=revision if category=="playlists" else db.execute("SELECT revision FROM web_public_catalog_revision WHERE id=1").fetchone()[0]
                if latest!=revision:
                    revision=latest;continue
                if tracks:
                    ids=[t["id"] for t in tracks[:limit]];marks=",".join("?" for _ in ids)
                    likes={r[0] for r in db.execute(f"SELECT track_id FROM likes WHERE user_id=? AND track_id IN ({marks})",(u["id"],*ids))}
                    disliked={r[0] for r in db.execute(f"SELECT tid FROM web_dislikes WHERE uid=? AND tid IN ({marks})",(u["id"],*ids))}
                if want("playlists"):
                    local_media.register_fold(db)
                    playlists=[dict(p) for p in db.execute("SELECT id,title FROM user_playlists WHERE user_id=? AND instr(web_fold(title),web_fold(?))>0 ORDER BY id LIMIT ? OFFSET ?",(u["id"],q,limit+1,offset))]
            break
        else:
            # Under rapid concurrent edits, don't return an invalidated page.
            raise HTTPException(503,"catalog_updating_retry")
        private_done=time.perf_counter()
        sizes={"tracks":len(tracks),"artists":len(artists),"albums":len(albums),"playlists":len(playlists)}
        more=any(s>limit for s in sizes.values()) if category=="all" else sizes[category]>limit
        result=dict(tracks=models(tracks[:limit],likes,disliked), artists=artists[:limit],albums=albums[:limit],playlists=playlists[:limit],next_offset=offset+limit if more else None)
        public_pages.observe(auth_ms=(authorized-started)*1000,public_ms=(public_done-authorized)*1000,private_sql_ms=(private_done-public_done)*1000,model_ms=(time.perf_counter()-private_done)*1000)
        return result
    @app.get(PREFIX+"/wave")
    async def wave(request:Request,limit:int=Query(20,ge=1,le=50),exclude:list[int]=Query(default=[],max_length=200)):
        u=user(request)
        from web_stage.wave_v1 import recommend
        return await recommend(path,u["id"],limit,mode,FIXTURE_IDS,excluded=exclude,authorized_ids=staging_music.available_ids() if mode=="staging" else None)
    @app.get(PREFIX+"/catalog/artist-cover/{id:path}")
    async def artist_cover(request:Request,id:str):
        user(request)
        jpeg=await database.get_artist_cover(id)
        if not jpeg: raise HTTPException(404,"cover_not_found")
        return Response(jpeg,media_type="image/jpeg")
    @app.get(PREFIX+"/catalog/album-cover/{id}")
    async def album_cover(request:Request,id:str):
        user(request);artist,key=decode_album(id)
        cover=await database.get_artist_album_cover(artist,key)
        if not cover or cover[1] not in ("image/jpeg","image/png","image/webp"):raise HTTPException(404,"cover_not_found")
        return Response(cover[0],media_type=cover[1])

    @app.get(PREFIX+"/artist/{id:path}")
    async def artist(request:Request,id:str,offset:int=Query(0,ge=0),limit:int=Query(50,ge=1,le=100)):
        u=user(request)
        if mode=="local":
            tracks=local_media.local_tracks(path,u["id"],offset=offset,limit=limit+1,artist=id)
            with connect(path) as db:
                albums=[dict(r) for r in db.execute("""SELECT album AS title,artist,min(year) AS year,count(*) AS count,
                    min(CASE WHEN cover IS NOT NULL THEN id END) AS cover_id FROM web_local_audio
                    WHERE uid=? AND album IS NOT NULL AND (artist=? OR EXISTS(SELECT 1 FROM json_each(artists) WHERE value=?)) GROUP BY album,artist ORDER BY album LIMIT 100""",(u["id"],id,id))]
            return dict(id=id,name=id,artist=id,tracks=tracks[:limit],albums=[dict(id="local:"+album_id(a["artist"],a["title"]),title=a["title"],artist=a["artist"],year=a["year"],count=a["count"],cover=f"{PREFIX}/local/{local_media.LOCAL_ID+a['cover_id']}/cover" if a["cover_id"] else None) for a in albums],
                        next_offset=offset+limit if len(tracks)>limit else None)
        tracks,profile=await database.get_artist_tracks(id,limit=limit+1,offset=offset)
        likes=set(await database.get_user_liked_track_ids(u["id"]))
        disliked=dislikes(u["id"])
        albums=album_models(profile["artist"],await database.get_artist_albums(id,limit=100))
        from urllib.parse import quote
        return dict(id=id,name=profile["artist"],artist=profile["artist"],cover=f"{PREFIX}/catalog/artist-cover/{quote(id,safe='')}" if profile["has_custom_cover"] else None,
                    tracks=models(decorate(tracks[:limit]),likes,disliked),albums=albums,
                    track_count=profile["track_count"],next_offset=offset+limit if len(tracks)>limit else None)

    @app.get(PREFIX+"/album/{id}")
    async def album(request:Request,id:str,offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=100)):
        u=user(request)
        if id.startswith("local:"):
            if mode!="local": raise HTTPException(404,"album_not_found")
            artist,title=decode_album(id[6:])
            tracks=local_media.local_tracks(path,u["id"],offset=offset,limit=limit+1,artist=artist,album=title,sort="track")
            with connect(path) as db:
                metadata=db.execute("SELECT min(year) AS year,count(*) AS count,min(CASE WHEN cover IS NOT NULL THEN id END) AS cover_id FROM web_local_audio WHERE uid=? AND artist=? AND album=?",(u["id"],artist,title)).fetchone()
                others=[dict(r) for r in db.execute("SELECT album AS title,min(year) AS year,count(*) AS count FROM web_local_audio WHERE uid=? AND artist=? AND album IS NOT NULL AND album!=? GROUP BY album LIMIT 100",(u["id"],artist,title))]
            if not metadata["count"]:raise HTTPException(404,"album_not_found")
            return dict(id=id,title=title,artist=artist,year=metadata["year"],count=metadata["count"],
                        cover=f"{PREFIX}/local/{local_media.LOCAL_ID+metadata['cover_id']}/cover" if metadata["cover_id"] else None,
                        tracks=tracks[:limit],albums=[dict(id="local:"+album_id(artist,a["title"]),artist=artist,**a) for a in others],
                        next_offset=offset+limit if len(tracks)>limit else None)
        artist,key=decode_album(id)
        album=await database.get_artist_album(artist,key)
        if album is None: raise HTTPException(404,"album_not_found")
        likes=set(await database.get_user_liked_track_ids(u["id"]))
        disliked=dislikes(u["id"])
        entries=[e for e in album["tracks"] if e.get("id") or e.get("track_id")]
        visible=entries[offset:offset+limit+1]
        ids=[e.get("id") or e.get("track_id") for e in visible[:limit]]
        tracks=[]
        if ids:
            with connect(path) as db:
                marks=",".join("?" for _ in ids)
                rows={r["id"]:dict(r) for r in db.execute(f"SELECT id,title,artist,duration FROM tracks WHERE status='approved' AND id IN ({marks})",ids)}
            for e,i in zip(visible,ids):
                if i in rows:
                    tracks.append(dict(rows[i],album=album["title"],year=album.get("year"),album_id=id,artist_id=artist,track_number=e.get("position")))
        others=album_models(artist,[a for a in await database.get_artist_albums(artist,limit=100) if a["album_id"]!=key])
        cover=await database.get_artist_album_cover(artist,key)
        return dict(id=id,title=album["title"],artist=artist,year=album.get("year"),count=len(entries),
                    cover=f"{PREFIX}/catalog/album-cover/{id}" if cover else None,
                    tracks=models(decorate(tracks),likes,disliked),albums=others,next_offset=offset+limit if len(visible)>limit else None)
    @app.get(PREFIX+"/playlist/{id}")
    async def playlist(request:Request,id:int):
        u=user(request)
        from web_stage.library_data import playlist_result
        with connect(path) as db:
            return playlist_result(db,u["id"],id,detail=True,offset=0,limit=200,playable_ids=allowed_ids() if mode=="staging" else None)
    @app.get(PREFIX+"/prepare/{id}")
    async def prepare(request:Request,id:int):
        u=user(request)
        if mode=="local" and local_media.is_local_id(id): return local_media.prepare(path,u["id"],id)
        if mode=="staging":
            row=await approved(id)
            # Preparing one source must not stat unrelated assets or rebuild the
            # whole inventory on every (including prefetch) switch. Fresh target
            # identity checks remain in asset(), models() and prepare().
            try:
                staging_music.asset(id)
            except HTTPException:
                raise HTTPException(503,"staging_media_not_authorized") from None
            likes=set(await database.get_user_liked_track_ids(u["id"]))
            return staging_music.prepare(id,models(decorate([row]),likes,dislikes(u["id"]))[0])
        if mode!="preview": raise HTTPException(503,"source_unavailable_in_this_mode")
        row=await available(id)
        from starlette.concurrency import run_in_threadpool
        await run_in_threadpool(synthetic_audio,id)
        likes=set(await database.get_user_liked_track_ids(u["id"]))
        disliked=dislikes(u["id"])
        return dict(track=track_model(decorate([row])[0],likes,disliked),url=f"{PREFIX}/stream/{id}",mime="audio/wav",expires=None)

    @app.api_route(PREFIX+"/stream/{id}",methods=["GET","HEAD"])
    def stream(request:Request,id:int):
        u=user(request)
        if mode=="local" and local_media.is_local_id(id): return local_media.stream(path,u["id"],id)
        if mode=="staging":
            with connect(path) as db:
                row=db.execute("SELECT status FROM tracks WHERE id=?",(id,)).fetchone()
            check(row and row["status"]=="approved",404)
            return staging_music.stream(id)
        if mode!="preview": raise HTTPException(503,"source_unavailable_in_this_mode")
        with connect(path) as db:
            row=db.execute("SELECT duration,status FROM tracks WHERE id=?",(id,)).fetchone()
        check(row and row["status"]=="approved",404)
        if id not in FIXTURE_IDS or not durations_match((row["duration"] or 0)*1000,FIXTURE_DURATION*1000):
            raise HTTPException(503,"source_unavailable_in_local_stage")
        return media_response(synthetic_audio(id),request)

    @app.get(PREFIX+"/lyrics/{id}")
    async def lyrics(request:Request,id:int):
        u=user(request)
        if mode=="local" and local_media.is_local_id(id):
            row=local_media.rowfor(path,u["id"],id)
            from backend.tide_lyrics import parse_lrc
            raw=row.get("lyrics") or ""
            lines=parse_lrc(raw)
            return dict(lines=lines,plain=None if lines else raw or None)
        await approved(id)
        # Lyrics here are deliberately original synthetic test lines.
        lines=[dict(time=0,text="Synthetic demonstration"),dict(time=6,text="Follow the pulse"),dict(time=12,text="Music moves in time")] if mode=="preview" and id in (101,103) else []
        return dict(lines=lines)

    @app.put(PREFIX+"/reaction/{id}")
    async def reaction(request:Request,id:int,body:Reaction):
        u=user(request)
        from web_stage.library_data import set_reaction
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            result=set_reaction(db,u["id"],id,"like" if body.liked else "neutral")
        return {"liked":result["liked"]}
