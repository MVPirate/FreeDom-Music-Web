import json
import os
import time
import secrets
import re
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict, StrictInt
from typing import Annotated, Literal
from web_stage import ROOT
from web_stage.login import Telegram, TelegramLoginRejected, digest, random, PREFIX
from web_stage.store import connect, prepare
from web_stage.pwa_release import FRONTEND_HEADER, frontend_assets_header, ios_standard_install_html
from web_stage.legal_acceptance import public_config as legal_public_config
from backend.web_rights import Access, rights

class Device(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sid: str

class PlaybackDiagnostic(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True,allow_inf_nan=False)
    prepare_ms: float|None=Field(default=None,ge=0,le=120000)
    playing_ms: float|None=Field(default=None,ge=0,le=120000)
    error: Literal["prepare","stream","decode","network","unknown"]|None=None

class Consent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consent: bool

Gain = Annotated[StrictInt, Field(ge=-12,le=12)]

class Equalizer(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    enabled: bool
    gains: list[Gain] = Field(min_length=5,max_length=5)
    presets: dict[Annotated[str,Field(min_length=1,max_length=32)],Annotated[list[Gain],Field(min_length=5,max_length=5)]] = Field(max_length=12)

def check(condition, status=403):
    if not condition:
        raise HTTPException(status,"access_denied")

def account(db, tid, staging=None):
    row = db.execute("""SELECT u.*, a.blocked,a.admin,a.tester,a.consent,a.eq,
        b.admitted_at FROM users u JOIN web_access a ON a.uid=u.id
        LEFT JOIN beta_admission b ON b.telegram_id=u.telegram_id
        WHERE u.telegram_id=?""",(tid,)).fetchone()
    check(row and row["admitted_at"] is not None and not row["blocked"])
    if staging is not None:
        check(tid in staging.allowed_ids)
        result=dict(row)
        result["admin"]=tid in staging.admin_ids
        result["tester"]=False
        return result
    # This isolated service has no live channel membership oracle. Fail closed.
    check(not os.getenv("BOT_REQUIRED_CHANNEL", "").strip())
    check(os.getenv("BETA_ADMIN_ONLY")!="1" or row["admin"])
    return dict(row)

def policy(u,mode="preview",import_enabled=frozenset()):
    enabled={"equalizer","playlists","favorites","online_playback","search","catalog","artists","albums","history","lyrics","themes","wave_v1"}
    if mode == "preview": enabled.update({"import_yandex","import_vk"})
    if mode=="staging": enabled.update(import_enabled)
    offline_features=frozenset({"offline_playback","download_track"}) if mode in ("local","staging") else frozenset()
    enabled.update(offline_features)
    return Access(True,platform=Access.platform|offline_features,admin=bool(u["admin"]), tester=bool(u["tester"]), consent=bool(u["consent"]), enabled=frozenset(enabled))

def create(path, telegram, bot_token="", *, mode="preview", external=None,connect_enabled=False,wave_v2_preview=False,metadata_search=None):
    if mode not in {"preview","local","external"}: raise ValueError("unsupported isolated mode")
    from web_stage import STAGE
    if Path(path).resolve().parent != STAGE.resolve(): raise ValueError("only private isolated databases are supported")
    with connect(path) as db:
        if db.execute("SELECT version FROM web_synthetic").fetchone()[0] != 1: raise ValueError("not an isolated synthetic stage database")
    return _compose(Path(path),telegram,bot_token,mode=mode,external=external,connect_enabled=connect_enabled,wave_v2_preview=wave_v2_preview,metadata_search=metadata_search)

def _compose(path,telegram,bot_token="",*,mode,external=None,staging=None,import_adapter=None,staging_music=None,connect_enabled=False,wave_v2_preview=False,metadata_search=None):
    if mode=="staging":
        from web_stage.staging import StagingConfig
        if not isinstance(staging,StagingConfig) or staging.verify_files()!=path or type(telegram) is not Telegram or telegram!=staging.telegram or bot_token:
            raise ValueError("verified staging config required")
    elif staging is not None:
        raise ValueError("staging config not valid for local mode")
    origin = telegram.origin
    if type(connect_enabled) is not bool or type(wave_v2_preview) is not bool:
        raise ValueError("explicit feature flags required")
    if staging is not None:
        if wave_v2_preview or connect_enabled!=staging.connect_enabled:
            raise ValueError("staging feature boundary mismatch")
    elif (connect_enabled or wave_v2_preview) and (mode!="preview" or origin not in
            ("http://127.0.0.1:8783","http://127.0.0.1:8785","http://127.0.0.1:8786")):
        raise ValueError("experimental features require explicit isolated loopback preview")
    secure = origin.startswith("https://")
    if not secure and (mode=="staging" or origin not in ("http://127.0.0.1:8783","http://127.0.0.1:8785","http://127.0.0.1:8786")):
        raise ValueError("HTTPS required")
    cookie = "__Host-fm" if secure else "fm_local"
    opts = dict(secure=secure,httponly=True,samesite="lax",path="/")
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    counters=Counter()
    bot_mode=staging is not None and staging.auth_mode=="bot"
    if bot_mode:
        from web_stage import bot_login
    import_rights=frozenset("import_"+provider for provider,_ in getattr(import_adapter,"playlists",{}))
    process=None
    if staging is not None:
        import psutil
        process=psutil.Process()
        process.cpu_percent(None)
    def admit(db,tid,name=""):
        if staging is not None:
            check(tid in staging.allowed_ids)
            db.execute("INSERT OR IGNORE INTO users(telegram_id,username) VALUES(?,?)",(tid,name or None))
            if name:
                db.execute("UPDATE users SET username=? WHERE telegram_id=?",(name,tid))
            uid=db.execute("SELECT id FROM users WHERE telegram_id=?",(tid,)).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO web_access(uid) VALUES(?)",(uid,))
            now=int(time.time())
            db.execute("INSERT OR IGNORE INTO beta_admission(telegram_id,requested_at,admitted_at) VALUES(?,?,?)",(tid,now,now))
        return account(db,tid,staging)

    def issue_session(db,request,tid,picture="",name=""):
        now,ttl,raw=int(time.time()),7*86400,random()
        user=admit(db,tid,name)
        db.execute("DELETE FROM web_sessions WHERE expires<=? OR hash=?",
                   (now,digest(request.cookies.get(cookie,""))))
        db.execute("INSERT INTO web_sessions VALUES(?,?,?,?,?,?)",
                   (digest(raw),random(),user["id"],now+ttl,now,picture))
        return raw,ttl

    if staging is not None:
        from fastapi.exceptions import RequestValidationError
        @app.exception_handler(RequestValidationError)
        async def invalid_request(request,exc):
            return JSONResponse({"detail":"invalid_request"},422)
        @app.get("/healthz")
        def health():
            try:
                # Read only; never expose storage path, version of dependencies or personal data.
                with connect(path) as db:
                    ok=db.execute("SELECT version FROM web_staging").fetchall()[0][0]==1
                return JSONResponse({"ready":bool(ok)},200 if ok else 503)
            except (sqlite3.Error,IndexError):
                return JSONResponse({"ready":False},503)
    @app.middleware("http")
    async def guard(request, call_next):
        h = request.headers
        if bot_mode and request.url.path.rstrip("/") in (PREFIX+"/login",PREFIX+"/callback"):
            return JSONResponse({"detail":"not_found"},404,headers={"Cache-Control":"private, no-store","Referrer-Policy":"no-referrer"})
        webhook_route=bot_mode and request.url.path==bot_login.WEBHOOK
        webhook_ok=webhook_route and bot_login.valid_webhook(request,staging.webhook_secret)
        if (h.get("host") != urlsplit(origin).netloc or len(h.getlist("host")) != 1 or len(h.getlist("origin"))>1 or
            h.get("origin",origin)!=origin or
            (webhook_route and not webhook_ok) or
            (request.method not in ("GET","HEAD") and h.get("origin")!=origin and not webhook_ok) or
            len(h.getlist("authorization"))>1 or len(h.getlist("x-csrf"))>1 or
            (staging is not None and h.get("authorization") is not None) or "tgWebAppData" in request.query_params):
            counters["guard.errors"]+=1
            return JSONResponse({"detail":"origin_or_identity"},403,headers={"Cache-Control":"private, no-store","Referrer-Policy":"no-referrer","X-Content-Type-Options":"nosniff"})
        started=time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            if staging is None:
                raise
            # Unexpected internal exception must not expose query strings,
            # paths, authorization data or provider payloads to clients/logs.
            counters["internal.errors"]+=1
            response = JSONResponse({"detail":"service_unavailable"},503)
        # Only bounded aggregate measurements; never log URLs, tokens or identities.
        route=request.url.path
        category=("auth" if route.startswith(PREFIX) else
            "search" if route in ("/api/web/music/search","/api/web/music/search/metadata") else
            "prepare" if route.startswith("/api/web/music/") and ("/prepare/" in route or route.endswith("/prepare")) else
            "stream" if route.startswith("/api/web/music/") and ("/stream/" in route or route.endswith("/stream")) else "other")
        counters[category+".count"]+=1
        counters[category+".ms"]+=int((time.monotonic()-started)*1000)
        if response.status_code>=400:
            counters[category+".errors"]+=1
        response.headers.update({"Cache-Control":"private, no-store","Referrer-Policy":"no-referrer",
            "X-Content-Type-Options":"nosniff","X-Frame-Options":"DENY",
            "Content-Security-Policy":"default-src 'self'; media-src 'self' blob:; frame-src https://w.soundcloud.com/player/; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://t.me https://*.telegram-cdn.org https://cdn4.telesco.pe; frame-ancestors 'none'; base-uri 'none'"})
        if staging is not None:
            response.headers["Strict-Transport-Security"]="max-age=31536000"
            response.headers["Permissions-Policy"]="camera=(), microphone=(), geolocation=()"
            if response.status_code==200 and request.method in ("GET","HEAD") and re.fullmatch(r"/assets/[^/]+-[A-Za-z0-9_-]{8,}\.(?:js|css|woff2)",request.url.path):
                response.headers["Cache-Control"]="public, max-age=31536000, immutable"
        return response

    def identity(request,db,session_only=False):
        auth = request.headers.get("authorization")
        raw = request.cookies.get(cookie)
        if auth is not None:
            check(not session_only and not raw and bot_token and auth.startswith("TWA "),401)
            try:
                data = safe_parse_webapp_init_data(token=bot_token,init_data=auth[4:])
                check(data.user and 0<=time.time()-data.auth_date.timestamp()<3600,401)
                return account(db,data.user.id,staging),None
            except (ValueError,TypeError,AttributeError):
                raise HTTPException(401,"invalid_init") from None
        check(raw,401)
        session = db.execute("""SELECT s.*,u.telegram_id FROM web_sessions s
            JOIN users u ON u.id=s.uid WHERE hash=? AND expires>?""",(digest(raw),time.time())).fetchone()
        check(session,401)
        if request.method not in ("GET","HEAD"):
            csrf=request.headers.get("x-csrf","")
            check(csrf.isascii() and secrets.compare_digest(csrf,digest("csrf:"+raw)))
        return account(db,session["telegram_id"],staging),session

    @app.get(PREFIX+"/ready")
    def ready():
        return {"configured":bool(bot_mode or (telegram.client and telegram.secret)),
                "mode":"bot" if bot_mode else "oidc"}

    @app.get(PREFIX+"/legal")
    def legal_configuration():
        return legal_public_config(staging)

    @app.get(PREFIX+"/login")
    def login(request:Request):
        check(not request.headers.get("authorization"))
        state, browser, verifier, nonce = [random() for _ in range(4)]
        response = RedirectResponse(telegram.authorize(state,nonce,verifier),303)
        with connect(path) as db:
            db.execute("DELETE FROM web_login WHERE expiry<=?",(time.time(),))
            db.execute("DELETE FROM web_sessions WHERE expires<=?",(time.time(),))
            if staging is not None:
                # Prevent unauthenticated growth; active older flows expire in five minutes.
                db.execute("DELETE FROM web_login WHERE browser=?",(digest(request.cookies.get(cookie+"_flow","")),))
                check(db.execute("SELECT count(*) FROM web_login").fetchone()[0]<1000,429)
            db.execute("INSERT INTO web_login VALUES(?,?,?,?,?)",
                       (digest(state),digest(browser),nonce,verifier,int(time.time())+300))
        response.set_cookie(cookie+"_flow",browser,max_age=300,**opts)
        return response

    @app.get(PREFIX+"/callback")
    def callback(request:Request,state:str,code:str):
        check(not request.headers.get("authorization") and code and state,401)
        check(len(code)<=4096 and len(state)<=128 and
              len(request.query_params.getlist("state"))==1 and len(request.query_params.getlist("code"))==1,401)
        with connect(path) as db:
            flow = db.execute("""DELETE FROM web_login WHERE state=? AND browser=? AND expiry>?
              RETURNING *""",(digest(state),digest(request.cookies.get(cookie+"_flow","")),time.time())).fetchone()
        check(flow,401)
        if staging is not None:
            try:
                tid,picture,name = telegram.exchange(code,flow,profile=True)
            except TelegramLoginRejected as exc:
                counters["auth.oidc_rejected."+exc.reason]+=1
                # Fixed, bounded category only. No raw exceptions or payloads.
                import logging
                logging.getLogger("uvicorn.error").warning("telegram_oidc_rejected category=%s",exc.reason)
                raise
        else:
            tid,picture = telegram.exchange(code,flow)
            name=""
        with connect(path) as db:
            raw,ttl=issue_session(db,request,tid,picture,name)
        response = RedirectResponse("/",303)
        response.delete_cookie(cookie+"_flow",**opts)
        response.set_cookie(cookie,raw,max_age=ttl,**opts)
        return response

    if bot_mode:
        bot_login.install(app,path,staging,cookie,opts,issue_session,counters)

    @app.get(PREFIX+"/me")
    def me(request:Request):
        with connect(path) as db:
            u,s = identity(request,db)
            return dict(id=u["id"],name=u["username"] or "Слушатель",status="admitted",
                        avatar=s["photo"] if s else "",csrf=digest("csrf:"+request.cookies[cookie]) if s else None,
                        rights=rights(u,policy(u,mode,import_rights)))

    @app.get(PREFIX+"/sessions")
    def sessions(request:Request):
        with connect(path) as db:
            u,s = identity(request,db,True)
            return [dict(row,current=row["sid"]==s["sid"]) for row in db.execute(
                "SELECT sid,created,expires FROM web_sessions WHERE uid=? AND expires>?",(u["id"],time.time()))]

    @app.post(PREFIX+"/sessions/revoke")
    def revoke(request:Request,body:Device):
        with connect(path) as db:
            u,_ = identity(request,db,True)
            check(db.execute("DELETE FROM web_sessions WHERE uid=? AND sid=?",(u["id"],body.sid)).rowcount,404)
        return {"ok":True}

    @app.post(PREFIX+"/logout")
    def logout(request:Request):
        with connect(path) as db:
            _,s = identity(request,db,True)
            db.execute("DELETE FROM web_sessions WHERE hash=?",(s["hash"],))
            if bot_mode:
                db.execute("DELETE FROM web_bot_login WHERE browser=?",
                           (digest(request.cookies.get(cookie+"_bot","")),))
        response = JSONResponse({"ok":True})
        if bot_mode:
            response.delete_cookie(cookie+"_bot",**opts)
        response.delete_cookie(cookie,**opts)
        return response

    @app.get("/api/web/version")
    def release_version():
        headers = {FRONTEND_HEADER: frontend_identity} if frontend_identity else {}
        return JSONResponse({"build_sha":staging.build_sha if staging is not None else "local-preview","mode":mode},headers=headers)

    @app.post("/api/web/diagnostics/playback")
    def playback_diagnostic(request:Request,body:PlaybackDiagnostic):
        with connect(path) as db:
            identity(request,db,True)
        check(body.prepare_ms is not None or body.playing_ms is not None or body.error is not None,422)
        if body.prepare_ms is not None:
            counters["playback.client.prepare_count"]+=1
            counters["playback.client.prepare_ms"]+=body.prepare_ms
        if body.playing_ms is not None:
            counters["playback.client.start_count"]+=1
            counters["playback.client.start_ms"]+=body.playing_ms
        if body.error is not None:
            counters["playback.client.errors"]+=1
        return {"ok":True}

    @app.get("/api/web/entitlements")
    def features(request:Request):
        with connect(path) as db:
            u,_ = identity(request,db)
            return rights(u,policy(u,mode,import_rights))

    @app.get("/api/web/library")
    def library(request:Request):
        with connect(path) as db:
            u,_ = identity(request,db)
            return dict(likes=[dict(x) for x in db.execute("""SELECT t.id,t.artist,t.title FROM tracks t
                JOIN likes l ON l.track_id=t.id WHERE l.user_id=? AND t.status='approved'""",(u["id"],))],
                playlists=[dict(x) for x in db.execute("SELECT id,title FROM user_playlists WHERE user_id=?",(u["id"],))])

    @app.put("/api/web/consent")
    def consent(request:Request,body:Consent):
        with connect(path) as db:
            u,_ = identity(request,db)
            db.execute("UPDATE web_access SET consent=? WHERE uid=?",(body.consent,u["id"]))
        return {"ok":True}

    @app.get("/api/web/equalizer")
    def read_equalizer(request:Request):
        return equalizer(request)

    @app.put("/api/web/equalizer")
    def equalizer(request:Request,body:Equalizer|None=None):
        with connect(path) as db:
            if request.method=="PUT":
                db.execute("BEGIN IMMEDIATE")
            u,_ = identity(request,db)
            check(rights(u,policy(u,mode,import_rights))["available"]["equalizer"])
            if request.method=="PUT":
                check(body,422)
                db.execute("UPDATE web_access SET eq=? WHERE uid=?",(body.model_dump_json(),u["id"]))
                return body
            return json.loads(u["eq"]) if u["eq"] else dict(enabled=False,gains=[0]*5,presets={})

    from web_stage.music import install
    from web_stage.library_data import install as install_library
    from web_stage.imports_web import install as install_imports
    from web_stage.wave_v2_contract import closed_status
    if staging is None:
        install(app,path,identity,check,mode=mode,external=external,metadata_search=metadata_search)
        install_library(app,path,identity,check)
        install_imports(app,path,identity,check,mode=mode)
    else:
        install(app,path,identity,check,mode=mode,external=external,staging_music=staging_music,metadata_search=metadata_search)
        install_library(app,path,identity,check,mode=mode)
        install_imports(app,path,identity,check,mode=mode,import_source=import_adapter)

    from web_stage.connect_preview import install as install_connect
    install_connect(app,path,identity,check,mode=mode,enabled=connect_enabled)
    if wave_v2_preview:
        from web_stage.wave_v2_local import install as install_local_v2
        install_local_v2(app,path,identity,check,mode,origin,True)

    @app.get("/api/web/admin/health")
    @app.get("/api/web/admin/status")
    def staging_status(request:Request):
        with connect(path) as db:
            u,_=identity(request,db,True)
            check(u["admin"])
            active=db.execute("SELECT count(*) FROM web_sessions WHERE expires>?",(time.time(),)).fetchone()[0]
            counts={"active_sessions":active}
            # Fixed queries and whitelisted aggregate fields, never row details.
            for name,query in {
                "users":"SELECT count(*) FROM users JOIN web_access a ON a.uid=users.id",
                "tracks":"SELECT count(*) FROM tracks WHERE status='approved'",
                "albums":"SELECT count(*) FROM artist_catalog_albums",
                "artists":"SELECT count(*) FROM (SELECT DISTINCT artist FROM tracks WHERE status='approved')",
                "playlists":"SELECT count(*) FROM user_playlists WHERE is_system=0",
            }.items():
                counts[name]=db.execute(query).fetchone()[0]
            imports={name:0 for name in ("preview","running","completed","cancelled","error","other")}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_import_jobs' AND type='table'").fetchone():
                for row in db.execute("SELECT status,count(*) n FROM web_import_jobs GROUP BY status"):
                    imports[row["status"] if row["status"] in imports else "other"]+=row["n"]
            lease_column=any(row[1]=="lease_until" for row in db.execute("PRAGMA table_info(web_import_jobs)"))
            if lease_column:
                imports["leased"]=db.execute("SELECT count(*) FROM web_import_jobs WHERE status='running' AND lease_until>?",(time.time(),)).fetchone()[0]
        import shutil,psutil
        p=process if process is not None else psutil.Process()
        def average(total,count):
            return round(counters[total]/counters[count],2) if counters[count] else None
        authorized=len(staging_music.available_ids()) if staging is not None and staging_music is not None else 0
        external_enabled=bool(mode in ("external","staging") and external is not None and getattr(external,"enabled",False)
                and (mode!="staging" or getattr(external,"proxy",None) is not None))
        return dict(ready=True,mode=mode,database=True,active_sessions=active,counts=counts,
            sources={"authorized_assets":authorized,"external_enabled":external_enabled,"synthetic":mode=="preview"},
            import_jobs=imports,wave={"v1":"enabled","v2":"local-test" if wave_v2_preview else "closed"},
            connect_enabled=connect_enabled,
            playback={"prepare_avg_ms":average("prepare.ms","prepare.count"),
                "client_prepare_avg_ms":average("playback.client.prepare_ms","playback.client.prepare_count"),
                "start_avg_ms":average("playback.client.start_ms","playback.client.start_count"),
                "start_samples":counters["playback.client.start_count"],
                "errors":counters["playback.client.errors"]+counters["prepare.errors"]+counters["stream.errors"]},
            metrics=dict(counters),build_sha=staging.build_sha if staging is not None else "local-preview",
            disk_available_bytes=shutil.disk_usage(path.parent).free,
            process_rss_bytes=p.memory_info().rss,process_cpu_percent=p.cpu_percent(None))

    @app.get("/api/web/music/wave-v2/status")
    def wave_v2_status(request:Request):
        with connect(path) as db:
            u,_=identity(request,db)
            base=closed_status(rights(u,policy(u,mode,import_rights)))
            if wave_v2_preview:
                from web_stage.wave_v2_local import preview_status
                return preview_status(path,u["id"],u,base)
            return base

    dist = staging.dist if staging is not None else ROOT/"web"/"dist"
    frontend_identity = frontend_assets_header(dist)
    app.mount("/assets",StaticFiles(directory=dist/"assets",check_dir=False))
    @app.get("/{page:path}")
    def index(page:str,request:Request):
        if page=="admin":
            with connect(path) as db:
                u,_=identity(request,db,True)
                check(u["admin"])
        check(page in ("","profile","premium","library","search","admin") or any(page.startswith(p) for p in ("artist/","album/","playlist/")),404)
        if page=="" and request.query_params.get("ios-layout")=="standard":
            try:
                return HTMLResponse(ios_standard_install_html(dist))
            except (OSError,ValueError):
                raise HTTPException(503,"ios_install_test_unavailable")
        return FileResponse(dist/"index.html")
    return app

if __name__ == "__main__":
    import uvicorn
    service = Telegram("http://127.0.0.1:8783",os.getenv("FM_LOCAL_CLIENT",""),os.getenv("FM_LOCAL_SECRET",""))
    uvicorn.run(create(prepare(),service,os.getenv("FM_LOCAL_MINI_TOKEN","")),host="127.0.0.1",port=8783,access_log=False,proxy_headers=False)
