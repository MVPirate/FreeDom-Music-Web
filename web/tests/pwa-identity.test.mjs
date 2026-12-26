import test from 'node:test';
import assert from 'node:assert/strict';
import {changedBuild,parseReleaseVersion,pwaIdentity,pwaVersionSnapshot,recordPwaVersion} from '../src/pwa/identity.ts';
const old=['index-ABCDEFG1.css','index-ABCDEFG2.js'];
const current=['index-HIJKLMN1.css','index-HIJKLMN2.js'];
const sha='a'.repeat(40);
const version={build_sha:sha,mode:'staging'};

test('first version response recognizes a stale loaded document',()=>{
 assert.equal(changedBuild(old,current,null,sha),true);
 assert.equal(changedBuild(current,current,null,sha),false);
});
test('CSS-only changes are recognized even with unchanged JS',()=>{
 assert.equal(changedBuild(old,[current[0],old[1]],null,sha),true);
});
test('legacy server without asset header still notices a later release',()=>{
 assert.equal(changedBuild(old,[],null,sha),false);
 assert.equal(changedBuild(old,[],sha,'b'.repeat(40)),true);
});
test('backend-only change with identical entry does not force client reload',()=>{
 assert.equal(changedBuild(old,old,sha,'b'.repeat(40)),false);
});
test('validated header is sorted and deduplicated; release JSON remains backward-compatible',()=>{
 assert.deepEqual(parseReleaseVersion(version,[old[1],old[0],old[1]].join(',')),{serverBuild:sha,mode:'staging',serverAssets:old});
 assert.deepEqual(parseReleaseVersion({build_sha:'local-preview',mode:'local'},null),{serverBuild:'local-preview',mode:'local',serverAssets:[]});
});
test('diagnostic parser excludes URLs, query strings, paths and suspicious release strings',()=>{
 for(const bad of ['https://elsewhere.test/index-ABCDEFG2.js','../../index-ABCDEFG2.js','index-ABCDEFG2.js?credential=x','a'.repeat(1601),'/assets/index-ABCDEFG2.js','index-ABCDEFG2.js\r\nX-Evil: value']){
  assert.deepEqual(parseReleaseVersion(version,bad).serverAssets,[]);
 }
 assert.equal(parseReleaseVersion({build_sha:'secret/abc',mode:'staging'},old.join(',')),null);
 assert.equal(parseReleaseVersion({build_sha:sha,mode:'private-account'},old.join(',')),null);
});
test('document identity returns only static entry names and non-personal platform/worker fields',()=>{
 const orig=new Map(['window','navigator','location','document'].map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]));
 const set=(k,value)=>Object.defineProperty(globalThis,k,{value,configurable:true});
 try {
  set('window',{matchMedia:()=>({matches:true})});
  set('navigator',{userAgent:'Mozilla/5.0 (Macintosh)',maxTouchPoints:5,serviceWorker:{controller:{scriptURL:'https://test.local/private?secret=x'}}});
  set('location',{origin:'https://test.local'});
  const el=(tag,val)=>({tagName:tag,getAttribute:()=>val});
  set('document',{querySelectorAll:()=>[el('SCRIPT','/assets/'+old[1]),el('LINK','/assets/'+old[0]),el('SCRIPT','https://foreign.test/assets/index-AAAAAAAA.js'),el('SCRIPT','/assets/index-BBBBBBBB.js?x=secret'),el('SCRIPT','/private/index-CCCCCCCC.js')]});
  assert.deepEqual(pwaIdentity(),{frontendEntry:old[1],frontendAssets:old,serviceWorker:'unrecognized',installed:true,platform:'ios'});
  recordPwaVersion({...parseReleaseVersion(version,current.join(',')),updateAvailable:true});
  const snap=pwaVersionSnapshot();
  assert.equal(snap.serverBuild,sha);assert.equal(snap.updateAvailable,true);
  snap.serverAssets.pop();assert.deepEqual(pwaVersionSnapshot().serverAssets,current);
  assert.ok(!JSON.stringify(snap).includes('secret'));
 }finally{
  for(const [k,d] of orig){if(d)Object.defineProperty(globalThis,k,d);else delete globalThis[k]}
 }
});

