"""Explicit loopback-only V2 rehearsal using the confirmed 8dde71d5 ranking,
CLAP index and state-based profile model. No live readers, vectors or workers.
All vectors/traits below are synthetic; this is not a measure of musical quality.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from fastapi import HTTPException, Query, Request
from backend.database import is_premium_active
from web_stage import STAGE
from web_stage.store import connect
from web_stage.library_data import require_stage
from web_stage.wave_v2_rehearsal import MODEL_ID, SEGMENTATION_VERSION, unpack_vector
from web_stage.wave_v2_local_core.wave_v2_index import VectorIndex, available
from web_stage.wave_v2_local_core import wave_v2_rank as rank, wave_v2_profile_model as profile_model

ORIGINS=frozenset({"http://127.0.0.1:8783","http://127.0.0.1:8785","http://127.0.0.1:8786"})
SUPPORTED={"mood":["calm","balanced","energetic"],"energy":{"min":-1,"max":1},
           "novelty":{"min":-1,"max":1},"diversity":{"min":-1,"max":1}}
TESTER_UID=8
TESTER_TG=890000000008

@dataclass(frozen=True)
class SyntheticVector:
    recording_id:str
    audio_version:str
    vector:bytes
    model_id:str=MODEL_ID
    strategy:str="A"
    segmentation_version:int=SEGMENTATION_VERSION

def build_index(records:Iterable[SyntheticVector],bindings:dict[str,str],*,cap=1000):
    """Validate exact current synthetic recording/version, model and dimensions.
    Unknown or malformed vector cannot be inherited by a metadata card. Duplicate
    exact rows are idempotent; conflicting bytes are rejected, not last-write-wins.
    """
    if not available():
        raise RuntimeError("local Wave V2 requires optional NumPy")
    accepted,conflicted={},set()
    stats={"accepted":0,"duplicate":0,"conflict":0,"invalid":0,"unknown":0,"version":0,"model":0}
    for record in records:
        if record.recording_id not in bindings or not record.recording_id.startswith("synthetic-wave-"):
            stats["unknown"]+=1; continue
        if record.audio_version!=bindings[record.recording_id]:
            stats["version"]+=1; continue
        if (record.model_id!=MODEL_ID or record.strategy!="A" or
                type(record.segmentation_version) is not int or record.segmentation_version!=SEGMENTATION_VERSION):
            stats["model"]+=1; continue
        try:unpack_vector(record.vector)
        except (ValueError,TypeError):
            stats["invalid"]+=1; continue
        key=record.recording_id
        if key in conflicted:
            stats["conflict"]+=1; continue
        if key in accepted:
            if accepted[key].vector==record.vector:stats["duplicate"]+=1
            else:
                conflicted.add(key);accepted.pop(key);stats["conflict"]+=1
            continue
        accepted[key]=record
        if len(accepted)>cap:raise ValueError("synthetic inventory exceeds configured cap")
    index=VectorIndex(dimension=512,max_records=cap)
    index.replace((r.recording_id,r.audio_version,r.vector) for r in accepted.values())
    stats["accepted"]=index.count
    return index,stats

def synthetic_vector(recording_id,artist):
    import numpy as np
    # Controlled artist clusters plus deterministic recording variation.
    digest=lambda v:int.from_bytes(hashlib.sha256(v.encode()).digest()[:8],"big")
    a=np.random.default_rng(digest("artist:"+artist)).normal(size=512).astype(np.float32)
    b=np.random.default_rng(digest("recording:"+recording_id)).normal(size=512).astype(np.float32)
    a/=np.linalg.norm(a); b/=np.linalg.norm(b)
    v=a+.17*b; v/=np.linalg.norm(v)
    return v.astype("<f4").tobytes()

def _guard(path):
    path=Path(path)
    if path.resolve()!=path or path.parent!=STAGE.resolve() or not path.is_file() or path.stat().st_nlink!=1:
        raise RuntimeError("private synthetic database required")
    with connect(path) as db:require_stage(db,"preview")
    return path

def _gate(uid,user):
    return (uid==TESTER_UID and user.get("id")==TESTER_UID and user.get("telegram_id")==TESTER_TG
            and bool(user.get("tester")) and bool(user.get("consent")) and not bool(user.get("blocked"))
            and user.get("admitted_at") is not None and is_premium_active(user))

def preview_status(path,uid,user,base_status):
    _guard(path)
    enabled=_gate(uid,user) and available()
    reason="synthetic_preview" if enabled else ("numpy_unavailable" if _gate(uid,user) else
        "premium_required" if not is_premium_active(user) else "consent_required" if not user.get("consent") else "closed_preview_tester_only")
    return {**base_status,"available":enabled,"mode":"preview" if enabled else "off",
            "reason":reason,"synthetic":True,"supported":SUPPORTED if enabled else {}}

def fixture_catalog(db,uid,excluded=()):
    from web_stage.music import FIXTURE_IDS
    ids=sorted(FIXTURE_IDS);marks=",".join("?" for _ in ids)
    raw=[dict(r) for r in db.execute(f"""SELECT id,title,artist,duration,download_count,status
        FROM tracks WHERE status='approved' AND duration>0 AND id IN ({marks}) ORDER BY id""",ids)]
    # Only the named synthetic fixture namespace is admitted, never imports/real files.
    cards=[]; bindings={}; vectors=[]
    for row in raw:
        tid=row["id"]; ident=f"synthetic-wave-{tid}"; version=f"preview-audio-{tid}-v1"
        cards.append({**row,"recording_id":ident,"_wave_identity":ident,
                      "_wave_aliases":[ident,str(tid)],"_wave_audio_pair":(ident,version),
                      "_wave_traits":{"energy":((tid*7)%11)/10,"confidence":{"energy":1.}},
                      "verified_source":True,"has_file":True})
        bindings[ident]=version
        vectors.append(SyntheticVector(ident,version,synthetic_vector(ident,row["artist"])))
    liked={r[0] for r in db.execute("SELECT track_id FROM likes WHERE user_id=?",(uid,))}
    disliked={r[0] for r in db.execute("SELECT tid FROM web_dislikes WHERE uid=?",(uid,))}
    privacy=db.execute("SELECT enabled FROM web_history_privacy WHERE uid=?",(uid,)).fetchone()
    evidence=[]; now=time.time(); mapped={r["id"]:r for r in cards}
    for tid in liked|disliked:
        if tid in mapped:
            card=mapped[tid]
            evidence.append({"recording_id":card["recording_id"],"aliases":card["_wave_aliases"],
                "artist":card["artist"],"type":"dislike" if tid in disliked else "like",
                "library_state":True,"occurred_at":now})
    if not privacy or privacy[0]:
        rows=db.execute("""SELECT tid,play_id,position,duration,completed,skipped,updated FROM web_plays
                WHERE uid=? ORDER BY updated DESC LIMIT 200""",(uid,))
        for row in rows:
            card=mapped.get(row["tid"])
            if card is None:continue
            kind="playback_finished" if row["completed"] else ("early_skip" if row["position"]<15 else "late_skip") if row["skipped"] else "playback_progress"
            evidence.append({"recording_id":card["recording_id"],"aliases":card["_wave_aliases"],"artist":card["artist"],
                "event_id":"preview-"+row["play_id"],"attempt_id":row["play_id"],
                "type":kind,"occurred_at":row["updated"],"played_ms":max(0,int(row["position"]*1000)),
                "duration_ms":max(0,int((row["duration"] or card["duration"])*1000)),"reason":"user"})
    rejected=set(excluded)|disliked
    return cards,bindings,vectors,evidence,liked,disliked,rejected

def recommend_core(cards,bindings,index,evidence,*,limit=30,session=None,settings=None,exclude=(),now=None):
    """Reuse exact index and profile/ranker; candidates are bounded by authorized
    synthetic cards, current version checked for every vector reference.
    """
    now=time.time() if now is None else now
    excluded=set(exclude); by_key={c["recording_id"]:c for c in cards if c["id"] not in excluded
         and c.get("verified_source") and c.get("_wave_audio_pair")== (c["recording_id"],bindings.get(c["recording_id"]))}
    if not by_key:return [],{"candidates":0,"neighbors":0}
    evidence=list(evidence)
    refs=index.get_rank_refs(dict.fromkeys(str(e.get("recording_id")) for e in evidence))
    evec={rid:ref for (rid,version),ref in refs.items() if bindings.get(rid)==version}
    profile=profile_model.build_profile(evidence,embeddings=evec,now=now,session_id=session)
    queries=[v for v,_ in profile.clusters[:6]]
    blocked={str(k) for k in profile.blocked}|{str(c["recording_id"]) for c in cards if c["id"] in excluded}
    # Original independent CLAP retrieval fused with the bounded usual candidate order.
    hits=index.search(queries,limit=120,exclude=blocked) if queries else []
    ids=[n.recording_id for n in hits if bindings.get(n.recording_id)==n.audio_version and n.recording_id in by_key]
    ids=list(dict.fromkeys(ids+[k for k in by_key if k not in blocked]))[:rank.MAX_CANDIDATES]
    pool=[by_key[k] for k in ids]
    refs=index.get_rank_refs(ids)
    embeddings={rid:ref for (rid,version),ref in refs.items() if bindings.get(rid)==version}
    ranked=rank.rank_tracks(pool,profile=profile,evidence=evidence,embeddings=embeddings,
          limit=limit,mode="personal",session_id=session,settings=settings or {},now=now,
          canonical_rank=True,balanced_lanes=True)
    return ranked,{"candidates":len(pool),"neighbors":len(hits),"profile_clusters":len(profile.clusters)}

def _recommend(path,uid,limit,session,mood,energy,novelty,diversity,excluded):
    from web_stage.music import track_model
    with connect(path) as db:
        require_stage(db,"preview")
        cards,bindings,records,evidence,liked,disliked,rejected=fixture_catalog(db,uid,excluded)
    index,stats=build_index(records,bindings,cap=100)
    settings={"mood":mood,"novelty":novelty,"diversity":diversity}
    if energy is not None:settings["energy"]=energy
    ranked,meta=recommend_core(cards,bindings,index,evidence,limit=limit,session=session,settings=settings,exclude=rejected)
    return {"tracks":[track_model(row,liked,disliked,mode="preview",playable=True) for row in ranked],
            "source":"wave_v2_preview" if ranked else "fallback","synthetic":True,
            **({"reason":"no_available_synthetic_tracks"} if not ranked else {})}

def install(app,path,identity,check,mode,origin,enabled):
    if enabled is not True or mode!="preview" or origin not in ORIGINS:
        raise ValueError("Wave V2 is isolated loopback preview only")
    path=_guard(path)
    @app.get("/api/web/music/wave-v2/recommend")
    async def recommend(request:Request,limit:int=Query(20,ge=1,le=50),
                        session:str=Query("preview",max_length=64,pattern=r"^[A-Za-z0-9_.:-]+$"),
                        mood:str=Query("balanced",pattern=r"^(calm|balanced|energetic)$"),
                        energy:float|None=Query(None,ge=-1,le=1),novelty:float=Query(0,ge=-1,le=1),
                        diversity:float=Query(0,ge=-1,le=1),exclude:list[int]=Query(default=[],max_length=200)):
        with connect(path) as db:
            require_stage(db,"preview")
            u,_=identity(request,db)
            if not _gate(u["id"],u):raise HTTPException(403,"closed_preview_tester_only")
        if not available():raise HTTPException(503,"local_numpy_unavailable")
        return await asyncio.to_thread(_recommend,path,u["id"],limit,session,mood,energy,novelty,diversity,exclude)
