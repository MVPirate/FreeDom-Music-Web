"""Targeted Stage 4 local player regression; explicit synthetic preview, no external traffic."""
import json
import time
from playwright.sync_api import sync_playwright
from web_stage.store import prepare
from web_tests.preview import create_preview
from web_tests.browser import serve
from web_tests.browser_stage3 import browser_context,setup_page,auth,play,mutation,get,ORIGIN,ERRORS

def wait_audio(page,track_id=None):
    page.wait_for_function("""(id)=>{const a=document.querySelector('audio');return a&&!a.paused&&a.currentTime>.05&&a.readyState>=2&&(!id||a.currentSrc.includes('/'+id))}""",arg=track_id,timeout=14000)

def diag(page):
    return json.loads(page.locator('[data-testid=playback-diagnostics]').text_content())

def run():
    path=prepare("stage4media")
    app=create_preview(path,"unexposed-player-qa",lambda:None)
    results={}
    with serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        contexts=[]
        try:
            ctx=browser_context(browser,reduced=True);contexts.append(ctx)
            ctx.add_init_script("""window.__fdMediaHandlers={};if(navigator.mediaSession){const native=navigator.mediaSession.setActionHandler.bind(navigator.mediaSession);navigator.mediaSession.setActionHandler=(name,fn)=>{window.__fdMediaHandlers[name]=fn;return native(name,fn)}}""")
            page=setup_page(ctx);auth(page)
            # The search results form a real server-backed queue of three studio tracks.
            requests=[]
            page.on("request",lambda req:requests.append(req.url) if "/api/web/music/prepare/" in req.url else None)
            page.get_by_role("searchbox",name="Поиск музыки").fill("Studio 01")
            page.get_by_role("button",name="Слушать everybodysgonnawannadancewithme",exact=True).click()
            wait_audio(page,101)
            page.wait_for_function("()=>{const d=JSON.parse(document.querySelector('[data-testid=playback-diagnostics]').textContent);return d&&d.timeAdvanced}",timeout=5000)
            first=diag(page)
            assert first["id"]==101 and first["playing"]>=first["started"]
            page.wait_for_timeout(300)
            assert {102,103}.issubset({int(x.split("/")[-1].split("?")[0]) for x in requests}),requests
            results["prefetch_two"]={"requests":len(requests),"first_play_ms":round(first["playing"]-first["started"],2),"first_motion_ms":round(first["timeAdvanced"]-first["started"],2)}
            audio=page.locator("audio")
            audio.evaluate("a=>a.dataset.playerSentinel='persistent'")
            # Multiple skip taps in one rendering turn must end on track 103.
            page.evaluate("()=>{const b=document.querySelector('.fd-player button[aria-label=\"Следующий трек\"]');b.click();b.click()}")
            wait_audio(page,103)
            page.wait_for_timeout(300)
            assert diag(page)["id"]==103 and page.locator("audio").count()==1
            assert audio.get_attribute("data-player-sentinel")=="persistent"
            assert page.evaluate("window.__fmQA.audio")==1
            results["rapid_next"]={"active":diag(page)["id"],"audio_contexts":page.evaluate("window.__fmQA.audio")}
            # Media Session stop handler pauses; play resumes the same track.
            if page.evaluate("Boolean(window.__fdMediaHandlers.stop&&window.__fdMediaHandlers.play)"):
                page.evaluate("window.__fdMediaHandlers.stop({action:'stop'})")
                page.wait_for_function("document.querySelector('audio').paused")
                page.evaluate("window.__fdMediaHandlers.play({action:'play'})")
                wait_audio(page,103)
                results["media_session"]="stop/play resumed"
            else:results["media_session"]="unsupported"
            # Network failure must not unmount the authenticated player.
            ctx.set_offline(True)
            page.evaluate("window.dispatchEvent(new Event('offline'))")
            page.wait_for_timeout(700)
            assert page.locator("audio").count()==1 and audio.get_attribute("data-player-sentinel")=="persistent"
            ctx.set_offline(False)
            page.evaluate("window.dispatchEvent(new Event('online'))")
            page.wait_for_timeout(800)
            assert get(page,"auth/me")["id"]==1
            results["reconnect"]="same mounted player and account"
            # A failed prepare cannot retry the previous track by pressing Play.
            page.get_by_role("searchbox",name="Поиск музыки").fill("Урбан")
            bad=page.get_by_role("button",name="Слушать Урбан",exact=True)
            bad.wait_for()
            reject=lambda route:route.fulfill(status=503,content_type="application/json",body='{"detail":"qa_failure"}')
            page.route("**/api/web/music/prepare/104",reject)
            bad.click()
            page.locator(".fd-error").wait_for(timeout=7000)
            assert audio.evaluate("a=>a.paused&&!a.getAttribute('src')"),"stale source retained"
            page.locator(".fd-player .fd-play").click()
            page.wait_for_timeout(250)
            assert audio.evaluate("a=>a.paused&&!a.getAttribute('src')"),"old source resumed"
            page.unroute("**/api/web/music/prepare/104",reject)
            page.locator(".fd-player .fd-play").click()
            wait_audio(page,104)
            results["stale_source_failure"]="failed prepare cleared old source, retry selected new track"
            # Cross-browser/server reaction sync and independent per-tab playback.
            other=browser_context(browser,reduced=True);contexts.append(other)
            p2=setup_page(other);auth(p2)
            tab=setup_page(ctx);tab.goto(ORIGIN);tab.locator(".wave-title").wait_for()
            assert get(tab,"auth/me")["id"]==get(p2,"auth/me")["id"]==1
            play(p2,"Урбан")
            old=get(page,"data/reactions")["reactions"].get("104","neutral")
            try:
                wanted="dislike" if old!="dislike" else "like"
                mutation(p2,"data/reactions/104",method="PUT",body={"reaction":wanted})
                role="Дизлайк" if wanted=="dislike" else "Лайк"
                page.wait_for_function("""(role)=>document.querySelector('.fd-player button[aria-label="'+role+'"]').getAttribute('aria-pressed')==='true'""",arg=role,timeout=18000)
                assert tab.locator("audio").evaluate("a=>a.paused"),"another tab was force-played"
                results["cross_browser_sync"]={"reaction":wanted,"other_tab_paused":True}
            finally:
                mutation(p2,"data/reactions/104",method="PUT",body={"reaction":old})
            page.goto(ORIGIN);page.locator(".wave-title").wait_for();page.wait_for_timeout(300)
            assert page.locator("audio").evaluate("a=>a.paused")
            assert "Урбан" in page.locator(".fd-player .fd-songmeta b").inner_text() and page.locator(".wave-title").inner_text()=="Моя волна"
            results["reload"]="restored same track, paused"
            # Browser with deliberately unavailable Web Audio must retain native sound path.
            fallback=browser_context(browser,reduced=True);contexts.append(fallback)
            fallback.add_init_script("window.AudioContext=class{constructor(){throw Error('disabled by targeted QA')}}")
            pf=setup_page(fallback);auth(pf);play(pf,"Black FlaG3")
            wait_audio(pf,102)
            d=diag(pf);assert d.get("playing") and not d.get("nonzeroAudio")
            assert pf.locator("audio").count()==1
            results["native_fallback"]={"playing":True,"audio_contexts":pf.evaluate("window.__fmQA.audio"),"native":True}
            assert not ERRORS,ERRORS
        finally:
            for c in contexts:c.close()
            browser.close()
    print(json.dumps(results,ensure_ascii=True,indent=2))
    return results

if __name__=="__main__":run()
