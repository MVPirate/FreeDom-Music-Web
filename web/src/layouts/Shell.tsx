import { NavLink,Route,Routes,useLocation,useNavigate,useSearchParams,useNavigationType } from "react-router-dom";
import { useEffect,useLayoutEffect,useRef,useState } from "react";
import { House,LibraryBig,Gem,PanelLeft,Search,Play,Plus, X,ShieldCheck,ChevronLeft } from "lucide-react";
import { Player,usePlayer,type MusicTrack } from "../player/Player";
import { Account,Avatar } from "../pages/Account";
import { Benefits } from "../premium/Benefits";
import { LiquidGlassBackground } from "../wave/Glass";
import { Brand } from "../components/Brand";
import { LibraryPage,SearchPage,Detail,LocalFiles,fetchMusic,useLibrarySync } from "../pages/Music";
import { useUI } from "../stores/ui";
import { useVisual } from "../stores/visual";
import type { User } from "../types/models";
import {useQuery} from "@tanstack/react-query";
import { WaveSettings,WaveSettingsButton } from "../wave/WaveSettings";
import {waveHomeView} from "../wave/homeView";
import {defaultWavePrefs,previewV2Allowed,waveRequest,type WavePrefs,type WaveCapabilities} from "../wave/preferences";
import {ConnectOffer} from "../pages/Connect";
import {Admin} from "../pages/Admin";
import {usePwa,PwaNotice} from "../pwa/Pwa";
import {useOfflineSession} from "../pwa/offline";
import "../styles/stage5.css";
import { MobileTide,type MobileTab } from "./MobileTide";
import {mobileViewportPolicy,dockReservedInset,type ViewportMemory} from "./mobileViewport";
import {installStandaloneShellLock} from "./standaloneInteraction";
import {LegalPage} from "../pages/Legal";
import "../styles/stage6-mobile.css";
import "../styles/stage6-standalone-lock.css";

function WaveHome({u}:{u:User}){
 const track=usePlayer(s=>s.track),paused=usePlayer(s=>s.paused),analyser=usePlayer(s=>s.analyser),play=usePlayer(s=>s.playTrack),context=usePlayer(s=>s.context),setWaveOptions=usePlayer(s=>s.setWaveOptions);
 const {inWave,mode}=waveHomeView(context,track,paused);
 const {settings}=useVisual(),[notice,setNotice]=useState(""),[busy,setBusy]=useState(false),[panel,setPanel]=useState(false),[prefs,setPrefs]=useState<WavePrefs>(defaultWavePrefs);
 const session=useRef(Array.from(crypto.getRandomValues(new Uint8Array(12)),b=>b.toString(16).padStart(2,"0")).join(""));
 const status=useQuery({queryKey:["music","wave-settings",u.id],queryFn:({signal})=>fetchMusic<WaveCapabilities>("wave-v2/status",signal),staleTime:15000});
 const canV2=u.rights.premium_active&&previewV2Allowed(status.data,import.meta.env.MODE!=="staging");
 useEffect(()=>{if(!canV2&&prefs.mode==="v2")setPrefs(p=>({...p,mode:"v1"}))},[canV2,prefs.mode]);
 useEffect(()=>{if(context!=="wave")setNotice("")},[context]);
 const pending=useRef(false);
 const start=async()=>{if(pending.current)return;pending.current=true;setBusy(true);setNotice("");const initial=usePlayer.getState();try{
   const path=waveRequest(prefs,status.data,canV2,session.current);
   const result=await fetchMusic<{tracks:(MusicTrack&{playable?:boolean})[];source:"wave_v1"|"fallback"|"wave_v2_preview";synthetic?:boolean}>(path);
   const current=usePlayer.getState();if(current.track?.id!==initial.track?.id||current.context!==initial.context)return;
   const queue=result.tracks.filter(t=>t.playable!==false);
   if(!queue.length){setNotice("Волна сейчас недоступна.");return}
   const params=new URLSearchParams(path.split("?")[1]);
   if(result.source==="wave_v2_preview"&&result.synthetic===true&&path.startsWith("wave-v2/")){
    const mood=params.get("mood");const numeric=(key:string)=>params.has(key)?Number(params.get(key)):undefined;
    setWaveOptions({mode:"v2",session:session.current,mood:mood==="calm"||mood==="balanced"||mood==="energetic"?mood:undefined,energy:numeric("energy"),novelty:numeric("novelty"),diversity:numeric("diversity")});
   }else setWaveOptions({mode:"v1"});
   play(queue[0],queue,"wave");
   if(result.source==="fallback")setNotice("Рекомендации недоступны. Играет выборка локального каталога.");
   else if(result.source==="wave_v2_preview"&&result.synthetic===true)setNotice("Волна 2.0 · локальный preview");
 }catch{setNotice("Не удалось загрузить Волну. Попробуйте снова.")}finally{pending.current=false;setBusy(false)}};
 return <section id="wave-home" className="wave-home" aria-label="Моя волна">
 <LiquidGlassBackground className="wave-canvas" settings={settings} mode={mode} analyser={inWave?analyser:null}/>
 <WaveSettingsButton onClick={()=>setPanel(true)}/>
 <div className="wave-center"><div className="wave-copy" key={inWave?track?.id:"idle"}>
 {inWave&&track?<><h1 className="wave-title song-title">{track.title}</h1><p className="wave-artist">{track.artist}</p></>:<><h1 className="wave-title"><button type="button" className="main-listen wave-start-cta" disabled={busy} onClick={()=>void start()}><Play size={24} fill="currentColor"/>{busy?"Загрузка…":"Моя волна"}</button></h1><p className="wave-artist">Музыка под твой ритм</p></>}
 </div>{notice&&<p role="status">{notice}</p>}<ConnectOffer u={u}/></div>
 {panel&&<WaveSettings u={u} status={status.data} prefs={prefs} onChange={setPrefs} onStart={()=>void start()} busy={busy} onClose={()=>setPanel(false)}/>}
 </section>;
}

const MOBILE_QUERY = "(max-width:740px), (max-width:950px) and (max-height:500px) and (orientation:landscape)";
function useMobileLayout() {
 const [mobile,setMobile]=useState(()=>matchMedia(MOBILE_QUERY).matches);
 useEffect(()=>{const q=matchMedia(MOBILE_QUERY),change=()=>setMobile(q.matches);q.addEventListener("change",change);change();return()=>q.removeEventListener("change",change)},[]);
 return mobile;
}

export function Shell({u}:{u:User}){
 useLibrarySync(u.id);useOfflineSession(u.id,u.rights.premium_active&&u.rights.available.offline_playback===true,u.rights.premium_until);
 const pwa=usePwa(),playing=usePlayer(s=>!!s.track&&!s.paused);
 const hasTrack=usePlayer(s=>!!s.track),expanded=usePlayer(s=>s.expanded);
 const mobile=useMobileLayout();
 const standalone=matchMedia("(display-mode:standalone)").matches||(navigator as Navigator&{standalone?:boolean}).standalone===true;
 const {fold,toggle}=useUI(),loc=useLocation(),go=useNavigate(),navType=useNavigationType(),[params]=useSearchParams(),input=useRef<HTMLInputElement>(null),scroll=useRef<HTMLDivElement>(null),shell=useRef<HTMLDivElement>(null);
 const [searchText,setSearchText]=useState(loc.pathname==="/search"?params.get("q")||"":""),[local,setLocal]=useState(false),[keyboard,setKeyboard]=useState(false);
 const viewportMemory=useRef<ViewportMemory>({width:0,height:0,keyboard:false});
 const routeKey=loc.pathname+loc.search,browse=loc.pathname==="/"||loc.pathname==="/library";
 const mobileHome=mobile&&loc.pathname==="/",profileScreen=mobile&&["/profile","/premium","/admin"].includes(loc.pathname);
 const searchPath=useRef("/search"),libraryPath=useRef("/library"),previousTab=useRef<MobileTab>(0);
 if(loc.pathname==="/search"){searchPath.current=routeKey;previousTab.current=1}
 else if(loc.pathname==="/library"){libraryPath.current=routeKey;previousTab.current=2}
 else if(loc.pathname==="/"){previousTab.current=0}
 const destinations=["/",searchPath.current,libraryPath.current];
 const pick=(tab:MobileTab)=>{
   const target=destinations[tab];
   if(routeKey!==target)go(target);
   else if(!matchMedia("(prefers-reduced-motion: reduce)").matches)scroll.current?.scrollTo({top:0,behavior:"smooth"});
   else scroll.current?.scrollTo({top:0,behavior:"auto"});
 };
 const legal=loc.pathname==="/profile"?params.get("legal"):null;
 const back=()=>{if(legal==="terms"||legal==="privacy"){go("/profile",{replace:true});return}if(typeof history.state?.idx==="number"&&history.state.idx>0)go(-1);else go(destinations[previousTab.current],{replace:true})};
 useLayoutEffect(()=>{if(!mobile||!standalone||!shell.current)return;return installStandaloneShellLock(shell.current,/iPhone|iPad|iPod/i.test(navigator.userAgent)||(navigator.platform==="MacIntel"&&navigator.maxTouchPoints>1))},[mobile,standalone]);
 useLayoutEffect(()=>{
   const viewport=window.visualViewport;
   const update=()=>{
     const el=shell.current;if(!el)return;
     const focus=document.activeElement;
     const typing=focus instanceof HTMLInputElement&&["text","search","email","url","password","tel","number"].includes(focus.type)||focus instanceof HTMLTextAreaElement;
     const decision=mobileViewportPolicy({mobile,standalone,dynamicUnits:typeof CSS!=="undefined"&&CSS.supports("height","100dvh"),width:Math.round(innerWidth),layoutHeight:standalone?Math.min(innerHeight,document.documentElement.clientHeight||innerHeight):innerHeight,visualHeight:viewport?.height??null,scale:viewport?.scale??1,typing},viewportMemory.current);
     viewportMemory.current=decision.memory;
     if(decision.pixelHeight!==null)el.style.setProperty("--fd-viewport-height",decision.pixelHeight+"px");
     else el.style.removeProperty("--fd-viewport-height");
     if(standalone&&mobile){
       if(decision.pixelHeight!==null)document.documentElement.style.setProperty("--fd-frame-height",decision.pixelHeight+"px");
       else document.documentElement.style.removeProperty("--fd-frame-height");
     }

     const ios=/iPhone|iPad|iPod/i.test(navigator.userAgent)||(navigator.platform==="MacIntel"&&navigator.maxTouchPoints>1);
     if(standalone&&mobile&&ios){
       const style=getComputedStyle(el),safe=(name:string)=>parseFloat(style.getPropertyValue(name))||0;
       const safeTop=safe("--fd-safe-top"),safeBottom=safe("--fd-safe-bottom"),visible=decision.pixelHeight??innerHeight;
       const reserved=dockReservedInset({ios,standalone,keyboard:decision.keyboard,scale:viewport?.scale??1,visible,layout:innerHeight,screenHeight:screen.height,screenWidth:screen.width,width:innerWidth,safeTop,safeBottom,offsetTop:viewport?.offsetTop??0});
       el.dataset.iosDock="true";
       el.style.setProperty("--fd-reserved-bottom",reserved+"px");
       el.dataset.fdViewport=JSON.stringify({screenHeight:screen.height,screenWidth:screen.width,innerHeight,clientHeight:document.documentElement.clientHeight,visualHeight:viewport?.height??null,offsetTop:viewport?.offsetTop??0,scale:viewport?.scale??1,safeTop,safeBottom,reserved,visible});
     }else{delete el.dataset.iosDock;delete el.dataset.fdViewport;el.style.removeProperty("--fd-reserved-bottom")}
     setKeyboard(decision.keyboard);
   };
   update();viewport?.addEventListener("resize",update);window.addEventListener("resize",update);
   document.addEventListener("focusin",update);document.addEventListener("focusout",update);
   return()=>{if(standalone&&mobile)document.documentElement.style.removeProperty("--fd-frame-height");viewport?.removeEventListener("resize",update);window.removeEventListener("resize",update);document.removeEventListener("focusin",update);document.removeEventListener("focusout",update)};
 },[mobile,standalone]);
 const positions=useRef(new Map<string,number>());
 useEffect(()=>{setSearchText(loc.pathname==="/search"?params.get("q")||"":"")},[loc.pathname,loc.search]);
 useLayoutEffect(()=>{
   const host=scroll.current;if(!host)return;
   const reduced=matchMedia("(prefers-reduced-motion: reduce)").matches;
   const put=()=>{positions.current.delete(routeKey);positions.current.set(routeKey,host.scrollTop);if(positions.current.size>80)positions.current.delete(positions.current.keys().next().value!)};
   if(mobile){
     const restore=positions.current.get(routeKey)??0;
     let restoring=restore>0,observer:ResizeObserver|null=null,timer:number|undefined;
     const stop=()=>{restoring=false;observer?.disconnect();if(timer!==undefined)clearTimeout(timer)};
     const apply=()=>{
       host.scrollTo({top:restore,behavior:"auto"});
       if(host.scrollHeight-host.clientHeight>=restore-1)stop();
     };
     const userScroll=()=>{stop();put()};
     apply();
     if(restoring&&typeof ResizeObserver!=="undefined"&&host.firstElementChild){
       observer=new ResizeObserver(()=>{if(restoring)apply()});
       observer.observe(host.firstElementChild);
       timer=window.setTimeout(()=>{stop();put()},2400);
     }else if(restoring)stop();
     const onScroll=()=>{if(!restoring)put()};
     host.addEventListener("scroll",onScroll,{passive:true});
     host.addEventListener("touchstart",userScroll,{passive:true});host.addEventListener("wheel",userScroll,{passive:true});
     return()=>{stop();host.removeEventListener("scroll",onScroll);host.removeEventListener("touchstart",userScroll);host.removeEventListener("wheel",userScroll)};
   }
   if(browse){const node=host.querySelector<HTMLElement>(".scroll-library");host.scrollTo({top:loc.pathname==="/library"?(locationsForLibrary(positions.current,routeKey,navType)??node?.offsetTop??host.clientHeight):0,behavior:reduced?"auto":"smooth"})}
   else{const restore=navType==="POP"?positions.current.get(routeKey):0;host.scrollTo({top:restore??0,behavior:"auto"});if(restore)requestAnimationFrame(()=>host.scrollTo({top:restore,behavior:"auto"}))}
   host.addEventListener("scroll",put,{passive:true});return()=>host.removeEventListener("scroll",put);
 },[loc.pathname,loc.search,browse,navType,routeKey,mobile]);
 useEffect(()=>{const handler=(e:KeyboardEvent)=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="k"){if(!mobile){e.preventDefault();input.current?.focus()}}};window.addEventListener("keydown",handler);return()=>window.removeEventListener("keydown",handler)},[mobile]);
 const search=(s:string)=>{setSearchText(s);go("/search?q="+encodeURIComponent(s),{replace:loc.pathname==="/search"})};
 const classes=["shell",fold?"fold":"",mobile?"shell-mobile":"",mobile&&standalone?"mobile-standalone":"",mobileHome?"mobile-home":"",hasTrack?"has-active-track":"",expanded?"mobile-expanded":"",profileScreen?"mobile-profile":"",keyboard?"mobile-keyboard":""].filter(Boolean).join(" ");
 return <div ref={shell} className={classes}>
 {!mobile&&<aside className="shell-sidebar"><Brand/><button className="nav-fold" aria-label="Свернуть меню" onClick={toggle}><PanelLeft size={20}/></button>
 <nav>{([[ "/",House,"Главная" ],["/library",LibraryBig,"Медиатека"],["/premium",Gem,"Premium"]] as const).map(([to,Icon,text])=><NavLink key={to} to={to} end={to==="/"} aria-label={text}><Icon/><span>{text}</span></NavLink>)}{u.rights.admin===true&&<NavLink to="/admin" aria-label="Диагностика"><ShieldCheck/><span>Диагностика</span></NavLink>}</nav>
 <NavLink to="/profile" aria-label="Профиль"><Avatar u={u}/><span>{u.name}<em>{u.rights.premium_active?"Premium":"Free"}</em></span></NavLink></aside>}
 <main className="shell-content">{mobile?<header className="fd-mobile-header">
 {["/","/search","/library"].includes(loc.pathname)?<Brand/>:<button className="fd-mobile-back" aria-label="Назад" onClick={back}><ChevronLeft size={24}/><span>Назад</span></button>}
 {!profileScreen&&<NavLink className="fd-mobile-avatar" to="/profile" aria-label="Профиль"><Avatar u={u}/></NavLink>}
 </header>:<header className="music-header"><div className="search"><Search size={20}/><input ref={input} aria-label="Поиск музыки" placeholder="Поиск музыки" type="search" value={searchText} onFocus={()=>{if(loc.pathname!=="/search")go("/search?q=")}} onChange={e=>search(e.target.value)}/>{searchText&&<button aria-label="Очистить поиск" onClick={()=>search("")}><X size={15}/></button>}<kbd>Ctrl K</kbd></div>
 {import.meta.env.MODE!=="staging"&&<button className="own-music" aria-label="Своя музыка" onClick={()=>setLocal(true)}><Plus size={16}/><span>Своя музыка</span></button>}</header>}<PwaNotice pwa={pwa} playing={playing}/>
 <div className="stage-scroll" ref={scroll}>{browse?(mobile?(loc.pathname==="/"?<WaveHome u={u}/>:<LibraryPage u={u}/>):<><WaveHome u={u}/><LibraryPage u={u} asScroll/></>):<Routes>
 <Route path="/search" element={<SearchPage u={u}/>}/><Route path="/profile" element={legal==="terms"?<LegalPage kind="terms"/>:legal==="privacy"?<LegalPage kind="privacy"/>:<section className="content-page account-page"><Account u={u} pwa={pwa}/></section>}/><Route path="/premium" element={<section className="content-page premium-page"><Benefits active={u.rights.premium_active}/></section>}/><Route path="/admin" element={<Admin u={u}/>}/><Route path="/artist/:id" element={<Detail u={u} kind="artist"/>}/><Route path="/album/:id" element={<Detail u={u} kind="album"/>}/><Route path="/playlist/:id" element={<Detail u={u} kind="playlist"/>}/></Routes>}</div>
 </main><Player u={u}/>{mobile&&!profileScreen&&<MobileTide selected={previousTab.current} destinations={destinations} onPick={pick}/>}
 {import.meta.env.MODE!=="staging"&&local&&<LocalFiles u={u} onClose={()=>setLocal(false)}/>}</div>;
}
function locationsForLibrary(positions:Map<string,number>,key:string,navType:string){return navType==="POP"?positions.get(key):undefined}
