import test from "node:test";
import assert from "node:assert/strict";
import {mobileViewportPolicy} from "../src/layouts/mobileViewport.ts";

const initial={width:0,height:0,keyboard:false};
const base={mobile:true,standalone:true,dynamicUnits:true,width:430,layoutHeight:844,visualHeight:844,scale:1,typing:false};
const run=(sample={},memory=initial)=>mobileViewportPolicy({...base,...sample},memory);

test("standalone clamps 55px visual viewport shrink, preventing clipped navigation",()=>{
 const full=run();
 const transient=run({visualHeight:789},full.memory);
 const restored=run({},transient.memory);
 assert.equal(full.pixelHeight,844);
 assert.equal(transient.pixelHeight,789);
 assert.equal(restored.pixelHeight,844);
 assert.equal(transient.keyboard,false);
 assert.equal(transient.memory.height,844);
});
test("standalone both layout and visual heights transiently shrink without focus",()=>{
 const full=run();
 const shrink=run({layoutHeight:789,visualHeight:789},full.memory);
 assert.equal(shrink.pixelHeight,789);assert.equal(shrink.keyboard,false);
});
test("real keyboard layout+visual shrink uses pixel height, survives blur until restore",()=>{
 const full=run();
 const shrink=run({layoutHeight:500,visualHeight:500,typing:true},full.memory);
 assert.equal(shrink.pixelHeight,500);assert.equal(shrink.keyboard,true);
 const blur=run({layoutHeight:500,visualHeight:500},shrink.memory);
 assert.equal(blur.pixelHeight,500);assert.equal(blur.keyboard,true);
 const restore=run({},blur.memory);
 assert.equal(restore.pixelHeight,844);assert.equal(restore.keyboard,false);
});
test("focus with tiny transient resize is not a keyboard",()=>{
 const result=run({typing:true,visualHeight:789},run().memory);
 assert.equal(result.keyboard,false);assert.equal(result.pixelHeight,789);
});
test("orientation changes reset baseline",()=>{
 const landscape=run({width:844,layoutHeight:390,visualHeight:390},run().memory);
 assert.equal(landscape.memory.height,390);assert.equal(landscape.keyboard,false);
 const keyboard=run({width:844,layoutHeight:190,visualHeight:190,typing:true},landscape.memory);
 assert.equal(keyboard.keyboard,true);assert.equal(keyboard.pixelHeight,190);
});
test("pinch zoom not converted into CSS pixel height",()=>{
 const zoom=run({visualHeight:420,scale:2,typing:true},run().memory);
 assert.equal(zoom.keyboard,false);assert.equal(zoom.pixelHeight,null);
});
test("Safari tab uses dynamic CSS units, older browser uses measured fallback",()=>{
 assert.equal(run({standalone:false,visualHeight:789}).pixelHeight,null);
 assert.equal(run({standalone:false,dynamicUnits:false,visualHeight:789}).pixelHeight,789);
});
test("compact desktop/tablet sizing unchanged",()=>{
 const desktop=run({mobile:false,width:820,layoutHeight:1180,visualHeight:1120});
 assert.equal(desktop.keyboard,false);assert.equal(desktop.pixelHeight,1120);
 assert.equal(run({mobile:false,width:1440}).pixelHeight,null);
});

import {dockReservedInset} from "../src/layouts/mobileViewport.ts";
const dock={ios:true,standalone:true,keyboard:false,scale:1,visible:798,layout:852,screenHeight:852,screenWidth:393,width:393,safeTop:59,safeBottom:34,offsetTop:0};
test("already excluded iOS system area consumes bottom inset only once",()=>{assert.equal(dockReservedInset(dock),34);assert.equal(dockReservedInset({...dock,layout:798}),34);assert.equal(dockReservedInset({...dock,visible:832,layout:852}),20)});
test("full-size viewport and browser/keyboard/zoom never subtract safety",()=>{assert.equal(dockReservedInset({...dock,visible:852}),0);assert.equal(dockReservedInset({...dock,standalone:false}),0);assert.equal(dockReservedInset({...dock,keyboard:true}),0);assert.equal(dockReservedInset({...dock,scale:2}),0);assert.equal(dockReservedInset({...dock,ios:false}),0);assert.equal(dockReservedInset({...dock,layout:798,screenWidth:500}),0)});

