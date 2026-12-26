"""Dedicated loopback-only synthetic UI preview. Never imported by production app."""
from pathlib import Path
import asyncio
import html
import json
import os
import secrets
import socket
import sys
import time
import threading
import urllib.parse
import urllib.request
import webbrowser

from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from web_stage import ROOT, STAGE
from web_stage.app import create
from web_stage.store import prepare
from web_tests.provider import Provider, ORIGIN, service, ISSUER
from web_stage.login import PREFIX

HOST = "127.0.0.1"
PORT = 8783
CONTROL = STAGE / "stage3-preview-control.json"
PROFILES = {"free": 1, "premium": 2}

def create_preview(path, token, shutdown, mode="preview", *, wave_v2_preview=False, connect_enabled=False, qa_admin=False):
    """Only for this developer launcher; app auth itself remains unmodified."""
    if mode not in {"preview", "local"}: raise ValueError("Invalid isolated preview mode")
    if (wave_v2_preview or connect_enabled or qa_admin) and mode!="preview":
        raise ValueError("Experimental profiles are synthetic preview only")
    profiles=dict(PROFILES)
    labels={"free":"Free","premium":"Premium"}
    flags={}
    if wave_v2_preview:
        profiles["wave-tester"]=8;labels["wave-tester"]="Wave V2 tester";flags["wave_v2_preview"]=True
    if connect_enabled:flags["connect_enabled"]=True
    if qa_admin:
        profiles["qa-admin"]=9;labels["qa-admin"]="QA admin (local only)"
    app = create(path, service, mode=mode, **flags)
    provider = Provider()
    pending = {}
    selected = {}
    lock = asyncio.Lock()

    @app.middleware("http")
    async def preview_gate(request, call_next):
        if request.client is None or request.client.host != HOST or request.headers.get("host") != f"{HOST}:{PORT}":
            return JSONResponse({"detail": "preview_loopback_only"}, 403)
        if request.url.path == "/__preview/stop":
            if request.method != "POST" or not secrets.compare_digest(request.headers.get("x-preview-control", ""), token):
                return JSONResponse({"detail": "not_authorized"},403)
            shutdown()
            return JSONResponse({"stopping": True})
        now = time.time()
        for state, attempt in list(pending.items()):
            if attempt[2] <= now:
                pending.pop(state, None)
        for state, attempt in list(selected.items()):
            if attempt[3] <= now:
                selected.pop(state, None)
        if request.url.path == "/__preview/choose":
            key = request.query_params.get("attempt", "")
            profile = request.query_params.get("profile", "")
            attempt = pending.get(key)
            if request.method != "GET" or profile not in profiles or not attempt or attempt[1] != request.cookies.get("fm_local_flow"):
                return JSONResponse({"detail":"preview_choice_invalid"},403)
            pending.pop(key)
            location, cookie, deadline = attempt
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["state"][0]
            selected[state] = (location, cookie, profiles[profile], deadline)
            callback = PREFIX + "/callback?" + urllib.parse.urlencode({"state":state,"code":"single"})
            return RedirectResponse(callback, 303, headers={"Cache-Control":"no-store", "Referrer-Policy":"no-referrer"})
        if request.url.path == PREFIX + "/callback":
            state = request.query_params.get("state","")
            attempt = selected.get(state)
            if not attempt or attempt[1] != request.cookies.get("fm_local_flow") or request.query_params.get("code") != "single":
                return JSONResponse({"detail":"preview_flow_invalid"},403)
            selected.pop(state)
            async with lock:
                provider.callback(attempt[0], attempt[2])
                with provider.mock():
                    return await call_next(request)
        reply = await call_next(request)
        location = reply.headers.get("location","")
        if location.startswith(ISSUER + "/auth?"):
            # Never redirect the browser to the real Telegram provider.
            cookie = ""
            # Extract the cookie from the login response's Set-Cookie header.
            from http.cookies import SimpleCookie
            cookies = SimpleCookie()
            cookies.load(reply.headers["set-cookie"])
            if "fm_local_flow" in cookies:
                cookie = cookies["fm_local_flow"].value
            if not cookie:
                return JSONResponse({"detail":"preview_flow_missing"}, 500)
            key = secrets.token_urlsafe(24)
            pending[key] = (location, cookie, now + 300)
            links = "".join(f'<a href="/__preview/choose?attempt={html.escape(key)}&amp;profile={p}">{name}</a>' for p,name in labels.items())
            page = HTMLResponse('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>FreeDom Music – Preview</title><style>body{background:#080c16;color:#f5f8ff;font:18px system-ui;display:grid;place-items:center;min-height:90vh;margin:0;text-align:center}a{display:inline-block;background:#196bff;color:white;padding:14px 36px;border-radius:28px;margin:9px;text-decoration:none}p{color:#adbbd2}</style><main><h1>Локальный предпросмотр</h1><p>Выберите исключительно синтетический профиль.</p>'+links+'<p>Telegram не подключается. Реальные данные недоступны.</p></main>',headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer","Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"})
            page.headers["set-cookie"] = reply.headers["set-cookie"]
            return page
        if location and not (location.startswith("/") and not location.startswith("//")):
            return JSONResponse({"detail":"preview_external_redirect_blocked"},403)
        return reply
    return app

def stop():
    try:
        # The random token authorizes only this preview process, not arbitrary local processes.
        if CONTROL.resolve() != CONTROL or not CONTROL.is_file():
            raise ValueError("No owned preview")
        data = json.loads(CONTROL.read_text(encoding="utf-8"))
        req = urllib.request.Request(ORIGIN+"/__preview/stop", data=b"", headers={"X-Preview-Control":data["token"]}, method="POST")
        class RejectRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs): return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RejectRedirect())
        with opener.open(req, timeout=3) as response:
            if not json.loads(response.read()).get("stopping"):
                raise ValueError("Unexpected response")
        print("Preview stop requested.")
        return 0
    except Exception:
        print("No matching preview process found; no process was stopped.")
        return 1

def main():
    if len(sys.argv)>1 and sys.argv[1]=="stop": return stop()
    mode = sys.argv[1] if len(sys.argv)>1 else "preview"
    if mode not in {"preview","local"}: print("Invalid isolated mode."); return 1
    wave_v2_preview = sys.argv[2:]==["--wave-v2-preview"]
    if sys.argv[2:] and (not wave_v2_preview or mode!="preview"):
        print("Experimental Wave V2 preview requires preview mode."); return 1
    import uvicorn
    if not (ROOT/"web"/"dist"/"index.html").is_file():
        print("Build web first."); return 1
    # Reserve the exact loopback port before creating a control token.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket,"SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        sock.bind((HOST, PORT))
        sock.listen(128)
    except OSError:
        sock.close()
        print("Port 8783 is occupied; no existing process was touched.")
        return 1
    token = secrets.token_urlsafe(32)
    try:
        if CONTROL.resolve() != CONTROL or (CONTROL.exists() and CONTROL.stat().st_nlink != 1):
            raise RuntimeError("Unsafe preview control path")
        path = prepare("localmedia" if mode == "local" else "preview")
        server = None
        def shutdown():
            if server is not None: server.should_exit = True
        app = create_preview(path, token, shutdown, mode, wave_v2_preview=wave_v2_preview)
        server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, log_level="warning", access_log=False, proxy_headers=False))
        CONTROL.write_text(json.dumps({"token":token, "pid":os.getpid()}), encoding="utf-8")
        def open_when_ready():
            for _ in range(150):
                if server.started:
                    webbrowser.open(ORIGIN+"/", new=2)
                    return
                if server.should_exit: return
                time.sleep(.1)
        if os.getenv("FM_PREVIEW_NO_BROWSER") != "1":
            threading.Thread(target=open_when_ready, daemon=True).start()
        print(("Local music library" if mode=="local" else "Synthetic demo")+" (synthetic accounts): "+ORIGIN+"/ (Ctrl+C to stop)"+(" [experimental Wave V2 ON]" if wave_v2_preview else ""))
        server.run(sockets=[sock])
        return 0
    finally:
        sock.close()
        try:
            if json.loads(CONTROL.read_text(encoding="utf-8")).get("token")==token:
                CONTROL.unlink()
        except (OSError,ValueError):
            pass

if __name__ == "__main__":
    raise SystemExit(main())
