/** Native-scale viewport: fit the visible screen rather than the largest possible iOS viewport. Keyboard detection uses remembered full height; zoom-in is not resized. */
export type ViewportMemory={width:number;height:number;keyboard:boolean};
export type ViewportSample={
 mobile:boolean;standalone:boolean;dynamicUnits:boolean;width:number;layoutHeight:number;
 visualHeight:number|null;scale:number;typing:boolean;
};
export function mobileViewportPolicy(sample:ViewportSample,memory:ViewportMemory){
 const {mobile,standalone,dynamicUnits,width,layoutHeight,visualHeight,scale,typing}=sample;
 if(visualHeight===null||!Number.isFinite(visualHeight)||visualHeight<=0||width>950||Math.abs(scale-1)>=.01){
  return {memory:{...memory,keyboard:false},keyboard:false,pixelHeight:null};
 }
 // Preserve the established tablet/desktop compact layout sizing.
 if(!mobile)return {memory:{...memory,keyboard:false},keyboard:false,pixelHeight:visualHeight};
 const height=Math.max(layoutHeight,visualHeight);
 const reoriented=Math.abs(memory.width-width)>20||!memory.height;
 const prior=reoriented?{width,height,keyboard:false}:memory;
 const gap=Math.max(height,prior.height)-visualHeight;
 const keyboard=(typing||prior.keyboard)&&gap>115;
 const next={width:prior.width,height:!typing&&!keyboard?Math.max(prior.height,height):prior.height,keyboard};
 // At native scale the dock must fit the actual visible rectangle, even when the browser reports a shorter viewport than 100lvh.
 const visible=Math.min(layoutHeight>0?layoutHeight:visualHeight,visualHeight);
 const pixelHeight=standalone?visible:keyboard||!dynamicUnits?visualHeight:null;
 return {memory:next,keyboard,pixelHeight};
}

/** The installed iOS viewport can already exclude a bottom system area.
 * Only subtract a bounded, corroborated part of the safe inset; never grow
 * the shell beyond the viewport that the OS reports as visible. */
export function dockReservedInset(p:{ios:boolean;standalone:boolean;keyboard:boolean;scale:number;visible:number;layout:number;screenHeight:number;screenWidth:number;width:number;safeTop:number;safeBottom:number;offsetTop:number}){
 if(!p.ios||!p.standalone||p.keyboard||Math.abs(p.scale-1)>.01||!Number.isFinite(p.visible)||p.visible<=0||!Number.isFinite(p.safeBottom)||p.safeBottom<=0)return 0;
 const layoutGap=Number.isFinite(p.layout)?Math.max(0,p.layout-p.visible-Math.max(0,p.offsetTop)):0;
 const gap=p.screenHeight-p.visible-Math.max(0,p.offsetTop);
 // Use screen only in the same CSS orientation and when the translucent top
 // status area is reported; reject inconsistent or keyboard-size gaps.
 const screenGap=p.safeTop>=20&&Math.abs(p.screenWidth-p.width)<=3&&Number.isFinite(gap)&&gap>=0&&gap<=110?gap:0;
 const boundedLayout=layoutGap<=110?layoutGap:0;
 return Math.min(p.safeBottom,Math.max(boundedLayout,screenGap));
}

