"""Retest two Stage5 version-correct UI selectors; no production or broader rerun."""
import json
from playwright.sync_api import sync_playwright
from web_stage.store import prepare
from web_tests import browser_stage5 as ext,browser_stage4 as stage,browser_stage3 as qa,preview
def main():
    ext.configure();path=prepare("stage5browser");app=preview.create_preview(path,"unexposed-stage5-retest",lambda:None,wave_v2_preview=True,connect_enabled=True)
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run"])
        a=qa.browser_context(browser);b=qa.browser_context(browser);c=qa.browser_context(browser)
        p=qa.setup_page(a);peer=qa.setup_page(b);tester=qa.setup_page(c);qa.auth(p);qa.auth(peer)
        qa.mutation(p,"connect/state",body={"track_id":101,"position":7.0,"context":"library","playing":True,"seq":1})
        def connect():
            qa.nav(peer,"Профиль")
            peer.get_by_role("heading",name="FreeDom Connect Preview",exact=True).wait_for()
            qa.shot(peer,"stage5-connect")
            buttons=peer.get_by_role("button",name="Продолжить на этом устройстве",exact=True)
            buttons.first.click()
            peer.wait_for_function("()=>document.querySelector('.fd-songmeta b')?.textContent?.includes('everybodysgonnawannadancewithme')")
            assert peer.locator("audio").evaluate("a=>a.paused")
        qa.check("S5-C09 continue on explicit UI action paused",connect)
        ext.profile(tester,"Wave V2 tester",8)
        def mood():
            tester.get_by_role("button",name="Настройки Волны",exact=True).click()
            dialog=tester.locator("dialog.wave-settings-dialog[open]");dialog.wait_for()
            dialog.get_by_text("Волна 2.0",exact=False).first.wait_for()
            qa.shot(tester,"stage5-wave-moods")
            # V2 choice exposes actual mood controls.
            dialog.get_by_text("Волна 2.0",exact=False).first.click()
            dialog.get_by_role("button",name="Спокойное",exact=True).click()
            qa.shot(tester,"stage5-wave-mood-selected")
        qa.check("S5-U02 Wave settings and mood selection UI",mood)
        a.close();b.close();c.close();browser.close()
    out=ext.OUT/"browser-extension.json";result=json.loads(out.read_text(encoding="utf-8"))
    byname={x["case"]:x for x in qa.CASES}
    for item in result["cases"]:
        if item["case"] in byname:
            item["initial_status"]=item["status"];item["regression"]=byname[item["case"]]
            item["status"]=byname[item["case"]]["status"];item["detail"]="Targeted rerun after selector correction; initial: "+str(item["detail"])
    out.write_text(json.dumps(result,ensure_ascii=False,indent=2,default=lambda x:type(x).__name__),encoding="utf-8")
    (ext.OUT/"browser-extension-retest.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS},ensure_ascii=False,indent=2,default=lambda x:type(x).__name__),encoding="utf-8")
    if any(x["status"]=="fail" for x in qa.CASES):raise AssertionError("Targeted UI failure")
if __name__=="__main__":main()