"""Focused Stage 6 player races on the real React entry point (isolated synthetic loopback).
Native iOS UA is Chromium, not physical iPhone or hardware audio. Uses separate
dist and synthetic DB under .stage/stage6-player-audit, no production data.
"""
import json, tempfile, time, os
from pathlib import Path
from playwright.sync_api import sync_playwright
import web_stage
from web_stage import ROOT
from web_stage import app as appmod, local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage, browser_stage3 as qa, browser_ios_native as native, preview

AUDIT=ROOT/".stage"/"stage6-player-audit"
OUT=ROOT/"evidence-stage6"/"player-races"
def verify(v,m="assertion failed"): assert v,m
def configure():
    # Keep path names admitted by the same isolated factory; separate actual root.
    db=AUDIT/"db";db.mkdir(parents=True,exist_ok=True)
    web_stage.STAGE=db;local_media.STAGE=db;appmod.ROOT=ROOT if os.getenv('FM_STAGE6_PLAYER_FINAL')=='1' else AUDIT
    stage.PORT=8783;stage.ORIGIN="http://127.0.0.1:8783";stage.OUT=OUT;stage.configure();qa.OUT=OUT
def check(name,fn,critical=False):return qa.check(name,fn,critical)
def play(p):native.playback(p)
def invoke(p,name,d=None):native.invoke(p,name,d)
def read(p):return native.state(p)
def auth(p,owner=True,profile=None):
    p.goto(stage.ORIGIN);p.locator(".login").wait_for()
    p.get_by_text("Войти через Telegram",exact=True).click()
    p.get_by_role("link",name=profile or ("QA admin (local only)" if owner else "Free"),exact=True).click()
    p.locator(".wave-title").wait_for()
    me=qa.get(p,"auth/me");verify(me["id"]==(2 if profile=="Premium" else 9 if owner else 1));verify(bool(me["rights"]["admin"])==owner)
def create_context(browser,ios=True,graph_fail=False):
    ctx=native.ctx_for(browser,ios)
    ctx.add_init_script("""(() => {
      const qa=window.__race={holdPrepare:false,holdWave:false,trimWave:2,holdPlay:false,releaseFetch:[],releasePlay:[],pendingPrepare:0,pendingWave:0,oldAudio:null};
      const fetch0=window.fetch.bind(window);
      window.fetch=async (input,opts)=>{
        const path=typeof input==='string'?input:input.url,prepare=path.includes('/api/web/music/prepare/'),wave=/\\/api\\/web\\/music\\/wave\\?/.test(path);
        if(prepare&&qa.holdPrepare){qa.pendingPrepare++;await new Promise(r=>qa.releaseFetch.push(r));qa.pendingPrepare--}
        if(wave&&qa.holdWave){qa.pendingWave++;await new Promise(r=>qa.releaseFetch.push(r));qa.pendingWave--}
        const r=await fetch0(input,opts);
        if(wave&&qa.trimWave&&r.ok){const v=await r.json();v.tracks=v.tracks.slice(0,qa.trimWave);qa.waveIds=v.tracks.map(t=>t.id);return new Response(JSON.stringify(v),{status:200,headers:{'Content-Type':'application/json'}})}
        return r;
      };
      const native=HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play=function(){const p=native.call(this);if(!qa.holdPlay)return p;qa.holdPlay=false;return p.then(()=>new Promise(r=>qa.releasePlay.push(r)))};
      qa.release=()=>{qa.holdPrepare=qa.holdWave=false;qa.releaseFetch.splice(0).forEach(f=>f())};
      qa.playRelease=()=>qa.releasePlay.splice(0).forEach(f=>f());
      qa.persistWrites=0;const set=Storage.prototype.setItem;
      Storage.prototype.setItem=function(key,value){if(this===localStorage&&key.startsWith('fd-player-v3:'))qa.persistWrites++;return set.call(this,key,value)};

    })()""")
    if graph_fail:
        ctx.add_init_script("""(() => {const old=AudioContext.prototype.createMediaElementSource;
            AudioContext.prototype.createMediaElementSource=function(a){const node=old.call(this,a);
                node.connect=()=>{throw new Error('injected partial graph construction failure')};return node}
        })()""")
    return ctx
def read_report(p):
    modal=p.get_by_role("dialog",name="Диагностика воспроизведения")
    modal.get_by_role("button",name="Пропал звук",exact=True).click()
    with p.expect_download() as info: modal.get_by_role("button",name="Скачать отчёт",exact=True).click()
    report=json.loads(info.value.path().read_text(encoding="utf-8"))
    return modal,report
def close_modal(modal):modal.get_by_role("button",name="Закрыть диагностику",exact=True).click()
def open_diag(p):
    # Actual public Player UI, not direct internal store calls.
    menu=p.get_by_role("button",name="Действия воспроизведения",exact=True)
    if menu.is_visible():
        menu.click();p.get_by_role("button",name="Диагностика воспроизведения",exact=True).click()
    else:
        p.locator(".fd-cover").click();p.get_by_role("button",name="Дополнительные действия",exact=True).click()
        p.get_by_role("button",name="Диагностика воспроизведения",exact=True).click()
    p.get_by_role("dialog",name="Диагностика воспроизведения").wait_for()
def run():
    configure();OUT.mkdir(parents=True,exist_ok=True)
    path=prepare("stage5media")
    local=preview.create_preview(path,"unexposed-stage6-player",lambda:None,qa_admin=True)
    try:
        with stage.serve(local),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=create_context(browser);p=qa.setup_page(ctx);auth(p)
            def delayed_prepare_pause():
                p.evaluate("window.__race.holdPrepare=true");p.locator(".main-listen").click()
                p.wait_for_function("()=>window.__race.pendingPrepare>0");invoke(p,"pause")
                p.evaluate("window.__race.release()");p.wait_for_timeout(500)
                verify(read(p)["paused"] and not read(p)["src"],read(p))
                invoke(p,"play");play(p);first=read(p)
                verify(first["contexts"]==0 and first["mediaSources"]==0)
                p.evaluate("window.__race.oldAudio=document.querySelector('audio')")
                return {"position":first["position"],"no_graph":True}
            check("Intentional pause during delayed prepare does not auto-resume",delayed_prepare_pause,True)
            def persist_cadence():
                p.wait_for_timeout(500);before=p.evaluate("()=>window.__race.persistWrites")
                p.wait_for_timeout(5500);after=p.evaluate("()=>window.__race.persistWrites")
                verify(1<=after-before<=2,{"periodic_writes_5500ms":after-before})
                old=after;invoke(p,"seekto",{"seekTime":8});p.wait_for_timeout(100)
                verify(p.evaluate("()=>window.__race.persistWrites")>old,"explicit seek should persist immediately")
                return {"periodic_writes_5500ms":after-before,"seek_saved":True}
            check("Playback storage cadence bounded, explicit seek still saves",persist_cadence,True)

            def duplicate_ended_natural():
                first=read(p);p.evaluate("""()=>{const a=document.querySelector('audio');a.addEventListener('ended',()=>a.dispatchEvent(new Event('ended')),{once:true});a.currentTime=a.duration-.18}""")
                p.wait_for_function("old=>document.querySelector('audio').currentSrc!==old&&document.querySelector('audio').currentTime>.08&&!document.querySelector('audio').paused",arg=first["src"],timeout=12000)
                after=read(p);expected=p.evaluate("()=>window.__race.waveIds[1]");verify(after["src"].endswith("/"+str(expected)) and after["contexts"]==0,{"first":first["src"],"actual":after["src"],"expected":expected})
                verify(p.evaluate("window.__race.oldAudio===document.querySelector('audio')"))
                verify(not after["muted"] and after["volume"]>0)
                return {"element_same":True,"position":after["position"],"no_graph":True}
            check("Natural ended + duplicate event advances exactly once, same native element",duplicate_ended_natural,True)
            def pause_wave():
                second=read(p);p.evaluate("window.__race.trimWave=0;window.__race.holdWave=true");invoke(p,"nexttrack")
                p.wait_for_function("()=>window.__race.pendingWave>0");invoke(p,"pause")
                p.evaluate("window.__race.release()");p.wait_for_timeout(650)
                after=read(p);verify(after["title"]==second["title"] and after["paused"],after)
            check("Intentional pause cancels a delayed Wave continuation",pause_wave)
            def late_play():
                src=read(p)["src"];p.evaluate("window.__race.holdPlay=true");invoke(p,"play")
                p.wait_for_function("()=>window.__race.releasePlay.length===1")
                invoke(p,"pause");p.evaluate("window.__race.playRelease()");p.wait_for_timeout(350)
                a=read(p);verify(a["paused"] and a["src"]==src,a)
                invoke(p,"play");play(p);verify(read(p)["src"]==src)
            check("Late play Promise after explicit pause cannot resume; same source replay",late_play)
            def delayed_play_switch():
                first=read(p);invoke(p,"pause");p.evaluate("window.__race.holdPlay=true");invoke(p,"play");p.wait_for_function("()=>window.__race.releasePlay.length===1")
                invoke(p,"nexttrack")
                p.wait_for_function("old=>document.querySelector('audio').currentSrc!==old&&!document.querySelector('audio').paused",arg=first["src"],timeout=12000)
                p.evaluate("window.__race.playRelease()");p.wait_for_timeout(350);actual=read(p)
                verify(actual["src"]!=first["src"] and not actual["paused"] and actual["contexts"]==0,actual)
            check("Old play Promise resolves after new selection without mutating source",delayed_play_switch)
            def manual_report():
                invoke(p,"seekto",{"seekTime":5});p.wait_for_function("()=>document.querySelector('audio').currentTime>=4.8")
                before=read(p);p.evaluate("window.__race.oldAudio=document.querySelector('audio')")
                open_diag(p);modal,report=read_report(p);snap=report["snapshot"];ev=report["events"]
                verify(report["soundReported"] and snap["engine"]=="native" and snap["audioElements"]==1)
                verify(snap["position"]>=4 and snap["position"]<10 and snap["sourceMatches"])
                verify(len(ev)<=120 and any(x["event"]=="sound_loss" for x in ev))
                body=json.dumps(report,ensure_ascii=False)
                verify(before["title"] not in body and before["src"] not in body and not any(x in body for x in ("/api/web/music","780000","csrf","cookie","telegram_id","http://")))
                verify(report["version"]["frontend"].startswith("index-"))
                qa.shot(p,"diagnostics-before-recovery")
                modal.get_by_role("button",name="Восстановить звук",exact=True).click()
                p.wait_for_function("()=>{const a=document.querySelector('audio');return a!==window.__race.oldAudio&&a.currentTime>=4.8&&!a.paused}",timeout=12000)
                after=read(p);verify(after["src"]==before["src"] and after["title"]==before["title"] and after["contexts"]==0,after)
                close_modal(modal);return {"position_preserved":True,"element_recreated":True,"report_entries":len(ev),"version":report["version"]}
            check("Owner report redaction + manual native reset preserves track/position",manual_report,True)
            def paused_manual():
                invoke(p,"pause");before=read(p);open_diag(p);modal=p.get_by_role("dialog",name="Диагностика воспроизведения")
                modal.get_by_role("button",name="Восстановить звук",exact=True).click();p.wait_for_timeout(800)
                a=read(p);verify(a["paused"] and a["title"]==before["title"])
                close_modal(modal);invoke(p,"play");play(p)
            check("Manual recovery respects user pause",paused_manual)
            # Free/non-owner cannot open the owner diagnostics via player menus.
            free=create_context(browser);f=qa.setup_page(free);auth(f,False)
            f.locator(".main-listen").click();play(f)
            if f.get_by_role("button",name="Действия воспроизведения",exact=True).is_visible():f.get_by_role("button",name="Действия воспроизведения",exact=True).click()
            check("Non-owner no playback diagnostics action",lambda:verify(f.get_by_role("button",name="Диагностика воспроизведения",exact=True).count()==0))
            # Desktop partial graph binding failure should recreate unbound audio, not
            # pretend playing with a permanently disconnected source.
            desk=create_context(browser,False,True);d=qa.setup_page(desk);auth(d,False)
            def graph_failure():
                d.locator(".main-listen").click();play(d);a=read(d)
                verify(a["mediaSources"]>=1 and not a["currentBound"] and a["contexts"]>=1 and not a["paused"],a)
            check("Partial graph construction failure falls back to fresh unbound element",graph_failure,True)
            premium=create_context(browser);pr=qa.setup_page(premium);auth(pr,False,"Premium")
            def ios_eq():
                qa.mutation(pr,"equalizer","PUT",{"enabled":True,"gains":[1,2,3,4,5],"presets":{}})
                pr.reload();pr.locator(".wave-title").wait_for()
                pr.locator(".main-listen").click();play(pr);native0=read(pr)
                verify(native0["contexts"]==0 and native0["mediaSources"]==0,native0)
                pr.locator(".fd-cover").click();pr.get_by_role("button",name="Дополнительные действия",exact=True).click();pr.locator(".fd-menu").get_by_role("button",name="Эквалайзер",exact=True).click()
                panel=pr.locator(".fd-eq");panel.wait_for()
                panel.get_by_role("button",name="Включить обработку звука",exact=True).click()
                pr.wait_for_function("()=>{const a=document.querySelector('audio');return window.__qaNative.bound.has(a)&&!a.paused}",timeout=12000)
                eq=read(pr);verify(eq["src"]==native0["src"] and eq["contexts"]==1 and eq["mediaSources"]==1)
                panel.get_by_role("button",name="Вернуться к системному воспроизведению",exact=True).click()
                pr.wait_for_function("()=>{const a=document.querySelector('audio');return !window.__qaNative.bound.has(a)&&!a.paused&&a.readyState>=2}",timeout=12000)
                restored=read(pr);verify(restored["src"]==native0["src"] and restored["position"]>=max(0,eq["position"]-1),restored)
                return {"saved_EQ_is_native_by_default":True,"explicit_graph":True,"reverted_unbound":True}
            check("iOS Premium EQ explicit opt-in and native restore after source transaction",ios_eq,True)
            desktop=create_context(browser,False);dt=qa.setup_page(desktop);auth(dt,False)
            def desktop_graph():
                dt.locator(".main-listen").click();play(dt);a=read(dt);verify(a["contexts"]==1 and a["mediaSources"]==1 and a["currentBound"],a)
                verify(a["registered"].get("seekforward") and a["registered"].get("seekbackward"))
                invoke(dt,"nexttrack");dt.wait_for_function("old=>document.querySelector('audio').currentSrc!==old&&!document.querySelector('audio').paused",arg=a["src"])
                b=read(dt);verify(b["contexts"]==1 and b["mediaSources"]==1 and b["currentBound"],b)
            check("Desktop graph, seek±10 and same element survive manual next",desktop_graph,True)
            ctx.close();free.close();desk.close();premium.close();desktop.close();browser.close()
    finally:
        (OUT/"browser-player-races.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"synthetic loopback real browser media decoding with iOS UA; no physical/device sound evidence"},ensure_ascii=False,indent=2,default=str),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES),flush=True)
        if any(c["status"]=="fail" for c in qa.CASES) or qa.ERRORS:raise AssertionError("Stage6 player race tests did not pass")
if __name__=="__main__":run()
