"""Stage 4 isolated browser extension. No production, external network or real account."""
import os, json, time, uuid, math, statistics, contextlib, threading
from urllib.parse import quote
from pathlib import Path
import uvicorn
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare, connect
from web_stage.login import Telegram
from web_tests import preview, provider, browser_stage3 as qa

PORT=8785
ORIGIN=f"http://127.0.0.1:{PORT}"
OUT=ROOT/"evidence-stage4"
SIZES=[(320,568),(360,800),(375,812),(390,844),(393,852),(412,915),(430,932),(768,1024),(820,1180),(1024,768),(1280,720),(1366,768),(1440,900),(1920,1080),(2560,1440),(844,390)]
VIDEO=os.getenv("FM_STAGE4_VIDEO")=="1"

def configure():
    client=Telegram(ORIGIN,"12345","synthetic-client")
    preview.PORT=PORT;preview.ORIGIN=ORIGIN;preview.service=client
    provider.Provider.callback.__defaults__=(client,)
    qa.ORIGIN=ORIGIN;qa.OUT=OUT;qa.SIZES=SIZES
    qa.serve=serve
    qa.prepare=lambda name:prepare("stage4browser")
    qa.VIDEO=VIDEO

@contextlib.contextmanager
def serve(app):
    server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=PORT,access_log=False,log_level="error",proxy_headers=False,timeout_graceful_shutdown=3))
    thread=threading.Thread(target=server.run,daemon=True);thread.start()
    try:
        for _ in range(150):
            if server.started:break
            if not thread.is_alive():raise RuntimeError("QA port conflict")
            time.sleep(.1)
        assert server.started
        yield
    finally:
        server.should_exit=True;thread.join(10)
        assert not thread.is_alive(),"QA server failed to stop"

def check(name,fn,critical=False):
    try:return qa.check(name,fn,critical)
    finally:
        OUT.mkdir(exist_ok=True)
        (OUT/"browser-qa-progress.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS},ensure_ascii=False,indent=2,default=lambda obj:type(obj).__name__),encoding="utf-8")
def verify(cond,msg="assertion failed"):assert cond,msg
def r(p,path,status,method="GET",body=None,headers=None):
    response=p.request.fetch(ORIGIN+"/api/web/"+path,method=method,data=body,headers=headers)
    assert response.status==status,(path,response.status,response.text()[:300])
    return response

def main():
    configure();OUT.mkdir(exist_ok=True)
    path=prepare("stage4browser")
    with connect(path) as db:
        db.execute("UPDATE users SET is_premium=1 WHERE id=2")
    app=preview.create_preview(path,"unexposed-stage4-control",lambda:None)
    try:
        with serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=qa.browser_context(browser);p=qa.setup_page(ctx)
            ctx2=qa.browser_context(browser);other=qa.setup_page(ctx2)
            fresh=qa.setup_page(ctx)
            p.goto(ORIGIN);p.locator(".login").wait_for();qa.shot(p,"01-login")
            film=qa.record_start(ctx,p) if VIDEO else None
            try:
                check("01 signed test Free login",lambda:qa.auth(p),True)
                qa.shot(p,"02-home")
                check("02 Free entitlement",lambda:verify(qa.get(p,"auth/me")["rights"]["available"]["equalizer"] is False))
                check("03 signed test Premium login",lambda:qa.auth(other,"Premium"),True)
                check("04 Premium entitlement",lambda:verify(qa.get(other,"auth/me")["rights"]["available"]["equalizer"] is True))
                check("05 reload authenticated",lambda:(p.reload(),p.locator(".wave-title").wait_for(),verify(qa.get(p,"auth/me")["id"]==1)))
                check("06 two tabs same account",lambda:(fresh.goto(ORIGIN),fresh.locator(".wave-title").wait_for(),verify(qa.get(fresh,"auth/me")["id"]==1)))
                check("07 two users distinct",lambda:verify(qa.get(other,"auth/me")["id"]!=qa.get(p,"auth/me")["id"]))
                check("08 search exact title UI",lambda:(qa.find(p,"Black FlaG3"),qa.shot(p,"03-search")))
                check("09 rapid input latest result",lambda:(p.get_by_role("searchbox").fill("everybody"),p.get_by_role("searchbox").fill("Black FlaG3"),p.get_by_role("button",name="Слушать Black FlaG3",exact=True).wait_for()))
                check("10 empty search response",lambda:verify(not qa.get(p,"music/search?q=qa-no-match-54aca23")["tracks"]))
                catalog=qa.get(p,"music/search?q=Studio")
                if not catalog["albums"] or not catalog["artists"]:catalog=qa.get(p,"music/search?q=")
                artist=catalog["artists"][0];album=catalog["albums"][0]
                def detail(kind,item,key):
                    p.goto(ORIGIN+"/"+kind+"/"+quote(str(item["id"]),safe=""))
                    p.get_by_text(item[key],exact=True).first.wait_for()
                    p.locator(".music-row").first.wait_for()
                    qa.shot(p,"04-"+kind)
                check("11 artist loaded rows",lambda:detail("artist",artist,"name"))
                check("12 album loaded rows",lambda:detail("album",album,"title"))
                def queue_ui():
                    p.goto(ORIGIN+"/album/"+quote(str(album["id"]),safe=""))
                    p.locator(".music-row").first.wait_for();p.locator(".music-row .title-button").first.click()
                    p.wait_for_function("()=>!document.querySelector('audio').paused")
                    p.get_by_role("button",name="Очередь",exact=True).click()
                    rows=p.locator(".fd-queue .fd-history-row")
                    verify(rows.count()>=2,"queue must contain at least two tracks")
                    qa.shot(p,"queue-loaded")
                    before=rows.first.inner_text();rows.nth(1).get_by_role("button",name="Выше",exact=True).click()
                    verify(rows.first.inner_text()!=before)
                    repeat=p.locator(".fd-queue").get_by_role("button",name="Повтор:",exact=False)
                    old=repeat.inner_text();repeat.click();verify(repeat.inner_text()!=old)
                    p.locator(".fd-queue").get_by_role("button",name="Закрыть",exact=True).click()
                check("queue reorder and repeat UI",queue_ui)
                check("13 actual HTTP playback",lambda:(qa.play(p,"Black FlaG3"),qa.shot(p,"05-playing")),True)
                check("14 rapid switching final track",lambda:(qa.find(p,"everybodysgonnawannadancewithme"),p.get_by_role("button",name="Слушать everybodysgonnawannadancewithme",exact=True).click(),qa.play(p,"Black FlaG3")))
                check("15 seek DOM audio",lambda:(p.locator("audio").evaluate("a=>a.currentTime=Math.min(3,a.duration/2)"),p.wait_for_function("()=>document.querySelector('audio').currentTime>1")))
                check("16 single AudioContext",lambda:verify(p.evaluate("window.__fmQA.audio")==1))
                def pause():
                    p.locator("body").click(position={"x":700,"y":110});p.keyboard.press("Space")
                    p.wait_for_function("()=>document.querySelector('audio').paused")
                check("17 pause hotkey",pause)
                check("18 resume hotkey",lambda:(p.keyboard.press("Space"),p.wait_for_function("()=>!document.querySelector('audio').paused")))
                def player_reaction(label):
                    button=p.locator(".fd-player").get_by_role("button",name=label,exact=True)
                    old=button.get_attribute("aria-pressed");button.click()
                    p.wait_for_function("""old=>[...document.querySelectorAll('.fd-player button')].some(b=>b.getAttribute('aria-label')===old[0]&&b.getAttribute('aria-pressed')!==old[1])""",arg=[label,old])
                check("player like button UI",lambda:player_reaction("Лайк"))
                check("player unlike button UI",lambda:player_reaction("Лайк"))
                check("player dislike button UI",lambda:player_reaction("Дизлайк"))
                check("player remove dislike UI",lambda:player_reaction("Дизлайк"))
                # Each browser-session HTTP action is labeled API, not falsely counted as a UI click.
                def react(id,kind):
                    qa.mutation(p,f"data/reactions/{id}","PUT",{"reaction":kind})
                    category={"like":"likes","dislike":"dislikes","neutral":"likes"}[kind]
                    present=any(x["id"]==id for x in qa.get(fresh,f"data/library?category={category}")["items"])
                    verify(present==(kind!="neutral"))
                check("19 like synchronized API",lambda:react(101,"like"))
                check("20 unlike synchronized API",lambda:react(101,"neutral"))
                check("21 dislike synchronized API",lambda:react(102,"dislike"))
                check("22 undo dislike API",lambda:(qa.mutation(p,"data/reactions/102","PUT",{"reaction":"neutral"}),verify(not any(x["id"]==102 for x in qa.get(fresh,"data/library?category=dislikes")["items"]))))
                name="QA Stage4 "+uuid.uuid4().hex[:8]
                def create_ui():
                    qa.nav(p,"Медиатека");p.get_by_role("button",name="Плейлист",exact=True).first.click()
                    dlg=p.locator(".music-dialog");dlg.get_by_label("Название",exact=True).fill(name);dlg.get_by_role("button",name="Сохранить",exact=True).click()
                    p.wait_for_url("**/playlist/*");p.get_by_text(name,exact=True).first.wait_for()
                    return int(p.url.rsplit("/",1)[1])
                pid=check("23 create playlist UI",create_ui,True)
                key=f"data/playlists/{pid}"
                def model(tab=p):return qa.get(tab,key)
                def modify(body,method="PATCH",suffix=""):
                    return qa.mutation(p,key+suffix,method,{"version":model()["version"],**body})
                def edit_ui():
                    p.get_by_role("button",name="Редактировать",exact=True).click()
                    dlg=p.locator(".music-dialog");dlg.get_by_label("Название",exact=True).fill(name+" UI")
                    dlg.get_by_role("button",name="Сохранить",exact=True).click()
                    p.get_by_text(name+" UI",exact=True).first.wait_for()
                    verify(model(fresh)["title"]==name+" UI")
                check("edit playlist UI cross-tab sync",edit_ui)
                check("24 rename playlist API",lambda:(modify({"title":name+" edited"}),verify(model(fresh)["title"]==name+" edited")))
                check("25 add tracks API",lambda:(modify({"track_ids":[101,102]},"POST","/tracks"),verify(len(model()["tracks"])==2)))
                check("26 reorder playlist API",lambda:(modify({"track_ids":[102,101]},"PUT","/order"),verify([x["id"] for x in model(fresh)["tracks"]]==[102,101])))
                check("27 duplicate track prevention",lambda:(modify({"track_ids":[101]},"POST","/tracks"),verify(len(model()["tracks"])==2)))
                check("28 conflicting version",lambda:qa.mutation(fresh,key,"PATCH",{"title":"stale","version":0},expect=409))
                check("29 cross-account playlist read",lambda:verify(other.request.get(ORIGIN+"/api/web/"+key).status in (403,404)))
                check("30 cross-account playlist mutation",lambda:verify(other.request.patch(ORIGIN+"/api/web/"+key,headers={"Origin":ORIGIN,"X-CSRF":qa.get(other,"auth/me")["csrf"]},data={"title":"not owner","version":model()["version"]}).status in (403,404)))
                check("31 copy playlist API",lambda:verify(qa.mutation(p,key+"/copy",body={"title":name+" copy"})["id"]!=pid))
                def cover():
                    from PIL import Image
                    from io import BytesIO
                    import base64
                    buf=BytesIO();Image.new("RGB",(8,8),(20,60,130)).save(buf,format="PNG")
                    data="data:image/png;base64,"+base64.b64encode(buf.getvalue()).decode()
                    modify({"cover":data});verify(model(fresh)["cover"]==data)
                check("playlist cover synchronized API",cover)
                p.reload();p.get_by_text(name+" edited",exact=True).first.wait_for();p.locator(".music-row").first.wait_for();qa.shot(p,"06-playlist")
                check("32 playlist reload restored",lambda:verify(p.locator(".music-row").count()>=2))
                check("33 delete playlist API",lambda:(qa.mutation(p,key+"?version="+str(model()["version"]),"DELETE"),verify(p.request.get(ORIGIN+"/api/web/"+key).status==404)))
                qa.nav(p,"Медиатека");qa.shot(p,"07-library")
                def hist():
                    qa.play(p,"Black FlaG3")
                    p.get_by_role("button",name="История",exact=True).click()
                    p.locator(".fd-history").wait_for();qa.shot(p,"08-history")
                    p.locator(".fd-history").get_by_role("button",name="Закрыть",exact=True).click()
                    verify(qa.get(p,"data/history")["total"]>0)
                check("34 history UI",hist)
                check("35 history isolated account",lambda:verify(qa.get(other,"data/history")["total"]==0))
                check("36 clear history API",lambda:(qa.mutation(p,"data/history?confirm=true","DELETE"),verify(qa.get(p,"data/history")["total"]==0)))
                def import_preview(count):
                    return qa.mutation(p,"data/imports/preview",body={"provider":"yandex","url":f"https://music.yandex.ru/users/demo/playlists/1?fixture_count={count}"})
                def run_import():
                    im=import_preview(5);verify(im["total"]==5)
                    job=qa.mutation(p,"data/imports",body={"preview_id":im["id"],"title":name+" import"})
                    for _ in range(70):
                        job=qa.get(p,"data/imports/"+str(job["id"]))
                        if job["status"]=="completed":break
                        p.wait_for_timeout(100)
                    verify(job["status"]=="completed" and job["processed"]==5)
                check("37 import synthetic API",run_import)
                check("38 cancel import preview API",lambda:verify(qa.mutation(p,"data/imports/"+str(import_preview(25)["id"])+"/cancel")["status"]=="cancelled"))
                qa.nav(p,"Медиатека");p.get_by_role("button",name="Импорт плейлиста",exact=False).first.click();qa.shot(p,"09-import");p.keyboard.press("Escape")
                check("39 expanded player lyrics",lambda:(qa.play(p,"everybodysgonnawannadancewithme"),qa.full(p),p.locator(".fd-lines").wait_for(),qa.shot(p,"10-expanded"),qa.close_full(p)))
                check("40 EQ free gate UI",lambda:(qa.nav(p,"Профиль"),p.get_by_role("button",name="Эквалайзер",exact=True).click(),p.get_by_text("FreeDom Premium",exact=True).wait_for(),qa.shot(p,"11-premium")))
                check("41 EQ premium UI",lambda:(qa.nav(other,"Профиль"),other.get_by_role("button",name="Эквалайзер",exact=True).click(),other.locator(".fd-eq").wait_for(),qa.shot(other,"12-equalizer")))
                def revoke_premium():
                    settings={"enabled":True,"gains":[1,2,3,4,5],"presets":{}}
                    qa.mutation(other,"equalizer","PUT",settings)
                    with connect(path) as db:db.execute("UPDATE users SET is_premium=0 WHERE id=2")
                    try:r(other,"equalizer",403)
                    finally:
                        with connect(path) as db:db.execute("UPDATE users SET is_premium=1 WHERE id=2")
                    verify(qa.get(other,"equalizer")==settings)
                check("42 revocation EQ settings preserved",revoke_premium)
                def visual():
                    qa.nav(p,"Профиль")
                    widget=p.locator(".visual-settings");widget.wait_for()
                    mono=widget.get_by_role("button",name="Чёрно-белый",exact=True)
                    old=mono.get_attribute("aria-pressed");mono.click();verify(mono.get_attribute("aria-pressed")!=old)
                    control=widget.locator("input[type=range]").first
                    control.focus();old=control.input_value();control.press("Home" if old!="0" else "End")
                    verify(control.input_value()!=old)
                    qa.shot(p,"visual-preferences")
                check("wave visual preferences and monochrome UI",visual)
                check("43 wave V1 API",lambda:verify(bool(qa.get(p,"music/wave?limit=10")["tracks"])))
                check("44 V2 status closed",lambda:verify(qa.get(p,"music/wave-v2/status")["available"] is False))
                check("45 unavailable source",lambda:verify(p.request.get(ORIGIN+"/api/web/music/prepare/987654321").status in (403,404,409,503)))
                check("46 CSRF rejected",lambda:r(p,"data/reactions/101",403,"PUT",{"reaction":"like"},{"Origin":ORIGIN}))
                check("47 wrong origin rejected",lambda:r(p,"data/reactions/101",403,"PUT",{"reaction":"like"},{"Origin":"https://invalid.example","X-CSRF":qa.get(p,"auth/me")["csrf"]}))
                check("48 authenticated HTTP Range",lambda:verify(p.request.get(ORIGIN+"/api/web/music/stream/101",headers={"Range":"bytes=0-63"}).status==206))
                check("49 authenticated HTTP HEAD",lambda:verify(p.request.head(ORIGIN+"/api/web/music/stream/101").status==200))
                def offline():
                    p.goto(ORIGIN);p.locator(".wave-title").wait_for();ctx.set_offline(True)
                    try:
                        assert not p.evaluate("navigator.onLine")
                        verify(p.evaluate("()=>fetch(\x27/api/web/auth/me\x27,{cache:\x27no-store\x27}).then(()=>false,()=>true)"),"offline fetch must fail")
                    finally:ctx.set_offline(False)
                    p.wait_for_function("()=>navigator.onLine");p.goto(ORIGIN);p.locator(".wave-title").wait_for();verify(qa.get(p,"auth/me")["id"]==1)
                check("50 offline and reconnect",offline)
                check("51 restore paused on reload",lambda:(qa.play(p,"Black FlaG3"),qa.nav(p,"Главная"),p.reload(),p.locator(".wave-title").wait_for(),verify(p.locator("audio").evaluate("a=>a.paused"))))
                qa.nav(p,"Профиль");qa.shot(p,"13-profile");qa.nav(p,"Главная")
                def responsive(w,h):
                    p.set_viewport_size({"width":w,"height":h});p.wait_for_timeout(180)
                    verify(p.evaluate("document.documentElement.scrollWidth<=innerWidth+1"),"horizontal overflow")
                    box=p.locator(".fd-player").bounding_box()
                    verify(box and box["y"]>=0 and box["y"]+box["height"]<=h+1,"player out of viewport")
                    if w<=430 or w in (1280,1920):qa.shot(p,f"responsive-{w}x{h}")
                for w,h in SIZES:check(f"viewport {w}x{h}",lambda w=w,h=h:responsive(w,h))
                p.set_viewport_size({"width":1440,"height":900})
                def pwa():
                    manifest=p.request.get(ORIGIN+"/assets/manifest.webmanifest")
                    verify(manifest.ok,"manifest unavailable");m=manifest.json()
                    verify(m["name"]=="FreeDom Music" and m["display"]=="standalone")
                    verify(any("maskable" in icon.get("purpose","") for icon in m["icons"]))
                    for icon in m["icons"]:
                        image=p.request.get(ORIGIN+icon["src"])
                        verify(image.ok and image.body().startswith(b"\x89PNG\r\n\x1a\n"))
                    verify(p.locator('link[rel="apple-touch-icon"]').count()==1)
                    verify(not p.evaluate("navigator.serviceWorker && navigator.serviceWorker.controller"))
                    return {"manifest":True,"standalone":True,"icons":len(m["icons"]),"service_worker":"none"}
                check("PWA manifest/icons and no private cache worker",pwa)
                def mobile_full():
                    p.set_viewport_size({"width":390,"height":844})
                    qa.play(p,"Black FlaG3");qa.full(p);dlg=p.locator(".fd-full")
                    box=dlg.bounding_box();verify(box and box["x"]>=0 and box["y"]>=0 and box["width"]<=391 and box["height"]<=845)
                    qa.shot(p,"mobile-full-player");qa.close_full(p)
                    p.set_viewport_size({"width":1440,"height":900})
                check("mobile expanded player bounds and touch-sized viewport",mobile_full)
                check("52 logout API",lambda:(qa.mutation(p,"auth/logout"),r(p,"auth/me",401)))
                check("53 repeat sign in",lambda:qa.auth(p),True)
                def expire():
                    with connect(path) as db:db.execute("UPDATE web_sessions SET expires=0 WHERE uid=1")
                    verify(p.request.get(ORIGIN+"/api/web/auth/me").status==401)
                check("54 expired session rejected",expire)
                check("55 anonymous library denied",lambda:verify(p.request.get(ORIGIN+"/api/web/data/library").status==401))
                check("56 session reauth",lambda:qa.auth(p),True)
            finally:
                if film:
                    result=qa.record_finish(film);(OUT/"freedom-web-stage3-demo.mp4").replace(OUT/"desktop-local-preview.mp4")
                    (OUT/"desktop-video.json").write_text(json.dumps(result,indent=2))
                ctx.close();ctx2.close();browser.close()
    finally:
        (OUT/"browser-qa.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"local preview, API checks use browser-authenticated session; no real Telegram/HTTPS or mobile device"},ensure_ascii=False,indent=2,default=lambda obj:type(obj).__name__),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES),flush=True)
        if any(c["status"]=="fail" for c in qa.CASES) or qa.ERRORS:raise AssertionError("Browser review failures; see evidence")
if __name__=="__main__":main()