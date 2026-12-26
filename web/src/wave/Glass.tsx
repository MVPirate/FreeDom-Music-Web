import { useEffect, useRef } from 'react'
import { GlassBudget, frameInterval, pixelBudget } from './budget'

export type LiquidGlassMode = 'ambient' | 'reactive' | 'paused' | 'reduced-motion'
export interface LiquidGlassSettings {
  color: string
  monochrome: boolean
  power: number
  speed: number
  bass: number
  smooth: number
}
export const DEFAULT_GLASS_SETTINGS: LiquidGlassSettings = {
  color: '#0866ff', monochrome: false, power: 10, speed: 15, bass: 65, smooth: 75,
}
export interface LiquidGlassProps {
  mode?: LiquidGlassMode
  analyser?: AnalyserNode | null
  settings?: Partial<LiquidGlassSettings>
  className?: string
  variant?: 'full' | 'banner'
}

// Direct port of the approved FreeDom-Music.html, lines 607–636.
// Retain the original field deformation, ridges, light model and film grain.
export const LIQUID_GLASS_FRAGMENT = `
precision highp float;
uniform vec2 res;
uniform vec3 tint;
uniform float time,low,mid,high,hit;
uniform int style;
float soft(float x){return 1./(1.+x*x);}
float ridge(float x){return soft(x*24.)+.35*soft(x*7.);}
void main(){
 vec2 p=(gl_FragCoord.xy-.5*res)/res.y;
 if(style==3) p=vec2((gl_FragCoord.x/res.x-.5)*1.8,p.y*.75);
 p.y-=.03;
 float t=time, r=length(p), glow=0.,light=0.;
 float pulse=hit*.12+low*.1;
 vec2 q=p/(1.+low*.06+hit*.115);
 {
   q=mat2(.8,.6,-.6,.8)*q;
   float x=q.x+.14*sin(q.y*5.+t)+.085*cos(q.x*6.-t*.62);
   float y=q.y+.14*cos(x*6.-t*.7)+.05*sin(q.y*10.+t);
   float z=sin(x*8.+t*.67)+cos(y*6.+t*.47)+.4*sin((x+y)*8.-t)+hit*.54+.16*low;
   float k=sqrt(z*z+.006);
   glow=.38*soft(z*1.6)+.14*(sin(z*3.)+1.);
   light=.50*ridge((k-.35)*.68)+.23*ridge((k-.5)*1.08)+.2*soft((z+.65)*4.);
   light*=.6+.38*sin(6.*x+t);
 }
 float fade=1.-smoothstep(.24,1.12,length(p*vec2(1.,1.62)));
 vec3 c=tint*glow*(.95+.28*low)+mix(tint,vec3(1.),.57)*light*(1.+.23*high);
 c*=1.+.14*hit;c*=style==3?(.8+.2*fade):fade*(1.-smoothstep(.27,.53,abs(p.y))*.88);
 float noise=fract(52.982*fract(dot(gl_FragCoord.xy,vec2(.06711,.005837))));
 gl_FragColor=vec4(vec3(.014)+c+(noise-.5)*.02,1.);
}`
const VERTEX = 'attribute vec2 a;void main(){gl_Position=vec4(a,0.,1.);}'
const bounds=[32,145,400,1600,5000,13500]
const percent=(value:number, fallback:number)=>Number.isFinite(value)?Math.min(100,Math.max(0,value)):fallback
function rgb(s:LiquidGlassSettings){
 const color=s.monochrome?'#ffffff':/^#[\da-f]{6}$/i.test(s.color)?s.color:'#0866ff'
 return [1,3,5].map(i=>parseInt(color.slice(i,i+2),16)/255)
}
function normalized(settings?:Partial<LiquidGlassSettings>):LiquidGlassSettings {
 const s={...DEFAULT_GLASS_SETTINGS,...settings}
 return {...s, power:percent(s.power,10), speed:percent(s.speed,15), bass:percent(s.bass,65), smooth:percent(s.smooth,75)}
}
export function LiquidGlassBackground({mode='ambient',analyser=null,settings,className,variant='full'}:LiquidGlassProps){
 const node=useRef<HTMLCanvasElement>(null)
 const props=useRef({mode,analyser,settings:normalized(settings)})
 props.current={mode,analyser,settings:normalized(settings)}
 useEffect(()=>{
   const banner=variant==='banner';
   const canvas=node.current
   if(!canvas)return
   const gl=canvas.getContext('webgl',{alpha:false,antialias:false,preserveDrawingBuffer:false,powerPreference:'low-power'})
   if(!gl){canvas.dataset.webgl='unavailable';return}
   const shaders:WebGLShader[]=[]
   let program:WebGLProgram|null=null,buffer:WebGLBuffer|null=null
   const compile=(kind:number,source:string)=>{
      const shader=gl.createShader(kind)
      if(!shader)throw Error('WebGL shader allocation failed')
      shaders.push(shader)
      gl.shaderSource(shader,source);gl.compileShader(shader)
      if(!gl.getShaderParameter(shader,gl.COMPILE_STATUS))throw Error(gl.getShaderInfoLog(shader)||'Shader error')
      return shader
   }
   function disposeResources(){
      if(buffer)gl!.deleteBuffer(buffer)
      if(program)gl!.deleteProgram(program)
      for(const shader of shaders)gl!.deleteShader(shader)
      shaders.length=0;buffer=null;program=null
   }
   let locations:Record<string,WebGLUniformLocation|null>={}
   function init(){
     if(!gl)return false
     try{
       program=gl.createProgram()
       if(!program)throw Error('Program allocation failed')
       gl.attachShader(program,compile(gl.VERTEX_SHADER,VERTEX))
       gl.attachShader(program,compile(gl.FRAGMENT_SHADER,LIQUID_GLASS_FRAGMENT))
       gl.linkProgram(program)
       if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw Error(gl.getProgramInfoLog(program)||'Link error')
       gl.useProgram(program)
       buffer=gl.createBuffer()
       if(!buffer)throw Error('Buffer allocation failed')
       gl.bindBuffer(gl.ARRAY_BUFFER,buffer)
       gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),gl.STATIC_DRAW)
       const pos=gl.getAttribLocation(program,'a')
       gl.enableVertexAttribArray(pos);gl.vertexAttribPointer(pos,2,gl.FLOAT,false,0,0)
       locations=Object.fromEntries('res tint time low mid high hit style'.split(' ').map(key=>[key,gl.getUniformLocation(program!,key)]))
       gl.viewport(0,0,canvas!.width,canvas!.height)
       canvas!.dataset.webgl='ready'
       return true
     }catch (error) {
       canvas!.dataset.webgl='unavailable'
       console.warn('Liquid Glass WebGL unavailable', error)
       disposeResources()
       return false
     }
   }
   if(!init())return
   const budget=new GlassBudget();let inView=true,rafStamp=0,rendered=0;
   let active=true, ready=true, suspended=false, raf=0,last=0,t=0,avg=.04,kick=0,prev=0,smoothBass=0,held=0,flow=0
   let freq:Float32Array<ArrayBuffer>|null=null,currentAnalyser:AnalyserNode|null=null
   const levels=[0,0,0,0,0]
   const motion=window.matchMedia('(prefers-reduced-motion: reduce)')
   const frame=(ms:number)=>{
      if(!active||!ready||suspended||document.hidden||!inView)return
      raf=requestAnimationFrame(frame)
      if(rafStamp&&budget.sample(ms-rafStamp)){canvas!.dataset.fps=budget.fps.toFixed(1);canvas!.dataset.qualityTier=String(budget.tier)}
      rafStamp=ms;
      const dt=last?Math.min(.09,(ms-last)/1000):1/60
      const {mode,analyser,settings}=props.current
      const reduced=mode==='reduced-motion'||motion.matches
      // Always paint the first frame after mount/resume; reduced/low tier intervals exceed 1/60.
      if(last&&dt<Math.max(frameInterval(budget.tier,reduced),banner?1/15:0))return
      last=ms
      if(!canvas||!gl)return
      const w=canvas.clientWidth,h=canvas.clientHeight
      if(w<=0||h<=0)return
      if(currentAnalyser!==analyser||freq?.length!==analyser?.frequencyBinCount){
        currentAnalyser=analyser
        freq=analyser?new Float32Array(analyser.frequencyBinCount):null
        avg=.04;prev=held=kick=0
      }
      let on=mode==='reactive'&&!!analyser&&!!freq&&analyser.context.state==='running'
      if(on)try{analyser!.getFloatFrequencyData(freq!)}catch{on=false}
      // Preserve the five frequency bands, original peak envelope and transient detector.
      const bin=analyser?analyser.context.sampleRate/analyser.fftSize:22
      let bass=0, signal=false
      for(let j=0;j<5;j++){
         let peak=-100
         if(on&&freq)for(let k=Math.ceil(bounds[j]/bin);k<bounds[j+1]/bin&&k<freq.length;k++)peak=Math.max(peak,freq[k])
         if(!j&&on&&freq){for(let k=1;k<bounds[1]/bin&&k<freq.length;k++)bass+=10**(freq[k]/10);bass=Math.sqrt(bass)}
         const goal=Math.min(1,Math.max(0,(peak+65+j*3)/56))
         signal ||= peak>-90
         levels[j]+=(goal-levels[j])*(1-Math.exp(-dt*(goal>levels[j]?32:6)))
      }
      if(!Number.isFinite(bass))bass=0
      const smooth=settings.smooth/100,power=settings.power/50
      avg+=(bass-avg)*(1-Math.exp(-dt*2.35))
      const attack=Math.max(0,bass-prev)/(avg+.023),lift=Math.max(0,bass-avg*.87)/(avg+.023)
      prev=bass
      held=Math.max(held*Math.exp(-dt*6),Math.tanh(attack*1.35+lift*.83))
      kick+=(held-kick)*(1-Math.exp(-dt/(held>kick?.018+.048*smooth:.07+.22*smooth)))
      smoothBass+=(levels[0]-smoothBass)*(1-Math.exp(-dt/(.06+.18*smooth)))
      flow+=((on&&signal?.53+levels[2]*power*.44:mode==='paused'?.04:.41)-flow)*(1-Math.exp(-dt*4))
      t+=dt*settings.speed/50*flow*(reduced?(banner?0:.18):1)
      const hit=kick*settings.bass/45*(reduced?.15:1),low=smoothBass*power*(reduced?.2:1)
      const rasterBudget=banner?Math.min(32000,pixelBudget(budget.tier,reduced)):pixelBudget(budget.tier,reduced);
      const scale=Math.min(window.devicePixelRatio||1,Math.sqrt(rasterBudget/(w*h)))
      const width=Math.max(1,Math.round(w*scale)),height=Math.max(1,Math.round(h*scale))
      if(canvas.width!==width||canvas.height!==height){canvas.width=width;canvas.height=height;gl.viewport(0,0,width,height)}
      gl.uniform2f(locations.res,width,height)
      gl.uniform3fv(locations.tint,rgb(settings))
      gl.uniform1i(locations.style,banner?3:2)
      for(const [key,value] of Object.entries({time:t,low,hit,mid:levels[2]*power,high:levels[4]*power}))gl.uniform1f(locations[key],value)
      gl.drawArrays(gl.TRIANGLES,0,3)
      canvas.dataset.signal=on&&signal?'reactive':'ambient';canvas.dataset.pixelBudget=String(rasterBudget);canvas.dataset.frames=String(++rendered)
   }
   const resume=()=>{if(!suspended&&!document.hidden&&ready&&active&&inView){cancelAnimationFrame(raf);last=0;rafStamp=0;budget.reset();raf=requestAnimationFrame(frame)}}
   const visibility=()=>{if(document.hidden){cancelAnimationFrame(raf);last=0;rafStamp=0;budget.reset()}else resume()}
   // bfcache/page lifecycle can suspend without the expected visibility event.
   const pagehide=()=>{suspended=true;cancelAnimationFrame(raf);last=0;rafStamp=0;budget.reset()}
   const pageshow=()=>{suspended=false;resume()}
   const observer=typeof IntersectionObserver!=='undefined'?new IntersectionObserver(entries=>{const visible=entries[0]?.isIntersecting??true;if(visible===inView)return;inView=visible;if(visible)resume();else{cancelAnimationFrame(raf);last=0;rafStamp=0;budget.reset()}},{threshold:0.01}):null;
   observer?.observe(canvas);
   const lost=(event:Event)=>{event.preventDefault();ready=false;cancelAnimationFrame(raf);canvas.dataset.webgl='lost';shaders.length=0;program=null;buffer=null}
   const restored=()=>{ready=init();resume()}
   document.addEventListener('visibilitychange',visibility)
   window.addEventListener('pagehide',pagehide)
   window.addEventListener('pageshow',pageshow)
   canvas.addEventListener('webglcontextlost',lost)
   canvas.addEventListener('webglcontextrestored',restored)
   resume()
   return ()=>{
      active=false;cancelAnimationFrame(raf);observer?.disconnect()
      document.removeEventListener('visibilitychange',visibility)
      window.removeEventListener('pagehide',pagehide)
      window.removeEventListener('pageshow',pageshow)
      canvas.removeEventListener('webglcontextlost',lost)
      canvas.removeEventListener('webglcontextrestored',restored)
      disposeResources()
   }
 },[variant])
 return <canvas ref={node} className={className ? 'liquid-glass '+className:'liquid-glass'} aria-hidden="true"
  style={{position:'absolute',inset:0,width:'100%',height:'100%',display:'block',pointerEvents:'none',maskImage:variant==='banner'?'none':'linear-gradient(transparent, black 14% 75%, transparent)'}}/>
}
export const Glass=LiquidGlassBackground
