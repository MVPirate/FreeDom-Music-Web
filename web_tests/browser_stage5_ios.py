"""Stage5 additional iOS/standalone contract regression on Chromium emulation only.
No real iPhone, CarPlay, owner session/credentials or network service.
"""
import json,time,os
from pathlib import Path
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage5"
def verify(value,message="assertion failed"):assert value,message
def setup(browser,mode="supported"):
    ctx=qa.browser_context(browser)
    ctx.add_init_script("""(()=>{
      const m=navigator.mediaSession;const handlers={};
      window.__qaMedia={handlers,actions:[],audioSessionSet:0,optionalInjected:false};
      if(m){const set=m.setActionHandler.bind(m);m.setActionHandler=(name,fn)=>{handlers[name]=fn;try{return set(name,fn)}catch{}}}
      window.__qaMedia.invoke=name=>{const h=handlers[name];if(typeof h!=='function')throw Error('Missing media action '+name);window.__qaMedia.actions.push(name);h({action:name})};
      window.__qaMedia.hookAudioSession=(mode)=>{try{
        if(mode==='absent'){Object.defineProperty(navigator,'audioSession',{configurable:true,value:undefined});window.__qaMedia.optionalInjected=true;return}
        let value='auto';Object.defineProperty(navigator,'audioSession',{configurable:true,value:{
          get type(){return value},set type(v){window.__qaMedia.audioSessionSet++;if(mode==='throws')throw new Error('test unsupported');value=v}
        }});window.__qaMedia.optionalInjected=true;
      }catch{}};
    })()""")
    # Init script ordering is not guaranteed between independent registrations;
    # call hook in the document after it exists, before first auth/Player mount.
    page=qa.setup_page(ctx);page.set_default_timeout(16000)
    page.add_init_script(f"""(()=>{{const run=()=>window.__qaMedia?.hookAudioSession({json.dumps(mode)});run();document.addEventListener('DOMContentLoaded',run,{{once:true}})}})()""")
    return ctx,page
def set_view(p):
    p.set_viewport_size({"width":390,"height":844})
def visible_audio(p):
    return p.locator("audio").evaluate("a=>({paused:a.paused,currentTime:a.currentTime,src:a.currentSrc})")
def refresh(p):
    p.evaluate("()=>window.dispatchEvent(new Event('pageshow'))")
def action(p,name):
    p.evaluate("name=>window.__qaMedia.invoke(name)",name)
def check(name,fn,critical=False):
    try:return qa.check(name,fn,critical)
    finally:
        OUT.mkdir(exist_ok=True)
        (OUT/"ios-regression-progress.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS},ensure_ascii=False,indent=2,default=lambda v:type(v).__name__),encoding="utf-8")
def run():
    stage.OUT=OUT;stage.configure();qa.OUT=OUT;OUT.mkdir(exist_ok=True)
    path=prepare("stage5unit");app=preview.create_preview(path,"unexposed-stage5-ios",lambda:None)
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx,p=setup(browser);set_view(p)
            def module_block():
                blocked={"count":0}
                def route(r):
                    if r.request.resource_type=="script" and r.request.url.startswith(stage.ORIGIN+"/assets/"):
                        blocked["count"]+=1;r.abort()
                    else:r.continue_()
                p.route("**/*",route)
                try:
                    p.goto(stage.ORIGIN,wait_until="domcontentloaded")
                    p.locator("#root .fd-startup").wait_for()
                    verify(blocked["count"]>0,"did not actually block module")
                    verify(p.locator(".fd-startup-action").is_visible())
                    qa.shot(p,"ios-cold-module-fallback")
                finally:p.unroute("**/*",route)
                p.locator(".fd-startup-action").click()
                p.locator(".login").wait_for()
            check("iOS-01 static fallback when JS module fails, manual reload recovers",module_block,True)
            mode={"name":"normal","count":0}
            def auth_route(route):
                mode["count"]+=1;name=mode["name"]
                if name=="503":route.fulfill(status=503,content_type="application/json",body='{"detail":"qa_unavailable"}')
                elif name=="401":route.fulfill(status=401,content_type="application/json",body='{"detail":"qa_denied"}')
                elif name=="network":route.abort("failed")
                elif name=="delay":
                    # Leave the intercepted request pending. The app must cancel it
                    # itself when the 12-second bounded account deadline fires.
                    mode.setdefault("held",[]).append(route)
                else:route.continue_()
            p.route("**/api/web/auth/me",auth_route)
            def cold_error(kind):
                mode["name"]=kind;p.goto(stage.ORIGIN,wait_until="domcontentloaded")
                p.locator(".fd-startup").wait_for(timeout=16000)
                retry=p.locator(".fd-startup-action")
                retry.wait_for();verify(retry.is_enabled() or kind=="delay")
                if kind=="delay":p.wait_for_function("()=>{const b=document.querySelector('.fd-startup-action');return b&&b.tagName==='BUTTON'&&!b.disabled}",timeout=17000)
                else:p.wait_for_function("()=>{const b=document.querySelector('.fd-startup-action');return b&&b.tagName==='BUTTON'&&!b.disabled}")
                verify(not p.locator(".login").is_visible(),"transient must not show login")
                qa.shot(p,"ios-cold-"+kind)
                mode["name"]="normal"
                for held in mode.pop("held",[]):
                    try:held.abort("timedout")
                    except Exception:pass
                retry.click();p.locator(".login").wait_for()
            check("iOS-02 cold 503 error, user retry then actual 401 Login",lambda:cold_error("503"))
            check("iOS-03 cold network failure, user retry then actual 401 Login",lambda:cold_error("network"))
            check("iOS-04 cold stalled auth bounded to 12s and retry",lambda:cold_error("delay"))
            mode["name"]="401"
            check("iOS-05 denied 401 shows Login directly",lambda:(p.goto(stage.ORIGIN),p.locator(".login").wait_for()))
            mode["name"]="normal";qa.auth(p);p.set_viewport_size({"width":1440,"height":900})
            check("iOS-06 verified login not autoplay",lambda:verify(visible_audio(p)["paused"]))
            check("iOS-08 actual authorized synthetic HTTP stream",lambda:qa.play(p,"Black FlaG3"),True)
            check("iOS-07 optional AudioSession playback request",lambda:verify(p.evaluate("()=>window.__qaMedia.optionalInjected ? navigator.audioSession?.type==='playback' : true")))
            p.locator("audio").evaluate("a=>a.dataset.qaIdentity='keep'")
            def transient(kind):
                before=visible_audio(p);mode["name"]=kind;old=mode["count"];refresh(p)
                deadline=time.monotonic()+10
                while mode["count"]<=old and time.monotonic()<deadline:p.wait_for_timeout(100)
                verify(mode["count"]>old,"no auth refresh intercepted")
                p.wait_for_timeout(350)
                a=visible_audio(p)
                verify(not a["paused"] and a["src"]==before["src"] and p.locator("audio").get_attribute("data-qa-identity")=="keep")
                verify(not p.locator(".login").is_visible())
                mode["name"]="normal";refresh(p);p.wait_for_timeout(300)
            check("iOS-09 authenticated 503 does not unmount playing track",lambda:transient("503"))
            check("iOS-10 authenticated network failure keeps playing track",lambda:transient("network"))
            def platform_pause_resume():
                before=visible_audio(p)
                p.locator("audio").evaluate("a=>a.pause()")
                p.wait_for_function("()=>document.querySelector('audio').paused")
                p.wait_for_timeout(250)
                verify(visible_audio(p)["paused"],"platform pause should not resume by itself")
                action(p,"play");p.wait_for_function("()=>!document.querySelector('audio').paused")
                after=visible_audio(p)
                verify(after["src"]==before["src"])
                verify(after["currentTime"]>=max(0,before["currentTime"]-0.5))
            check("iOS-11 explicit MediaSession Play after DOM platform pause",platform_pause_resume)
            def idempotent():
                before=visible_audio(p)
                action(p,"play");action(p,"play")
                p.wait_for_function("()=>!document.querySelector('audio').paused")
                verify(visible_audio(p)["src"]==before["src"])
                action(p,"pause");action(p,"pause")
                p.wait_for_function("()=>document.querySelector('audio').paused")
                p.wait_for_timeout(400);verify(visible_audio(p)["paused"])
                action(p,"play");p.wait_for_function("()=>!document.querySelector('audio').paused")
            check("iOS-12 MediaSession Play/Pause handlers are idempotent",idempotent)
            def pause_reconnect():
                action(p,"pause");p.wait_for_function("()=>document.querySelector('audio').paused")
                p.evaluate("()=>{window.dispatchEvent(new Event('offline'));window.dispatchEvent(new Event('online'));window.dispatchEvent(new Event('pageshow'));}")
                p.wait_for_timeout(600);verify(visible_audio(p)["paused"],"reconnect/pageshow cannot autoplay")
            check("iOS-13 explicit pause remains paused on reconnect/pageshow",pause_reconnect)
            def restored():
                qa.nav(p,"Главная");p.reload();p.locator(".wave-title").wait_for()
                verify(visible_audio(p)["paused"],"reload may restore but not play automatically")
                verify("Black FlaG3" in p.locator(".fd-player .fd-songmeta b").inner_text() and p.locator(".wave-title").inner_text()=="Моя волна")
            check("iOS-14 reload retains selected track but no autoplay",restored)
            def deny_active():
                qa.play(p,"Black FlaG3");mode["name"]="401";refresh(p)
                p.locator(".login").wait_for(timeout=16000)
                verify(p.locator("audio").count()==0,"denied account must unmount audio")
                mode["name"]="normal"
            check("iOS-15 active account 401 unmounts audio and shows Login",deny_active)
            ctx.close()
            for optional in ("absent","throws"):
                c,t=setup(browser,optional)
                def optional_mode(t=t,optional=optional):
                    qa.auth(t);qa.play(t,"Black FlaG3")
                    verify(not visible_audio(t)["paused"],"optional AudioSession failure must not stop playback")
                    return t.evaluate("()=>({injected:window.__qaMedia.optionalInjected,attempts:window.__qaMedia.audioSessionSet})")
                check("iOS-16 optional AudioSession "+optional+" playback fallback",optional_mode)
                c.close()
            browser.close()
    finally:
        (OUT/"ios-regression.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"Chromium controlled browser test, optional AudioSession stub; not physical iPhone, iOS WebKit, CarPlay or lockscreen validation"},ensure_ascii=False,indent=2,default=lambda v:type(v).__name__),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES),flush=True)
        if any(c["status"]=="fail" for c in qa.CASES):raise AssertionError("iOS-contract browser regression failure")
if __name__=="__main__":run()