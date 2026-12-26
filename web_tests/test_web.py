import time,hmac,json
from dataclasses import replace
from datetime import datetime,timezone,timedelta
from urllib.parse import urlencode
import pytest
from fastapi.testclient import TestClient
from web_stage.app import create
from web_stage.store import prepare,connect
from backend.web_rights import Access,rights,offline_deadline,FREE,PAID,OFFLINE,WAVE
from web_tests.provider import Provider,ORIGIN,BOT,PREFIX,service

@pytest.fixture(scope="module")
def path():
    return prepare("unit")

@pytest.fixture
def context(path):
    p=Provider()
    app=create(path,service,BOT)
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as client,p.mock():
        yield client,p

def login(ctx,uid=2,status=303):
    c,p=ctx
    loc=c.get(PREFIX+"/login").headers["location"]
    callback=p.callback(loc,uid)
    r=c.get(callback)
    assert r.status_code==status,r.text
    return callback

def me(c):
    return c.get(PREFIX+"/me").json()

def headers(c):
    return {"origin":ORIGIN,"x-csrf":me(c)["csrf"]}

@pytest.mark.parametrize("uid",[1,2,3,4,5,6,7,8,9])
def test_accounts(context,uid):
    c,_=context
    login(context,uid,403 if uid in (5,6) else 303)
    if uid in (5,6):
        assert c.get(PREFIX+"/me").status_code==401
        return
    result=me(c)
    assert result["id"]==uid
    ent=result["rights"]
    assert ent["admin"]==(uid==9)
    assert ent["premium_active"]==(uid in (2,7,8))
    assert not ent["available"]["wave_v2"]
    assert all(ent["features"][x] for x in FREE)
    assert all(ent["features"][x]==ent["premium_active"] for x in PAID)
    assert c.get("/api/web/equalizer").status_code==(200 if uid in (2,7,8) else 403)
    data=c.get("/api/web/library").json()
    assert [t["id"] for t in data["likes"]]==[uid] and len(data["playlists"])==1

@pytest.mark.parametrize("key,value",[("aud","wrong"),("iss","other"),("exp",1),("nonce","x"),
    ("id","2"),("iat",1),("id",True),("sub",None)])
def test_invalid_claim(context,key,value):
    context[1].overrides[key]=value
    login(context,status=401)

def test_bad_signature(context):
    context[1].bad_signature=True
    login(context,status=401)

def test_flow(context):
    c,p=context
    cb=p.callback(c.get(PREFIX+"/login").headers["location"],2)
    assert c.get(cb.replace("state=","state=bad")).status_code==401
    old=c.cookies.get("fm_local_flow")
    assert c.get(cb).status_code==303
    c.cookies.set("fm_local_flow",old)
    assert c.get(cb).status_code==401
    assert me(c)["id"]==2

def twa(uid):
    d={"auth_date":str(int(time.time())),"user":json.dumps({"id":890000000000+uid,"first_name":"test"})}
    data="\n".join(k+"="+v for k,v in sorted(d.items()))
    key=hmac.digest(b"WebAppData",BOT.encode(),"sha256")
    d["hash"]=hmac.digest(key,data.encode(),"sha256").hex()
    return {"authorization":"TWA "+urlencode(d)}

def test_twa(context,path):
    c,_=context
    before=c.get(PREFIX+"/me",headers=twa(2)).json()
    assert before["id"]==2 and before["rights"]["premium_active"]
    assert c.get(PREFIX+"/me",headers=twa(5)).status_code==403
    assert c.get(PREFIX+"/me",headers={"Authorization":"TWA invalid"}).status_code==401
    login(context)
    assert me(c)["id"]==before["id"]
    assert c.get(PREFIX+"/me",headers=twa(1)).status_code==401
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM users").fetchone()[0]==9

def test_logout_csrf(context):
    c,_=context
    login(context)
    h=headers(c)
    assert c.post(PREFIX+"/logout",headers={"origin":ORIGIN}).status_code==403
    assert c.post(PREFIX+"/logout",headers={**h,"origin":"https://other.invalid"}).status_code==403
    assert c.post(PREFIX+"/logout",headers=h).status_code==200
    assert c.get(PREFIX+"/me").status_code==401

def test_expire(context,path):
    c,_=context
    login(context)
    with connect(path) as db:
        db.execute("UPDATE web_sessions SET expires=1")
    assert c.get(PREFIX+"/me").status_code==401

def test_multidevice(context,path):
    c,p=context
    login(context)
    sid=next(x["sid"] for x in c.get(PREFIX+"/sessions").json() if x["current"])
    with TestClient(create(path,service),base_url=ORIGIN,follow_redirects=False) as other:
        login((other,p),1)
        assert other.post(PREFIX+"/sessions/revoke",headers=headers(other),json={"sid":sid}).status_code==404
        login((other,p))
        assert other.post(PREFIX+"/sessions/revoke",headers=headers(other),json={"sid":sid}).status_code==200
        assert c.get(PREFIX+"/me").status_code==401 and me(other)["id"]==2

def test_live_plan(context,path):
    login(context)
    c,_=context
    eq="/api/web/equalizer"
    body=dict(enabled=True,gains=[1]*5,presets={"Night":[1]*5})
    h=headers(c)
    assert c.put(eq,headers=h,json=body).status_code==200
    assert c.put(eq,headers=h,json=dict(body,plan="premium")).status_code==422
    library=c.get("/api/web/library").json()
    with connect(path) as db:
        expiry=db.execute("SELECT premium_expires_at FROM users WHERE id=2").fetchone()[0]
    try:
        for bit,end,active in [(1,"2000-01-01",False),(1,expiry,True),(0,expiry,False),(1,None,True)]:
            with connect(path) as db:
                db.execute("UPDATE users SET is_premium=?,premium_expires_at=? WHERE id=2",(bit,end))
            assert c.get("/api/web/entitlements?plan=premium").json()["premium_active"]==active
            assert c.get(eq).status_code==(200 if active else 403)
            if not active:
                assert c.put(eq,headers=h,json=body).status_code==403
            else:
                assert c.get(eq).json()==body
            assert c.get("/api/web/library").json()==library
    finally:
        with connect(path) as db:
            db.execute("UPDATE users SET is_premium=1,premium_expires_at=? WHERE id=2",(expiry,))

@pytest.mark.parametrize("flags",range(128))
def test_v2_matrix(flags):
    admitted,paid,tester,admin,enabled,platform,consent=[bool(flags & (1<<i)) for i in range(7)]
    access=Access(admitted,admin=admin,tester=tester,consent=consent,
        enabled=frozenset(FREE|(WAVE if enabled else set())),platform=frozenset(FREE|(WAVE if platform else set())))
    result=rights(dict(is_premium=paid),access)
    assert result["available"]["wave_v2"]==all((admitted,paid,tester,enabled,platform,consent))
    assert result["wave_mode"]==("v2" if result["available"]["wave_v2"] else "v1" if admitted else None)
    assert rights(dict(is_premium=paid),replace(access,closed=False))["available"]["wave_v2"]==all((admitted,paid,enabled,platform,consent))

@pytest.mark.parametrize("kind",sorted(OFFLINE))
def test_offline(kind):
    now=datetime.now(timezone.utc)
    policy=Access(True,platform=frozenset(OFFLINE),enabled=frozenset(OFFLINE))
    user=dict(is_premium=True,premium_expires_at=(now+timedelta(days=4)).isoformat())
    assert offline_deadline(user,policy,kind,content_allowed=True,now=now)==now+timedelta(days=4)
    assert offline_deadline(user,policy,kind,content_allowed=True,days=2,now=now)==now+timedelta(days=2)
    assert not offline_deadline(user,policy,kind,content_allowed=False)
    assert not offline_deadline(user,Access(True),kind,content_allowed=True)
    assert not offline_deadline({},policy,kind,content_allowed=True)
