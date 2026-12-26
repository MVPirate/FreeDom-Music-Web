import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {setOfflineOwner,clearOffline,saveOffline,cachedOffline,offlineTracks,revalidateOffline,removeOffline} from '../src/pwa/offline.ts';
const blob=new Uint8Array([0,1,2,3]); const sha=createHash('sha256').update(blob).digest('hex');
const track={id:1,title:'Fixture',artist:'Test',duration:1,cover:null,liked:false};
let granted=true,wrong=false;
const grant=()=>({sha256:sha,bytes:4,mime:'audio/wav',filename:'fixture.wav',download_allowed:true,expires_at:Math.floor(Date.now()/1000)+60});
globalThis.fetch=async (url)=>{if(!granted)return new Response('',{status:403});if(url.endsWith('/grant'))return Response.json(grant());return new Response(wrong?new Uint8Array([3,2,1,0]):blob,{headers:{'X-Offline-SHA256':sha,'X-Offline-Expires':String(grant().expires_at),'Content-Type':'audio/wav','Content-Length':'4'}})};
Object.defineProperty(globalThis,'navigator',{value:{onLine:true},configurable:true});
test('deny, digest, isolated owner, removal, revoke and logout',async()=>{
 setOfflineOwner(1);granted=false;await assert.rejects(saveOffline(1,track));assert.equal(cachedOffline(1,1),null);
 granted=true;wrong=true;await assert.rejects(saveOffline(1,track));wrong=false;await saveOffline(1,track);assert.equal(cachedOffline(1,1).blob.size,4);assert.equal(offlineTracks(2).length,0);
 removeOffline(1,1);assert.equal(offlineTracks(1).length,0);await saveOffline(1,track);granted=false;await revalidateOffline(1);assert.equal(offlineTracks(1).length,0);
 granted=true;await saveOffline(1,track);setOfflineOwner(2);assert.equal(offlineTracks(1).length,0);assert.equal(offlineTracks(2).length,0);await assert.rejects(saveOffline(2,{...track,mode:'external'}));
 await saveOffline(2,track);clearOffline();assert.equal(offlineTracks(2).length,0);
});