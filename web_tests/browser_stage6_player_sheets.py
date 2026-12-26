"""Mobile-only contextual player action sheets, actual React entry point.
Run after endurance, against the approved integrated build, using synthetic
loopback 8783 only. No user login/material or live service.
"""
import json, os
from playwright.sync_api import sync_playwright, expect
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage6_player_races as races, browser_stage4 as stage, browser_stage3 as qa, preview

OUT=ROOT/"evidence-stage6"/"followup-player-sheets"
def verify(v,m="assertion failed"):assert v,m
def sheet(page,kind):
    return page.get_by_test_id("mobile-"+kind+"-action-sheet")
def full(page):
    return page.get_by_role("dialog",name="Расширенный плеер",exact=True)
def mini_open(page,keyboard=False):
    if keyboard:
        button=page.get_by_role("button",name="Действия воспроизведения",exact=True)
        page.locator(".fd-songmeta-open").focus()
        for _ in range(24):
            page.keyboard.press("Tab")
            if button.evaluate("e=>e===document.activeElement"):break
        verify(button.evaluate("e=>e===document.activeElement&&e.matches(':focus-visible')"),"hidden mini menu must remain keyboard reachable")
        verify((button.bounding_box() or {}).get("width",0)>=44,"keyboard-focused menu must be visible")
        page.keyboard.press("Enter")
    else:
        page.locator(".fd-songmeta-open").click(button="right")
    panel=sheet(page,"mini");expect(panel).to_be_visible();return panel
def full_open(page):
    if not full(page).is_visible():page.locator(".fd-cover").click()
    full(page).get_by_role("button",name="Дополнительные действия",exact=True).click()
    panel=sheet(page,"full");expect(panel).to_be_visible();return panel
def visual_bounds(page,panel):
    # Measure after intentional slide-in: shell clips it while entering.
    panel.evaluate("async e=>{await Promise.all(e.getAnimations().map(a=>a.finished.catch(()=>{})))}")
    result=panel.evaluate("""e=>{const b=e.getBoundingClientRect(),shell=document.querySelector('.shell').getBoundingClientRect(),rows=[...e.querySelectorAll('.fd-sheet-action')],sc=e.querySelector('.fd-sheet-scroll');return {
        x:b.x,y:b.y,right:b.right,bottom:b.bottom,width:b.width,height:b.height,shellBottom:shell.bottom,docWidth:document.documentElement.scrollWidth,
        innerWidth:innerWidth,minButton:Math.min(...rows.map(x=>x.getBoundingClientRect().height)),icons:rows.every(x=>!!x.querySelector('.fd-sheet-action-icon svg')),
        overflow:e.scrollWidth-e.clientWidth,scrollOverflow:sc.scrollWidth-sc.clientWidth,scrollHeight:sc.scrollHeight,scrollClient:sc.clientHeight
    }}""")
    verify(result["x"]>=-1 and result["y"]>=-1 and result["right"]<=result["innerWidth"]+1 and result["bottom"]<=result["shellBottom"]+1,result)
    verify(result["docWidth"]<=result["innerWidth"]+1 and result["overflow"]<=1 and result["scrollOverflow"]<=1,result)
    verify(result["minButton"]>=44 and result["icons"],result)
    return result
def current_clip(page):
    # Prevent a genuine 24s synthetic ended from confounding unrelated UI groups.
    races.invoke(page,"seekto",{"seekTime":1})
    page.wait_for_function("()=>{const a=document.querySelector('audio');return a.currentTime>=.9&&a.currentTime<3&&!a.paused}")
    return races.read(page)["src"]
def same_source(page,source):
    a=races.read(page);verify(a["src"]==source and not a["paused"],a)
def run():
    os.environ["FM_STAGE6_PLAYER_FINAL"]="1";races.configure();OUT.mkdir(parents=True,exist_ok=True);qa.OUT=OUT
    path=prepare("stage5media");app=preview.create_preview(path,"unexposed-player-sheets",lambda:None,qa_admin=True)
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=races.create_context(browser,True);p=qa.setup_page(ctx);races.auth(p)
            p.locator(".main-listen").click();races.play(p)
            def mini():
                source=current_clip(p);panel=mini_open(p)
                verify(panel.get_by_role("button",name="Очередь",exact=True).count()==1)
                verify(panel.get_by_role("button",name="История",exact=True).count()==1)
                verify(panel.get_by_role("button",name="Диагностика воспроизведения",exact=True).count()==1)
                verify(panel.get_by_role("button",name="Восстановить звук",exact=True).count()==1)
                verify(panel.locator(".fd-sheet-track-copy strong").text_content()==races.read(p)["title"])
                result=visual_bounds(p,panel);qa.shot(p,"390-mini-menu")
                p.locator(".fd-action-sheet-scrim").click(position={"x":4,"y":4});expect(panel).to_have_count(0);same_source(p,source)
                return result
            qa.check("390 mini: real track, four actions, icon rows, safe sheet and outside dismissal",mini,True)
            def keyboard():
                source=current_clip(p);panel=mini_open(p,keyboard=True)
                p.wait_for_function("()=>document.activeElement?.getAttribute('aria-label')==='Закрыть меню'")
                p.keyboard.press("Shift+Tab")
                verify(panel.evaluate("e=>e.contains(document.activeElement)"))
                p.keyboard.press("Escape");expect(panel).to_have_count(0);same_source(p,source)
                panel=mini_open(p)
                handle=panel.locator(".fd-sheet-drag-zone");b=handle.bounding_box();verify(b)
                p.mouse.move(b["x"]+b["width"]/2,b["y"]+b["height"]/2);p.mouse.down()
                p.mouse.move(b["x"]+b["width"]/2,b["y"]+b["height"]/2+95,steps=6);p.mouse.up()
                expect(panel).to_have_count(0);same_source(p,source)
            qa.check("Focus remains inside, Escape and swipe handle dismiss without stopping playback",keyboard,True)
            def mini_actions():
                source=current_clip(p);panel=mini_open(p);panel.get_by_role("button",name="Очередь",exact=True).click();expect(panel).to_have_count(0)
                queue=p.locator(".fd-queue");expect(queue).to_be_visible();queue.get_by_role("button",name="Закрыть",exact=True).click()
                panel=mini_open(p);panel.get_by_role("button",name="История",exact=True).click();expect(panel).to_have_count(0)
                history=p.locator(".fd-history:not(.fd-queue)");expect(history).to_be_visible();history.get_by_role("button",name="Закрыть",exact=True).click()
                panel=mini_open(p);panel.get_by_role("button",name="Диагностика воспроизведения",exact=True).click()
                diag=p.get_by_role("dialog",name="Диагностика воспроизведения");expect(diag).to_be_visible();diag.get_by_role("button",name="Закрыть диагностику",exact=True).click();same_source(p,source)
            qa.check("Mini actions open queue/history/diagnostics and close sheet",mini_actions)
            def full_actions():
                source=current_clip(p);panel=full_open(p)
                verify(panel.locator(".fd-sheet-action").count()==7)
                result=visual_bounds(p,panel);qa.shot(p,"390-full-menu")
                for current,nextmode in (("нет","трек"),("трек","очередь"),("очередь","нет")):
                    panel.get_by_role("button",name="Повтор: "+current,exact=True).click()
                    expect(panel.get_by_role("button",name="Повтор: "+nextmode,exact=True)).to_be_visible()
                panel.get_by_role("button",name="Текст песни",exact=True).click();expect(panel).to_have_count(0)
                same_source(p,source);expect(full(p)).to_be_visible()
                return result
            qa.check("Full menu: seven owner actions, repeat state and lyrics callback preserved",full_actions,True)
            def narrow():
                after=[]
                for width,height in ((320,568),(844,390)):
                    p.set_viewport_size({"width":width,"height":height});p.wait_for_timeout(200)
                    source=current_clip(p);panel=full_open(p);result=visual_bounds(p,panel)
                    panel.get_by_role("button",name="Восстановить звук",exact=True).scroll_into_view_if_needed()
                    expect(panel.get_by_role("button",name="Восстановить звук",exact=True)).to_be_visible()
                    qa.shot(p,f"{width}x{height}-full-menu")
                    panel.get_by_role("button",name="Закрыть меню",exact=True).click();expect(panel).to_have_count(0);same_source(p,source)
                    after.append(result)
                p.set_viewport_size({"width":390,"height":844});return after
            qa.check("320 portrait and landscape: internal scroll, no clipping or horizontal overflow",narrow)
            def free_eq():
                source=current_clip(p);panel=full_open(p);verify(panel.get_by_text("Premium",exact=True).count()==1)
                panel.get_by_role("button",name="Эквалайзер",exact=True).click();expect(panel).to_have_count(0)
                p.wait_for_url("**/premium");same_source(p,source)
            qa.check("Free equalizer action remains Premium gate",free_eq)
            ctx.close()
            ctx=races.create_context(browser,True);p=qa.setup_page(ctx);races.auth(p,False,"Premium");p.locator(".main-listen").click();races.play(p)
            def premium_eq():
                before=races.read(p)["src"];panel=full_open(p)
                verify(panel.get_by_role("button",name="Диагностика воспроизведения",exact=True).count()==0)
                verify(panel.get_by_role("button",name="Восстановить звук",exact=True).count()==0)
                panel.get_by_role("button",name="Эквалайзер",exact=True).click();expect(panel).to_have_count(0)
                expect(p.locator(".fd-eq")).to_be_visible();same_source(p,before)
                p.locator(".fd-eq").get_by_role("button",name="Закрыть",exact=True).click()
            qa.check("Premium equalizer opens real panel, non-owner diagnostics remain hidden",premium_eq,True)
            ctx.close()
            ctx=races.create_context(browser,False);p=qa.setup_page(ctx);races.auth(p,False);p.locator(".main-listen").click();races.play(p)
            def desktop():
                p.locator(".fd-cover").click();full(p).get_by_role("button",name="Дополнительные действия",exact=True).click()
                old=full(p).locator(".fd-menu");expect(old).to_be_visible()
                verify(p.locator(".fd-player-action-sheet").count()==0)
                verify(old.get_by_role("button",name="Очередь",exact=True).count()==1)
                qa.shot(p,"desktop-original-menu")
            qa.check("Desktop keeps original context menu branch",desktop,True)
            ctx.close();browser.close()
    finally:
        (OUT/"browser-player-sheets.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"synthetic loopback actual React mobile/desktop viewport; no physical iPhone proof"},ensure_ascii=False,indent=2,default=str),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES))
        if qa.ERRORS or any(c["status"]=="fail" for c in qa.CASES):raise AssertionError("Mobile player sheets regression")
if __name__=="__main__":run()
