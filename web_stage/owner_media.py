"""Owner-only, pre-enrolled read-only mount overlay for isolated web staging.

No production paths, credentials, source discovery or audio copy. Enrollment
must verify SHA256 against the approved exact source and its stat identity.
The service validates exact read-only mountpoints and stat identity on access;
it never rehashes the full inventory on each request.
"""
from __future__ import annotations
import io
import json
import math
import os
import re
import stat
import time
from collections import OrderedDict
from threading import RLock, BoundedSemaphore
from pathlib import Path
from fastapi import HTTPException
from web_stage.store import connect
from web_stage.staging_music import Asset,StagingMusic
from backend.playback_duration import durations_match
from web_stage.local_media import MAX_FILE

LIMIT=1000


def _read_only_mounts():
    """Linux exact mountpoints only; never a broad parent/directory mount."""
    try:
        lines=Path('/proc/self/mountinfo').read_text(encoding='utf-8').splitlines()
    except OSError:
        raise RuntimeError('owner media requires a verified Linux mount namespace') from None
    result=set()
    for line in lines:
        fields=line.split()
        if len(fields)<7 or 'ro' not in fields[5].split(','):continue
        mount=re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),fields[4])
        result.add(Path(mount))
    return result


def _owner_marker(config,manifest):
    """Persistent marker prevents accidental boot with expanded audience."""
    with connect(config.db_path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_owner_pilot'").fetchone():
            if manifest is not None or db.execute("SELECT 1 FROM tracks WHERE import_source='web_local' LIMIT 1").fetchone():raise RuntimeError('owner enrollment marker missing')
            return None
        rows=db.execute('SELECT owner_telegram_id,owner_uid,batch_id FROM web_owner_pilot').fetchall()
        if not rows:
            if manifest is not None:raise RuntimeError('owner enrollment marker missing')
            # Defense: an empty marker cannot leave orphan private cards visible.
            if db.execute("SELECT 1 FROM tracks WHERE import_source='web_local' LIMIT 1").fetchone():raise RuntimeError('private enrollment marker missing')
            return None
        if len(rows)!=1:raise RuntimeError('invalid owner enrollment marker')
        owner,uid,batch=rows[0]
        if config.allowed_ids!=frozenset({owner}) or config.admin_ids!=frozenset({owner}):
            raise RuntimeError('owner media requires exact singleton owner/admin allowlist')
        if not db.execute('SELECT 1 FROM users WHERE id=? AND telegram_id=?',(uid,owner)).fetchone():
            raise RuntimeError('owner account mapping mismatch')
        if manifest is None:raise RuntimeError('owner enrollment requires explicit manifest or rollback')
        return owner,uid,batch


def _owner_mime(name,head,size):
    """Container signature only; actual audio-only codec verified at enrollment."""
    if name.endswith('.mp3'):
        if head.startswith(b'ID3') or len(head)>=2 and head[0]==255 and head[1]&224==224:
            return 'audio/mpeg'
    elif name.endswith('.m4a') and len(head)>=16 and head[4:8]==b'ftyp':
        box=int.from_bytes(head[:4],'big')
        # Ordinary ISO BMFF ftyp, with minor version and 4-byte compatible brands.
        if 16<=box<=size and (box-16)%4==0 and head[8:12] in (b'M4A ',b'isom',b'iso2',b'iso5',b'iso6',b'mp41',b'mp42'):
            return 'audio/mp4'
    raise ValueError('owner asset container mismatch')


def _stat_key(value):
    return (value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns)


_COVER_LIMIT=4*1024*1024
_COVER_PIXELS=4_000_000


def _syncsafe(raw):
    if len(raw)!=4 or any(x&128 for x in raw):raise ValueError('invalid tag size')
    return (raw[0]<<21)|(raw[1]<<14)|(raw[2]<<7)|raw[3]


def _apic(file,size):
    """ID3v2.3/2.4 only, no compressed, encrypted or unsynced frames."""
    head=file.read(10)
    if len(head)!=10 or head[:3]!=b'ID3' or head[3] not in (3,4) or head[5]&128:return None
    length=_syncsafe(head[6:10])
    if length>_COVER_LIMIT or length+10>size:return None
    body=file.read(length);pos=0
    if len(body)!=length:return None
    if head[5]&64:
        pos=4+int.from_bytes(body[:4],'big') if head[3]==3 else _syncsafe(body[:4])
        if pos<6 or pos>len(body):return None
    for _ in range(512):
        if pos+10>length or not body[pos]:break
        kind=body[pos:pos+4];raw=body[pos+4:pos+8]
        count=int.from_bytes(raw,'big') if head[3]==3 else _syncsafe(raw)
        start=pos+10;end=start+count
        if end>length or count<=0:return None
        flags=body[pos+8:pos+10];pos=end
        if kind!=b'APIC' or flags!=b'\0\0':continue
        frame=body[start:end]
        if not frame or frame[0]>3:continue
        mime_end=frame.find(b'\0',1)
        if mime_end<1 or frame[1:mime_end].lower() not in (b'image/jpeg',b'image/png',b'image/jpg') or mime_end+2>len(frame):continue
        desc=mime_end+2
        if frame[0] in (0,3):
            end_desc=frame.find(b'\0',desc);offset=end_desc+1 if end_desc>=0 else len(frame)
        else:
            offset=len(frame)
            for i in range(desc,len(frame)-1,2):
                if frame[i:i+2]==b'\0\0':offset=i+2;break
        if offset<len(frame):return frame[offset:]
    return None


def _covr(file,size):
    """Walk only standard BMFF metadata containers; never read mdat/audio."""
    budget=4096
    def boxes(start,end):
        nonlocal budget
        while start+8<=end:
            budget-=1
            if budget<0:raise ValueError('too many boxes')
            file.seek(start);header=file.read(8)
            if len(header)!=8:return
            length=int.from_bytes(header[:4],'big');kind=header[4:];payload=start+8
            if length==1:
                ext=file.read(8)
                if len(ext)!=8:return
                length=int.from_bytes(ext,'big');payload+=8
            elif length==0:length=end-start
            stop=start+length
            if stop<payload or stop>end:return
            yield kind,payload,stop
            start=stop
    def lookup(start,end,kinds):
        kind=kinds[0]
        for name,payload,stop in boxes(start,end):
            if name!=kind:continue
            if len(kinds)==1:yield payload,stop
            else:yield from lookup(payload+(4 if name==b'meta' else 0),stop,kinds[1:])
    for path in ((b'moov',b'udta',b'meta',b'ilst',b'covr',b'data'),(b'moov',b'meta',b'ilst',b'covr',b'data')):
        for start,end in lookup(0,size,path):
            if not 8<end-start<=_COVER_LIMIT+8:continue
            file.seek(start);header=file.read(8)
            if len(header)==8 and int.from_bytes(header[:4],'big') in (13,14):
                return file.read(end-start-8)
    return None


def _thumbnail(raw):
    from PIL import Image
    if not raw or len(raw)>_COVER_LIMIT:return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in ('JPEG','PNG') or img.width*img.height>_COVER_PIXELS:return None
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            img.thumbnail((256,256))
            output=io.BytesIO();img.convert('RGB').save(output,format='JPEG',quality=82,optimize=False)
        data=output.getvalue()
        return data if len(data)<=128*1024 else None
    except Exception:return None

class OwnerStagingMusic(StagingMusic):
    def __init__(self,public,uid,assets,identities,asset_sha256):
        self.public=public;self.path=public.path;self.root=self.path.parent/'owner_media';self.owner_uid=uid
        self.private={a.track_id:a for a in assets};self.identities=identities;self.asset_sha256=dict(asset_sha256)
        if set(self.private)!=set(self.asset_sha256):raise RuntimeError('owner digest inventory mismatch')
        if self.private.keys() & public.assets.keys():raise RuntimeError('owner/public asset collision')
        self.assets={**public.assets,**self.private};self._invalid=set()
        self._cover_cache=OrderedDict();self._cover_lock=RLock();self._cover_slots=BoundedSemaphore(2)

    def asset(self,tid):
        if tid not in self.private:return self.public.asset(tid)
        asset=self.private[tid]
        if tid in self._invalid:raise HTTPException(503,'authorized_asset_changed')
        try:
            if not stat.S_ISREG((s:=asset.file.stat()).st_mode) or s.st_nlink!=1 or asset.file.resolve()!=asset.file or asset.file.parent!=self.root or _stat_key(s)!=self.identities[tid] or not os.access(asset.file,os.R_OK):raise ValueError()
        except (OSError,ValueError):
            self._invalid.add(tid)
            raise HTTPException(503,'authorized_asset_changed') from None
        return asset

    def available_ids(self):
        # Bounded initial inventory; no 864-file stat/parse scan on every library
        # page. Every actual card/prepare/stream is independently revalidated;
        # observed changed assets are withdrawn until explicit re-enrollment.
        return self.public.available_ids() | (set(self.private)-self._invalid)

    def cover(self,tid):
        if tid not in self.private:raise HTTPException(404,'cover_not_found')
        asset=self.asset(tid);key=(tid,self.identities[tid]);now=time.monotonic()
        with self._cover_lock:
            item=self._cover_cache.get(key)
            if item and now-item[0]<600:
                self._cover_cache.move_to_end(key)
                if item[1] is None:raise HTTPException(404,'cover_not_found')
                return item[1]
        if not self._cover_slots.acquire(timeout=3):raise HTTPException(503,'cover_busy')
        try:
            try:
                with asset.file.open('rb') as f:
                    if _stat_key(os.fstat(f.fileno()))!=self.identities[tid]:raise ValueError()
                    raw=_apic(f,asset.size) if asset.mime=='audio/mpeg' else _covr(f,asset.size)
                    data=_thumbnail(raw)
                    if _stat_key(os.fstat(f.fileno()))!=self.identities[tid]:raise ValueError()
            except (OSError,ValueError):data=None
            # Revalidate the actual enrolled copy before returning cached/parsed art.
            self.asset(tid)
            with self._cover_lock:
                self._cover_cache[key]=(time.monotonic(),data)
                self._cover_cache.move_to_end(key)
                while len(self._cover_cache)>64:self._cover_cache.popitem(last=False)
            if data is None:raise HTTPException(404,'cover_not_found')
            return data
        finally:self._cover_slots.release()

    def credits(self):
        # Personal uploads are not public open-licensed credits.
        return self.public.credits()


def load_owner_media(config,public,manifest=None):
    marker=_owner_marker(config,manifest)
    if marker is None:return public
    owner,uid,batch=marker
    manifest=Path(manifest)
    from web_stage.staging import _safe_file
    _safe_file(manifest)
    if not manifest.is_absolute() or manifest.resolve()!=manifest or manifest.parent!=config.data_dir or manifest.suffix!='.json' or manifest.stat().st_size>512*1024:
        raise RuntimeError('invalid owner media manifest')
    data=json.loads(manifest.read_text(encoding='utf-8'))
    if not isinstance(data,dict) or set(data)!={'owner_telegram_id','batch_id','assets'} or type(data['owner_telegram_id']) is not int or data['owner_telegram_id']!=owner or data['batch_id']!=batch or not isinstance(data['assets'],list) or len(data['assets'])>LIMIT:
        raise RuntimeError('invalid owner media manifest')
    root=config.data_dir/'owner_media'
    if root.resolve()!=root or not root.is_dir():raise RuntimeError('unsafe owner media root')
    mounts=_read_only_mounts();assets=[];identities={};asset_sha256={};names=set()
    with connect(config.db_path) as db:
        rows=db.execute("""SELECT m.track_id,m.audio_available,t.duration,t.status,t.uploaded_by,t.import_source
            FROM web_owner_likes_map m JOIN tracks t ON t.id=m.track_id""").fetchall()
        mapped=db.execute('SELECT count(*) FROM web_owner_likes_map').fetchone()[0]
        if mapped!=len(rows) or len(rows)>LIMIT or any(r['uploaded_by']!=uid or r['import_source']!='web_local' or r['status']!='approved' or r['audio_available'] not in (0,1) for r in rows):
            raise RuntimeError('invalid owner metadata mapping')
        expected={r['track_id']:r['duration'] for r in rows if r['audio_available']==1}
        if len(expected)!=len(data['assets']):raise RuntimeError('owner media count mismatch')
    for item in data['assets']:
        if not isinstance(item,dict) or set(item)!={'track_id','file','sha256','size','mtime_ns','device','inode','duration'}:raise RuntimeError('invalid owner asset record')
        tid,name,digest=item['track_id'],item['file'],item['sha256']
        if type(tid) is not int or tid not in expected or tid in identities or not isinstance(name,str) or not re.fullmatch(r'[a-f0-9]{64}\.(?:mp3|m4a)',name) or name in names or not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest):raise RuntimeError('invalid owner asset identity')
        if any(type(item[k]) is not int or item[k]<0 for k in ('device','inode','mtime_ns','size')) or not 0<item['size']<=MAX_FILE:raise RuntimeError('invalid owner asset fingerprint')
        duration=item['duration']
        if type(duration) not in (int,float) or not math.isfinite(duration) or not 0<duration<=86400 or not durations_match((expected[tid] or 0)*1000,duration*1000):raise RuntimeError('owner asset duration mismatch')
        media=root/name
        if media.resolve()!=media or media not in mounts:raise RuntimeError('owner asset is not an exact read-only mount')
        identity=(item['device'],item['inode'],item['size'],item['mtime_ns'])
        try:
            with media.open('rb') as f:
                current=os.fstat(f.fileno());head=f.read(16)
                if not stat.S_ISREG(current.st_mode) or current.st_nlink!=1 or _stat_key(current)!=identity:raise ValueError()
                mime=_owner_mime(name,head,current.st_size)
        except (OSError,ValueError):raise RuntimeError('owner asset cannot be read or fingerprint mismatch') from None
        names.add(name);identities[tid]=identity;asset_sha256[tid]=digest
        assets.append(Asset(tid,media,mime,item['size'],item['mtime_ns'],item['inode'],duration,'Personal owner-authorized upload (private pilot)'))
    if set(expected)!=set(identities):raise RuntimeError('owner asset set mismatch')
    return OwnerStagingMusic(public,uid,assets,identities,asset_sha256)
