"""Loopback browser, real native audio playback of a generated test signal; no provider media."""
from urllib.parse import urlparse,parse_qs
import io, math, struct, wave
from playwright.sync_api import sync_playwright,expect
from web_stage.app import create
from web_stage.login import Telegram
from web_stage.store import prepare
from web_stage.metadata_search import SearchService,AuthorizedMetadataSource
from web_tests import preview,provider
from web_tests.browser_stage7a_search import serve,navigate_search,ORIGIN,PORT

def row(sid,title):return {"source_id":sid,"title":title,"artists":["Synthetic artist"],"duration_ms":24000,"explicit":False}
def track(tid,title):return {"id":tid,"title":title,"artist":"Synthetic artist","duration":24,"cover":None,"liked":False,"playable":True}
models={"sc:fixture/one":track(102,"QA linked one"),"sc:fixture/two":track(103,"QA linked two")}
async def sc(q,o,l):
    if q=="qa linked":return [row("sc:fixture/one","QA linked one"),row("sc:fixture/two","QA linked two"),row("sc:fixture/unavailable","QA linked unavailable")],False
    return [],False
svc=SearchService([AuthorizedMetadataSource("soundcloud","a"*64,sc,approved=True)])
def synthetic_wav():
    out=io.BytesIO()
    with wave.open(out,'wb') as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000)
        w.writeframes(b''.join(struct.pack('<h',int(1500*math.sin(2*math.pi*220*i/8000))) for i in range(24*8000)))
    return out.getvalue()

def wait_playing(page,tid):
    for _ in range(120):
        data=page.locator('audio').evaluate('(a)=>({src:a.currentSrc,time:a.currentTime,paused:a.paused,error:a.error?.code})')
        if data['src'].endswith('/__mock_audio/'+str(tid)) and data['time']>0.1 and not data['paused']:return
        page.wait_for_timeout(100)
    raise AssertionError(data)

def main():
    client=Telegram(ORIGIN,"12345","synthetic-client");preview.PORT=PORT;preview.ORIGIN=ORIGIN;preview.service=client
    provider.Provider.callback.__defaults__=(client,)
    preview.create=lambda *a,**kw:create(*a,**kw,metadata_search=svc)
    app=preview.create_preview(prepare("stage5browser"),"unexposed-qa-control",lambda:None)
    blocked=[];prepared=[];audio_blocked=[];audio_bytes=synthetic_wav()
    with serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run"])
        ctx=browser.new_context(viewport={"width":1366,"height":900})

        def route(r):
            u=urlparse(r.request.url)
            if not r.request.url.startswith(ORIGIN+"/"):blocked.append("external");r.abort();return
            if u.path=="/api/web/music/search/metadata":
                res=r.fetch();data=res.json()
                for x in data.get("items",[]):
                    t=models.get(x["source_id"])
                    if t:x.update(local_track_id=t["id"],local_track=t)
                r.fulfill(response=res,json=data);return
            if u.path.startswith("/api/web/music/prepare/"):
                tid=int(u.path.rsplit("/",1)[1]);t=next((x for x in models.values() if x["id"]==tid),None)
                if t is not None:
                    prepared.append(tid);r.fulfill(json={"track":t,"url":"/__mock_audio/"+str(tid),"mime":"audio/wav","expires":None});return
            if u.path.startswith("/__mock_audio/"):
                assert u.path in ("/__mock_audio/102","/__mock_audio/103")
                rg=r.request.headers.get("range","")
                if rg.startswith("bytes=") and "," not in rg:
                    lo,_,hi=rg[6:].partition("-");start=int(lo or 0);end=min(int(hi or len(audio_bytes)-1),len(audio_bytes)-1)
                    r.fulfill(status=206,body=audio_bytes[start:end+1],headers={"Content-Type":"audio/wav","Accept-Ranges":"bytes","Content-Range":f"bytes {start}-{end}/{len(audio_bytes)}"});return
                r.fulfill(status=200,body=audio_bytes,content_type="audio/wav");return
            if u.path.startswith("/api/web/music/stream/") or r.request.resource_type=="media":
                audio_blocked.append(u.path);r.abort();return
            r.continue_()
        ctx.route("**/*",route)
        page=ctx.new_page();page.set_default_timeout(12000)
        page.goto(ORIGIN);page.get_by_text("\u0412\u043e\u0439\u0442\u0438 \u0447\u0435\u0440\u0435\u0437 Telegram",exact=True).click();page.get_by_role("link",name="Free",exact=True).click();page.locator(".wave-title").wait_for()
        navigate_search(page,"QA linked")
        expect(page.get_by_role("button",name="QA linked one",exact=True)).to_be_visible()
        assert page.locator(".metadata-search-row button").count()==0
        page.get_by_role("button",name="QA linked one",exact=True).click()
        expect(page.locator(".fd-songmeta-open b")).to_have_text("QA linked one")
        wait_playing(page,102)
        assert 102 in prepared
        assert page.locator('[data-matched-source="soundcloud"]').count()==2
        next_button=page.get_by_role("button",name="\u0421\u043b\u0435\u0434\u0443\u044e\u0449\u0438\u0439 \u0442\u0440\u0435\u043a").first
        prev_button=page.get_by_role("button",name="\u041f\u0440\u0435\u0434\u044b\u0434\u0443\u0449\u0438\u0439 \u0442\u0440\u0435\u043a").first
        next_button.click();expect(page.locator(".fd-songmeta-open b")).to_have_text("QA linked two")
        wait_playing(page,103)
        prev_button.click();expect(page.locator(".fd-songmeta-open b")).to_have_text("QA linked one")
        wait_playing(page,102)
        assert prepared.count(102)==1, prepared
        assert "q=QA" in page.url
        assert set(prepared)=={102,103} and not blocked
        page.screenshot(path="evidence-stage7a/owner-linked-player-preview.png",full_page=False)
        ctx.close();browser.close()
    print({"search_click":True,"next":True,"previous":True,"search_preserved":True,"unmatched_no_controls":True,"prepared_local_ids":sorted(set(prepared)),"external_requests":len(blocked),"external_audio_bytes":0,"synthetic_native_playing":True,"repeat_prepare_count":prepared.count(102)})
if __name__=="__main__":main()
