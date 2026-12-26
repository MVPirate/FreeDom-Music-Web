"""Actual mobile player swipe events, isolated synthetic React + Chromium iPhone UA.
No direct store mutation or fake dispatched click; CDP touch + real mouse gestures.
"""
import json, os, uuid
from urllib.parse import quote
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare
from web_tests import browser_stage6_player_races as races,browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage6"/"followup-player-swipe"

def verify(v,m="assertion failed"):assert v,m
def player(p):return p.locator(".fd-player")
def full(p):return p.get_by_role("dialog",name="Расширенный плеер",exact=True)
def source(p):return races.read(p)["src"]
def same_audio(p):
    verify(p.evaluate("window.__swipeOriginalAudio===document.querySelector('audio')"),"audio element replaced")
    verify(p.locator("audio").count()==1)
    state=races.read(p);verify(not state["paused"] and not state["muted"] and state["contexts"]==0 and state["mediaSources"]==0,state)
def seek_start(p):
    races.invoke(p,"seekto",{"seekTime":1})
    p.wait_for_function("()=>{const a=document.querySelector('audio');return a.currentTime>=.9&&a.currentTime<3&&!a.paused}")
def drag(p,loc,dx,dy=0,touch=False,inspect=None):
    # A user starts the next drag in the fixed card viewport, not on the translated outgoing title.
    target=player(p).locator(".fd-song") if loc.evaluate("e=>e.classList.contains('fd-songmeta-open')") else loc
    box=target.bounding_box();verify(box,target)
    x=box["x"]+box["width"]/2;y=box["y"]+box["height"]/2
    if touch:
        cdp=p.context.new_cdp_session(p)
        try:
            def touch_at(a,b):return {"x":a,"y":b,"id":1}
            cdp.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[touch_at(x,y)]})
            try:
                for i in range(1,7):
                    cdp.send("Input.dispatchTouchEvent",{"type":"touchMove","touchPoints":[touch_at(x+dx*i/6,y+dy*i/6)]})
                if inspect:inspect()
            finally:cdp.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
        finally:cdp.detach()
    else:
        p.mouse.move(x,y);p.mouse.down()
        try:
            p.mouse.move(x+dx,y+dy,steps=6)
            if inspect:inspect()
        finally:p.mouse.up()
def hold(p,loc):
    box=loc.bounding_box();verify(box)
    cdp=p.context.new_cdp_session(p)
    try:
        cdp.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[{"x":box["x"]+box["width"]/2,"y":box["y"]+box["height"]/2,"id":1}]})
        try:p.wait_for_timeout(650)
        finally:cdp.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
    finally:cdp.detach()
def advance(p,old):
    p.wait_for_function("old=>{const a=document.querySelector('audio');return a.currentSrc!==old&&!a.paused&&a.readyState>=2&&a.currentTime>.035}",arg=old,timeout=12000)
    same_audio(p);return source(p)
def unchanged(p,before):
    p.wait_for_timeout(250);verify(source(p)==before,races.read(p));same_audio(p)
def start_album(p):
    album=next(a for a in qa.get(p,"music/search?q=Studio")["albums"] if a["title"]=="Studio Sessions")
    p.goto(stage.ORIGIN+"/album/"+quote(str(album["id"]),safe=""))
    rows=p.locator(".music-row .title-button,.favorite-row .favorite-play")
    rows.first.wait_for();verify(rows.count()>=3,"synthetic album should contain 3 tracks")
    rows.first.click();races.play(p)
    p.evaluate("window.__swipeOriginalAudio=document.querySelector('audio')")
    return source(p)
def run():
    os.environ["FM_STAGE6_PLAYER_FINAL"]="1";races.configure();OUT.mkdir(parents=True,exist_ok=True);qa.OUT=OUT
    isolated=(ROOT/".stage"/("stage6-swipe-"+uuid.uuid4().hex)).resolve();isolated.mkdir()
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5media");verify(path.is_relative_to(isolated))
    app=preview.create_preview(path,"unexposed-player-swipe",lambda:None,qa_admin=True)
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=races.create_context(browser,True);p=qa.setup_page(ctx);races.auth(p);first=start_album(p)
            title=player(p).locator(".fd-songmeta-open");expect(title).to_be_visible()
            def mini_left_right():
                def inspect_mini():
                    n=player(p).locator(".fd-swipe-mini-next");expect(n).to_be_visible();expect(n.locator("b")).to_have_text("Black FlaG3");verify(source(p)==first);verify(player(p).evaluate("e=>parseFloat(e.style.getPropertyValue('--fd-swipe-x'))")<-48);qa.shot(p,"mini-preview-held")
                drag(p,title,-75,touch=True,inspect=inspect_mini);second=advance(p,first);expect(full(p)).not_to_be_visible()
                # Previous button normally restarts a >3s track; a right swipe must
                # explicitly call move(-1) so it reaches the actual previous track.
                races.invoke(p,"seekto",{"seekTime":5})
                p.wait_for_function("()=>document.querySelector('audio').currentTime>=4.8")
                drag(p,title,75,touch=True);verify(advance(p,second)==first)
                expect(full(p)).not_to_be_visible()
                return {"first":first.split("/")[-1],"second":second.split("/")[-1],"same_native_audio":True}
            qa.check("Mini left advances and right goes to actual previous even at >3 s",mini_left_right,True)
            def edges():
                seek_start(p);drag(p,title,75);unchanged(p,first);expect(full(p)).not_to_be_visible()
                drag(p,title,-75);second=advance(p,first)
                drag(p,title,-75);third=advance(p,second)
                seek_start(p);drag(p,title,-75);unchanged(p,third);expect(full(p)).not_to_be_visible()
                drag(p,title,75);verify(advance(p,third)==second)
                return {"first_edge":"no-op","last_edge":"no-op"}
            qa.check("Ordinary queue edges are no-op and never pause or open full",edges,True)
            def nonroutes_and_tap():
                seek_start(p);before=source(p)
                # Same-button movement is a real click-producing drag on desktop-
                # class pointer events. It must not be interpreted as a mini tap.
                drag(p,title,18);unchanged(p,before);expect(full(p)).not_to_be_visible()
                drag(p,title,0,13);unchanged(p,before);expect(full(p)).not_to_be_visible()
                drag(p,title,0,30,touch=True);unchanged(p,before);expect(full(p)).not_to_be_visible()
                title.click();expect(full(p)).to_be_visible();unchanged(p,before)
                if not full(p).locator(".fd-large").is_visible():
                    full(p).get_by_role("button",name="Дополнительные действия",exact=True).click()
                    p.get_by_test_id("mobile-full-action-sheet").get_by_role("button",name="Текст песни",exact=True).click()
                expect(full(p).locator(".fd-large")).to_be_visible()
                return {"short_horizontal":True,"vertical_mouse":True,"vertical_touch":True,"tap":True}
            qa.check("Short and vertical drags do not route or open, ordinary tap still opens full",nonroutes_and_tap,True)
            def full_swipes():
                cover=full(p).locator(".fd-large");before=source(p);seek_start(p)
                def inspect_full():
                    n=cover.locator(".fd-swipe-art-next");expect(n).to_be_visible();expect(n.locator("span")).to_have_text("What Up Gangsta");verify(source(p)==before);verify(cover.evaluate("e=>parseFloat(e.style.getPropertyValue('--fd-swipe-x'))")<-48);qa.shot(p,"full-preview-held")
                drag(p,cover,-95,touch=True,inspect=inspect_full);new=advance(p,before);expect(full(p)).to_be_visible()
                expect(cover).to_be_visible()
                races.invoke(p,"seekto",{"seekTime":5});p.wait_for_function("()=>document.querySelector('audio').currentTime>=4.8")
                drag(p,cover,95,touch=True);verify(advance(p,new)==before);expect(full(p)).to_be_visible()
                drag(p,cover,0,16);unchanged(p,before);expect(full(p)).to_be_visible()
                full(p).get_by_role("button",name="Закрыть",exact=True).click()
                expect(full(p)).not_to_be_visible();same_audio(p)
                return {"native_element_unchanged":True}
            qa.check("Full album cover swipes both ways and stays full; vertical does not skip",full_swipes,True)
            def menu_paths():
                seek_start(p);before=source(p);panel=p.get_by_test_id("mobile-mini-action-sheet")
                hold(p,title);expect(panel).to_be_visible();expect(full(p)).not_to_be_visible()
                expect(panel.get_by_role("button",name="Диагностика воспроизведения",exact=True)).to_be_visible()
                panel.get_by_role("button",name="Закрыть меню",exact=True).click();expect(panel).to_have_count(0)
                title.click(button="right");expect(panel).to_be_visible()
                panel.get_by_role("button",name="Закрыть меню",exact=True).click();expect(panel).to_have_count(0)
                button=player(p).get_by_role("button",name="Действия воспроизведения",exact=True)
                title.focus()
                for _ in range(24):
                    p.keyboard.press("Tab")
                    if button.evaluate("e=>e===document.activeElement"):break
                verify(button.evaluate("e=>e===document.activeElement&&e.matches(':focus-visible')"),"menu not focus-visible")
                verify((button.bounding_box() or {}).get("width",0)>=44)
                p.keyboard.press("Enter");expect(panel).to_be_visible()
                panel.get_by_role("button",name="Закрыть меню",exact=True).click();expect(panel).to_have_count(0)
                unchanged(p,before);return {"long_press":True,"right_click":True,"keyboard_visible":True}
            qa.check("Long-press, right-click and keyboard keep diagnostic action accessible",menu_paths,True)
            ctx.close();browser.close()
    finally:
        (OUT/"browser-player-swipe.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"synthetic loopback actual pointer events; Chromium iPhone UA/desktop-class emulated input, not physical iPhone"},ensure_ascii=False,indent=2,default=str),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES))
        if qa.ERRORS or any(c["status"]=="fail" for c in qa.CASES):raise AssertionError("Mobile swipe regression")
if __name__=="__main__":run()
