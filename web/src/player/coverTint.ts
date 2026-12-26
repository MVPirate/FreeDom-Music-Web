type RGB=[number,number,number];
export const NEUTRAL_COVER_TINT="#aab4bf";
const hex=(rgb:RGB)=>"#"+rgb.map(v=>Math.round(Math.max(0,Math.min(255,v))).toString(16).padStart(2,"0")).join("");
/** Sample actual artwork, including deliberately monochrome covers. */
export function coverTint(pixels:ArrayLike<number>):string{
 let r=0,g=0,b=0,w=0;
 for(let i=0;i+3<pixels.length;i+=4){
  const [red,green,blue,a]=[pixels[i],pixels[i+1],pixels[i+2],pixels[i+3]];
  if(a<32)continue;
  const max=Math.max(red,green,blue),min=Math.min(red,green,blue);
  const weight=a/255*(.35+.65*max/255+.7*(max-min)/255);
  r+=red*weight;g+=green*weight;b+=blue*weight;w+=weight;
 }
 if(!w)return NEUTRAL_COVER_TINT;
 const rgb:RGB=[r/w,g/w,b/w],peak=Math.max(...rgb);
 // Very dark covers keep their hue, but allow a visible wave ridge.
 return hex(peak<75?rgb.map(v=>v+(75-peak)) as RGB:rgb);
}
export function coverRim(color:string):string{
 if(!/^#[a-f0-9]{6}$/i.test(color))return NEUTRAL_COVER_TINT;
 const rgb=[1,3,5].map(i=>parseInt(color.slice(i,i+2),16)) as RGB;
 const light=(rgb[0]*.2126+rgb[1]*.7152+rgb[2]*.0722)>190;
 return hex(rgb.map(v=>light?v*.78:v+(255-v)*.28) as RGB);
}
