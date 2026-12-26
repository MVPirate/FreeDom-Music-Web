import test from 'node:test';
import assert from 'node:assert/strict';
import {isPhone,phoneLandscape} from '../src/layouts/phonePortrait.ts';
test('portrait policy applies to phones, not desktop or tablets',()=>{
 assert(isPhone('iPhone'));assert(isPhone('Android Mobile'));assert(!isPhone('Android Tablet'));assert(!isPhone('iPad'));assert(!isPhone('Macintosh'));
});
test('orientation uses physical angle/type, not keyboard-shrunken viewport',()=>{
 assert(!phoneLandscape(0,'portrait-primary',844,390));
 assert(phoneLandscape(90,'portrait-primary',390,844));
 assert(phoneLandscape(-90,undefined,390,844));
 assert(!phoneLandscape(undefined,'portrait-primary',844,390));
 assert(phoneLandscape(undefined,'landscape-primary',390,844));
 assert(phoneLandscape(undefined,undefined,844,390));
});
