import { useEffect,useRef,useState } from "react";
import { changedBuild,isStandalone,loadedFrontendAssets,parseReleaseVersion,recordPwaVersion,RELEASE_ASSETS_HEADER } from "./identity";
type InstallPrompt=Event & {prompt:()=>Promise<void>;userChoice:Promise<{outcome:"accepted"|"dismissed"}>};
export type PwaStatus={offline:boolean;serverUnavailable:boolean;updateAvailable:boolean;installed:boolean;installAvailable:boolean;install:()=>Promise<void>;reload:()=>void;retry:()=>void};
const CHECK_INTERVAL=120000, EVENT_GAP=2000, DEADLINE=8000;
export function usePwa():PwaStatus{
 const [offline,setOffline]=useState(!navigator.onLine),[serverUnavailable,setUnavailable]=useState(false),[update,setUpdate]=useState(false),[installed,setInstalled]=useState(isStandalone),[prompt,setPrompt]=useState<InstallPrompt|null>(null);
 const initial=useRef<string|null>(null),failures=useRef(0),recheck=useRef<()=>void>(()=>{});
 useEffect(()=>{
   let active=true,controller:AbortController|null=null,timer:number|undefined,lastCheck=-Infinity,suspended=false;
   const loaded=loadedFrontendAssets();
   const cancel=()=>{controller?.abort();controller=null;window.clearTimeout(timer)};
   const check=async(force=false)=>{
     if(!active||suspended||document.hidden||!navigator.onLine||controller||(!force&&performance.now()-lastCheck<EVENT_GAP))return;
     lastCheck=performance.now();
     const c=new AbortController();controller=c;
     let timedOut=false;
     let localTimer:number|undefined;
     // Race the complete request, including JSON parsing. The abort also closes
     // any unfinished browser fetch; the race guarantees a future check is not blocked.
     const bounded=new Promise<never>((_,reject)=>{
       localTimer=window.setTimeout(()=>{timedOut=true;reject(new Error("version_timeout"));c.abort()},DEADLINE);
     });
     timer=localTimer;
     const failure=()=>{if(active&&controller===c&&++failures.current>=2)setUnavailable(true)};
     try{
       const value=await Promise.race([
         (async()=>{
           const r=await fetch("/api/web/version",{credentials:"same-origin",cache:"no-store",signal:c.signal});
           if(!r.ok)throw Error("version_unavailable");
           return parseReleaseVersion(await r.json(),r.headers.get(RELEASE_ASSETS_HEADER));
         })(),
         bounded
       ]);
       if(!active||controller!==c||c.signal.aborted)return;
       if(!value){failure();return}
       failures.current=0;setUnavailable(false);
       const updateAvailable=changedBuild(loaded,value.serverAssets,initial.current,value.serverBuild);
       if(initial.current===null)initial.current=value.serverBuild;
       recordPwaVersion({...value,updateAvailable});
       setUpdate(updateAvailable);
     }catch{if(timedOut||!c.signal.aborted)failure()}
     finally{window.clearTimeout(localTimer);if(controller===c)controller=null}
   };
   recheck.current=()=>{void check(true)};const online=()=>{setOffline(false);void check(true)};
   const disconnect=()=>{setOffline(true);cancel()};
   const visible=()=>{if(document.hidden){cancel();lastCheck=-Infinity;return}setOffline(!navigator.onLine);void check()};
   const pagehide=()=>{suspended=true;cancel()};
   const pageshow=()=>{suspended=false;setOffline(!navigator.onLine);void check(true)};
   const installEvent=(e:Event)=>{e.preventDefault();setPrompt(e as InstallPrompt)};
   const installedEvent=()=>{setInstalled(true);setPrompt(null)};
   const display=matchMedia("(display-mode: standalone)"),displayChange=()=>setInstalled(isStandalone());
   window.addEventListener("online",online);window.addEventListener("offline",disconnect);window.addEventListener("focus",visible);
   window.addEventListener("pagehide",pagehide);window.addEventListener("pageshow",pageshow);
   document.addEventListener("visibilitychange",visible);
   window.addEventListener("beforeinstallprompt",installEvent);window.addEventListener("appinstalled",installedEvent);
   if(typeof display.addEventListener==="function")display.addEventListener("change",displayChange);else display.addListener?.(displayChange);
   const interval=window.setInterval(()=>void check(),CHECK_INTERVAL);void check();
   return()=>{active=false;recheck.current=()=>{};cancel();window.clearInterval(interval);window.removeEventListener("online",online);window.removeEventListener("offline",disconnect);window.removeEventListener("focus",visible);window.removeEventListener("pagehide",pagehide);window.removeEventListener("pageshow",pageshow);document.removeEventListener("visibilitychange",visible);window.removeEventListener("beforeinstallprompt",installEvent);window.removeEventListener("appinstalled",installedEvent);if(typeof display.removeEventListener==="function")display.removeEventListener("change",displayChange);else display.removeListener?.(displayChange)};
 },[]);
 const install=async()=>{if(!prompt)return;const saved=prompt;setPrompt(null);try{await saved.prompt();const choice=await saved.userChoice;if(choice.outcome==="accepted")setInstalled(true)}catch{/* The browser may dismiss the prompt; manual installation remains possible. */}};
 return {offline,serverUnavailable,updateAvailable:update,installed,installAvailable:!!prompt,install,reload:()=>location.reload(),retry:()=>recheck.current()};
}
export function PwaNotice({pwa,playing}:{pwa:PwaStatus;playing:boolean}){
 if(!pwa.offline&&!pwa.serverUnavailable&&!pwa.updateAvailable)return null;
 return <div className="pwa-notice" role="status">{pwa.offline?<span>Нет интернета. Новые треки и изменения могут быть недоступны; сохранённые в этой сессии записи можно слушать офлайн до истечения разрешения.</span>:pwa.serverUnavailable?<><span>Сервис временно недоступен. Проверяем подключение снова.</span><button type="button" className="music-action" onClick={pwa.retry}>Проверить связь</button></>:null}{pwa.updateAvailable&&<><span>Доступна новая версия FreeDom Music.{playing?" Поставьте музыку на паузу, когда будете готовы обновить приложение.":""}</span><button type="button" className="music-action" disabled={pwa.offline||playing||pwa.serverUnavailable} onClick={()=>{if(!playing&&!pwa.offline&&!pwa.serverUnavailable&&!Array.from(document.querySelectorAll("audio")).some(a=>!a.paused&&!a.ended))pwa.reload()}}>{playing?"После паузы":"Обновить сейчас"}</button></>}</div>
}
export function PwaInstallOption({pwa}:{pwa:PwaStatus}){
 return <section className="profile-section"><h3>Приложение</h3>{pwa.installed?<p>FreeDom Music открыт как приложение.</p>:pwa.installAvailable?<button type="button" className="music-action" onClick={()=>void pwa.install()}>Установить приложение</button>:<p className="subtle">Если браузер поддерживает установку, откройте его меню и выберите «Установить приложение» или «На экран Домой».</p>}<p className="subtle">Переустановка для обновления не нужна: приложение предложит обновить страницу при новой версии. Офлайн в открытой сессии доступен только для отдельно разрешённых записей. Сессия остаётся защищённой сервером.</p></section>
}

