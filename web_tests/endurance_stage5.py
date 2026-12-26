"""Stage 5 isolated browser endurance. Real monotonic runtime, no video, no external traffic."""
import json,os,statistics,time,hashlib
from collections import Counter,deque
from urllib.parse import quote,urlsplit
import psutil
from playwright.sync_api import sync_playwright
from web_stage import ROOT,STAGE
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview

OUT=ROOT/"evidence-stage5"
SECONDS=min(3600,max(30,int(os.getenv("FM_STAGE5_SECONDS","1800"))))
BASELINE=os.getenv("FM_STAGE5_BASELINE")=="1"
DB="stage5baseline" if BASELINE else "stage5endurance"
TARGET=OUT/("endurance-baseline.json" if BASELINE else "endurance.json")

def system():
    proc=psutil.Process()
    children=proc.children(recursive=True)
    rss=0;count=0
    for p in [proc,*children]:
        try:rss+=p.memory_info().rss;count+=1
        except (psutil.NoSuchProcess,psutil.AccessDenied):pass
    return {"system_ram_percent":psutil.virtual_memory().percent,"cpu_percent":psutil.cpu_percent(.25),"process_tree_rss_mb":round(rss/2**20,2),"processes":count,"python_rss_mb":round(proc.memory_info().rss/2**20,2)}

def run():
    OUT.mkdir(exist_ok=True);stage.PORT=8786;stage.ORIGIN="http://127.0.0.1:8786";stage.configure();qa.OUT=OUT
    path=prepare(DB);app=preview.create_preview(path,"unexposed-stage5-endurance",lambda:None,mode="preview" if BASELINE else "local")
    uploaded=[];approved_inventory=[]
    samples=[];errors=[];events=Counter();recent=deque(maxlen=50);resources=[];switches=0;streak=0;last_track=None
    started=None;status="not_started";phase="initial";last_action=0;last_diag=None
    def save():
        duration=round(time.monotonic()-started,2) if started else 0
        data={"approved_inventory":approved_inventory,"target_s":SECONDS,"actual_s":duration,"status":status,"phase":phase,"switches":switches,"samples":samples,"errors":errors,"network_events":dict(events),"last_requests":list(recent),"resource_samples":resources,"scope":("loopback synthetic WAV playback-only baseline, pre-final frontend" if BASELINE else "local authorized original test compositions + CC0 Bach, actual MP3 browser streams; not third-party catalog or live staging") + "; standalone Chromium headless, no recording; process tree RSS; no hardware sound verification"}
        TARGET.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
    initial=system()
    if initial["system_ram_percent"]>=85 or initial["cpu_percent"]>=90:
        status="not_started_resource_headroom";resources.append(initial);save();return
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=qa.browser_context(browser);page=qa.setup_page(ctx)
            ctx.add_init_script("""(()=>{const q=window.__fmQA2={timers:0,intervals:0,playing:0,waiting:0,stalled:0,errors:0,ended:0,unhandled:0};const todo=new Set(),repeat=new Set();const st=window.setTimeout,ct=window.clearTimeout,si=window.setInterval,ci=window.clearInterval;window.setTimeout=function(fn,delay,...args){if(typeof fn!=='function')return st(fn,delay,...args);let id=st(function(...a){todo.delete(id);q.timers=todo.size;return fn(...a)},delay,...args);todo.add(id);q.timers=todo.size;return id};window.clearTimeout=function(id){todo.delete(id);q.timers=todo.size;return ct(id)};window.setInterval=function(fn,delay,...args){const id=si(fn,delay,...args);repeat.add(id);q.intervals=repeat.size;return id};window.clearInterval=function(id){repeat.delete(id);q.intervals=repeat.size;return ci(id)};for(const e of ['playing','waiting','stalled','error','ended'])document.addEventListener(e,ev=>{if(ev.target instanceof HTMLAudioElement)q[e==='error'?'errors':e]++},true);window.addEventListener('unhandledrejection',()=>q.unhandled++)})();""")
            def log_response(r):
                u=urlsplit(r.url)
                if u.netloc!="127.0.0.1:8786":return
                events["response"]+=1
                if r.status>=400:events["http_"+str(r.status)]+=1
                recent.append({"event":"response","path":u.path,"status":r.status,"time_s":round(time.monotonic()-started,2) if started else None})
            page.on("response",log_response)
            page.on("requestfailed",lambda r:(events.update(["requestfailed"]),recent.append({"event":"requestfailed","path":urlsplit(r.url).path,"failure":r.failure,"time_s":round(time.monotonic()-started,2) if started else None})))
            page.on("pageerror",lambda e:errors.append({"phase":phase,"type":"pageerror","message":str(e)[:300]}))
            qa.auth(page)
            if BASELINE:
                album=next(a for a in qa.get(page,"music/search?q=Studio")["albums"] if a["title"]=="Studio Sessions")
                page.goto(stage.ORIGIN+"/album/"+quote(str(album["id"]),safe=""));page.locator(".music-row").first.wait_for()
                page.locator(".music-row .title-button").first.click()
            else:
                manifest=STAGE/"stage5-own"/"inventory.json"
                rows=json.loads(manifest.read_text(encoding="utf-8"))["tracks"]
                files=[]
                for row in rows:
                    source=(manifest.parent/"serving"/row["file"]).resolve()
                    assert source.is_relative_to(STAGE) and source.is_file() and row["license"]
                    assert hashlib.sha256(source.read_bytes()).hexdigest()==row["sha256"]
                    files.append((source,row))
                bach=STAGE/"rights-cleared-bach-transcoded.mp3"
                if bach.is_file():
                    bh="4b6cd54e0824ddc7603419bae9ba4f3e5604adf7c869c9d66a8bc85dba0a329d"
                    assert hashlib.sha256(bach.read_bytes()).hexdigest()==bh
                    files.append((bach,{"title":"Bach Prelude (Chris/Fopseh)","sha256":bh,"license":"CC0"}))
                assert len(files)>=3 and len({r["sha256"] for _,r in files})==len(files)
                for source,row in files:
                    response=page.request.post(stage.ORIGIN+"/api/web/music/local?filename="+quote(source.name),data=source.read_bytes(),
                        headers={"Origin":stage.ORIGIN,"X-CSRF":qa.get(page,"auth/me")["csrf"],"Content-Type":"application/octet-stream"})
                    assert response.ok,(source.name,response.status)
                    track=response.json()["track"];uploaded.append(track["id"])
                    approved_inventory.append({"title":track["title"],"sha256":row["sha256"],"license":row["license"]})
                qa.nav(page,"Медиатека")
                page.get_by_role("tab",name="Своя музыка",exact=True).click()
                page.locator(".music-row").first.wait_for()
                page.locator(".music-row .title-button").first.click()
            page.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.currentTime>.05}")
            page.get_by_role("button",name="Очередь",exact=True).click()
            repeat=page.locator(".fd-queue").get_by_role("button",name="Повтор:",exact=False)
            repeat.click();repeat.click()
            if not BASELINE:assert page.locator(".fd-queue .fd-history-row").count()>=len(approved_inventory),"local queue must contain all approved recordings"
            page.locator(".fd-queue").get_by_role("button",name="Закрыть",exact=True).click()
            started=time.monotonic();status="running";save()
            while time.monotonic()-started<SECONDS:
                elapsed=time.monotonic()-started
                phase="playback_only" if BASELINE or elapsed<SECONDS/3 else "playback_glass" if elapsed<2*SECONDS/3 else "navigation_actions"
                try:
                    if not BASELINE and phase=="playback_glass" and page.url!=stage.ORIGIN+"/":qa.nav(page,"Главная")
                    if not BASELINE and phase=="navigation_actions" and elapsed-last_action>=25:
                        last_action=elapsed
                        n=int(elapsed//25)%5
                        if n==0:qa.nav(page,"Медиатека")
                        elif n==1:qa.nav(page,"Главная");page.locator("audio").evaluate("a=>a.currentTime=Math.min(5,a.duration/2)")
                        elif n==2:qa.full(page);page.wait_for_timeout(500);qa.close_full(page)
                        elif n==3:
                            qa.nav(page,"Главная");page.locator(".fd-player").get_by_role("button",name="Лайк",exact=True).click()
                        else:
                            page.get_by_role("button",name="Очередь",exact=True).click()
                            rows=page.locator(".fd-queue .fd-history-row")
                            if rows.count()>1:rows.nth(1).get_by_role("button",name="Выше",exact=True).click()
                            page.locator(".fd-queue").get_by_role("button",name="Закрыть",exact=True).click()
                    page.wait_for_timeout(5000)
                    snap=page.evaluate("""()=>{let a=document.querySelector('audio'),c=document.querySelector('canvas'),d=JSON.parse(document.querySelector('[data-testid=playback-diagnostics]').textContent||'{}');return {playing:!a.paused,currentTime:a.currentTime,readyState:a.readyState,duration:a.duration||0,audioError:a.error?.code||null,contexts:window.__fmQA.audio,webgl:window.__fmQA.webgl,heap:performance.memory?.usedJSHeapSize??null,diagnostic:d,audioElements:document.querySelectorAll('audio').length,timing:window.__fmQA2,canvas:c?{fps:c.dataset.fps,quality:c.dataset.qualityTier,frames:c.dataset.frames}:null,route:location.pathname}}""")
                    snap.update({"elapsed_s":round(time.monotonic()-started,2),"phase":phase,"resource":system()})
                    if snap["diagnostic"].get("id")!=last_track:
                        if last_track is not None:switches+=1
                        last_track=snap["diagnostic"].get("id")
                    samples.append(snap);resources.append(snap["resource"])
                    # Distinguish instant track transition from persistent playback failure.
                    if not snap["playing"] or snap["readyState"]<2:
                        page.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.readyState>=2}",timeout=6500)
                    if snap["contexts"]!=1 or snap["audioElements"]!=1 or snap["audioError"]:raise RuntimeError("invalid audio graph/state")
                    if snap["timing"] and snap["timing"]["unhandled"]:raise RuntimeError("unhandled browser rejection")
                    last_diag=snap["diagnostic"]
                    high=snap["resource"]["system_ram_percent"]>=85 or snap["resource"]["cpu_percent"]>=90
                    streak=streak+1 if high else 0
                    if streak>=3:
                        status="stopped_resource_headroom";save();break
                except Exception as e:
                    try:
                        state=page.evaluate("""()=>{let a=document.querySelector('audio');return {route:location.pathname,search:document.querySelector('input[type=search]')?.value,audio:a?{paused:a.paused,currentTime:a.currentTime,readyState:a.readyState,error:a.error?.code}:null,diagnostic:document.querySelector('[data-testid=playback-diagnostics]')?.textContent,rows:document.querySelectorAll('.music-row').length,network:navigator.onLine}}""")
                    except Exception:state=None
                    errors.append({"phase":phase,"elapsed_s":round(time.monotonic()-started,2),"type":type(e).__name__,"message":str(e)[:350],"last_state":state,"recent":list(recent)[-10:]})
                    status="failed";save();break
                save()
                if len(samples)%12==0:print("endurance",phase,round(time.monotonic()-started),switches,snap["resource"],flush=True)
            if status=="running":status="pass" if time.monotonic()-started>=SECONDS and not errors else "incomplete_or_failed"
            ctx.close()
            if uploaded:
                clean=qa.browser_context(browser);cp=qa.setup_page(clean);qa.auth(cp)
                for tid in uploaded:qa.mutation(cp,"music/local/"+str(tid),"DELETE")
                clean.close()
            browser.close()
    except Exception as e:
        errors.append({"phase":phase,"type":type(e).__name__,"message":str(e)[:350]});status="failed"
    finally:
        save();print(status,round(time.monotonic()-started,2) if started else 0,switches,len(errors),flush=True)
if __name__=="__main__":run()