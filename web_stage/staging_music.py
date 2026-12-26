"""Owner-configured staging media inventory (not the synthetic preview library).

Only exact relative files, explicitly reviewed rights references and digests.
No directory scanning, production database or provider credentials.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from fastapi import HTTPException
from fastapi.responses import FileResponse
from mutagen import File as MediaFile
from web_stage.store import connect
from backend.playback_duration import durations_match
from web_stage.local_media import FORMATS,MAX_FILE

_CREDIT_URL=re.compile(r"https?://[^\s;<>\"]+",re.I)

def _credit_link(url):
    """Only reviewed attribution and license pages; no playable/private URLs."""
    try:
        p=urlsplit(url)
        if p.scheme!="https" or p.username or p.password or p.port is not None or p.fragment:return None
        if p.hostname=="creativecommons.org" and not p.query and re.fullmatch(r"/(?:licenses/(?:by|by-sa)/[1-4]\.0|publicdomain/(?:zero|mark)/1\.0)/?",p.path):
            return "license"
        if p.hostname=="commons.wikimedia.org" and not p.query and p.path.startswith("/wiki/File:"):
            return "source"
        if p.hostname in ("incompetech.com","www.incompetech.com"):
            if not p.query and p.path in ("","/","/music/royalty-free/","/music/royalty-free/index.html"):
                return "source"
            if p.path=="/music/royalty-free/index.html" and re.fullmatch(r"isrc=[A-Z]{2}[A-Z0-9]{3}[0-9]{7}",p.query):
                return "source"
    except ValueError:pass
    return None

def public_credit_reference(reference):
    # The operator supplied reviewed public attribution text. Strip any URL
    # outside the exact official-page allowlist instead of leaking credentials.
    links=[]
    def replace(match):
        url=match.group(0).rstrip(".,")
        kind=_credit_link(url)
        if kind is None:return "[non-public source omitted]"
        item={"kind":kind,"url":url}
        if item not in links:links.append(item)
        return match.group(0)
    return _CREDIT_URL.sub(replace,reference),links

@dataclass(frozen=True)
class Asset:
    track_id:int
    file:Path
    mime:str
    size:int
    mtime_ns:int
    inode:int
    duration:float
    rights_reference:str

class StagingMusic:
    def __init__(self,path,assets=()):
        marker=path.parent.resolve()
        if path.resolve()!=path:raise RuntimeError("unsafe staging DB path")
        with connect(path) as db:
            if not db.execute("SELECT version FROM web_staging").fetchone()[0]==1:
                raise RuntimeError("non-staging database")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_synthetic'").fetchone():
                raise RuntimeError("synthetic database forbidden")
        self.path=path;self.root=marker/"authorized_media"
        if self.root.resolve()!=self.root:raise RuntimeError("unsafe staging media root")
        assets=list(assets)
        self.assets={a.track_id:a for a in assets}
        if len(assets)!=len(self.assets):raise ValueError("duplicate staging asset")
    @classmethod
    def load(cls,path,manifest=None):
        base=cls(path)
        if manifest is None:return base
        file=Path(manifest)
        if not file.is_absolute() or file.resolve()!=file or file.parent!=path.parent or file.suffix.lower()!=".json" or file.stat().st_nlink!=1 or file.stat().st_size>128*1024:
            raise ValueError("manifest must be explicit JSON under isolated staging data directory")
        data=json.loads(file.read_text(encoding="utf-8"))
        if set(data)!={"assets"} or not isinstance(data["assets"],list) or len(data["assets"])>100:
            raise ValueError("bounded assets manifest required")
        assets=[]
        with connect(path) as db:
            for item in data["assets"]:
                if not isinstance(item,dict) or set(item)!={"track_id","file","sha256","rights_reference"}:
                    raise ValueError("invalid rights manifest entry")
                tid=item["track_id"];name=item["file"];ref=item["rights_reference"];digest=item["sha256"]
                if type(tid) is not int or tid<1 or not isinstance(name,str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,160}",name) or name in (".",".."):
                    raise ValueError("asset must be explicit basename")
                if not isinstance(ref,str) or not ref.strip() or len(ref)>1000 or not re.fullmatch(r"[a-f0-9]{64}",digest or ""):
                    raise ValueError("rights reference and SHA256 required")
                media=base.root/name
                if media.resolve()!=media or not media.is_file() or media.stat().st_nlink!=1:
                    raise ValueError("unsafe/missing media asset")
                stat=media.stat();ext=media.suffix.lstrip(".").lower()
                if not 0<stat.st_size<=MAX_FILE or ext not in FORMATS:raise ValueError("invalid bounded audio asset")
                with media.open("rb") as f:actual=hashlib.file_digest(f,"sha256").hexdigest()
                if actual!=digest:raise ValueError("authorization digest mismatch")
                track=db.execute("SELECT duration,status FROM tracks WHERE id=?",(tid,)).fetchone()
                parsed=MediaFile(media)
                seconds=getattr(getattr(parsed,"info",None),"length",0)
                if not track or track["status"]!="approved" or not durations_match((track["duration"] or 0)*1000,seconds*1000):
                    raise ValueError("audio duration/recording binding mismatch")
                public_ref,_=public_credit_reference(ref.strip())
                assets.append(Asset(tid,media,FORMATS[ext],stat.st_size,stat.st_mtime_ns,stat.st_ino,seconds,public_ref))
        return cls(path,assets)
    def asset(self,tid):
        a=self.assets.get(tid)
        if not a:raise HTTPException(503,"staging_media_not_authorized")
        try:
            if a.file.resolve()!=a.file or a.file.parent!=self.root:raise ValueError()
            stat=a.file.stat()
            if stat.st_nlink!=1 or (stat.st_size,stat.st_mtime_ns,stat.st_ino)!=(a.size,a.mtime_ns,a.inode):raise ValueError()
        except (OSError,ValueError):raise HTTPException(503,"authorized_asset_changed") from None
        return a
    def available_ids(self):
        valid=set()
        for tid in self.assets:
            try:self.asset(tid);valid.add(tid)
            except HTTPException:pass
        return valid
    def credits(self):
        """Public reviewed attribution for playable catalog assets only."""
        ids=sorted(self.available_ids())
        if not ids:return []
        marks=",".join("?" for _ in ids)
        with connect(self.path) as db:
            rows=db.execute(f"SELECT id,title,artist FROM tracks WHERE status='approved' AND id IN ({marks}) ORDER BY artist,title,id",ids).fetchall()
        items=[]
        for row in rows:
            ref,links=public_credit_reference(self.assets[row["id"]].rights_reference)
            items.append(dict(row,rights_reference=ref,links=links))
        return items
    def prepare(self,tid,model):
        a=self.asset(tid)
        return dict(track={**model,"mode":"staging","duration":a.duration},url=f"/api/web/music/stream/{tid}",mime=a.mime,expires=None,mode="staging")
    def stream(self,tid):
        a=self.asset(tid)
        return FileResponse(a.file,media_type=a.mime,headers={"Cache-Control":"private, no-store","Accept-Ranges":"bytes"})
