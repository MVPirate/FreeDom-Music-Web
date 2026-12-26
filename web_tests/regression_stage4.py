"""Retest four initial Stage4 failures on isolated preview, after owner interaction."""
import json,time
from urllib.parse import quote
from playwright.sync_api import sync_playwright
from web_stage.store import prepare,connect
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview

def main():
    stage.configure();stage.OUT.mkdir(exist_ok=True)
    path=prepare("stage4browser");app=preview.create_preview(path,"unexposed-stage4-regression",lambda:None)
    outcomes=[]
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser);page=qa.setup_page(context);page.set_default_timeout(12000);qa.auth(page)
        def queue():
            results=qa.get(page,"music/search?q=Studio")
            album=next(a for a in results["albums"] if a["title"]=="Studio Sessions")
            page.goto(stage.ORIGIN+"/album/"+quote(str(album["id"]),safe=""))
            page.locator(".music-row").first.wait_for();page.locator(".music-row .title-button").first.click()
            page.wait_for_function("()=>!document.querySelector('audio').paused")
            page.get_by_role("button",name="Очередь",exact=True).click()
            rows=page.locator(".fd-queue .fd-history-row")
            assert rows.count()>=3
            qa.shot(page,"queue-loaded")
            before=rows.first.inner_text();rows.nth(1).get_by_role("button",name="Выше",exact=True).click()
            assert rows.first.inner_text()!=before
            repeat=page.locator(".fd-queue").get_by_role("button",name="Повтор:",exact=False)
            old=repeat.inner_text();repeat.click();assert repeat.inner_text()!=old
            page.locator(".fd-queue").get_by_role("button",name="Закрыть",exact=True).click()
        def offline():
            page.goto(stage.ORIGIN);page.locator(".wave-title").wait_for()
            context.set_offline(True)
            try:
                assert not page.evaluate("()=>navigator.onLine")
                assert page.evaluate("()=>fetch('/api/web/auth/me',{cache:'no-store'}).then(()=>false,()=>true)")
            finally:context.set_offline(False)
            page.wait_for_function("()=>navigator.onLine")
            page.goto(stage.ORIGIN);page.locator(".wave-title").wait_for()
            assert qa.get(page,"auth/me")["id"]==1
        def reload():
            qa.play(page,"Black FlaG3");qa.nav(page,"Главная");page.wait_for_timeout(500);page.reload()
            page.locator(".wave-title").wait_for()
            assert page.locator("audio").evaluate("a=>a.paused")
            assert "Black FlaG3" in page.locator(".fd-player .fd-songmeta b").inner_text() and page.locator(".wave-title").inner_text()=="Моя волна"
        def expire():
            with connect(path) as db:db.execute("UPDATE web_sessions SET expires=0 WHERE uid=1")
            assert page.request.get(stage.ORIGIN+"/api/web/auth/me").status==401
            qa.auth(page);assert qa.get(page,"auth/me")["id"]==1
        for name,fn in [("queue reorder and repeat UI",queue),("50 offline and reconnect",offline),("51 restore paused on reload",reload),("56 session reauth",expire)]:
            qa.check(name,fn)
        context.close();browser.close()
    result={"scope":"targeted re-test of failures from previous actual final preview run","cases":qa.CASES,"browser_errors":qa.ERRORS}
    (stage.OUT/"browser-regression.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,default=lambda obj:type(obj).__name__),encoding="utf-8")
    initial=json.loads((stage.OUT/"browser-qa.json").read_text(encoding="utf-8"))
    byname={c["case"]:c for c in qa.CASES}
    for c in initial["cases"]:
        if c["case"] in byname:
            c["initial_status"]=c["status"];c["regression"]=byname[c["case"]]
            c["status"]=byname[c["case"]]["status"];c["ms"]=byname[c["case"]]["ms"]
            c["detail"]="Targeted rerun "+c["status"]+"; initial error: "+str(c["detail"])
    initial["regression_scope"]="Four previously failed scenarios independently rerun; historical transcript recovery remains labeled"
    (stage.OUT/"browser-qa.json").write_text(json.dumps(initial,ensure_ascii=False,indent=2),encoding="utf-8")
    if any(c["status"]=="fail" for c in qa.CASES):raise AssertionError("Targeted regression failures")
if __name__=="__main__":main()