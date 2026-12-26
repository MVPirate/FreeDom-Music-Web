import test from 'node:test';
import assert from 'node:assert/strict';
import {mergeMetadataTracks} from '../src/search/metadata.ts';
const local=[{id:2,title:'local two'},{id:1,title:'local one'}];
const row=(p,id,extra={})=>({key:p+':'+id,provider:p,source_id:id,title:'same title',artists:['same artist'],duration_ms:24000,explicit:false,recording_id:null,playable:false,availability:'metadata_only',...extra});
const page=(p,items)=>({provider:p,items,status:'ok',next_cursor:null});
const order=x=>x.map(e=>e.kind==='local'?'local:'+e.track.id:e.track.key);
test('Yandex wins deterministic block independent of provider arrival order',()=>{
 const y=page('yandex',[row('yandex','10')]),sc=page('soundcloud',[row('soundcloud','11')]),h=page('hitmo',[row('hitmo','12')]);
 assert.deepEqual(order(mergeMetadataTracks(local,{hitmo:[h],soundcloud:[sc],yandex:[y]})),['yandex:10','local:2','local:1','soundcloud:11','hitmo:12'])
});
test('deduplicate exact source across pages but not different source/version with same title',()=>{
 const y=row('yandex','10'),y2=row('yandex','11');
 assert.deepEqual(order(mergeMetadataTracks([],{yandex:[page('yandex',[y,y2]),page('yandex',[y])],soundcloud:[page('soundcloud',[row('soundcloud','10')])]})),['yandex:10','yandex:11','soundcloud:10'])
});
test('coalesce only exact server approved local map that is already in local results',()=>{
 const a=row('yandex','10',{local_track_id:1}),b=row('yandex','11',{local_track_id:99});
 assert.deepEqual(order(mergeMetadataTracks(local,{yandex:[page('yandex',[a,b])]})),['local:1','yandex:11','local:2'])
});
test('unverified metadata never manufactured local player object',()=>{
 const y=row('yandex','77',{local_track_id:99,playable:false});
 assert.equal(mergeMetadataTracks([],{yandex:[page('yandex',[y])]})[0].kind,'metadata')
});
test('invalid provider key or playable metadata ignored',()=>{
 const y=row('yandex','10',{playable:true}),sc=row('soundcloud','11',{key:'hitmo:11'});
 assert.equal(mergeMetadataTracks([],{yandex:[page('yandex',[y,sc])]}).length,0)
});
test('private verified local model is queued once across sources, without requiring local search page',()=>{
 const linked={id:42,title:'approved',artist:'artist',duration:24,cover:null,liked:true,playable:true};
 const y=row('yandex','10',{local_track_id:42,local_track:linked});
 const s=row('soundcloud','20',{local_track_id:42,local_track:linked});
 const h=row('hitmo','30',{local_track_id:99,local_track:{...linked,id:45}});
 assert.deepEqual(order(mergeMetadataTracks([],{yandex:[page('yandex',[y])],soundcloud:[page('soundcloud',[s])],hitmo:[page('hitmo',[h])]})),['local:42','hitmo:30'])
});

test('linked source provenance is attributed to metadata, not external audio; plain local fallback not marked',()=>{
 const linked={id:42,title:'approved',artist:'artist',playable:true};
 const y=row('yandex','10',{local_track_id:42,local_track:linked});
 const sc=row('soundcloud','20',{local_track_id:42,local_track:linked});
 const e=mergeMetadataTracks([],{soundcloud:[page('soundcloud',[sc])],yandex:[page('yandex',[y])]});
 assert.equal(e.length,1);assert.equal(e[0].matchedSource,'yandex');assert.equal(e[0].track.id,42);
 const fallback=mergeMetadataTracks(local,{yandex:[page('yandex',[row('yandex','11',{local_track_id:1})])]});
 assert.equal(fallback[0].matchedSource,undefined);
});

import {providerPage} from '../src/search/metadata.ts';
test('only exact exported page identities yield provider controls',()=>{
 const page=(p,id)=>providerPage(row(p,id,{source_origin:'authorized_export'}));
 const sc=page('soundcloud','sc:demo_user/test-track');
 const widget=new URL(sc.embed);
 assert.equal(widget.origin,'https://w.soundcloud.com');
 assert.equal(widget.searchParams.get('url'),'https://soundcloud.com/demo_user/test-track');
 assert.equal(widget.searchParams.get('auto_play'),'true');
 assert.equal(page('hitmo','hitmo:321'),null);
 assert.equal(providerPage(row('soundcloud','sc:demo/test',{source_origin:'metadata_api'})).embed.includes('auto_play=true'),true);
 for(const id of ['sc:../a','sc:user/a?x','sc:user/b/c','sc://bad.com','hitmo:1'])assert.equal(page('soundcloud',id),null);
 assert.equal(providerPage(row('soundcloud','sc:demo/test')),null);
 assert.equal(page('hitmo','hitmo:1/../a'),null);
});
