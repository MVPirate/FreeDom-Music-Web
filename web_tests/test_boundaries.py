import time
from datetime import datetime,timezone
from fastapi.testclient import TestClient
from web_tests.test_web import path,context,login,headers,me
from web_tests.provider import ORIGIN,PREFIX,service,Provider
from web_stage.app import create
from web_stage.login import Telegram
from web_stage.store import connect
from backend.web_rights import rights,Access

def test_unconfigured(path):
    with TestClient(create(path,Telegram(ORIGIN,"","")),base_url=ORIGIN) as c:
        assert c.get(PREFIX+"/login").status_code==503
        assert c.get("/api/web/library?telegram_id=890000000001").status_code==401
        assert c.get("/api/web/entitlements",headers={"origin":"https://example.invalid"}).status_code==403

def test_member_gate(context,monkeypatch):
    login(context)
    c,p=context
    monkeypatch.setenv("BOT_REQUIRED_CHANNEL","synthetic-channel")
    assert c.get(PREFIX+"/me").status_code==403
    monkeypatch.delenv("BOT_REQUIRED_CHANNEL")
    monkeypatch.setenv("BETA_ADMIN_ONLY","1")
    assert c.get("/api/web/library").status_code==403

def test_free_write(context):
    login(context,1)
    c,_=context
    r=c.put("/api/web/equalizer?premium_active=1",headers=headers(c),json={"enabled":True,"gains":[0]*5,"presets":{}})
    assert r.status_code==403

def test_flow_expiry(context,path):
    c,p=context
    cb=p.callback(c.get(PREFIX+"/login").headers["location"],1)
    with connect(path) as db:
        db.execute("UPDATE web_login SET expiry=0")
    assert c.get(cb).status_code==401

def test_unknown_account(context):
    login(context,10,403)

def test_changed_consent(context):
    login(context,7)
    c,_=context
    for value in (True,False):
        assert c.put("/api/web/consent",json={"consent":value},headers=headers(c)).status_code==200
        r=me(c)["rights"]
        assert r["consent"]==value and not r["available"]["wave_v2"]

def test_https(path):
    https="https://localhost"
    p=Provider()
    client=Telegram(https,service.client,service.secret)
    with TestClient(create(path,client),base_url=https,follow_redirects=False) as c,p.mock():
        r=c.get(PREFIX+"/login")
        assert "Secure" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
        cb=p.callback(r.headers["location"],1,client)
        r=c.get(cb)
        assert r.status_code==303
        line=r.headers["set-cookie"]
        assert "__Host-fm=" in line and "SameSite=lax" in line and "Secure" in line

def test_expiry_exact():
    now=datetime.now(timezone.utc)
    for value in (now.isoformat(),"malformed"):
        assert not rights({"is_premium":1,"premium_expires_at":value},Access(True),now)["premium_active"]
