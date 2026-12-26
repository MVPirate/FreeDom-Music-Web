export function isPhone(userAgent:string){return /iPhone|iPod/i.test(userAgent)||(/Android/i.test(userAgent)&&/Mobile/i.test(userAgent))}
export function phoneLandscape(angle:number|undefined,type:string|undefined,width:number,height:number){
 // Physical orientation, not visualViewport: a portrait keyboard must not trigger the guard.
 if(typeof angle==="number"&&Number.isFinite(angle))return Math.abs(angle)%180===90;
 if(type?.startsWith("landscape"))return true;
 if(type?.startsWith("portrait"))return false;
 return width>height;
}
