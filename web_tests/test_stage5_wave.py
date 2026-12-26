"""Synthetic only; no Owner Pilot data or network traffic."""
import asyncio
import math
import random
import struct
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch
import pytest
import numpy as np
from web_stage.wave_v1 import rank_v1_candidates
from web_stage.wave_v2_local import SyntheticVector,build_index,recommend_core,synthetic_vector,install
from web_stage.wave_v2_local_core import wave_v2_profile_model as profile_model
from web_stage.wave_v2_local_core.wave_v2_index import VectorIndex,SCHEMA
from web_stage.wave_v2_rehearsal import MODEL_ID,SEGMENTATION_VERSION

def v1_catalog(n=1500):
    return [{"id":i+1,"title":f"Track {i}","artist":f"Artist {i%40}","download_count":20+i%130,
             "recording_id":f"canonical-{i}","status":"approved","has_file":True} for i in range(n)]

@pytest.mark.parametrize("likes_count",[0,10,100,1000])
def test_wave_v1_cold_and_large_preferences(likes_count):
    rows=v1_catalog();credits={t["id"]:[t["artist"]] for t in rows}
    liked={t["id"] for t in rows[:likes_count]};disliked=set(range(901,1001))
    blocked={1494,1495,1496}
    rows[1497]["has_file"]=False;rows[1498]["status"]="pending"
    ranked,source,_=rank_v1_candidates(rows,credits,liked,set(),set(),[],30,excluded=disliked|blocked)
    ids=[t["id"] for t in ranked]
    assert source=="wave_v1" and len(ids)==len(set(ids))==30
    assert not set(ids)&(disliked|blocked|{1498,1499})
    assert len({t["artist"] for t in ranked[:10]})>=5

def test_wave_v1_session_and_canonical_exclusions():
    rows=v1_catalog(90);rows.append({**rows[1],"id":999,"title":"Alternate"})
    credits={t["id"]:[t["artist"]] for t in rows};seen={2};recent=set()
    for _ in range(3):
        q,source,_=rank_v1_candidates(rows,credits,set(),set(),recent,[],30,excluded=seen)
        ids={t["id"] for t in q}
        assert not ids&seen and 999 not in ids;seen|=ids;recent|=ids
    assert len(seen)==90
    q,source,reason=rank_v1_candidates(rows,credits,set(),set(),recent,[],30,excluded=seen)
    assert q==[] and source=="fallback" and reason=="no_available_tracks"

def test_wave_v1_cold_starts_not_fixed():
    random.seed(121)
    rows=v1_catalog(300);credits={t["id"]:[t["artist"]] for t in rows}
    first={rank_v1_candidates(rows,credits,set(),set(),set(),[],20)[0][0]["id"] for _ in range(12)}
    assert len(first)>=3

def test_wave_v1_sparse_catalog_and_failure_fallback():
    rows=v1_catalog(4);rows[2]["has_file"]=False;credits={t["id"]:[t["artist"]] for t in rows}
    q,source,_=rank_v1_candidates(rows,credits,set(),set(),set(),[],20,excluded={1})
    assert {t["id"] for t in q}=={2,4}
    with patch("web_stage.wave_v1.wave.order_tracks",side_effect=RuntimeError):
        q,source,reason=rank_v1_candidates(rows,credits,set(),set(),set(),[],20,excluded={1})
        assert source=="fallback" and reason=="rank_unavailable" and {t["id"] for t in q}=={2,4}

def vector_fixture(n=100):
    cards=[];bindings={};records=[]
    for i in range(n):
        ident=f"synthetic-wave-{i}";version=f"synthetic-v-{i}"
        artist=f"Artist {i%12}"
        card={"id":i+1,"recording_id":ident,"_wave_identity":ident,
              "_wave_aliases":[ident,str(i+1)],"_wave_audio_pair":(ident,version),
              "title":f"Track {i}","artist":artist,"album_id":f"album-{i//3}",
              "verified_source":True,"_wave_traits":{"energy":(i%11)/10,"confidence":{"energy":1.}}}
        cards.append(card);bindings[ident]=version
        records.append(SyntheticVector(ident,version,synthetic_vector(ident,artist)))
    return cards,bindings,records

def test_v2_finite_version_model_and_duplicate_constraints():
    _,binding,r=vector_fixture(4)
    bad=lambda value:struct.pack("<512f",value,*([0.]*511))
    records=[*r, r[0], SyntheticVector(r[1].recording_id,r[1].audio_version,bad(1.)),
        SyntheticVector("unknown",r[0].audio_version,r[0].vector),
        SyntheticVector(r[0].recording_id,"wrong",r[0].vector),
        SyntheticVector(r[0].recording_id,r[0].audio_version,r[0].vector,model_id="wrong"),
        SyntheticVector(r[0].recording_id,r[0].audio_version,bad(float("nan"))),
        SyntheticVector(r[0].recording_id,r[0].audio_version,bad(float("inf"))),
        SyntheticVector(r[0].recording_id,r[0].audio_version,bad(0.)),
        SyntheticVector(r[0].recording_id,r[0].audio_version,b"")]
    index,stats=build_index(records,binding,cap=10)
    assert index.count==3 and stats["conflict"]==1 and stats["duplicate"]==1
    assert stats["unknown"]==1 and stats["version"]==1 and stats["model"]==1 and stats["invalid"]==4
    assert r[1].recording_id not in index.get_vectors([r[1].recording_id])

def test_v2_profiles_dislike_canonical_availability_mood_and_novelty():
    cards,binding,records=vector_fixture()
    index,stats=build_index(records,binding,cap=100)
    assert stats["accepted"]==100
    cards[3]["verified_source"]=False
    cards[4]["_wave_audio_pair"]=(cards[4]["recording_id"],"stale")
    # Same canonical recording with a distinct card ID must not reappear.
    cards.append({**cards[0],"id":1001,"_wave_aliases":[cards[0]["recording_id"],"1001"]})
    now=1800000000
    evidence=[{"type":"dislike","recording_id":cards[0]["recording_id"],"aliases":cards[0]["_wave_aliases"],"artist":cards[0]["artist"],"occurred_at":now}]
    likes=[{"type":"like","recording_id":c["recording_id"],"artist":c["artist"],"occurred_at":now}
          for c in cards if c["artist"]=="Artist 3" and c["verified_source"]]
    result,meta=recommend_core(cards,binding,index,evidence+likes,limit=20,now=now,session="s1",exclude={2})
    ids=[c["id"] for c in result]
    assert len(ids)==len(set(ids))==20 and not set(ids)&{1,2,4,5,1001}
    assert len({c["artist"] for c in result})>=8 and meta["neighbors"]>0
    cold,_=recommend_core(cards,binding,index,[],limit=20,now=now,session="s2")
    assert [t["id"] for t in cold]!=ids
    calm,_=recommend_core(cards,binding,index,[],limit=10,now=now,settings={"mood":"calm"})
    energy,_=recommend_core(cards,binding,index,[],limit=10,now=now,settings={"mood":"energetic"})
    avg=lambda rows:sum(t["_wave_traits"]["energy"] for t in rows)/len(rows)
    assert avg(energy)>avg(calm)
    empty,info=recommend_core(cards,binding,index,[],limit=20,exclude={c["id"] for c in cards})
    assert empty==[] and info["candidates"]==0

def test_v2_real_profile_event_reversals_and_technical_skip():
    now=1800000000;key="synthetic-wave-1";base={"recording_id":key,"artist":"A","occurred_at":now}
    p=profile_model.build_profile([{**base,"type":"like","seq":1},{**base,"type":"unlike","seq":2}],now=now)
    assert not p.tracks
    p=profile_model.build_profile([{**base,"type":"dislike","seq":1},{**base,"type":"remove_dislike","seq":2}],now=now)
    assert key not in p.blocked
    p=profile_model.build_profile([{**base,"type":"artist_seed"}],now=now)
    assert p.artists
    attempt={**base,"attempt_id":"a","played_ms":4000,"duration_ms":180000,"reason":"user"}
    p=profile_model.build_profile([{**attempt,"type":"early_skip"}],now=now)
    assert p.tracks[key]<0
    p=profile_model.build_profile([{**attempt,"type":"early_skip"},{**attempt,"type":"playback_error"}],now=now)
    assert not p.tracks
    p=profile_model.build_profile([{**attempt,"type":"playback_finished","played_ms":170000}],now=now)
    assert p.tracks[key]>0 and key in p.last_heard

def test_v2_original_sqlite_loader_model_provenance_version(tmp_path,monkeypatch):
    # Synthetic DB created by pytest; never opens any working source.
    path=tmp_path/"synthetic-wave.sqlite"
    monkeypatch.setenv("BETA_YANDEX_METADATA_ONLY","1")
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE tracks(id INTEGER PRIMARY KEY,file_hash TEXT,status TEXT,source TEXT,file_path TEXT,source_url TEXT);
          CREATE TABLE external_playback(id TEXT PRIMARY KEY,provider TEXT,source_id TEXT,verified_duration INTEGER,pending INTEGER);
          CREATE TABLE wave_v2_vectors(recording_id TEXT,audio_version TEXT,model_id TEXT,strategy TEXT,segmentation_version INTEGER,vector BLOB,created_at INTEGER,
              PRIMARY KEY(recording_id,audio_version,model_id,strategy,segmentation_version));
          CREATE TABLE wave_v2_audio_assets(recording_id TEXT PRIMARY KEY,audio_version_id TEXT,provider TEXT,source_id TEXT,verification_status TEXT,source_page TEXT);
          CREATE TABLE wave_v2_audio_aliases(alias_id TEXT PRIMARY KEY,recording_id TEXT);
          """+SCHEMA)
        db.executemany("INSERT INTO tracks VALUES (?,?,?,?,?,?)",[(1,"v1","approved","local","synthetic://1",None),(2,"v2","approved","yandex","synthetic://2",None),(3,"v3","pending","local","synthetic://3",None)])
        blob=synthetic_vector("synthetic-wave-1","A")
        rows=[("1","v1",MODEL_ID),("1","wrong",MODEL_ID),("2","v2",MODEL_ID),("3","v3",MODEL_ID),("99","missing",MODEL_ID),("1","v1","wrong")]
        db.executemany("INSERT INTO wave_v2_vectors VALUES (?,?,?,'A',1,?,1)",[(id,version,model,blob) for id,version,model in rows])
    index=VectorIndex(dimension=512,max_records=100)
    assert asyncio.run(index.refresh(path,model_id=MODEL_ID,segmentation_version=SEGMENTATION_VERSION))
    assert set(index.get_vectors(["1","2","3","99"],versioned=True,db_path=path))=={("1","v1")}
    with sqlite3.connect(path) as db:db.execute("UPDATE tracks SET file_hash='new' WHERE id=1")
    asyncio.run(index.refresh(path,force=True,model_id=MODEL_ID,segmentation_version=SEGMENTATION_VERSION))
    assert index.count==0

def test_v2_local_flag_and_auth_boundary():
    from fastapi.testclient import TestClient
    from web_stage.app import create
    from web_stage.store import prepare
    from web_tests.provider import Provider,ORIGIN,BOT,service
    from web_tests.test_web import login
    path=prepare("waveunit");p=Provider()
    with TestClient(create(path,service,BOT),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),8)
        assert not c.get("/api/web/music/wave-v2/status").json()["available"]
        assert c.get("/api/web/music/wave-v2/recommend").status_code==404
    with TestClient(create(path,service,BOT,wave_v2_preview=True),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        assert c.get("/api/web/music/wave-v2/recommend").status_code in (401,403)
        for uid in (1,2):
            login((c,p),uid)
            assert not c.get("/api/web/music/wave-v2/status").json()["available"]
            assert c.get("/api/web/music/wave-v2/recommend").status_code==403
        login((c,p),8)
        status=c.get("/api/web/music/wave-v2/status")
        assert status.status_code==200 and status.json()["available"] and status.json()["synthetic"]
        r=c.get("/api/web/music/wave-v2/recommend?limit=5&mood=calm&exclude=101")
        assert r.status_code==200,r.text
        result=r.json()
        assert result["source"]=="wave_v2_preview" and result["synthetic"] and len(result["tracks"])==5
        assert all(t["id"]!=101 and t["mode"]=="preview" and t["playable"] for t in result["tracks"])
        assert c.get("/api/web/music/wave-v2/recommend?mood=fictional").status_code==422
        assert not c.get("/api/web/auth/me").json()["rights"]["available"]["wave_v2"]
    with pytest.raises(ValueError):create(path,service,BOT,mode="local",wave_v2_preview=True)
