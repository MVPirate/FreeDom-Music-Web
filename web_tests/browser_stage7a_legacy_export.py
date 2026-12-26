"""Loopback actual search UI with independently exported synthetic provider cards."""
import hashlib,json,os
from pathlib import Path
from unittest.mock import patch
from playwright.sync_api import sync_playwright,expect
from web_stage import ROOT
from web_stage.login import Telegram
from web_stage.store import prepare
from web_tests import preview,provider
from web_tests.browser_stage7a_search import serve,navigate_search,ORIGIN,PORT

OUT=ROOT/"evidence-stage7a"
FIXTURES=OUT/"legacy-export-fixtures"
SNAP="34e336016486436585d7571438bcdf3ee33ef0323a017919b5f9377f656cd20c"
INDEX="0ed6c55db2712c65a8cd920fba804f20477f7460208715f8bfd9f293965d671b"
Q="\u041a\u0438\u043d\u043e \u0421\u043f\u043e\u043a\u043e\u0439\u043d\u0430\u044f \u043d\u043e\u0447\u044c"
ARTIST="\u041a\u0438\u043d\u043e"
TITLE="\u0421\u043f\u043e\u043a\u043e\u0439\u043d\u0430\u044f \u043d\u043e\u0447\u044c"

def fixture(provider_name,count):
    # Synthetic IDs, titles and artist independently persisted as export
    # documents; not callback-generated on each query, not source evidence.
    cards=[dict(source_id=f"fixture-{i:03d}",title=TITLE if i==0 else TITLE+" (QA "+str(i)+")",artists=[ARTIST],duration_ms=23456+i,explicit=False) for i in range(count)]
    raw=json.dumps(dict(schema="freedom.metadata-export.v1",origin="test_fixture",provider=provider_name,cards=cards),ensure_ascii=False).encode()
    file=FIXTURES/(provider_name+".json")
    file.write_bytes(raw)
    return file,hashlib.sha256(raw).hexdigest()

def main():
    FIXTURES.mkdir(exist_ok=True)
    env=dict(FM_WEB_METADATA_INDEX_ENABLED="1",FM_WEB_METADATA_INDEX=str(OUT/"catalog-index-v2.sqlite3"),FM_WEB_METADATA_SNAPSHOT_SHA=SNAP,FM_WEB_METADATA_INDEX_SHA=INDEX)
    for name,count in (("soundcloud",45),("hitmo",2)):
        p,h=fixture(name,count);k="FM_WEB_METADATA_"+name.upper()+"_EXPORT"
        env.update({k+"_ENABLED":"1",k:str(p),k+"_SHA":h})
    client=Telegram(ORIGIN,"12345","synthetic-client")
    preview.PORT=PORT;preview.ORIGIN=ORIGIN;preview.service=client
    provider.Provider.callback.__defaults__=(client,)
    with patch.dict(os.environ,env):
        app=preview.create_preview(prepare("stage5browser"),"unexposed-qa-control",lambda:None)
    assert app.state.metadata_search.enabled==("yandex","soundcloud","hitmo")
    results=[];blocked=[]
    with serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run"])
        context=browser.new_context(viewport={"width":1366,"height":900})
        def guard(route):
            if route.request.url.startswith(ORIGIN+"/"):route.continue_()
            else:blocked.append("external");route.abort()
        context.route("**/*",guard)
        page=context.new_page();page.set_default_timeout(12000)
        page.goto(ORIGIN);page.get_by_text("\u0412\u043e\u0439\u0442\u0438 \u0447\u0435\u0440\u0435\u0437 Telegram",exact=True).click();page.get_by_role("link",name="Free",exact=True).click();page.locator(".wave-title").wait_for()
        navigate_search(page,Q)
        expect(page.locator('[data-provider="hitmo"]').last).to_be_visible()
        expect(page.locator('[data-provider="soundcloud"]').nth(39)).to_be_visible()
        entries=page.locator(".metadata-search-row")
        assert entries.first.get_attribute("data-provider")=="yandex"
        order=entries.evaluate_all("a=>a.map(e=>e.dataset.provider)")
        assert order==sorted(order,key=("yandex","soundcloud","hitmo").index),order
        assert page.locator('[data-catalog-key="yandex:38633715"]').count()==1
        results.append("actual pinned Yandex + both independent fixture exports ordered")
        assert page.locator('[data-catalog-key="soundcloud:fixture-000"]').count()==1
        assert page.locator('[data-catalog-key="hitmo:fixture-000"]').count()==1
        assert "\u0442\u0435\u0441\u0442" in page.locator('[data-provider="soundcloud"]').first.inner_text()
        assert entries.locator("button,input").count()==0
        results.append("exact source identity retained, synthetic visibly labelled, no playback")
        page.get_by_role("button",name="\u041f\u043e\u043a\u0430\u0437\u0430\u0442\u044c \u0435\u0449\u0451").click()
        expect(page.locator('[data-provider="soundcloud"]').nth(44)).to_be_visible()
        assert page.locator('[data-provider="soundcloud"]').count()==45
        results.append("second page from actual export adapter")
        page.screenshot(path=str(OUT/"search-legacy-export.png"),full_page=False)
        navigate_search(page,"Studio")
        expect(page.locator(".search-results .music-row:not(.metadata-search-row)").first).to_be_visible()
        assert page.locator('[data-provider="soundcloud"]').count()==0
        results.append("local music search survives empty supplementary source")
        context.close();browser.close()
    report=dict(cases=results,count=len(results),external_requests_aborted=len(blocked),real_audio=0,actual_provider_network=0,fixture_counts={"soundcloud":45,"hitmo":2},actual_catalog_rows=162758)
    (OUT/"legacy-export-browser-report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(report)
if __name__=="__main__":main()
