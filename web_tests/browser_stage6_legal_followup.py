"""Legal-document UI: closed local preview, intercepted bot transport only.
No Telegram connection, no actual acceptance record or personal data."""
import json,os,uuid
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
PORT=int(os.environ.get("FD_LEGAL_TEST_PORT","8785"))
assert PORT in (8783,8785,8786)
ORIGIN=f"http://127.0.0.1:{PORT}"
OUT=ROOT/"evidence-stage6"/"legal-followup"
REV={"enabled":True,"terms_revision":"beta-2026-12-24-1-terms","privacy_revision":"beta-2026-12-24-1-privacy"}
DISABLED={"enabled":False,"terms_revision":None,"privacy_revision":None}

def main():
    isolated=(ROOT/".stage"/("stage6-legal-ui-"+uuid.uuid4().hex)).resolve()
    isolated.mkdir(parents=True)
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf")
    stage.PORT=PORT;stage.ORIGIN=ORIGIN;stage.OUT=OUT;stage.configure();qa.OUT=OUT
    OUT.mkdir(parents=True,exist_ok=True)
    app=preview.create_preview(path,"unexposed-legal-ui",lambda:None)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser,reduced=True)
        page=qa.setup_page(context);page.set_viewport_size({"width":390,"height":844});page.set_default_timeout(12000)
        config=dict(REV);sent=[]
        def legal(route):
            route.fulfill(status=200,content_type="application/json",body=json.dumps(config))
        def ready(route):
            route.fulfill(status=200,content_type="application/json",body=json.dumps({"configured":True,"mode":"bot"}))
        def start(route):
            sent.append(route.request.post_data_json)
            route.fulfill(status=200,content_type="application/json",body=json.dumps({"challenge":"synthetic-challenge-not-a-credential","code":"123456","telegram_url":"https://t.me/synthetic_qa_bot?start=synthetic","expires_in":300}))
        page.route("**/api/web/auth/legal",legal)
        page.route("**/api/web/auth/ready",ready)
        page.route("**/api/web/auth/bot/start",start)
        page.route("**/api/web/auth/bot/resume",lambda r:r.fulfill(status=410,body="{}"))
        page.route("**/api/web/auth/bot/poll",lambda r:r.fulfill(status=200,content_type="application/json",body='{"status":"pending"}'))
        page.goto(ORIGIN)
        expect(page.get_by_role("button",name="Войти через Telegram")).to_be_disabled()
        boxes=page.get_by_role("checkbox")
        expect(boxes).to_have_count(2)
        expect(boxes.nth(0)).not_to_be_checked()
        expect(boxes.nth(1)).not_to_be_checked()
        expect(boxes.nth(0)).to_be_enabled()
        page.get_by_role("link",name="пользовательское соглашение",exact=True).click()
        expect(page.get_by_role("heading",name="Пользовательское соглашение",exact=True)).to_be_visible()
        expect(page.get_by_text("Временная редакция",exact=False)).to_be_visible()
        assert page.evaluate("""()=>{const i=document.querySelector('.fd-legal-intro'),c=document.querySelector('.fd-legal-card'),f=document.querySelector('.fd-legal-footer');return c.getBoundingClientRect().top>=i.getBoundingClientRect().bottom-1&&getComputedStyle(f).position==='static'}""")
        qa.shot(page,"01-public-terms")
        page.get_by_role("link",name="Конфиденциальность",exact=True).click()
        expect(page.get_by_role("heading",name="Политика конфиденциальности",exact=True)).to_be_visible()
        qa.shot(page,"02-public-privacy")
        page.get_by_role("link",name="Назад ко входу").click()
        expect(boxes.nth(0)).not_to_be_checked();expect(boxes.nth(1)).not_to_be_checked()
        boxes.nth(0).check();expect(page.get_by_role("button",name="Войти через Telegram")).to_be_disabled()
        page.get_by_role("link",name="политикой конфиденциальности",exact=True).click()
        page.get_by_role("link",name="Назад ко входу").click()
        expect(boxes.nth(0)).to_be_checked();expect(boxes.nth(1)).not_to_be_checked()
        boxes.nth(1).check()
        expect(page.get_by_role("button",name="Войти через Telegram")).to_be_enabled()
        qa.shot(page,"03-independent-choices")
        page.get_by_role("button",name="Войти через Telegram").click()
        expect(page.get_by_text("Код подтверждения",exact=True)).to_be_visible()
        assert sent==[{"terms_accepted":True,"privacy_read":True,"terms_revision":REV["terms_revision"],"privacy_revision":REV["privacy_revision"]}],sent
        results["both_choices_exact_revision_body"]="PASS"
        page.reload()
        expect(boxes.nth(0)).not_to_be_checked();expect(boxes.nth(1)).not_to_be_checked()
        config.update({"terms_revision":"new-unpublished-version"})
        boxes.nth(0).check();boxes.nth(1).check()
        page.get_by_role("button",name="Войти через Telegram").click()
        expect(page.get_by_text("Документы обновляются. Вход временно недоступен.",exact=True).first).to_be_visible()
        assert len(sent)==1
        results["changed_revision_fail_closed"]="PASS"
        config.clear();config.update(DISABLED)
        page.reload();expect(boxes.nth(0)).to_be_disabled()
        expect(page.get_by_text("Временные документы закрытой беты",exact=False)).to_be_visible()
        page.get_by_role("button",name="Войти через Telegram").click()
        expect(page.get_by_text("Код подтверждения",exact=True)).to_be_visible()
        assert sent[-1]=={},sent
        results["disabled_old_login_no_acceptance"]="PASS"
        browser.close()
    (OUT/"legal-ui-results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False))
if __name__=="__main__":main()

