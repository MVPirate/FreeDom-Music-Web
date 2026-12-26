import { useId, useLayoutEffect, useRef, useState, type CSSProperties, type PointerEvent } from "react";
import { House, Search, LibraryBig } from "lucide-react";
import { Link } from "react-router-dom";

export type MobileTab = 0 | 1 | 2;
const tabs = [
  { icon: House, label: "Главная" },
  { icon: Search, label: "Поиск" },
  { icon: LibraryBig, label: "Медиатека" },
] as const;

/**
 * Adapted from the approved Mini App frontend/tide-live.js:
 * signed red/green normal map of the rounded glass rim. Unlike the original
 * WKWebView scene cloning, this mobile web surface never duplicates DOM,
 * images, media, or the long library; it distorts only an inert light field.
 */
export function tideNormalMap(width: number, height: number, radius: number) {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) return "";
  const image = ctx.createImageData(width, height), pixels = image.data;
  const r = Math.min(radius, width / 2, height / 2);
  const halfWidth = width / 2, halfHeight = height / 2;
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    const dx = x + .5 - width / 2, dy = y + .5 - height / 2;
    const qx = Math.abs(dx) - halfWidth + r, qy = Math.abs(dy) - halfHeight + r;
    const ox = Math.max(qx, 0), oy = Math.max(qy, 0), length = Math.hypot(ox, oy);
    const distance = length + Math.min(Math.max(qx, qy), 0) - r;
    let nx = 0, ny = 0;
    if (length > 0) { nx = ox / length * Math.sign(dx); ny = oy / length * Math.sign(dy); }
    else if (qx > qy) nx = Math.sign(dx);
    else ny = Math.sign(dy);
    const t = Math.max(0, Math.min(1, -distance / 20));
    const amount = distance <= 0 && distance >= -20 ? Math.sin(Math.PI * t) * .24 : 0;
    const i = (y * width + x) * 4;
    pixels[i] = 128 - Math.round(nx * amount * 255);
    pixels[i + 1] = 128 - Math.round(ny * amount * 255);
    pixels[i + 2] = 128; pixels[i + 3] = 255;
  }
  ctx.putImageData(image, 0, 0);
  return canvas.toDataURL("image/png");
}

function TideOptics({ lens = false }: { lens?: boolean }) {
  const ref = useRef<SVGSVGElement>(null);
  const id = "fd-tide-" + useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const [field, setField] = useState({ width: 0, height: 0, url: "" });
  useLayoutEffect(() => {
    const node = ref.current;
    if (!node) return;
    let key = "";
    const resize = () => {
      const rect = node.getBoundingClientRect();
      // One small field per geometry; no animation frame or scene clone.
      const width = Math.min(640, Math.round(rect.width)), height = Math.min(84, Math.round(rect.height));
      if (width < 10 || height < 10 || key === width + ":" + height) return;
      key = width + ":" + height;
      try { setField({ width, height, url: tideNormalMap(width, height, height / 2) }); }
      catch { /* CSS glass remains usable when canvas/SVG filtering is unavailable. */ }
    };
    resize();
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(resize) : null;
    observer?.observe(node);
    if (!observer) window.addEventListener("resize", resize);
    return () => { observer?.disconnect(); window.removeEventListener("resize", resize); };
  }, []);
  const w = field.width || 100, h = field.height || 60;
  return <svg ref={ref} className="fd-tide-optics" aria-hidden="true" focusable="false" viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none">
    <defs>
      <linearGradient id={id + "-light"} x1="0" x2="1" y1="0" y2="1">
        <stop stopColor={lens ? "#daf6ff" : "#c8e8ff"} stopOpacity={lens ? ".32" : ".20"}/>
        <stop offset=".2" stopColor="#79b8f5" stopOpacity=".09"/>
        <stop offset=".52" stopColor="#377ed6" stopOpacity=".04"/>
        <stop offset=".85" stopColor="#0d294c" stopOpacity=".23"/>
        <stop offset="1" stopColor="#b5ddff" stopOpacity=".26"/>
      </linearGradient>
      {field.url && <filter id={id} x="0" y="0" width={w} height={h} filterUnits="userSpaceOnUse" primitiveUnits="userSpaceOnUse" colorInterpolationFilters="sRGB">
        <feImage href={field.url} x="0" y="0" width={w} height={h} preserveAspectRatio="none" result="normal"/>
        <feDisplacementMap in="SourceGraphic" in2="normal" scale={lens ? 24 : 18} xChannelSelector="R" yChannelSelector="G"/>
      </filter>}
    </defs>
    <g filter={field.url ? `url(#${id})` : undefined}>
      <rect x="0" y="0" width={w} height={h} rx={h/2} fill={`url(#${id}-light)`}/>
      <path d={`M${h*.32},${h*.15} Q${w*.45},${-h*.03} ${w-h*.28},${h*.16}`} fill="none" stroke="#dcf6ff" strokeOpacity={lens ? .32 : .17} strokeWidth=".8"/>
    </g>
  </svg>;
}

export function MobileTide({ selected, destinations, onPick }: {
  selected: MobileTab; destinations: readonly string[]; onPick: (tab: MobileTab) => void;
}) {
  const nav = useRef<HTMLElement>(null), lens = useRef<HTMLSpanElement>(null);
  const drag = useRef<{ id: number; x: number; moved: boolean; offset: number; tap: MobileTab; position: number } | null>(null);
  const [slide, setSlide] = useState<number | null>(null);
  const suppressClickUntil=useRef(0);
  const current = slide ?? selected;
  const clamp=(n:number,lo:number,hi:number)=>Math.max(lo,Math.min(hi,n));
  function geometry() {
    const rect = nav.current!.getBoundingClientRect();
    const first=nav.current!.querySelector("a")?.getBoundingClientRect();
    return {start:first?.left??rect.left+5,width:first?.width??(rect.width-10)/3};
  }
  function pointerDown(e: PointerEvent<HTMLElement>) {
    if (e.button !== 0 || !e.isPrimary || !nav.current || drag.current || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const g=geometry();if(g.width<=0)return;
    const x=e.clientX-g.start;
    // Grab the actual animated position, even during a previous settling transition.
    const pos=clamp((lens.current?.getBoundingClientRect().left??g.start+selected*g.width)-g.start,0,2*g.width);
    drag.current={id:e.pointerId,x:e.clientX,moved:false,offset:x>=pos&&x<=pos+g.width?x-pos:g.width/2,tap:clamp(Math.floor(x/g.width),0,2) as MobileTab,position:pos/g.width};
    setSlide(pos/g.width);
    // Match Mini App: capture on contact (not after a threshold), so the lens
    // receives movement even when the finger leaves the original link.
    try{nav.current.setPointerCapture(e.pointerId)}catch{}
  }
  function follow(e:PointerEvent<HTMLElement>,d:NonNullable<typeof drag.current>){
    const g=geometry();
    d.position=clamp((e.clientX-g.start-d.offset)/g.width,0,2);
    setSlide(d.position);
  }
  function pointerMove(e: PointerEvent<HTMLElement>) {
    const d=drag.current;
    if(!d||d.id!==e.pointerId||!nav.current)return;
    if(Math.abs(e.clientX-d.x)>3)d.moved=true;
    if(d.moved)follow(e,d);
  }
  function finish(e: PointerEvent<HTMLElement>, cancel = false) {
    const d=drag.current;
    if(!d||d.id!==e.pointerId)return;
    if(!cancel&&d.moved)follow(e,d);
    const target=d.moved?Math.round(d.position) as MobileTab:d.tap;
    drag.current=null;
    setSlide(null);
    if(!cancel){suppressClickUntil.current=performance.now()+400;if(!d.moved||target!==selected)onPick(target);}
  }
  return <nav ref={nav} className={"fd-tide-nav" + (slide !== null ? " dragging" : "")}
    aria-label="Основная навигация" onPointerDown={pointerDown} onPointerMove={pointerMove}
    onPointerUp={e=>finish(e)} onPointerCancel={e=>finish(e,true)} onLostPointerCapture={e=>{if(e.target===nav.current)finish(e,true)}}
    style={{ "--fd-lens-tab": current } as CSSProperties}>
    <TideOptics/>
    <span ref={lens} className="fd-tide-lens" aria-hidden="true"><TideOptics lens/></span>
    {tabs.map(({ icon: Icon, label }, i) => <Link key={i} to={destinations[i]}
      className={selected === i ? "active" : ""} aria-current={selected === i ? "page" : undefined}
      style={slide===null?undefined:{"--fd-tab-near":Math.max(0,1-Math.abs(slide-i))} as CSSProperties}
      onClick={e => { if (!e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) { e.preventDefault(); if(e.detail===0||performance.now()>=suppressClickUntil.current)onPick(i as MobileTab); } }}>
      <Icon size={24} strokeWidth={2.1} aria-hidden="true"/>
      <span>{label}</span>
    </Link>)}
  </nav>;
}
