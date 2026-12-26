"""Stage5 CarPlay/iOS native audio policy contract (Chromium mobile UA emulation).
Actual browser HTMLMediaElement local MP3, no user data, real iPhone or CarPlay proof.
"""
import json,hashlib,time,os
from urllib.parse import quote
from playwright.sync_api import sync_playwright
from web_stage import ROOT,STAGE
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage5"/"ios-native-audio"
IPHONE="Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Mobile/15E148 Safari/604.1"
def verify(value,msg="assertion failed"):assert value,msg
def ctx_for(browser,ios=False):
    options={"viewport":{"width":390 if ios else 1440,"height":844 if ios else 900},"locale":"ru-RU","service_workers":"block"}
    if ios:options.update(user_agent=IPHONE,is_mobile=True,has_touch=True,device_scale_factor=1)
    ctx=browser.new_context(**options)
    ctx.add_init_script("""(()=>{
      const iOS=/iPhone/.test(navigator.userAgent);
      if(iOS){try{Object.defineProperty(navigator,'platform',{get:()=> 'iPhone'});Object.defineProperty(navigator,'maxTouchPoints',{get:()=>5})}catch{}}
      const audit=window.__qaNative={contexts:0,mediaSources:0,filters:0,handlers:{},calls:[],audioSessionSet:0,bound:new WeakSet()};
      const Native=window.AudioContext||window.webkitAudioContext;
      if(Native){class Captured extends Native{constructor(...args){super(...args);audit.contexts++}createMediaElementSource(a){audit.mediaSources++;audit.bound.add(a);return super.createMediaElementSource(a)}createBiquadFilter(){audit.filters++;return super.createBiquadFilter()}};window.AudioContext=Captured;if(window.webkitAudioContext)window.webkitAudioContext=Captured}
      const m=navigator.mediaSession;if(m){const set=m.setActionHandler.bind(m);m.setActionHandler=(name,fn)=>{audit.handlers[name]=fn;audit.calls.push({name,registered:typeof fn==='function'});try{return set(name,fn)}catch{}}}
      audit.invoke=(name,detail={})=>{const h=audit.handlers[name];if(typeof h!=='function')throw Error('Missing media action '+name);h({action:name,...detail})};
      try{let value='auto';Object.defineProperty(navigator,'audioSession',{configurable:true,value:{get type(){return value},set type(v){audit.audioSessionSet++;value=v}}})}catch{}
    })()""")
    def route(r):
        if r.request.url.startswith((stage.ORIGIN+"/","data:","blob:")):r.continue_()
        else:qa.ERRORS.append("blocked external request");r.abort()
    ctx.route("**/*",route)
    return ctx
def approved():
    manifest=STAGE/"stage5-own"/"inventory.json"
    rows=json.loads(manifest.read_text(encoding="utf-8"))["tracks"]
    files=[]
    for row in (rows[0],rows[5]):
        p=(manifest.parent/"serving"/row["file"]).resolve()
        verify(p.is_relative_to(STAGE) and p.is_file() and row["license"])
        verify(hashlib.sha256(p.read_bytes()).hexdigest()==row["sha256"])
        files.append(p)
    bach=STAGE/"rights-cleared-bach-transcoded.mp3"
    verify(hashlib.sha256(bach.read_bytes()).hexdigest()=="4b6cd54e0824ddc7603419bae9ba4f3e5604adf7c869c9d66a8bc85dba0a329d")
    return [bach,*files]
def upload(p,files):
    items=[]
    for f in files:
        r=p.request.post(stage.ORIGIN+"/api/web/music/local?filename="+quote(f.name),data=f.read_bytes(),headers={"Origin":stage.ORIGIN,"X-CSRF":qa.get(p,"auth/me")["csrf"],"Content-Type":"application/octet-stream"})
        verify(r.ok,(f.name,r.status))
        items.append(r.json()["track"])
    return items
def state(p):
    return p.evaluate("""()=>{const a=document.querySelector('audio');return {paused:a.paused,muted:a.muted,volume:a.volume,position:a.currentTime,duration:a.duration||0,readyState:a.readyState,src:a.currentSrc,contexts:window.__qaNative.contexts,mediaSources:window.__qaNative.mediaSources,currentBound:window.__qaNative.bound.has(a),filters:window.__qaNative.filters,registered:Object.fromEntries(Object.entries(window.__qaNative.handlers).map(([k,v])=>[k,typeof v==='function'])),title:document.querySelector('.fd-songmeta b')?.textContent,audioSessionSet:window.__qaNative.audioSessionSet}}""")
def invoke(p,name,detail=None):p.evaluate("args=>window.__qaNative.invoke(args[0],args[1])",[name,detail or {}])
def playback(p):
    p.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.readyState>=2&&a.currentTime>.05}",timeout=12000)
def check(name,fn,critical=False):
    try:return qa.check(name,fn,critical)
    finally:
        OUT.mkdir(exist_ok=True)
        (OUT/"progress.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS},ensure_ascii=False,indent=2,default=lambda v:type(v).__name__),encoding="utf-8")
def run():
    stage.OUT=OUT;stage.configure();qa.OUT=OUT;OUT.mkdir(parents=True,exist_ok=True)
    path=prepare("stage5media");app=preview.create_preview(path,"unexposed-ios-native",lambda:None,mode="local")
    files=approved();copies={1:[],2:[]}
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run"])
            ios=ctx_for(browser,True);p=qa.setup_page(ios);qa.auth(p)
            items=upload(p,files);copies[1]=[x["id"] for x in items]
            check("iOS Free cold login never autoplays",lambda:verify(state(p)["paused"]))
            def start_queue():
                p.goto(stage.ORIGIN+"/library?section=local");p.get_by_role("tab",name="Своя музыка",exact=True).click()
                rows=p.locator(".music-row .title-button");rows.first.wait_for();verify(rows.count()>=3)
                rows.first.click();playback(p);before=state(p);p.wait_for_timeout(800);after=state(p)
                verify(after["position"]>before["position"]+.2 and not after["muted"] and after["volume"]>0)
                verify(after["contexts"]==0 and after["mediaSources"]==0,"iOS native must not create AudioContext or bind media source")
                verify(after["src"].startswith(stage.ORIGIN+"/api/web/music/"))
                qa.shot(p,"ios-native-playing")
                return after
            check("iOS Free actual local MP3 native progression without graph",start_queue,True)
            def handlers():
                a=state(p)["registered"]
                verify(all(a.get(k) for k in ("play","pause","nexttrack","previoustrack","seekto")))
                verify(not a.get("seekbackward",False) and not a.get("seekforward",False),"iOS must remove seek± handlers")
                return a
            check("iOS MediaSession uses skip controls not seek±10",handlers)
            def next_prev():
                first=state(p)["title"];invoke(p,"nexttrack")
                p.wait_for_function("old=>document.querySelector('.fd-songmeta b').textContent!==old",arg=first);playback(p)
                second=state(p)["title"];verify(second!=first)
                # Previous semantics: once past 3 seconds restart current track.
                # Seek to <1s before invoking actual previous-track handler.
                invoke(p,"seekto",{"seekTime":.5})
                p.wait_for_function("()=>document.querySelector('audio').currentTime<2")
                invoke(p,"previoustrack");p.wait_for_function("title=>document.querySelector('.fd-songmeta b').textContent===title",arg=first)
                playback(p);verify(state(p)["mediaSources"]==0)
            check("iOS MediaSession next and previous change actual tracks",next_prev)
            def seek():
                invoke(p,"seekto",{"seekTime":6})
                p.wait_for_function("()=>document.querySelector('audio').currentTime>=5.8")
                verify(state(p)["contexts"]==0)
            check("iOS scrub seekto preserved",seek)
            def pause_play():
                start=state(p)["src"];invoke(p,"pause");invoke(p,"pause")
                p.wait_for_function("()=>document.querySelector('audio').paused")
                invoke(p,"play");invoke(p,"play");playback(p)
                verify(state(p)["src"]==start and state(p)["mediaSources"]==0)
            check("iOS MediaSession Play/Pause idempotent native",pause_play)
            def reload():
                p.reload();p.locator(".wave-title").wait_for()
                verify(state(p)["paused"],"reload may restore selection but never autoplay")
                verify(state(p)["contexts"]==0 and state(p)["mediaSources"]==0)
            check("iOS reload restores paused without graph",reload)
            # Desktop comparison in same isolated local library/user, fresh browser context.
            desk=ctx_for(browser);d=qa.setup_page(desk);qa.auth(d)
            def desktop():
                qa.play(d,items[0]["title"]);a=state(d)
                verify(a["contexts"]==1 and a["mediaSources"]==1 and a["filters"]>0,a)
                verify(a["registered"].get("seekforward") and a["registered"].get("seekbackward"))
                return a
            check("desktop Free graph and seek± controls unchanged",desktop)
            # Premium desktop EQ entitlement + graph (own separate QA fixture account).
            premium=ctx_for(browser);pr=qa.setup_page(premium);qa.auth(pr,"Premium")
            eq_items=upload(pr,[files[0]]);copies[2]=[x["id"] for x in eq_items]
            def eq():
                qa.nav(pr,"Профиль");pr.get_by_role("button",name="Эквалайзер",exact=True).click()
                pr.locator(".fd-eq").wait_for()
                verify(pr.request.get(stage.ORIGIN+"/api/web/equalizer").ok)
                pr.locator(".fd-eq").get_by_role("button",name="Закрыть",exact=True).click()
                qa.play(pr,eq_items[0]["title"]);a=state(pr)
                verify(a["contexts"]==1 and a["mediaSources"]==1 and a["filters"]>0,a)
                return a
            check("desktop Premium EQ and audio graph unchanged",eq)
            qa.mutation(pr,"equalizer","PUT",{"enabled":True,"gains":[1,2,3,4,5],"presets":{}})
            premium_ios=ctx_for(browser,True);pi=qa.setup_page(premium_ios);qa.auth(pi,"Premium")
            def ios_premium_native():
                verify(qa.get(pi,"equalizer")["enabled"] is True)
                qa.play(pi,eq_items[0]["title"]);a=state(pi)
                verify(a["contexts"]==0 and a["mediaSources"]==0 and not a["currentBound"],a)
                return a
            check("iOS Premium saved EQ enabled remains native until explicit activation",ios_premium_native)
            def activate():
                before=state(pi)
                pi.get_by_role("button",name="Эквалайзер",exact=True).first.click()
                panel=pi.locator(".fd-eq");panel.wait_for()
                panel.get_by_role("button",name="Включить обработку звука",exact=True).click()
                pi.wait_for_function("()=>{const a=document.querySelector('audio');return window.__qaNative.mediaSources>=1&&window.__qaNative.bound.has(a)&&!a.paused}",timeout=12000)
                after=state(pi)
                verify(after["title"]==before["title"] and after["position"]>=max(0,before["position"]-1))
                qa.shot(pi,"ios-premium-explicit-eq")
                return after
            check("iOS Premium explicit EQ activation binds graph and retains playing track",activate)
            def revert():
                before=state(pi)
                pi.locator(".fd-eq").get_by_role("button",name="Вернуться к системному воспроизведению",exact=True).click()
                pi.wait_for_function("()=>{const a=document.querySelector('audio');return !window.__qaNative.bound.has(a)&&!a.paused&&a.readyState>=2}",timeout=12000)
                after=state(pi);verify(after["mediaSources"]==before["mediaSources"] and after["title"]==before["title"])
                verify(after["position"]>=max(0,before["position"]-1))
                qa.shot(pi,"ios-premium-native-restored")
                return after
            check("iOS Premium return to native recreates unbound media and resumes",revert)
            ios.close();desk.close();premium.close();premium_ios.close()
            # Release all streams before removing only isolated uploaded copies.
            for uid,ids in copies.items():
                clean=ctx_for(browser);cp=qa.setup_page(clean);qa.auth(cp,"Premium" if uid==2 else "Free")
                for tid in ids:qa.mutation(cp,"music/local/"+str(tid),"DELETE")
                clean.close()
            browser.close()
    finally:
        (OUT/"browser-native-audio.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"iPhone Safari UA/Chromium device emulation, real authorized local MP3 decoder; not physical iPhone/WebKit/CarPlay or hardware sound"},ensure_ascii=False,indent=2,default=lambda x:type(x).__name__),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES),flush=True)
        if any(c["status"]=="fail" for c in qa.CASES) or qa.ERRORS:raise AssertionError("Native audio policy browser regression failure")
if __name__=="__main__":run()