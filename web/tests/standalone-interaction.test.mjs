import test from "node:test";
import assert from "node:assert/strict";
import {viewportWithNativeMinimum,zoomBelowNative,twoTouchDistance,installStandaloneShellLock,isHistoryEdge,STANDALONE_LOCK_CLASS} from "../src/layouts/standaloneInteraction.ts";

test("minimum scale is added without a max or user-scalable=no",()=>{
 const content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content";
 const configured=viewportWithNativeMinimum(content);
 assert.equal(configured,content+", minimum-scale=1");
 assert(!/maximum-scale|user-scalable\s*=\s*no/i.test(configured));
});
test("duplicate or lower minimum-scale directives normalize to exactly one",()=>{
 const value=viewportWithNativeMinimum("width=device-width,minimum-scale=.5, MINIMUM-SCALE = 0.8, initial-scale=1");
 assert.equal(value,"width=device-width, initial-scale=1, minimum-scale=1");
});
test("pinch below native floor cancels but expansion never cancels",()=>{
 assert(zoomBelowNative(1,.8));
 assert(!zoomBelowNative(1,1.3));
 assert(!zoomBelowNative(1.5,.8));
 assert(zoomBelowNative(1.5,.6));
 assert(!zoomBelowNative(.7,1.1)); // allow recovery from already-shrunk viewport
 assert(zoomBelowNative(.7,.95));
 assert(!zoomBelowNative(0,.5));assert(!zoomBelowNative(1,NaN));
 assert.equal(twoTouchDistance({screenX:10,screenY:20},{screenX:13,screenY:24}),5);
});

function fake(){
 const original="width=device-width, initial-scale=1, viewport-fit=cover";
 let metaContent=original;
 const meta={getAttribute:()=>metaContent,setAttribute:(_,v)=>metaContent=v};
 const classList=()=>{const set=new Set();return {contains:v=>set.has(v),add:v=>set.add(v),remove:v=>set.delete(v)}};
 const listeners=new Map();
 const doc={
  defaultView:{visualViewport:{scale:1}},
  documentElement:{classList:classList()},body:{classList:classList()},
  querySelector:()=>meta,
  addEventListener(name,fn,opts){const all=listeners.get(name)||[];all.push({fn,opts});listeners.set(name,all)},
  removeEventListener(name,fn){listeners.set(name,(listeners.get(name)||[]).filter(x=>x.fn!==fn))}
 };
 function emit(name,extra={}){
  const event={cancelable:true,prevented:false,preventDefault(){this.prevented=true},...extra};
  for(const entry of [...(listeners.get(name)||[])])entry.fn(event);
  return event;
 }
 const touch=(x=0,y=0)=>({screenX:x,screenY:y});
 return {doc,meta,original,listeners,emit,touch,host:{ownerDocument:doc}};
}
test("standalone lock restores original meta and outer class on cleanup",()=>{
 const f=fake();const off=installStandaloneShellLock(f.host);
 assert(f.doc.documentElement.classList.contains(STANDALONE_LOCK_CLASS));
 assert(f.doc.body.classList.contains(STANDALONE_LOCK_CLASS));
 assert.equal(f.meta.getAttribute(),f.original+", minimum-scale=1");
 off();
 assert.equal(f.meta.getAttribute(),f.original);
 assert(!f.doc.documentElement.classList.contains(STANDALONE_LOCK_CLASS));
 assert(!f.doc.body.classList.contains(STANDALONE_LOCK_CLASS));
 assert([...f.listeners.values()].every(xs=>xs.length===0));
});
test("one-finger scroll has no non-passive touchmove; guard lives only for two-touch gesture",()=>{
 const f=fake(),off=installStandaloneShellLock(f.host);
 f.emit("touchstart",{touches:[f.touch()]});
 assert.equal(f.listeners.get("touchmove")?.length??0,0);
 f.emit("touchstart",{touches:[f.touch(),f.touch(100)]});
 assert.equal(f.listeners.get("touchmove").length,1);
 assert.equal(f.listeners.get("touchmove")[0].opts.passive,false);
 assert.equal(f.emit("touchmove",{touches:[f.touch(),f.touch(80)]}).prevented,true);
 assert.equal(f.emit("touchmove",{touches:[f.touch(),f.touch(150)]}).prevented,false);
 assert.equal(f.emit("touchmove",{touches:[f.touch(),f.touch(80)],cancelable:false}).prevented,false);
 f.emit("touchend",{touches:[f.touch()]});
 assert.equal(f.listeners.get("touchmove").length,0);
 off();
});
test("WebKit gesture events do not block zoom-in or zoom-out toward 1",()=>{
 const f=fake(),off=installStandaloneShellLock(f.host);
 f.doc.defaultView.visualViewport.scale=1.5;
 f.emit("gesturestart");
 assert.equal(f.emit("gesturechange",{scale:.8}).prevented,false);
 assert.equal(f.emit("gesturechange",{scale:.6}).prevented,true);
 assert.equal(f.emit("gesturechange",{scale:1.5}).prevented,false);
 f.emit("gestureend");
 f.doc.defaultView.visualViewport.scale=.7;
 f.emit("gesturestart");
 assert.equal(f.emit("gesturechange",{scale:1.2}).prevented,false);
 assert.equal(f.emit("gesturechange",{scale:.9}).prevented,true);
 off();
});
test("third finger ends the active pinch guard; OS multi-touch not intercepted",()=>{
 const f=fake(),off=installStandaloneShellLock(f.host);
 f.emit("touchstart",{touches:[f.touch(),f.touch(100)]});
 f.emit("gesturestart");
 f.emit("touchstart",{touches:[f.touch(),f.touch(100),f.touch(200)]});
 assert.equal(f.listeners.get("touchmove").length,0);
 assert.equal(f.emit("gesturechange",{scale:.5}).prevented,false);
 off();
});
test("cleanup does not overwrite unrelated later viewport edits",()=>{
 const f=fake(),off=installStandaloneShellLock(f.host);
 f.meta.setAttribute("content","width=device-width, initial-scale=2");
 off();assert.equal(f.meta.getAttribute(),"width=device-width, initial-scale=2");
});

test("edge history guard only blocks native-scale physical side starts",()=>{
 for(const width of [320,390,430,844]){
  for(const x of [0,5,18,width-18,width-3,width])assert(isHistoryEdge(x,width,1));
  for(const x of [19,width/2,width-19])assert(!isHistoryEdge(x,width,1));
 }
 assert(!isHistoryEdge(0,390,1.3));assert(!isHistoryEdge(NaN,390,1));
});
