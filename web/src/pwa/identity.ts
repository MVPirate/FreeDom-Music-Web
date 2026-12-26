/** Safe, non-personal identity of this loaded PWA document (not just the latest server release). */
const ASSET = /^[A-Za-z0-9_-]{1,72}-[A-Za-z0-9_-]{8,64}\.(?:js|css)$/;
type Platform = "ios"|"android"|"desktop"|"unknown";
type Version = {serverBuild:string|null;serverAssets:string[];mode:"staging"|"preview"|"local"|"external"|null;updateAvailable:boolean};
const emptyVersion:Version={serverBuild:null,serverAssets:[],mode:null,updateAvailable:false};
let latestVersion:Version=emptyVersion;
export const RELEASE_ASSETS_HEADER="X-FreeDom-Frontend";

function checkedAsset(raw:string|null):string|null {
 if(!raw)return null;
 try {
   const url=new URL(raw,location.origin);
   if(url.origin!==location.origin||url.search||url.hash||!url.pathname.startsWith("/assets/"))return null;
   const name=url.pathname.slice("/assets/".length);
   return ASSET.test(name)?name:null;
 } catch{return null}
}
function normalizeAssets(items:string[]):string[]{
 if(items.length>12||items.some(s=>!ASSET.test(s)))return [];
 return [...new Set(items)].sort();
}
export function loadedFrontendAssets():string[]{
 const assets=Array.from(document.querySelectorAll('script[type="module"][src],link[rel="stylesheet"][href]'))
 .map(el=>checkedAsset(el.getAttribute(el.tagName==="SCRIPT"?"src":"href")))
 .filter((name):name is string=>!!name);
 return normalizeAssets(assets);
}
export function isStandalone():boolean {
 try{return window.matchMedia("(display-mode: standalone)").matches||(navigator as Navigator&{standalone?:boolean}).standalone===true}
 catch{return false}
}
function platform():Platform {
 const ua=navigator.userAgent;
 if(/iPhone|iPad|iPod/i.test(ua)||(/Macintosh/i.test(ua)&&navigator.maxTouchPoints>1))return "ios";
 if(/Android/i.test(ua))return "android";
 if(/Windows|Macintosh|Linux|CrOS/i.test(ua))return "desktop";
 return "unknown";
}
function workerIdentity():string {
 try {
   const controller=navigator.serviceWorker?.controller;
   if(!controller)return "none";
   // No worker is shipped by this app. Never disclose an unexpected worker's URL.
   return "unrecognized";
 }catch{return "unavailable"}
}
export function pwaIdentity(){
 const frontendAssets=loadedFrontendAssets();
 return {
   frontendEntry:frontendAssets.find(name=>name.endsWith(".js"))??null,
   frontendAssets,
   serviceWorker:workerIdentity(),installed:isStandalone(),platform:platform()
 };
}
export function parseReleaseVersion(data:unknown,header:string|null):Omit<Version,"updateAvailable">|null{
 if(!data||typeof data!=="object")return null;
 const v=data as Record<string,unknown>;
 if(typeof v.build_sha!=="string"||!(/^[a-f0-9]{40}$/i.test(v.build_sha)||v.build_sha==="local-preview"||v.build_sha==="unknown"))return null;
 if(v.mode!=="staging"&&v.mode!=="preview"&&v.mode!=="local"&&v.mode!=="external")return null;
 const serverAssets=header&&header.length<=1600?normalizeAssets(header.split(",").map(s=>s.trim())):[];
 return {serverBuild:v.build_sha,mode:v.mode,serverAssets};
}
export function changedBuild(loaded:string[],served:string[],initial:string|null,current:string|null):boolean {
 // Loaded source identity wins, including first check after a stale HTML launch.
 if(loaded.length&&served.length)return loaded.join(",")!==served.join(",");
 return initial!==null&&current!==null&&initial!==current;
}
export function recordPwaVersion(version:Version){latestVersion={...version,serverAssets:[...version.serverAssets]}}
export function pwaVersionSnapshot(){
 const identity=pwaIdentity();
 return {...identity,...latestVersion,serverAssets:[...latestVersion.serverAssets]};
}

