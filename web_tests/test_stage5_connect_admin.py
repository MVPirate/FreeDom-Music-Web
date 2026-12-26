"""Stage 5 conditional sync, Connect isolation and aggregate admin gates."""
from dataclasses import replace
from datetime import datetime,timezone,timedelta
import time
import pytest
from fastapi.testclient import TestClient

from web_stage.app import create
from web_stage.store import prepare,connect
from web_stage.login import Telegram
from web_tests.provider import Provider,service,ORIGIN,PREFIX
from web_tests.test_web import login,me,headers

SYNC="/api/web/data/sync"
CONNECT="/api/web/connect"
ADMIN="/api/web/admin/status"


@pytest.fixture(scope="module")
def path():
    return prepare("stage5unit")


@pytest.fixture
def ctx(path):
    p=Provider()
    app=create(path,service,connect_enabled=True)
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        yield c,p


def state(c,**changes):
    body={"track_id":101,"position":1.0,"context":"playlist","playing":True,"seq":100000}
    body.update(changes)
    return c.post(CONNECT+"/state",headers=headers(c),json=body)


def test_connect_default_closed_and_auth(path):
    p=Provider()
    with TestClient(create(path,service),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        assert c.get(CONNECT).status_code==401
        login((c,p),1)
        assert c.get(CONNECT).json()=={"enabled":False,"devices":[]}
        assert state(c).status_code==403
        assert c.post(CONNECT+"/continue",headers=headers(c),json={"sid":"unknown"}).status_code==403


@pytest.mark.parametrize("flag",[1,"true",None])
def test_connect_requires_explicit_boolean(path,flag):
    with pytest.raises(ValueError):
        create(path,service,connect_enabled=flag)


def test_connect_cannot_enable_outside_loopback_preview(path):
    for mode,origin in (("local",ORIGIN),("external",ORIGIN),("preview","https://localhost")):
        with pytest.raises(ValueError):
            create(path,Telegram(origin,service.client,service.secret),mode=mode,connect_enabled=True)


def test_connect_same_account_continue_and_stale_sequence(ctx):
    c,p=ctx
    login(ctx,1)
    first=state(c)
    assert first.status_code==200 and first.json()=={"accepted":True,"seq":100000}
    stale=state(c,position=2.0,seq=99999)
    assert stale.json()=={"accepted":False,"seq":100000}
    source=next(d for d in c.get(CONNECT).json()["devices"] if d["current"])
    assert source["track"]["id"]==101 and source["position"]==1.0 and source["playing"]
    assert source["active"] and source["seq"]==100000
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        login((d,p),1)
        listed=d.get(CONNECT).json()["devices"]
        assert next(x for x in listed if x["sid"]==source["sid"])["current"] is False
        r=d.post(CONNECT+"/continue",headers=headers(d),json={"sid":source["sid"]})
        assert r.status_code==200 and r.json()["position"]==1.0
        assert r.json()["context"]=="playlist" and r.json()["track"]["id"]==101
        assert set(r.json()["track"])=={"id","title","artist","duration","playable","cover"}
        assert not any(s in r.text for s in ("url","file_path","source_url"))
        # No command or side effect stops the source device.
        assert next(x for x in c.get(CONNECT).json()["devices"] if x["current"])["playing"]
        assert d.post(PREFIX+"/sessions/revoke",headers=headers(d),json={"sid":source["sid"]}).status_code==200
        assert d.post(CONNECT+"/continue",headers=headers(d),json={"sid":source["sid"]}).status_code==404
        assert c.get(CONNECT).status_code==401


def test_connect_different_account_hidden(ctx):
    c,p=ctx
    login(ctx,1)
    state(c)
    sid=next(d for d in c.get(CONNECT).json()["devices"] if d["current"])["sid"]
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        login((d,p),2)
        assert sid not in {x["sid"] for x in d.get(CONNECT).json()["devices"]}
        assert d.post(CONNECT+"/continue",headers=headers(d),json={"sid":sid}).status_code==404


@pytest.mark.parametrize("changes",[
    dict(track_id=1_000_000_001),dict(track_id=-1),dict(position=-1),dict(position=86401),
    dict(context="private playlist URL"),dict(seq=0),dict(seq=True),dict(playing="yes"),
    dict(source_url="https://private.invalid/audio"),dict(track_id=True),
])
def test_connect_rejects_private_or_unbounded_fields(ctx,changes):
    c,_=ctx
    login(ctx,1)
    assert state(c,**changes).status_code==422


def test_connect_requires_csrf_and_actual_playable_track(ctx,path):
    c,_=ctx
    login(ctx,1)
    assert c.post(CONNECT+"/state",headers={"Origin":ORIGIN},json={"track_id":101,"position":1,"context":"wave","playing":True,"seq":1}).status_code==403
    with connect(path) as db:
        db.execute("INSERT OR REPLACE INTO tracks(id,title,artist,duration,status) VALUES(999991,'Not a fixture','Synthetic',3,'approved')")
    try:
        assert state(c,track_id=999991).status_code==409
    finally:
        with connect(path) as db: db.execute("DELETE FROM tracks WHERE id=999991")


def test_conditional_sync_is_private_and_reauthorized(ctx):
    c,p=ctx
    login(ctx,1)
    first=c.get(SYNC)
    assert first.status_code==200
    tag=first.headers["etag"]
    assert first.headers["cache-control"]=="private, no-store"
    same=c.get(SYNC,headers={"If-None-Match":tag})
    assert same.status_code==304 and same.content==b""
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        assert d.get(SYNC,headers={"If-None-Match":tag}).status_code==401
        login((d,p),2)
        other=d.get(SYNC,headers={"If-None-Match":tag})
        assert other.status_code==200 and other.headers["etag"]!=tag
    old=me(c)["rights"]["consent"]
    try:
        assert c.put("/api/web/consent",headers=headers(c),json={"consent":not old}).status_code==200
        changed=c.get(SYNC,headers={"If-None-Match":tag})
        assert changed.status_code==200 and changed.headers["etag"]!=tag
    finally:
        c.put("/api/web/consent",headers=headers(c),json={"consent":old})


def test_conditional_sync_entitlement_time_driven_expiry(ctx,path):
    c,_=ctx
    login(ctx,2)
    with connect(path) as db:
        old=db.execute("SELECT is_premium,premium_expires_at FROM users WHERE id=2").fetchone()
        expiry=(datetime.now(timezone.utc)+timedelta(seconds=1.5)).isoformat()
        db.execute("UPDATE users SET is_premium=1,premium_expires_at=? WHERE id=2",(expiry,))
    try:
        before=c.get(SYNC)
        assert before.json()["premium_active"] is True
        time.sleep(1.6)
        after=c.get(SYNC,headers={"If-None-Match":before.headers["etag"]})
        assert after.status_code==200 and after.json()["premium_active"] is False
        assert before.json()["account_revision"]==after.json()["account_revision"]
    finally:
        with connect(path) as db:
            db.execute("UPDATE users SET is_premium=?,premium_expires_at=? WHERE id=2",tuple(old))


def test_admin_aggregate_no_user_data_and_diagnostics(ctx):
    c,p=ctx
    assert c.get(ADMIN).status_code==401 and c.get("/admin").status_code==401
    login(ctx,1)
    assert c.get(ADMIN).status_code==403 and c.get("/admin").status_code==403
    assert c.post("/api/web/diagnostics/playback",headers=headers(c),json={"prepare_ms":12.5,"playing_ms":70.0}).status_code==200
    assert c.post("/api/web/diagnostics/playback",headers=headers(c),json={"error":"decode"}).status_code==200
    for bad in ({"prepare_ms":-1},{"playing_ms":120001},{"error":"private path"},{"track_id":101},{}):
        assert c.post("/api/web/diagnostics/playback",headers=headers(c),json=bad).status_code==422
    login(ctx,9)
    r=c.get(ADMIN)
    assert r.status_code==200,r.text
    data=r.json()
    assert data["ready"] and data["mode"]=="preview"
    assert set(data["counts"])=={"users","tracks","albums","artists","playlists","active_sessions"}
    assert data["sources"]["synthetic"] and not data["sources"]["external_enabled"]
    assert data["wave"]=={"v1":"enabled","v2":"closed"}
    assert data["playback"]["start_avg_ms"]==70 and data["playback"]["start_samples"]==1
    assert data["playback"]["errors"]>=1
    assert c.get("/admin").status_code==200
    for private in (service.secret,"telegram_id","source_url","file_path","session_hash","staging.sqlite3"):
        assert private not in r.text
    ver=c.get("/api/web/version")
    assert ver.json()=={"build_sha":"local-preview","mode":"preview"}
    assert ver.headers["cache-control"]=="private, no-store"
