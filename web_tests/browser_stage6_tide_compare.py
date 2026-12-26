"""Render the actual Mini App Tide CSS/paths in an inert source reference.
This is a geometry/style comparison, not a live authenticated Mini App capture.
No Mini App JS, API, credentials, or personal data are executed/read.
"""
import os,re,json
from pathlib import Path
from playwright.sync_api import sync_playwright
from PIL import Image,ImageDraw,ImageFont
from web_stage import ROOT

OUT=ROOT/"evidence-stage6"/"mobile-shell"
SOURCE=Path(os.environ.get("FM_MINIAPP_TIDE_SOURCE",r"C:\Users\developer\OneDrive\Desktop\all mus\mus beta\frontend\tide-live.js"))
def main():
    source=SOURCE.read_text(encoding="utf-8")
    keys=("body.tide :is(.player-bar,#tide-nav,.fp-controls)","body.tide :is(.player-bar,#tide-nav)","body.tide #tide-nav","#tide-nav button","#tide-lens",".td button,button.td",".td svg,button.td svg")
    # Read exact original initial Tide rules; later live-scene optical duplication
    # requires the authenticated Mini App DOM and is not executed here.
    style=source.split("style.textContent=\u0060",1)[1]
    body=re.search(r"^body\.tide\s*\{[^}]*\}",style).group()
    rules=[]
    for key in keys:
        match=re.search(r"(?m)^"+re.escape(key)+r"\{[^}]*\}",style)
        if not match: raise RuntimeError(f"source CSS rule absent: {key}")
        rules.append(match.group())
    paths={}
    for key in ("home","find","lib"):
        paths[key]=re.search(r"(?:\{|,)"+key+r":'([^']+)'",source).group(1)
    buttons="".join(f'<button style="color:{"#edf9ff" if i==0 else "#acbdd2"}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="{paths[key]}"/></svg>{label}</button>' for i,(key,label) in enumerate(zip(("home","find","lib"),("Главная","Поиск","Библиотека"))))
    html='<meta charset=utf-8><style>html,body{margin:0;height:100%;box-sizing:border-box}body{--bottom-inset:0px}'+body+"".join(rules)+'</style><body class="tide"><nav class="td" id="tide-nav"><span id="tide-lens"></span>'+buttons+'</nav></body>'
    target=OUT/"screens"/"mini-app-tide-source-reference.png"
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND","--disable-sync","--no-first-run"])
        p=browser.new_page(viewport={"width":390,"height":844},locale="ru-RU")
        p.route("**/*",lambda route:route.abort())
        p.set_content(html);p.locator("#tide-nav").screenshot(path=str(target))
        browser.close()
    src=Image.open(target).convert("RGB")
    web=Image.open(OUT/"screens"/"tide-lens-home-closeup.png").convert("RGB")
    out=Image.new("RGB",(840,232),(7,13,25));draw=ImageDraw.Draw(out)
    try: font=ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf",20);small=ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf",14)
    except OSError:font=small=ImageFont.load_default()
    draw.text((22,20),"Mini App — исходные CSS и SVG",(230,243,255),font=font)
    draw.text((426,20),"Web — мобильный экран этапа 6",(230,243,255),font=font)
    out.paste(src,(22,61));out.paste(web,(426,61))
    draw.text((22,144),"Изолированный рендер source reference",(155,181,212),font=small)
    draw.text((426,144),"Реальный screenshot Chromium preview",(155,181,212),font=small)
    draw.text((22,183),"Не авторизованный live Mini App. Нет пользовательских данных или сетевых запросов.",(170,190,215),font=small)
    out.save(OUT/"tide-source-vs-web.png")
    (OUT/"tide-source-vs-web.json").write_text(json.dumps({"reference":"actual Tide source CSS rules and three SVG paths rendered inertly; live optical scene cloning not executed","web":"integrated preview screenshot, synthetic QA account","source_size":src.size,"web_size":web.size},ensure_ascii=False,indent=2),encoding="utf-8")
if __name__=="__main__":main()
