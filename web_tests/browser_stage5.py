"""Stage5 additional user workflows (distinct from 66 prior Stage4 functional scenarios).
API-labelled cases are authenticated browser-session API interactions; viewport checks not counted.
"""
import json,os,uuid,time
from urllib.parse import quote
from playwright.sync_api import sync_playwright
from web_stage import ROOT
from web_stage.store import prepare,connect
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
OUT=ROOT/"evidence-stage5"
def configure():
    stage.OUT=OUT;stage.configure();qa.OUT=OUT
def check(name,fn,critical=False):
    try:return qa.check(name,fn,critical)
    finally:
        OUT.mkdir(exist_ok=True)
        (OUT/"browser-extension-progress.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS},ensure_ascii=False,indent=2,default=lambda obj:type(obj).__name__),encoding="utf-8")
def verify(value,msg="assertion failed"):assert value,msg
def raw(page,path,method="GET",body=None,headers=None):
    h={"Origin":stage.ORIGIN}
    if method not in ("GET","HEAD"):h["X-CSRF"]=qa.get(page,"auth/me")["csrf"]
    h.update(headers or {})
    return page.request.fetch(stage.ORIGIN+"/api/web/"+path,method=method,headers=h,data=body)
def denied(page,path,method="GET",body=None,expected=(403,404)):
    r=raw(page,path,method,body);verify(r.status in expected,(path,r.status))
def profile(page,label,uid):
    page.goto(stage.ORIGIN);page.locator(".login").wait_for()
    page.get_by_text("Войти через Telegram",exact=True).click()
    page.get_by_role("link",name=label,exact=True).click()
    page.locator(".wave-title").wait_for();verify(qa.get(page,"auth/me")["id"]==uid)
def run_core():
    stage.OUT=OUT;stage.VIDEO=False;stage.SMOKE=False
    stage.prepare=lambda name:prepare("stage5browser")
    try:stage.main()
    finally:
        path=OUT/"browser-qa.json"
        if path.exists():path.replace(OUT/"browser-core.json")
def run_extension():
    configure();OUT.mkdir(exist_ok=True)
    path=prepare("stage5browser");app=preview.create_preview(path,"unexposed-stage5-browser",lambda:None,wave_v2_preview=True,qa_admin=True,connect_enabled=True)
    try:
        with stage.serve(app),sync_playwright() as pw:
            browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
            ctx=qa.browser_context(browser);p=qa.setup_page(ctx);qa.auth(p)
            other_ctx=qa.browser_context(browser);other=qa.setup_page(other_ctx);qa.auth(other,"Premium")
            peer_ctx=qa.browser_context(browser);peer=qa.setup_page(peer_ctx);qa.auth(peer)
            p.set_default_timeout(10000);peer.set_default_timeout(10000);other.set_default_timeout(10000)
            key="data/sync";tag=raw(p,key).headers["etag"];sync=qa.get(p,key);other_tag=raw(other,key).headers["etag"]
            check("S5-01 sync conditional unchanged API",lambda:verify(raw(p,key,headers={"If-None-Match":tag}).status==304))
            check("S5-02 sync tag account bound API",lambda:verify(raw(other,key,headers={"If-None-Match":tag}).status==200 and tag!=other_tag))
            check("S5-03 sync tag private no-store API",lambda:verify("no-store" in raw(p,key).headers.get("cache-control","") and "Cookie" in raw(p,key).headers.get("vary","")))
            check("S5-04 sync peer same-account tag API",lambda:verify(raw(peer,key,headers={"If-None-Match":tag}).status==304))
            def revision(category,fn):
                old=qa.get(p,key);oldtag=raw(p,key).headers["etag"];fn();new=qa.get(peer,key)
                verify(int(new[category])>int(old[category]));verify(raw(peer,key,headers={"If-None-Match":oldtag}).status==200)
            qa.mutation(p,"data/reactions/103","PUT",{"reaction":"neutral"})
            check("S5-05 revision of library independent API",lambda:revision("library_revision",lambda:qa.mutation(p,"data/reactions/103","PUT",{"reaction":"like"})))
            check("S5-06 other user's revision unchanged API",lambda:verify(raw(other,key,headers={"If-None-Match":other_tag}).status==304))
            check("S5-07 changed consent account revision API",lambda:revision("account_revision",lambda:qa.mutation(p,"consent","PUT",{"consent":True})))
            title="Stage5 QA "+uuid.uuid4().hex[:8];req_id=uuid.uuid4().hex
            body={"title":title,"request_id":req_id}
            item=qa.mutation(p,"data/playlists",body=body);pid=item["id"];pk=f"data/playlists/{pid}"
            check("S5-08 idempotent create replay from other device API",lambda:verify(qa.mutation(peer,"data/playlists",body=body)["id"]==pid))
            check("S5-09 changing same request id rejected API",lambda:denied(peer,"data/playlists","POST",{"title":title+" conflict","request_id":req_id},(409,)))
            check("S5-10 same request id separate user API",lambda:verify(qa.mutation(other,"data/playlists",body=body)["id"]!=pid))
            copy_body={"title":title+" copy","request_id":uuid.uuid4().hex}
            copy=qa.mutation(p,pk+"/copy",body=copy_body)
            check("S5-11 copy replay no duplication API",lambda:verify(qa.mutation(peer,pk+"/copy",body=copy_body)["id"]==copy["id"]))
            check("S5-12 copy request id conflict API",lambda:denied(peer,pk+"/copy","POST",{**copy_body,"title":title+" different"},(409,)))
            check("S5-13 private playlist cross-account copy denied API",lambda:denied(other,pk+"/copy","POST",{"title":"not owner"}))
            check("S5-14 invalid cover rejected API",lambda:denied(p,pk,"PATCH",{"version":qa.get(p,pk)["version"],"cover":"data:image/svg+xml;base64,PHN2Zz4="},(422,)))
            # Follow and save are independent state, not like aliases.
            catalog=qa.get(p,"music/search?q=Studio");artist=catalog["artists"][0];album=catalog["albums"][0]
            aid="data/artists/"+quote(str(artist["id"]),safe="")+"/follow"
            bid="data/albums/"+quote(str(album["id"]),safe="")+"/save"
            qa.mutation(p,aid,"PUT",{"active":False});qa.mutation(p,bid,"PUT",{"active":False})
            check("S5-15 follow artist cross-device API",lambda:(qa.mutation(p,aid,"PUT",{"active":True}),verify(qa.get(peer,aid)["active"] is True)))
            check("S5-16 follow does not leak to other user API",lambda:verify(qa.get(other,aid)["active"] is False))
            check("S5-17 unfollow removes saved artist API",lambda:(qa.mutation(peer,aid,"PUT",{"active":False}),verify(qa.get(p,aid)["active"] is False)))
            check("S5-18 save album cross-device API",lambda:(qa.mutation(p,bid,"PUT",{"active":True}),verify(qa.get(peer,bid)["active"] is True)))
            check("S5-19 album save separate from other user API",lambda:verify(qa.get(other,bid)["active"] is False))
            check("S5-20 remove album save API",lambda:(qa.mutation(peer,bid,"PUT",{"active":False}),verify(qa.get(p,bid)["active"] is False)))
            # A play event is explicit and retry-safe; not artificial measured playback.
            qa.mutation(p,"data/history/privacy","PUT",{"enabled":True})
            play_id=uuid.uuid4().hex;event_id=uuid.uuid4().hex
            event={"event_id":event_id,"play_id":play_id,"track_id":101,"event":"playing","position":0,"context":"library"}
            check("S5-21 history revision advances API",lambda:revision("history_revision",lambda:qa.mutation(p,"data/history",body=event)))
            hist_before=qa.get(p,"data/history")["total"]
            check("S5-22 repeated event id dedup API",lambda:(qa.mutation(peer,"data/history",body=event),verify(qa.get(p,"data/history")["total"]==hist_before)))
            check("S5-23 progress same play not duplicate API",lambda:(qa.mutation(peer,"data/history",body={**event,"event_id":uuid.uuid4().hex,"event":"progress","position":12}),verify(qa.get(p,"data/history")["total"]==hist_before)))
            stats=qa.get(p,"data/profile/stats")
            check("S5-24 stats correct aggregate and top track API",lambda:verify(stats["plays"]>=1 and stats["listened_tracks"]>=1 and any(x["id"]==101 for x in stats["top_tracks"])))
            check("S5-25 stats peer view same account API",lambda:verify(qa.get(peer,"data/profile/stats")==stats))
            check("S5-26 stats privacy setting API",lambda:(qa.mutation(peer,"data/history/privacy","PUT",{"enabled":False}),verify(qa.get(p,"data/profile/stats")["history_enabled"] is False)))
            hidden={**event,"play_id":uuid.uuid4().hex,"event_id":uuid.uuid4().hex}
            check("S5-27 private history disabled ignores event API",lambda:(qa.mutation(p,"data/history",body=hidden),verify(qa.get(peer,"data/history")["total"]==hist_before)))
            qa.mutation(p,"data/history/privacy","PUT",{"enabled":True})
            check("S5-28 delete single history entry reflects stats API",lambda:(qa.mutation(p,"data/history/"+play_id,"DELETE"),verify(qa.get(peer,"data/history")["total"]==hist_before-1)))
            preview_body={"provider":"yandex","url":"https://music.yandex.ru/users/demo/playlists/1?fixture_count=3"}
            check("S5-29 invalid non-fixture import source denied API",lambda:denied(p,"data/imports/preview","POST",{"provider":"yandex","url":"https://invalid.example/private"},(422,503)))
            imp=qa.mutation(p,"data/imports/preview",body=preview_body);job="data/imports/"+str(imp["id"])
            check("S5-30 imported preview ownership API",lambda:denied(other,job))
            check("S5-31 import retry from cancelled preview API",lambda:(qa.mutation(p,job+"/cancel"),verify(qa.mutation(peer,job+"/retry")["status"]=="preview")))
            check("S5-32 wrong owner import cancellation API",lambda:denied(other,job+"/cancel","POST",{}))
            check("S5-33 import to existing playlist API",lambda:verify(qa.mutation(p,"data/imports",body={"preview_id":imp["id"],"playlist_id":pid})["playlist_id"]==pid))
            check("S5-34 repeat synthetic import start rejected API",lambda:denied(peer,"data/imports","POST",{"preview_id":imp["id"],"playlist_id":pid},(409,)))
            def completed_import():
                for _ in range(50):
                    jobdata=qa.get(peer,job)
                    if jobdata["status"]=="completed":break
                    peer.wait_for_timeout(100)
                verify(jobdata["status"]=="completed" and jobdata["processed"]==3)
            check("S5-35 import resumed/read by other session API",completed_import)
            check("S5-36 import result survives browser reload API",lambda:(peer.reload(),verify(qa.get(peer,job)["status"]=="completed")))
            # Devices: separate signed sessions across contexts.
            sessions=qa.get(p,"auth/sessions")
            check("S5-37 sessions list only own devices API",lambda:verify(len(sessions)>=2 and sum(bool(s["current"]) for s in sessions)==1))
            peer_current=next(s["sid"] for s in qa.get(peer,"auth/sessions") if s["current"])
            other_current=next(s["sid"] for s in qa.get(other,"auth/sessions") if s["current"])
            check("S5-38 cannot revoke other user's device API",lambda:denied(p,"auth/sessions/revoke","POST",{"sid":other_current},(403,404)))
            # Connect continuation is metadata-only; it must never move playback remotely.
            current=next(s["sid"] for s in qa.get(p,"auth/sessions") if s["current"])
            connect_state={"track_id":101,"position":7.0,"context":"library","playing":True,"seq":1}
            check("S5-C01 Connect explicit enabled same-account devices API",lambda:verify(qa.get(peer,"connect")["enabled"] and any(d["sid"]==current for d in qa.get(peer,"connect")["devices"])))
            check("S5-C02 publish playback state API",lambda:verify(qa.mutation(p,"connect/state",body=connect_state)["accepted"] is True))
            check("S5-C03 older sequence rejected as stale API",lambda:verify(qa.mutation(p,"connect/state",body={**connect_state,"position":3.0})["accepted"] is False))
            check("S5-C04 other account device isolated API",lambda:verify(not any(d["sid"]==current for d in qa.get(other,"connect")["devices"])))
            check("S5-C05 continue cross-account denied API",lambda:denied(other,"connect/continue","POST",{"sid":current}))
            def continuation():
                result=qa.mutation(peer,"connect/continue",body={"sid":current})
                verify(result["track"]["id"]==101 and result["position"]==7.0 and "url" not in result and "url" not in result["track"])
                verify(peer.locator("audio").evaluate("a=>a.paused"))
            check("S5-C06 continuation metadata no autoplay API",continuation)
            check("S5-C07 invalid seek position denied API",lambda:denied(p,"connect/state","POST",{**connect_state,"seq":2,"position":1000.0},(422,)))
            check("S5-C08 private local file cannot share through Connect API",lambda:denied(p,"connect/state","POST",{**connect_state,"seq":3,"track_id":1000000001},(422,)))
            def connect_ui():
                qa.nav(peer,"Профиль")
                peer.get_by_role("heading",name="FreeDom Connect Preview",exact=True).wait_for()
                qa.shot(peer,"stage5-connect")
                peer.get_by_role("button",name="Продолжить на этом устройстве",exact=True).first.click()
                verify(peer.locator("audio").evaluate("a=>a.paused"))
            check("S5-C09 continue on explicit UI action paused",connect_ui)
            check("S5-39 revoke other same-account session API",lambda:(qa.mutation(p,"auth/sessions/revoke",body={"sid":peer_current}),verify(peer.request.get(stage.ORIGIN+"/api/web/auth/me").status==401)))
            check("S5-40 current device remains after peer revoke API",lambda:verify(qa.get(p,"auth/me")["id"]==1))
            qa.nav(p,"Профиль");qa.shot(p,"stage5-profile")
            def profile_ui():
                for label in ("Моя статистика","Конфиденциальность","Сессии и устройства"):
                    p.get_by_text(label,exact=True).first.wait_for()
                qa.shot(p,"stage5-statistics-devices")
            check("S5-U01 stats privacy and devices UI",profile_ui)
            check("S5-41 normal Free cannot use Wave V2 preview API",lambda:verify(qa.get(p,"music/wave-v2/status")["available"] is False))
            tester_ctx=qa.browser_context(browser);tester=qa.setup_page(tester_ctx)
            check("S5-42 explicit synthetic V2 tester login",lambda:profile(tester,"Wave V2 tester",8),True)
            check("S5-43 explicit tester Wave V2 eligibility API",lambda:verify(qa.get(tester,"music/wave-v2/status")["available"] is True))
            qa.nav(tester,"Главная");qa.shot(tester,"stage5-wave-v2-preview")
            def mood_ui():
                tester.get_by_role("button",name="Волна 2.0, настройки Волны",exact=True).click()
                dialog=tester.locator("dialog.wave-settings-dialog[open]")
                dialog.wait_for();dialog.get_by_text("Волна 2.0",exact=False).first.wait_for()
                qa.shot(tester,"stage5-wave-moods")
                dialog.get_by_role("button",name="Спокойное",exact=True).click()
                qa.shot(tester,"stage5-wave-mood-selected")
            check("S5-U02 Wave settings and mood selection UI",mood_ui)
            admin_ctx=qa.browser_context(browser);admin=qa.setup_page(admin_ctx)
            check("S5-44 non-admin health diagnostic denied API",lambda:denied(p,"admin/status"))
            check("S5-45 synthetic admin signed login",lambda:profile(admin,"QA admin (local only)",9),True)
            check("S5-46 admin aggregate diagnostic API",lambda:verify(raw(admin,"admin/status").ok))
            def admin_ui():
                admin.goto(stage.ORIGIN+"/admin");admin.get_by_text("Диагностика",exact=False).first.wait_for();qa.shot(admin,"stage5-admin-diagnostic")
            check("S5-U03 admin diagnostic screen",admin_ui)
            ctx.close();peer_ctx.close();other_ctx.close();tester_ctx.close();admin_ctx.close();browser.close()
    finally:
        (OUT/"browser-extension.json").write_text(json.dumps({"cases":qa.CASES,"browser_errors":qa.ERRORS,"scope":"synthetic local preview; actual browser contexts with API-labelled cases distinct from UI clicks"},ensure_ascii=False,indent=2,default=lambda obj:type(obj).__name__),encoding="utf-8")
        print("PASS",sum(c["status"]=="pass" for c in qa.CASES),"FAIL",sum(c["status"]=="fail" for c in qa.CASES),flush=True)
if __name__=="__main__":
    if os.getenv("FM_STAGE5_CORE")=="1":run_core()
    else:run_extension()