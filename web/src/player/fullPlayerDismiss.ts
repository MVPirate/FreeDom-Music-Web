import {useEffect,useRef,type PointerEvent} from "react";
type Drag={id:number;x:number;y:number;started:number;host:HTMLElement;axis:"pending"|"horizontal"|"vertical"};
export function shouldDismissPlayer(dx:number,dy:number,elapsedMs:number){
 return Number.isFinite(dx)&&Number.isFinite(dy)&&dy>Math.abs(dx)*1.35&&(dy>=82||(dy>=45&&elapsedMs>0&&dy/elapsedMs>=.65));
}
export function useFullPlayerDismiss(active:boolean,close:()=>void){
 const current=useRef<Drag|null>(null),lastHost=useRef<HTMLElement|null>(null),timer=useRef<number|undefined>(undefined),latest=useRef({active,close}),closing=useRef(false);
 latest.current={active,close};
 const stopTimer=()=>{if(timer.current!==undefined){clearTimeout(timer.current);timer.current=undefined}};
 const reset=(host:HTMLElement,animate=true)=>{
  stopTimer();
  host.dataset.dismissDrag=animate?"settle":"idle";
  host.style.setProperty("--fd-full-drag-y","0px");
  host.style.setProperty("--fd-full-drag-opacity","1");
  if(animate)timer.current=window.setTimeout(()=>{if(host.isConnected)host.dataset.dismissDrag="idle";timer.current=undefined},200);
 };
 useEffect(()=>{
  if(active&&closing.current){closing.current=false;if(lastHost.current?.isConnected)reset(lastHost.current,false)}
 },[active]);
 useEffect(()=>()=>{stopTimer();current.current=null;lastHost.current=null},[]);
 const skip=(target:EventTarget|null)=>target instanceof Element&&!!target.closest("button,input,textarea,select,a,.fd-lines,.fd-menu,.fd-action-sheet-scrim,.fd-player-sheet-shell,.fd-seek,.fd-transport");
 return {
  onPointerDownCapture:(e:PointerEvent<HTMLElement>)=>{
   if(current.current&&current.current.id!==e.pointerId){reset(current.current.host);current.current=null;return}
   if(!latest.current.active||!e.isPrimary||e.button!==0||skip(e.target))return;
   stopTimer();const host=e.currentTarget;
   lastHost.current=host;closing.current=false;
   current.current={id:e.pointerId,x:e.clientX,y:e.clientY,started:performance.now(),host,axis:"pending"};
  },
  onPointerMoveCapture:(e:PointerEvent<HTMLElement>)=>{
   const g=current.current;if(!g||g.id!==e.pointerId)return;
   const dx=e.clientX-g.x,dy=e.clientY-g.y;
   if(g.axis==="pending"){
    if(Math.abs(dx)>12&&Math.abs(dx)>Math.abs(dy)*1.35)g.axis="horizontal";
    else if(dy>12&&dy>Math.abs(dx)*1.35)g.axis="vertical";
   }
   if(g.axis!=="vertical")return;
   const distance=Math.max(0,Math.min(g.host.clientHeight,dy));
   g.host.dataset.dismissDrag="drag";
   g.host.style.setProperty("--fd-full-drag-y",distance+"px");
   g.host.style.setProperty("--fd-full-drag-opacity",String(Math.max(.45,1-distance/Math.max(1,g.host.clientHeight)*.75)));
  },
  onPointerUpCapture:(e:PointerEvent<HTMLElement>)=>{
   const g=current.current;if(!g||g.id!==e.pointerId)return;
   current.current=null;
   if(g.axis!=="vertical")return;
   const dx=e.clientX-g.x,dy=e.clientY-g.y;
   if(shouldDismissPlayer(dx,dy,performance.now()-g.started)){
    closing.current=true;g.host.dataset.dismissDrag="closing";e.preventDefault();latest.current.close();
   }else reset(g.host);
  },
  onPointerCancelCapture:(e:PointerEvent<HTMLElement>)=>{
   const g=current.current;if(!g||g.id!==e.pointerId)return;current.current=null;
   if(g.axis==="vertical")reset(g.host);
  },
 };
}

