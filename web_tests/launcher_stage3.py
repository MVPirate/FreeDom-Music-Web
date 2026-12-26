"""End-to-end launch/stop smoke for the real owner commands, using generated test audio only."""
import io, json, math, os, struct, subprocess, time, urllib.request, wave, uuid
from pathlib import Path
from playwright.sync_api import sync_playwright
from web_stage import ROOT, STAGE
from web_tests.browser_stage3 import browser_context, setup_page, auth, get, mutation, play, shot, nav, perf, ERRORS, METRICS
from web_tests.provider import ORIGIN

def wav(freq):
    buf=io.BytesIO()
    with wave.open(buf,"wb") as w:
        w.setparams((1,2,16000,0,"NONE","not compressed"))
        w.writeframes(b"".join(struct.pack("<h",int(3000*math.sin(2*math.pi*freq*i/16000))) for i in range(16000*12)))
    return buf.getvalue()

def running():
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ORIGIN+"/api/web/auth/ready",timeout=.4) as r:
            return r.status==200
    except Exception:return False

def run():
    output=ROOT/"evidence-stage3";output.mkdir(exist_ok=True)
    records=[]
    env=os.environ.copy();env.update(FM_PREVIEW_NO_BROWSER="1",PYTHONDONTWRITEBYTECODE="1",PYTHONUTF8="1",TEMP=str(STAGE),TMP=str(STAGE))
    for mode in ("preview","local"):
        if running():raise RuntimeError("Port not free; no process touched")
        log=STAGE/("launcher-stage3-"+mode+".log")
        with log.open("wb") as stdout:
            proc=subprocess.Popen(["cmd.exe","/d","/c","Start-FreeDom-Web.cmd",mode],cwd=ROOT,env=env,stdout=stdout,stderr=subprocess.STDOUT,creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                for _ in range(300):
                    if running():break
                    if proc.poll() is not None:raise RuntimeError("Start cmd exited: "+str(proc.returncode))
                    time.sleep(.2)
                else:raise RuntimeError("Start cmd timeout")
                with sync_playwright() as pw:
                    browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
                    ctx=browser_context(browser);page=setup_page(ctx)
                    auth(page);assert get(page,"music/mode")["mode"]==mode
                    extra={}
                    if mode=="local":
                        prefix=os.getenv("FM_QA_RECOVER_PREFIX") or "QA-"+uuid.uuid4().hex[:8];titles=[prefix+"-"+str(i) for i in range(6)]
                        nav(page,"Медиатека")
                        page.get_by_role("button",name="Добавить файлы",exact=True).click()
                        dialog=page.locator(".music-dialog");dialog.wait_for()
                        dialog.locator("input[type=file]").first.set_input_files([{"name":t+".wav","mimeType":"audio/wav","buffer":wav(220+i*25)} for i,t in enumerate(titles)])
                        dialog.get_by_role("button",name="Добавить в локальный каталог",exact=True).click()
                        for t in titles:dialog.get_by_role("status").get_by_text(t+".wav",exact=False).wait_for(timeout=15000)
                        if not os.getenv("FM_QA_RECOVER_PREFIX"):shot(page,"20-local-upload")
                        dialog.get_by_role("button",name="Закрыть",exact=True).click()
                        ids=[]
                        try:
                            entries=get(page,"music/local?limit=100")["tracks"]
                            ids=[x["id"] for x in entries if x["title"] in titles]
                            assert len(ids)==len(titles),(len(ids),len(titles))
                            play(page,titles[0]);shot(page,"21-local-http-play")
                            extra={"selected_generated_wav":len(ids),"actual_http_stream":True,"audio_contexts_while_playing":page.evaluate("window.__fmQA.audio"),"diagnostics":json.loads(page.locator("[data-testid=playback-diagnostics]").text_content() or "null")}
                            assert extra["audio_contexts_while_playing"]==1
                            if os.getenv("FM_STAGE3_LOCAL_PERF")=="1":
                                perf(page,titles,20,profile="local")
                        finally:
                            for id in ids:
                                mutation(page,"music/local/"+str(id),"DELETE")
                    ctx.close();browser.close()
                    assert not ERRORS,ERRORS
                    records.append({"mode":mode,"start_cmd":"pass","signed_preview_auth":"pass",**extra})
            finally:
                # The matching random token is the sole authority to stop this preview.
                r=subprocess.run(["cmd.exe","/d","/c","Stop-FreeDom-Web.cmd"],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=subprocess.CREATE_NO_WINDOW,timeout=12)
                if running() and r.returncode!=0:raise RuntimeError("Stop cmd failed, no unrelated process was touched")
                try:code=proc.wait(timeout=20)
                except subprocess.TimeoutExpired:raise RuntimeError("Owned command did not exit after stop request")
                assert not running() and code==0 and r.returncode==0,(mode,code,r.returncode)
                if records and records[-1].get("mode")==mode: records[-1]["stop_cmd"]="pass"
    (output/"launcher-qa.json").write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(records,ensure_ascii=False),flush=True)

if __name__=="__main__":run()
