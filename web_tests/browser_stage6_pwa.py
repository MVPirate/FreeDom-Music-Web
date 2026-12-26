"""Stage 6 PWA browser regression on fresh isolated Chromium + emulated iOS standalone.
No real owner account, network provider, private assets, device or Safari claims."""
import json,re,time,uuid,os
from pathlib import Path
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
from web_tests.browser_ios_native import IPHONE

OUT=ROOT/"evidence-stage6"/"pwa"
PORT=int(os.environ.get("FM_STAGE6_PWA_PORT","8785"))
ORIGIN=f"http://127.0.0.1:{PORT}"
ARGS=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"]
VERSION="**/api/web/version"
READY="**/api/web/auth/ready"

def events(page,*names):
    page.evaluate("names=>names.forEach(n=>window.dispatchEvent(new Event(n)))",list(names))

def wait_count(page,counts,minimum,timeout=10):
    deadline=time.monotonic()+timeout
    while counts["count"]<minimum and time.monotonic()<deadline:
        page.wait_for_timeout(100)
    assert counts["count"]>=minimum,(counts["count"],minimum)

def app_audio(page):
    return page.locator("audio").evaluate("a=>({paused:a.paused,src:a.currentSrc,time:a.currentTime,identity:a.dataset.qaIdentity})")

def select(page):
    nav=page.get_by_role("navigation",name="Основная навигация")
    nav.get_by_role("link",name="Поиск",exact=True).click()
    search=page.get_by_role("searchbox",name="Поиск музыки")
    search.fill("Black FlaG3")
    button=page.get_by_role("button",name=re.compile(r"^Слушать Black FlaG3(?:$| —)")).first
    expect(button).to_be_visible(timeout=12000)
    button.click()
    page.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.readyState>=2&&a.currentTime>.05}",timeout=12000)

def main():
    assert PORT in (8783,8785,8786)
    stage.PORT=PORT;stage.ORIGIN=ORIGIN;stage.OUT=OUT;stage.configure()
    qa.OUT=OUT;OUT.mkdir(parents=True,exist_ok=True)
    isolated=(ROOT/".stage"/("stage6-pwa-"+uuid.uuid4().hex)).resolve()
    isolated.mkdir(exist_ok=False)
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf")
    app=preview.create_preview(path,"unexposed-stage6-pwa",lambda:None)
    results=[];errors=[]
    def check(label,fn):
        started=time.monotonic()
        try:
            detail=fn()
            results.append({"case":label,"status":"pass","ms":round((time.monotonic()-started)*1000),"detail":detail})
            print("PASS",label,flush=True)
        except Exception as exc:
            results.append({"case":label,"status":"fail","ms":round((time.monotonic()-started)*1000),"detail":str(exc)[:700]})
            print("FAIL",label,str(exc)[:300],flush=True)
            raise
        finally:
            (OUT/"pwa-results.json").write_text(json.dumps({"scope":"fresh Chromium loopback iOS UA + standalone emulation; not physical iPhone","cases":results,"page_errors":errors},ensure_ascii=False,indent=2),encoding="utf-8")
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=ARGS)
            ctx=browser.new_context(viewport={"width":390,"height":844},locale="ru-RU",user_agent=IPHONE,
                                    is_mobile=True,has_touch=True,device_scale_factor=1,service_workers="allow",
                                    reduced_motion="reduce")
            ctx.add_init_script("Object.defineProperty(navigator,'standalone',{value:true,configurable:true})")
            def gate(route):
                if route.request.url.startswith((ORIGIN+"/","data:","blob:")):route.continue_()
                else:route.abort()
            ctx.route("**/*",gate)
            p=ctx.new_page();p.set_default_timeout(12000)
            p.on("pageerror",lambda e:errors.append(str(e)))
            def module_fallback():
                blocked={"count":0}
                def script(route):
                    if route.request.resource_type=="script" and route.request.url.startswith(ORIGIN+"/assets/"):
                        blocked["count"]+=1;route.abort()
                    else:route.continue_()
                p.route("**/*",script)
                p.goto(ORIGIN,wait_until="domcontentloaded")
                expect(p.locator("#root .fd-startup")).to_be_visible()
                expect(p.locator(".fd-startup-action")).to_be_enabled()
                assert blocked["count"]>0
                p.unroute("**/*",script)
                p.locator(".fd-startup-action").click()
                expect(p.locator(".login")).to_be_visible()
                return {"blocked_modules":blocked["count"]}
            check("Static launch shell and retry when entry script fails",module_fallback)
            def login_deadline():
                held=[]
                def hold(route):held.append(route)
                p.route(READY,hold)
                try:
                    p.goto(ORIGIN,wait_until="domcontentloaded")
                    link=p.get_by_role("link",name="Войти через Telegram",exact=True)
                    link.click()
                    expect(p.get_by_text("Сервис временно недоступен. Попробуйте ещё раз.",exact=True)).to_be_visible(timeout=15000)
                    expect(link).to_have_attribute("aria-disabled","false")
                    assert len(held)>=1
                    return {"held_ready_requests":len(held)}
                finally:
                    p.unroute(READY,hold)
                    for route in held:
                        try:route.abort("timedout")
                        except Exception:pass
            check("Stalled auth ready clears busy state within deadline",login_deadline)
            stale={"count":0}
            def stale_version(route):
                stale["count"]+=1
                route.fulfill(status=200,content_type="application/json",
                              headers={"X-FreeDom-Frontend":"index-STALE0001.js"},
                              body=json.dumps({"build_sha":"a"*40,"mode":"staging"}))
            p.route(VERSION,stale_version)
            def first_stale_shell():
                qa.auth(p)
                expect(p.get_by_text("Доступна новая версия FreeDom Music.",exact=False)).to_be_visible()
                assert stale["count"]>=1
                real=p.request.get(ORIGIN+"/api/web/version")
                assert real.ok and real.json()=={"build_sha":"local-preview","mode":"preview"}
                header=real.headers["x-freedom-frontend"].split(",")
                loaded=p.evaluate("""()=>[...document.querySelectorAll('script[type="module"][src],link[rel="stylesheet"][href]')].map(e=>new URL(e.src||e.href).pathname.split('/').pop()).sort()""")
                assert header==loaded,(header,loaded)
                assert real.headers["cache-control"]=="private, no-store"
                return {"actual_header":header,"loaded_entry":loaded,"standalone_emulated":True}
            check("First stale shell detection and actual server header identity",first_stale_shell)
            def update_defer():
                select(p)
                p.evaluate("window.__pwaPage='keep'")
                p.locator("audio").evaluate("a=>a.dataset.qaIdentity='keep'")
                before=app_audio(p)
                expect(p.get_by_role("button",name="После паузы",exact=True)).to_be_disabled()
                events(p,"pageshow","focus")
                p.wait_for_timeout(350)
                after=app_audio(p)
                assert after["identity"]=="keep" and after["src"]==before["src"] and not after["paused"]
                assert p.evaluate("window.__pwaPage")=="keep"
                pause=p.locator('button[aria-label="Воспроизведение"]:visible').first
                pause.click()
                p.wait_for_function("()=>document.querySelector('audio').paused")
                expect(p.get_by_role("button",name="Обновить сейчас",exact=True)).to_be_enabled()
                p.unroute(VERSION,stale_version)
                p.get_by_role("button",name="Обновить сейчас",exact=True).click()
                expect(p.get_by_role("navigation",name="Основная навигация")).to_be_visible()
                assert p.evaluate("window.__pwaPage===undefined")
                assert p.request.get(ORIGIN+"/api/web/auth/me").ok
                assert app_audio(p)["paused"],"reload may restore selected track, never autoplay"
                expect(p.get_by_text("Доступна новая версия FreeDom Music.",exact=False)).to_have_count(0)
            check("Update does not reload during audio; explicit paused update preserves session",update_defer)
            def cold_session():
                mode={"fail":True}
                def auth(route):
                    if mode["fail"]:route.fulfill(status=503,content_type="application/json",body='{"detail":"qa_unavailable"}')
                    else:route.continue_()
                p.route("**/api/web/auth/me",auth)
                try:
                    p.reload(wait_until="domcontentloaded")
                    expect(p.locator(".fd-startup-action")).to_be_enabled()
                    expect(p.locator(".login")).to_have_count(0)
                    mode["fail"]=False
                    p.locator(".fd-startup-action").click()
                    expect(p.get_by_role("navigation",name="Основная навигация")).to_be_visible()
                    assert app_audio(p)["paused"] and p.request.get(ORIGIN+"/api/web/auth/me").ok
                finally:p.unroute("**/api/web/auth/me",auth)
            check("Cold authenticated 503 retries without forced logout/autoplay",cold_session)
            def offline_recovery():
                select(p)
                p.locator("audio").evaluate("a=>a.dataset.qaIdentity='offline'")
                before=app_audio(p)
                ctx.set_offline(True)
                expect(p.get_by_text("Нет интернета.",exact=False)).to_be_visible()
                p.wait_for_timeout(250)
                still=app_audio(p)
                assert still["identity"]=="offline" and still["src"]==before["src"]
                ctx.set_offline(False)
                expect(p.get_by_text("Нет интернета.",exact=False)).to_have_count(0)
                assert app_audio(p)["identity"]=="offline"
                p.locator('button[aria-label="Воспроизведение"]:visible').first.click()
                p.wait_for_function("()=>document.querySelector('audio').paused")
                events(p,"pageshow","online")
                p.wait_for_timeout(250)
                assert app_audio(p)["paused"]
            check("Loaded PWA offline/online keeps player and deliberate pause",offline_recovery)
            def stalled_version():
                state={"hold":True,"count":0};held=[]
                def handler(route):
                    state["count"]+=1
                    if state["hold"]:held.append(route)
                    else:route.continue_()
                p.route(VERSION,handler)
                try:
                    events(p,"pageshow");wait_count(p,state,1)
                    p.wait_for_timeout(8500)
                    state["hold"]=False;events(p,"pageshow");wait_count(p,state,2)
                    assert p.request.get(ORIGIN+"/api/web/version").ok
                    return {"version_requests":state["count"]}
                finally:
                    p.unroute(VERSION,handler)
                    for route in held:
                        try:route.abort("timedout")
                        except Exception:pass
            check("Hanging version check is bounded and subsequent request can run",stalled_version)
            def server_recovery():
                state={"count":0,"fail":True}
                def handler(route):
                    state["count"]+=1
                    if state["fail"]:route.fulfill(status=503,content_type="application/json",body='{"detail":"qa_unavailable"}')
                    else:route.continue_()
                p.route(VERSION,handler)
                try:
                    p.wait_for_timeout(300)
                    events(p,"pageshow");wait_count(p,state,1);p.wait_for_timeout(250)
                    events(p,"pageshow");wait_count(p,state,2)
                    expect(p.get_by_text("Сервис временно недоступен. Проверяем подключение снова.",exact=True)).to_be_visible()
                    state["fail"]=False;p.get_by_role("button",name="Проверить связь",exact=True).click()
                    expect(p.locator(".pwa-notice")).to_have_count(0)
                    assert app_audio(p)["paused"]
                finally:p.unroute(VERSION,handler)
            check("Repeated version 503 followed by explicit recovery",server_recovery)
            def glass_lifecycle():
                p.get_by_role("navigation",name="Основная навигация").get_by_role("link",name="Главная",exact=True).click()
                p.wait_for_function("()=>Number(document.querySelector('canvas.liquid-glass')?.dataset.frames||0)>2")
                events(p,"pagehide")
                p.wait_for_timeout(150)
                before=p.locator("canvas.liquid-glass").first.get_attribute("data-frames")
                p.wait_for_timeout(500)
                assert p.locator("canvas.liquid-glass").first.get_attribute("data-frames")==before
                events(p,"pageshow")
                p.wait_for_function("n=>Number(document.querySelector('canvas.liquid-glass')?.dataset.frames||0)>Number(n)",arg=before)
                return {"frames_stopped_at":before}
            check("Liquid Glass pagehide stops and pageshow resumes rendering",glass_lifecycle)
            def no_private_cache():
                facts=p.evaluate("""async()=>({controller:!!navigator.serviceWorker?.controller,
                    registrations:navigator.serviceWorker?(await navigator.serviceWorker.getRegistrations()).length:0,
                    cacheKeys:typeof caches!=='undefined'?await caches.keys():[]})""")
                assert facts=={"controller":False,"registrations":0,"cacheKeys":[]},facts
                assert not errors,errors
                return facts
            check("Fresh browser permits workers but registers none; no Cache Storage",no_private_cache)
            ctx.close();browser.close()
    finally:
        (OUT/"pwa-results.json").write_text(json.dumps({"scope":"fresh Chromium loopback iOS UA + standalone emulation; not physical iPhone","cases":results,"page_errors":errors},ensure_ascii=False,indent=2),encoding="utf-8")
    print("ALL PASS",len(results),flush=True)

if __name__=="__main__":main()

