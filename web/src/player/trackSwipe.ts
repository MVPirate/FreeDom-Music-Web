import { useRef, useEffect, useState, type PointerEvent, type MouseEvent } from "react";
export type SwipeDirection = -1 | 1;
export type SwipeTrack={id:number;title:string;artist:string;cover:string|null};
export type TrackSwipePreview={dir:SwipeDirection;from:SwipeTrack;to:SwipeTrack};
type Visual={track:SwipeTrack|null;neighbor:(dir:SwipeDirection)=>SwipeTrack|null;selector?:string};
export function trackSwipeDirection(dx:number,dy:number):SwipeDirection|null{
 if(!Number.isFinite(dx)||!Number.isFinite(dy)||Math.abs(dx)<48||Math.abs(dx)<Math.abs(dy)*1.45)return null;
 return dx<0?1:-1;
}
export function trackDragExceeded(dx:number,dy:number):boolean{
 return Number.isFinite(dx)&&Number.isFinite(dy)&&Math.hypot(dx,dy)>10;
}
type Gesture={id:number;x:number;y:number;cancelled:boolean;dragged:boolean;track:number;timer?:number};
type ActivePreview={host:HTMLElement;data:TrackSwipePreview;width:number};
export function useTrackSwipe(enabled:boolean,trackId:number|undefined,onSwipe:(dir:SwipeDirection)=>void,onLongPress?:()=>void,visual?:Visual){
 const current=useRef<Gesture|null>(null),blockedClick=useRef(0),heldPointer=useRef<number|null>(null),menuTimer=useRef<number|undefined>(undefined),latest=useRef({enabled,trackId,onSwipe,onLongPress,visual});
 latest.current={enabled,trackId,onSwipe,onLongPress,visual};
 const [preview,setPreview]=useState<TrackSwipePreview|null>(null),active=useRef<ActivePreview|null>(null),settleTimer=useRef<number|undefined>(undefined);
 const clear=()=>{if(current.current?.timer!==undefined)window.clearTimeout(current.current.timer);current.current=null};
 const block=()=>{blockedClick.current=performance.now()+700};
 const cancelMenu=()=>{if(menuTimer.current!==undefined){clearTimeout(menuTimer.current);menuTimer.current=undefined}};
 const resetVisual=(notify=true)=>{
  if(settleTimer.current!==undefined){clearTimeout(settleTimer.current);settleTimer.current=undefined}
  if(active.current){active.current.host.style.removeProperty("--fd-swipe-x");delete active.current.host.dataset.trackSwipe;active.current=null}
  if(notify)setPreview(null);
 };
 const dragVisual=(host:HTMLElement,dx:number)=>{
  const v=latest.current.visual,from=v?.track,dir:SwipeDirection=dx<0?1:-1,to=v?.neighbor(dir);
  if(!from||!to||from.id===to.id){if(active.current)resetVisual();return}
  if(!active.current||active.current.data.dir!==dir||active.current.data.from.id!==from.id){
   const target=v?.selector?host.querySelector<HTMLElement>(v.selector):host;
   const width=target?.getBoundingClientRect().width??0;if(width<=0)return;
   if(active.current)resetVisual(false);
   const data={dir,from:{...from},to:{...to}};
   active.current={host,data,width};setPreview(data);
  }
  host.dataset.trackSwipe="drag";
  host.style.setProperty("--fd-swipe-x",Math.max(-active.current.width,Math.min(active.current.width,dx))+"px");
 };
 const settleVisual=(commit:SwipeDirection|null)=>{
  const a=active.current;if(!a)return;
  if(matchMedia("(prefers-reduced-motion: reduce)").matches){resetVisual();return}
  a.host.dataset.trackSwipe="settle";
  // A committed swipe moves the desired card fully into view. The proven
  // transport callback is invoked independently: animation never delays audio.
  a.host.style.setProperty("--fd-swipe-x",(commit===a.data.dir?-commit*a.width:0)+"px");
  if(settleTimer.current!==undefined)clearTimeout(settleTimer.current);
  settleTimer.current=window.setTimeout(()=>resetVisual(),190);
 };
 const openAfterRelease=()=>{const track=latest.current.trackId;cancelMenu();menuTimer.current=window.setTimeout(()=>{menuTimer.current=undefined;if(latest.current.enabled&&latest.current.trackId===track)latest.current.onLongPress?.()},350)};
 useEffect(()=>()=>{clear();cancelMenu();heldPointer.current=null;resetVisual(false)},[]);
 const ignore=(target:EventTarget|null)=>target instanceof Element&&!!target.closest(".fd-transport,.fd-seek,.fd-tools,.fd-mobile-player-menu,.fd-pick,input,textarea,select,a");
 return {preview,bindings:{
  onPointerDownCapture:(e:PointerEvent<HTMLElement>)=>{
   if(current.current&&current.current.id!==e.pointerId){block();clear();settleVisual(null);return}
   if(e.isPrimary&&e.button===0){cancelMenu();blockedClick.current=0;heldPointer.current=null;resetVisual()}
   if(!latest.current.enabled||latest.current.trackId===undefined||!e.isPrimary||e.button!==0||ignore(e.target))return;
   clear();
   const g:Gesture={id:e.pointerId,x:e.clientX,y:e.clientY,cancelled:false,dragged:false,track:latest.current.trackId};
   current.current=g;
   if(latest.current.onLongPress&&e.pointerType!=="mouse")g.timer=window.setTimeout(()=>{
      if(current.current!==g||g.cancelled||g.dragged||g.track!==latest.current.trackId||!latest.current.enabled)return;
      heldPointer.current=g.id;block();clear();
   },520);
  },
  onPointerMoveCapture:(e:PointerEvent<HTMLElement>)=>{
   const g=current.current;if(!g||g.id!==e.pointerId)return;
   const dx=e.clientX-g.x,dy=e.clientY-g.y;
   if(trackDragExceeded(dx,dy)){g.dragged=true;block();if(g.timer!==undefined){clearTimeout(g.timer);g.timer=undefined}}
   if(Math.abs(dy)>18&&Math.abs(dy)>Math.abs(dx)){g.cancelled=true;settleVisual(null)}
   if(!g.cancelled&&Math.abs(dx)>10&&Math.abs(dx)>Math.abs(dy)*1.45){
    if(g.track!==latest.current.trackId){g.cancelled=true;settleVisual(null);return}
    dragVisual(e.currentTarget,dx);
    try{e.currentTarget.setPointerCapture(e.pointerId)}catch{}
   }else if(active.current&&!g.cancelled){active.current.host.style.setProperty("--fd-swipe-x","0px")}
  },
  onPointerUpCapture:(e:PointerEvent<HTMLElement>)=>{
   if(heldPointer.current===e.pointerId){heldPointer.current=null;block();e.preventDefault();e.stopPropagation();openAfterRelease();return}
   const g=current.current;if(!g||g.id!==e.pointerId)return;
   const dx=e.clientX-g.x,dy=e.clientY-g.y;
   if(g.dragged||trackDragExceeded(dx,dy))block();
   clear();if(g.cancelled||g.track!==latest.current.trackId||!latest.current.enabled){settleVisual(null);return}
   const dir=trackSwipeDirection(dx,dy);settleVisual(dir);
   if(dir){block();e.preventDefault();e.stopPropagation();latest.current.onSwipe(dir)}
  },
  onPointerCancelCapture:(e:PointerEvent<HTMLElement>)=>{
   if(heldPointer.current===e.pointerId){heldPointer.current=null;block();openAfterRelease()}
   if(current.current?.id===e.pointerId){if(current.current.dragged)block();clear();settleVisual(null)}
  },
  onClickCapture:(e:MouseEvent<HTMLElement>)=>{
   if(e.detail!==0&&blockedClick.current>performance.now()){blockedClick.current=0;e.preventDefault();e.stopPropagation()}
  },
  onContextMenu:(e:MouseEvent<HTMLElement>)=>{
   if(!latest.current.enabled||latest.current.trackId===undefined||!latest.current.onLongPress||ignore(e.target))return;
   e.preventDefault();e.stopPropagation();block();
   if(heldPointer.current!==null)return;
   if(current.current){heldPointer.current=current.current.id;clear();return}
   clear();latest.current.onLongPress();
  },
 }};
}

