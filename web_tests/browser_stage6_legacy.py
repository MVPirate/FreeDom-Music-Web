"""Run retained Stage4/5 browser scenarios on Stage6, only adapt intentional navigation.
Original stage4/5 tests remain unchanged. Preserve output in evidence-stage6/legacy.
"""
import argparse,json,uuid
from pathlib import Path
import web_stage
from web_stage import ROOT,local_media
from web_tests import browser_stage3 as qa,browser_stage4 as stage,browser_stage5 as ext
OUT=ROOT/"evidence-stage6"/"legacy"
def setup():
    isolated=(ROOT/".stage"/("stage6-legacy-"+uuid.uuid4().hex)).resolve();isolated.mkdir()
    web_stage.STAGE=local_media.STAGE=isolated
    stage.OUT=ext.OUT=qa.OUT=OUT;stage.PORT=8786;stage.ORIGIN="http://127.0.0.1:8786";stage.VIDEO=False
    OUT.mkdir(parents=True,exist_ok=True)
    old_find=qa.find;old_nav=qa.nav
    def find(p,title):
        if p.locator(".fd-tide-nav").is_visible() and not p.get_by_role("searchbox",name="Поиск музыки").is_visible():
            p.locator(".fd-tide-nav").get_by_role("link",name="Поиск",exact=True).click()
        p.get_by_role("searchbox",name="Поиск музыки").fill(title)
        p.get_by_role("button",name="Слушать "+title,exact=False).first.wait_for()
    def play(p,title):
        find(p,title)
        p.get_by_role("button",name="Слушать "+title,exact=False).first.click()
        p.wait_for_function("()=>{const a=document.querySelector('audio');return a&&!a.paused&&a.currentTime>.05&&a.readyState>=2}",timeout=12000)
        assert p.locator("audio").evaluate("a=>a.src.startsWith(location.origin+'/api/web/music/')")
    def nav(p,label):
        mobile=p.locator(".fd-tide-nav")
        if mobile.is_visible() and label in ("Главная","Поиск","Медиатека"):
            mobile.get_by_role("link",name=label,exact=True).click();p.wait_for_timeout(500)
        elif mobile.is_visible() and label=="Профиль":p.get_by_role("link",name="Профиль",exact=True).click()
        else:old_nav(p,label)
    qa.find=find;qa.play=play;qa.nav=nav
if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("suite",choices=["core","extension"]);args=parser.parse_args()
    setup()
    if args.suite=="core":ext.run_core()
    else:ext.run_extension()
