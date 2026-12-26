"""Experimental same-account continuation, never remote-control playback."""
from __future__ import annotations

import math
import time
from typing import Literal
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from web_stage.store import connect

PREFIX="/api/web/connect"
LOCAL_OFFSET=1_000_000_000
ACTIVE_WINDOW=120
CONTEXT=Literal["wave","album","playlist","search","library","queue","favorites","artist","unknown"]


class State(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True,allow_inf_nan=False)
    track_id: StrictInt=Field(ge=1,lt=LOCAL_OFFSET)
    position: float=Field(ge=0,le=86400)
    context: CONTEXT
    playing: bool
    seq: StrictInt=Field(ge=1,le=2**53-1)


class Continue(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    sid: str=Field(min_length=1,max_length=128)


def _track(app,db,tid,mode):
    if tid is None or not 1<=tid<LOCAL_OFFSET:
        return None
    row=db.execute("SELECT id,title,artist,duration FROM tracks WHERE id=? AND status='approved'",(tid,)).fetchone()
    if not row:
        return None
    duration=row["duration"]
    duration=float(duration) if isinstance(duration,(int,float)) and math.isfinite(duration) and duration>0 else None
    playable=False
    if mode=="preview":
        from web_stage.music import FIXTURE_IDS,FIXTURE_DURATION
        from backend.playback_duration import durations_match
        playable=tid in FIXTURE_IDS and durations_match((duration or 0)*1000,FIXTURE_DURATION*1000)
    if mode=="staging":
        eligible=getattr(app.state,"catalog_playable_ids",None)
        playable=eligible is not None and tid in eligible()
    # Local-device audio and external-mode sources are not shareable here.
    return {"id":row["id"],"title":row["title"],"artist":row["artist"],"duration":duration,
            "playable":bool(playable),"cover":None}


def install(app,path,identity,check,*,mode,enabled=False):
    if type(enabled) is not bool:
        raise ValueError("explicit Connect flag required")
    if enabled:
        with connect(path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS web_connect_state(
                    sid TEXT PRIMARY KEY, uid INTEGER NOT NULL, tid INTEGER NOT NULL,
                    position REAL NOT NULL, context TEXT NOT NULL, playing INTEGER NOT NULL,
                    seq INTEGER NOT NULL, updated REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS web_connect_owner ON web_connect_state(uid,updated DESC);
            """)

    def authenticate(req,db):
        u,s=identity(req,db,True)
        if s is None:
            raise HTTPException(401,"session_required")
        return u,s

    @app.get(PREFIX)
    def devices(req:Request):
        with connect(path) as db:
            u,s=authenticate(req,db)
            if not enabled:
                return {"enabled":False,"devices":[]}
            now=time.time()
            rows=db.execute("""SELECT x.sid,x.created,c.tid,c.position,c.context,c.playing,c.seq,c.updated
                FROM web_sessions x LEFT JOIN web_connect_state c ON c.sid=x.sid AND c.uid=x.uid
                WHERE x.uid=? AND x.expires>?
                ORDER BY (x.sid=?) DESC,COALESCE(c.updated,x.created) DESC LIMIT 100""",
                (u["id"],now,s["sid"])).fetchall()
            result=[]
            for row in rows:
                current=row["sid"]==s["sid"]
                last=row["updated"] if row["updated"] is not None else row["created"]
                track=_track(app,db,row["tid"],mode)
                result.append({"sid":row["sid"],"current":current,"last_active":float(last),
                    "active":bool(current or now-last<=ACTIVE_WINDOW),"track":track,
                    "position":float(row["position"] or 0),"context":row["context"] or "unknown",
                    "playing":bool(row["playing"]) and now-last<=ACTIVE_WINDOW,
                    "seq":int(row["seq"] or 0)})
            return {"enabled":True,"devices":result}

    @app.post(PREFIX+"/state")
    def update_state(req:Request,body:State):
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            u,s=authenticate(req,db)
            check(enabled)
            tr=_track(app,db,body.track_id,mode)
            if not tr or not tr["playable"]:
                raise HTTPException(409,"track_not_shareable")
            position=body.position
            if tr["duration"] is not None:
                if position>tr["duration"]+2:
                    raise HTTPException(422,"position_out_of_range")
                position=min(position,tr["duration"])
            changed=db.execute("""INSERT INTO web_connect_state(sid,uid,tid,position,context,playing,seq,updated)
                  VALUES(?,?,?,?,?,?,?,?)
                  ON CONFLICT(sid) DO UPDATE SET tid=excluded.tid,position=excluded.position,
                  context=excluded.context,playing=excluded.playing,seq=excluded.seq,updated=excluded.updated
                  WHERE web_connect_state.uid=excluded.uid AND excluded.seq>web_connect_state.seq""",
                  (s["sid"],u["id"],body.track_id,position,body.context,int(body.playing),body.seq,time.time())).rowcount
            row=db.execute("SELECT seq FROM web_connect_state WHERE sid=? AND uid=?",(s["sid"],u["id"])).fetchone()
            if row is None:
                raise HTTPException(409,"state_conflict")
            # Scope cleanup to this owner's stale sessions; GET never writes.
            db.execute("""DELETE FROM web_connect_state WHERE uid=? AND NOT EXISTS
                          (SELECT 1 FROM web_sessions x WHERE x.sid=web_connect_state.sid
                           AND x.uid=web_connect_state.uid AND x.expires>?)""",(u["id"],time.time()))
            return {"accepted":changed==1,"seq":row["seq"]}

    @app.post(PREFIX+"/continue")
    def continue_on_device(req:Request,body:Continue):
        with connect(path) as db:
            u,s=authenticate(req,db)
            check(enabled)
            row=db.execute("""SELECT c.tid,c.position,c.context,c.updated FROM web_connect_state c
                JOIN web_sessions x ON x.sid=c.sid AND x.uid=c.uid
                WHERE c.sid=? AND c.uid=? AND x.expires>?""",(body.sid,u["id"],time.time())).fetchone()
            if row is None:
                raise HTTPException(404,"device_state_not_found")
            tr=_track(app,db,row["tid"],mode)
            if not tr or not tr["playable"]:
                raise HTTPException(409,"track_not_shareable")
            # Only return metadata and a position. No source URL, no commands
            # to another device, and no server-side playback or transfer.
            position=min(row["position"],tr["duration"]) if tr["duration"] is not None else row["position"]
            return {"track":tr,"position":position,"context":row["context"]}
