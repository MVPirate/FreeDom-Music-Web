"""Stage 6 independent loopback QA: comparable performance + natural audio transitions.
Uses synthetic accounts/tones only. Native iOS policy is Chromium UA emulation,
never hardware/Safari/CarPlay proof. No accelerated playback or seek-to-end.
"""
from __future__ import annotations
import argparse, base64, json, math, os, shutil, statistics, subprocess, time, uuid
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlsplit
import numpy as np
import psutil
from playwright.sync_api import sync_playwright
import web_stage
from web_stage import ROOT
from web_stage.store import prepare, connect
from web_tests import browser_stage4 as stage, browser_stage3 as qa, preview
from web_tests.browser_ios_native import IPHONE

PORT=int(os.environ.get("FM_STAGE6_QA_PORT","8786"))
ORIGIN=f"http://127.0.0.1:{PORT}"
OUT=ROOT/"evidence-stage6"
TIMEOUT=15000
SIZES=[(320,568),(360,640),(375,667),(375,812),(390,844),(393,852),(402,874),(412,915),(428,926),(430,932),(440,956),(768,1024),(820,1180),(1024,768),(1280,720),(1366,768),(1440,900),(1536,864),(1920,1080),(844,390),(568,320),(932,430)]
NATIVE_INIT="""(()=>{const q=window.__s6qa={events:[],counts:{},contexts:0,sourceNodes:0,ids:new WeakMap(),nextID:1,requests:0,observers:0,errors:[]};
 const AC=window.AudioContext||window.webkitAudioContext;if(AC){class Cap extends AC{constructor(...a){super(...a);q.contexts++}createMediaElementSource(...a){q.sourceNodes++;return super.createMediaElementSource(...a)}}window.AudioContext=Cap;if(window.webkitAudioContext)window.webkitAudioContext=Cap}
 const id=a=>{if(!q.ids.has(a))q.ids.set(a,q.nextID++);return q.ids.get(a)};q.id=id;
 for(const type of ['loadstart','loadedmetadata','canplay','play','playing','pause','waiting','stalled','ended','error','emptied','abort','suspend','seeking','seeked']){
 document.addEventListener(type,e=>{const a=e.target;if(!(a instanceof HTMLAudioElement))return;const entry={type,time:performance.now(),src:(a.currentSrc||a.src).split('?')[0].split('/').at(-1),id:id(a),pos:a.currentTime,duration:Number.isFinite(a.duration)?a.duration:0,paused:a.paused,muted:a.muted,volume:a.volume,ready:a.readyState,error:a.error?.code||null};q.counts[type]=(q.counts[type]||0)+1;q.events.push(entry);if(q.events.length>10000)q.events.shift()},true)}
 window.addEventListener('unhandledrejection',()=>q.errors.push('unhandledrejection'));window.addEventListener('error',()=>q.errors.push('window error'));
 const ms=navigator.mediaSession;if(ms){const original=ms.setActionHandler.bind(ms);q.actions={};ms.setActionHandler=(name,fn)=>{q.actions[name]=fn;try{return original(name,fn)}catch{}}}
})();"""
LAUNCH_ARGS=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"]

def dump(name,obj):
    OUT.mkdir(parents=True,exist_ok=True)
    file=OUT/name;tmp=file.with_suffix(file.suffix+".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2,default=str),encoding="utf-8");tmp.replace(file)
def summarize(xs):
    if not xs:return None
    data=sorted(xs);return {"n":len(xs),"p50_ms":round(statistics.median(data),2),"p95_ms":round(data[max(0,math.ceil(.95*len(data))-1)],2),"max_ms":round(max(data),2)}
def system():
    proc=psutil.Process(); rss=0; count=0
    for p in [proc,*proc.children(recursive=True)]:
        try:rss+=p.memory_info().rss;count+=1
        except (psutil.NoSuchProcess,psutil.AccessDenied):pass
    return {"ram_pct":psutil.virtual_memory().percent,"cpu_pct":psutil.cpu_percent(.15),"process_tree_rss_mib":round(rss/2**20,2),"processes":count}
def context(browser,mobile=True):
    cfg=dict(viewport={"width":390 if mobile else 1440,"height":844 if mobile else 900},locale="ru-RU",service_workers="block")
    if mobile:cfg.update(user_agent=IPHONE,is_mobile=True,has_touch=True,device_scale_factor=1)
    ctx=browser.new_context(**cfg);ctx.add_init_script(NATIVE_INIT)
    ctx.route("**/*",lambda route:route.continue_() if route.request.url.startswith((ORIGIN+"/","data:","blob:")) else route.abort())
    return ctx
def get(p,path):
    r=p.request.get(ORIGIN+"/api/web/"+path)
    assert r.ok,(path,r.status,r.text()[:100]);return r.json()
def shot(p,name):
    folder=OUT/"screens";folder.mkdir(parents=True,exist_ok=True);p.screenshot(path=str(folder/(name+".png")),timeout=20000)
def click_visible(p,selector):
    loc=p.locator(selector+":visible").first
    loc.wait_for(timeout=TIMEOUT);loc.click(timeout=TIMEOUT)
def auth(p,profile="Free",fresh=True):
    p.goto(ORIGIN,wait_until="domcontentloaded")
    if fresh or p.locator(".login").is_visible():
        p.get_by_text("Войти через Telegram",exact=True).click()
        p.get_by_role("link",name=profile,exact=True).click()
    p.locator(".wave-title").wait_for(timeout=TIMEOUT)
    u=get(p,"auth/me");assert u["id"]==(2 if profile=="Premium" else 1);return u
def nav(p,path):
    # Both desktop sidebar and mobile bottom bar use links. Avoid direct navigation.
    el=p.locator(f'a[href="{path}"]:visible').first
    if el.count():el.click(timeout=TIMEOUT)
    else:
        names={"/":"Главная","/library":"Медиатека","/search":"Поиск"}
        mobile=p.get_by_role("navigation",name="Основная навигация").get_by_role("link",name=names[path],exact=True)
        if mobile.count():mobile.click(timeout=TIMEOUT)
        else:p.get_by_role("button",name=names[path],exact=True).first.click(timeout=TIMEOUT)
    p.wait_for_function("path=>location.pathname===path",arg=path,timeout=TIMEOUT)
def seekable_play(p):
    p.wait_for_function("""()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.readyState>=2&&a.currentTime>.02}""",timeout=TIMEOUT)
def snapshot(p):
    return p.evaluate("""()=>{const a=document.querySelector('audio'),q=window.__s6qa;return {audioElements:document.querySelectorAll('audio').length,id:a?q.id(a):null,src:a?(a.currentSrc||a.src).split('?')[0].split('/').at(-1):null,currentTime:a?.currentTime||0,duration:Number.isFinite(a?.duration)?a.duration:0,paused:a?.paused,muted:a?.muted,volume:a?.volume,readyState:a?.readyState,error:a?.error?.code||null,contexts:q.contexts,sourceNodes:q.sourceNodes,events:q.counts,heap:performance.memory?.usedJSHeapSize??null,route:location.pathname,docVisible:document.visibilityState,errors:q.errors,mediaActions:Object.fromEntries(Object.entries(q.actions||{}).map(([k,v])=>[k,typeof v==='function']))}}""")
def ensure_native(p):
    st=snapshot(p);assert st["audioElements"]==1 and st["contexts"]==0 and st["sourceNodes"]==0 and not st["muted"] and st["volume"]>0 and not st["error"],st
    return st
def queue_repeat(p):
    # Desktop layout always contains queue. For mobile full player use the actual menu.
    q=p.get_by_role("button",name="Очередь",exact=True).filter(visible=True)
    if not q.count():
        mobile=p.locator('.fd-mobile-player-menu:visible')
        if mobile.count():mobile.click()
        else:
            click_visible(p,'button[aria-label="Открыть большой плеер"],button[aria-label="Большой плеер"],button.fd-cover')
            if not p.get_by_role("button",name="Очередь",exact=True).filter(visible=True).count():
                p.get_by_role("button",name="Дополнительные действия",exact=True).filter(visible=True).first.click()
        q=p.get_by_role("button",name="Очередь",exact=True).filter(visible=True)
    q.first.click(timeout=TIMEOUT)
    panel=p.locator(".fd-queue");panel.wait_for(timeout=TIMEOUT)
    repeat=panel.get_by_role("button",name="Повтор:",exact=False)
    for _ in range(3):
        if "очередь" in repeat.inner_text().lower():break
        repeat.click()
    assert "очередь" in repeat.inner_text().lower()
    panel.get_by_role("button",name="Закрыть",exact=True).click()
    if p.locator(".fd-full").is_visible():p.locator(".fd-full").get_by_role("button",name="Закрыть",exact=True).first.click()
def configure():
    # strict per-run isolated synthetic directory; stage modules import STAGE by value.
    isolated=ROOT/".stage"/("stage6-qa-"+uuid.uuid4().hex)
    isolated.mkdir(parents=True);assert isolated.is_relative_to(ROOT/".stage")
    web_stage.STAGE=isolated
    from web_stage import local_media
    local_media.STAGE=isolated
    stage.PORT=PORT;stage.ORIGIN=ORIGIN;stage.OUT=OUT;stage.configure();qa.OUT=OUT
    path=prepare("stage5perf")
    assert path.is_relative_to(isolated)
    return isolated,path
def performance(browser,runs=5):
    timing={}; raw=[]; net=[]
    def measure(name,fn,record):
        t=time.perf_counter();value=fn();ms=(time.perf_counter()-t)*1000
        timing.setdefault(name,[]).append(ms);record[name]=round(ms,2);return value
    for i in range(runs):
        ctx=context(browser,True);p=ctx.new_page();p.set_default_timeout(TIMEOUT)
        count=Counter();p.on("response",lambda r:count.update([urlsplit(r.url).path.split("/")[1] if r.url.startswith(ORIGIN) else "outside"]))
        record={}
        measure("cold_login_screen",lambda:(p.goto(ORIGIN,wait_until="domcontentloaded"),p.get_by_text("Войти через Telegram",exact=True).wait_for()),record)
        p.get_by_text("Войти через Telegram",exact=True).click()
        measure("login_to_home",lambda:(p.get_by_role("link",name="Free",exact=True).click(),p.locator(".wave-title").wait_for()),record)
        measure("warm_reload_home",lambda:(p.reload(wait_until="domcontentloaded"),p.locator(".wave-title").wait_for()),record)
        def library():
            nav(p,"/library")
            p.locator(".music-row,.favorite-row").first.wait_for()
        measure("library_first_rows",library,record)
        def likes():
            tab=p.get_by_role("tab",name="Любимые",exact=False)
            if tab.count():tab.first.click()
            p.locator(".music-row,.favorite-row").first.wait_for()
        measure("favorites_first_rows",likes,record)
        def search():
            if not p.get_by_role("searchbox",name="Поиск музыки").filter(visible=True).count():nav(p,"/search")
            p.get_by_role("searchbox",name="Поиск музыки").filter(visible=True).first.fill("Black FlaG3")
            p.get_by_role("button",name="Слушать Black FlaG3",exact=False).wait_for()
        measure("search_render",search,record)
        def play():
            p.get_by_role("button",name="Слушать Black FlaG3",exact=False).click();seekable_play(p)
        measure("play_to_time_progress",play,record)
        record["media"]=ensure_native(p)
        record["request_counts"]=dict(count);raw.append(record);net.append(sum(count.values()))
        if i==0:shot(p,"perf-mobile")
        ctx.close();print("perf",i+1,record["warm_reload_home"],flush=True)
        dump("perf-progress.json",{"raw":raw,"summaries":{k:summarize(v) for k,v in timing.items()}})
    assets=ROOT/"web"/"dist"/"assets"
    result={"scope":"isolated synthetic loopback, Chromium iPhone UA, mocked provider, no real device/network","runs":runs,"summary":{k:summarize(v) for k,v in timing.items()},"requests_total":net,"raw":raw,"assets_bytes":{p.name:p.stat().st_size for p in assets.glob("index-*")},"system":system()}
    dump("performance.json",result);return result
def tones(directory,duration):
    # Four genuinely different created signals; direct formats with known frequencies.
    ffmpeg=shutil.which("ffmpeg");assert ffmpeg
    files=[]
    for i,(freq,ext) in enumerate(((440,"wav"),(660,"mp3"),(880,"m4a"),(1100,"flac"))):
        path=directory/f"QA-tone-{freq}.{ext}"
        args=[ffmpeg,"-v","error","-nostdin","-f","lavfi","-i",f"sine=frequency={freq}:sample_rate=44100:duration={duration}","-af","volume=0.6","-metadata",f"title=QA tone {freq}","-metadata","artist=FreeDom QA generated signal","-threads","1"]
        if ext=="mp3":args+=["-c:a","libmp3lame","-b:a","96k"]
        if ext=="m4a":args+=["-c:a","aac","-b:a","96k"]
        args+=[str(path)];subprocess.run(args,check=True)
        files.append((path,freq,ext))
    return files
def upload(p,files):
    items=[]
    for f,freq,ext in files:
        r=p.request.post(ORIGIN+"/api/web/music/local?filename="+quote(f.name),data=f.read_bytes(),headers={"Origin":ORIGIN,"X-CSRF":get(p,"auth/me")["csrf"],"Content-Type":"application/octet-stream"})
        assert r.ok,(f.name,r.status,r.text()[:150]);t=r.json()["track"];items.append({"track":t,"freq":freq,"format":ext})
    return items
def native_capture(p,expected,destination):
    # Do NOT create or bind any AudioContext. Chromium captureStream records decoded
    # element output, NOT hardware speaker or iPhone postmix.
    result=p.evaluate("""async()=>{const a=document.querySelector('audio');if(!a?.captureStream||!window.MediaRecorder)return {unavailable:true};let stream,rec;try{stream=a.captureStream();rec=new MediaRecorder(stream,{mimeType:'audio/webm;codecs=opus'});const chunks=[];rec.ondataavailable=e=>{if(e.data.size)chunks.push(e.data)};const data=await new Promise((resolve,reject)=>{rec.onerror=()=>reject(Error('recorder error'));rec.onstop=()=>resolve(new Blob(chunks,{type:rec.mimeType}));rec.start();setTimeout(()=>{if(rec.state!=='inactive')rec.stop()},420)});let bits=new Uint8Array(await data.arrayBuffer()),raw='';for(let i=0;i<bits.length;i+=32768)raw+=String.fromCharCode(...bits.slice(i,i+32768));return {base64:btoa(raw),tracks:stream.getAudioTracks().length}}catch(e){return {unavailable:true,reason:String(e).slice(0,120)}}finally{if(rec?.state==='recording')rec.stop();stream?.getTracks().forEach(t=>t.stop())}}""")
    if not result.get("base64"):return result
    destination.write_bytes(base64.b64decode(result["base64"]))
    pcm=subprocess.check_output([shutil.which("ffmpeg"),"-v","error","-i",str(destination),"-f","f32le","-ac","1","-ar","16000","-"])
    raw=np.frombuffer(pcm,dtype=np.float32);assert len(raw)>1000
    window=raw*np.hanning(len(raw));spec=np.abs(np.fft.rfft(window));freq=np.fft.rfftfreq(len(raw),1/16000)
    dominant=float(freq[np.argmax(spec[1:])+1]);amplitudes={int(f):float(spec[np.abs(freq-f)<15].max(initial=0)) for f in (440,660,880,1100)}
    ratio=amplitudes[int(expected)]/max(1e-8,max(v for f,v in amplitudes.items() if f!=expected))
    rms=float(np.sqrt(np.mean(raw**2)))
    return {"capture":"decoded MediaElement stream; not device speaker", "dominant_hz":round(dominant,2),"expected_hz":expected,"rms":round(rms,5),"other_tone_ratio":round(ratio,2),"seconds":round(len(raw)/16000,3),"pass":abs(dominant-expected)<20 and rms>.001 and ratio>4}
def start_local(p,items):
    p.goto(ORIGIN+"/library?section=local");p.locator(".music-row,.favorite-row").first.wait_for(timeout=TIMEOUT)
    # Stage5 tab visible; Stage6 may use direct local section.
    tab=p.get_by_role("tab",name="Своя музыка",exact=True)
    if tab.count():tab.first.click()
    rows=p.locator(".music-row .title-button,.favorite-row .favorite-play")
    rows.first.wait_for(timeout=TIMEOUT);assert rows.count()>=len(items)
    rows.first.click();seekable_play(p)
def event_proof(events):
    # Count distinct natural transitions only after the previous element emitted ended.
    seen=None;ended=None;gaps=[];load_to_play=[];load_started={};changed=0;natural=0;manual=0;by_source=Counter();event_counts=Counter();same_source_load_restart=0;previous_load=None
    for e in events:
        event_counts[e["type"]]+=1
        if e["type"]=="loadstart":
            if previous_load==e["src"]:same_source_load_restart+=1
            previous_load=e["src"];load_started[e["src"]]=e["time"]
        if e["type"]=="ended":ended=e
        if e["type"]!="playing" or e["paused"] or e["ready"]<2 or not e["src"]:continue
        by_source[e["src"]]+=1
        load=load_started.pop(e["src"],None)
        if load is not None and e["time"]>=load:load_to_play.append(e["time"]-load)
        if seen and seen!=e["src"]:
            changed+=1
            if ended and ended["src"]==seen and e["time"]>=ended["time"]:
                natural+=1;gaps.append(e["time"]-ended["time"])
            else:manual+=1
            ended=None
        seen=e["src"]
    return {"distinct_changes":changed,"natural_ended_to_playing":natural,"other_changes":manual,"ended_to_playing_ms":summarize(gaps),"playing_by_source":dict(by_source),"event_count":len(events),"event_counts":dict(event_counts),"same_source_load_restarts":same_source_load_restart,"loadstart_to_playing_ms":summarize(load_to_play)}
def endurance(browser,dir,seconds,minimum,short,mobile=True,capture=False,mixed=False):
    mode="natural-short" if short else ("native-endurance" if mobile else "desktop-endurance")+("-mixed" if mixed else "")
    filename=mode+".json"; duration=2.3 if short else 28
    files=tones(dir,duration);ctx=context(browser,mobile);p=ctx.new_page();p.set_default_timeout(TIMEOUT)
    errors=[];samples=[];captures=[];recent=0;started=None;finished=None;last=None;switches=0;streak=0;counts=Counter();status="initial";items=[];events_final=[];actions=[];last_action=0;last_event_save=0;last_pos=None;advancing_since=None
    p.on("pageerror",lambda e:errors.append(str(e)[:200]))
    p.on("response",lambda r:counts.update(["http_"+str(r.status)]))
    p.on("requestfailed",lambda r:counts.update(["requestfailed"]))
    def save():
        result={"event_proof":event_proof(events_final),"controlled_actions":actions,"scope":"synthetic local WAV/MP3/M4A/FLAC, "+("Chromium iPhone UA native policy" if mobile else "Chromium desktop graph")+"; actual monotonic time, no accelerated playback, no hardware proof","status":status,"target_seconds":seconds,"actual_seconds":round((finished or time.monotonic())-started,2) if started else 0,"minimum_transitions":minimum,"transitions":switches,"samples":samples,"captures":captures,"errors":errors,"network":dict(counts),"inventory":[{"format":x["format"],"freq":x["freq"]} for x in items]}
        dump(filename,result);return result
    try:
        auth(p);items=upload(p,files);start_local(p,items);queue_repeat(p)
        started=time.monotonic();status="running"
        while time.monotonic()-started<seconds or switches<minimum:
            if time.monotonic()-started>max(seconds*2,seconds+minimum*8+60,minimum*8+120):raise RuntimeError("natural transition count timeout")
            st=snapshot(p)
            if st["errors"] or errors:raise RuntimeError("browser error")
            if st["audioElements"]!=1 or st["error"] or st["muted"] or st["volume"]<=0:raise RuntimeError(f"unhealthy audio: {st}")
            if mobile and (st["contexts"] or st["sourceNodes"]):raise RuntimeError("native policy created audio graph")
            # Count only actual distinct 'playing' sources; old events cannot count.
            if st["src"] and st["readyState"]>=2 and not st["paused"]:
                now=time.monotonic()
                if last_pos is None or last_pos[0]!=st["src"] or abs(st["currentTime"]-last_pos[1])>.015:
                    advancing_since=now
                elif advancing_since is not None and now-advancing_since>8:
                    raise RuntimeError("position persistently stuck despite active playing")
                last_pos=(st["src"],st["currentTime"])
                if last is not None and st["src"]!=last:
                    switches+=1
                last=st["src"]
                if capture and st["currentTime"]<duration-.8 and (not captures or captures[-1]["transition"]!=switches) and (short or switches%5==0):
                    track=next((x for x in items if str(x["track"]["id"])==last),None)
                    if track:
                        out=dir/f"capture-{len(captures):02}.webm";c=native_capture(p,track["freq"],out);c["source"]=last;c["transition"]=switches;captures.append(c)
                        if c.get("pass") is False:raise RuntimeError(f"decoded element capture mismatch: {c}")
            elif st["readyState"]<2 or st["paused"]:
                p.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.readyState>=2}",timeout=TIMEOUT)
            elapsed=time.monotonic()-started
            if mixed and elapsed-last_action>=45:
                last_action=elapsed;idx=len(actions)%4
                before=snapshot(p)
                if idx==0:nav(p,"/")
                elif idx==1:nav(p,"/library")
                elif idx==2:
                    click_visible(p,'button[aria-label="Открыть большой плеер"],button.fd-cover')
                    p.wait_for_timeout(250)
                    p.locator(".fd-full").get_by_role("button",name="Закрыть",exact=True).first.click()
                else:
                    ctx.set_offline(True)
                    try:p.wait_for_timeout(800)
                    finally:ctx.set_offline(False)
                    p.wait_for_function("()=>{const a=document.querySelector('audio');return navigator.onLine&&a&&!a.paused&&a.readyState>=2}",timeout=TIMEOUT)
                after=snapshot(p)
                actions.append({"elapsed_s":round(elapsed,2),"kind":["home","library","full_open_close","offline_online_800ms"][idx],"before_element":before["id"],"after_element":after["id"]})
                if mobile and before["id"]!=after["id"]:raise RuntimeError("native audio element remounted during UI/network action")
            if elapsed-recent>=5 or not samples:
                recent=elapsed;res=system();samples.append(dict(elapsed_s=round(elapsed,2),state=st,resource=res,switches=switches))
                streak=streak+1 if res["ram_pct"]>=85 or res["cpu_pct"]>=90 else 0
                if streak>=3:status="stopped_resource_headroom";break
                if elapsed-last_event_save>=60:
                    events_final=p.evaluate("window.__s6qa.events");dump(mode+"-events.json",events_final);last_event_save=elapsed
                if len(samples)%12==0:print(mode,round(elapsed),switches,res,flush=True)
                save()
            p.wait_for_timeout(120 if short else 600)
        if status=="running":status="pass" if time.monotonic()-started>=seconds and switches>=minimum else "incomplete"
    except Exception as exc:
        errors.append(str(exc)[:700]);status="failed"
    finally:
        finished=time.monotonic()
        try:events_final=p.evaluate("window.__s6qa.events");dump(mode+"-events.json",events_final)
        except Exception:pass
        ctx.close()
        if status=="pass" and event_proof(events_final)["natural_ended_to_playing"]<minimum:
            status="failed";errors.append("insufficient event-confirmed natural transitions")
        result=save();print(mode,status,result["actual_seconds"],switches,event_proof(events_final),flush=True)
    return result

def viewport_matrix(browser):
    """Geometry sweep: every requested CSS viewport, using a single actual page.
    Physical notches, keyboards and Safari gestures remain separate tests.
    """
    ctx=context(browser,True);p=ctx.new_page();p.set_default_timeout(TIMEOUT);errors=[];cases=[]
    p.on("pageerror",lambda e:errors.append(str(e)[:150]));auth(p)
    p.get_by_role("button",name="Моя волна",exact=True).click();seekable_play(p)
    initial=snapshot(p)["id"]
    for w,h in SIZES:
        c={"width":w,"height":h}
        try:
            p.set_viewport_size({"width":w,"height":h})
            mobile=w<=740 or (w<=950 and h<=500 and w>h)
            p.locator(".shell-mobile" if mobile else ".shell-sidebar").wait_for(timeout=TIMEOUT)
            p.wait_for_timeout(120)
            data=p.evaluate("""()=>{let b=document.querySelector('.fd-player')?.getBoundingClientRect(),n=document.querySelector('.fd-tide-nav')?.getBoundingClientRect();return {vw:innerWidth,vh:innerHeight,layoutOverflow:document.documentElement.scrollWidth-innerWidth,player:b?{x:b.x,y:b.y,w:b.width,h:b.height}:null,nav:n?{x:n.x,y:n.y,w:n.width,h:n.height}:null,tabs:document.querySelectorAll('.fd-tide-nav a').length,hit:[...document.querySelectorAll('.fd-tide-nav a')].map(a=>{let b=a.getBoundingClientRect();return Math.min(b.width,b.height)})}}""")
            assert data["layoutOverflow"]<=1,data
            if mobile:
                assert data["tabs"]==3 and min(data["hit"])>=44 and data["nav"],data
                assert data["player"]["y"]+data["player"]["h"]<=data["nav"]["y"]+1,data
            else:assert not data["tabs"],data
            assert snapshot(p)["id"]==initial
            shot(p,f"viewport-{w}x{h}-home")
            click_visible(p,"button.fd-cover")
            full=p.locator(".fd-full");full.wait_for(timeout=TIMEOUT)
            overflow=full.evaluate("""e=>{const b=e.querySelector('.fd-fullbody'),c=e.querySelector('.fd-transport');return {body:b.scrollWidth-b.clientWidth,transport:c.scrollWidth-c.clientWidth}}""")
            assert all(v<=1 for v in overflow.values()),overflow
            shot(p,f"viewport-{w}x{h}-full")
            full.get_by_role("button",name="Закрыть",exact=True).click()
            assert snapshot(p)["id"]==initial
            c.update(status="pass",geometry=data,fullOverflow=overflow)
        except Exception as exc:
            c.update(status="fail",error=str(exc)[:400])
            if p.locator(".fd-full").is_visible():
                try:p.locator(".fd-full").get_by_role("button",name="Закрыть",exact=True).click(timeout=1500)
                except Exception:pass
        cases.append(c);dump("viewport-matrix.json",{"scope":"CSS viewport synthetic Chromium iPhone UA; not a physical device","cases":cases,"errors":errors})
        print("viewport",w,h,c["status"],flush=True)
    ctx.close()
    if errors or any(c["status"]!="pass" for c in cases):raise RuntimeError("viewport matrix failure")

def main():
    global OUT
    parser=argparse.ArgumentParser();parser.add_argument("mode",choices=["perf","viewport","short","native","desktop"]);parser.add_argument("--out",type=Path);parser.add_argument("--seconds",type=int,default=1800);parser.add_argument("--runs",type=int,default=5);parser.add_argument("--minimum",type=int,default=0);parser.add_argument("--capture",action="store_true");parser.add_argument("--mixed",action="store_true");args=parser.parse_args()
    if args.out:OUT=args.out.resolve()
    OUT.mkdir(parents=True,exist_ok=True)
    if system()["ram_pct"]>=85:raise RuntimeError("Insufficient PC memory headroom")
    directory,path=configure();app=preview.create_preview(path,"unexposed-stage6-qa",lambda:None,mode="preview" if args.mode in ("perf","viewport") else "local")
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge" if os.name=="nt" else None,headless=True,args=LAUNCH_ARGS)
        if args.mode=="perf":performance(browser,args.runs)
        elif args.mode=="viewport":viewport_matrix(browser)
        else:
            result=endurance(browser,directory,args.seconds,args.minimum,args.mode=="short",args.mode!="desktop",args.capture,args.mixed)
            if result["status"]!="pass":raise RuntimeError("Stage6 endurance test incomplete or failed")
        browser.close()
if __name__=="__main__":main()
