import {useEffect,useState} from "react";
import {Smartphone,RotateCcw} from "lucide-react";
import {isPhone,phoneLandscape} from "./phonePortrait";
import "./phonePortrait.css";
export function PhonePortraitGuard(){
 const phone=isPhone(navigator.userAgent);
 const read=()=>phone&&phoneLandscape((window as Window&{orientation?:number}).orientation,screen.orientation?.type,screen.width,screen.height);
 const [landscape,setLandscape]=useState(read);
 useEffect(()=>{
  if(!phone)return;
  const orientation=screen.orientation as (ScreenOrientation&{lock?:(value:string)=>Promise<void>})|undefined;
  const standalone=matchMedia("(display-mode:standalone)").matches||(navigator as Navigator&{standalone?:boolean}).standalone===true;
  const update=()=>setLandscape(read());
  // Native locking is best-effort: WebKit may not expose it or may reject it.
  // Never request fullscreen or keep trying after one user activation.
  const lock=()=>{if(standalone&&orientation?.lock)try{void orientation.lock("portrait-primary").catch(()=>{})}catch{}};
  lock();
  window.addEventListener("pointerdown",lock,{once:true,passive:true});
  window.addEventListener("orientationchange",update);window.addEventListener("resize",update);
  orientation?.addEventListener("change",update);update();
  return()=>{window.removeEventListener("pointerdown",lock);window.removeEventListener("orientationchange",update);window.removeEventListener("resize",update);orientation?.removeEventListener("change",update)};
 },[phone]);
 if(!phone||!landscape)return null;
 return <div className="fd-portrait-guard" role="status" aria-live="polite">
  <div className="fd-portrait-icon" aria-hidden="true"><Smartphone size={58}/><RotateCcw size={27}/></div>
  <h2>Поверните телефон вертикально</h2><p>FreeDom Music работает в портретном режиме.</p>
 </div>;
}
