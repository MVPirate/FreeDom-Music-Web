"""Stage4 codec performance with generated tones in valid WAV/MP3/FLAC containers.
No claims about real mastered songs or external streams."""
import os,time,json,uuid,subprocess,shutil,tempfile
from urllib.parse import quote
from playwright.sync_api import sync_playwright
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
from web_tests.launcher_stage3 import wav
from web_tests.load_stage4 import stats

def run():
    stage.configure();stage.OUT.mkdir(exist_ok=True)
    path=prepare("stage4media");app=preview.create_preview(path,"unexposed-stage4-media",lambda:None,mode="local")
    rights=os.getenv("FM_STAGE4_RIGHTS_AUDIO")=="1"; codecs=("ogg","mp3","flac") if rights else ("wav","mp3","flac")
    prefix="QA4codec-"+uuid.uuid4().hex[:8]
    records=[];errors=[]
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run"])
        context=qa.browser_context(browser);page=qa.setup_page(context);qa.auth(page)
        ids=[]
        try:
            for i,ext in enumerate(codecs):
                if rights:
                    source=stage.ROOT/".stage"/("rights-cleared-bach.ogg" if ext=="ogg" else "rights-cleared-bach-transcoded."+ext)
                    data=source.read_bytes()
                else:data=wav(210+i*20)
                if not rights and ext!="wav":
                    # Seekable output allows FLAC STREAMINFO total_samples and MP3 duration metadata.
                    from pathlib import Path
                    with tempfile.TemporaryDirectory(prefix="stage4codec-",dir=stage.ROOT/".stage") as tmp:
                        target=Path(tmp)/("generated."+ext)
                        subprocess.run([shutil.which("ffmpeg") or "ffmpeg","-v","error","-f","wav","-i","pipe:0","-f",ext,str(target)],input=data,check=True)
                        data=target.read_bytes()
                name=prefix+"-"+ext
                response=page.request.post(stage.ORIGIN+"/api/web/music/local?filename="+quote(name+"."+ext),data=data,
                    headers={"Origin":stage.ORIGIN,"X-CSRF":qa.get(page,"auth/me")["csrf"],"Content-Type":"application/octet-stream"})
                assert response.ok,(ext,response.status,response.text()[:250])
                track=response.json()["track"];tid=track["id"];name=track["title"];ids.append(tid)
                for n in range(5 if rights else 10):
                    try:
                        page.goto(stage.ORIGIN);page.locator(".wave-title").wait_for();qa.play(page,name)
                        page.wait_for_function("""()=>{let d=JSON.parse(document.querySelector('[data-testid=playback-diagnostics]').textContent||'{}');return d.playing!==undefined&&d.timeAdvanced!==undefined&&d.nonzeroAudio!==undefined}""",timeout=12000)
                        d=json.loads(page.locator("[data-testid=playback-diagnostics]").text_content());records.append({"codec":ext,"scenario":"fresh_reload","bytes":len(data),**d})
                    except Exception as e:errors.append({"codec":ext,"iteration":n,"error":str(e)[:200]})
                qa.shot(page,("rights-codec-" if rights else "codec-")+ext)
                # Same-session repeat, warm resolution where available (observed by cacheHit).
                for n in range(5):
                    try:
                        old=json.loads(page.locator("[data-testid=playback-diagnostics]").text_content())["started"]
                        qa.play(page,name)
                        page.wait_for_function("""old=>{let d=JSON.parse(document.querySelector('[data-testid=playback-diagnostics]').textContent||'{}');return d.started!==old&&d.playing!==undefined&&d.timeAdvanced!==undefined&&d.nonzeroAudio!==undefined}""",arg=old,timeout=12000)
                        d=json.loads(page.locator("[data-testid=playback-diagnostics]").text_content());records.append({"codec":ext,"scenario":"repeat_same_session","bytes":len(data),**d})
                    except Exception as e:errors.append({"codec":ext,"scenario":"repeat","error":str(e)[:200]})
                print(ext,sum(r["codec"]==ext for r in records),"samples",flush=True)
                (stage.OUT/("rights-codec-progress.json" if rights else "codec-progress.json")).write_text(json.dumps({"samples":records,"errors":errors},indent=2),encoding="utf-8")
                if rights:
                    # Release active range/stream handles before removing the isolated local copy.
                    page.locator("audio").evaluate("a=>{a.pause();a.removeAttribute('src');a.load()}")
                    page.goto("about:blank");page.wait_for_timeout(750)
                    context.close()
                    context=qa.browser_context(browser);page=qa.setup_page(context);qa.auth(page)
                    qa.mutation(page,"music/local/"+str(tid),"DELETE");ids.remove(tid)
        finally:
            if ids:
                page.goto("about:blank");page.wait_for_timeout(750);context.close()
                context=qa.browser_context(browser);page=qa.setup_page(context);qa.auth(page)
                for tid in ids:qa.mutation(page,"music/local/"+str(tid),"DELETE")
            context.close();browser.close()
    summaries={}
    for ext in codecs:
        for scenario in ("fresh_reload","repeat_same_session"):
            ss=[r for r in records if r["codec"]==ext and r["scenario"]==scenario]
            summaries[ext+"_"+scenario]={k:stats([r[k]-r["started"] for r in ss if k in r]) for k in ("playing","timeAdvanced","nonzeroAudio")}
            summaries[ext+"_"+scenario]["ttfb"]=stats([r["ttfbMs"] for r in ss if r.get("ttfbMs") is not None])
            summaries[ext+"_"+scenario]["cache_hits"]=sum(bool(r.get("cacheHit")) for r in ss)
    (stage.OUT/("rights-codec-perf.json" if rights else "codec-perf.json")).write_text(json.dumps({"scope":("Actual CC0 performance: Bach Cello Suite 1 Prelude performed by Chris/Fopseh; official Wikimedia OGG, derived local MP3/FLAC, loopback HTTP only; no hardware listening verification" if rights else "self-generated tones; valid WAV/MP3/FLAC codec streams over loopback HTTP; NOT licensed music recordings or real HTTPS; no hardware listening verification"),"source":("https://commons.wikimedia.org/wiki/File:Bach_Cello_Suite_1_Prelude_(BWV_1007)_Played_by_Chris.ogg" if rights else None),"license":("https://creativecommons.org/publicdomain/zero/1.0/" if rights else None),"summary":summaries,"errors":errors,"samples":records},indent=2),encoding="utf-8")
    print("Codec samples",len(records),"errors",len(errors),flush=True)

if __name__=="__main__":run()