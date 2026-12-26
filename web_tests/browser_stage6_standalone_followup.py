"""Standalone followup: fixed shell, inner scroll, minimum scale, legal navigation.

Run only after integrated build and after endurance is released.
Synthetic QA account + synthetic metadata; no user screenshots/data.
DOM gesture events check the guard, not a physical Apple pinch gesture.
"""
import json,os,uuid
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare,connect
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
PORT=int(os.environ.get("FD_STANDALONE_TEST_PORT","8785"))
assert PORT in (8783,8785,8786)
ORIGIN=f"http://127.0.0.1:{PORT}"
OUT=ROOT/"evidence-stage6"/"standalone-followup"

def geometry(page):
    return page.evaluate("""()=>['.fd-mobile-header','.fd-player','.fd-tide-nav'].map(sel=>{
      const r=document.querySelector(sel).getBoundingClientRect();return [r.x,r.y,r.width,r.height]})""")
def same(a,b):
    assert all(abs(n-m)<=1 for row,other in zip(a,b) for n,m in zip(row,other)),(a,b)
def main():
    isolated=(ROOT/".stage"/("stage6-standalone-"+uuid.uuid4().hex)).resolve();isolated.mkdir(parents=True)
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf")
    with connect(path) as db:
        db.executemany("INSERT INTO tracks(id,title,artist,status,duration) VALUES(?,?,?,'approved',?)",[(6000+i,f"Scroll QA {i+1:03d}","Synthetic collection",24) for i in range(60)])
        db.executemany("INSERT INTO likes(user_id,track_id,created_at) VALUES(1,?,?)",[(6000+i,"2025-01-01 00:00:00") for i in range(60)])
    stage.PORT=PORT;stage.ORIGIN=ORIGIN;stage.OUT=OUT;stage.configure();qa.OUT=OUT;OUT.mkdir(parents=True,exist_ok=True)
    app=preview.create_preview(path,"unexposed-standalone-followup",lambda:None)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser,reduced=True)
        context.add_init_script("""Object.defineProperty(navigator,'standalone',{get:()=>true});
          const v=window.visualViewport;if(v){const real=Object.getOwnPropertyDescriptor(VisualViewport.prototype,'height').get;
             Object.defineProperty(v,'height',{get:()=>window.__fdQAVV??real.call(v)});
          }""")
        page=qa.setup_page(context);page.set_viewport_size({"width":390,"height":844});page.set_default_timeout(12000);qa.auth(page)
        expect(page.locator("html.fd-standalone-shell-lock")).to_have_count(1)
        expect(page.locator("body.fd-standalone-shell-lock")).to_have_count(1)
        original_meta=page.locator('meta[name=viewport]').get_attribute("content")
        assert "minimum-scale=1" in original_meta and "maximum-scale" not in original_meta and "user-scalable=no" not in original_meta
        assert page.evaluate("getComputedStyle(document.body).position")== "fixed"
        assert page.evaluate("getComputedStyle(document.documentElement).overscrollBehavior")== "none"
        page.add_style_tag(content=":root{--fd-safe-top:47px!important;--fd-safe-bottom:34px!important;--fd-safe-left:0px!important;--fd-safe-right:0px!important}")
        nav=page.get_by_role("navigation",name="Основная навигация")
        nav.get_by_role("link",name="Поиск",exact=True).click()
        page.get_by_role("searchbox",name="Поиск музыки").fill("Black FlaG3")
        page.get_by_role("button",name="Слушать Black FlaG3 — Studio 01",exact=True).click()
        page.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.readyState>=2&&a.currentTime>.05}")
        ordinary=page.locator("audio").evaluate("a=>a.currentSrc")
        nav.get_by_role("link",name="Главная",exact=True).click()
        expect(page.get_by_role("button",name="Моя волна",exact=True)).to_be_visible()
        expect(page.locator(".wave-title.song-title")).to_have_count(0)
        assert page.locator("audio").evaluate("a=>a.currentSrc")==ordinary
        page.get_by_role("button",name="Волна 2.0, настройки Волны",exact=True).click()
        expect(page.get_by_role("heading",name="Настройки Волны")).to_be_visible()
        page.get_by_role("button",name="Закрыть настройки Волны").click()
        assert page.locator("audio").evaluate("a=>a.currentSrc")==ordinary
        qa.shot(page,"home-ordinary-stays-wave-cta")
        page.get_by_role("button",name="Моя волна",exact=True).click()
        page.wait_for_function("""()=>{const a=document.querySelector('audio');return a&&a.readyState>=2&&!a.paused&&a.currentTime>.2}""",timeout=20000)
        expect(page.locator(".wave-title.song-title")).to_be_visible()
        expect(page.get_by_role("button",name="Моя волна",exact=True)).to_have_count(0)
        results["ordinary_track_keeps_wave_cta_then_wave_owns_home"]=True
        page.evaluate("window.__fdQAAudio=document.querySelector('audio')")
        d0=geometry(page)
        page.evaluate("window.__fdQAVV=innerHeight-55;visualViewport.dispatchEvent(new Event('resize'))")
        page.wait_for_function("document.querySelector('.fd-tide-nav').getBoundingClientRect().bottom<=innerHeight-55+1")
        d1=geometry(page);assert d1[2][1]+d1[2][3]<=789+1,d1
        qa.shot(page,"visible-dock-55px-shorter")
        page.evaluate("window.__fdQAVV=null;visualViewport.dispatchEvent(new Event('resize'))")
        page.wait_for_timeout(100);same(d0,geometry(page))
        results["visible_dock_clamped_and_restored"]=True
        nav.get_by_role("link",name="Медиатека",exact=True).click()
        page.get_by_role("tab",name="Любимые треки",exact=True).click()
        expect(page.locator(".favorite-row").first).to_be_visible(timeout=12000)
        before=geometry(page)
        scroll=page.locator(".stage-scroll")
        scroll.evaluate("e=>e.scrollTo(0,600)")
        page.wait_for_function("document.querySelector('.stage-scroll').scrollTop>100")
        page.evaluate("window.scrollTo(100,300)")
        assert page.evaluate("scrollY===0&&scrollX===0")
        same(before,geometry(page))
        assert page.evaluate("getComputedStyle(document.querySelector('.stage-scroll')).overscrollBehavior")== "none"
        results["fixed_header_dock_content_scroll"]=before
        qa.shot(page,"fixed-shell-library-scrolled")
        # No global touch-action block: horizontal category rail remains usable.
        tabs=page.locator(".music-tabs").first
        if tabs.evaluate("e=>e.scrollWidth>e.clientWidth"):
            tabs.evaluate("e=>e.scrollLeft=80")
            assert tabs.evaluate("e=>e.scrollLeft")>0
        # DOM synthetic events verify adapter behavior, not WebKit compositor.
        guards=page.evaluate("""()=>{
          function emit(type,props={}){const e=new Event(type,{bubbles:true,cancelable:true});
          for(const [k,v] of Object.entries(props))Object.defineProperty(e,k,{value:v});document.dispatchEvent(e);return e.defaultPrevented}
          emit('gesturestart');const down=emit('gesturechange',{scale:.65}),up=emit('gesturechange',{scale:1.5});emit('gestureend');
          let one=emit('touchstart',{touches:[{screenX:0,screenY:0}]});let scroll=emit('touchmove',{touches:[{screenX:0,screenY:30}]});
          emit('touchstart',{touches:[{screenX:0,screenY:0},{screenX:100,screenY:0}]});
          let small=emit('touchmove',{touches:[{screenX:0,screenY:0},{screenX:60,screenY:0}]});
          let large=emit('touchmove',{touches:[{screenX:0,screenY:0},{screenX:140,screenY:0}]});
          emit('touchend',{touches:[{screenX:0,screenY:0}]});
          let after=emit('touchmove',{touches:[{screenX:0,screenY:20}]});
          return {down,up,one,scroll,small,large,after}
        }""")
        assert guards=={"down":True,"up":False,"one":False,"scroll":False,"small":True,"large":False,"after":False},guards
        results["synthetic_gesture_guard"]=guards
        nav.get_by_role("link",name="Поиск",exact=True).click()
        field=page.get_by_role("searchbox",name="Поиск музыки")
        field.fill("Studio")
        page.evaluate("window.__fdQAVV=innerHeight-280;visualViewport.dispatchEvent(new Event('resize'))")
        expect(page.locator(".mobile-keyboard")).to_be_visible();expect(nav).to_be_hidden()
        expect(field).to_be_visible()
        field.blur();expect(nav).to_be_hidden()
        page.evaluate("window.__fdQAVV=null;visualViewport.dispatchEvent(new Event('resize'))")
        expect(nav).to_be_visible();expect(field).to_have_value("Studio")
        assert page.evaluate("window.__fdQAAudio===document.querySelector('audio')")
        results["keyboard_and_player_identity"]=True
        page.get_by_role("link",name="Профиль",exact=True).click()
        page.get_by_role("link",name="Пользовательское соглашение",exact=True).click()
        expect(page.get_by_role("heading",name="Пользовательское соглашение",exact=True)).to_be_visible()
        expect(nav).to_have_count(0)
        page.get_by_role("link",name="Конфиденциальность",exact=True).click()
        expect(page.get_by_role("heading",name="Политика конфиденциальности",exact=True)).to_be_visible()
        page.keyboard.press("Home")
        page.get_by_role("button",name="Назад",exact=True).click()
        expect(page.locator(".account-page")).to_be_visible()
        assert page.url==ORIGIN+"/profile"
        assert page.evaluate("window.__fdQAAudio===document.querySelector('audio')")
        results["legal_profile_query_routes_and_back"]=True
        page.goto(ORIGIN+"/profile?legal=privacy");expect(page.get_by_role("heading",name="Политика конфиденциальности",exact=True)).to_be_visible()
        assert page.request.get(ORIGIN+"/profile?legal=privacy").ok
        results["legal_direct_reload"]=True
        page.set_viewport_size({"width":1440,"height":900})
        expect(page.locator(".shell-sidebar")).to_be_visible()
        expect(page.locator("html.fd-standalone-shell-lock")).to_have_count(0)
        assert "minimum-scale" not in page.locator('meta[name=viewport]').get_attribute("content")
        results["desktop_lock_removed"]=True
        context.close()
        # A normal mobile tab, not installed, must keep its original viewport.
        normal=qa.browser_context(browser,reduced=True);normal_page=qa.setup_page(normal)
        normal_page.set_viewport_size({"width":390,"height":844});qa.auth(normal_page)
        expect(normal_page.locator(".shell-mobile")).to_be_visible()
        expect(normal_page.locator("html.fd-standalone-shell-lock")).to_have_count(0)
        assert "minimum-scale" not in normal_page.locator('meta[name=viewport]').get_attribute("content")
        results["normal_mobile_tab_unchanged"]=True
        normal.close();browser.close()
    assert not qa.ERRORS,qa.ERRORS
    (OUT/"browser-standalone-followup.json").write_text(json.dumps({"scope":"Chromium standalone and synthetic DOM gestures; not actual iPhone compositor","results":results,"errors":qa.ERRORS},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
