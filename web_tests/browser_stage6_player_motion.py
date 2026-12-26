"""Visual presence-only transitions; no private data and no real Telegram."""
import json,os
from playwright.sync_api import sync_playwright,expect
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage6_player_races as races,browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage6"/"final-field-player-motion"
def drag_down(p,loc,distance,inspect=None):
    box=loc.bounding_box();assert box
    x=box["x"]+box["width"]/2;y=box["y"]+box["height"]/2;cdp=p.context.new_cdp_session(p)
    try:
        cdp.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[{"x":x,"y":y,"id":1}]})
        try:
            for i in range(1,7):cdp.send("Input.dispatchTouchEvent",{"type":"touchMove","touchPoints":[{"x":x,"y":y+distance*i/6,"id":1}]})
            if inspect:inspect()
        finally:cdp.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
    finally:cdp.detach()
def run():
    os.environ["FM_STAGE6_PLAYER_FINAL"]="1";races.configure();OUT.mkdir(parents=True,exist_ok=True);qa.OUT=OUT
    app=preview.create_preview(prepare("stage5media"),"unexposed-player-motion",lambda:None,qa_admin=True)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        for reduced in (False,True):
            ctx=races.create_context(browser,True)
            p=qa.setup_page(ctx);p.emulate_media(reduced_motion="reduce" if reduced else "no-preference");races.auth(p)
            p.locator(".main-listen").click();races.play(p)
            p.evaluate("window.__motionAudio=document.querySelector('audio');window.__motionSource=window.__motionAudio.currentSrc;window.__motionPos=window.__motionAudio.currentTime")
            p.locator(".fd-player .fd-cover").click()
            dialog=p.get_by_role("dialog",name="Расширенный плеер",exact=True)
            expect(dialog).to_be_visible()
            opening=dialog.evaluate("e=>getComputedStyle(e).animationName")
            assert opening==("none" if reduced else "fd-full-open"),opening
            dialog.get_by_role("button",name="Закрыть",exact=True).click()
            # Capture state as part of event dispatch, not after Playwright auto waits.
            if not reduced:
                closing=p.locator(".fd-full")
                expect(closing).to_have_count(1,timeout=140)
                assert closing.evaluate("e=>e.classList.contains('fd-full-exiting')&&e.inert&&getComputedStyle(e).animationName==='fd-mobile-full-dismiss'")
            expect(p.locator(".fd-full")).to_have_count(0,timeout=1500)
            expect(p.locator(".fd-player")).to_be_visible()
            assert p.evaluate("()=>document.querySelector('audio')===window.__motionAudio&&window.__motionAudio.currentSrc===window.__motionSource&&!window.__motionAudio.paused&&window.__motionAudio.currentTime>=window.__motionPos")
            if not reduced:
                p.locator(".fd-player .fd-cover").click()
                expect(dialog).to_be_visible()
                # Reopen during closing must cancel the old presence timeout.
                p.evaluate("()=>{document.querySelector('.fd-full .fd-close').click();setTimeout(()=>document.querySelector('.fd-player .fd-cover').click(),60)}")
                p.wait_for_timeout(380);expect(dialog).to_be_visible()
                assert p.evaluate("document.querySelector('audio')===window.__motionAudio&&window.__motionAudio.currentSrc===window.__motionSource")
                dialog.evaluate("async e=>{await Promise.all(e.getAnimations().map(a=>a.finished.catch(()=>{})))}")
                drag_down(p,dialog.locator(".fd-caption"),30);p.wait_for_timeout(240);expect(dialog).to_be_visible()
                def visible_pull():
                    assert dialog.evaluate("e=>e.dataset.dismissDrag==='drag'&&parseFloat(e.style.getPropertyValue('--fd-full-drag-y'))>80")
                    assert p.evaluate("document.querySelector('audio')===window.__motionAudio&&window.__motionAudio.currentSrc===window.__motionSource")
                    expect(p.locator(".fd-player")).to_be_visible();qa.shot(p,"full-player-dragging-down")
                drag_down(p,dialog.locator(".fd-caption"),135,visible_pull)
                expect(dialog).not_to_be_visible();expect(p.locator(".fd-full")).to_have_count(0,timeout=1500)
                expect(p.locator(".fd-player")).to_be_visible()
                assert p.evaluate("document.querySelector('audio')===window.__motionAudio&&window.__motionAudio.currentSrc===window.__motionSource&&!window.__motionAudio.paused")
                results["downward_drag_to_mini_and_short_return"]=True
            results["reduced_motion" if reduced else "animated_open_close_rapid_reopen"]={"same_audio":True,"opening":opening}
            ctx.close()
        browser.close()
    assert not qa.ERRORS,qa.ERRORS
    (OUT/"motion-results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False))
if __name__=="__main__":run()

