"""Stage5 MediaSession lifecycle emulation after real iPhone grey-controls feedback.
Mock intentionally forgets registered handlers on each media load and explicit
events, while actual authorized MP3 plays through Chromium's native element.
Not physical WebKit/CarPlay evidence.
"""
import json,time
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
from web_tests import browser_ios_native as native
OUT=ROOT/"evidence-stage5"/"ios-session-state"
def verify(value,msg="assertion failed"):assert value,msg
def context(browser,ios=True):
    context=native.ctx_for(browser,ios)
    # Install into one subsequent page document; the native audit init script
    # attaches action handlers. Hook at DOMContentLoaded before account mount.
    context.add_init_script("""(()=>{
      function boot(){
        if(window.__qaSession)return;
        const a=window.__qaNative,m=navigator.mediaSession;if(!a||!m)return;
        const audit=window.__qaSession={last:null,positions:[],invalid:[],clears:[],clearOnLoad:true};
        const pos=m.setPositionState.bind(m);
        m.setPositionState=(v)=>{
          if(v){const copy={duration:v.duration,position:v.position,playbackRate:v.playbackRate,ts:performance.now()};
            if(!Number.isFinite(copy.duration)||copy.duration<=0||!Number.isFinite(copy.position)||copy.position<0||copy.position>copy.duration||!Number.isFinite(copy.playbackRate)||copy.playbackRate<=0)audit.invalid.push(copy);
            audit.last=copy;audit.positions.push(copy);
          }else audit.last=null;
          try{return pos(v)}catch(e){audit.invalid.push({nativeError:String(e)})}
        };
        audit.clear=reason=>{
          audit.clears.push(reason);audit.last=null;
          for(const k of Object.keys(a.handlers)){try{m.setActionHandler(k,null)}catch{}}
        };
        document.addEventListener('loadstart',e=>{if(audit.clearOnLoad&&e.target instanceof HTMLAudioElement)audit.clear('loadstart')},true);
      }
      boot();document.addEventListener('DOMContentLoaded',boot,{once:true});
    })()""")
    return context
def check(name,fn,critical=False):
    try:return qa.check(name,fn,critical)
    finally:
        OUT.mkdir(exist_ok=True)
        (OUT/"progress.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS},ensure_ascii=False,indent=2,default=lambda x:type(x).__name__),encoding="utf-8")
def registration(p,ios=True):
    p.wait_for_function("""ios=>{const a=window.__qaNative?.handlers||{};return ['play','pause','previoustrack','nexttrack','seekto'].every(k=>typeof a[k]==='function')&&((typeof a.seekbackward==='function')===!ios)&&((typeof a.seekforward==='function')===!ios)}""",arg=ios,timeout=10000)
def accurate(p,delta=2):
    p.wait_for_function("""delta=>{const a=document.querySelector('audio'),s=window.__qaSession?.last;return a&&s&&Number.isFinite(s.position)&&Number.isFinite(s.duration)&&s.duration>0&&Math.abs(s.duration-a.duration)<.2&&Math.abs(s.position-a.currentTime)<delta&&s.playbackRate>0}""",arg=delta,timeout=10000)
    d=p.evaluate("""()=>({state:window.__qaSession.last,audio:document.querySelector('audio').currentTime,invalid:window.__qaSession.invalid,clears:window.__qaSession.clears})""")
    verify(not d["invalid"],d)
    return d
def snapshot(p):
    d=native.state(p);d["session"]=p.evaluate("()=>({state:window.__qaSession.last,positions:window.__qaSession.positions.length,invalid:window.__qaSession.invalid,clears:window.__qaSession.clears,playbackState:navigator.mediaSession.playbackState})")
    return d
def clear(p,reason):p.evaluate("reason=>window.__qaSession.clear(reason)",reason)
def run():
    stage.OUT=OUT;stage.configure();qa.OUT=OUT;OUT.mkdir(parents=True,exist_ok=True)
    path=prepare("stage5media");app=preview.create_preview(path,"unexposed-ios-session-state",lambda:None,mode="local")
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run"])
        ios=context(browser,True);p=qa.setup_page(ios);qa.auth(p)
        items=native.upload(p,native.approved());ids=[x["id"] for x in items]
        try:
            def started():
                p.goto(stage.ORIGIN+"/library?section=local");p.get_by_role("tab",name="Своя музыка",exact=True).click()
                rows=p.locator(".music-row .title-button");rows.first.wait_for();verify(rows.count()>=3)
                # Simulate the OS losing all actions before and during actual audio load.
                clear(p,"before-first-play")
                rows.first.click();native.playback(p);registration(p);accurate(p)
                d=snapshot(p);verify("loadstart" in d["session"]["clears"],"mock did not actually clear on media load")
                verify(d["contexts"]==0 and d["mediaSources"]==0 and not d["muted"])
                return d
            check("iOS-session-01 actual load reinstalls skip/seek and real media position",started,True)
            def ui_seek():
                before=native.state(p)["position"]
                seek=p.locator(".fd-player input[aria-label='Перемотка']").first
                verify(seek.is_enabled(),"actual visible UI seek must be enabled")
                # Native range keyboard events execute the same React onChange path as UI scrubbing.
                seek.focus();seek.press("Home")
                for _ in range(10):seek.press("ArrowRight")
                p.wait_for_function("()=>{const a=document.querySelector('audio');return a.currentTime<5&&a.currentTime>.2}")
                verify(abs(native.state(p)["position"]-before)>.1 or before<5)
                accurate(p);return snapshot(p)
            check("iOS-session-02 actual visible UI slider seek updates finite position",ui_seek)
            def os_seek():
                native.invoke(p,"seekto",{"seekTime":8})
                p.wait_for_function("()=>document.querySelector('audio').currentTime>=7.8")
                d=accurate(p);verify(d["state"]["position"]>=7.5);return d
            check("iOS-session-03 OS seekto updates actual element and advertised state",os_seek)
            def next_prev():
                before=snapshot(p);first=before["title"]
                native.invoke(p,"nexttrack")
                p.wait_for_function("old=>document.querySelector('.fd-songmeta b').textContent!==old",arg=first)
                native.playback(p);registration(p);accurate(p)
                d=snapshot(p);verify(d["session"]["clears"].count("loadstart")>before["session"]["clears"].count("loadstart"))
                verify(d["title"]!=first and d["contexts"]==0 and d["mediaSources"]==0)
                native.invoke(p,"seekto",{"seekTime":.5})
                p.wait_for_function("()=>document.querySelector('audio').currentTime<2")
                native.invoke(p,"previoustrack")
                p.wait_for_function("title=>document.querySelector('.fd-songmeta b').textContent===title",arg=first)
                native.playback(p);registration(p);accurate(p)
                return snapshot(p)
            check("iOS-session-04 next/previous actually switch and reinstall lost actions",next_prev)
            def pause_reinstall():
                native.invoke(p,"pause");p.wait_for_function("()=>document.querySelector('audio').paused")
                accurate(p);before=native.state(p)
                clear(p,"visibilitychange")
                p.evaluate("()=>document.dispatchEvent(new Event('visibilitychange'))")
                registration(p);accurate(p)
                p.wait_for_timeout(350);after=native.state(p)
                verify(after["paused"] and abs(after["position"]-before["position"])<.2,"visibility must not autoplay")
                return snapshot(p)
            check("iOS-session-05 paused visibility reinstalls actions/state without autoplay",pause_reinstall)
            def pageshow():
                clear(p,"pageshow");p.evaluate("()=>window.dispatchEvent(new Event('pageshow'))")
                registration(p);accurate(p);verify(native.state(p)["paused"])
                native.invoke(p,"play");native.playback(p);registration(p);accurate(p)
                verify(native.state(p)["contexts"]==0 and native.state(p)["mediaSources"]==0)
                return snapshot(p)
            check("iOS-session-06 pageshow recovery plus explicit Play",pageshow)
            def reload():
                native.invoke(p,"pause");p.wait_for_function("()=>document.querySelector('audio').paused")
                p.reload();p.locator(".wave-title").wait_for()
                verify(native.state(p)["paused"],"reload may restore selection but not initiate play")
                registration(p)
                native.invoke(p,"play");native.playback(p);registration(p);accurate(p)
                verify(native.state(p)["contexts"]==0)
                qa.shot(p,"ios-session-state")
                return snapshot(p)
            check("iOS-session-07 reload paused and explicit OS Play reinstalls media state",reload)
            # Desktop comparison, with no synthetic reset on load (normal browser semantics).
            desk=context(browser,False);d=qa.setup_page(desk);qa.auth(d)
            d.evaluate("()=>{window.__qaSession.clearOnLoad=false}")
            def desktop():
                qa.play(d,items[0]["title"]);registration(d,False);accurate(d)
                data=snapshot(d);verify(data["contexts"]==1 and data["mediaSources"]==1,data)
                return data
            check("desktop position/seek± and audio graph unchanged",desktop)
            ios.close();desk.close()
        finally:
            # Release media handles and delete only our explicit QA copies.
            try:ios.close()
            except Exception:pass
            clean=native.ctx_for(browser);cp=qa.setup_page(clean);qa.auth(cp)
            for tid in ids:qa.mutation(cp,"music/local/"+str(tid),"DELETE")
            clean.close();browser.close()
    (OUT/"browser-session-state.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"Chromium iPhone Safari UA/MediaSession mock forgetting state; real approved local audio; NOT physical iPhone, WebKit/CarPlay or hardware output"},ensure_ascii=False,indent=2,default=lambda x:type(x).__name__),encoding="utf-8")
    print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES),flush=True)
    if any(c["status"]=="fail" for c in qa.CASES) or qa.ERRORS:raise AssertionError("Session state browser regression")
if __name__=="__main__":run()