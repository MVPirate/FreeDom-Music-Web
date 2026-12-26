"""Bot-confirmation staging login with only mocked outbound Bot API methods."""
from dataclasses import replace
from pathlib import Path
import hashlib
import re
from urllib.parse import urlsplit, parse_qs

import pytest
from fastapi.testclient import TestClient

from web_stage.bot_login import BOT_PREFIX, WEBHOOK, BotClient
from web_stage.staging import StagingConfig,initialize_stage,create_staging
from web_stage.store import connect

ORIGIN="https://freedom-stage.example.org"
ADMIN=890000000001
MEMBER=890000000002
OUTSIDER=890000000003
BOTID=123456789
TOKEN=str(BOTID)+":mock-token-only-not-a-real-credential-abcdef"
SECRET="mock-webhook-secret-only-not-production-0123456789"
USERNAME="freedommusicwebbetabot"
ORIGIN_HEADER={"Origin":ORIGIN}
WEBHOOK_HEADER={"X-Telegram-Bot-Api-Secret-Token":SECRET}


@pytest.fixture
def cfg(tmp_path):
    directory=tmp_path/"freedom-web-stage4-bot"
    directory.mkdir(mode=0o700)
    conf=StagingConfig(ORIGIN,"","",frozenset({ADMIN,MEMBER}),directory,directory/"staging.sqlite3",
        admin_ids=frozenset({ADMIN}),auth_mode="bot",bot_username=USERNAME,
        bot_token=TOKEN,webhook_secret=SECRET)
    initialize_stage(conf)
    return conf


@pytest.fixture
def ctx(cfg,monkeypatch):
    outbound=[]
    def mock_call(self,method,data):
        outbound.append((method,data))
        return True
    monkeypatch.setattr(BotClient,"call",mock_call)
    app=create_staging(cfg)
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c:
        yield c,outbound


def start(c):
    r=c.post(BOT_PREFIX+"/start",headers=ORIGIN_HEADER)
    assert r.status_code==200,r.text
    return r,r.json()


def poll(c,challenge,headers=ORIGIN_HEADER):
    return c.post(BOT_PREFIX+"/poll",headers=headers,json={"challenge":challenge})


def message(challenge,tid=ADMIN,chat_type="private",chat_id=None,*,is_bot=False):
    return {"update_id":10,"message":{"message_id":1,
        "from":{"id":tid,"is_bot":is_bot,"first_name":"Mock Owner"},
        "chat":{"id":tid if chat_id is None else chat_id,"type":chat_type},
        "text":"/start "+challenge}}


def callback(challenge,tid=ADMIN,chat_type="private",chat_id=None,bot_id=BOTID):
    return {"update_id":11,"callback_query":{"id":"callback-test",
        "from":{"id":tid,"is_bot":False,"first_name":"Mock Owner"},
        "message":{"message_id":2,"chat":{"id":tid if chat_id is None else chat_id,"type":chat_type},
                   "from":{"id":bot_id,"is_bot":True}},
        "data":"fd:"+challenge}}


def deliver(c,body,headers=WEBHOOK_HEADER):
    r=c.post(WEBHOOK,headers=headers,json=body)
    assert r.status_code==200,r.text
    return r


def complete(c,uid=ADMIN):
    _,flow=start(c)
    deliver(c,message(flow["challenge"],uid))
    deliver(c,callback(flow["challenge"],uid))
    r=poll(c,flow["challenge"])
    assert r.status_code==200 and r.json()=={"status":"approved"}
    return c.get("/api/web/auth/me").json()


def auth_headers(c):
    return {"Origin":ORIGIN,"X-CSRF":c.get("/api/web/auth/me").json()["csrf"]}


@pytest.mark.parametrize("changes",[
    dict(auth_mode="other"),dict(bot_username="otherbot"),dict(bot_token=""),
    dict(bot_token="invalid"),dict(webhook_secret="short"),dict(webhook_secret="x"*32+"!"),
])
def test_bad_bot_config(cfg,changes):
    with pytest.raises(RuntimeError):
        replace(cfg,**changes)


def test_bot_env_no_oidc_secret_required(cfg,monkeypatch):
    values={"FM_STAGING_AUTH_MODE":"bot","FM_STAGING_ORIGIN":ORIGIN,
            "FM_STAGING_BOT_USERNAME":USERNAME,"FM_STAGING_BOT_TOKEN":TOKEN,
            "FM_STAGING_WEBHOOK_SECRET":SECRET,"FM_STAGING_ALLOWED_IDS":str(ADMIN),
            "FM_STAGING_ADMIN_IDS":str(ADMIN),"FM_STAGING_DATA_DIR":str(cfg.data_dir),
            "FM_STAGING_DB":str(cfg.db_path),"FM_STAGING_BUILD_SHA":"a"*40}
    for k,v in values.items(): monkeypatch.setenv(k,v)
    monkeypatch.delenv("FM_STAGING_CLIENT_ID",raising=False)
    monkeypatch.delenv("FM_STAGING_CLIENT_SECRET",raising=False)
    conf=StagingConfig.from_env()
    assert conf.auth_mode=="bot" and not conf.client_id and not conf.client_secret
    assert TOKEN not in repr(conf) and SECRET not in repr(conf)
    for name in ("FM_STAGING_BOT_USERNAME","FM_STAGING_BOT_TOKEN","FM_STAGING_WEBHOOK_SECRET"):
        with monkeypatch.context() as m:
            m.delenv(name)
            with pytest.raises(RuntimeError,match=name): StagingConfig.from_env()


def test_mode_disables_oidc_and_start_is_explicit(ctx):
    c,calls=ctx
    assert c.get("/api/web/auth/ready").json()=={"configured":True,"mode":"bot"}
    assert c.get("/api/web/auth/login").status_code==404
    assert c.get("/api/web/auth/callback?state=x&code=y").status_code==404
    assert c.get("/api/web/auth/callback").status_code==404
    assert c.get(BOT_PREFIX+"/start").status_code in (404,405)
    assert c.get("/api/web/auth/me").status_code==401
    assert not calls


def test_start_browser_secret_and_comparison_only(ctx,cfg):
    c,calls=ctx
    r,flow=start(c)
    assert set(flow)=={"challenge","code","telegram_url","expires_in"}
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}",flow["challenge"])
    assert re.fullmatch(r"[0-9]{6}",flow["code"]) and flow["expires_in"]==300
    url=urlsplit(flow["telegram_url"])
    assert url.scheme=="https" and url.netloc=="t.me" and url.path=="/"+USERNAME
    assert parse_qs(url.query)=={"start":[flow["challenge"]]}
    assert TOKEN not in r.text and SECRET not in r.text
    cookie=r.headers["set-cookie"]
    assert all(v in cookie for v in ("__Host-fm_bot=","Secure","HttpOnly","SameSite=lax","Path=/","Max-Age=300"))
    assert "Domain=" not in cookie
    raw=c.cookies.get("__Host-fm_bot")
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}",raw)
    with connect(cfg.db_path) as db:
        row=db.execute("SELECT * FROM web_bot_login").fetchone()
        assert row["challenge"]==hashlib.sha256(flow["challenge"].encode()).hexdigest()
        assert row["browser"]==hashlib.sha256(raw.encode()).hexdigest()
        assert row["confirmed"]==0 and row["telegram_id"] is None
        assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0]==0
    assert poll(c,flow["code"]).status_code==422
    assert c.post(BOT_PREFIX+"/poll",headers=ORIGIN_HEADER,json={"challenge":flow["challenge"],"telegram_id":ADMIN}).status_code==422
    assert poll(c,flow["challenge"]).json()=={"status":"pending"}
    assert c.get("/api/web/auth/me").status_code==401 and not calls


@pytest.mark.parametrize("headers",[{},{"Origin":"https://other.invalid"},{"Origin":ORIGIN,"Host":"evil.invalid"}])
def test_browser_origin_required(ctx,headers):
    c,_=ctx
    assert c.post(BOT_PREFIX+"/start",headers=headers).status_code==403
    _,flow=start(c)
    assert poll(c,flow["challenge"],headers).status_code==403


@pytest.mark.parametrize("headers",[
    {},{"X-Telegram-Bot-Api-Secret-Token":"wrong"},
    [("X-Telegram-Bot-Api-Secret-Token",SECRET),("X-Telegram-Bot-Api-Secret-Token",SECRET)],
    {"X-Telegram-Bot-Api-Secret-Token":SECRET,"Origin":ORIGIN},
    {"X-Telegram-Bot-Api-Secret-Token":SECRET,"Host":"evil.invalid"},
])
def test_webhook_only_exact_secret_and_originless(ctx,headers):
    c,calls=ctx
    _,flow=start(c)
    r=c.post(WEBHOOK,headers=headers,json=message(flow["challenge"]))
    assert r.status_code==403
    assert poll(c,flow["challenge"]).json()=={"status":"pending"} and not calls


def test_webhook_body_and_route_limits(ctx):
    c,calls=ctx
    assert c.post(WEBHOOK,headers=WEBHOOK_HEADER,content=b"x"*32769).status_code==413
    assert c.post(WEBHOOK,headers=WEBHOOK_HEADER,content=b"{bad").status_code==400
    assert c.post(WEBHOOK+"?x=1",headers=WEBHOOK_HEADER,json={}).status_code==403
    assert c.post(WEBHOOK+"/",headers=WEBHOOK_HEADER,json={}).status_code==403
    assert c.post("/api/web/consent",headers=WEBHOOK_HEADER,json={"consent":True}).status_code==403
    assert not calls


@pytest.mark.parametrize("params",[
    dict(tid=OUTSIDER),dict(chat_type="group"),dict(chat_id=MEMBER),dict(is_bot=True),
])
def test_unauthorized_start_no_message(ctx,params):
    c,calls=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"],**params))
    assert not calls and poll(c,flow["challenge"]).json()=={"status":"pending"}


def test_only_bound_browser_after_explicit_private_confirm(ctx,cfg):
    c,calls=ctx
    _,flow=start(c)
    key=flow["challenge"]
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        assert poll(d,key).status_code==410
        _,other=start(d)
        assert poll(d,key).status_code==410
        # A callback before an allowed private /start cannot approve.
        deliver(c,callback(key))
        assert not calls
        deliver(c,message(key))
        deliver(c,message(key))    # duplicate Telegram delivery
        deliver(c,message(key,MEMBER))
        assert len(calls)==1 and calls[0][0]=="sendMessage"
        prompt=calls[0][1]
        assert prompt["chat_id"]==ADMIN and flow["code"] in prompt["text"]
        assert prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"]=="fd:"+key
        assert c.get("/api/web/auth/me").status_code==401
        assert poll(c,key).json()=={"status":"pending"}
        for update in (callback(key,MEMBER),callback(key,chat_type="group"),
                       callback(key,chat_id=MEMBER),callback(key,bot_id=BOTID+1)):
            deliver(c,update)
        assert poll(c,key).json()=={"status":"pending"} and len(calls)==1
        deliver(c,callback(key))
        deliver(c,callback(key))   # no duplicate notification
        assert sorted(method for method,_ in calls)==["answerCallbackQuery","sendMessage","sendMessage"]
        assert c.get("/api/web/auth/me").status_code==401
        assert poll(d,key).status_code==410 and poll(d,other["challenge"]).json()=={"status":"pending"}
        r=poll(c,key)
        assert r.status_code==200 and r.json()=={"status":"approved"}
        assert "__Host-fm=" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"]
        u=c.get("/api/web/auth/me").json()
        assert u["name"]=="Mock Owner" and u["rights"]["admin"]
        assert c.get("/api/web/entitlements").status_code==200
        assert poll(c,key).status_code==410
        assert d.get("/api/web/auth/me").status_code==401
        with connect(cfg.db_path) as db:
            assert db.execute("SELECT count(*) FROM users").fetchone()[0]==1
            assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0]==1
        deliver(c,callback(key))
        assert len(calls)==3


def test_expiry_retry_and_unknown_deeplink(ctx,cfg):
    c,calls=ctx
    _,flow=start(c)
    with connect(cfg.db_path) as db:
        db.execute("UPDATE web_bot_login SET expires=0")
    deliver(c,message(flow["challenge"]))
    assert not calls and poll(c,flow["challenge"]).status_code==410
    _,next_flow=start(c)
    _,new_flow=start(c)
    deliver(c,message(next_flow["challenge"]))
    assert not calls
    assert poll(c,next_flow["challenge"]).status_code==410
    deliver(c,message(new_flow["challenge"]))
    assert len(calls)==1


def test_bot_login_reuses_account_and_existing_session_policy(ctx,cfg):
    c,calls=ctx
    first=complete(c)
    second=complete(c)
    assert first["id"]==second["id"]
    assert len(c.get("/api/web/auth/sessions").json())==1
    assert c.put("/api/web/consent",headers=ORIGIN_HEADER,json={"consent":True}).status_code==403
    assert c.put("/api/web/consent",headers=auth_headers(c),json={"consent":True}).status_code==200
    assert c.post("/api/web/auth/logout",headers=auth_headers(c)).status_code==200
    assert c.get("/api/web/auth/me").status_code==401


def test_allowlist_removed_before_consume(ctx,cfg):
    c,_=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"]))
    deliver(c,callback(flow["challenge"]))
    restricted=replace(cfg,allowed_ids=frozenset({MEMBER}),admin_ids=frozenset())
    with TestClient(create_staging(restricted),base_url=ORIGIN,follow_redirects=False) as d:
        d.cookies.update(c.cookies)
        assert poll(d,flow["challenge"]).status_code==403
        assert d.get("/api/web/auth/me").status_code==401


def test_prompt_failure_is_retryable_and_generic(ctx,monkeypatch):
    c,calls=ctx
    _,flow=start(c)
    def failed(self,method,data):
        calls.append((method,data))
        return len(calls)>1
    monkeypatch.setattr(BotClient,"call",failed)
    r=c.post(WEBHOOK,headers=WEBHOOK_HEADER,json=message(flow["challenge"]))
    assert r.status_code==503 and r.json()=={"detail":"temporary_bot_error"}
    assert TOKEN not in r.text and SECRET not in r.text
    deliver(c,message(flow["challenge"]))
    assert len(calls)==2
    deliver(c,callback(flow["challenge"]))
    assert poll(c,flow["challenge"]).json()=={"status":"approved"}


def test_wrong_browser_cannot_poll_approved_even_with_code(ctx):
    c,_=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"]))
    deliver(c,callback(flow["challenge"]))
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        assert poll(d,flow["challenge"]).status_code==410
        assert poll(d,flow["code"]).status_code==422
    assert c.get("/api/web/auth/me").status_code==401

def test_explicit_oidc_backup_has_no_bot_routes(cfg):
    backup=replace(cfg,auth_mode="oidc",client_id="12345",client_secret="unit-only-oidc-secret-0123456789")
    with TestClient(create_staging(backup),base_url=ORIGIN,follow_redirects=False) as c:
        assert c.get("/api/web/auth/ready").json()=={"configured":True,"mode":"oidc"}
        assert c.get("/api/web/auth/login").status_code==303
        assert c.post(BOT_PREFIX+"/start",headers=ORIGIN_HEADER).status_code in (404,405)
        assert c.post(WEBHOOK,headers=WEBHOOK_HEADER,json={}).status_code==403

def resume(c,headers=ORIGIN_HEADER):
    return c.post(BOT_PREFIX+"/resume",headers=headers)

def test_resume_approved_after_reload_only_cookie(ctx,cfg):
    c,calls=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"]))
    deliver(c,callback(flow["challenge"]))
    # Reload/another tab knows only its existing browser-bound HttpOnly cookie.
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as fresh:
        fresh.cookies.update(c.cookies)
        r=resume(fresh)
        assert r.status_code==200 and r.json()=={"status":"approved"}
        assert "__Host-fm=" in r.headers["set-cookie"]
        assert flow["challenge"] not in r.text and flow["code"] not in r.text
        assert fresh.get("/api/web/auth/me").json()["rights"]["admin"]
        assert resume(fresh).status_code==410
    assert resume(c).status_code==410
    assert len(calls)==3
    with connect(cfg.db_path) as db:
        assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0]==1

def test_resume_wrong_cookie_cannot_consume(ctx):
    c,_=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"]))
    deliver(c,callback(flow["challenge"]))
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as foreign:
        assert resume(foreign).status_code==410
        start(foreign)
        assert resume(foreign).json()=={"status":"pending"}
        assert foreign.get("/api/web/auth/me").status_code==401
    assert resume(c).json()=={"status":"approved"}

def test_resume_pending_never_issues_session(ctx,cfg):
    c,_=ctx
    _,flow=start(c)
    assert resume(c).json()=={"status":"pending"}
    deliver(c,message(flow["challenge"]))
    assert resume(c).json()=={"status":"pending"}
    assert c.get("/api/web/auth/me").status_code==401
    with connect(cfg.db_path) as db:
        assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0]==0

def test_resume_expired_and_origin_guard(ctx,cfg):
    c,_=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"]))
    deliver(c,callback(flow["challenge"]))
    assert resume(c,{}).status_code==403
    assert resume(c,{"Origin":"https://other.invalid"}).status_code==403
    with connect(cfg.db_path) as db:
        db.execute("UPDATE web_bot_login SET expires=0")
    assert resume(c).status_code==410
    assert c.get("/api/web/auth/me").status_code==401

def test_resume_preserves_existing_valid_session(ctx):
    c,_=ctx
    original=complete(c,ADMIN)
    sid=c.cookies.get("__Host-fm")
    _,flow=start(c)
    deliver(c,message(flow["challenge"],MEMBER))
    deliver(c,callback(flow["challenge"],MEMBER))
    assert resume(c).json()=={"status":"authenticated"}
    assert c.cookies.get("__Host-fm")==sid
    assert c.get("/api/web/auth/me").json()["id"]==original["id"]

def test_resume_and_poll_cannot_both_consume(ctx,cfg):
    c,_=ctx
    _,flow=start(c)
    deliver(c,message(flow["challenge"]))
    deliver(c,callback(flow["challenge"]))
    assert poll(c,flow["challenge"]).json()=={"status":"approved"}
    assert resume(c).status_code==410
    with connect(cfg.db_path) as db:
        assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0]==1
