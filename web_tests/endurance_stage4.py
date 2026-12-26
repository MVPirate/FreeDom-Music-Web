"""Stage 4 isolated browser endurance and mobile screencast (synthetic licensed-by-creation signals)."""
import json,os,time,uuid,statistics,math,sys,subprocess,shutil
from web_stage.store import prepare,connect
from web_tests import browser_stage4 as stage, browser_stage3 as qa, preview
from web_tests.load_stage4 import resources,stats
from playwright.sync_api import sync_playwright

def finish_mobile(data):
    cdp,temp,frames,handler=data
    cdp.send("Page.stopScreencast");cdp.remove_listener("Page.screencastFrame",handler)
    assert len(frames)>=30
    concat=temp/"frames.ffconcat"
    with concat.open("w",encoding="utf-8",newline="\n") as f:
        f.write("ffconcat version 1.0\n")
        for i,(p,t) in enumerate(frames):
            duration=max(.001,frames[i+1][1]-t) if i+1<len(frames) else .04
            f.write("file '"+p.name+"'\nduration "+str(duration)+"\n")
        f.write("file '"+frames[-1][0].name+"'\n")
    output=stage.OUT/"mobile-local-preview.mp4"
    subprocess.run([shutil.which("ffmpeg") or "ffmpeg","-v","error","-y","-threads","2","-f","concat","-safe","0","-i",str(concat),"-filter_threads","2","-vf","fps=24,format=yuv420p","-c:v","libx264","-threads","2","-preset","veryfast","-crf","23","-movflags","+faststart",str(output)],check=True)
    return {"frames":len(frames),"captured_seconds":round(frames[-1][1]-frames[0][1],2),"bytes":output.stat().st_size,"audio_track":"none; actual synthetic music playback","scope":"mobile viewport and touch emulation, no real device"}

def mobile_context(browser):
    context=browser.new_context(viewport={"width":390,"height":844},locale="ru-RU",is_mobile=True,has_touch=True,device_scale_factor=1,service_workers="block")
    context.add_init_script("""window.__fmQA={audio:0};const AC=window.AudioContext;window.AudioContext=class extends AC{constructor(...a){super(...a);window.__fmQA.audio++}};""")
    def route(r):
        if r.request.url.startswith((stage.ORIGIN+"/","data:","blob:")):r.continue_()
        else:qa.ERRORS.append("blocked external request");r.abort()
    context.route("**/*",route)
    return context
def run():
    mode=os.getenv("FM_STAGE4_LONG","mobile")
    if mode=="endurance":
        stage.PORT=8786;stage.ORIGIN="http://127.0.0.1:8786"
    stage.configure();stage.OUT.mkdir(exist_ok=True)
    path=prepare("stage4endurance");app=preview.create_preview(path,"unexposed-stage4-long",lambda:None)
    samples=[];errors=[];start=time.monotonic();switches=0
    seconds=min(3600,max(30,int(os.getenv("FM_STAGE4_SECONDS","1800"))))
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        mobile=mode=="mobile"
        context=mobile_context(browser) if mobile else qa.browser_context(browser);page=qa.setup_page(context)
        if mobile:page.set_viewport_size({"width":390,"height":844})
        film=qa.record_start(context,page) if mobile else None
        try:
            qa.auth(page)
            if mobile:page.wait_for_timeout(3500)
            qa.play(page,"Black FlaG3")
            if mobile:
                qa.shot(page,"mobile-playing");page.wait_for_timeout(5000)
                qa.full(page);qa.shot(page,"mobile-expanded");page.wait_for_timeout(5000);qa.close_full(page)
                page.get_by_role("button",name="Очередь",exact=True).click();qa.shot(page,"mobile-queue");page.wait_for_timeout(5000)
                page.locator(".fd-queue").get_by_role("button",name="Закрыть",exact=True).click()
                qa.play(page,"everybodysgonnawannadancewithme");page.wait_for_timeout(5000)
                page.get_by_role("button",name="История",exact=True).click();qa.shot(page,"mobile-history");page.wait_for_timeout(5000)
                page.locator(".fd-history").get_by_role("button",name="Закрыть",exact=True).click()
                page.wait_for_timeout(7000)
            else:
                start=time.monotonic()
                # Snapshot continuously in this isolated browser; no artificial wall-clock acceleration.
                while time.monotonic()-start<seconds:
                    try:
                        title=("Black FlaG3","everybodysgonnawannadancewithme","What Up Gangsta")[switches%3]
                        qa.play(page,title);switches+=1
                        if switches%3==0:
                            qa.nav(page,"Главная")
                            page.locator("audio").evaluate("a=>a.currentTime=Math.min(5,a.duration/2)")
                        elif switches%3==1:
                            qa.full(page);page.wait_for_timeout(900);qa.close_full(page)
                        else:
                            qa.nav(page,"Медиатека")
                        # 10s of actual local playback between UI changes, under 24s fixture length.
                        page.evaluate("""()=>{window.__rafFrames=0;window.__rafStop=false;function tick(){if(!window.__rafStop){window.__rafFrames++;requestAnimationFrame(tick)}};requestAnimationFrame(tick)}""")
                        before=time.monotonic();page.wait_for_timeout(10000);elapsed=time.monotonic()-before
                        sample=page.evaluate("""()=>{window.__rafStop=true;let a=document.querySelector('audio'),d=JSON.parse(document.querySelector('[data-testid=playback-diagnostics]').textContent||'{}');return {playing:!a.paused,currentTime:a.currentTime,contexts:window.__fmQA.audio,raf:window.__rafFrames,heap:performance.memory?.usedJSHeapSize??null,diagnostic:d,audioElements:document.querySelectorAll('audio').length}}""")
                        sample.update({"elapsed_s":round(time.monotonic()-start,2),"raf_fps":round(sample["raf"]/elapsed,2),"process":resources()})
                        samples.append(sample)
                        if not sample["playing"] or sample["contexts"]!=1 or sample["audioElements"]!=1:errors.append("unexpected playback state at "+str(switches))
                    except Exception as e:errors.append(type(e).__name__+": "+str(e)[:180])
                    (stage.OUT/"endurance.json").write_text(json.dumps({"target_s":seconds,"actual_s":round(time.monotonic()-start,2),"switches":switches,"samples":samples,"errors":errors,"status":"running","scope":"local synthetic WAV HTTP playback; no real devices"},indent=2),encoding="utf-8")
                    if len(errors)>=5:break
        finally:
            if film:
                details=finish_mobile(film)
                (stage.OUT/"mobile-video.json").write_text(json.dumps(details,indent=2),encoding="utf-8")
            context.close();browser.close()
    if not mobile:
        actual=round(time.monotonic()-start,2)
        delays=[s["diagnostic"]["playing"]-s["diagnostic"]["started"] for s in samples if "playing" in s["diagnostic"]]
        result={"target_s":seconds,"actual_s":actual,"switches":switches,"samples":samples,"errors":errors+qa.ERRORS,"status":"pass" if actual>=seconds and not errors and not qa.ERRORS else "incomplete_or_failed","resource_scope":"server+orchestration process; browser JS heap from performance.memory","playback_start":stats(delays)}
        (stage.OUT/"endurance.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
        print(result["status"],actual,switches,len(errors),flush=True)

if __name__=="__main__":run()