"""Run against the compiled application, using a test-only intercepted OIDC issuer."""
from threading import Thread
import time
from contextlib import contextmanager
from playwright.sync_api import sync_playwright
import uvicorn
from web_stage import ROOT
from web_stage.store import prepare,connect
from web_stage.app import create
from web_tests.provider import Provider,ORIGIN,service,ISSUER

@contextmanager
def serve(app):
    server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=8783,log_level="error",access_log=False,proxy_headers=False))
    thread=Thread(target=server.run,daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started: break
            if not thread.is_alive():raise RuntimeError("Port conflict")
            time.sleep(.1)
        assert server.started
        yield
    finally:
        server.should_exit=True
        thread.join(10)

def run():
    path=prepare("browser")
    provider=Provider()
    with connect(path) as db:
        db.execute("UPDATE users SET is_premium=1 WHERE id=2")
        db.execute("UPDATE web_access SET eq=NULL WHERE uid=2")
    errors=[]
    from fastapi.responses import HTMLResponse
    from fastapi import Request
    app=create(path,service)
    @app.middleware("http")
    async def issuer(request:Request,call_next):
        reply=await call_next(request)
        location=reply.headers.get("location","")
        if location.startswith(ISSUER+"/auth?"):
            cb=provider.callback(location,uid)
            local=HTMLResponse('<a id="consent" href="'+cb+'">Confirm</a>')
            local.headers["set-cookie"]=reply.headers["set-cookie"]
            return local
        assert not location or location.startswith("/")
        return reply
    with serve(app),provider.mock(),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--autoplay-policy=no-user-gesture-required","--disable-sync","--no-first-run"])
        try:
            for uid in [1,2]:
                ctx=browser.new_context(reduced_motion="reduce",locale="ru-RU",service_workers="block")
                page=ctx.new_page()
                page.set_default_timeout(15000)
                page.on("pageerror",lambda exc:errors.append(str(exc)))
                def route(r):
                    url=r.request.url
                    if url.startswith(ORIGIN+"/"): return r.continue_()

                    errors.append("outside network")
                    r.abort()
                ctx.route("**/*",route)
                def shot(name):
                    for w,h in [(1920,1080),(1440,900),(1366,768),(768,1024),(390,844)]:
                        page.set_viewport_size({"width":w,"height":h})
                        page.wait_for_timeout(120)
                        assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth"),(name,w)
                        out=ROOT/"evidence"/f"{w}x{h}"
                        out.mkdir(parents=True,exist_ok=True)
                        page.screenshot(path=out/(name+".png"),animations="disabled")
                    print(name,"5 sizes OK",flush=True)
                page.goto(ORIGIN)
                page.get_by_text("Войти через Telegram").wait_for()
                if uid==1: shot("login")
                page.get_by_text("Войти через Telegram").click()
                page.locator("#consent").click()
                page.get_by_text("Избранное",exact=True).wait_for()
                page.reload()
                page.get_by_text("Горизонт" if uid==1 else "Линии света",exact=False).wait_for()
                if uid==1: shot("home")
                page.locator("audio").evaluate("el=>el.dataset.persistent='yes'")
                page.locator("aside a[href='/profile']").click()
                page.locator(".plan").get_by_text("Free" if uid==1 else "Premium",exact=True).wait_for()
                assert page.locator("audio").get_attribute("data-persistent")=="yes"
                shot("profile-free" if uid==1 else "profile-premium")
                page.get_by_label("Эквалайзер",exact=True).click()
                if uid==1:
                    page.get_by_text("FreeDom Premium",exact=True).wait_for()
                    shot("premium")
                else:
                    import io, wave
                    data=io.BytesIO()
                    with wave.open(data,"wb") as wav:
                        wav.setparams((1,2,8000,0,"NONE","not compressed"))
                        wav.writeframes(bytes(16000*45))
                    page.locator("input[type=file]").set_input_files(
                        {"name":"silent.wav","mimeType":"audio/wav","buffer":data.getvalue()})
                    for _ in range(50):
                        if page.locator("audio").evaluate("el=>el.currentTime > 0"):
                            break
                        page.wait_for_timeout(100)
                    else:
                        raise AssertionError("Silent local WAV did not advance")
                    page.locator(".panel input[type=checkbox]").check()
                    page.locator(".panel input[type=range]").first.press("ArrowRight")
                    page.get_by_placeholder("Название пресета").fill("Вечер")
                    page.get_by_text("Сохранить",exact=True).click()
                    page.get_by_text("Сохранено").wait_for()
                    with connect(path) as db:
                        db.execute("UPDATE users SET is_premium=0 WHERE id=2")
                    page.locator(".panel").wait_for(state="detached",timeout=25000)
                    page.locator(".plan").get_by_text("Free",exact=True).wait_for()
                    with connect(path) as db:
                        db.execute("UPDATE users SET is_premium=1 WHERE id=2")
                    page.locator(".plan").get_by_text("Premium",exact=True).wait_for(timeout=25000)
                    page.get_by_label("Эквалайзер",exact=True).click()
                    page.get_by_text("Вечер",exact=True).wait_for()
                    page.get_by_label("Закрыть",exact=True).click()
                page.locator("aside a[href='/profile']").click()
                page.get_by_text("Выйти",exact=True).click()
                page.get_by_text("Войти через Telegram").wait_for()
                ctx.close()
            assert not errors,errors
            print("2 browser flows passed; 25 screenshots; no page errors")
        finally:
            browser.close()

if __name__=="__main__":
    run()
