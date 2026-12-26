"""Loopback-only real browser test of authorized silence, no remote media."""
import io,wave,hashlib,json,time,uuid
from urllib.parse import quote
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,browser_ios_native as native,preview

OUT=ROOT/'evidence-stage7d';OUT.mkdir(exist_ok=True)
stage.PORT=8786;stage.ORIGIN='http://127.0.0.1:8786';stage.OUT=OUT;stage.configure()
path=prepare('stage5media');app=preview.create_preview(path,'offline-test-only',lambda:None,mode='local')

def silence(seconds):
    out=io.BytesIO()
    with wave.open(out,'wb') as f:f.setnchannels(1);f.setsampwidth(2);f.setframerate(8000);f.writeframes(b'\x00\x00'*8000*seconds)
    return out.getvalue()

def put(p,blob,name):
    u=qa.get(p,'auth/me')
    r=p.request.post(stage.ORIGIN+'/api/web/music/local?filename='+quote(name),data=blob,headers={'Origin':stage.ORIGIN,'X-CSRF':u['csrf'],'Content-Type':'application/octet-stream'})
    assert r.ok,r.text();return r.json()['track']

def open_actions(p):
    b=p.get_by_role('button',name='Дополнительные действия',exact=True)
    if not b.is_visible():p.locator('.fd-cover').click()
    b.click()

def close_actions(p):
    b=p.get_by_role('button',name='Закрыть меню')
    if b.is_visible():b.click()
    else:p.keyboard.press('Escape')

def grant(path,rows):path.write_text(json.dumps({'grants':rows}),encoding='utf-8')

cases=[]
with stage.serve(app),sync_playwright() as pw:
    browser=pw.chromium.launch(channel='msedge',headless=True,args=['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--disable-sync','--no-first-run'])
    ctx=native.ctx_for(browser,True);p=qa.setup_page(ctx);p.goto(stage.ORIGIN);qa.auth(p,'Premium')
    uid=qa.get(p,'auth/me')['id'];a,b=silence(8),silence(9);items=[put(p,a,'quiet-a.wav'),put(p,b,'quiet-b.wav')]
    path_grant=path.parent/'offline-grants.json'
    p.goto(stage.ORIGIN+'/search?q=quiet');p.wait_for_timeout(1200)
    assert 'quiet-a' in p.locator('body').inner_text()
    p.get_by_role('button',name='Слушать quiet-b — Unknown artist',exact=True).click(timeout=12000);native.playback(p)
    assert native.state(p)['contexts']==0;cases.append('single native player, silent fixture decoded')
    open_actions(p);p.get_by_role('button',name='Сохранить офлайн',exact=True).wait_for();assert not p.get_by_role('button',name='Сохранить офлайн',exact=True).is_enabled();cases.append('grant absent denies action');close_actions(p)
    grant(path_grant,[dict(uid=uid,track_id=t['id'],sha256=hashlib.sha256(blob).hexdigest(),offline_allowed=True,download_allowed=True,expires_at=int(time.time())+600) for t,blob in zip(items,[a,b])])
    open_actions(p);p.get_by_role('button',name='Сохранить офлайн',exact=True).click(timeout=10000);p.get_by_role('button',name='Сохранено офлайн',exact=True).wait_for();cases.append('actual grant and exact-byte browser save');qa.shot(p,'offline-granted-mobile')
    with p.expect_download() as downloaded:p.get_by_role('button',name='Скачать файл',exact=True).click()
    assert hashlib.sha256(downloaded.value.path().read_bytes()).hexdigest()==hashlib.sha256(b).hexdigest();cases.append('explicit independent export returns exact bytes')
    close_actions(p);native.invoke(p,'pause');native.invoke(p,'nexttrack');native.playback(p);cases.append('native lock-screen next')
    open_actions(p);p.get_by_role('button',name='Сохранить офлайн',exact=True).click(timeout=10000);p.get_by_role('button',name='Сохранено офлайн',exact=True).wait_for();close_actions(p)
    native.invoke(p,'pause');p.locator('.fd-full .fd-close').click()
    # SPA navigation to profile, not a document reload (which must clear copies).
    p.evaluate("history.pushState({},'', '/profile'); dispatchEvent(new PopStateEvent('popstate'))")
    p.get_by_role('heading',name='Офлайн в этой сессии · Premium').wait_for();assert p.get_by_role('button',name='▶ quiet-a').is_visible();assert p.get_by_role('button',name='▶ quiet-b').is_visible()
    ctx.set_offline(True);p.get_by_role('button',name='▶ quiet-b').click();native.playback(p);assert native.state(p)['src'].startswith('blob:');cases.append('actual offline native playback');native.invoke(p,'seekto',{'seekTime':2});p.wait_for_function("()=>document.querySelector('audio').currentTime>=2");native.invoke(p,'nexttrack');p.wait_for_function("()=>document.querySelector('.fd-songmeta b').textContent==='quiet-a'");native.playback(p);assert native.state(p)['src'].startswith('blob:');cases.append('offline seek+next');qa.shot(p,'offline-playing-mobile')
    grant(path_grant,[]);ctx.set_offline(False);p.wait_for_function("()=>{const a=document.querySelector('audio');return a&&a.paused&&!a.getAttribute('src')}",timeout=12000);cases.append('reconnect detects revoked grants and stops offline audio');assert not p.get_by_role('button',name='▶ quiet-a').is_visible()
    assert not qa.ERRORS,qa.ERRORS
    grant(path_grant,[]);ctx.close()
    desktop=native.ctx_for(browser,False);d=qa.setup_page(desktop);d.goto(stage.ORIGIN);qa.auth(d,'Premium');d.goto(stage.ORIGIN+'/search?q=quiet');d.locator('.music-row .title-button').filter(has_text='quiet-b').first.click();native.playback(d);first=native.state(d);assert first['contexts']==1 and first['mediaSources']==1;native.invoke(d,'seekto',{'seekTime':2});d.wait_for_function("()=>document.querySelector('audio').currentTime>=2");native.invoke(d,'nexttrack');d.wait_for_function("()=>document.querySelector('.fd-songmeta b').textContent==='quiet-a'");native.playback(d);assert native.state(d)['mediaSources']==1;cases.append('desktop persistent media graph, seek and next');desktop.close()
    free=native.ctx_for(browser,True);f=qa.setup_page(free);f.goto(stage.ORIGIN);qa.auth(f,'Free');free_items=[put(f,a,'free-a.wav')];free_uid=qa.get(f,'auth/me')['id'];grant(path_grant,[dict(uid=free_uid,track_id=free_items[0]['id'],sha256=hashlib.sha256(a).hexdigest(),offline_allowed=True,download_allowed=True,expires_at=int(time.time())+600)]);f.goto(stage.ORIGIN+'/search?q='+quote(free_items[0]['title']));f.get_by_role('button',name='Слушать '+free_items[0]['title']+' — '+free_items[0]['artist'],exact=True).click(timeout=12000);native.playback(f);open_actions(f);assert not f.get_by_role('button',name='Сохранить офлайн',exact=True).is_enabled();assert not f.get_by_role('button',name='Скачать файл',exact=True).is_enabled();assert f.get_by_text('Доступно с Premium',exact=True).is_visible();cases.append('Free user denied offline and export despite exact grant');grant(path_grant,[]);free.close();browser.close();assert not qa.ERRORS,qa.ERRORS
(OUT/'offline-browser.json').write_text(json.dumps({'cases':cases,'count':len(cases),'physical_ios':False,'external_requests':0},ensure_ascii=False,indent=2),encoding='utf-8')
print('PASS',len(cases),cases,flush=True)