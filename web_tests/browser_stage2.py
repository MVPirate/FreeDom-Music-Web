"""Stage 2 browser regression and evidence, only isolated loopback + synthetic data."""
from pathlib import Path
from time import perf_counter
import os,json,io,wave
from playwright.sync_api import sync_playwright
from fastapi import Request
from fastapi.responses import HTMLResponse
from web_stage import ROOT
from web_stage.store import prepare,connect
from web_stage.app import create
from web_tests.provider import Provider, ORIGIN, service, ISSUER
from web_tests.browser import serve

SMOKE=os.getenv("FM_STAGE2_SMOKE")=="1"
SIZES=[(1440,900)] if SMOKE else [(1920,1080),(1440,900),(1366,768),(768,1024),(390,844)]
OUT=ROOT/"evidence-stage2"/("smoke" if SMOKE else "screens")
errors=[]
metrics={}
def run():
    path=prepare("browser")
    with connect(path) as db:
        db.execute("UPDATE users SET is_premium=1 WHERE id=2")
        db.execute("UPDATE web_access SET eq=NULL WHERE uid=2")
    provider=Provider()
    app=create(path,service)
    current_user=1
    @app.middleware("http")
    async def issuer(request:Request,call_next):
        reply=await call_next(request)
        location=reply.headers.get("location","")
        if location.startswith(ISSUER+"/auth?"):
            cb=provider.callback(location,current_user)
            local=HTMLResponse('<a id="consent" href="'+cb+'">Confirm test-only login</a>')
            local.headers["set-cookie"]=reply.headers["set-cookie"]
            return local
        assert not location or location.startswith("/")
        return reply
    OUT.mkdir(parents=True,exist_ok=True)
    with serve(app),provider.mock(),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        def context():
            ctx=browser.new_context(viewport={"width":1440,"height":900},locale="ru-RU",service_workers="block")
            ctx.add_init_script("""window.__fmMetrics={audio:0,webgl:0};const AC=window.AudioContext;window.AudioContext=class extends AC{constructor(...a){super(...a);window.__fmMetrics.audio++}};const get=HTMLCanvasElement.prototype.getContext;HTMLCanvasElement.prototype.getContext=function(t,...a){const c=get.call(this,t,...a);if(c&&['webgl','webgl2','experimental-webgl'].includes(t))window.__fmMetrics.webgl++;return c};""")
            def route(r):
                url=r.request.url
                if url.startswith(ORIGIN+"/") or url.startswith(("data:","blob:")):return r.continue_()
                errors.append("blocked outside network")
                r.abort()
            ctx.route("**/*",route)
            return ctx
        def page_for(ctx):
            page=ctx.new_page()
            page.set_default_timeout(12000)
            page.on("pageerror",lambda e:errors.append(str(e)))
            return page
        def shot(page,name):
            for w,h in SIZES:
                page.set_viewport_size({"width":w,"height":h})
                page.wait_for_timeout(300)
                if name in ("09-expanded-cover","10-expanded-lyrics"):
                    close=page.locator(".fd-close").bounding_box();assert close and close["y"]>=0 and close["y"]+close["height"]<=h,(name,w,close)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth+1"),(name,w,"horizontal overflow")
                folder=OUT/f"{w}x{h}";folder.mkdir(parents=True,exist_ok=True)
                target=folder/(name+".png")
                if not(os.getenv("FM_STAGE2_RESUME")=="1" and target.is_file() and name!="10-expanded-lyrics"): page.screenshot(path=str(target),timeout=20000)
            page.set_viewport_size({"width":1440,"height":900})
            page.wait_for_timeout(280)
            print(name,len(SIZES),"sizes",flush=True)
        def auth(page,uid):
            nonlocal current_user
            current_user=uid
            t=perf_counter();page.goto(ORIGIN,wait_until="domcontentloaded")
            page.get_by_text("Войти через Telegram",exact=True).wait_for()
            metrics.setdefault("login_page_ms",round((perf_counter()-t)*1000))
            if uid==1:shot(page,"01-login")
            assert page.evaluate("window.__fmMetrics.audio")==0
            page.locator(".login canvas[data-webgl='ready']").wait_for(state="attached")
            page.get_by_text("Войти через Telegram",exact=True).click()
            page.locator("#consent").click()
            page.locator(".wave-title").wait_for()
            page.reload()
            page.locator(".wave-title").wait_for()
        def find_track(page,title):
            page.get_by_role("textbox",name="Поиск музыки").count()
            page.get_by_role("searchbox",name="Поиск музыки").fill(title)
            page.get_by_role("button",name="Слушать "+title,exact=True).wait_for()
        def wait_audio(page,expression,timeout=12):
            deadline=perf_counter()+timeout
            while perf_counter()<deadline:
                if page.locator("audio").evaluate(expression):return
                page.wait_for_timeout(100)
            raise AssertionError((expression,page.locator("audio").evaluate("a=>({src:a.src,paused:a.paused,time:a.currentTime,error:a.error?.message})")))
        def play_title(page,title,metric):
            find_track(page,title)
            t=perf_counter()
            page.get_by_role("button",name="Слушать "+title,exact=True).click()
            wait_audio(page,"a=>a.currentTime>.05&&!a.paused")
            metrics[metric]=round((perf_counter()-t)*1000)
        def nav(page,text):
            page.locator("aside").get_by_role("link",name=text,exact=True).click()
            page.wait_for_timeout(530)
        def open_full(page):
            page.get_by_role("button",name="Открыть расширенный плеер",exact=True).click()
            page.get_by_role("dialog",name="Расширенный плеер").wait_for()
        def close_full(page):
            page.get_by_role("dialog",name="Расширенный плеер").get_by_role("button",name="Закрыть",exact=True).click()
        def zoom_tests(page):
            page.set_viewport_size({"width":1440,"height":900})
            title=page.locator(".wave-title")
            examples=["everybodysgonnawannadancewithme","Black FlaG3","What Up Gangsta","Урбан","Моя волна","Wfj — музыка Сверхдлинноеназваниебезпробелов ЙЩ"]
            zoomdir=OUT/"zoom";zoomdir.mkdir(exist_ok=True)
            data=[]
            for z in [100,125,150,175,200]:
                # Equivalent CSS viewport at each zoom; browser UI zoom in headless isn't reliably controllable.
                page.set_viewport_size({"width":round(1440*100/z),"height":round(900*100/z)})
                for n,s in enumerate(examples):
                    title.evaluate("(el,s)=>el.textContent=s",s)
                    box=title.evaluate("""el=>{const r=document.createRange(),t=el.firstChild;r.setStart(t,t.length-1);r.setEnd(t,t.length);const last=r.getBoundingClientRect();r.setStart(t,0);r.setEnd(t,1);const first=r.getBoundingClientRect();const b=el.getBoundingClientRect(),panel=el.closest(".wave-home").getBoundingClientRect();return {panelTop:panel.top,panelBottom:panel.bottom, lastLeft:last.left,lastTop:last.top,lastHeight:last.height,overflow:getComputedStyle(el).overflow,first:first.left,last:last.right,left:b.left,right:b.right,firstY:first.top,lastY:last.bottom,bTop:b.top,bBottom:b.bottom}}""")
                    assert box["overflow"]=="visible" and box["first"]>=box["left"]-1 and box["last"]<=box["right"]+1,(z,s,box)
                    assert box["firstY"]>=box["panelTop"]-1 and box["lastY"]<=box["panelBottom"]+1,(z,s,box)
                    data.append({"zoom_equivalent":z,"name":s,"bounds":box})
                    if n==0 or n==5:
                        title.locator("..").screenshot(path=str(zoomdir/f"{z}-{n}.png")); last=title.evaluate("el=>{const r=document.createRange(),t=el.firstChild;r.setStart(t,t.length-1);r.setEnd(t,t.length);const b=r.getBoundingClientRect();return {x:b.x,y:b.y,w:b.width,h:b.height}}" ); x=max(0,last["x"]-22); y=max(0,last["y"]-14); w=min(round(1440*100/z)-x,last["w"]+44); h=min(round(900*100/z)-y,last["h"]+28); page.screenshot(path=str(zoomdir/f"{z}-{n}-last.png"),clip={"x":x,"y":y,"width":w,"height":h})
                if SMOKE:break
            page.set_viewport_size({"width":1440,"height":900})
            (zoomdir/"glyph-metrics.json").write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
            print("glyph metrics",len(data),"passed",flush=True)
        try:
            ctx=context(); page=page_for(ctx); auth(page,1)
            assert page.locator(".wave-title").inner_text()=="Моя волна"
            shot(page,"02-home-idle")
            page.get_by_role("button",name="Свернуть меню").click();page.wait_for_timeout(400);shot(page,"05-folded")
            page.get_by_role("button",name="Свернуть меню").click()
            page.get_by_role("searchbox",name="Поиск музыки").click();page.locator(".music-page h1").wait_for();shot(page,"06-search")
            find_track(page,"Black FlaG3");shot(page,"07-search-results")
            play_title(page,"Black FlaG3","first_server_play_ms")
            assert page.evaluate("document.querySelector('audio').src.startsWith(location.origin+'/api/web/music/stream/')"),"not a server stream"
            page.locator("audio").evaluate("a=>a.dataset.persistent='stage2'")
            nav(page,"Главная")
            page.locator("canvas[data-signal='reactive']").wait_for(state="attached",timeout=12000)
            shot(page,"03-home-playing")
            metrics["webgl_status"]=page.locator(".wave-home canvas").get_attribute("data-webgl")
            metrics["analyser_signal"]=page.locator(".wave-home canvas").get_attribute("data-signal")
            metrics["audio_contexts"]=page.evaluate("window.__fmMetrics.audio")
            assert metrics["audio_contexts"]==1
            nav(page,"Медиатека");assert page.locator("audio").get_attribute("data-persistent")=="stage2"
            shot(page,"08-bottom-player")
            open_full(page);page.locator(".fd-large").wait_for();shot(page,"09-expanded-cover");close_full(page)
            play_title(page,"everybodysgonnawannadancewithme","switch_server_play_ms")
            nav(page,"Главная");page.locator(".wave-title").get_by_text("everybodysgonnawannadancewithme").count()
            shot(page,"04-home-long-title");
            if not page.locator("audio").evaluate("a=>a.paused"):page.get_by_role("button",name="Воспроизведение",exact=True).click()
            zoom_tests(page)
            if page.locator("audio").evaluate("a=>a.paused"):page.get_by_role("button",name="Воспроизведение",exact=True).click()
            # Restore actual app state from unchanged audio engine before additional checks.
            nav(page,"Медиатека");nav(page,"Главная")
            open_full(page);page.locator(".fd-lines").wait_for();shot(page,"10-expanded-lyrics");close_full(page)
            seek=page.get_by_role("slider",name="Перемотка").first
            seek.press("Home");wait_audio(page,"a=>a.currentTime<1.6");box=seek.bounding_box();seek.click(position={"x":int(box["width"]*.5),"y":int(box["height"]*.5)});wait_audio(page,"a=>a.currentTime>3")
            nav(page,"Профиль");assert page.locator("audio").get_attribute("data-persistent")=="stage2"
            page.locator(".plan").get_by_text("Free",exact=True).wait_for();shot(page,"11-profile-free")
            page.locator(".visual-settings").scroll_into_view_if_needed();shot(page,"14-liquid-settings")
            page.get_by_role("button",name="Чёрно-белый").click();nav(page,"Главная");shot(page,"15-monochrome")
            nav(page,"Профиль");page.get_by_role("button",name="Сбросить",exact=True).click()
            page.get_by_role("button",name="Эквалайзер",exact=True).click();page.get_by_text("FreeDom Premium",exact=True).wait_for();shot(page,"13-premium-benefits")
            nav(page,"Профиль");page.get_by_text("Выйти",exact=True).click();page.get_by_text("Войти через Telegram",exact=True).wait_for();ctx.close()
            ctx=context();page=page_for(ctx);auth(page,2);nav(page,"Профиль");page.locator(".plan").get_by_text("Premium",exact=True).wait_for();shot(page,"12-profile-premium")
            page.get_by_role("button",name="Эквалайзер",exact=True).click();panel=page.locator(".fd-eq");panel.wait_for()
            panel.get_by_role("checkbox").check();panel.locator("input[type=range]").first.press("ArrowRight")
            panel.get_by_placeholder("Название пресета").fill("Тест");panel.get_by_text("Сохранить",exact=True).click();panel.get_by_text("Сохранено",exact=True).wait_for()
            with connect(path) as db:db.execute("UPDATE users SET is_premium=0 WHERE id=2")
            panel.wait_for(state="detached",timeout=22000);page.locator(".plan").get_by_text("Free",exact=True).wait_for()
            with connect(path) as db:db.execute("UPDATE users SET is_premium=1 WHERE id=2")
            page.locator(".plan").get_by_text("Premium",exact=True).wait_for(timeout=22000)
            page.get_by_role("button",name="Эквалайзер",exact=True).click();panel.get_by_text("Тест",exact=True).wait_for()
            panel.get_by_role("button",name="Закрыть").click()
            nav(page,"Профиль");page.get_by_text("Выйти",exact=True).click();page.get_by_text("Войти через Telegram",exact=True).wait_for();ctx.close()
            assert not errors,errors
            metrics["browser_errors"]=len(errors)
            metrics["screenshots"]=len(list(OUT.glob("*x*/*.png")))
            (OUT/"metrics.json").write_text(json.dumps(metrics,ensure_ascii=False,indent=2),encoding="utf-8")
            print("Stage 2 browser regression PASS",json.dumps(metrics,ensure_ascii=False),flush=True)
        finally:browser.close()
if __name__=="__main__":run()
