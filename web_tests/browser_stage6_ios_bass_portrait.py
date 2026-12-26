"""Owner-only iOS bass experiment and physical-orientation adapter.
Synthetic loopback Chromium, actual media element/graph, no physical iPhone claim.
"""
import os,json
from playwright.sync_api import sync_playwright,expect
from web_stage import ROOT
from web_stage.store import prepare
from web_tests import browser_stage6_player_races as races,browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage6"/"ios-bass-portrait"
def context(browser,fail=False):
    ctx=races.create_context(browser,True,fail)
    ctx.add_init_script("""(()=>{if(localStorage.getItem('fd-ios-bass-v1:9')===null)localStorage.setItem('fd-ios-bass-v1:9','on');
      window.__fdAngle=0;Object.defineProperty(window,'orientation',{get:()=>window.__fdAngle,configurable:true});
      const original=AudioContext.prototype.createBiquadFilter;window.__fdFilters=[];
      AudioContext.prototype.createBiquadFilter=function(){const f=original.call(this);window.__fdFilters.push(f);return f};
    })()""")
    return ctx
def run():
    os.environ["FM_STAGE6_PLAYER_FINAL"]="1";races.configure();OUT.mkdir(parents=True,exist_ok=True);qa.OUT=OUT
    app=preview.create_preview(prepare("stage5media"),"unexposed-bass-portrait",lambda:None,qa_admin=True)
    results={}
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        ctx=context(browser);p=qa.setup_page(ctx);races.auth(p)
        p.get_by_role("button",name="Моя волна",exact=True).click();races.play(p)
        p.wait_for_function("()=>document.querySelector('.wave-canvas')?.dataset.signal==='reactive'",timeout=15000)
        before=races.read(p);assert before["currentBound"] and before["contexts"]==1 and before["mediaSources"]==1,before
        assert p.evaluate("window.__fdFilters.every(f=>Math.abs(f.gain.value)<.01)")
        results["actual_analyser_reactive_flat_eq"]=True
        p.evaluate("window.__fdPlayingAudio=document.querySelector('audio')")
        p.evaluate("()=>{window.__fdAngle=90;dispatchEvent(new Event('orientationchange'))}")
        expect(p.get_by_text("Поверните телефон вертикально")).to_be_visible()
        p.wait_for_timeout(500);after=races.read(p)
        assert before["src"]==after["src"] and after["position"]>before["position"] and not after["paused"],after
        assert p.evaluate("window.__fdPlayingAudio===document.querySelector('audio')")
        p.evaluate("()=>{window.__fdAngle=0;dispatchEvent(new Event('orientationchange'))}")
        expect(p.get_by_text("Поверните телефон вертикально")).to_have_count(0)
        results["physical_orientation_guard_preserves_audio"]=True
        p.get_by_role("link",name="Профиль",exact=True).click()
        p.locator(".playback-diagnostics").get_by_role("button",name="Воспроизведение",exact=True).click()
        modal=p.get_by_role("dialog",name="Диагностика воспроизведения")
        expect(modal.get_by_role("button",name="Отключить реакцию баса iOS")).to_be_visible()
        modal.get_by_role("button",name="Восстановить звук",exact=True).click()
        p.wait_for_function("()=>{const a=document.querySelector('audio');return a!==window.__fdPlayingAudio&&!a.paused&&a.readyState>=2&&a.currentTime>.05}")
        recovery=races.read(p)
        assert recovery["src"]==before["src"] and not recovery["currentBound"] and not recovery["paused"],recovery
        assert p.evaluate("localStorage.getItem('fd-ios-bass-v1:9')")== "off"
        expect(modal.get_by_role("button",name="Включить реакцию баса iOS")).to_be_visible()
        results["manual_sound_recovery_native_and_persisted_off"]=True
        ctx.close()
        bad=context(browser,True);f=qa.setup_page(bad);races.auth(f)
        f.get_by_role("button",name="Моя волна",exact=True).click();races.play(f)
        check=races.read(f);assert check["mediaSources"]>=1 and not check["currentBound"] and not check["paused"],check
        assert f.evaluate("localStorage.getItem('fd-ios-bass-v1:9')")=="off"
        results["partial_graph_failure_native_fallback"]=True
        bad.close();browser.close()
    assert not qa.ERRORS,qa.ERRORS
    (OUT/"results.json").write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":run()
