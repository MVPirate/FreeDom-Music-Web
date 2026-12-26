import test from 'node:test';
import assert from 'node:assert/strict';
import {coverTint,coverRim,NEUTRAL_COVER_TINT} from '../src/player/coverTint.ts';
import {toggleQueueShuffle} from '../src/player/shuffleQueue.ts';
test('cover tints preserve white, red and blue artwork without global wave hue',()=>{
 assert.equal(coverTint([255,255,255,255]),'#ffffff');
 assert.equal(coverTint([180,20,20,255]),'#b41414');
 assert.equal(coverTint([20,40,180,255]),'#1428b4');
 assert.equal(coverTint([255,0,0,0]),NEUTRAL_COVER_TINT);
 assert.equal(coverRim('#ffffff'),'#c7c7c7');assert.notEqual(coverRim('#b41414'),'#b41414');
});
test('shuffle toggles future queue while current/history identities are preserved',()=>{
 const q=[1,2,3,4,5].map(id=>({id}));
 const on=toggleQueueShuffle(q,2,null,()=>0);
 assert.deepEqual(on.queue.map(t=>t.id),[1,2,4,5,3]);
 assert.deepEqual(on.order,[1,2,3,4,5]);
 const off=toggleQueueShuffle(on.queue,4,on.order);
 assert.deepEqual(off.queue.map(t=>t.id),[1,2,4,3,5]);
 assert.equal(off.order,null);
 const added=toggleQueueShuffle([...on.queue,{id:9}],2,on.order);
 assert.deepEqual(added.queue.map(t=>t.id),[1,2,3,4,5,9]);
});
