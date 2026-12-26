"""Hotfix browser P0: synthetic media, native iPhone UA in Chromium.
Tests deliberately suppress lifecycle DOM events / inject transient OS pauses.
No physical sound, lockscreen or CarPlay proof. Use worktree build only:
  FM_STAGE6_PLAYER_FINAL=1 python -m web_tests.browser_stage6_ios_handoff
"""
import json, os
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage6_player_races as races, browser_stage4 as stage, browser_stage3 as qa, preview
OUT=ROOT/"evidence-stage6"/"ios-handoff-hotfix"
def verify(v,m="assertion failed"):assert v,m
def context(browser):
    ctx=races.create_context(browser,True)
    ctx.add_init_script("""(() => {
        const h=window.__handoff={mediaStates:[],pauses:[],blocked:[],skipMedia:false,pauseAfterPlay:false,prepareDone:[],dateOffset:0,durationExtra:0};
        const realNow=Date.now;Date.now=()=>realNow()+h.dateOffset;
        const dd=Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype,"duration");Object.defineProperty(HTMLMediaElement.prototype,"duration",{configurable:true,get(){const d=dd.get.call(this);return Number.isFinite(d)?d+h.durationExtra:d}});
        const m=navigator.mediaSession,desc=m&&Object.getOwnPropertyDescriptor(Object.getPrototypeOf(m),'playbackState');
        if(m&&desc?.get&&desc?.set)Object.defineProperty(m,'playbackState',{configurable:true,get(){return desc.get.call(m)},set(v){h.mediaStates.push(v);desc.set.call(m,v)}});
        const origPause=HTMLMediaElement.prototype.pause;
        HTMLMediaElement.prototype.pause=function(){h.pauses.push({paused:this.paused,ended:this.ended});return origPause.call(this)};
        for(const name of ['loadedmetadata','canplay','playing']){
          document.addEventListener(name,e=>{if(h.skipMedia&&e.target instanceof HTMLAudioElement){h.blocked.push(name);e.stopImmediatePropagation()}},true);
        }
        const origPlay=HTMLMediaElement.prototype.play;
        HTMLMediaElement.prototype.play=function(){const p=origPlay.call(this);
          if(!h.pauseAfterPlay)return p;h.pauseAfterPlay=false;
          return p.then(()=>{this.pause()})
        };
        const fetch0=window.fetch.bind(window);
        window.fetch=async (input,opts)=>{const r=await fetch0(input,opts),path=typeof input==='string'?input:input.url;
          const match=path.match(/\\/api\\/web\\/music\\/prepare\\/(\\d+)/);
          if(match&&r.ok){await r.clone().json();h.prepareDone.push(Number(match[1]))}
          return r;
        }
    })()""")
    return ctx
def fresh(browser,skip=False,pause_after=False,long_track=False):
    ctx=context(browser);p=qa.setup_page(ctx);races.auth(p)
    p.evaluate("args=>{window.__handoff.skipMedia=args[0];window.__handoff.pauseAfterPlay=args[1];window.__handoff.durationExtra=args[2]?120:0}",[skip,pause_after,long_track])
    p.locator(".main-listen").click()
    return ctx,p
def wait_warmed(p):
    p.wait_for_function("()=>{const r=window.__race,h=window.__handoff;return r.waveIds?.length===2&&r.waveIds.every(x=>h.prepareDone.includes(x))}",timeout=12000);p.wait_for_timeout(120)
def ended(p):
    first=races.read(p)
    p.evaluate("""()=>{const a=document.querySelector('audio');window.__race.oldAudio=a;window.__handoff.mediaStates=[];window.__handoff.pauses=[];a.currentTime=a.duration-.18}""")
    target=p.evaluate("()=>window.__race.waveIds[1]")
    p.wait_for_function("id=>{const a=document.querySelector('audio');return a.currentSrc.endsWith('/'+id)&&a.currentTime>.08&&!a.paused}",arg=target,timeout=12000)
    after=races.read(p);h=p.evaluate("()=>({states:window.__handoff.mediaStates,pauses:window.__handoff.pauses,same:window.__race.oldAudio===document.querySelector('audio')})")
    verify(after["src"]!=first["src"] and after["contexts"]==0 and h["same"],h)
    verify("none" not in h["states"],h)
    verify(len(h["states"])>0 and not h["pauses"],h)
    return {"same_element":True,"states":h["states"],"explicit_pause_calls":len(h["pauses"])}
def run():
    os.environ["FM_STAGE6_PLAYER_FINAL"]="1";races.configure();OUT.mkdir(parents=True,exist_ok=True);qa.OUT=OUT
    path=prepare("stage5media");app=preview.create_preview(path,"unexposed-ios-handoff-stage6",lambda:None,qa_admin=True)
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx,p=fresh(browser);races.play(p);wait_warmed(p)
            qa.check("Warm native natural ended preserves session without none/explicit pause",lambda:ended(p),True)
            ctx.close()
            ctx,p=fresh(browser,long_track=True);races.play(p);wait_warmed(p)
            def aged_prepare():
                # Deterministic simulated long-song clock and readiness position,
                # underlying WAV remains the real 24s decoder. No fake production media.
                target=p.evaluate("()=>window.__race.waveIds[1]")
                before=p.evaluate("id=>window.__handoff.prepareDone.filter(x=>x===id).length",target)
                p.evaluate("()=>{window.__handoff.dateOffset=110000;window.__handoff.durationExtra=0;const a=document.querySelector('audio');a.currentTime=5;a.dispatchEvent(new Event('timeupdate'))}")
                p.wait_for_function("args=>window.__handoff.prepareDone.filter(x=>x===args[0]).length===args[1]+1",arg=[target,before],timeout=12000)
                p.wait_for_timeout(250)
                p.evaluate("()=>{const a=document.querySelector('audio');for(let i=0;i<8;i++)a.dispatchEvent(new Event('timeupdate'))}")
                p.wait_for_timeout(400)
                after=p.evaluate("id=>window.__handoff.prepareDone.filter(x=>x===id).length",target)
                verify(after==before+1,{"initial":before,"after":after})
                result=ended(p);result["near_end_refreshes"]=after-before
                return result
            qa.check("Simulated aged 120s next-source cache refreshed exactly once near handoff",aged_prepare,True)
            ctx.close()
            ctx,p=fresh(browser,True);races.play(p)
            def missed_events():
                blocked=p.evaluate("()=>window.__handoff.blocked")
                verify("loadedmetadata" in blocked and "playing" in blocked and "canplay" in blocked,blocked)
                wait_warmed(p)
                verify(p.locator(".fd-player .fd-play svg.lucide-pause").count()==1,"resolved native Play must reconcile UI even with blocked playing event")
                result=ended(p)
                result["blocked_lifecycle_events"]=blocked
                return result
            qa.check("Missing metadata/canplay/playing events still arm natural continuation",missed_events,True)
            def os_pause():
                old=races.read(p)
                p.evaluate("()=>document.querySelector('audio').pause()")
                p.locator(".fd-error").filter(has_text="Воспроизведение прервано. Нажмите, чтобы продолжить").wait_for()
                verify(p.locator(".fd-player .fd-play svg.lucide-play").count()==1)
                p.evaluate("()=>{document.dispatchEvent(new Event('visibilitychange'));window.dispatchEvent(new Event('pageshow'));window.dispatchEvent(new Event('online'))}")
                p.wait_for_timeout(450)
                verify(races.read(p)["paused"],"No app resume on arbitrary OS pause")
                p.locator(".fd-player .fd-play").click();races.play(p)
                verify(races.read(p)["src"]==old["src"],"Explicit user Play resumes same source")
            qa.check("Native system pause exposes Play; focus/online never resumes it automatically",os_pause,True)
            # Direct quick recovery freezes pre-reset report; no autoplay after explicit pause.
            def quick_recover_paused():
                races.invoke(p,"seekto",{"seekTime":5});p.wait_for_function("()=>document.querySelector('audio').currentTime>=4.8");races.invoke(p,"pause");before=races.read(p);p.evaluate("window.__race.oldAudio=document.querySelector('audio')")
                p.get_by_role("button",name="Действия воспроизведения",exact=True).click()
                p.get_by_role("button",name="Восстановить звук",exact=True).click()
                p.wait_for_function("()=>document.querySelector('audio')!==window.__race.oldAudio")
                p.wait_for_function("()=>document.querySelector('audio').readyState>=1")
                p.wait_for_function("()=>document.querySelector('audio').currentTime>=4.8");verify(races.read(p)["paused"] and races.read(p)["src"]==before["src"])
                races.open_diag(p);modal=p.get_by_role("dialog",name="Диагностика воспроизведения")
                with p.expect_download() as info:modal.get_by_role("button",name="Скачать отчёт",exact=True).click()
                report=json.loads(info.value.path().read_text("utf-8"))
                verify(report["soundReported"] and report["snapshot"]["paused"] and not report["snapshot"]["desiredPlaying"])
                verify(report["events"][-1]["event"]=="sound_loss","Quick capture must be before reset")
                verify(before["src"] not in json.dumps(report) and before["title"] not in json.dumps(report))
                races.close_modal(modal)
            qa.check("Quick recovery keeps paused state and downloads frozen pre-reset report",quick_recover_paused,True)
            ctx.close()
            ctx,p=fresh(browser,False,True)
            def resolved_but_paused():
                p.locator(".fd-error").filter(has_text="Воспроизведение прервано. Нажмите, чтобы продолжить").wait_for(timeout=12000)
                verify(races.read(p)["paused"])
                p.locator(".fd-player .fd-play").click();races.play(p)
                verify(not races.read(p)["paused"])
            qa.check("Resolved play Promise but actual native paused is not false playing; Play retries",resolved_but_paused,True)
            ctx.close();browser.close()
    finally:
        (OUT/"browser-ios-handoff.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"real Chromium browser, iOS UA emulation, injected event suppression/system pauses; no physical audio proof"},ensure_ascii=False,indent=2,default=str),encoding="utf-8")
        print("PASS",sum(x["status"]=="pass" for x in qa.CASES),"FAIL",sum(x["status"]=="fail" for x in qa.CASES))
        if qa.ERRORS or any(x["status"]=="fail" for x in qa.CASES):raise AssertionError("iOS handoff regression")
if __name__=="__main__":run()
