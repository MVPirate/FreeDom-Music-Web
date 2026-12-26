"""Staging security contract: isolated DB and locally signed transport only.
No Telegram network, real credentials or production database are used.
"""
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from datetime import datetime,timezone
import base64
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from web_stage import ROOT
from web_stage.app import create
from web_stage.login import PREFIX, Telegram
from web_stage.staging import (StagingConfig,initialize_stage,create_staging,
                              prepare_stage,set_plan)
from web_stage.store import connect
from web_tests.provider import Provider

ORIGIN="https://freedom-stage.example.org"
BASE=890000000000
ADMIN=BASE+1
MEMBER=BASE+2
OTHER=BASE+3
SECRET="unit-only-oidc-secret-0123456789"
AUTH=Telegram(ORIGIN,"12345",SECRET)


def config_at(directory):
    return StagingConfig(origin=ORIGIN,client_id=AUTH.client,client_secret=SECRET,
        allowed_ids=frozenset({ADMIN,MEMBER}),admin_ids=frozenset({ADMIN}),
        data_dir=directory,db_path=directory/"staging.sqlite3")


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    conf=config_at(directory)
    initialize_stage(conf)
    return conf


@pytest.fixture
def ctx(cfg):
    p=Provider()
    app=create_staging(cfg)
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        yield c,p


def login(ctx,uid=1,status=303):
    c,p=ctx
    r=c.get(PREFIX+"/login")
    assert r.status_code==303
    cb=p.callback(r.headers["location"],uid,AUTH)
    r=c.get(cb)
    assert r.status_code==status,r.text
    return r,cb


def me(c):
    r=c.get(PREFIX+"/me")
    assert r.status_code==200,r.text
    return r.json()


def headers(c):
    return {"Origin":ORIGIN,"X-CSRF":me(c)["csrf"]}


@pytest.mark.parametrize("origin",[
    "http://freedom-stage.example.org","https://localhost","https://127.0.0.1",
    ORIGIN+"/","https://example.org/a","https://example.org:443","https://user@example.org",
    "https://foo..org","https://example.org?q=1","https://example.org#fragment",
    "https://foo.invalid","https://-foo.org","https://foo.local","https://foo.org.",
])
def test_bad_origin(tmp_path_factory,origin):
    # IP literal is not a DNS domain for this closed HTTPS service.
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    with pytest.raises(RuntimeError):
        replace(config_at(directory),origin=origin)


@pytest.mark.parametrize("key,value",[
    ("client_id",""),("client_id","abc"),("client_secret",""),
    ("client_secret","REPLACE_SECURELY_LOCALLY"),
    ("client_secret","synthetic-client-invalid"),
    ("allowed_ids",frozenset()),("allowed_ids",frozenset({True})),
    ("allowed_ids",frozenset({0})),("allowed_ids",frozenset({2**63})),
    ("admin_ids",frozenset({OTHER})),
])
def test_invalid_config(tmp_path_factory,key,value):
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    with pytest.raises(RuntimeError):
        replace(config_at(directory),**{key:value})


def test_db_exact_name_and_parent(tmp_path_factory):
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    conf=config_at(directory)
    for path in (directory/"production.sqlite3",directory.parent/"staging.sqlite3",Path("staging.sqlite3")):
        with pytest.raises(RuntimeError):
            replace(conf,db_path=path)


def test_refuse_nonempty_directory(tmp_path_factory):
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    conf=config_at(directory)
    sentinel=conf.db_path
    sentinel.write_bytes(b"do not touch existing database")
    with pytest.raises(RuntimeError):
        initialize_stage(conf)
    assert sentinel.read_bytes()==b"do not touch existing database"


def test_refuse_uninitialized_factory(tmp_path_factory):
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    conf=config_at(directory)
    with pytest.raises(RuntimeError):
        create_staging(conf)
    assert not list(directory.iterdir())


def test_initial_empty_and_no_synthetic(tmp_path_factory):
    directory=tmp_path_factory.mktemp("freedom-web-stage4-")
    conf=config_at(directory)
    path=initialize_stage(conf)
    assert initialize_stage(conf)==path
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM users").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM tracks").fetchone()[0]==0
        assert db.execute("SELECT version FROM web_staging").fetchone()[0]==1
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_synthetic'").fetchone()
    with pytest.raises((RuntimeError,ValueError,sqlite3.Error)):
        create(path,AUTH)


def test_refuse_mixed_marker(tmp_path_factory):
    conf=config_at(tmp_path_factory.mktemp("freedom-web-stage4-"))
    initialize_stage(conf)
    with connect(conf.db_path) as db:
        db.execute("CREATE TABLE web_synthetic(version INTEGER)")
        db.execute("INSERT INTO web_synthetic VALUES(1)")
    with pytest.raises(RuntimeError):
        prepare_stage(conf)


@pytest.mark.parametrize("flag",["FM_STAGING_WAVE_V2_ENABLED","FM_STAGING_TELEGRAM_POLLING",
                                  "FM_STAGING_PRODUCTION_QUEUE","FM_STAGING_SYNTHETIC"])
def test_env_forbids_production_flags(monkeypatch,flag):
    monkeypatch.setenv(flag,"1")
    with pytest.raises(RuntimeError,match=flag):
        StagingConfig.from_env()


@pytest.mark.parametrize("name",["FM_STAGING_ORIGIN","FM_STAGING_CLIENT_ID","FM_STAGING_CLIENT_SECRET",
                                  "FM_STAGING_ALLOWED_IDS","FM_STAGING_DATA_DIR","FM_STAGING_DB"])
def test_env_missing_required(monkeypatch,cfg,name):
    values={"FM_STAGING_ORIGIN":ORIGIN,"FM_STAGING_CLIENT_ID":AUTH.client,
            "FM_STAGING_CLIENT_SECRET":SECRET,"FM_STAGING_ALLOWED_IDS":str(ADMIN),
            "FM_STAGING_DATA_DIR":str(cfg.data_dir),"FM_STAGING_DB":str(cfg.db_path)}
    for k,v in values.items(): monkeypatch.setenv(k,v)
    monkeypatch.delenv(name)
    with pytest.raises(RuntimeError,match=name):
        StagingConfig.from_env()


def test_auth_redirect_scopes_and_cookie(ctx):
    c,_=ctx
    r=c.get(PREFIX+"/login")
    query=parse_qs(urlsplit(r.headers["location"]).query)
    assert r.status_code==303
    assert query["scope"]==["openid profile"]
    assert query["response_type"]==["code"]
    assert query["redirect_uri"]==[AUTH.callback]
    assert query["code_challenge_method"]==["S256"]
    assert len(query["nonce"][0])>=32 and len(query["state"][0])>=32
    assert all(x in r.headers["set-cookie"] for x in ("__Host-fm_flow=","HttpOnly","Secure","SameSite=lax","Path=/"))
    assert "Domain=" not in r.headers["set-cookie"]
    assert r.headers["cache-control"]=="private, no-store"
    assert r.headers["referrer-policy"]=="no-referrer"


def test_allowlisted_new_account_and_idempotent_profile(ctx,cfg):
    c,p=ctx
    p.overrides["name"]="Stage Four Test"
    r,_=login(ctx)
    assert "__Host-fm=" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"]
    u=me(c)
    assert u["name"]=="Stage Four Test"
    assert u["rights"]["admin"] and not u["rights"]["available"]["wave_v2"]
    assert u["rights"]["plan"]=="free"
    login(ctx)
    assert me(c)["id"]==u["id"]
    with connect(cfg.db_path) as db:
        assert db.execute("SELECT count(*) FROM users WHERE telegram_id=?",(ADMIN,)).fetchone()[0]==1


def test_non_admitted_no_account_provision(ctx,cfg):
    c,_=ctx
    login(ctx,3,status=403)
    assert c.get(PREFIX+"/me").status_code==401
    with connect(cfg.db_path) as db:
        assert db.execute("SELECT 1 FROM users WHERE telegram_id=?",(OTHER,)).fetchone() is None


@pytest.mark.parametrize("claim,value", [
    ("aud","bad"),("iss","bad"),("nonce","bad"),("exp",1),("iat",1),
    ("id",True),("id","0123"),("sub",None),("sub",""),
])
def test_claims_rejected(ctx,claim,value):
    c,p=ctx
    p.overrides[claim]=value
    login(ctx,status=401)
    assert c.get(PREFIX+"/me").status_code==401


def test_signature_rejected(ctx):
    _,p=ctx
    p.bad_signature=True
    login(ctx,status=401)


def test_oauth_state_browser_and_replay(ctx):
    c,p=ctx
    loc=c.get(PREFIX+"/login").headers["location"]
    cb=p.callback(loc,1,AUTH)
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        assert d.get(cb).status_code==401
    assert c.get(cb+"&state=other").status_code==401
    assert c.get(cb).status_code==303
    assert c.get(cb).status_code==401


def test_oauth_expired_flow(ctx,cfg):
    c,p=ctx
    cb=p.callback(c.get(PREFIX+"/login").headers["location"],1,AUTH)
    with connect(cfg.db_path) as db: db.execute("UPDATE web_login SET expiry=0")
    assert c.get(cb).status_code==401


@pytest.mark.parametrize("route",[
    "/api/web/library","/api/web/entitlements","/api/web/music/search?q=hello",
    "/api/web/music/mode","/api/web/music/wave-v2/status",
    "/api/web/auth/sessions","/api/web/admin/health","/api/web/auth/me",
])
def test_unauthenticated_denied(ctx,route):
    c,_=ctx
    assert c.get(route).status_code==401


def test_reject_twa_and_cross_origin(ctx):
    c,_=ctx
    login(ctx)
    assert c.get(PREFIX+"/me",headers={"Authorization":"TWA bogus"}).status_code==403
    assert c.get(PREFIX+"/me",headers={"Origin":"https://other.invalid"}).status_code==403
    assert c.get(PREFIX+"/me",headers={"Host":"other.invalid"}).status_code==403
    assert c.get(PREFIX+"/me?tgWebAppData=bogus").status_code==403
    assert c.options("/api/web/library",headers={"Origin":"https://other.invalid",
        "Access-Control-Request-Method":"GET"}).status_code==403


@pytest.mark.parametrize("case",["no-origin","wrong-origin","wrong-csrf","no-csrf","duplicate-csrf"])
def test_mutations_require_origin_and_csrf(ctx,case):
    c,_=ctx
    login(ctx)
    h=headers(c)
    if case=="no-origin": del h["Origin"]
    if case=="wrong-origin": h["Origin"]="https://other.invalid"
    if case=="wrong-csrf": h["X-CSRF"]="incorrect"
    if case=="no-csrf": del h["X-CSRF"]
    if case=="duplicate-csrf": h=list(h.items())+[("X-CSRF","duplicated")]
    assert c.put("/api/web/consent",json={"consent":True},headers=h).status_code==403


def test_same_origin_consent_logout_session(ctx):
    c,_=ctx
    login(ctx)
    h=headers(c)
    assert c.put("/api/web/consent",json={"consent":True},headers=h).status_code==200
    assert me(c)["rights"]["consent"]
    r=c.post(PREFIX+"/logout",headers=h)
    assert r.status_code==200
    assert "Max-Age=0" in r.headers["set-cookie"]
    assert c.get(PREFIX+"/me").status_code==401


def test_expired_session(ctx,cfg):
    c,_=ctx
    login(ctx)
    with connect(cfg.db_path) as db:
        db.execute("UPDATE web_sessions SET expires=0")
    assert c.get(PREFIX+"/me").status_code==401


def test_two_accounts_session_and_library_isolation(ctx):
    c,p=ctx
    login(ctx,1)
    first=me(c)["id"]
    sid=next(x["sid"] for x in c.get(PREFIX+"/sessions").json() if x["current"])
    with TestClient(c.app,base_url=ORIGIN,follow_redirects=False) as d:
        login((d,p),2)
        assert me(d)["id"]!=first and not me(d)["rights"]["admin"]
        assert d.post(PREFIX+"/sessions/revoke",json={"sid":sid},headers=headers(d)).status_code==404
        assert d.get("/api/web/admin/health").status_code==403
        login((d,p),1)
        assert me(d)["id"]==first
        assert d.post(PREFIX+"/sessions/revoke",json={"sid":sid},headers=headers(d)).status_code==200
        assert c.get(PREFIX+"/me").status_code==401
        assert me(d)["id"]==first


def test_block_and_allowlist_removal(ctx,cfg):
    c,_=ctx
    login(ctx)
    with connect(cfg.db_path) as db:
        db.execute("UPDATE web_access SET blocked=1 WHERE uid=?",(me(c)["id"],))
    try:
        assert c.get(PREFIX+"/me").status_code==403
    finally:
        with connect(cfg.db_path) as db: db.execute("UPDATE web_access SET blocked=0")
    limited=replace(cfg,allowed_ids=frozenset({MEMBER}),admin_ids=frozenset())
    app=create_staging(limited)
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as d:
        d.cookies.update(c.cookies)
        assert d.get(PREFIX+"/me").status_code==403


def test_stage_free_premium_revoke_and_preserve_eq(ctx,cfg):
    c,_=ctx
    login(ctx)
    eq="/api/web/equalizer"
    body=dict(enabled=True,gains=[1]*5,presets={"One":[1]*5})
    try:
        set_plan(cfg,ADMIN,"free")
        assert c.get(eq+"?premium=1").status_code==403
        set_plan(cfg,ADMIN,"premium",1)
        assert c.put(eq,json=body,headers=headers(c)).status_code==200
        assert c.get(eq).json()==body
        set_plan(cfg,ADMIN,"free")
        assert c.get(eq).status_code==403
        assert c.put(eq,json=body,headers=headers(c)).status_code==403
        set_plan(cfg,ADMIN,"premium",2)
        assert c.get(eq).json()==body
        with connect(cfg.db_path) as db:
            db.execute("UPDATE users SET premium_expires_at='2000-01-01' WHERE telegram_id=?",(ADMIN,))
        assert not me(c)["rights"]["premium_active"]
        assert c.get(eq).status_code==403
    finally:
        set_plan(cfg,ADMIN,"free")


@pytest.mark.parametrize("identifier,plan,days",[(OTHER,"free",None),(ADMIN,"premium",0),
    (ADMIN,"premium",366),(ADMIN,"free",2),(ADMIN,"vip",None)])
def test_operator_plan_validation(cfg,identifier,plan,days):
    with pytest.raises(RuntimeError):
        set_plan(cfg,identifier,plan,days)


def test_health_and_privacy(ctx):
    c,_=ctx
    r=c.get("/healthz")
    assert r.status_code==200 and set(r.json())=={"ready"}
    assert r.headers["strict-transport-security"]=="max-age=31536000"
    assert r.headers["cache-control"]=="private, no-store"
    assert c.get("/openapi.json").status_code==404
    assert c.get("/docs").status_code==404
    login(ctx)
    r=c.get("/api/web/admin/health")
    assert r.status_code==200 and r.json()["ready"]
    assert not any(x in r.text for x in (SECRET,str(ADMIN),"staging.sqlite3","access_token"))
    r=c.get(PREFIX+"/callback?secret=do-not-reflect-this")
    assert r.status_code==422 and "do-not-reflect-this" not in r.text


def test_no_preview_data_or_toggle(ctx):
    c,_=ctx
    login(ctx)
    result=c.get("/api/web/music/mode").json()
    assert result["mode"]=="staging"
    assert not result["external_enabled"]
    assert c.get("/api/web/entitlements?plan=premium").json()["plan"]=="free"
    assert c.get("/api/web/music/wave-v2/status").json()["available"] is False
    assert c.get("/api/web/preview").status_code==404
    assert c.get("/api/web/test/login?telegram_id="+str(ADMIN)).status_code==404


def test_env_build_sha_and_no_secret_repr(monkeypatch,cfg):
    env={"FM_STAGING_ORIGIN":ORIGIN,"FM_STAGING_CLIENT_ID":AUTH.client,
         "FM_STAGING_CLIENT_SECRET":SECRET,"FM_STAGING_ALLOWED_IDS":str(ADMIN),
         "FM_STAGING_ADMIN_IDS":str(ADMIN),"FM_STAGING_DATA_DIR":str(cfg.data_dir),
         "FM_STAGING_DB":str(cfg.db_path),"FM_STAGING_BUILD_SHA":"not-a-version"}
    for k,v in env.items(): monkeypatch.setenv(k,v)
    with pytest.raises(RuntimeError,match="BUILD_SHA"):
        StagingConfig.from_env()
    monkeypatch.setenv("FM_STAGING_BUILD_SHA","a"*40)
    conf=StagingConfig.from_env()
    assert conf.build_sha=="a"*40 and SECRET not in repr(conf)
    assert SECRET not in repr(conf.telegram)


def test_token_exchange_official_basic_and_pkce(cfg):
    class CheckedProvider(Provider):
        def transport(self,req):
            if req.url.path=="/token":
                auth="Basic "+base64.b64encode((AUTH.client+":"+AUTH.secret).encode()).decode()
                assert req.headers["authorization"]==auth
                body=parse_qs(req.content.decode())
                assert body["client_id"]==[AUTH.client]
                assert body["redirect_uri"]==[AUTH.callback]
                assert body["grant_type"]==["authorization_code"]
                assert "client_secret" not in body
            return super().transport(req)
    p=CheckedProvider()
    with TestClient(create_staging(cfg),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p))

def test_stage_build_no_preview_payload(cfg):
    import json
    from web_stage import ROOT
    assert cfg.dist==ROOT/"web"/"dist-staging"
    assert json.loads((cfg.dist/"staging-build.json").read_text(encoding="utf-8"))=={"mode":"staging","version":1}
    scripts=list((cfg.dist/"assets").glob("*.js"))
    assert scripts
    bundle="".join(p.read_text(encoding="utf-8") for p in scripts)
    for prohibited in ("fixture_count","/api/web/music/local?","local-audio","webkitdirectory",
                       "Демонстрационный каталог","Использовать тестовый пример",
                       "Добавить в локальный каталог","FM_STAGING_CLIENT_SECRET"):
        assert prohibited not in bundle
    with pytest.raises(RuntimeError):
        replace(cfg,dist=ROOT/"web"/"dist")

def test_stage_serves_real_closed_bundle(ctx,cfg):
    c,_=ctx
    r=c.get("/")
    assert r.status_code==200 and r.headers["cache-control"]=="private, no-store"
    assert r.content==(cfg.dist/"index.html").read_bytes()
    script=next((cfg.dist/"assets").glob("*.js"))
    r=c.get("/assets/"+script.name)
    assert r.status_code==200 and r.content==script.read_bytes()
    assert r.headers["cache-control"]=="public, max-age=31536000, immutable"
    assert c.get("/staging-build.json").status_code==404
    login(ctx)
    assert c.get("/api/web/music/local").status_code==404
    assert c.post("/api/web/music/local?filename=x.wav",headers=headers(c),content=b"x").status_code in (404,405)

@pytest.mark.parametrize("kind,expected",[
    ("missing_nonce","jwt_nonce_missing"),
    ("bad_nonce","jwt_nonce_invalid"),
    ("missing_id","jwt_id_missing"),
    ("string_id","jwt_id_type"),
    ("bad_aud","jwt_audience"),
    ("bad_issuer","jwt_issuer"),
    ("expired","jwt_clock"),
    ("bad_signature","jwt_signature"),
    ("token_400","token_http_400"),
])
def test_oidc_rejection_categories_no_sensitive_payload(ctx,caplog,kind,expected):
    import logging
    import httpx
    c,p=ctx
    r=c.get(PREFIX+"/login")
    cb=p.callback(r.headers["location"],1,AUTH)
    if kind=="missing_nonce":
        p.claims.pop("nonce")
    elif kind=="bad_nonce":
        p.claims["nonce"]="test-private-value-do-not-log"
    elif kind=="missing_id":
        p.claims.pop("id")
    elif kind=="string_id":
        p.claims["id"]="0"+str(ADMIN)
    elif kind=="bad_aud":
        p.claims["aud"]="test-private-value-do-not-log"
    elif kind=="bad_issuer":
        p.claims["iss"]="test-private-value-do-not-log"
    elif kind=="expired":
        p.claims["exp"]=1
    elif kind=="bad_signature":
        p.bad_signature=True
    elif kind=="token_400":
        # Provider failure is mapped only to a bounded HTTP category.
        original=p.transport
        def fail(req):
            return httpx.Response(400,json={"error_description":"test-private-value-do-not-log"}) if req.url.path=="/token" else original(req)
        # Repatch because MockTransport captured the original callable.
        p.transport=fail
    with caplog.at_level(logging.WARNING,logger="uvicorn.error"):
        if kind=="token_400":
            with p.mock():
                result=c.get(cb)
        else:
            result=c.get(cb)
    assert result.status_code==401 and result.json()=={"detail":"invalid_telegram_login"}
    assert "telegram_oidc_rejected category="+expected in caplog.text
    for private in (SECRET,str(ADMIN),"test-private-value-do-not-log","code=single"):
        assert private not in caplog.text
    assert c.get(PREFIX+"/me").status_code==401

@pytest.mark.parametrize("value",[
    None,True,False,0,-1,2**63,1.0,{},"","0","00","0123",
    "+123","-123","1.0","1e1"," 123","123 ","１２３","١٢٣",
    "9223372036854775808","99999999999999999999",
])
def test_staging_identity_requires_canonical_positive_decimal(ctx,value):
    c,p=ctx
    p.overrides["id"]=value
    login(ctx,status=401)
    assert c.get(PREFIX+"/me").status_code==401

def test_staging_signed_canonical_decimal_id_same_allowlisted_account(ctx,cfg):
    c,p=ctx
    login(ctx)
    old=me(c)["id"]
    p.overrides["id"]=str(ADMIN)
    login(ctx)
    assert me(c)["id"]==old
    with connect(cfg.db_path) as db:
        assert db.execute("SELECT count(*) FROM users WHERE telegram_id=?",(ADMIN,)).fetchone()[0]==1

def test_staging_signed_decimal_id_does_not_bypass_allowlist(ctx):
    c,p=ctx
    p.overrides["id"]=str(OTHER)
    login(ctx,status=403)
    assert c.get(PREFIX+"/me").status_code==401

def test_staging_decimal_id_does_not_relax_nonce(ctx,caplog):
    import logging
    c,p=ctx
    cb=p.callback(c.get(PREFIX+"/login").headers["location"],1,AUTH)
    p.claims["id"]=str(ADMIN)
    p.claims.pop("nonce")
    with caplog.at_level(logging.WARNING,logger="uvicorn.error"):
        result=c.get(cb)
    assert result.status_code==401
    assert "telegram_oidc_rejected category=jwt_nonce_missing" in caplog.text
    assert c.get(PREFIX+"/me").status_code==401
