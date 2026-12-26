import test from "node:test";
import assert from "node:assert/strict";
import {shouldDismissPlayer} from "../src/player/fullPlayerDismiss.ts";
test("downward deliberate pull or quick downward flick",()=>{assert(shouldDismissPlayer(3,105,500));assert(shouldDismissPlayer(2,50,50))});
test("ordinary vertical adjustment, upward, diagonal, horizontal, nonfinite are never dismiss",()=>{for(const [x,y,t] of [[4,30,50],[0,-110,200],[100,80,200],[80,0,50],[NaN,100,50],[5,50,300]])assert(!shouldDismissPlayer(x,y,t))});

