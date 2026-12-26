"""Bounded, owner-reviewed playlist metadata input for staging import.

No remote fetch, production queue or provider token. Explicit source identity
and title/artist/duration checks against the staged catalog.
"""
from pathlib import Path
from urllib.parse import urlsplit
import json
import re
from hashlib import sha256
from fastapi import HTTPException
from web_stage.store import connect
from backend.artist_catalog_store import metadata_key
from backend.playback_duration import durations_match
from backend.beta_import import recording_provider

class ApprovedPlaylistSource:
    def __init__(self,path,playlists=()):
        with connect(path) as db:
            if not db.execute("SELECT version FROM web_staging").fetchone()[0]==1:
                raise RuntimeError("approved imports require staging DB")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_synthetic'").fetchone():
                raise RuntimeError("synthetic import boundary mismatch")
        self.path=path
        self.playlists={}
        from web_stage.imports_web import valid_url
        for playlist in playlists:
            if not isinstance(playlist,dict) or set(playlist)!={"provider","url","title","provenance","tracks"}:
                raise ValueError("invalid reviewed playlist")
            provider=playlist["provider"];url=playlist["url"];title=playlist["title"];ref=playlist["provenance"]
            if provider not in ("yandex","vk") or not isinstance(url,str) or len(url)>1000 or not valid_url(provider,url):
                raise ValueError("invalid source playlist URL")
            if urlsplit(url).query or urlsplit(url).fragment:raise ValueError("reviewed playlist URL must not include access keys or query parameters")
            if not isinstance(title,str) or not title.strip() or len(title)>120 or not isinstance(ref,str) or not ref.strip() or len(ref)>1000:
                raise ValueError("reviewed playlist provenance required")
            tracks=playlist["tracks"]
            if not isinstance(tracks,list) or not 1<=len(tracks)<=50:raise ValueError("approved import limit 50")
            read=[]
            for item in tracks:
                if not isinstance(item,dict) or set(item)!={"source_id","title","artist","duration"}:
                    raise ValueError("explicit source metadata required")
                sid=item["source_id"]
                valid=re.fullmatch(r"[1-9][0-9]{0,17}",sid or "") if provider=="yandex" else re.fullmatch(r"vk:-?[0-9]{1,18}:[0-9]{1,18}",sid or "")
                if not valid or recording_provider(sid)!=provider:raise ValueError("source provider mismatch")
                if any(not isinstance(item[k],str) or not item[k].strip() or len(item[k])>240 or re.search(r"://|[\x00-\x1f\x7f]",item[k]) for k in ("title","artist")):
                    raise ValueError("invalid public metadata")
                if type(item["duration"]) not in (int,float) or not 0<item["duration"]<=86400:
                    raise ValueError("invalid duration")
                read.append(dict(item))
            key=(provider,url)
            if key in self.playlists:raise ValueError("duplicate approved playlist")
            self.playlists[key]=dict(title=title,tracks=read)
        if len(self.playlists)>10:raise ValueError("approved import limit 10 playlists")
    @classmethod
    def load(cls,path,manifest=None):
        if manifest is None:return cls(path)
        file=Path(manifest)
        if not file.is_absolute() or file.resolve()!=file or file.parent!=path.parent or file.suffix.lower()!=".json" or file.stat().st_nlink!=1 or file.stat().st_size>256*1024:
            raise ValueError("approved playlist manifest must be explicit JSON in staging data dir")
        data=json.loads(file.read_text(encoding="utf-8"))
        if set(data)!={"playlists"} or not isinstance(data["playlists"],list):
            raise ValueError("invalid approved playlist manifest")
        return cls(path,data["playlists"])
    @staticmethod
    def source_key(provider,url,p):
        return sha256(json.dumps([provider,url,p],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    def preview_by_key(self,key,db):
        for (provider,url),p in self.playlists.items():
            if self.source_key(provider,url,p)==key:return self.preview(provider,url,db)
        raise HTTPException(503,"approved_import_source_changed")
    def preview(self,provider,url,db):
        p=self.playlists.get((provider,url))
        if p is None:raise HTTPException(503,"external_import_unconfigured")
        items=[];ids=[]
        for item in p["tracks"]:
            id,status=match_item(db,provider,item)
            ids.append(id)
            items.append(dict(title=item["title"],artist=item["artist"],duration=item["duration"],track_id=id,status=status,source_id=item["source_id"]))
        return dict(title=p["title"],ids=ids,items=items,source_key=self.source_key(provider,url,p))

def match_item(db,provider,item):
    """Use explicit source identity and duration/title/credit, never fuzzy merging."""
    sid=item["source_id"]
    candidates=[]
    visible="t.status='approved' AND coalesce(t.import_source,'')!='web_local'"
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_catalog_recordings'").fetchone():
        candidates.extend(db.execute("SELECT t.id,t.title,t.artist,t.duration FROM web_catalog_recordings m JOIN tracks t ON t.id=m.track_id WHERE m.source_id=? AND "+visible,(sid,)).fetchall())
    if provider=="yandex":
        candidates.extend(db.execute("SELECT t.id,t.title,t.artist,t.duration FROM yandex_recordings y JOIN tracks t ON t.id=y.track_id WHERE y.source_id=? AND "+visible,(sid,)).fetchall())
    else:
        candidates.extend(db.execute("SELECT DISTINCT t.id,t.title,t.artist,t.duration FROM vk_catalog_entries v JOIN tracks t ON t.id=v.track_id WHERE v.source_id=? AND "+visible,(sid,)).fetchall())
    matches={row["id"] for row in candidates if metadata_key(row["title"])==metadata_key(item["title"]) and metadata_key(row["artist"])==metadata_key(item["artist"]) and durations_match((row["duration"] or 0)*1000,item["duration"]*1000)}
    id=next(iter(matches)) if len(matches)==1 else None
    return id,"matched" if id is not None else "review" if candidates else "unavailable"
