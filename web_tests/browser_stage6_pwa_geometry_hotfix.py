"""Stage 6 hotfix — real generated PNG, centered artwork and stable standalone dock.

Run ONLY after isolated worktree preview build on a free loopback test port.
The iPhone screenshot is not copied or used here. Synthetic cover injected into
real local prepare response, no real account, no external source or audio data.
Chromium emulates standalone marker / stale VisualViewport; not physical iOS.
"""
import io,json,os,uuid
from pathlib import Path
from PIL import Image,ImageDraw
from playwright.sync_api import sync_playwright,expect
import web_stage
from web_stage import ROOT,local_media
from web_stage.store import prepare
from web_tests import browser_stage4 as stage,browser_stage3 as qa,preview
import web_stage.app as stage_app

PORT=int(os.environ.get("FD_HOTFIX_TEST_PORT","8785"))
assert PORT in (8783,8785,8786)
ORIGIN=f"http://127.0.0.1:{PORT}"
OUT=ROOT/"evidence-stage6"/"mobile-geometry-hotfix"
COVER="/__qa-hotfix-cover.png"

def fixture():
    # Rectangular, asymmetric, marked corners expose cropping and centering.
    img=Image.new("RGB",(960,640),"#183155");d=ImageDraw.Draw(img)
    d.rectangle((0,0,479,319),fill="#d75d4b");d.rectangle((480,0,959,319),fill="#2eae84")
    d.rectangle((0,320,479,639),fill="#4979c8");d.rectangle((480,320,959,639),fill="#dfb54d")
    d.rectangle((12,12,947,627),outline="white",width=12)
    d.ellipse((350,190,610,450),fill="#182941",outline="white",width=8)
    f=io.BytesIO();img.save(f,"PNG");return f.getvalue()

def bounds(locator):
    box=locator.bounding_box()
    assert box is not None
    return box

def dock(page):
    return [bounds(page.locator(".fd-tide-nav")),bounds(page.locator(".fd-player"))]

def same_dock(a,b):
    for x,y in zip(a,b):
        for key in ("x","y","width","height"):assert abs(x[key]-y[key])<=1,(a,b)

def main():
    isolated=(ROOT/".stage"/("stage6-geometry-"+uuid.uuid4().hex)).resolve()
    isolated.mkdir(parents=True,exist_ok=False)
    web_stage.STAGE=local_media.STAGE=isolated
    path=prepare("stage5perf");assert path.is_relative_to(isolated)
    if os.getenv("FD_HOTFIX_TEST_DIST"):
        dist_root=Path(os.environ["FD_HOTFIX_TEST_DIST"]).resolve()
        assert dist_root.is_relative_to(ROOT/".stage") and (dist_root/"web"/"dist"/"index.html").is_file()
        stage_app.ROOT=dist_root
    stage.PORT=PORT;stage.ORIGIN=ORIGIN;stage.OUT=OUT;stage.configure();qa.OUT=OUT
    OUT.mkdir(parents=True,exist_ok=True)
    results={}
    png=fixture()
    app=preview.create_preview(path,"unexposed-hotfix-geometry",lambda:None)
    with stage.serve(app),sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1","--disable-sync","--no-first-run","--enable-unsafe-swiftshader"])
        context=qa.browser_context(browser,reduced=True)
        context.add_init_script("""Object.defineProperty(navigator,'standalone',{get:()=>true});Object.defineProperty(window,'orientation',{get:()=>0,configurable:true});Object.defineProperty(navigator,'userAgent',{get:()=>'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1'});
          const v=window.visualViewport;
          if(v){const real=Object.getOwnPropertyDescriptor(VisualViewport.prototype,'height').get;
             Object.defineProperty(v,'height',{get:()=>window.__fdQAVV??real.call(v)});
          }""")
        context.route(ORIGIN+COVER,lambda route:route.fulfill(status=200,content_type="image/png",body=png))
        def prepare_cover(route):
            response=route.fetch()
            if response.ok:
                data=response.json()
                if isinstance(data.get("track"),dict):
                    data["track"]["cover"]=COVER
                    route.fulfill(response=response,json=data)
                    return
            route.fulfill(response=response)
        context.route(ORIGIN+"/api/web/music/prepare/**",prepare_cover)
        page=qa.setup_page(context);page.set_viewport_size({"width":430,"height":932})
        page.set_default_timeout(10000);qa.auth(page)
        expect(page.locator(".shell-mobile.mobile-standalone")).to_be_visible()
        page.add_style_tag(content=":root{--fd-safe-top:47px!important;--fd-safe-bottom:34px!important;--fd-safe-left:0px!important;--fd-safe-right:0px!important}")
        page.get_by_role("button",name="Моя волна",exact=True).click()
        page.wait_for_function("""()=>{const a=document.querySelector('audio');return a&&a.readyState>=2&&!a.paused&&a.currentTime>.2}""",timeout=20000)
        page.wait_for_function("""()=>getComputedStyle(document.querySelector('.fd-player .fd-cover')).backgroundImage.includes('__qa-hotfix-cover.png')""")
        actual=page.evaluate("""async()=>{const i=new Image();i.src='/__qa-hotfix-cover.png';await i.decode();return [i.naturalWidth,i.naturalHeight]}""")
        assert actual==[960,640],actual
        page.evaluate("window.__fdQAAudio=document.querySelector('audio')")
        baseline=dock(page)
        page.evaluate("window.__fdQAVV=innerHeight-55;visualViewport.dispatchEvent(new Event('resize'))")
        page.wait_for_timeout(120)
        clamped=dock(page)
        for before,after in zip(baseline,clamped):
            assert 0<=before["y"]-after["y"]<=57,(baseline,clamped)
        assert page.evaluate("document.querySelector('.fd-tide-nav').getBoundingClientRect().bottom<=innerHeight-55+1")
        metrics=page.evaluate("JSON.parse(document.querySelector('.shell').dataset.fdViewport)")
        assert metrics["reserved"]==34,metrics
        assert abs(page.evaluate("document.querySelector('.fd-tide-nav').getBoundingClientRect().bottom")-(page.evaluate("innerHeight")-55-2))<=1.5,metrics
        assert clamped[0]["height"]>=54 and clamped[1]["height"]>=62
        guards=page.evaluate("""()=>{function touch(x,target=document,n=1){
          const e=new Event('touchstart',{bubbles:true,cancelable:true});
          Object.defineProperty(e,'touches',{value:Array.from({length:n},(_,i)=>({clientX:x+i*30,screenX:x+i*30,screenY:100}))});
          target.dispatchEvent(e);return e.defaultPrevented}
          const left=touch(3),right=touch(innerWidth-3),center=touch(innerWidth/2),multi=touch(3,document,2);
          const input=document.createElement('input');document.body.appendChild(input);const edit=touch(3,input);input.remove();
          const e=new Event('touchcancel',{bubbles:true});Object.defineProperty(e,'touches',{value:[]});document.dispatchEvent(e);
          return {left,right,center,multi,edit}}""")
        assert guards=={"left":True,"right":True,"center":False,"multi":False,"edit":False},guards
        results["edge_history_guard"]=guards
        results["ios_reserved_inset_once"]=metrics
        qa.shot(page,"hotfix-visible-dock-shorter-viewport")
        page.evaluate("window.__fdQAVV=null;visualViewport.dispatchEvent(new Event('resize'))")
        same_dock(baseline,dock(page))
        results["standalone_55px_visible_dock_clamped"]=baseline
        page.locator(".fd-player .fd-cover").click();expect(page.locator(".fd-full")).to_be_visible()
        results["artwork"]={}
        for w,h in ((430,932),(390,844),(320,568),(844,390)):
            page.set_viewport_size({"width":w,"height":h});page.wait_for_timeout(100)
            art=page.locator(".fd-full .fd-large")
            expect(art).to_be_visible()
            value=art.evaluate("""e=>{const b=e.getBoundingClientRect(),p=e.parentElement.getBoundingClientRect(),s=getComputedStyle(e);return {left:b.left,right:b.right,top:b.top,bottom:b.bottom,width:b.width,height:b.height,parentLeft:p.left,parentRight:p.right,parentTop:p.top,parentBottom:p.bottom,bg:s.backgroundImage,size:s.backgroundSize,position:s.backgroundPosition,repeat:s.backgroundRepeat}}""")
            assert abs(value["left"]-value["parentLeft"]-(value["parentRight"]-value["right"]))<=1.5,value
            assert value["left"]>=value["parentLeft"]-1 and value["right"]<=value["parentRight"]+1,value
            assert value["top"]>=value["parentTop"]-1 and value["bottom"]<=value["parentBottom"]+1,value
            assert abs(value["width"]-value["height"])<=1.5,value
            assert COVER in value["bg"] and value["size"]=="contain" and value["position"]=="50% 50%" and value["repeat"]=="no-repeat",value
            results["artwork"][f"{w}x{h}"]=value
            qa.shot(page,f"hotfix-real-image-{w}x{h}")
        page.set_viewport_size({"width":430,"height":932});page.locator(".fd-full .fd-close").click()
        expect(page.locator(".fd-player")).to_be_visible();same_dock(baseline,dock(page))
        page.get_by_role("navigation",name="Основная навигация").get_by_role("link",name="Поиск",exact=True).click()
        field=page.get_by_role("searchbox",name="Поиск музыки");field.fill("Studio")
        page.evaluate("window.__fdQAVV=innerHeight-280;visualViewport.dispatchEvent(new Event('resize'))")
        expect(page.locator(".mobile-keyboard")).to_be_visible();expect(page.locator(".fd-tide-nav")).to_be_hidden()
        field.blur();expect(page.locator(".fd-tide-nav")).to_be_hidden()
        page.evaluate("window.__fdQAVV=null;visualViewport.dispatchEvent(new Event('resize'))")
        expect(page.locator(".fd-tide-nav")).to_be_visible();same_dock(baseline,dock(page));expect(field).to_have_value("Studio")
        results["keyboard_standalone_hides_and_restores"]=True
        assert page.evaluate("getComputedStyle(document.body).position")=="relative"
        assert abs(page.evaluate("document.body.getBoundingClientRect().height")-page.evaluate("document.querySelector('.shell').getBoundingClientRect().height"))<1.5
        nav=page.locator(".fd-tide-nav")
        touch=context.new_cdp_session(page)
        for label in ("Главная","Медиатека","Поиск"):
            link=nav.get_by_role("link",name=label,exact=True)
            b=link.bounding_box();x=b["x"]+b["width"]/2;y=b["y"]+b["height"]/2
            assert page.evaluate("([x,y])=>!!document.elementFromPoint(x,y)?.closest('.fd-tide-nav a')",[x,y]),label
            touch.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[{"x":x,"y":y,"id":1}]})
            touch.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
            expect(link).to_have_attribute("aria-current","page")
        results["visible_nav_hit_targets_after_keyboard"]=True

        tiles=page.locator(".search-page .music-tiles.artists .tile-cover")
        expect(tiles.first).to_be_visible(timeout=12000)
        for t in tiles.all():
            b=bounds(t);assert b["width"]<=119,b
            assert t.evaluate("e=>getComputedStyle(e).borderRadius")=="50%"
        qa.shot(page,"hotfix-compact-artist-tiles")
        results["mobile_artist_tile_count"]=tiles.count()
        assert page.evaluate("window.__fdQAAudio===document.querySelector('audio')")
        assert not qa.ERRORS,qa.ERRORS
        context.close();browser.close()
    (OUT/"browser-mobile-geometry-hotfix.json").write_text(json.dumps({"scope":"Chromium standalone and transient visual viewport emulation; physical iPhone not tested","results":results,"errors":qa.ERRORS},ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(results,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
