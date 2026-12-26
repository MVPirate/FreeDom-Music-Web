import test from "node:test";
import assert from "node:assert/strict";
import {waveHomeView} from "../src/wave/homeView.ts";
test("ordinary tracks never replace My Wave or drive its visualizer",()=>{
 for(const ctx of ["library","favorites","album","artist","search","queue","playlist","unknown"])for(const paused of [true,false])assert.deepEqual(waveHomeView(ctx,{id:5},paused),{inWave:false,mode:"ambient"});
});
test("wave starts, pauses, and clears only for its own actual track",()=>{
 assert.deepEqual(waveHomeView("wave",null,false),{inWave:false,mode:"ambient"});
 assert.deepEqual(waveHomeView("wave",{id:1},false),{inWave:true,mode:"reactive"});
 assert.deepEqual(waveHomeView("wave",{id:1},true),{inWave:true,mode:"paused"});
});

