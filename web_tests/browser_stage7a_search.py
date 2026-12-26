"""Actual isolated web search UI, synthetic authenticated user, metadata-only.
No external requests or audio; real catalog source is read-only pinned snapshot.
"""
import asyncio,contextlib,json,time,threading
from urllib.parse import quote
from pathlib import Path
from unittest.mock import patch
from playwright.sync_api import sync_playwright,expect
import uvicorn
from web_stage import ROOT
from web_stage.app import create
from web_stage.login import Telegram
from web_stage.store import prepare
from web_stage.metadata_search import SearchService,SnapshotSource,AuthorizedMetadataSource
from web_tests import preview,provider
OUT=ROOT/'evidence-stage7a'
ORIGIN='http://127.0.0.1:8786'
PORT=8786
REV='a'*64
snap=SnapshotSource(OUT/'catalog-index-v2.sqlite3',expected_sha='34e336016486436585d7571438bcdf3ee33ef0323a017919b5f9377f656cd20c',approved=True)
def row(sid,title,artist='QA metadata artist'):return {'source_id':sid,'title':title,'artists':[artist],'duration_ms':23456,'explicit':False}
async def yandex(q,o,l):
    if q=='studio':
        await asyncio.sleep(.8)
        return ([row('998000001','QA Yandex first'),row('998000002','QA Same Title')] if o==0 else [row('998000003','QA Yandex next')]),o==0
    if q=='old slow query':
        await asyncio.sleep(1.0);return [row('998000004','QA Stale Result')],False
    return await snap.fetch(q,o,l)
async def sc(q,o,l):
    if q=='studio':return [row('sc:qa/same','QA Same Title')],False
    return [],False
async def hitmo(q,o,l):
    if q=='studio':raise RuntimeError('fixture failure private')
    return [],False
svc=SearchService([AuthorizedMetadataSource('yandex',REV,yandex,approved=True),AuthorizedMetadataSource('soundcloud',REV,sc,approved=True),AuthorizedMetadataSource('hitmo',REV,hitmo,approved=True)])
def configure():
    client=Telegram(ORIGIN,'12345','synthetic-client')
    preview.PORT=PORT;preview.ORIGIN=ORIGIN;preview.service=client
    provider.Provider.callback.__defaults__=(client,)
    original=preview.create
    preview.create=lambda *a,**kw:create(*a,**kw,metadata_search=svc)

@contextlib.contextmanager
def serve(app):
    server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=PORT,access_log=False,log_level='error',proxy_headers=False,timeout_graceful_shutdown=3))
    thread=threading.Thread(target=server.run,daemon=True);thread.start()
    try:
        for i in range(100):
            if server.started:break
            if not thread.is_alive():raise RuntimeError('port conflict')
            time.sleep(.1)
        assert server.started
        yield
    finally:
        server.should_exit=True;thread.join(10);assert not thread.is_alive()
def navigate_search(p,q,cat='tracks'):
    p.goto(ORIGIN+'/search?'+f'q={quote(q)}&category={cat}')
def main():
    configure();app=preview.create_preview(prepare('stage5browser'),'unexposed-qa-control',lambda:None)
    results=[];blocked=[]
    with serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel='msedge',headless=True,args=['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--disable-sync','--no-first-run','--enable-unsafe-swiftshader'])
        ctx=browser.new_context(viewport={'width':1366,'height':900})
        def guard(route):
            if route.request.url.startswith(ORIGIN+'/'):route.continue_()
            else:blocked.append(route.request.url.split(':')[0]);route.abort()
        ctx.route('**/*',guard)
        p=ctx.new_page();p.set_default_timeout(12000)
        p.goto(ORIGIN);p.get_by_text('Войти через Telegram',exact=True).click();p.get_by_role('link',name='Free',exact=True).click();p.locator('.wave-title').wait_for()
        navigate_search(p,'Studio')
        expect(p.locator('.search-results .music-row:not(.metadata-search-row)').first).to_be_visible(timeout=5000)
        # Source completion is deliberately reordered. The local card is not
        # blocked by a failing/slow remote metadata provider.
        expect(p.locator('[data-provider="yandex"]').first).to_be_visible()
        assert p.locator('.search-results .metadata-search-row').first.get_attribute('data-provider')=='yandex'
        providers=p.locator('.metadata-search-row').evaluate_all("arr=>arr.map(x=>x.dataset.provider)")
        assert providers==['yandex','yandex','soundcloud'],providers
        expect(p.get_by_text('Hitmo: источник временно недоступен.')).to_be_visible()
        assert p.locator('.metadata-search-row button').count()==0
        assert p.locator('.metadata-search-row input').count()==0
        p.screenshot(path=str(OUT/'search-desktop.png'),full_page=False);results.append('priority + fail-closed metadata + partial failure')
        p.get_by_role('button',name='Показать ещё').click();expect(p.get_by_text('QA Yandex next',exact=True)).to_be_visible()
        assert p.locator('.metadata-search-row').count()==4;results.append('cursor load more, same title different source retained')
        # Rapid search replacement uses real UI and abort/query key.
        search=p.get_by_role('searchbox').first
        search.fill('old slow query');p.wait_for_timeout(330);search.fill('Studio')
        expect(p.get_by_text('QA Yandex first',exact=True)).to_be_visible()
        p.wait_for_timeout(1200);assert p.get_by_text('QA Stale Result',exact=True).count()==0;results.append('stale search response ignored')
        navigate_search(p,'Кино Спокойная ночь')
        expect(p.get_by_text('Спокойная ночь',exact=True).first).to_be_visible()
        p.screenshot(path=str(OUT/'search-snapshot.png'),full_page=False);results.append('full 162758-card actual snapshot lookup')
        p.set_viewport_size({'width':390,'height':844})
        navigate_search(p,'Studio')
        expect(p.locator('.search-results .favorite-row').first).to_be_visible();expect(p.locator('[data-provider="yandex"]').first).to_be_visible()
        p.screenshot(path=str(OUT/'search-mobile.png'),full_page=False);results.append('mobile existing layout')
        # Artist/album/playlist tabs remain local and don't invent provider entities.
        for cat in ('artists','albums','playlists'):
            navigate_search(p,'Studio',cat);p.wait_for_timeout(500);assert p.locator('.metadata-search-row').count()==0
        results.append('existing category separation')
        ctx.close();browser.close()
    (OUT/'browser-report.json').write_text(json.dumps({'cases':results,'count':len(results),'external_requests_aborted':len(blocked),'real_audio':0,'actual_provider_network':0},ensure_ascii=False,indent=2),encoding='utf8')
    print(results, 'blocked',len(blocked))
if __name__=='__main__':main()
