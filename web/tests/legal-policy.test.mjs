import test from "node:test";
import assert from "node:assert/strict";
import {parseLegal,legalMatches,legalBody} from "../src/auth/legalPolicy.ts";
const disabled={enabled:false,terms_revision:null,privacy_revision:null};
const active={enabled:true,terms_revision:"terms-a",privacy_revision:"privacy-b"};
const published={terms:"terms-a",privacy:"privacy-b"};
test("closed beta disabled mode sends no acceptance, regardless of UI state",()=>{
 assert.deepEqual(legalBody(disabled,null,{terms:null,privacy:null},true,true),{});
});
test("cannot accept draft even if server activation is mistaken",()=>{
 assert(!legalMatches(active,{terms:null,privacy:null}));
 assert.equal(legalBody(active,active,{terms:null,privacy:null},true,true),null);
});
test("both independent choices and exact approved versions required",()=>{
 for(const [a,b] of [[false,false],[false,true],[true,false]])assert.equal(legalBody(active,active,published,a,b),null);
 assert.deepEqual(legalBody(active,active,published,true,true),{terms_accepted:true,privacy_read:true,terms_revision:"terms-a",privacy_revision:"privacy-b"});
});
test("config change resets the pending choices; no stale version acceptance",()=>{
 assert.equal(legalBody(active,{...active,terms_revision:"old"},published,true,true),null);
 assert.equal(legalBody(active,null,published,true,true),null);
 assert.equal(legalBody(active,disabled,published,true,true),null);
});
test("reject malformed status and type coercion",()=>{
 for(const input of [null,{}, {enabled:"true"}, {...active,privacy_revision:""}, {...disabled,terms_revision:"unexpected"}])assert.throws(()=>parseLegal(input));
 assert.deepEqual(parseLegal(active),active);assert.deepEqual(parseLegal(disabled),disabled);
});

