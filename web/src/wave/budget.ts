/** Adaptive raster budget driven by actual animation-frame timing, independent of audio. */
export const GLASS_TIERS=[1000000,600000,320000] as const;
export type GlassTier=0|1|2;
export function pixelBudget(tier:GlassTier,reduced:boolean){return reduced?Math.min(GLASS_TIERS[tier],320000):GLASS_TIERS[tier]}
export function frameInterval(tier:GlassTier,reduced:boolean){return reduced?1/15:tier===2?1/30:0.006}
export class GlassBudget {
 tier:GlassTier=0;
 private elapsed=0;
 private count=0;
 private slow=0;
 private fast=0;
 fps=0;
 private readonly sampleCount:number; constructor(sampleCount=60){this.sampleCount=sampleCount}
 reset(){this.elapsed=0;this.count=0;this.slow=0;this.fast=0}
 sample(ms:number):boolean {
   if(!Number.isFinite(ms)||ms<=0)return false;
   this.elapsed+=Math.min(120,ms);this.count++;
   if(this.count<this.sampleCount)return false;
   const avg=this.elapsed/this.count;this.fps=1000/avg;
   this.count=0;this.elapsed=0;
   // Downshift more quickly than upshift, reducing oscillation.
   if(avg>25){this.slow++;this.fast=0;if(this.slow>=2&&this.tier<2){this.tier=(this.tier+1) as GlassTier;this.slow=0}}
   else if(avg<18){this.fast++;this.slow=0;if(this.fast>=4&&this.tier>0){this.tier=(this.tier-1) as GlassTier;this.fast=0}}
   else{this.fast=0;this.slow=0}
   return true
 }
}
