/** Standalone-only outer shell and best-effort minimum native display scale.
 *  WebKit may override viewport limits for accessibility. We do not set a
 *  maximum scale or disable zoom-in, and never intercept a one-finger scroll.
 */
export const STANDALONE_LOCK_CLASS="fd-standalone-shell-lock";

export function viewportWithNativeMinimum(content:string):string{
 const directives=content.split(",").map(token=>token.trim()).filter(Boolean)
  .filter(token=>!/^minimum-scale\s*=/i.test(token));
 return [...directives,"minimum-scale=1"].join(", ");
}

export function zoomBelowNative(startScale:number,relativeScale:number):boolean{
 if(!Number.isFinite(startScale)||startScale<=0||!Number.isFinite(relativeScale)||relativeScale<=0||relativeScale>=1)return false;
 // If WebKit is already reporting a sub-native scale, never block expansion
 // back towards 1. Prevent only additional shrinking.
 return startScale<.995||startScale*relativeScale<.995;
}

type Point={screenX:number;screenY:number};
export function twoTouchDistance(a:Point,b:Point):number{
 return Math.hypot(a.screenX-b.screenX,a.screenY-b.screenY);
}

type GestureScaleEvent=Event&{scale?:number};
type Pinch={distance:number;scale:number};

/** iOS reserves edge starts for browser history even when overscroll is disabled.
 * Keep the intercept limited to the outer 18 CSS pixels and native scale. */
export function isHistoryEdge(x:number,width:number,scale:number):boolean{
 return Number.isFinite(x)&&Number.isFinite(width)&&width>80&&Math.abs(scale-1)<.01&&x>=0&&x<=width&&(x<=18||x>=width-18);
}
export function installStandaloneShellLock(host:HTMLElement,lockHistoryEdges=false):()=>void{
 const doc=host.ownerDocument,win=doc.defaultView;
 if(!win)return ()=>{};
 const html=doc.documentElement,body=doc.body;
 const hadHtml=html.classList.contains(STANDALONE_LOCK_CLASS),hadBody=body.classList.contains(STANDALONE_LOCK_CLASS);
 html.classList.add(STANDALONE_LOCK_CLASS);body.classList.add(STANDALONE_LOCK_CLASS);

 const meta=doc.querySelector<HTMLMetaElement>('meta[name="viewport"]');
 const previous=meta?.getAttribute("content")??null;
 const next=previous!==null?viewportWithNativeMinimum(previous):null;
 if(meta&&next!==null&&next!==previous)meta.setAttribute("content",next);

 const readScale=()=>{
  const scale=win.visualViewport?.scale??1;
  return Number.isFinite(scale)&&scale>0?scale:1;
 };
 let pinch:Pinch|null=null,gestureScale:number|null=null,activeTouches=0,moveAttached=false;
 const capturePassive: AddEventListenerOptions={capture:true,passive:true};
 const captureActive: AddEventListenerOptions={capture:true,passive:false};

 const preventIfNeeded=(event:Event,startScale:number,relativeScale:number)=>{
  if(event.cancelable&&zoomBelowNative(startScale,relativeScale))event.preventDefault();
 };
 const move=(event:TouchEvent)=>{
  // No permanent non-passive touchmove hook: one-finger scroll remains native,
  // and a third finger is never captured (including OS accessibility gestures).
  if(!pinch||event.touches.length!==2){clearPinch();return}
  const distance=twoTouchDistance(event.touches[0],event.touches[1]);
  if(pinch.distance>0)preventIfNeeded(event,pinch.scale,distance/pinch.distance);
 };
 function clearPinch(){
  pinch=null;
  if(moveAttached){doc.removeEventListener("touchmove",move,true);moveAttached=false}
 }
 function start(event:TouchEvent){
  activeTouches=event.touches.length;
  if(activeTouches!==2){clearPinch();return}
  const distance=twoTouchDistance(event.touches[0],event.touches[1]);
  if(distance<=0){clearPinch();return}
  pinch={distance,scale:readScale()};
  if(!moveAttached){doc.addEventListener("touchmove",move,captureActive);moveAttached=true}
 }
 function finish(event:TouchEvent){
  activeTouches=event.touches.length;
  if(activeTouches!==2)clearPinch();
  if(activeTouches<2)gestureScale=null;
 }
 function gestureStart(){gestureScale=pinch?.scale??readScale()}
 function gestureChange(event:Event){
  if(activeTouches===1||activeTouches>2)return;
  const relative=(event as GestureScaleEvent).scale;
  if(typeof relative==="number")preventIfNeeded(event,gestureScale??pinch?.scale??readScale(),relative);
 }
 function gestureEnd(){gestureScale=null}

 function historyEdge(event:TouchEvent){
  if(!event.cancelable||event.touches.length!==1)return;
  // Do not suppress a text editor, range input or accessibility pinch.
  const target=event.target;
  if(target instanceof Element&&target.closest("input,textarea,select,[contenteditable=true]"))return;
  if(isHistoryEdge(event.touches[0].clientX,win!.innerWidth,readScale()))event.preventDefault();
 }
 if(lockHistoryEdges)doc.addEventListener("touchstart",historyEdge,captureActive);
 doc.addEventListener("touchstart",start,capturePassive);
 doc.addEventListener("touchend",finish,capturePassive);
 doc.addEventListener("touchcancel",finish,capturePassive);
 // Apple's WebKit GestureEvent is not in the standard DOM typings.
 doc.addEventListener("gesturestart",gestureStart,capturePassive);
 doc.addEventListener("gesturechange",gestureChange,captureActive);
 doc.addEventListener("gestureend",gestureEnd,capturePassive);
 return ()=>{
  clearPinch();gestureScale=null;activeTouches=0;
  if(lockHistoryEdges)doc.removeEventListener("touchstart",historyEdge,true);
  doc.removeEventListener("touchstart",start,true);
  doc.removeEventListener("touchend",finish,true);
  doc.removeEventListener("touchcancel",finish,true);
  doc.removeEventListener("gesturestart",gestureStart,true);
  doc.removeEventListener("gesturechange",gestureChange,true);
  doc.removeEventListener("gestureend",gestureEnd,true);
  // Restore exactly what the document had; do not undo a later unrelated edit.
  if(meta&&previous!==null&&meta.getAttribute("content")===next&&next!==previous)meta.setAttribute("content",previous);
  if(!hadHtml)html.classList.remove(STANDALONE_LOCK_CLASS);
  if(!hadBody)body.classList.remove(STANDALONE_LOCK_CLASS);
 };
}
