"""Follow-up iPhone music/playlist/profile context QA.
Run only after the stage6 endurance finishes and the isolated followup is built.
This harness reserves loopback 8785, creates an entirely synthetic SQLite DB,
and mocks a single rights record only to verify disclosure UI. No owner data,
external requests, live VPS, or shell/player changes.
"""
import json
import uuid
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview

OUT=ROOT/"evidence-stage6"/"iphone-context-followup"
def main():
    stage.PORT=8785
    stage.ORIGIN="http://127.0.0.1:8785"
    stage.OUT=OUT
    stage.configure()
    qa.OUT=OUT
    OUT.mkdir(parents=True,exist_ok=True)
    isolated=(ROOT/".stage"/("iphone-context-"+uuid.uuid4().hex)).resolve()
    isolated.mkdir(parents=True,exist_ok=False)
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf")
    app=preview.create_preview(path,"unexposed-iphone-context",lambda:None)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser,reduced=True)
        page=qa.setup_page(context);page.set_viewport_size({"width":390,"height":844});page.set_default_timeout(12000)
        qa.auth(page)
        nav=page.get_by_role("navigation",name="Основная навигация")
        nav.get_by_role("link",name="Поиск",exact=True).click()
        search=page.get_by_role("searchbox",name="Поиск музыки")
        search.focus()
        assert search.evaluate("""e=>getComputedStyle(e).outlineStyle==="none"&&e.name==="music-search-query"&&e.autocomplete==="off"&&e.inputMode==="search"&&!e.spellcheck""")
        assert page.locator(".mobile-search-form").evaluate("e=>getComputedStyle(e).boxShadow!=='none'")
        qa.shot(page,"context-search-single-focus")
        results["search exposes one visible focus ring and query-specific keyboard attributes"]=True
        nav.get_by_role("link",name="Медиатека",exact=True).click()
        page.get_by_role("tab",name="Любимые треки",exact=True).click()
        row=page.locator(".favorite-library .favorite-row").first
        expect(row).to_be_visible()
        row.locator(".favorite-overflow").click()
        dialog=page.get_by_role("dialog",name="Действия с треком")
        expect(dialog).to_be_visible()
        for label in ("Воспроизвести следующим","Добавить в очередь","Добавить в плейлист","Убрать из любимых","Выбрать трек"):
            b=dialog.get_by_role("button",name=label,exact=True)
            expect(b).to_be_visible()
            assert b.bounding_box()["height"]>=44
        expect(dialog.get_by_role("link",name="К исполнителю",exact=True)).to_be_visible()
        box=dialog.bounding_box()
        assert box["x"]>=8 and box["x"]+box["width"]<=382 and box["y"]+box["height"]<=838,box
        assert page.locator(".stage-scroll").evaluate("e=>e.style.overflowY")=="hidden"
        qa.shot(page,"context-track-sheet")
        # A real pointer gesture is confined to the handle; close button remains
        # for keyboard/assistive input, body remains natively scrollable.
        handle=dialog.locator(".fd-context-grab").bounding_box()
        x=handle["x"]+handle["width"]/2;y=handle["y"]+handle["height"]/2
        page.mouse.move(x,y);page.mouse.down();page.mouse.move(x,y+76,steps=6);page.mouse.up()
        expect(dialog).to_have_count(0)
        assert page.locator(".stage-scroll").evaluate("e=>e.style.overflowY")!="hidden"
        row.locator(".favorite-overflow").click();expect(dialog).to_be_visible()
        dialog.get_by_role("button",name="Закрыть",exact=True).click();expect(dialog).to_have_count(0)
        results["track sheet real actions, 44px targets, floating bounds, scroll lock, drag and close"]=True
        page.get_by_role("tab",name="Мои плейлисты",exact=True).click()
        page.locator(".music-tile").first.click()
        expect(page.locator(".music-detail-page")).to_be_visible()
        overflow=page.get_by_role("button",name="Действия с плейлистом",exact=True)
        expect(overflow).to_be_visible()
        overflow.click()
        playlist_sheet=page.get_by_role("dialog",name="Действия с плейлистом")
        expect(playlist_sheet).to_be_visible()
        for name in ("Добавить треки","Редактировать","Копировать","Удалить"):
            expect(playlist_sheet.get_by_role("button",name=name,exact=True)).to_be_visible()
        qa.shot(page,"context-playlist-sheet")
        playlist_sheet.get_by_role("button",name="Редактировать",exact=True).click()
        editor=page.get_by_role("dialog",name="Редактировать плейлист",exact=True)
        expect(editor).to_be_visible();editor.get_by_role("button",name="Закрыть",exact=True).click()
        overflow.click();playlist_sheet.get_by_role("button",name="Добавить треки",exact=True).click()
        add=page.get_by_role("dialog",name="Добавить треки",exact=True)
        expect(add).to_be_visible();add.get_by_role("button",name="Закрыть",exact=True).click()
        # Destructive destination remains explicitly confirmation-gated.
        overflow.click()
        page.once("dialog",lambda d:d.dismiss())
        playlist_sheet.get_by_role("button",name="Удалить",exact=True).click()
        expect(page.locator(".music-detail-page")).to_be_visible()
        expect(overflow).to_be_visible()
        # Desktop controls remain separate; no forced mobile menu.
        page.set_viewport_size({"width":1440,"height":900})
        expect(page.get_by_role("button",name="Редактировать",exact=True)).to_be_visible()
        expect(page.get_by_role("button",name="Копировать",exact=True)).to_be_visible()
        expect(overflow).to_have_count(0)
        page.set_viewport_size({"width":390,"height":844})
        results["playlist menu opens existing editor/chooser, delete retains confirmation, desktop actions unchanged"]=True
        rights_text="Synthetic license evidence, original text preserved"
        page.route("**/api/web/music/credits",lambda r:r.fulfill(status=200,json={"items":[{"id":101,"title":"QA rights fixture","artist":"Synthetic","rights_reference":rights_text,"links":[{"kind":"license","url":"https://example.invalid/license"}]}]}))
        page.get_by_role("link",name="Профиль",exact=True).click()
        expect(page.locator(".account-page")).to_be_visible()
        consent=page.get_by_role("switch",name="Персонализация рекомендаций",exact=True)
        history=page.get_by_role("switch",name="Сохранять историю прослушиваний",exact=True)
        for ctrl,path_,prior in ((consent,"consent",qa.get(page,"auth/me")["rights"]["consent"]),(history,"data/history/privacy",qa.get(page,"data/history/privacy")["enabled"])):
            expect(ctrl).to_be_enabled()
            with page.expect_response(lambda r:r.url.endswith("/api/web/"+path_) and r.request.method=="PUT" and r.ok):
                ctrl.click()
            if prior:expect(ctrl).not_to_be_checked()
            else:expect(ctrl).to_be_checked()
            expect(ctrl).to_be_enabled()
            with page.expect_response(lambda r:r.url.endswith("/api/web/"+path_) and r.request.method=="PUT" and r.ok):
                ctrl.click()
            if prior:expect(ctrl).to_be_checked()
            else:expect(ctrl).not_to_be_checked()
        page.locator(".profile-privacy").scroll_into_view_if_needed()
        qa.shot(page,"context-profile-switches")
        expect(page.get_by_role("link",name="Пользовательское соглашение",exact=True)).to_be_visible()
        expect(page.get_by_role("link",name="Политика конфиденциальности",exact=True)).to_be_visible()
        details=page.locator(".profile-credits")
        expect(details).to_be_visible()
        assert not details.evaluate("e=>e.open")
        expect(details.get_by_text(rights_text,exact=True)).not_to_be_visible()
        details.locator("summary").click()
        expect(details.get_by_text(rights_text,exact=True)).to_be_visible()
        expect(details.get_by_role("link",name="Лицензия",exact=True)).to_have_attribute("href","https://example.invalid/license")
        details.locator("summary").click()
        assert not details.evaluate("e=>e.open")
        results["native preference switches update and restore synthetic account; legal links and complete rights disclosure"]=True
        context.close();browser.close()
    assert not qa.ERRORS,qa.ERRORS
    (OUT/"context-followup.json").write_text(json.dumps({"groups":results,"browser_errors":qa.ERRORS,"scope":"synthetic localhost browser, no physical iPhone or actual rights records"},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
