"""Stage 6 mobile shell, Tide and player UI acceptance in isolated loopback Chromium.
Uses synthetic accounts only. No physical iPhone, network or audio-output claim.
Optional FD_MOBILE_TEST_DIST points to an independently built local preview.
"""
import json, os, uuid
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
import web_stage
from web_stage import ROOT, local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage, browser_stage3 as qa, preview
import web_stage.app as stage_app

PORT=8786
ORIGIN=f"http://127.0.0.1:{PORT}"
OUT=ROOT/"evidence-stage6"/"mobile-shell"
SIZES=[(320,568),(375,812),(390,844),(430,932),(440,956),(844,390),(950,450)]
def verify(value,message): assert value,message
def mobile_nav(page): return page.get_by_role("navigation",name="Основная навигация")
def tab(page,name): return mobile_nav(page).get_by_role("link",name=name,exact=True)
def box(locator):
    value=locator.bounding_box()
    assert value is not None
    return value
def check_lens(page,active):
    nav=mobile_nav(page)
    expect(nav).to_be_visible()
    expect(nav.locator("a")).to_have_count(3)
    expect(nav.locator("a[aria-current=page]")).to_have_text(active)
    page.wait_for_function("""()=>{const l=document.querySelector('.fd-tide-lens').getBoundingClientRect();
      const a=document.querySelector('.fd-tide-nav a[aria-current=page]').getBoundingClientRect();
      return Math.abs((l.left+l.width/2)-(a.left+a.width/2))<3}""")
    expect(nav.locator("feImage")).to_have_count(2)
    for link in nav.locator("a").all():
        b=box(link);verify(min(b["width"],b["height"])>=44,b)
    return {"nav":box(nav),"lens":box(nav.locator(".fd-tide-lens"))}
def check_bounds(page,w,h):
    verify(page.evaluate("document.documentElement.scrollWidth <= innerWidth+1"),"horizontal overflow")
    nav=box(mobile_nav(page));verify(nav["x"]>=0 and nav["x"]+nav["width"]<=w+1 and nav["y"]+nav["height"]<=h+1,nav)
    player=page.locator(".fd-player")
    if player.is_visible():
        p=box(player);verify(p["y"]+p["height"]<=nav["y"]+1,p);verify(p["x"]>=0 and p["x"]+p["width"]<=w+1,p)
    return {"nav":nav,"player":box(player) if player.is_visible() else None}
def main():
    isolated=(ROOT/".stage"/("stage6-mobile-"+uuid.uuid4().hex)).resolve();isolated.mkdir()
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf")
    assert path.is_relative_to(isolated)
    if os.getenv("FD_MOBILE_TEST_DIST"):
        dist_root=Path(os.environ["FD_MOBILE_TEST_DIST"]).resolve()
        assert dist_root.is_relative_to(ROOT/".stage") and (dist_root/"web"/"dist"/"index.html").is_file()
        stage_app.ROOT=dist_root
    stage.PORT=PORT;stage.ORIGIN=ORIGIN;stage.OUT=OUT;stage.configure();qa.OUT=OUT
    OUT.mkdir(parents=True,exist_ok=True)
    results={}
    app=preview.create_preview(path,"unexposed-stage6-mobile",lambda:None,qa_admin=True)
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser)
        page=qa.setup_page(context);page.set_default_timeout(12000)
        page.goto(ORIGIN);page.locator(".login").wait_for()
        page.get_by_text("Войти через Telegram",exact=True).click()
        page.get_by_role("link",name="QA admin (local only)",exact=True).click()
        page.locator(".wave-title").wait_for()
        assert qa.get(page,"auth/me")["id"]==9
        # Desktop home keeps the established sidebar + embedded library
        expect(page.locator(".shell-sidebar")).to_be_visible()
        expect(page.locator(".music-header")).to_be_visible()
        expect(page.locator(".scroll-library")).to_have_count(1)
        expect(mobile_nav(page)).to_have_count(0)
        expect(page.locator(".fd-player")).to_be_visible()
        desktop={"sidebar":box(page.locator(".shell-sidebar")),"header":box(page.locator(".music-header")),"player":box(page.locator(".fd-player"))}
        verify(abs(desktop["sidebar"]["width"]-224)<=1,desktop)
        verify(abs(desktop["header"]["height"]-80)<=1,desktop)
        verify(abs(desktop["player"]["height"]-90)<=2,desktop)
        qa.shot(page,"desktop-1440-home");results["desktop"]=desktop
        # The same audio node survives layout/tab changes.
        page.evaluate("window.__mobileQaAudio=document.querySelector('audio')")
        page.set_viewport_size({"width":390,"height":844})
        expect(page.locator(".shell-mobile")).to_be_visible()
        expect(page.locator(".shell-sidebar")).to_have_count(0)
        expect(page.locator(".music-header")).to_have_count(0)
        expect(page.locator(".scroll-library")).to_have_count(0)
        expect(page.locator(".fd-player")).to_be_hidden()
        verify(page.evaluate("window.__mobileQaAudio===document.querySelector('audio')"),"audio node replaced on layout")
        results["idle-home"]=check_lens(page,"Главная")
        qa.shot(page,"mobile-390-home-idle"); mobile_nav(page).screenshot(path=str(OUT/"screens"/"tide-lens-home-closeup.png")); film=qa.record_start(context,page); page.wait_for_timeout(1500)
        # Search is separate, retains query after main navigation.
        tab(page,"Поиск").click()
        expect(page.get_by_role("searchbox",name="Поиск музыки")).to_be_visible()
        page.get_by_role("searchbox",name="Поиск музыки").fill("Studio")
        page.wait_for_timeout(500)
        results["search"]=check_lens(page,"Поиск");qa.shot(page,"mobile-390-search"); mobile_nav(page).screenshot(path=str(OUT/"screens"/"tide-lens-search-closeup.png")); page.wait_for_timeout(1500)
        tab(page,"Медиатека").click()
        expect(page.locator(".library-page")).to_be_visible()
        expect(page.locator(".wave-home")).to_have_count(0)
        results["library"]=check_lens(page,"Медиатека");qa.shot(page,"mobile-390-library"); mobile_nav(page).screenshot(path=str(OUT/"screens"/"tide-lens-library-closeup.png")); page.wait_for_timeout(1500)
        tab(page,"Поиск").click()
        expect(page.get_by_role("searchbox",name="Поиск музыки")).to_have_value("Studio")
        tab(page,"Главная").click()
        expect(page.locator(".wave-home")).to_be_visible()
        page.get_by_role("button",name="Моя волна",exact=True).click()
        page.wait_for_function("""()=>{const a=document.querySelector('audio');return a && a.readyState>=2 && !a.paused && a.currentTime>.2}""",timeout=20000)
        expect(page.locator(".fd-player.has-track")).to_be_visible()
        verify(page.evaluate("window.__mobileQaAudio===document.querySelector('audio')"),"audio node replaced while navigating")
        results["playing-home"]=check_bounds(page,390,844);qa.shot(page,"mobile-390-home-playing"); page.wait_for_timeout(2200)
        # Title opens the one fullscreen player, transport is independent.
        mini=page.locator(".fd-player")
        expect(mini.get_by_role("button",name="Лайк",exact=True)).to_be_visible()
        mini.get_by_role("button",name="Воспроизведение",exact=True).click()
        page.wait_for_function("document.querySelector('audio').paused")
        expect(page.locator(".fd-full")).to_have_count(0)
        mini.get_by_role("button",name="Воспроизведение",exact=True).click()
        page.wait_for_function("!document.querySelector('audio').paused")
        mini.get_by_role("button",name="Открыть плеер",exact=True).click()
        full=page.get_by_role("dialog",name="Расширенный плеер")
        expect(full).to_be_visible()
        expect(mobile_nav(page)).to_be_hidden();expect(mini).to_be_hidden()
        visible=full.locator(".fd-transport button:visible")
        assert [b.get_attribute("aria-label") for b in visible.all()]==["Дизлайк","Предыдущий трек","Воспроизведение","Следующий трек","Лайк"]
        qa.shot(page,"mobile-390-full"); page.wait_for_timeout(1800)
        full.get_by_role("button",name="Дополнительные действия").click()
        expect(full.get_by_role("button",name="Очередь",exact=True)).to_be_visible()
        expect(full.get_by_role("button",name="История",exact=True)).to_be_visible()
        expect(full.get_by_role("button",name="Текст песни",exact=True)).to_be_visible()
        qa.shot(page,"mobile-390-full-menu"); page.wait_for_timeout(1500); page.locator(".fd-menu-scrim").click(position={"x":5,"y":5}); expect(full.locator(".fd-menu")).to_have_count(0); results["navigation-video"]=qa.record_finish(film); (OUT/"freedom-web-stage3-demo.mp4").replace(OUT/"mobile-navigation.mp4")
        full.get_by_role("button",name="Закрыть",exact=True).click()
        expect(mini).to_be_visible()
        verify(page.evaluate("window.__mobileQaAudio===document.querySelector('audio')"),"audio owner replaced in full")
        results["full-player-five-controls"]=True
        # Geometry across portrait and landscape, safe area CSS variables.
        for w,h in SIZES:
            page.set_viewport_size({"width":w,"height":h})
            expect(page.locator(".shell-mobile")).to_be_visible()
            page.wait_for_timeout(100)
            result=check_bounds(page,w,h);result["lens"]=check_lens(page,"Главная")
            qa.shot(page,f"mobile-{w}x{h}-home")
            page.locator(".fd-player .fd-cover").click();expect(full).to_be_visible()
            verify(page.evaluate("""()=>{const e=document.querySelector('.fd-fullbody'),c=e.querySelector('.fd-transport');return c.scrollWidth<=c.clientWidth+1&&e.scrollWidth<=e.clientWidth+1}"""),f"full overflow at {w}x{h}")
            qa.shot(page,f"mobile-{w}x{h}-full")
            full.get_by_role("button",name="Закрыть",exact=True).click()
            results[f"{w}x{h}"]=result
        # Synthetic notch safe-area stresses same CSS; actual iOS remains untested.
        page.set_viewport_size({"width":390,"height":844})
        page.add_style_tag(content=":root{--fd-safe-top:47px!important;--fd-safe-bottom:34px!important;--fd-safe-left:0px!important;--fd-safe-right:0px!important}")
        page.wait_for_timeout(200)
        result=check_bounds(page,390,844)
        verify(result["nav"]["y"]+result["nav"]["height"]<=844-34,result)
        qa.shot(page,"mobile-390-notch-safe")
        results["synthetic-safe-area"]=result
        page.get_by_role("link",name="Профиль",exact=True).click();expect(page.locator(".account-page")).to_be_visible();expect(mobile_nav(page)).to_have_count(0);expect(mini).to_be_hidden()
        qa.shot(page,"mobile-390-profile");page.get_by_role("button",name="Назад",exact=True).click();expect(mobile_nav(page)).to_be_visible()
        verify(page.evaluate("window.__mobileQaAudio===document.querySelector('audio')"),"audio owner replaced in profile")
        results["profile-back"]=True
        page.set_viewport_size({"width":1440,"height":900})
        expect(page.locator(".shell-sidebar")).to_be_visible()
        expect(mobile_nav(page)).to_have_count(0);expect(mini).to_be_visible()
        verify(page.evaluate("window.__mobileQaAudio===document.querySelector('audio')"),"audio owner replaced on desktop")
        qa.shot(page,"desktop-1440-playing")
        verify(not qa.ERRORS,qa.ERRORS)
        context.close();browser.close()
    (OUT/"browser-mobile-shell.json").write_text(json.dumps({"scope":"isolated synthetic Chromium responsive; no physical iPhone or audible verification","results":results,"errors":qa.ERRORS},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
