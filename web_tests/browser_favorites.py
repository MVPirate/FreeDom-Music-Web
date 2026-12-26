"""Focused compact Favorites/browser regression; synthetic loopback only.

Run after building the preview dist: python -m web_tests.browser_favorites
No owner data, external network, production endpoint, or browser profile.
"""
import base64
import json
from urllib.parse import urlparse, parse_qs

from playwright.sync_api import sync_playwright, expect
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage4 as stage, browser_stage3 as qa, preview

IDS=(101,102,105)
TITLES=("wannadancewithme","Black FlaG3","Long title with wide glyphs Wfj")
def main():
    stage.PORT=8786
    stage.ORIGIN=f"http://127.0.0.1:{stage.PORT}"
    stage.configure()
    output=ROOT/"evidence-stage5"/"favorites-hotfix"
    output.mkdir(parents=True,exist_ok=True);qa.OUT=output
    path=prepare("stage5browser")  # allowlisted synthetic DB only
    app=preview.create_preview(path,"unexposed-favorites-ui-qa",lambda:None)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser)
        page=qa.setup_page(context)
        page.set_viewport_size({"width":390,"height":844})
        qa.auth(page)
        original=qa.get(page,"data/reactions")["reactions"]
        fixture_title={t["id"]:t["title"] for t in qa.get(page,"music/search?q=Studio&limit=100")["tracks"]}
        # Keep test state bounded to three synthetic IDs; restore reactions afterwards.
        try:
            for tid in IDS:
                qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":"neutral"})
            for tid in IDS:
                qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":"like"})
            expected=qa.get(page,"data/library?category=likes&sort=recent&limit=100")
            expected_ids=[t["id"] for t in expected["items"]]
            assert expected_ids.index(105)<expected_ids.index(102)<expected_ids.index(101),expected_ids
            title={t["id"]:t["title"] for t in expected["items"]}
            # Controlled cover and availability fixtures, in browser only. One valid PNG,
            # one 404; never use external images or the user's real catalog.
            good=stage.ORIGIN+"/assets/favorite-qa-good.png"
            broken=stage.ORIGIN+"/assets/favorite-qa-missing.png"
            page.route(good,lambda r:r.fulfill(status=200,content_type="image/png",body=(ROOT/"web/public/assets/fd-icon-192.png").read_bytes()))
            page.route(broken,lambda r:r.fulfill(status=404,content_type="text/plain",body="missing"))
            def library(route):
                req=route.request
                response=route.fetch()
                if not response.ok or parse_qs(urlparse(req.url).query).get("category")!=["likes"]:
                    route.fulfill(response=response)
                    return
                data=response.json()
                for t in data["items"]:
                    if t["id"]==101:t["cover"]=good
                    if t["id"]==102:t["cover"]=broken
                    if t["id"]==105:t["playable"]=False
                route.fulfill(response=response,json=data)
            page.route("**/api/web/data/library?*",library)
            page.goto(stage.ORIGIN+"/library?section=likes")
            favorites=page.locator(".favorite-library")
            expect(favorites.get_by_role("heading",name="Мне нравится")).to_be_visible()
            expect(favorites.locator(".favorite-row").first).to_be_visible()
            assert favorites.get_by_label("Сортировка").input_value()=="recent"
            def row(tid):
                return favorites.locator(".favorite-row").filter(has_text=title[tid]).first
            rows=favorites.locator(".favorite-row .favorite-track-copy strong").all_text_contents()
            assert rows.index(title[105])<rows.index(title[102])<rows.index(title[101]),rows
            row(101).scroll_into_view_if_needed()
            img=row(101).locator("img")
            expect(img).to_have_attribute("loading","lazy")
            expect(img).to_be_visible()
            row(102).scroll_into_view_if_needed()
            expect(row(102).locator(".favorite-cover .album-art svg")).to_be_visible()
            expect(row(105).locator(".favorite-play")).to_be_disabled()
            expect(row(105).get_by_text("Нет доступного аудио")).to_be_visible()
            results["latest first, unavailable, lazy cover and 404 fallback"]=True
            qa.shot(page,"favorites-mobile")
            for width in (320,390,430,768,1440):
                page.set_viewport_size({"width":width,"height":844})
                row(101).scroll_into_view_if_needed()
                bounds=row(101).evaluate("""e=>{const p=e.querySelector('.favorite-play').getBoundingClientRect(),m=e.querySelector('.favorite-overflow').getBoundingClientRect(),c=e.querySelector('.favorite-cover').getBoundingClientRect(),r=e.getBoundingClientRect();return {play:[p.width,p.height],menu:[m.width,m.height],cover:[c.width,c.height],row:r.width,right:r.right,viewport:innerWidth,overflow:e.scrollWidth-e.clientWidth,doc:document.documentElement.scrollWidth}}""")
                assert min(bounds["play"])>=44 and min(bounds["menu"])>=44 and min(bounds["cover"])>=50,bounds
                assert bounds["overflow"]<=1 and bounds["right"]<=width+1 and bounds["doc"]<=width+1,bounds
            results["320-1440 px touch targets and overflow"]=True
            page.set_viewport_size({"width":390,"height":844})
            before=page.locator(".fd-songmeta b").inner_text()
            row(105).get_by_role("button",name="Действия: "+title[105]).click()
            sheet=page.get_by_role("dialog",name="Действия с треком")
            expect(sheet).to_be_visible()
            assert page.locator(".fd-songmeta b").inner_text()==before
            expect(sheet.get_by_role("button",name="Воспроизвести следующим")).to_be_disabled()
            expect(sheet.get_by_role("button",name="Добавить в очередь")).to_be_disabled()
            qa.shot(page,"favorites-overflow-sheet")
            text=sheet.inner_text().lower()
            assert not any(term in text for term in ("возраст","18+","скачать","загрузить","трейлер","поделиться")),text
            box=sheet.bounding_box()
            assert abs(box["y"]+box["height"]-844)<3,box
            page.set_viewport_size({"width":390,"height":520})
            scroll=sheet.locator(".dialog-body").evaluate("e=>({height:e.clientHeight,scroll:e.scrollHeight,overflow:getComputedStyle(e).overflowY})")
            assert scroll["scroll"]>=scroll["height"] and scroll["overflow"]=="auto",scroll
            page.keyboard.press("Escape")
            expect(sheet).to_have_count(0)
            results["sheet safe bottom, real availability, no autoplay/fake actions, Escape"]=True
            page.set_viewport_size({"width":390,"height":844})
            row(101).locator(".favorite-play").click()
            expect(page.locator(".fd-songmeta b")).to_have_text(title[101])
            row(102).get_by_role("button",name="Действия: "+title[102]).click()
            expect(sheet.get_by_role("button",name="Воспроизвести следующим")).to_be_enabled()
            sheet.get_by_role("button",name="Воспроизвести следующим").click()
            expect(sheet).to_have_count(0)
            expect(page.locator(".fd-songmeta b")).to_have_text(title[101])
            row(102).get_by_role("button",name="Действия: "+title[102]).click()
            sheet.get_by_role("button",name="Добавить в плейлист").click()
            expect(page.get_by_role("dialog").filter(has_text="Добавить в плейлист")).to_be_visible()
            add_dialog=page.locator("dialog[open]").filter(has_text="Добавить в плейлист")
            expect(add_dialog).to_be_visible()
            page.keyboard.press("Escape")
            expect(add_dialog).to_have_count(0)
            results["whole-row play, next and add to playlist real dialogs"]=True
            search=favorites.get_by_role("searchbox",name="Поиск в любимых треках")
            search.fill(title[102])
            expect(favorites.locator(".favorite-row")).to_have_count(1)
            expect(row(102)).to_be_visible()
            favorites.get_by_role("button",name="Очистить поиск в любимых").click()
            expect(row(101)).to_be_visible()
            favorites.get_by_label("Сортировка").select_option("title")
            expect(favorites.get_by_label("Сортировка")).to_have_value("title")
            row(102).get_by_role("button",name="Действия: "+title[102]).click()
            sheet.get_by_role("button",name="Убрать из любимых").click()
            expect(row(102)).to_have_count(0)
            assert qa.get(page,"data/reactions")["reactions"].get(str(102),"neutral")=="neutral"
            results["favorite search, sort, removal reflected by server"]=True
            assert not qa.ERRORS,qa.ERRORS
        finally:
            for tid in IDS:
                qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":original.get(str(tid),"neutral")})
            context.close()
            browser.close()
    (output/"browser-favorites.json").write_text(json.dumps({"groups":results,"browser_errors":qa.ERRORS,"scope":"synthetic loopback UI, controlled cover responses"},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":
    main()
