"""Versioned legal acknowledgment tests, exclusively disposable bot staging DB."""
from dataclasses import replace
import time

import pytest
from fastapi.testclient import TestClient

from web_stage import legal_acceptance
from web_stage.bot_login import BOT_PREFIX, BotClient
from web_stage.staging import create_staging
from web_stage.store import connect
from web_tests.test_stage4_bot_login import (
    cfg, ctx, ADMIN, MEMBER, ORIGIN, ORIGIN_HEADER,
    start, poll, message, callback, deliver, complete,
)

LEGAL = "/api/web/auth/legal"
ACK = {
    "terms_accepted": True, "privacy_read": True,
    "terms_revision": "approved-terms-r1",
    "privacy_revision": "approved-privacy-r1",
}


def enabled(cfg, **overrides):
    values = dict(legal_enabled=True, terms_revision=ACK["terms_revision"],
                  privacy_revision=ACK["privacy_revision"])
    values.update(overrides)
    return replace(cfg, **values)


def legal_tables(cfg):
    with connect(cfg.db_path) as db:
        return {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'web_legal_%'")}


def client(cfg):
    return TestClient(create_staging(cfg), base_url=ORIGIN, follow_redirects=False)


@pytest.fixture
def prepared(cfg, monkeypatch):
    outbound = []
    monkeypatch.setattr(BotClient, "call", lambda self, method, data: outbound.append((method, data)) or True)
    conf = enabled(cfg)
    legal_acceptance.migrate(conf)
    return conf, outbound


def begin(c, body=None):
    r = c.post(BOT_PREFIX+"/start", headers=ORIGIN_HEADER, json=ACK if body is None else body)
    assert r.status_code == 200, r.text
    return r.json()


def rows(cfg):
    """No personal values outside the throwaway synthetic fixture."""
    with connect(cfg.db_path) as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM web_legal_acceptances ORDER BY document,revision")]


def test_disabled_endpoint_has_no_mutation_and_old_flow_still_works(cfg, ctx):
    c, _ = ctx
    default = {"enabled": False, "terms_revision": None, "privacy_revision": None}
    assert legal_tables(cfg) == set()
    r = c.get(LEGAL)
    assert r.status_code == 200 and r.json() == default
    assert r.headers["cache-control"] == "private, no-store"
    assert c.post(BOT_PREFIX+"/start", headers=ORIGIN_HEADER, json=ACK).status_code == 409
    assert c.post(BOT_PREFIX+"/start", headers=ORIGIN_HEADER, json={"extra": True}).status_code == 422
    assert c.post(BOT_PREFIX+"/start", headers=ORIGIN_HEADER, json={}).status_code == 200
    complete(c)
    assert c.get("/api/web/auth/me").status_code == 200
    assert legal_tables(cfg) == set()


def test_explicit_migration_and_config_fail_closed(cfg):
    with pytest.raises(RuntimeError, match="approved revisions"):
        enabled(cfg, terms_revision="")
    with pytest.raises(RuntimeError, match="bot-only"):
        enabled(cfg, auth_mode="oidc", client_id="123456", client_secret="local-test-credential-only-987")
    with pytest.raises(RuntimeError, match="revision"):
        enabled(cfg, terms_revision="../bad")
    with pytest.raises(RuntimeError, match="activation configuration"):
        legal_acceptance.migrate(cfg)
    conf = enabled(cfg)
    with pytest.raises(RuntimeError, match="schema migration"):
        create_staging(conf)
    assert legal_tables(cfg) == set()
    legal_acceptance.migrate(conf)
    legal_acceptance.migrate(conf)
    assert legal_tables(cfg) == {"web_legal_pending", "web_legal_acceptances"}
    assert rows(conf) == []


@pytest.mark.parametrize("body,status",[
    (None,428),
    ({},428),
    ({**ACK,"terms_accepted":False},428),
    ({**ACK,"privacy_read":False},428),
    ({**ACK,"terms_revision":"old"},428),
    ({**ACK,"privacy_revision":"old"},428),
    ({**ACK,"terms_accepted":"true"},422),
    ({**ACK,"privacy_read":1},422),
    ({**ACK,"consent":True},422),
    ({k:v for k,v in ACK.items() if k!="privacy_read"},422),
])
def test_both_separate_current_affirmations_required(prepared, body, status):
    conf, outbound = prepared
    with client(conf) as c:
        config=c.get(LEGAL)
        assert config.json()=={"enabled":True, "terms_revision":ACK["terms_revision"],
                             "privacy_revision":ACK["privacy_revision"]}
        assert config.headers["cache-control"]=="private, no-store"
        r=c.post(BOT_PREFIX+"/start",headers=ORIGIN_HEADER,json=body)
        assert r.status_code==status
        if status==428: assert r.json()["detail"]=="legal_acceptance_required"
        assert not outbound and rows(conf)==[]
        with connect(conf.db_path) as db:
            assert db.execute("SELECT count(*) FROM web_legal_pending").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM web_bot_login").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM users").fetchone()[0]==0


@pytest.mark.parametrize("consume",["poll","resume"])
def test_acceptances_only_after_bound_confirmed_browser_consumes(prepared,consume):
    conf, outbound=prepared
    with client(conf) as c, client(conf) as other:
        flow=begin(c)
        challenge=flow["challenge"]
        assert rows(conf)==[] and poll(c,challenge).json()=={"status":"pending"}
        assert poll(other,challenge).status_code==410
        assert other.post(BOT_PREFIX+"/resume",headers=ORIGIN_HEADER).status_code==410
        deliver(c,message(challenge,ADMIN))
        deliver(c,callback(challenge,MEMBER))  # wrong account cannot steal the pending evidence
        assert poll(c,challenge).json()=={"status":"pending"} and rows(conf)==[]
        deliver(c,callback(challenge,ADMIN))
        assert rows(conf)==[]  # bot confirmation alone is not session consumption
        assert poll(other,challenge).status_code==410
        result=(poll(c,challenge) if consume=="poll"
                else c.post(BOT_PREFIX+"/resume",headers=ORIGIN_HEADER))
        assert result.status_code==200 and result.json()=={"status":"approved"}
        assert c.get("/api/web/auth/me").status_code==200
        records=rows(conf)
        assert {r["document"]:r["revision"] for r in records}=={
            "terms_accepted":ACK["terms_revision"],"privacy_read":ACK["privacy_revision"]}
        assert all(r["telegram_id"]==ADMIN and 0<r["acknowledged_at"]<=r["bound_at"]<=time.time()
                   for r in records)
        # No raw challenge/browser token in durable evidence.
        assert all(r["challenge"]!=challenge and len(r["challenge"])==64 for r in records)
        with connect(conf.db_path) as db:
            assert db.execute("SELECT count(*) FROM web_legal_pending").fetchone()[0]==0
            consent=db.execute("SELECT consent FROM web_access WHERE uid=?", (records[0]["uid"],)).fetchone()[0]
            assert not consent
        # Same revision requires affirmative boxes again, not a bypass, but
        # preserves first acknowledgment timestamps.
        assert c.post(BOT_PREFIX+"/start",headers=ORIGIN_HEADER).status_code==428
        next_flow=begin(c)
        deliver(c,message(next_flow["challenge"],ADMIN))
        deliver(c,callback(next_flow["challenge"],ADMIN))
        assert poll(c,next_flow["challenge"]).status_code==200
        assert rows(conf)==records


def test_pre_activation_challenges_cannot_resume_and_existing_session_kept(cfg,monkeypatch):
    monkeypatch.setattr(BotClient,"call",lambda *a:True)
    with client(cfg) as old, client(cfg) as pending_old:
        complete(old)
        existing=old.cookies.get("__Host-fm")
        _,flow=start(pending_old)
        deliver(pending_old,message(flow["challenge"],MEMBER))
        deliver(pending_old,callback(flow["challenge"],MEMBER))
        prior_bot=pending_old.cookies.get("__Host-fm_bot")
    conf=enabled(cfg)
    legal_acceptance.migrate(conf)
    with client(conf) as c, client(conf) as signed_in:
        c.cookies.set("__Host-fm_bot",prior_bot)
        signed_in.cookies.set("__Host-fm",existing)
        assert signed_in.get("/api/web/auth/me").status_code==200
        assert c.post(BOT_PREFIX+"/resume",headers=ORIGIN_HEADER).status_code==428
        assert poll(c,flow["challenge"]).status_code==428
        assert c.get("/api/web/auth/me").status_code==401 and rows(conf)==[]
        assert c.get("/api/web/auth/login").status_code==404
        assert c.get("/api/web/auth/callback?state=x&code=y").status_code==404
        replacement=begin(c)
        deliver(c,message(replacement["challenge"],MEMBER))
        deliver(c,callback(replacement["challenge"],MEMBER))
        assert poll(c,replacement["challenge"]).status_code==200
        assert len(rows(conf))==2 and all(r["telegram_id"]==MEMBER for r in rows(conf))


def test_revision_change_rejects_pending_and_records_only_new_revision(prepared):
    conf,_=prepared
    with client(conf) as first, client(conf) as stale:
        flow=begin(first)
        deliver(first,message(flow["challenge"],ADMIN))
        deliver(first,callback(flow["challenge"],ADMIN))
        assert poll(first,flow["challenge"]).status_code==200
        previous=rows(conf)
        f2=begin(stale)
        deliver(stale,message(f2["challenge"],ADMIN))
        deliver(stale,callback(f2["challenge"],ADMIN))
        raw=stale.cookies.get("__Host-fm_bot")
    updated=replace(conf,privacy_revision="approved-privacy-r2")
    with client(updated) as c:
        c.cookies.set("__Host-fm_bot",raw)
        assert poll(c,f2["challenge"]).status_code==428
        assert c.post(BOT_PREFIX+"/resume",headers=ORIGIN_HEADER).status_code==428
        new=begin(c,{**ACK,"privacy_revision":"approved-privacy-r2"})
        deliver(c,message(new["challenge"],ADMIN))
        deliver(c,callback(new["challenge"],ADMIN))
        assert poll(c,new["challenge"]).status_code==200
        all_rows=rows(updated)
        assert len(all_rows)==3
        assert all(r in all_rows for r in previous)
        assert {r["revision"] for r in all_rows if r["document"]=="privacy_read"}=={
            "approved-privacy-r1","approved-privacy-r2"}


def test_expired_pending_never_creates_acceptance(prepared):
    conf,_=prepared
    with client(conf) as c:
        flow=begin(c)
        deliver(c,message(flow["challenge"],ADMIN))
        deliver(c,callback(flow["challenge"],ADMIN))
        with connect(conf.db_path) as db:
            db.execute("UPDATE web_bot_login SET expires=0")
            db.execute("UPDATE web_legal_pending SET expires=0")
        assert poll(c,flow["challenge"]).status_code==410
        assert c.post(BOT_PREFIX+"/resume",headers=ORIGIN_HEADER).status_code==410
        assert rows(conf)==[]
        begin(c)
        with connect(conf.db_path) as db:
            assert db.execute("SELECT count(*) FROM web_legal_pending").fetchone()[0]==1


def test_additive_migration_preserves_exact_existing_tables_sessions_and_challenges(cfg,ctx):
    c,_=ctx
    complete(c)
    start(c)  # a preexisting live browser challenge and an authenticated session
    snapshot_at=time.time()
    old_tables=("users","web_sessions","web_access","likes","tracks","web_plays",
                "web_bot_login","beta_admission")
    def snapshot():
        with connect(cfg.db_path) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
            schema={(r[0],r[1]):r[2] for r in db.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger')")}
            data={table:[tuple(row) for row in db.execute("SELECT * FROM "+table+" ORDER BY rowid")]
                  for table in old_tables}
            active=db.execute("SELECT count(*) FROM web_sessions WHERE expires>?",(snapshot_at,)).fetchone()[0]
            return schema,data,active,db.execute("PRAGMA user_version").fetchone()[0]
    before=snapshot()
    assert before[2]==1
    conf=enabled(cfg)
    legal_acceptance.migrate(conf)
    after=snapshot()
    assert {k:after[0][k] for k in before[0]}==before[0]
    assert after[1:]==before[1:]
    with connect(conf.db_path) as db:
        assert db.execute("SELECT count(*) FROM web_legal_pending").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM web_legal_acceptances").fetchone()[0]==0
    assert c.get("/api/web/auth/me").status_code==200


def test_cli_module_migration_uses_canonical_config(cfg):
    import os, sys, subprocess
    env={k:v for k,v in os.environ.items() if not k.startswith("FM_STAGING_")}
    env.update(FM_STAGING_ORIGIN=cfg.origin, FM_STAGING_AUTH_MODE="bot", FM_STAGING_BOT_USERNAME=cfg.bot_username,
               FM_STAGING_BOT_TOKEN=cfg.bot_token,FM_STAGING_WEBHOOK_SECRET=cfg.webhook_secret,
               FM_STAGING_ALLOWED_IDS=",".join(str(x) for x in cfg.allowed_ids),FM_STAGING_ADMIN_IDS=",".join(str(x) for x in cfg.admin_ids),
               FM_STAGING_DATA_DIR=str(cfg.data_dir),FM_STAGING_DB=str(cfg.db_path),FM_STAGING_BUILD_SHA="a"*40,
               FM_STAGING_LEGAL_ENABLED="1",FM_STAGING_TERMS_REVISION=ACK["terms_revision"],FM_STAGING_PRIVACY_REVISION=ACK["privacy_revision"])
    result=subprocess.run([sys.executable,"-m","web_stage.staging","init-legal-acceptance"],env=env,capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stderr
    assert legal_tables(cfg)=={"web_legal_pending","web_legal_acceptances"}
