"""Owner Home embedded library migration regression, synthetic local preview only."""
import json
from playwright.sync_api import sync_playwright,expect
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage5"/"home-compact-hotfix"
IDS=(101,102,105)
def verify(value,message="assertion failed"):assert value,message
def main():
    stage.PORT=8786;stage.ORIGIN="http://127.0.0.1:8786";stage.OUT=OUT;stage.configure();qa.OUT=OUT;OUT.mkdir(parents=True,exist_ok=True)
    path=prepare("stage5browser");app=preview.create_preview(path,"unexposed-home-compact",lambda:None,qa_admin=True)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser);page=qa.setup_page(context);page.set_viewport_size({"width":390,"height":844})
        page.goto(stage.ORIGIN);page.locator(".login").wait_for()
        page.get_by_text("Войти через Telegram",exact=True).click()
        page.get_by_role("link",name="QA admin (local only)",exact=True).click()
        page.locator(".wave-title").wait_for()
        me=qa.get(page,"auth/me");verify(me["id"]==9 and me["rights"]["admin"] is True)
        original=qa.get(page,"data/reactions")["reactions"]
        try:
            for tid in IDS:qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":"neutral"})
            for tid in IDS:qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":"like"})
            expected=qa.get(page,"data/library?category=likes&sort=recent&limit=100")["items"]
            names={t["id"]:t["title"] for t in expected}
            # Actual old saved layout, not a direct /library?section=likes deep link.
            page.evaluate("()=>sessionStorage.setItem('fd-library-ui-9',JSON.stringify({cat:'tracks',query:'',sort:'recent'}))")
            page.goto(stage.ORIGIN+"/",wait_until="domcontentloaded")
            verify(page.url==stage.ORIGIN+"/")
            page.locator(".wave-title").wait_for()
            lib=page.locator(".scroll-library")
            expect(lib.get_by_role("heading",name="Мне нравится",exact=True)).to_be_visible(timeout=12000)
            expect(lib.locator(".favorite-row").first).to_be_visible()
            row=lib.locator(".favorite-row").filter(has_text=names[102]).first
            rows=lib.locator(".favorite-row .favorite-track-copy strong").all_text_contents()
            verify(rows.index(names[105])<rows.index(names[102])<rows.index(names[101]))
            verify(lib.get_by_label("Сортировка").input_value()=="recent")
            row.scroll_into_view_if_needed();qa.shot(page,"home-migrated-favorites")
            results["actual Home old storage migrates to newest compact Favorites"]=True
            def compact(which):
                item=lib.locator(".favorite-row").first;expect(item).to_be_visible();item.scroll_into_view_if_needed()
                bounds=item.evaluate("""e=>{let b=e.getBoundingClientRect(),p=e.querySelector('.favorite-play').getBoundingClientRect(),m=e.querySelector('.favorite-overflow').getBoundingClientRect();return {width:b.width,right:b.right,doc:document.documentElement.scrollWidth,overflow:e.scrollWidth-e.clientWidth,play:[p.width,p.height],menu:[m.width,m.height]}}""")
                verify(bounds["right"]<=391 and bounds["doc"]<=391 and bounds["overflow"]<=1 and min(bounds["play"])>=44 and min(bounds["menu"])>=44,bounds)
                qa.shot(page,"home-"+which)
                return item
            def sheet(item):
                before=page.locator(".fd-songmeta b").inner_text()
                item.locator(".favorite-overflow").click()
                dialog=page.get_by_role("dialog",name="Действия с треком")
                expect(dialog).to_be_visible()
                text=dialog.inner_text().lower()
                verify(not any(x in text for x in ("возраст","18+","скачать","загрузить","трейлер","видеоклип")),text)
                verify(page.locator(".fd-songmeta b").inner_text()==before,"menu must not autoplay")
                qa.shot(page,"home-compact-sheet")
                page.keyboard.press("Escape");expect(dialog).to_have_count(0)
            sheet(compact("favorites"))
            results["compact Favorites menu has no fake controls/autoplay"]=True
            lib.get_by_role("tab",name="Треки",exact=True).click()
            expect(lib.get_by_role("tab",name="Треки",exact=True)).to_have_attribute("aria-selected","true")
            sheet(compact("tracks"))
            page.reload();page.locator(".wave-title").wait_for();lib=page.locator(".scroll-library")
            expect(lib.get_by_role("tab",name="Треки",exact=True)).to_have_attribute("aria-selected","true")
            compact("tracks-reloaded")
            results["explicit Tracks remains compact and retained after reload"]=True
            # Deliberately disliked one synthetic fixture only; verify compact menu.
            qa.mutation(page,"data/reactions/102","PUT",{"reaction":"dislike"})
            lib.get_by_role("tab",name="Дизлайки",exact=True).click()
            expect(lib.get_by_role("tab",name="Дизлайки",exact=True)).to_have_attribute("aria-selected","true")
            item=lib.locator(".favorite-row").filter(has_text=names[102]).first;expect(item).to_be_visible()
            compact("dislikes");sheet(item)
            page.reload();page.locator(".wave-title").wait_for();lib=page.locator(".scroll-library")
            expect(lib.get_by_role("tab",name="Дизлайки",exact=True)).to_have_attribute("aria-selected","true")
            compact("dislikes-reloaded")
            results["explicit Dislikes remains compact and retained after reload"]=True
            verify(not qa.ERRORS,qa.ERRORS)
        finally:
            for tid in IDS:qa.mutation(page,f"data/reactions/{tid}","PUT",{"reaction":original.get(str(tid),"neutral")})
            context.close();browser.close()
    (OUT/"browser-home-compact.json").write_text(json.dumps({"groups":results,"browser_errors":qa.ERRORS,"scope":"synthetic loopback actual Home, old stored UI state, responsive Chromium only"},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":main()