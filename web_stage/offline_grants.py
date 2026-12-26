"""Independent, fail-closed offline/export grants for exact local library bytes.

No network provider, external URL, or general playback authorization is used.
Operator places a reviewed, bounded offline-grants.json next to isolated DB.
Absent/malformed/expired/revoked grant means no download or offline lease.
"""
from __future__ import annotations
import hashlib,json,re,time
from pathlib import Path
from urllib.parse import quote
from fastapi import HTTPException,Request
from fastapi.responses import Response
from web_stage import local_media
from web_stage.store import connect

PREFIX='/api/web/music/offline'
LEASE_SECONDS=1800

def denied():
    return HTTPException(403,'offline_not_allowed',headers={'Cache-Control':'private, no-store'})

def grant(path,uid,tid):
    f=path.parent/'offline-grants.json'
    try:
        if f.resolve()!=f or not f.is_file() or f.stat().st_nlink!=1 or f.stat().st_size>512*1024:raise ValueError()
        obj=json.loads(f.read_text(encoding='utf-8'))
        if set(obj)!={'grants'} or not isinstance(obj['grants'],list) or len(obj['grants'])>1000:raise ValueError()
        matches=[]
        for g in obj['grants']:
            if not isinstance(g,dict) or set(g)!={'uid','track_id','sha256','offline_allowed','download_allowed','expires_at'}:raise ValueError()
            if type(g['uid']) is not int or type(g['track_id']) is not int or type(g['expires_at']) is not int or type(g['offline_allowed']) is not bool or type(g['download_allowed']) is not bool or not isinstance(g['sha256'],str) or not re.fullmatch('[a-f0-9]{64}',g['sha256']):raise ValueError()
            if g['uid']==uid and g['track_id']==tid:matches.append(g)
        if len(matches)!=1 or not matches[0]['offline_allowed'] or matches[0]['expires_at']<=time.time():raise ValueError()
        return matches[0]
    except (OSError,ValueError,TypeError,KeyError,AttributeError):raise denied() from None

def resolve(path,uid,tid,mode,staging=None):
    g=grant(path,uid,tid)
    if mode=='local' and local_media.is_local_id(tid):
        row=local_media.rowfor(path,uid,tid)
        if row['sha256']!=g['sha256']:raise denied()
        f=local_media.filefor(path,row);size=row['bytes'];mime=row['mime'];title=row['title'];artist=row['artist'];ext=row['ext']
    elif mode=='staging' and staging is not None:
        with connect(path) as db:
            row=db.execute("SELECT title,artist,status FROM tracks WHERE id=?",(tid,)).fetchone()
        if not row or row['status']!='approved':raise denied()
        a=staging.asset(tid);f=a.file;size=a.size;mime=a.mime;title=row['title'];artist=row['artist'];ext=f.suffix.lower().lstrip('.')
        if getattr(staging,'owner_uid',None) not in (None,uid):raise denied()
        known=getattr(staging,'asset_sha256',{}).get(tid)
        if known is not None and known!=g['sha256']:raise denied()
    else:raise denied()
    if not f.is_file() or not 1<=size<=local_media.MAX_FILE or f.stat().st_size!=size or ext not in local_media.FORMATS or mime!=local_media.FORMATS[ext]:raise denied()
    name=local_media.clean(f'{artist} - {title}',100) or 'audio'
    name=re.sub(r'[^\w .-]','_',name).strip(' .') or 'audio'
    return {'sha256':g['sha256'],'bytes':size,'mime':mime,'filename':name+'.'+ext,'download_allowed':g['download_allowed'],'expires_at':min(g['expires_at'],int(time.time())+LEASE_SECONDS)},f

def premium_deadline(u,mode,export=False):
    from backend.web_rights import offline_deadline
    from web_stage.app import policy
    deadline=offline_deadline(u,policy(u,mode),'download_track' if export else 'offline_playback',content_allowed=True,days=LEASE_SECONDS/86400)
    if deadline is None:raise HTTPException(403,'premium_required',headers={'Cache-Control':'private, no-store'})
    return int(deadline.timestamp())

def install(app,path,user,mode,staging=None):
    @app.get(PREFIX+'/{tid}/grant')
    def info(request:Request,tid:int):
        u=user(request)
        cap=premium_deadline(u,mode)
        result,_=resolve(path,u['id'],tid,mode,staging)
        result['expires_at']=min(result['expires_at'],cap)
        if result['expires_at']<=time.time():raise denied()
        return Response(json.dumps(result),media_type='application/json',headers={'Cache-Control':'private, no-store'})

    @app.get(PREFIX+'/{tid}')
    def bytes_for_offline(request:Request,tid:int,export:bool=False):
        u=user(request)
        cap=premium_deadline(u,mode,export)
        meta,f=resolve(path,u['id'],tid,mode,staging)
        if export and not meta['download_allowed']:raise denied()
        # Bounded exact bytes, never reuse signed/temporary playback URL.
        try:
            before=f.stat()
            with f.open('rb') as stream:blob=stream.read(local_media.MAX_FILE+1)
            after=f.stat()
            if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns) or len(blob)!=meta['bytes'] or hashlib.sha256(blob).hexdigest()!=meta['sha256']:raise denied()
        except OSError:raise denied() from None
        # Verify current grant again in case the operator revoked it during reading.
        current=user(request)
        cap=min(cap,premium_deadline(current,mode,export))
        refreshed,_=resolve(path,current['id'],tid,mode,staging)
        refreshed['expires_at']=min(refreshed['expires_at'],cap)
        if current['id']!=u['id'] or refreshed['expires_at']<=time.time():raise denied()
        if refreshed['sha256']!=meta['sha256'] or export and not refreshed['download_allowed']:raise denied()
        return Response(blob,media_type=meta['mime'],headers={'Cache-Control':'private, no-store','X-Offline-SHA256':meta['sha256'],'X-Offline-Expires':str(refreshed['expires_at']),'Content-Disposition':("attachment; filename=audio; filename*=UTF-8''"+quote(meta['filename']) if export else 'inline'),'X-Content-Type-Options':'nosniff'})