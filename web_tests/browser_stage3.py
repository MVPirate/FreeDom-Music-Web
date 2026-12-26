"""Isolated Stage 3 browser QA. No production service or external network."""
import base64
import json
import math
import os
import shutil
import statistics
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import quote
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare, connect
from web_tests.preview import create_preview
from web_tests.provider import ORIGIN
from web_tests.browser import serve

SIZES=[(2560,1440),(1920,1080),(1440,900),(1366,768),(1280,720),(1024,768),(768,1024),(430,932),(390,844),(360,800)]
OUT=ROOT/"evidence-stage3"
SMOKE=os.getenv("FM_STAGE3_SMOKE")=="1"
PERF=os.getenv("FM_STAGE3_PERF")=="1"
VIDEO=os.getenv("FM_STAGE3_VIDEO")=="1"
CASES=[]
ERRORS=[]
METRICS={}
def check(name,fn,critical=False):
    started=time.perf_counter()
    try:
        result=fn()
        CASES.append(dict(case=name,status="pass",ms=round((time.perf_counter()-started)*1000),detail=result))
        print("PASS",name,flush=True)
        return result
    except Exception as e:
        CASES.append(dict(case=name,status="fail",detail=str(e)[:800],ms=round((time.perf_counter()-started)*1000)))
        print("FAIL",name,str(e)[:350],flush=True)
        if critical:raise
        return None

def browser_context(browser, reduced=False):
    ctx=browser.new_context(viewport={"width":1440,"height":900}, locale="ru-RU",service_workers="block",reduced_motion="reduce" if reduced else "no-preference")
    ctx.add_init_script("""window.__fmQA={audio:0,webgl:0};const AC=window.AudioContext;window.AudioContext=class extends AC{constructor(...a){super(...a);window.__fmQA.audio++}};const get=HTMLCanvasElement.prototype.getContext;HTMLCanvasElement.prototype.getContext=function(t,...a){const c=get.call(this,t,...a);if(c&&['webgl','webgl2','experimental-webgl'].includes(t))window.__fmQA.webgl++;return c};""")
    def route(r):
        if r.request.url.startswith((ORIGIN+"/","data:","blob:")):r.continue_()
        else:
            ERRORS.append("blocked external request: "+r.request.url.split("?")[0])
            r.abort()
    ctx.route("**/*",route)
    return ctx

def setup_page(ctx):
    p=ctx.new_page()
    p.set_default_timeout(6500)
    p.on("pageerror",lambda e:ERRORS.append(str(e)))
    return p

def auth(p,profile="Free",fresh=True):
    p.goto(ORIGIN,wait_until="domcontentloaded")
    if fresh or p.locator(".login").is_visible():
        p.get_by_text("Войти через Telegram",exact=True).click()
        p.get_by_role("link",name=profile,exact=True).click()
    p.locator(".wave-title").wait_for()
    me=p.request.get(ORIGIN+"/api/web/auth/me")
    assert me.ok
    u=me.json(); assert u["id"]==(2 if profile=="Premium" else 1)
    return {"id":u["id"], "plan":u["rights"]["plan"]}

def get(p,path):
    r=p.request.get(ORIGIN+"/api/web/"+path)
    assert r.ok,(path,r.status,r.text()[:300])
    return r.json()

def mutation(p,path,method="POST",body=None,expect=None):
    csrf=get(p,"auth/me")["csrf"]
    r=p.request.fetch(ORIGIN+"/api/web/"+path,method=method,headers={"Origin":ORIGIN,"X-CSRF":csrf},data=body)
    if expect is not None:
        assert r.status==expect,(path,r.status,r.text()[:200]);return
    assert r.ok,(path,r.status,r.text()[:300])
    return r.json() if r.status!=204 else None

def nav(p,label):
    p.locator("aside").get_by_role("link",name=label,exact=True).click();p.wait_for_timeout(500)

def shot(p,name,size=None):
    screens=OUT/"screens";screens.mkdir(parents=True,exist_ok=True)
    if size:p.set_viewport_size({"width":size[0],"height":size[1]})
    p.wait_for_timeout(260)
    assert p.evaluate("document.documentElement.scrollWidth <= innerWidth+1"),name
    p.screenshot(path=str(screens/(name+".png")),timeout=20000)
    if VIDEO:p.wait_for_timeout(2300)
    if size:p.set_viewport_size({"width":1440,"height":900})

def find(p,title):
    p.get_by_role("searchbox",name="Поиск музыки").fill(title)
    p.get_by_role("button",name="Слушать "+title,exact=True).wait_for()

def play(p,title):
    find(p,title)
    p.get_by_role("button",name="Слушать "+title,exact=True).click()
    p.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.currentTime>.05&&a.readyState>=2}",timeout=12000)
    assert p.locator("audio").evaluate("a=>a.src.startsWith(location.origin+'/api/web/music/')"),"not an authenticated HTTP stream"

def full(p):
    p.get_by_role("button",name="Открыть расширенный плеер",exact=True).click()
    p.get_by_role("dialog",name="Расширенный плеер").wait_for()
def close_full(p):
    p.get_by_role("dialog",name="Расширенный плеер").get_by_role("button",name="Закрыть",exact=True).click()

def summarize(values):
    if not values:return None
    s=sorted(values)
    return {"n":len(s),"p50_ms":round(statistics.median(s),2),"p95_ms":round(s[max(0,math.ceil(.95*len(s))-1)],2),"max_ms":round(max(s),2)}

def perf(p,titles,count=20,profile="preview"):
    series={"cold_prepare":[],"prepared_next":[],"prepare":[],"ttfb":[],"can_play":[],"time_advanced":[],"nonzero_audio":[]}
    samples=[]
    def diagnostic():
        return p.locator("[data-testid=playback-diagnostics]").evaluate("e=>JSON.parse(e.textContent||'null')")
    def sample(action,kind):
        old=diagnostic() or {}; previous=old.get("started",-1)
        p.evaluate("performance.clearResourceTimings()")
        action()
        p.wait_for_function("""old=>{const e=document.querySelector('[data-testid=playback-diagnostics]');const d=e&&JSON.parse(e.textContent||'null');return d&&d.started!==old&&d.playing!==undefined&&d.timeAdvanced!==undefined&&d.nonzeroAudio!==undefined}""",arg=previous,timeout=14000)
        d=diagnostic()
        samples.append({"scenario":kind,**d})
        (OUT/("perf-local-partial.json" if profile=="local" else "perf-partial.json")).write_text(json.dumps(samples,ensure_ascii=False,indent=2),encoding="utf-8")
        if len(samples)%5==0:print("performance samples",len(samples),flush=True)
        observed="prepared_next" if d.get("cacheHit") else "cold_prepare"
        series[observed].append(d["playing"]-d["started"])
        pairs={"prepare":("prepareEnd","prepareStart"),"can_play":("canPlay","started"),"time_advanced":("timeAdvanced","started"),"nonzero_audio":("nonzeroAudio","started")}
        for key,(a,b) in pairs.items():
            if a in d and b in d:series[key].append(d[a]-d[b])
        if d.get("ttfbMs") is not None:series["ttfb"].append(d["ttfbMs"])
    for i in range(count):
        p.goto(ORIGIN,wait_until="domcontentloaded");p.locator(".wave-title").wait_for()
        title=titles[i%len(titles)];find(p,title)
        sample(lambda:p.get_by_role("button",name="Слушать "+title,exact=True).click(),"fresh_browser_reload")
    nav(p,"Медиатека")
    p.get_by_role("tab",name="Треки",exact=True).click()
    rows=p.locator(".music-row .title-button");rows.first.click()
    p.wait_for_function("()=>!document.querySelector('audio').paused")
    for i in range(count):
        if i and i%5==0:
            rows.first.click();p.wait_for_function("()=>!document.querySelector('audio').paused")
        p.wait_for_timeout(350)
        sample(lambda:p.get_by_role("button",name="Следующий трек",exact=True).click(),"next_queue_after_warm")
    result={k:summarize(v) for k,v in series.items()}
    result["qualification"]="Loopback isolated HTTP, categorized by player cacheHit=true/false; cold prepare means no client-cached resolution, not cold server WAV byte cache. Not external-source timings."
    result["samples"]=samples
    METRICS["perf"]={k:v for k,v in result.items() if k!="samples"}
    (OUT/("perf-local.json" if profile=="local" else "perf.json")).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    return METRICS["perf"]

def record_start(ctx,p):
    temp=ROOT/".stage"/("stage3-film-"+uuid.uuid4().hex)
    temp.mkdir(); frames=[];cdp=ctx.new_cdp_session(p)
    def frame(event):
        stamp=event.get("metadata",{}).get("timestamp",time.time())
        filename=temp/f"frame-{len(frames):06d}.jpg";filename.write_bytes(base64.b64decode(event["data"]))
        frames.append((filename,stamp))
        try:cdp.send("Page.screencastFrameAck",{"sessionId":event["sessionId"]})
        except Exception:pass
    cdp.on("Page.screencastFrame",frame);cdp.send("Page.startScreencast",{"format":"jpeg","quality":74,"maxWidth":1440,"maxHeight":900,"everyNthFrame":1})
    return cdp,temp,frames,frame

def record_finish(data):
    cdp,temp,frames,handler=data;cdp.send("Page.stopScreencast");cdp.remove_listener("Page.screencastFrame",handler)
    if len(frames)<30:raise RuntimeError("Too few captured frames")
    concat=temp/"frames.ffconcat"
    with concat.open("w",encoding="utf-8",newline="\n") as f:
        f.write("ffconcat version 1.0\n")
        for i,(p,t) in enumerate(frames):
            duration=max(.001,frames[i+1][1]-t) if i+1<len(frames) else .04
            f.write("file '"+p.name+"'\nduration "+str(duration)+"\n")
        f.write("file '"+frames[-1][0].name+"'\n")
    output=OUT/"freedom-web-stage3-demo.mp4"
    binary=shutil.which("ffmpeg")
    if not binary:raise RuntimeError("ffmpeg not installed")
    subprocess.run([binary,"-hide_banner","-loglevel","error","-y","-f","concat","-safe","0","-i",str(concat),"-vf","fps=30,format=yuv420p","-c:v","libx264","-preset","fast","-crf","23","-movflags","+faststart",str(output)],check=True)
    result={"frames":len(frames),"captured_seconds":round(frames[-1][1]-frames[0][1],2),"bytes":output.stat().st_size,"audio_track":"none; actual synthetic music playback in browser"}
    METRICS["video"]=result
    (OUT/"video-metrics.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    return result

def run():
    OUT.mkdir(exist_ok=True)
    path=prepare("stage3perf" if PERF else "stage3browser")
    with connect(path) as db:
        db.execute("UPDATE users SET is_premium=1 WHERE id=2")
    app=create_preview(path,"unexposed-test-control",lambda:None)
    try:
        with serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=browser_context(browser);page=setup_page(ctx)
            page.goto(ORIGIN);page.locator(".login").wait_for()
            shot(page,"01-login")
            film=record_start(ctx,page) if VIDEO else None
            try:
                check("Free signed synthetic OIDC auth",lambda:auth(page),True)
                shot(page,"02-home")
                if PERF:
                    check("20× search and 20× next",lambda:perf(page,["Black FlaG3","everybodysgonnawannadancewithme"],20),True)
                    return
                check("search",lambda:(find(page,"everybodysgonnawannadancewithme"),shot(page,"03-search"))[1])
                check("server playback",lambda:play(page,"everybodysgonnawannadancewithme"),True)
                page.locator("audio").evaluate("a=>a.dataset.stage3='persistent'")
                nav(page,"Главная")
                check("reactive Liquid Glass",lambda:page.locator("canvas[data-signal='reactive']").wait_for(state="attached",timeout=10000))
                shot(page,"04-playing")
                def like_dislike():
                    mutation(page,"data/reactions/101","PUT",{"reaction":"like"})
                    assert get(page,"data/library?category=likes")["total"]>0
                    mutation(page,"data/reactions/102","PUT",{"reaction":"dislike"})
                    assert any(x["id"]==102 for x in get(page,"data/library?category=dislikes")["items"])
                    return "server reactions persisted"
                check("like/dislike persistence",like_dislike)
                nav(page,"Медиатека");shot(page,"05-library")
                for name,tab in [("06-likes","Любимые"),("07-dislikes","Дизлайки")]:
                    def capture_tab(name=name,tab=tab):
                        page.get_by_role("tab",name=tab,exact=False).first.click();shot(page,name)
                    check("tab "+tab,capture_tab)
                def detail_routes():
                    data=get(page,"music/search?q=Studio")
                    for kind,items in [("artist",data["artists"]),("album",data["albums"])]:
                        if not items:
                            data=get(page,"music/search?q=");items=data[kind+"s"]
                        assert items
                        page.goto(ORIGIN+"/"+kind+"/"+quote(str(items[0]["id"]),safe=""));page.locator(".detail-banner").wait_for();shot(page,"08-"+kind)
                    return "detail routes rendered"
                check("artist/album",detail_routes)
                title="QA Stage 3 "+uuid.uuid4().hex[:6]
                playlist=None
                def playlist_api():
                    nonlocal playlist
                    p=mutation(page,"data/playlists",body={"title":title})
                    playlist=p["id"]
                    p=mutation(page,"data/playlists/"+str(playlist)+"/tracks",body={"track_ids":[101,102],"version":p["version"]})
                    p=mutation(page,"data/playlists/"+str(playlist)+"/order","PUT",{"track_ids":[102,101],"version":p["version"]})
                    assert [x["id"] for x in get(page,"data/playlists/"+str(playlist))["tracks"]]==[102,101]
                    page.goto(ORIGIN+"/playlist/"+str(playlist));page.locator(".music-page").wait_for();shot(page,"09-playlist")
                    return {"playlist_id":playlist,"order":[102,101]}
                check("playlist create add reorder via authenticated API",playlist_api)
                def playlist_ui():
                    nav(page,"Медиатека")
                    page.get_by_role("button",name="Плейлист",exact=True).first.click()
                    dialog=page.locator(".music-dialog");dialog.wait_for();shot(page,"10-create-playlist")
                    dialog.get_by_label("Название",exact=True).fill("QA UI "+uuid.uuid4().hex[:6])
                    dialog.get_by_role("button",name="Сохранить",exact=True).click()
                    page.wait_for_url("**/playlist/*");page.get_by_role("button",name="Редактировать",exact=True).click()
                    page.locator(".music-dialog").wait_for();shot(page,"10b-edit-playlist");page.keyboard.press("Escape")
                check("create modal UI",playlist_ui)
                def queue():
                    play(page,"Black FlaG3")
                    page.get_by_role("button",name="Очередь",exact=True).click();shot(page,"11-queue");page.locator(".fd-queue").get_by_role("button",name="Закрыть",exact=True).click()
                check("queue UI",queue)
                def history():
                    page.get_by_role("button",name="История",exact=True).click();shot(page,"12-history");page.locator(".fd-history").get_by_role("button",name="Закрыть",exact=True).click()
                    return {"total":get(page,"data/history")["total"]}
                check("server history",history)
                def import_ui():
                    nav(page,"Медиатека")
                    page.get_by_role("button",name="Импорт плейлиста",exact=False).first.click();shot(page,"13-import");page.keyboard.press("Escape")
                check("import dialog UI",import_ui)
                def import_api():
                    p=mutation(page,"data/imports/preview",body={"provider":"yandex","url":"https://music.yandex.ru/users/demo/playlists/1?fixture_count=5"})
                    assert p["synthetic"] and p["total"]==5
                    job=mutation(page,"data/imports",body={"preview_id":p["id"],"title":"QA synthetic import"})
                    for _ in range(50):
                        job=get(page,"data/imports/"+str(job["id"]))
                        if job["status"] in ("completed","cancelled","failed"):break
                        page.wait_for_timeout(100)
                    assert job["status"]=="completed" and job["processed"]==job["total"],job
                    return {k:job[k] for k in ("status","added","duplicates","not_found","review","errors","processed","total")}
                check("synthetic import server flow",import_api)
                def expanded():
                    play(page,"everybodysgonnawannadancewithme")
                    full(page);shot(page,"14-expanded-player")
                    page.locator(".fd-lines").wait_for();shot(page,"15-lyrics")
                    close_full(page)
                check("expanded player and lyrics",expanded)
                def hotkeys():
                    nav(page,"Главная");p=page
                    p.locator("body").click(position={"x":700,"y":110})
                    before=p.locator("audio").evaluate("a=>a.paused")
                    p.keyboard.press("Space");p.wait_for_function("(b)=>document.querySelector('audio').paused!==b",arg=before)
                    p.keyboard.press("Control+k")
                    assert p.get_by_role("searchbox").evaluate("e=>e===document.activeElement")
                check("hotkeys",hotkeys)
                def reload_restore():
                    play(page,"Black FlaG3");nav(page,"Главная");page.wait_for_timeout(500)
                    page.reload();page.locator(".wave-title").wait_for();page.wait_for_timeout(500)
                    assert page.locator("audio").evaluate("a=>a.paused")
                    assert "Black FlaG3" in page.locator(".fd-player .fd-songmeta b").inner_text() and page.locator(".wave-title").inner_text()=="Моя волна"
                    return "restored paused, no autoplay"
                check("reload restoration",reload_restore)
                nav(page,"Профиль");shot(page,"16-profile")
                def free_eq():
                    page.get_by_role("button",name="Эквалайзер",exact=True).click();page.get_by_text("FreeDom Premium",exact=True).wait_for();shot(page,"17-premium")
                check("Free EQ gate",free_eq)
                def responsive():
                    nav(page,"Главная")
                    for size in ([SIZES[2]] if SMOKE else SIZES):
                        page.set_viewport_size({"width":size[0],"height":size[1]});page.wait_for_timeout(180)
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1"),size
                        box=page.locator(".fd-player").bounding_box()
                        assert box and box["y"]>=0 and box["y"]+box["height"]<=size[1]+1,(size,box)
                        if size in [(390,844),(1280,720),(360,800)]:shot(page,f"18-responsive-{size[0]}x{size[1]}")
                    page.set_viewport_size({"width":1440,"height":900})
                    return list(SIZES if not SMOKE else [SIZES[2]])
                check("10 responsive viewports",responsive)
                def accounts():
                    other=browser_context(browser,reduced=True);premium=setup_page(other);auth(premium,"Premium")
                    tab=setup_page(ctx);tab.goto(ORIGIN);tab.locator(".wave-title").wait_for()
                    assert get(tab,"auth/me")["id"]==1 and get(page,"auth/me")["id"]==1
                    assert get(premium,"auth/me")["id"]==2
                    if playlist:
                        r=premium.request.get(ORIGIN+"/api/web/data/playlists/"+str(playlist));assert r.status in (403,404),r.status
                    nav(premium,"Профиль");premium.get_by_role("button",name="Эквалайзер",exact=True).click();premium.locator(".fd-eq").wait_for();shot(premium,"19-premium-eq")
                    other.close();tab.close()
                    return "separate contexts, same-account two tabs; no cross-account playlist"
                check("two accounts and tabs Premium EQ",accounts)
                METRICS["browser_resources"]=page.evaluate("window.__fmQA")
                if VIDEO:page.wait_for_timeout(5000)
            finally:
                if film:check("screencast",lambda:record_finish(film))
                ctx.close();browser.close()
    finally:
        METRICS["browser_errors"]=ERRORS
        METRICS["screenshots"]=len(list((OUT/"screens").glob("*.png")))
        (OUT/("perf-run.json" if PERF else "browser-qa.json")).write_text(json.dumps({"cases":CASES,"metrics":METRICS},ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps({"cases":CASES,"metrics":METRICS},ensure_ascii=False),flush=True)
        if ERRORS or any(c["status"]=="fail" for c in CASES):raise AssertionError("Browser QA raised failures; see browser-qa.json")

if __name__=="__main__":run()
