"""Stage 6 keyboard shrink and Wave Settings close, final integrated local build."""
import json,uuid
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage6"/"mobile-shell"
def main():
    stage.PORT=8786;stage.ORIGIN="http://127.0.0.1:8786";stage.OUT=OUT;stage.configure();qa.OUT=OUT
    isolated=(ROOT/".stage"/("stage6-mobile-keyboard-"+uuid.uuid4().hex)).resolve();isolated.mkdir()
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf");assert path.is_relative_to(isolated)
    app=preview.create_preview(path,"unexposed-keyboard-qa",lambda:None)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser,reduced=True);page=qa.setup_page(context);page.set_viewport_size({"width":390,"height":844});qa.auth(page)
        nav=page.get_by_role("navigation",name="Основная навигация")
        nav.get_by_role("link",name="Поиск",exact=True).click()
        field=page.get_by_role("searchbox",name="Поиск музыки")
        field.focus();field.fill("Studio")
        page.set_viewport_size({"width":390,"height":500})
        expect(page.locator(".shell-mobile.mobile-keyboard")).to_be_visible()
        expect(nav).to_be_hidden();expect(field).to_be_focused();expect(field).to_be_visible()
        before=page.evaluate("({innerHeight,height:visualViewport.height})")
        qa.shot(page,"keyboard-synthetic-shrink")
        field.blur();expect(nav).to_be_hidden()
        page.set_viewport_size({"width":390,"height":844})
        expect(nav).to_be_visible();expect(page.locator(".mobile-keyboard")).to_have_count(0)
        expect(field).to_have_value("Studio")
        results["layout_and_visual_viewport_shrink"]=before
        results["blur_stays_hidden_until_restore"]=True
        nav.get_by_role("link",name="Главная",exact=True).click()
        page.get_by_role("button",name="Волна 2.0, настройки Волны",exact=True).click()
        close=page.get_by_role("button",name="Закрыть настройки Волны")
        expect(close).to_be_visible();close.click();expect(page.locator(".wave-settings-dialog")).to_have_count(0)
        results["wave_settings_close_visible"]=True
        page.set_viewport_size({"width":844,"height":390})
        page.add_style_tag(content=":root{--fd-safe-left:44px!important;--fd-safe-right:44px!important}")
        nav.get_by_role("link",name="Медиатека",exact=True).click()
        header=page.locator(".fd-mobile-header");expect(header).to_be_visible()
        x=header.locator(".brand").bounding_box()["x"]
        assert abs(x-58)<2,x
        results["one_horizontal_safe_inset"]=x
        assert not qa.ERRORS,qa.ERRORS
        context.close();browser.close()
    (OUT/"browser-mobile-keyboard.json").write_text(json.dumps({"scope":"Chromium synthetic viewport shrink, not actual iPhone keyboard; final integrated build","results":results,"errors":qa.ERRORS},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False))
if __name__=="__main__":main()
