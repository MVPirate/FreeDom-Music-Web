import test from "node:test";
import assert from "node:assert/strict";
import {trackSwipeDirection,trackDragExceeded} from "../src/player/trackSwipe.ts";

test("left horizontal maps to next (+1)",()=>{
 assert.equal(trackSwipeDirection(-48,0),1);
 assert.equal(trackSwipeDirection(-100,35),1);
});
test("right horizontal maps to actual previous (-1)",()=>{
 assert.equal(trackSwipeDirection(48,0),-1);
 assert.equal(trackSwipeDirection(100,-35),-1);
});
test("short, mostly vertical and diagonal swipes do not route",()=>{
 for(const [x,y] of [[47,0],[-47,0],[0,100],[50,60],[-50,-45],[80,56],[NaN,0],[0,Infinity]])assert.equal(trackSwipeDirection(x,y),null);
 assert.equal(trackSwipeDirection(80,50),-1);
});
test("over-10px movement is never a tap, regardless of route direction",()=>{
 assert.equal(trackDragExceeded(10,0),false);
 assert.equal(trackDragExceeded(0,11),true);
 assert.equal(trackDragExceeded(8,8),true);
 assert.equal(trackDragExceeded(-11,0),true);
 assert.equal(trackDragExceeded(3,3),false);
 assert.equal(trackDragExceeded(NaN,100),false);
});
