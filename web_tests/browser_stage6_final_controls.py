"""Field UI controls and stand-alone dock inset, synthetic preview only."""
import os,json,io
from PIL import Image
from playwright.sync_api import sync_playwright,expect
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage6_player_races as races,browser_stage4 as stage,browser_stage3 as qa,preview
from web_tests.browser_stage6_player_swipe import start_album,source,same_audio
OUT=ROOT/"evidence-stage6"/"final-field-controls"
def run():
    os.environ["FM_STAGE6_PLAYER_FINAL"]="1";races.configure();OUT.mkdir(parents=True,exist_ok=True);qa.OUT=OUT
    app=preview.create_preview(prepare("stage5media"),"unexposed-field-controls",lambda:None,qa_admin=True)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=races.create_context(browser,True)
        colors={}
        for name,color in (("white",(240,240,240)),("blue",(28,60,205))):
            buf=io.BytesIO();Image.new("RGB",(48,48),color).save(buf,"PNG");colors[name]=buf.getvalue()
            context.route("**/__track_wave_"+name+".png",lambda route:route.fulfill(status=200,content_type="image/png",body=colors["white" if route.request.url.endswith("_white.png") else "blue"]))
        assigned={}
        def cover(route):
            response=route.fetch()
            if response.ok:
                data=response.json()
                if isinstance(data.get("track"),dict):
                    t=data["track"];name=assigned.setdefault(t["id"],"white" if not assigned else "blue")
                    t["cover"]="/__track_wave_"+name+".png"
                    route.fulfill(response=response,json=data);return
            route.fulfill(response=response)
        context.route("**/api/web/music/prepare/**",cover)
        p=qa.setup_page(context);races.auth(p)
        p.goto(stage.ORIGIN+"/");nav=p.get_by_role("navigation",name="Основная навигация")
        expect(nav).to_be_visible()
        p.emulate_media(reduced_motion="no-preference")
        session=context.new_cdp_session(p)
        def drag_tab(src,dst):
            links=nav.locator("a")
            start=links.nth(src).bounding_box();end=links.nth(dst).bounding_box()
            x0=start["x"]+start["width"]/2;x1=end["x"]+end["width"]/2;y=start["y"]+start["height"]/2
            def emit(kind,x=None):
                session.send("Input.dispatchTouchEvent",{"type":kind,"touchPoints":[] if x is None else [{"x":x,"y":y,"id":1}]})
            emit("touchStart",x0)
            for ratio in (.25,.5,.75,1):
                emit("touchMove",x0+(x1-x0)*ratio);p.wait_for_timeout(25)
                value=float(nav.evaluate("e=>e.style.getPropertyValue('--fd-lens-tab')"))
                assert abs(value-(src+(dst-src)*ratio))<.2,(src,dst,ratio,value)
                expect(nav.locator("a[aria-current=page]")).to_have_text(["Главная","Поиск","Медиатека"][src])
            emit("touchEnd")
            expect(links.nth(dst)).to_have_attribute("aria-current","page")
            p.wait_for_function("""()=>{const l=document.querySelector('.fd-tide-lens').getBoundingClientRect(),a=document.querySelector('.fd-tide-nav a[aria-current=page]').getBoundingClientRect();return Math.abs(l.left+l.width/2-a.left-a.width/2)<3}""")
        drag_tab(0,1);drag_tab(1,2);drag_tab(2,0)
        nav.get_by_role("link",name="Поиск").click()
        expect(nav.get_by_role("link",name="Поиск")).to_have_attribute("aria-current","page")
        nav.get_by_role("link",name="Главная").focus();p.keyboard.press("Enter")
        expect(nav.get_by_role("link",name="Главная")).to_have_attribute("aria-current","page")
        results["tide_touch_drag_three_tabs_and_click_keyboard"]=True
        p.emulate_media(reduced_motion="reduce")
        initial=start_album(p)
        p.locator(".fd-player .fd-cover").click()
        dialog=p.get_by_role("dialog",name="Расширенный плеер",exact=True);expect(dialog).to_be_visible()
        dialog.evaluate("async e=>{await Promise.all(e.getAnimations().map(a=>a.finished.catch(()=>{})))}")
        for w,h in ((390,844),(430,932),(320,568),(844,390)):
            p.set_viewport_size({"width":w,"height":h});p.wait_for_timeout(100)
            result=dialog.locator(".fd-transport").evaluate("""e=>{const a=[...e.querySelectorAll('button')].filter(b=>b.getBoundingClientRect().width>0),r=a.map(b=>b.getBoundingClientRect());return {n:r.length,leftGap:r[1].left-r[0].right,rightGap:r[4].left-r[3].right,buttonWidths:r.map(b=>b.width),scroll:e.scrollWidth-e.clientWidth}}""")
            assert result["n"]==5 and result["leftGap"]>=0 and result["rightGap"]>=0 and result["scroll"]<=1 and min(result["buttonWidths"])>=43,result
            if w>=390:assert result["leftGap"]>=14 and result["rightGap"]>=14,result
            expect(dialog.locator(".fd-mobile-extra-actions")).to_be_visible()
            expect(dialog.get_by_role("button",name="Моя волна по треку: временно недоступна")).to_be_disabled()
            expect(dialog.locator(".fd-track-wave small")).to_have_text("Временно недоступна")
            results[f"{w}x{h}"]=result
            qa.shot(p,f"full-controls-{w}x{h}")
        p.set_viewport_size({"width":390,"height":844})
        p.wait_for_function("()=>document.querySelector('.fd-track-wave').style.getPropertyValue('--fd-track-wave-color')==='#f0f0f0'")
        assert dialog.locator(".fd-track-wave").evaluate("e=>e.style.getPropertyValue('--fd-track-wave-rim')")=="#bbbbbb"
        banner=dialog.locator(".fd-track-wave-art")
        expect(banner).to_have_attribute("data-webgl","ready",timeout=10000)
        p.wait_for_function("()=>Number(document.querySelector('.fd-track-wave-art')?.dataset.frames||0)>2")
        assert int(banner.get_attribute("data-pixel-budget"))<=32000
        p.emulate_media(reduced_motion="no-preference")
        first=banner.screenshot()
        p.wait_for_timeout(1600)
        second=banner.screenshot()
        assert first!=second,"banner wave did not animate"
        assert banner.get_attribute("data-signal")=="ambient"
        qa.shot(p,"full-controls-moving-track-wave")
        results["track_wave_banner_ambient_motion"]=True
        p.emulate_media(reduced_motion="reduce")
        extras=dialog.locator(".fd-mobile-extra-actions")
        for mode,nextmode in (("нет","трек"),("трек","очередь"),("очередь","нет")):
            extras.get_by_role("button",name="Повтор: "+mode,exact=True).click()
            expect(extras.get_by_role("button",name="Повтор: "+nextmode,exact=True)).to_be_visible()
        shuffle=extras.get_by_role("button",name="Перемешать",exact=True)
        expect(shuffle).to_have_attribute("aria-pressed","false")
        normal_bg=shuffle.evaluate("e=>getComputedStyle(e).backgroundColor")
        shuffle.click()
        expect(shuffle).to_have_attribute("aria-pressed","true")
        assert shuffle.evaluate("e=>getComputedStyle(e).backgroundColor")!=normal_bg
        shuffle.click();expect(shuffle).to_have_attribute("aria-pressed","false")
        shuffle.click();expect(shuffle).to_have_attribute("aria-pressed","true")
        assert source(p)==initial
        same_audio(p)
        results["repeat_and_shuffle_current_audio_unchanged"]=True
        dialog.get_by_role("button",name="Следующий трек",exact=True).click()
        p.wait_for_function("()=>document.querySelector('.fd-track-wave').style.getPropertyValue('--fd-track-wave-color')==='#1c3ccd'")
        expect(shuffle).to_have_attribute("aria-pressed","true")
        results["cover_tint_changes_and_shuffle_persists_on_next"]=True
        shuffle.click();expect(shuffle).to_have_attribute("aria-pressed","false")
        dialog.get_by_role("button",name="Закрыть",exact=True).click();expect(dialog).not_to_be_visible()
        context.close();browser.close()
    assert not qa.ERRORS,qa.ERRORS
    (OUT/"controls-results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":run()

