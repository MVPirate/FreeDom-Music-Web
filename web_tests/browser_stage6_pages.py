"""Stage 6 mobile pages regression — isolated real synthetic database and loopback.

Run after integrated preview build: python -m web_tests.browser_stage6_pages.
The 872 large-library rows below are metadata-only synthetic fixtures, never
the owner's records or audio. Do not run simultaneously with port 8785 QA.
"""
import json
import sys
import uuid
import shutil
import subprocess
from pathlib import Path
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare,connect
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview

OUT=ROOT/"evidence-stage6"/"mobile-pages"
def visual_record(browser):
    """Short real UI walkthrough, no fake audio/video; record if recorder available."""
    folder=OUT/"video";folder.mkdir(exist_ok=True)
    ctx=qa.browser_context(browser)
    page=qa.setup_page(ctx);page.set_default_timeout(12000)
    page.set_viewport_size({"width":390,"height":844})
    film=qa.record_start(ctx,page)
    def frame(name):
        qa.shot(page,name)
        page.wait_for_timeout(650)
    page.goto(stage.ORIGIN)
    expect(page.locator(".login")).to_be_visible()
    frame("visual-01-mobile-login")
    page.get_by_text("Войти через Telegram",exact=True).click()
    page.get_by_role("link",name="Free",exact=True).click()
    page.locator(".wave-title").wait_for()
    nav=page.get_by_role("navigation",name="Основная навигация")
    nav.get_by_role("link",name="Медиатека",exact=True).click()
    frame("visual-02-library")
    page.get_by_role("tab",name="Любимые треки",exact=True).click()
    expect(page.locator(".favorite-library .favorite-row").first).to_be_visible()
    frame("visual-03-favorites")
    page.locator(".favorite-library .favorite-row").first.locator(".favorite-overflow").click()
    dialog=page.get_by_role("dialog",name="Действия с треком")
    frame("visual-04-track-sheet")
    dialog.get_by_role("button",name="Закрыть",exact=True).click()
    page.get_by_role("button",name="Импорт",exact=True).click()
    dialog=page.get_by_role("dialog",name="Импорт плейлиста",exact=True)
    expect(dialog).to_be_visible()
    frame("visual-05-import")
    dialog.get_by_role("button",name="Закрыть",exact=True).click()
    page.get_by_role("tab",name="Мои плейлисты",exact=True).click()
    expect(page.locator(".music-tile").first).to_be_visible()
    frame("visual-06-playlists")
    page.locator(".music-tile").first.click()
    expect(page.locator(".music-detail-page")).to_be_visible()
    frame("visual-07-playlist-detail")
    page.get_by_role("button",name="Назад",exact=True).click()
    page.get_by_role("tab",name="Альбомы",exact=True).click()
    if page.get_by_role("button",name="Мои",exact=True).is_visible():page.get_by_role("button",name="Мои",exact=True).click()
    expect(page.locator(".music-tile").first).to_be_visible()
    frame("visual-08-albums")
    page.locator(".music-tile").first.click()
    expect(page.locator(".music-detail-page")).to_be_visible()
    frame("visual-09-album-detail")
    page.get_by_role("button",name="Назад",exact=True).click()
    page.get_by_role("tab",name="Исполнители",exact=True).click()
    if page.get_by_role("button",name="Мои",exact=True).is_visible():page.get_by_role("button",name="Мои",exact=True).click()
    expect(page.locator(".music-tile").first).to_be_visible()
    frame("visual-10-artists")
    nav.get_by_role("link",name="Поиск",exact=True).click()
    frame("visual-11-search")
    search=page.get_by_role("searchbox",name="Поиск музыки")
    search.fill("Studio")
    expect(page.locator(".search-results .favorite-row").first).to_be_visible()
    frame("visual-12-search-results")
    page.get_by_role("tab",name="Исполнители",exact=True).click()
    page.locator(".search-results .music-tile").first.click()
    expect(page.locator(".music-detail-page")).to_be_visible()
    frame("visual-13-artist-detail")
    page.get_by_role("link",name="Профиль",exact=True).click()
    expect(page.locator(".account-page")).to_be_visible()
    frame("visual-14-profile")
    cdp,temp,frames,handler=film
    cdp.send("Page.stopScreencast")
    cdp.remove_listener("Page.screencastFrame",handler)
    ctx.close()
    if len(frames)>=30 and shutil.which("ffmpeg"):
        concat=temp/"frames.ffconcat"
        with concat.open("w",encoding="utf-8",newline="\n") as f:
            f.write("ffconcat version 1.0\n")
            for i,(image,t) in enumerate(frames):
                span=max(.001,frames[i+1][1]-t) if i+1<len(frames) else .7
                f.write("file '"+image.name+"'\nduration "+str(span)+"\n")
            f.write("file '"+frames[-1][0].name+"'\n")
        target=folder/"video3-mobile-navigation.mp4"
        subprocess.run([shutil.which("ffmpeg"),"-hide_banner","-loglevel","error","-y","-threads","2","-f","concat","-safe","0","-i",str(concat),"-filter_threads","2","-vf","fps=24,format=yuv420p","-c:v","libx264","-threads","2","-preset","veryfast","-crf","23","-movflags","+faststart",str(target)],check=True)
        result={"frames":len(frames),"captured_seconds":round(frames[-1][1]-frames[0][1],2),"bytes":target.stat().st_size,"audio_track":"none: visual navigation only, no playback or heard-audio claim","scope":"isolated synthetic Chromium 390x844"}
        if shutil.which("ffprobe"):
            result["probe"]=json.loads(subprocess.check_output([shutil.which("ffprobe"),"-v","error","-show_entries","format=duration,size:stream=codec_type,codec_name,width,height","-of","json",str(target)]))
        (folder/"video3-metrics.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
        print(result)
    else:
        print("Recorder incomplete:",len(frames),"raw frames; screenshots remain valid")
    assert not qa.ERRORS,qa.ERRORS
    print("Visual 14 screenshots completed.")
def main():
    stage.PORT=8785
    stage.ORIGIN="http://127.0.0.1:8785"
    stage.OUT=OUT
    stage.configure()
    qa.OUT=OUT
    OUT.mkdir(parents=True,exist_ok=True)
    isolated=(ROOT/".stage"/("stage6-pages-"+uuid.uuid4().hex)).resolve()
    isolated.mkdir(exist_ok=False)
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf")
    visual_only="--visual-only" in sys.argv
    if not visual_only:
      with connect(path) as db:
        db.executemany("INSERT INTO tracks(id,title,artist,status,duration) VALUES(?,?,?,'approved',?)",
            [(2000+i,f"Library QA {i+1:04d}","Synthetic collection",24) for i in range(872)])
        db.executemany("INSERT INTO likes(user_id,track_id,created_at) VALUES(1,?,?)",
            [(2000+i,"2025-01-01 00:00:00") for i in range(872)])
    app=preview.create_preview(path,"unexposed-stage6-pages",lambda:None,qa_admin=True)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        if visual_only:
            visual_record(browser);browser.close();return
        context=qa.browser_context(browser,reduced=True)
        page=qa.setup_page(context)
        page.set_viewport_size({"width":390,"height":844})
        page.set_default_timeout(12000)
        qa.auth(page)
        nav=page.get_by_role("navigation",name="Основная навигация")
        expect(nav).to_be_visible()
        expect(nav.get_by_role("link")).to_have_count(3)
        expect(page.locator(".library-page")).to_have_count(0)
        expect(page.locator(".shell-sidebar")).to_have_count(0)
        nav.get_by_role("link",name="Поиск",exact=True).click()
        search=page.get_by_role("searchbox",name="Поиск музыки")
        expect(search).to_be_visible()
        assert search.evaluate("e=>parseFloat(getComputedStyle(e).fontSize)")>=16
        search.focus()
        page.set_viewport_size({"width":390,"height":500})
        expect(page.locator(".shell-mobile.mobile-keyboard")).to_have_count(1)
        expect(nav).to_be_hidden()
        expect(search).to_be_focused()
        page.set_viewport_size({"width":390,"height":844})
        expect(page.locator(".shell-mobile.mobile-keyboard")).to_have_count(0)
        expect(nav).to_be_visible()
        expect(search).to_be_focused()
        results["synthetic keyboard-height resize hides dock and preserves search focus"]=True
        search.fill("Studio")
        search.press("Enter")
        expect(page.locator(".search-results .favorite-row").first).to_be_visible()
        page.get_by_role("tab",name="Исполнители",exact=True).click()
        tile=page.locator(".search-results .music-tile").first
        expect(tile).to_be_visible()
        tile.click()
        expect(page.locator(".music-detail-page")).to_be_visible()
        page.get_by_role("button",name="Назад",exact=True).click()
        expect(search).to_have_value("Studio")
        expect(page.get_by_role("tab",name="Исполнители",exact=True)).to_have_attribute("aria-selected","true")
        nav.get_by_role("link",name="Главная",exact=True).click()
        nav.get_by_role("link",name="Поиск",exact=True).click()
        expect(search).to_have_value("Studio")
        expect(page.get_by_role("tab",name="Исполнители",exact=True)).to_have_attribute("aria-selected","true")
        qa.shot(page,"search-results")
        page.get_by_role("button",name="Очистить поиск",exact=True).click()
        expect(page.locator(".recent-searches").get_by_role("button",name="Studio")).to_be_visible()
        page.locator(".recent-searches").get_by_role("button",name="Studio").click()
        expect(search).to_have_value("Studio")
        page.get_by_role("button",name="Очистить поиск",exact=True).click()
        expect(search).to_have_value("")
        if not page.locator(".recent-searches").is_visible():
            print("recents diagnostic after clear:",page.url,page.evaluate("sessionStorage.getItem('fd-recent-search-1')"),page.locator(".search-page").inner_text()[:250])
            qa.shot(page,"recents-clear-debug")
        page.locator(".recent-searches").get_by_role("button",name="Очистить",exact=True).click()
        expect(page.locator(".recent-searches")).to_have_count(0)
        results["search route, category and recent queries survive tab and detail returns"]=True

        for tid in (101,102,105):
            qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":"like"})
        expected=[]
        for offset in range(0,876,50):
            data=qa.get(page,f"data/library?category=likes&sort=recent&limit=50&offset={offset}")
            assert data["total"]==876,data["total"]
            expected.extend(item["title"] for item in data["items"])
        assert len(expected)==876 and len(set(expected))==876
        nav.get_by_role("link",name="Медиатека",exact=True).click()
        page.get_by_role("tab",name="Любимые треки",exact=True).click()
        rows=page.locator(".favorite-library .favorite-row")
        expect(rows.first).to_be_visible()
        assert rows.count()==50,rows.count()
        assert page.locator(".favorite-row .favorite-track-copy strong").all_text_contents()==expected[:50]
        # Actual request and infinite paging via sentinel, no click or fake mock.
        with page.expect_response(lambda r:"/api/web/data/library?" in r.url and "offset=50" in r.url and "category=likes" in r.url and r.ok):
            page.locator(".favorite-library .load-more").scroll_into_view_if_needed()
        expect(rows).to_have_count(100)
        for count in range(150,551,50):
            page.locator(".favorite-library .load-more").scroll_into_view_if_needed()
            expect(rows).to_have_count(count)
        assert page.locator(".favorite-row .favorite-track-copy strong").all_text_contents()==expected[:550]
        target=rows.nth(499)
        target.scroll_into_view_if_needed()
        page.wait_for_timeout(300)
        scroll=page.locator(".stage-scroll")
        before=scroll.evaluate("e=>e.scrollTop")
        assert before>10000,before
        nav.get_by_role("link",name="Главная",exact=True).click()
        nav.get_by_role("link",name="Поиск",exact=True).click()
        nav.get_by_role("link",name="Медиатека",exact=True).click()
        expect(rows).to_have_count(550)
        page.wait_for_function("(expected)=>Math.abs(document.querySelector('.stage-scroll').scrollTop-expected)<90",arg=before)
        assert target.is_visible()
        qa.shot(page,"large-library-500th-return")
        # Browser geometry on several small mobile screens.
        for w,h in ((320,568),(390,844),(430,932),(844,390)):
            page.set_viewport_size({"width":w,"height":h})
            target.scroll_into_view_if_needed()
            b=target.evaluate("""e=>{const p=e.querySelector('.favorite-play').getBoundingClientRect(),m=e.querySelector('.favorite-overflow').getBoundingClientRect(),r=e.getBoundingClientRect();return {w:r.width,right:r.right,doc:document.documentElement.scrollWidth,play:[p.width,p.height],menu:[m.width,m.height]}}""")
            assert min(b["play"])>=44 and min(b["menu"])>=44 and b["right"]<=w+1 and b["doc"]<=w+1,b
        page.set_viewport_size({"width":390,"height":844})
        # Test menu placement, inert background, closing without triggering playback.
        target.scroll_into_view_if_needed()
        target.locator(".favorite-overflow").click()
        dialog=page.get_by_role("dialog",name="Действия с треком")
        expect(dialog).to_be_visible()
        assert scroll.evaluate("e=>e.style.overflowY")=="hidden"
        assert not any(token in dialog.inner_text().lower() for token in ("возраст","18+","скачать","трейлер"))
        expect(dialog.get_by_role("link",name="К исполнителю")).to_be_visible()
        qa.shot(page,"large-library-sheet")
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        assert scroll.evaluate("e=>e.style.overflowY")!="hidden"
        # Finish actual 876 metadata item pagination and verify complete order.
        while rows.count()<876:
            old=rows.count()
            page.locator(".favorite-library .load-more").scroll_into_view_if_needed()
            expect(rows).to_have_count(min(old+50,876))
        assert page.locator(".favorite-row .favorite-track-copy strong").all_text_contents()==expected
        expect(page.get_by_text("Показано 876 из 876",exact=True)).to_be_visible()
        chosen=rows.filter(has=page.get_by_text("Black FlaG3",exact=True)).first
        chosen.locator(".favorite-play").click()
        expect(page.locator(".fd-songmeta b")).to_have_text("Black FlaG3")
        page.wait_for_function("""()=>{const a=document.querySelector('audio');return !!a&&!a.paused&&a.readyState>=2&&a.currentTime>.05&&a.currentSrc.includes('/102')}""",timeout=12000)
        results["selected playable row opens the actual synthetic source at correct position"]=True
        results["876 actual synthetic likes, paginated 50, original order, 500th row scroll restoration"]=True
        results["compact mobile sheet, 4 geometry sizes, modal background lock and Escape"]=True

        # Actual new isolated playlist and rearrange/remove via mobile compact sheet.
        p=qa.mutation(page,"data/playlists",body={"title":"Stage6 QA mobile "+uuid.uuid4().hex[:8],"request_id":uuid.uuid4().hex})
        pk="data/playlists/"+str(p["id"])
        qa.mutation(page,pk+"/tracks",body={"track_ids":[101,102,105],"version":p["version"]})
        page.goto(stage.ORIGIN+"/playlist/"+str(p["id"]))
        tracks=page.locator(".music-detail-page .favorite-row")
        expect(tracks).to_have_count(3)
        title=tracks.first.locator(".favorite-track-copy strong").inner_text()
        tracks.first.locator(".favorite-overflow").click()
        dialog.get_by_role("button",name="Ниже",exact=True).click()
        expect(tracks.nth(1).locator(".favorite-track-copy strong")).to_have_text(title)
        tracks.nth(1).locator(".favorite-overflow").click()
        dialog.get_by_role("button",name="Убрать из плейлиста",exact=True).click()
        expect(tracks).to_have_count(2)
        assert len(qa.get(page,pk)["tracks"])==2
        results["mobile playlist reorder and remove keep existing backend behavior"]=True

        # Access gate: owner-only diagnostics panel not visible in Free profile.
        page.get_by_role("link",name="Профиль",exact=True).click()
        expect(page.locator(".account-page")).to_be_visible()
        expect(page.locator(".playback-diagnostics")).to_have_count(0)
        qa.shot(page,"profile-free")
        results["no owner diagnostic control for normal Free profile"]=True
        context.close()
        admin=qa.browser_context(browser,reduced=True)
        page=qa.setup_page(admin);page.set_viewport_size({"width":390,"height":844})
        page.goto(stage.ORIGIN)
        page.get_by_text("Войти через Telegram",exact=True).click()
        page.get_by_role("link",name="QA admin (local only)",exact=True).click()
        page.locator(".wave-title").wait_for()
        assert qa.get(page,"auth/me")["rights"]["admin"] is True
        page.get_by_role("link",name="Профиль",exact=True).click()
        expect(page.locator(".playback-diagnostics").get_by_role("button",name="Воспроизведение",exact=True)).to_be_visible()
        page.locator(".playback-diagnostics").scroll_into_view_if_needed()
        qa.shot(page,"profile-admin-diagnostics-entry")
        results["owner profile diagnostic entry enabled"]=True
        admin.close()
        browser.close()
    assert not qa.ERRORS,qa.ERRORS
    (OUT/"browser-mobile-pages.json").write_text(json.dumps({"groups":results,"browser_errors":qa.ERRORS,"scope":"synthetic isolated real API, metadata only, Chromium viewport not physical iPhone"},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
