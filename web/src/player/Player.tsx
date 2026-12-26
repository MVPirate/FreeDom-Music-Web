import { useEffect, useRef, useState, type CSSProperties } from "react";
import { create } from "zustand";
import { useNavigate } from "react-router-dom";
import { Play, Pause, SkipBack, SkipForward, History, SlidersHorizontal, Music2, X, FolderOpen, Heart, ThumbsDown, Repeat, Repeat1, MoreHorizontal, Mic2, Volume2, Maximize2, ListMusic, Shuffle, ArrowUp, ArrowDown, Trash2 } from "lucide-react";
import { api } from "../api/client";
import {cachedOffline,subscribeOffline} from "../pwa/offline";
import {OfflineTrackControls} from "../pwa/OfflineControls";
import { LiquidGlassBackground } from "../wave/Glass";
import { useVisual } from "../stores/visual";
import {coverTint,coverRim,NEUTRAL_COVER_TINT} from "./coverTint";
import {toggleQueueShuffle} from "./shuffleQueue";
import type { Eq, User } from "../types/models";
import "./player.css";
import { PlayerActionSheet, useMobilePlayerActionSheets } from "./PlayerActionSheet";
import {useTrackSwipe,type SwipeDirection} from "./trackSwipe";
import {useFullPlayerDismiss} from "./fullPlayerDismiss";
import { PlaybackDiagnostics, PlaybackJournal, makePlaybackReport, bufferAhead, displayMode, networkType, finite, type AudioSnapshot, type DiagnosticEvent, type PlaybackPhase } from "./PlaybackDiagnostics";

export type MusicTrack = {id:number;title:string;artist:string;duration:number|null;cover:string|null;liked:boolean;mode?:"preview"|"local"|"external"};
type Line={time:number;text:string};
type Prepared={track:MusicTrack;url:string;mime:string;expires:number|null;mode?:string};
type ExternalResponse={status:string;url?:string;format?:string;generation?:string;duration?:number};
class ExternalPlaybackError extends Error {}
export type Context="wave"|"album"|"playlist"|"search"|"library"|"local"|"favorites"|"artist"|"queue"|"unknown";
export type WaveOptions={mode:"v1"|"v2";session?:string;mood?:"calm"|"balanced"|"energetic";energy?:number;novelty?:number;diversity?:number};
type Reaction="like"|"dislike"|"neutral";
type RepeatMode="off"|"track"|"queue";
type Timing={id:number;started:number;prepareStart?:number;prepareEnd?:number;cacheHit?:boolean;srcSet?:number;loadedMetadata?:number;canPlay?:number;playing?:number;timeAdvanced?:number;nonzeroAudio?:number;ttfbMs?:number;sourceMode?:string;playRequested?:number;errorType?:string;stalls?:number;aborted?:boolean;nativeFallback?:boolean};
type HistoryRow={play_id:string;track_id:number;track:MusicTrack;started_at:number;position:number;duration:number;completed:boolean;skipped:boolean;context:Context;group:"today"|"yesterday"|"earlier"};
type State={track:MusicTrack|null;queue:MusicTrack[];paused:boolean;position:number;duration:number;analyser:AnalyserNode|null;expanded:boolean;repeat:boolean;repeatMode:RepeatMode;shuffleOrder:number[]|null;volume:number;context:Context;waveOptions:WaveOptions;error:string;busy:boolean;lyrics:Line[];recent:MusicTrack[];disliked:number[];reactions:Record<number,Reaction>;diagnostics:Timing|null;openDiagnostics:()=>void;recoverSound:()=>void;playTrack:(t:MusicTrack,q?:MusicTrack[],context?:Context)=>void;continueTrack:(t:MusicTrack,position:number,context:Context,q?:MusicTrack[])=>void;setWaveOptions:(options:WaveOptions)=>void;pause:()=>void;toggle:()=>void;seek:(n:number)=>void;next:()=>void;prev:()=>void;openFull:()=>void;openLocal:()=>void;closeFull:()=>void;like:()=>void;dislike:()=>void;enqueue:(t:MusicTrack)=>void;playNext:(t:MusicTrack)=>void;remove:(id:number)=>void;reorder:(from:number,to:number)=>void;clearQueue:()=>void;shuffle:()=>void};
const noop=()=>{};
export const usePlayer=create<State>((set)=>({track:null,queue:[],paused:true,position:0,duration:0,analyser:null,expanded:false,repeat:false,repeatMode:"off",shuffleOrder:null,volume:1,context:"unknown",waveOptions:{mode:"v1"},error:"",busy:false,lyrics:[],recent:[],disliked:[],reactions:{},diagnostics:null,openDiagnostics:noop,recoverSound:noop,enqueue:noop,playNext:noop,remove:noop,reorder:noop,clearQueue:noop,shuffle:noop,playTrack:noop,continueTrack:noop,setWaveOptions:noop,pause:noop,toggle:noop,seek:noop,next:noop,prev:noop,like:noop,dislike:noop,openLocal:noop,openFull:()=>set({expanded:true}),closeFull:()=>set({expanded:false})}));
const bands=[60,250,1000,4000,12000];
const fmt=(n:number)=>Number.isFinite(n)? Math.floor(n/60)+":"+String(Math.floor(n%60)).padStart(2,"0"):"0:00";
function safe(url:string){const u=new URL(url,location.href);if(u.origin!==location.origin)throw new Error("external stream");return u.href}
type Graph={ctx:AudioContext;filters:BiquadFilterNode[];analyser:AnalyserNode;source:MediaElementAudioSourceNode};
function makeGraph(a:HTMLAudioElement,ctx:AudioContext):Graph {
 const analyser=ctx.createAnalyser();
 analyser.fftSize=2048;analyser.smoothingTimeConstant=.82;
 const filters=bands.map((frequency)=>{const f=ctx.createBiquadFilter();f.type="peaking";f.frequency.value=frequency;f.Q.value=1;return f});
 const source=ctx.createMediaElementSource(a);let last:AudioNode=source;
 for(const f of filters)last=last.connect(f);
 last.connect(analyser).connect(ctx.destination);
 return {ctx,filters,analyser,source};
}
function TrackWaveTeaser({track,active}:{track:MusicTrack;active:boolean}){
 const settings=useVisual(s=>s.settings);
 const [sample,setSample]=useState<{src:string;color:string}|null>(null);
 const src=track.cover;
 useEffect(()=>{
  if(!src||!active)return;
  let live=true;const image=new Image();
  image.onload=()=>{try{
   const canvas=document.createElement("canvas");canvas.width=canvas.height=24;
   const ctx=canvas.getContext("2d",{willReadFrequently:true});if(!ctx)return;
   ctx.drawImage(image,0,0,24,24);
   const color=coverTint(ctx.getImageData(0,0,24,24).data);
   if(live)setSample({src,color});
  }catch{}};
  // Match the already displayed, same-origin cover; never send credentials to a new host.
  try{const u=new URL(src,location.href);if(u.origin!==location.origin)return;image.src=u.href}catch{}
  return()=>{live=false;image.onload=null};
 },[src,active]);
 const tint=sample?.src===src?sample.color:NEUTRAL_COVER_TINT;
 return <button type="button" className="fd-track-wave" style={{"--fd-track-wave-color":tint,"--fd-track-wave-rim":coverRim(tint)} as CSSProperties} disabled aria-label="Моя волна по треку: временно недоступна">{active&&<LiquidGlassBackground variant="banner" mode="ambient" settings={{...settings,color:tint,monochrome:false}} className="fd-track-wave-art"/>}<b>Моя волна по треку</b><span className="fd-track-wave-title">▶ {track.title}</span><small>Временно недоступна</small></button>
}
export function Player({u}:{u:User}){
 const nav=useNavigate(), s=usePlayer(), audio=useRef<HTMLAudioElement>(null), graph=useRef<Graph|null>(null), mounted=useRef(false);
 const user=useRef(u);user.current=u;
 const fileInput=useRef<HTMLInputElement>(null);
 const ios=useRef(/iPad|iPhone|iPod/i.test(navigator.userAgent)||(navigator.platform==="MacIntel"&&navigator.maxTouchPoints>1)).current;
 const [iosEQ,setIosEQ]=useState(false),iosEQWanted=useRef(false);
 // Closed beta owner's reversible experiment. Ordinary accounts retain the
 // native iOS audio policy. A failure/store override survives relaunch.
 const iosBassAllowed=ios&&u.rights.admin===true;
 const iosBassKey="fd-ios-bass-v1:"+u.id;
 const [iosBass,setIosBass]=useState(()=>{if(!iosBassAllowed)return false;try{const saved=localStorage.getItem(iosBassKey);return saved===null?import.meta.env.MODE==="staging":saved==="on"}catch{return import.meta.env.MODE==="staging"}});
 const iosBassWanted=useRef(iosBass);
 function setBassWanted(enabled:boolean){iosBassWanted.current=enabled;setIosBass(enabled);try{localStorage.setItem(iosBassKey,enabled?"on":"off")}catch{}}
 function iosGraphWanted(){return (iosBassAllowed&&iosBassWanted.current)||(accessRef.current&&iosEQWanted.current)}

 const generation=useRef(0), objectURL=useRef(""), expires=useRef<number|null>(null), refreshCount=useRef(0);
 const [audioKey,setAudioKey]=useState(0);const lyricController=useRef<AbortController|null>(null),volumeRAF=useRef(0),connectEnabled=useRef(false),connectBusy=useRef(false),connectSeq=useRef(0),connectLast=useRef(0),connectSignature=useRef(""),diagnosticGeneration=useRef(-1);const nativeOnly=useRef(false),graphPending=useRef<Promise<void>|null>(null),graphContext=useRef<AudioContext|null>(null),desiredPlaying=useRef(false),reconnect=useRef(false),resumeTarget=useRef<number|null>(null),nativeRestore=useRef<{generation:number;source:string;position:number;playing?:boolean}|null>(null),waveController=useRef<AbortController|null>(null);
 const [eq,setEq]=useState<Eq>();const [open,show]=useState(false);const [eqMessage,setEqMessage]=useState("");const [name,rename]=useState("");const [expired,expire]=useState(false);
 const [history,showHistory]=useState(false),[queueOpen,setQueueOpen]=useState(false),[historyRows,setHistoryRows]=useState<HistoryRow[]>([]),[historyTotal,setHistoryTotal]=useState(0),[historyPrivacy,setHistoryPrivacy]=useState(true),[historyError,setHistoryError]=useState(""),[menu,setMenu]=useState(false),[textMode,showText]=useState(true);
 const expiryAt=useRef<number|null>(null);const access=u.rights.available.equalizer&&!expired;const eqRef=useRef(eq);eqRef.current=eq;const accessRef=useRef(access);accessRef.current=access;
 const update=usePlayer.setState;
 const cache=useRef(new Map<number,{value:Prepared;at:number}>()),pending=useRef(new Map<number,{promise:Promise<Prepared>;controller:AbortController}>());
 const mediaPositionAt=useRef(-Infinity);
 const journal=useRef<PlaybackJournal|null>(null);if(!journal.current)journal.current=new PlaybackJournal();
 const phase=useRef<PlaybackPhase>("idle"),lastError=useRef<string|null>(null),transitions=useRef(0),recoveryAttempts=useRef(0),lastStart=useRef<number|null>(null),sourceGeneration=useRef(-1),sourceArmed=useRef(false),sourceStarted=useRef(false),systemInterrupted=useRef(false),endedGeneration=useRef(-1),playEpoch=useRef(0),unsafeGraphElement=useRef<HTMLAudioElement|null>(null),stallTimer=useRef(0),lastSample=useRef(-Infinity),nearWarmGeneration=useRef(-1),nearWarmAt=useRef(-Infinity),lastProgress=useRef(0),lastProgressAt=useRef(performance.now());
 const [diagnosticsOpen,setDiagnosticsOpen]=useState(false);
 const [mobileMenu,setMobileMenu]=useState(false);
 // Presence belongs only to the visual overlay. The single audio element never remounts.
 const [fullPresent,setFullPresent]=useState(s.expanded);
 useEffect(()=>{
  if(s.expanded){setFullPresent(true);return}
  setMenu(false);
  if(matchMedia("(prefers-reduced-motion: reduce)").matches){setFullPresent(false);return}
  const timer=window.setTimeout(()=>setFullPresent(false),260);return()=>window.clearTimeout(timer);
 },[s.expanded]);
 const mobileActionSheets=useMobilePlayerActionSheets();
 const fullDismiss=useFullPlayerDismiss(mobileActionSheets&&s.expanded,s.closeFull);
 const expectedSource=useRef('');const externalGeneration=useRef(new Map<number,string>()),externalWarm=useRef(new Map<number,{controller:AbortController;at:number}>());const warmGeneration=useRef(0),wavePending=useRef(false),restored=useRef(false),timingRAF=useRef(0),activePlay=useRef<{id:string;track:number;context:Context;started:boolean;progress:number}|null>(null);
 const channel=useRef<BroadcastChannel|null>(null),reactionBusy=useRef(new Set<number>()),reactionPending=useRef(new Map<number,Reaction>()),historyBuffer=useRef<{event_id:string;play_id:string;track_id:number;event:"playing"|"progress"|"ended"|"skipped";position:number;context:Context}[]>([]),historyDraining=useRef(false),historyEnabled=useRef(false),manualLyricsUntil=useRef(0);
 const key="fd-player-v3:"+u.id;const dirty=useRef(false),lastPersistAt=useRef(-Infinity),reactionRevision=useRef(0),reactionRead=useRef(0),historyOpen=useRef(false);historyOpen.current=history;
 function snapshot():AudioSnapshot{
  const a=audio.current,g=graph.current,contextState=g?.ctx.state||graphContext.current?.state||null;
  let seekableEnd:number|null=null;try{if(a&&a.seekable.length)seekableEnd=finite(a.seekable.end(a.seekable.length-1))}catch{}
  return {operation:generation.current,phase:phase.current,engine:g?"web-audio":"native",contextState,eq:!!g&&!!eqRef.current?.enabled&&accessRef.current&&(!ios||iosEQWanted.current),desiredPlaying:desiredPlaying.current,readyState:a?.readyState??null,networkState:a?.networkState??null,paused:a?.paused??null,ended:a?.ended??null,muted:a?.muted??null,defaultMuted:a?.defaultMuted??null,volume:finite(a?.volume),playbackRate:finite(a?.playbackRate),position:finite(a?.currentTime),duration:finite(a?.duration),bufferedAhead:bufferAhead(a),seekableEnd,sourceMatches:!!a&&isCurrent(a),audioElements:document.querySelectorAll("audio").length,mediaError:a?.error?.code??null,visibility:document.hidden?"hidden":"visible",online:navigator.onLine,networkType:networkType(),mode:displayMode(),platform:ios?"ios":/Android/i.test(navigator.userAgent)?"android":"desktop",transitions:transitions.current,recoveryAttempts:recoveryAttempts.current,lastStartMs:lastStart.current,lastError:lastError.current};
 }
 function log(event:DiagnosticEvent,detail?:unknown,full=false){if(user.current.rights.admin===true)journal.current?.record(event,snapshot(),detail,full)}
 function setPhase(value:PlaybackPhase){phase.current=value}
 function isCurrent(a:HTMLAudioElement,allowPending=false){return a===audio.current&&sourceGeneration.current===generation.current&&!!expectedSource.current&&(a.currentSrc===expectedSource.current||(allowPending&&a.src===expectedSource.current))}
 function syncMetadata(a:HTMLAudioElement){
  if(!isCurrent(a)||a.readyState<1)return;
  sourceArmed.current=true;
  const duration=Number.isFinite(a.duration)&&a.duration>0?a.duration:usePlayer.getState().track?.duration||0;
  const target=resumeTarget.current;
  if(target!==null&&duration>0)try{a.currentTime=Math.max(0,Math.min(duration,target));resumeTarget.current=null}catch{/* keep target until another readiness event */}
  const v=usePlayer.getState();if(v.duration!==duration||target!==null)update({duration,position:a.currentTime})
 }
 function clearStall(){if(stallTimer.current)clearTimeout(stallTimer.current);stallTimer.current=0}
 function attachSource(a:HTMLAudioElement,source:string,gen:number){expectedSource.current=source;sourceGeneration.current=gen;sourceArmed.current=false;sourceStarted.current=false;systemInterrupted.current=false;endedGeneration.current=-1;lastProgress.current=0;lastProgressAt.current=performance.now();setPhase("loading");const same=a.getAttribute("src")===source;try{if(same)a.load();else a.src=source}catch(e){expectedSource.current="";sourceGeneration.current=-1;throw e}log("source",undefined,true)}
 function openDiagnostics(){if(user.current.rights.admin===true){setMenu(false);setMobileMenu(false);setDiagnosticsOpen(true)}}
 function recordLoss(){log("sound_loss",undefined,true)}
 function quickRecover(){if(user.current.rights.admin!==true)return;recordLoss();if(journal.current)journal.current.captured=makePlaybackReport(journal.current,snapshot(),true);setMenu(false);setMobileMenu(false);recover(true)}
 function autoCanContinue(){const v=usePlayer.getState(),i=v.queue.findIndex(t=>t.id===v.track?.id);return !!v.track&&(v.repeatMode==="track"||i>=0&&i+1<v.queue.length||v.context==="wave"||v.repeatMode==="queue"&&v.queue.length>0)}
 function interrupted(a:HTMLAudioElement){
  if(!isCurrent(a)||!a.paused||a.ended)return;
  desiredPlaying.current=false;systemInterrupted.current=true;reconnect.current=false;playEpoch.current++;clearStall();lastError.current="system_pause";setPhase("interrupted");log("pause","system_pause",true);
  update({paused:true,busy:false,error:"Воспроизведение прервано. Нажмите, чтобы продолжить"});const m=navigator.mediaSession;if(m)try{m.playbackState="paused"}catch{}
 }

 function options(value:WaveOptions):WaveOptions{const mode=value?.mode==="v2"?"v2":"v1";if(mode==="v1")return {mode};const n=(x:unknown)=>typeof x==="number"&&Number.isFinite(x)?Math.max(-1,Math.min(1,x)):undefined;const session=typeof value.session==="string"&&/^[A-Za-z0-9_.:-]{1,64}$/.test(value.session)?value.session:crypto.randomUUID();return {mode,session,mood:value.mood&&["calm","balanced","energetic"].includes(value.mood)?value.mood:"balanced",energy:n(value.energy),novelty:n(value.novelty),diversity:n(value.diversity)}}
 function setWaveOptions(value:WaveOptions){dirty.current=true;update({waveOptions:options(value)});persist()}
 async function checkConnect(){try{const r=await api<{enabled:boolean}>("connect");if(mounted.current){connectEnabled.current=r.enabled===true;if(!connectEnabled.current)connectSignature.current=""}}catch{connectEnabled.current=false}}
 async function publishConnect(force=false){const v=usePlayer.getState(),t=v.track;if(!mounted.current||!connectEnabled.current||connectBusy.current||!navigator.onLine||!t||t.id<=0||t.id>=1000000000||v.context==="local")return;const position=Number.isFinite(v.position)?Math.max(0,Math.min(v.position,86400)):0;const key=t.id+":"+Math.floor(position)+":"+v.context+":"+v.paused;if(!force&&Date.now()-connectLast.current<5000)return;if(key===connectSignature.current)return;connectBusy.current=true;connectLast.current=Date.now();const seq=Math.max(Date.now(),connectSeq.current+1);connectSeq.current=seq;try{const r=await api<{accepted:boolean;seq:number}>("connect/state",user.current.csrf,{track_id:t.id,position,context:v.context,playing:!v.paused&&!v.busy,seq},"POST");if(Number.isFinite(r.seq))connectSeq.current=Math.max(connectSeq.current,r.seq);if(r.accepted)connectSignature.current=key}catch{}finally{connectBusy.current=false}}
 function publishDiagnostic(error?:"prepare"|"stream"|"decode"|"network"|"unknown"){const t=usePlayer.getState().diagnostics,g=generation.current;if(!t||diagnosticGeneration.current===g||!mounted.current)return;const ms=(a?:number,b?:number)=>a!==undefined&&b!==undefined?Math.min(120000,Math.max(0,a-b)):undefined;const prepare_ms=ms(t.prepareEnd,t.prepareStart),playing_ms=ms(t.playing,t.started);if(prepare_ms===undefined&&playing_ms===undefined&&!error)return;diagnosticGeneration.current=g;void api("diagnostics/playback",user.current.csrf,{prepare_ms,playing_ms,error},"POST").catch(()=>{})}
 function timing(delta:Partial<Timing>){const cur=usePlayer.getState().diagnostics;if(cur)update({diagnostics:{...cur,...delta}})}
 function emitEvent(scopes:("library"|"history"|"account")[]=["library"]){const detail={uid:user.current.id,source:"player",scopes};window.dispatchEvent(new CustomEvent("fd-library-changed",{detail}));channel.current?.postMessage(detail)}
 function reactionsApply(reactions:Record<number,Reaction>){const v=usePlayer.getState(),apply=(t:MusicTrack)=>({...t,liked:reactions[t.id]==="like"});update({reactions,disliked:Object.entries(reactions).filter(([,r])=>r==="dislike").map(([id])=>Number(id)),track:v.track?apply(v.track):null,queue:v.queue.map(apply)})}
 async function loadReactions(){const n=++reactionRead.current,revision=reactionRevision.current;try{const r=await api<{reactions:Record<number,Reaction>}>("data/reactions");if(mounted.current&&n===reactionRead.current&&revision===reactionRevision.current){const next:Record<number,Reaction>={...r.reactions,...Object.fromEntries(reactionPending.current)},prev=usePlayer.getState().reactions;if(Object.keys(next).length!==Object.keys(prev).length||Object.keys(next).some(k=>next[Number(k)]!==prev[Number(k)]))reactionsApply(next)}}catch{}}
 async function loadHistory(offset=0){try{const r=await api<{items:HistoryRow[];total:number}>("data/history?offset="+offset+"&limit=50");if(!mounted.current)return;setHistoryRows(old=>offset?[...old,...r.items]:r.items);setHistoryTotal(r.total);const p=await api<{enabled:boolean}>("data/history/privacy");if(mounted.current){setHistoryPrivacy(p.enabled);historyEnabled.current=p.enabled;if(!p.enabled)historyBuffer.current=[]}setHistoryError("")}catch{setHistoryError("Не удалось загрузить историю")}}
 async function drainHistory(){if(historyDraining.current||!historyEnabled.current||!navigator.onLine)return;historyDraining.current=true;try{while(historyBuffer.current.length){const event=historyBuffer.current[0];try{await api("data/history",user.current.csrf,event,"POST");if(historyBuffer.current[0]===event)historyBuffer.current.shift();if(event.event!=="progress"&&mounted.current)emitEvent(["history"])}catch(error){const status=Number(error instanceof Error?error.message:"");if(Number.isInteger(status)&&status>=400&&status<500){if(historyBuffer.current[0]===event)historyBuffer.current.shift();if(status===401||status===403){historyBuffer.current=[];return}continue}break}}}finally{historyDraining.current=false}}
 function sendHistory(event:"playing"|"progress"|"ended"|"skipped",position:number){const p=activePlay.current;if(!p||p.track<0||(!p.started&&event!=="playing"))return;if(event==="playing"){if(p.started||!historyEnabled.current)return;p.started=true}if(historyEnabled.current){const data={event_id:crypto.randomUUID(),play_id:p.id,track_id:p.track,event,position:Math.max(0,Number.isFinite(position)?position:0),context:p.context};if(event==="progress"){const index=historyBuffer.current.findIndex(x=>x.play_id===p.id&&x.event==="progress");if(index>0&&!historyDraining.current)historyBuffer.current.splice(index,1)}if(historyBuffer.current.length<256)historyBuffer.current.push(data);void drainHistory()}if(event==="ended"||event==="skipped")activePlay.current=null}
 function valid(p:Prepared,at:number){return (Date.now()-at<120000)&&(!p.expires||p.expires*1000>Date.now()+5000)}
 function externalRequest(action:"prepare"|"resolve"|"refresh",track:MusicTrack,controller:AbortController,previous?:string){const native_hls=!!audio.current?.canPlayType("application/vnd.apple.mpegurl");const payload={track_id:track.id,native_hls,...(previous?{generation:previous}:{})};return fetch("/api/web/music/external/"+action,{method:"POST",credentials:"same-origin",cache:"no-store",headers:{"Content-Type":"application/json","X-CSRF":user.current.csrf},body:JSON.stringify(payload),signal:controller.signal}).then(async r=>{if(!r.ok)throw new ExternalPlaybackError("Внешний источник недоступен");return await r.json() as ExternalResponse})}
 function trustedProxy(url:string){const result=new URL(safe(url));const allowed=result.pathname.startsWith("/api/web/music/stream/")||result.pathname.startsWith("/api/web/music/external/stream/")||result.pathname.startsWith("/api/stream/")||["/api/playback/audio-cache","/api/playback/hitmo-mirror"].includes(result.pathname);if(!allowed)throw new ExternalPlaybackError("Не настроен безопасный аудиопрокси");return result.href}
 function prepare(track:MusicTrack,force=false){const id=track.id,external=track.mode==="external";if(force){cache.current.delete(id);const old=pending.current.get(id);old?.controller.abort();pending.current.delete(id)}const c=cache.current.get(id);if(!external&&c&&valid(c.value,c.at))return Promise.resolve(c.value);const p=pending.current.get(id);if(p)return p.promise;const controller=new AbortController();const previous=externalGeneration.current.get(id);const promise=(external?externalRequest(force&&previous?"refresh":"resolve",track,controller,force?previous:undefined).then(r=>{if(r.status!=="ready"||!r.url||!r.generation)throw new ExternalPlaybackError("Внешний источник недоступен");let url:string;try{url=trustedProxy(r.url)}catch{throw new ExternalPlaybackError("Не настроен безопасный аудиопрокси")};const format=(r.format||"").toLowerCase();if((format.includes("hls")||format.includes("m3u8"))&&!audio.current?.canPlayType("application/vnd.apple.mpegurl"))throw new ExternalPlaybackError("Этот браузер не поддерживает поток HLS");if(!controller.signal.aborted)externalGeneration.current.set(id,r.generation);return {track:{...track,mode:"external" as const},url,mime:format,expires:null,mode:"external"} as Prepared}):fetch("/api/web/music/prepare/"+id,{credentials:"same-origin",cache:"no-store",signal:controller.signal}).then(async(r)=>{if(!r.ok)throw Error(String(r.status));return await r.json() as Prepared})).then(v=>{if(!external&&!controller.signal.aborted)cache.current.set(id,{value:v,at:Date.now()});return v}).finally(()=>{if(pending.current.get(id)?.controller===controller)pending.current.delete(id)});pending.current.set(id,{promise,controller});return promise}
 function warm(nearEnd=false){if(!navigator.onLine)return;const v=usePlayer.getState(),i=v.queue.findIndex(t=>t.id===v.track?.id);const a=audio.current;if(!v.track||i<0||restored.current||v.busy||!a||!isCurrent(a)||a.paused||a.readyState<2)return;const next=v.queue.slice(i+1,i+3).filter(t=>t.id>=0),keep=new Set([v.track.id,...next.map(t=>t.id)]);for(const [id,p] of pending.current){if(!keep.has(id)){p.controller.abort();pending.current.delete(id)}}for(const [id,p] of externalWarm.current){if(!keep.has(id)){p.controller.abort();externalWarm.current.delete(id)}}for(const id of cache.current.keys()){if(cache.current.size>12&&!keep.has(id))cache.current.delete(id)}for(const id of externalGeneration.current.keys()){if(externalGeneration.current.size>12&&!keep.has(id))externalGeneration.current.delete(id)}const g=++warmGeneration.current;for(const track of next){if(track.mode==="external"){const old=externalWarm.current.get(track.id);if(old&&Date.now()-old.at<120000)continue;old?.controller.abort();const controller=new AbortController();externalWarm.current.set(track.id,{controller,at:Date.now()});void externalRequest("prepare",track,controller).catch(()=>{if(externalWarm.current.get(track.id)?.controller===controller)externalWarm.current.delete(track.id)})}else {
    const cached=cache.current.get(track.id),handoff=Date.now()+Math.max(0,a.duration-a.currentTime)*1000+5000;
    // A long song can outlive the 120s prepared-source cache. Refresh only
    // when the next cached authorization would expire before expected handoff.
    const renewal=nearEnd&&!!cached&&!pending.current.has(track.id)&&(handoff-cached.at>=120000||!!cached.value.expires&&cached.value.expires*1000<=handoff);
    void prepare(track,renewal).catch(()=>{}).then(()=>{if(g===warmGeneration.current)return})
   }}}
 function warmNearEnd(a:HTMLAudioElement){
  if(!isCurrent(a)||!desiredPlaying.current||a.paused||a.ended||a.readyState<2||!Number.isFinite(a.duration)||a.duration<=0)return;
  const gen=generation.current,remaining=a.duration-a.currentTime,now=performance.now();
  // One near-end observation per operation. Seeking far back may allow another
  // after 15s, but valid/pending prepares never cause another network fetch.
  if(remaining>45){if(nearWarmGeneration.current===gen&&now-nearWarmAt.current>=15000)nearWarmGeneration.current=-1;return}
  if(remaining>.25&&remaining<=30&&nearWarmGeneration.current!==gen){nearWarmGeneration.current=gen;nearWarmAt.current=now;warm(true)}
 }
 function unique(q:MusicTrack[]){const ids=new Set<number>();return q.filter(t=>{if(ids.has(t.id))return false;ids.add(t.id);return true})}
 function mutateQueue(fn:(q:MusicTrack[],index:number)=>MusicTrack[]){const v=usePlayer.getState();dirty.current=true;const queue=unique(fn(v.queue,v.queue.findIndex(x=>x.id===v.track?.id)));update({queue,shuffleOrder:queue.length<2?null:v.shuffleOrder});warm();persist()}
 function persist(){const v=usePlayer.getState();try{lastPersistAt.current=performance.now();const clean=(t:MusicTrack)=>({id:t.id,title:t.title,artist:t.artist,duration:t.duration,cover:null,liked:t.liked,mode:t.mode});const snapshot=JSON.stringify({track:v.track&&v.track.id>=0?clean(v.track):null,queue:v.queue.filter(x=>x.id>=0).map(clean),position:v.position,repeatMode:v.repeatMode,shuffleOrder:v.shuffleOrder,volume:v.volume,context:v.context,waveOptions:v.waveOptions});sessionStorage.setItem(key,snapshot);if(dirty.current){localStorage.setItem(key,snapshot);dirty.current=false}}catch{}}
 function restore(){try{const raw=sessionStorage.getItem(key)||localStorage.getItem(key);if(!raw)return;const v=JSON.parse(raw);const ok=(x:unknown):x is MusicTrack=>!!x&&typeof x==="object"&&Number.isInteger((x as MusicTrack).id)&&(x as MusicTrack).id>=0&&typeof (x as MusicTrack).title==="string"&&typeof (x as MusicTrack).artist==="string";const queue=unique(Array.isArray(v.queue)?v.queue.filter(ok).slice(0,2000):[]),track=ok(v.track)?v.track:null;if(track&&!queue.some(x=>x.id===track.id))queue.unshift(track);const volume=typeof v.volume==="number"?Math.min(1,Math.max(0,v.volume)):1;const repeatMode:RepeatMode=["off","track","queue"].includes(v.repeatMode)?v.repeatMode:"off";const context:Context=["wave","album","playlist","search","library","favorites","artist","queue","unknown"].includes(v.context)?v.context:"unknown";update({track,queue,position:track?Math.max(0,Number(v.position)||0):0,duration:track?.duration||0,volume,repeatMode,repeat:repeatMode!=="off",shuffleOrder:Array.isArray(v.shuffleOrder)&&v.shuffleOrder.length&&v.shuffleOrder.every(Number.isInteger)&&["album","playlist","favorites"].includes(context)?v.shuffleOrder.slice(0,2000):null,context,waveOptions:options(v.waveOptions||{mode:"v1"}),paused:true});if(audio.current&&!ios)audio.current.volume=volume;restored.current=!!track}catch{}}
 function startDiagnostic(a:HTMLAudioElement){cancelAnimationFrame(timingRAF.current);let frames=0;const gen=generation.current;const f=()=>{const t=usePlayer.getState().diagnostics;if(!t||gen!==generation.current||!isCurrent(a)||document.hidden||a.paused||frames++>180)return;const patch:Partial<Timing>={};if(t.timeAdvanced===undefined&&a.currentTime>0)patch.timeAdvanced=performance.now();if(t.nonzeroAudio===undefined&&graph.current){const arr=new Uint8Array(graph.current.analyser.frequencyBinCount);graph.current.analyser.getByteFrequencyData(arr);if(arr.some(x=>x>0))patch.nonzeroAudio=performance.now()}if(Object.keys(patch).length)timing(patch);if(t.timeAdvanced===undefined||(graph.current&&t.nonzeroAudio===undefined))timingRAF.current=requestAnimationFrame(f)};timingRAF.current=requestAnimationFrame(f)}

 function apply(){const g=graph.current;if(!g)return;const now=g.ctx.currentTime,left=expiryAt.current===null?null:expiryAt.current-performance.now();const eqActive=accessRef.current&&eqRef.current?.enabled&&(!ios||iosEQWanted.current);g.filters.forEach((f,i)=>{f.gain.cancelScheduledValues(now);f.gain.setTargetAtTime(eqActive&&(left===null||left>0)?eqRef.current!.gains[i]:0,now,.02);if(left!==null&&left>0&&eqActive)f.gain.setTargetAtTime(0,now+left/1000,.02)})}
 useEffect(apply,[eq,access]);
 useEffect(()=>{expire(false);const r=u.rights;expiryAt.current=null;if(r.premium_active&&r.premium_until){const ms=Date.parse(r.premium_until)-Date.parse(r.server_time);if(Number.isFinite(ms)){expiryAt.current=performance.now()+Math.max(0,ms);apply();if(ms<2147483647){const timer=setTimeout(()=>expire(true),Math.max(0,ms));return()=>clearTimeout(timer)}}}apply()},[u.rights.server_time]);
 useEffect(()=>{let live=true;if(!access){setEq(undefined);show(false)}else api<Eq>("equalizer").then(v=>{if(live)setEq(v)}).catch(()=>{if(live)setEq(undefined)});return()=>{live=false}},[access,u.id]);
 function closeGraph(){const g=graph.current;graph.current=null;if(g){try{g.source.disconnect();g.filters.forEach(f=>f.disconnect());g.analyser.disconnect()}catch{}}const ctx=graphContext.current;graphContext.current=null;if(ctx&&ctx.state!=="closed")void ctx.close().catch(()=>{});if(mounted.current)update({analyser:null})}
 function ensureGraph(){const a=audio.current;if(!a)return;
  // Declare playback intent without attaching a graph or measuring physical audio on iOS.
  try{const session=(navigator as Navigator&{audioSession?:{type:string}}).audioSession;if(session&&session.type!=="playback")session.type="playback"}catch{}
  if(ios&&!iosGraphWanted()){timing({nativeFallback:true});return}
  if(graph.current||graphPending.current||nativeOnly.current)return;
  let ctx:AudioContext|undefined;
  const fail=()=>{
   nativeOnly.current=true;closeGraph();if(ios){if(iosBassWanted.current)setBassWanted(false);iosEQWanted.current=false;setIosEQ(false);setEqMessage("Не удалось включить обработку звука. Используется системное воспроизведение.")}
   if(mounted.current){timing({nativeFallback:true});log("audio_context","context_interrupted",true);if(unsafeGraphElement.current===a&&a===audio.current&&expectedSource.current)fallbackNative(generation.current,a)}
  };
  try{ctx=new AudioContext();graphContext.current=ctx;const active=ctx;
   let timer=0;const timeout=new Promise<void>((_,reject)=>{timer=window.setTimeout(()=>reject(new Error("AudioContext resume timed out")),650)});
   graphPending.current=Promise.race([ctx.resume(),timeout]).then(()=>{
    if(!mounted.current||audio.current!==a||graphContext.current!==active||(ios&&!iosGraphWanted())){if(graphContext.current===active)graphContext.current=null;if(active.state!=="closed")void active.close().catch(()=>{});return}
    // Assume the element may become permanently bound as soon as graph creation starts.
    unsafeGraphElement.current=a;graph.current=makeGraph(a,active);
    update({analyser:graph.current.analyser});apply();log("audio_context","running",true);
    active.addEventListener("statechange",()=>{if(graphContext.current!==active)return;log("audio_context",active.state,true);if(active.state!=="running"&&desiredPlaying.current&&audio.current&&!audio.current.paused)setPhase("interrupted")});
   }).catch(()=>{if(mounted.current&&audio.current===a&&graphContext.current===active)fail()}).finally(()=>{clearTimeout(timer);graphPending.current=null});
  }catch{fail()}
 }
 // During ordinary source changes retain the same element and avoid an empty-source
 // load/reset between tracks. Only teardown/recreation explicitly clears its src.
 function detachSource(a:HTMLAudioElement,clear=false,seamlessNative=false){
  const hadSource=!!expectedSource.current;
  expectedSource.current="";sourceGeneration.current=-1;sourceArmed.current=false;sourceStarted.current=false;systemInterrupted.current=false;mediaPositionAt.current=-Infinity;playEpoch.current++;clearStall();
  // For a verified prepared native handoff leave the system session alive; the
  // next src assignment is synchronous in the same call. Never force "playing".
  // For cold preparation reflect a paused session instead of tearing it down.
  try{const m=navigator.mediaSession;m?.setPositionState();if(m){if(clear||!ios)m.playbackState="none";else if(hadSource&&!seamlessNative&&m.playbackState!=="none")m.playbackState="paused"}}catch{};
  cancelAnimationFrame(timingRAF.current);try{if((clear||!seamlessNative)&&!a.paused&&!a.ended)a.pause();if(clear){a.removeAttribute("src");a.load()}}catch{}
 }
 function stopSource(a:HTMLAudioElement){detachSource(a,true)}
 function resetElement(gen:number,a:HTMLAudioElement,source:string,position:number,playing:boolean){if(gen!==generation.current||a!==audio.current||!source||nativeRestore.current)return false;nativeRestore.current={generation:gen,source,position,playing};stopSource(a);closeGraph();unsafeGraphElement.current=null;setAudioKey(k=>k+1);update({paused:!playing});return true}
 function fallbackNative(gen:number,a:HTMLAudioElement){
  if(gen!==generation.current||a!==audio.current||!expectedSource.current)return;
  if(ios){if(iosBassWanted.current)setBassWanted(false);iosEQWanted.current=false;setIosEQ(false);setEqMessage("Используется системное воспроизведение.")}
  nativeOnly.current=true;timing({nativeFallback:true});log("recover","native_reset",true);
  resetElement(gen,a,expectedSource.current,resumeTarget.current??a.currentTime,desiredPlaying.current)
 }
 async function play(gen=generation.current){
  const a=audio.current;if(!a||!expectedSource.current||!desiredPlaying.current||!isCurrent(a,true))return;
  const attempt=++playEpoch.current;
  const valid=()=>gen===generation.current&&attempt===playEpoch.current&&a===audio.current&&desiredPlaying.current;
  try{
   if(graphPending.current)await graphPending.current;if(!valid())return;
   if(unsafeGraphElement.current===a&&!graph.current){fallbackNative(gen,a);return}
   if(graph.current&&graph.current.ctx.state!=="running"){
    try{let timer=0;try{await Promise.race([graph.current.ctx.resume(),new Promise<void>((_,reject)=>{timer=window.setTimeout(()=>reject(new Error("AudioContext resume timed out")),650)})])}finally{clearTimeout(timer)}}
    catch{if(valid())fallbackNative(gen,a);return}
   }
   if(!valid())return;if(graph.current&&graph.current.ctx.state!=="running"){fallbackNative(gen,a);return}apply();setPhase("starting");timing({playRequested:performance.now()});log("play_request",undefined,true);
   await a.play();if(!valid()){if(a===audio.current&&gen===generation.current&&!desiredPlaying.current&&!systemInterrupted.current&&!a.paused)a.pause();return;}
   log("play_resolved",undefined,true);
   if(a.paused){
    // A settled promise is not a guarantee of audible or even ongoing playback.
    if(!a.ended&&isCurrent(a))interrupted(a);else if(!a.ended){setPhase("interrupted");desiredPlaying.current=false;update({paused:true,error:"Нажмите, чтобы продолжить"})}
    return;
   }
   if(isCurrent(a)&&a.readyState>=1){syncMetadata(a);if(a.readyState>=2)sourceStarted.current=true}
   update({paused:false,error:""});reconnect.current=false;refreshMediaControls(a);warm();
  }catch(error){
   if(!valid())return;
   const code=error instanceof DOMException?error.name:"unknown",type=code==="AbortError"?"abort":code==="NotAllowedError"?"not_allowed":code==="NotSupportedError"?"not_supported":"play_failed";
   timing({errorType:type});lastError.current=type;log("play_rejected",type,true);publishDiagnostic(!navigator.onLine?"network":"unknown");
   // Abort during a different operation is ignored above; a current abort is a real failure.
   if(!navigator.onLine){reconnect.current=true;setPhase("interrupted");update({error:"Нет подключения к сети",paused:true,busy:false})}
   else{setPhase("error");desiredPlaying.current=false;update({error:code==="NotAllowedError"?"Нажмите, чтобы продолжить":"Не удалось начать воспроизведение. Нажмите, чтобы продолжить",paused:true,busy:false})}
  }
 }
 useEffect(()=>{const a=audio.current,p=nativeRestore.current;if(!a||!p)return;nativeRestore.current=null;if(p.generation!==generation.current||!p.source)return;if(!ios)a.volume=usePlayer.getState().volume;resumeTarget.current=p.position;attachSource(a,p.source,p.generation);if(p.playing!==false&&desiredPlaying.current){ensureGraph();void play(p.generation)}},[audioKey]);
 function switchToNative(){const a=audio.current;if(!ios||!a||!graph.current||usePlayer.getState().busy)return;if(iosGraphWanted()){apply();return;}const source=expectedSource.current,position=resumeTarget.current??a.currentTime,playing=desiredPlaying.current&&!a.paused;desiredPlaying.current=playing;timing({nativeFallback:true});if(source)resetElement(generation.current,a,source,position,playing);else{stopSource(a);closeGraph();unsafeGraphElement.current=null;setAudioKey(k=>k+1)}}
 useEffect(()=>{if(ios&&!access&&iosEQWanted.current){iosEQWanted.current=false;setIosEQ(false);log("eq_off")}if(ios&&!iosGraphWanted()&&!s.busy&&graph.current)switchToNative();else if(ios)apply()},[access,s.busy,iosEQ,iosBass]);
 function toggleIosBass(){if(!iosBassAllowed||usePlayer.getState().busy)return;const next=!iosBassWanted.current;setBassWanted(next);if(!next){switchToNative();return}if(!nativeOnly.current&&desiredPlaying.current)ensureGraph()}
 function toggleIosEQ(){if(!ios||!accessRef.current||usePlayer.getState().busy)return;if(iosEQWanted.current){iosEQWanted.current=false;setIosEQ(false);log("eq_off");switchToNative();return}if(nativeOnly.current){setEqMessage("Обработка звука недоступна на этом устройстве. Используется системное воспроизведение.");return}if(!eqRef.current)return;setEq({...eqRef.current,enabled:true});iosEQWanted.current=true;setIosEQ(true);log("eq_on");ensureGraph()}
 const offlinePlaying=useRef<{id:number;sha256:string}|null>(null);
 function releaseURL(){offlinePlaying.current=null;if(objectURL.current){URL.revokeObjectURL(objectURL.current);objectURL.current=""}}
 async function select(t:MusicTrack,q?:MusicTrack[],resumeAt=0,refresh=false,context?:Context){
  const token=++generation.current;let a=audio.current;if(!a)return;const c=cache.current.get(t.id),hit=!!c&&valid(c.value,c.at)&&!refresh,seamlessNative=ios&&hit&&!graph.current&&!graphPending.current&&!iosEQWanted.current&&!!expectedSource.current;setPhase(refresh?"recovering":"preparing");lastError.current=null;lastStart.current=null;log("select");lyricController.current?.abort();lyricController.current=null;const old=usePlayer.getState().track;if(old&&old.id!==t.id){const p=pending.current.get(old.id);p?.controller.abort();pending.current.delete(old.id)}
  // Create audio processing only during a user action, never on page load.
  desiredPlaying.current=true;reconnect.current=false;dirty.current=true;waveController.current?.abort();waveController.current=null;wavePending.current=false;
  if(!refresh){sendHistory("skipped",a.currentTime);detachSource(a,false,seamlessNative);activePlay.current={id:crypto.randomUUID(),track:t.id,context:context||usePlayer.getState().context,started:false,progress:0};releaseURL();refreshCount.current=0;restored.current=false;const queue=unique(q?.length?q:[t]);if(!queue.some(x=>x.id===t.id))queue.unshift(t);resumeTarget.current=resumeAt||null;update({track:t,queue,shuffleOrder:q===usePlayer.getState().queue&&(!context||context===usePlayer.getState().context)?usePlayer.getState().shuffleOrder:null,context:context||usePlayer.getState().context,position:resumeAt,duration:t.duration||0,lyrics:[],paused:true,busy:true,error:"",diagnostics:{id:t.id,started:performance.now()}});warm()}else if(!activePlay.current){activePlay.current={id:crypto.randomUUID(),track:t.id,context:usePlayer.getState().context,started:false,progress:0};restored.current=false;update({diagnostics:{id:t.id,started:performance.now()}})}
  else update({busy:true,paused:true});
  if(refresh){update({busy:true,paused:true});detachSource(a);resumeTarget.current=resumeAt||null;timing({started:performance.now(),playing:undefined,timeAdvanced:undefined,nonzeroAudio:undefined})}
  ensureGraph();
  try {
   timing({prepareStart:performance.now(),cacheHit:hit});log("prepare");
   if(!navigator.onLine){
    const item=t.mode!=="external"?cachedOffline(user.current.id,t.id):null;
    if(!item)throw Error("offline_not_saved");
    if(token!==generation.current||!mounted.current||!desiredPlaying.current)return;
    if(audio.current!==a){a=audio.current;if(!a)return;ensureGraph()}
    releaseURL();const url=URL.createObjectURL(item.blob);objectURL.current=url;offlinePlaying.current={id:t.id,sha256:item.grant.sha256};expires.current=item.grant.expires_at;
    timing({prepareEnd:performance.now(),sourceMode:"offline",srcSet:performance.now()});attachSource(a,url,token);
    update({track:t,busy:false,error:""});await play(token);return;
   }
   const p=hit&&c?c.value:await prepare(t,refresh&&!restored.current);
   if(token!==generation.current||!mounted.current||!desiredPlaying.current)return;
   if(audio.current!==a){a=audio.current;if(!a)return;ensureGraph()}
   timing({prepareEnd:performance.now(),sourceMode:p.mode});
   expires.current=p.expires;
   attachSource(a,safe(p.url),token);timing({srcSet:performance.now()});
   // Resume target applied only to the current source by onLoadedMetadata.
   update({track:p.track,duration:p.track.duration||0,busy:false});persist();
   const controller=new AbortController();lyricController.current=controller;void fetch("/api/web/music/lyrics/"+t.id,{credentials:"same-origin",cache:"no-store",signal:controller.signal}).then(async r=>{if(!r.ok)throw Error(String(r.status));return await r.json() as {lines:Line[]}}).then(r=>{if(token===generation.current&&!controller.signal.aborted)update({lyrics:r.lines})}).catch(()=>{});
   await play(token);
  } catch(error){if(token!==generation.current||!desiredPlaying.current)return;timing({errorType:error instanceof ExternalPlaybackError?"external_unavailable":(!navigator.onLine?"offline":"prepare_failed")});reconnect.current=!navigator.onLine;publishDiagnostic(reconnect.current?"network":"prepare");lastError.current=reconnect.current?"offline":"prepare_failed";setPhase("error");log("error",lastError.current,true);if(!reconnect.current)desiredPlaying.current=false;update({error:reconnect.current?"Нет подключения к сети":error instanceof ExternalPlaybackError?error.message:"Не удалось загрузить трек",busy:false,paused:true})}
 }
 function local(f:File){const a=audio.current;if(!a)return;sendHistory("skipped",a.currentTime);stopSource(a);generation.current++;lyricController.current?.abort();lyricController.current=null;for(const p of pending.current.values())p.controller.abort();pending.current.clear();for(const p of externalWarm.current.values())p.controller.abort();externalWarm.current.clear();waveController.current?.abort();waveController.current=null;wavePending.current=false;releaseURL();const url=URL.createObjectURL(f);objectURL.current=url;const track:MusicTrack={id:-1,title:f.name.replace(/\.[^.]+$/,""),artist:"",duration:null,cover:null,liked:false};desiredPlaying.current=true;dirty.current=true;reconnect.current=false;expires.current=null;activePlay.current=null;restored.current=false;resumeTarget.current=null;update({track,queue:[track],shuffleOrder:null,lyrics:[],position:0,duration:0,error:"",paused:true,busy:false,context:"local",diagnostics:{id:-1,started:performance.now(),srcSet:performance.now()}});ensureGraph();attachSource(a,url,generation.current);void play()}
 function continueTrack(t:MusicTrack,position:number,context:Context,q?:MusicTrack[]){setPhase("paused");const a=audio.current;if(!a||!Number.isFinite(t.id)||t.id<=0||t.id>=1000000000)return;sendHistory("skipped",a.currentTime);stopSource(a);generation.current++;lyricController.current?.abort();lyricController.current=null;waveController.current?.abort();waveController.current=null;wavePending.current=false;for(const p of pending.current.values())p.controller.abort();pending.current.clear();for(const p of externalWarm.current.values())p.controller.abort();externalWarm.current.clear();releaseURL();desiredPlaying.current=false;reconnect.current=false;activePlay.current=null;restored.current=true;const at=Math.max(0,Math.min(Number.isFinite(position)?position:0,t.duration||86400));resumeTarget.current=at;const queue=unique(q?.length?q:[t]);if(!queue.some(x=>x.id===t.id))queue.unshift(t);dirty.current=true;update({track:t,queue,shuffleOrder:null,position:at,duration:t.duration||0,paused:true,busy:false,error:"",lyrics:[],context,waveOptions:{mode:"v1"},diagnostics:null});persist()}
 async function move(delta:number,automatic=false){log(automatic?"auto_next":"manual_next",delta);const v=usePlayer.getState(),i=v.queue.findIndex(t=>t.id===v.track?.id);if(!v.queue.length)return;let n=i+delta;if(n>=v.queue.length&&v.context==="wave"){if(wavePending.current)return;wavePending.current=true;const g=generation.current,controller=new AbortController();waveController.current=controller;try{
 const settings=v.waveOptions,params=new URLSearchParams({limit:"20"});for(const t of v.queue.slice(-200))if(t.id>0)params.append("exclude",String(t.id));
 const request=(url:string,p:URLSearchParams)=>fetch(url+"?"+p,{signal:controller.signal,credentials:"same-origin",cache:"no-store"});
 let response:Response;if(settings.mode==="v2"){const advanced=new URLSearchParams(params);for(const k of ["session","mood","energy","novelty","diversity"] as const)if(settings[k]!==undefined)advanced.set(k,String(settings[k]));response=await request("/api/web/music/wave-v2/recommend",advanced);if(response.status===403||response.status===404||response.status===503){if(g===generation.current){update({waveOptions:{mode:"v1"},error:"Волна 2.0 недоступна, продолжение V1"});persist()}response=await request("/api/web/music/wave",params)}}else response=await request("/api/web/music/wave",params);
 if(!response.ok)throw Error(String(response.status));const r=await response.json() as {tracks:MusicTrack[]};
 if(g!==generation.current||controller.signal.aborted)return;const before=v.queue.slice(-180),extension=r.tracks.filter(t=>!before.some(x=>x.id===t.id)&&v.reactions[t.id]!=="dislike");const q=unique([...before,...extension]);if(q.length>before.length){void select(q[before.length],q,0,false,"wave");return}}catch{}finally{if(waveController.current===controller){waveController.current=null;wavePending.current=false}}if(g!==generation.current||controller.signal.aborted)return}if(n>=v.queue.length||n<0){if(v.repeatMode==="queue"&&v.context!=="wave")n=(n+v.queue.length)%v.queue.length;else{desiredPlaying.current=false;audio.current?.pause();setPhase("ended");update({paused:true,busy:false});if(navigator.mediaSession)try{navigator.mediaSession.playbackState="paused"}catch{};return}}const next=v.queue[n];if(next.id<0){if(audio.current){desiredPlaying.current=true;audio.current.currentTime=0;void play()}}else void select(next,v.queue,0,false,v.context)}
 function seek(n:number){const a=audio.current;dirty.current=true;if(!Number.isFinite(n))return;if(restored.current||usePlayer.getState().busy||a?.readyState===0){resumeTarget.current=n;update({position:Math.max(0,Math.min(n,usePlayer.getState().duration||n))});persist();return}if(!a||!expectedSource.current||a.currentSrc!==expectedSource.current)return;try{if(Number.isFinite(a.duration)&&a.duration>0)a.currentTime=Math.min(Math.max(0,n),a.duration);else if(a.seekable.length){const end=a.seekable.end(a.seekable.length-1),start=a.seekable.start(0);a.currentTime=Math.min(end,Math.max(start,n))}else return;update({position:a.currentTime});publishMediaPosition(a,true);persist();void publishConnect(true)}catch{}}
 function previous(){const v=usePlayer.getState(),a=audio.current,position=a&&expectedSource.current&&a.currentSrc===expectedSource.current?a.currentTime:v.position;const i=v.queue.findIndex(t=>t.id===v.track?.id);if(position>3||(i<=0&&v.repeatMode!=="queue"))seek(0);else void move(-1)}
 function publishMediaPosition(a:HTMLAudioElement,force=false){const m=navigator.mediaSession;if(!m||!isCurrent(a))return;const duration=a.duration,position=a.currentTime,playbackRate=a.playbackRate;if(!Number.isFinite(duration)||duration<=0||!Number.isFinite(position)||!Number.isFinite(playbackRate)||playbackRate<=0)return;const now=performance.now();if(!force&&now-mediaPositionAt.current<1000)return;try{m.setPositionState({duration,position:Math.max(0,Math.min(position,duration)),playbackRate});mediaPositionAt.current=now}catch{}}
 function registerMediaActions(){const m=navigator.mediaSession;if(!m)return;
  // Clear iOS skip-interval alternatives first; then register the track commands for the active session.
  if(ios)for(const action of ["seekbackward","seekforward"] as MediaSessionAction[])try{m.setActionHandler(action,null)}catch{}
  const actions:[MediaSessionAction,MediaSessionActionHandler][]=[["play",requestPlay],["pause",pause],["stop",pause],["previoustrack",previous],["nexttrack",()=>{void move(1)}],["seekto",d=>{if(typeof d.seekTime==="number")seek(d.seekTime)}]];
  if(!ios)actions.push(["seekbackward",()=>seek((audio.current?.currentTime??usePlayer.getState().position)-10)],["seekforward",()=>seek((audio.current?.currentTime??usePlayer.getState().position)+10)]);
  for(const [action,handler] of actions)try{m.setActionHandler(action,handler)}catch{}
 }
 function refreshMediaControls(a=audio.current){if(!a||!isCurrent(a))return;registerMediaActions();log("media_session");const m=navigator.mediaSession;if(m)try{m.playbackState=a.paused?"paused":"playing"}catch{};publishMediaPosition(a,true)}
 async function react(kind:"like"|"dislike"){const v=usePlayer.getState(),t=v.track;if(!t||t.id<0)return;const previous=v.reactions[t.id]||(t.liked?"like":"neutral"),desired=previous===kind?"neutral":kind;reactionRevision.current++;reactionPending.current.set(t.id,desired);reactionsApply({...v.reactions,[t.id]:desired});if(reactionBusy.current.has(t.id))return;reactionBusy.current.add(t.id);try{while(reactionPending.current.has(t.id)){const requested=reactionPending.current.get(t.id)!;const result=await api<{reaction:Reaction;liked:boolean}>("data/reactions/"+t.id,user.current.csrf,{reaction:requested},"PUT");if(reactionPending.current.get(t.id)!==requested)continue;reactionPending.current.delete(t.id);reactionRevision.current++;reactionsApply({...usePlayer.getState().reactions,[t.id]:result.reaction});emitEvent();if(result.reaction==="dislike"&&usePlayer.getState().context==="wave"&&usePlayer.getState().track?.id===t.id)void move(1)}}catch{reactionPending.current.delete(t.id);await loadReactions();update({error:"Не удалось сохранить реакцию"})}finally{reactionBusy.current.delete(t.id)}}
 function like(){void react("like")}
 function dislike(){void react("dislike")}
 function pause(){const a=audio.current,v=usePlayer.getState();desiredPlaying.current=false;systemInterrupted.current=false;reconnect.current=false;playEpoch.current++;clearStall();waveController.current?.abort();waveController.current=null;wavePending.current=false;setPhase("paused");log("pause","pause");update({paused:true});if(v.busy){generation.current++;const p=v.track&&pending.current.get(v.track.id);p?.controller.abort();if(v.track)pending.current.delete(v.track.id);if(a)stopSource(a);update({busy:false,paused:true,error:""});timing({aborted:true})}else a?.pause();dirty.current=true;persist()}
 function requestPlay(){const a=audio.current,v=usePlayer.getState();if(!a||!v.track||v.busy)return;if(offlinePlaying.current&&!cachedOffline(user.current.id,offlinePlaying.current.id)){pause();stopSource(a);releaseURL();update({error:"Офлайн-разрешение недействительно"});return}
  if(!a.paused&&isCurrent(a)){if(systemInterrupted.current){desiredPlaying.current=true;systemInterrupted.current=false}if(desiredPlaying.current){update({paused:false,error:""});refreshMediaControls(a)}return}
  desiredPlaying.current=true;systemInterrupted.current=false;reconnect.current=false;ensureGraph();if(restored.current||!expectedSource.current||!a.getAttribute('src')){if(v.track.id>=0)void select(v.track,v.queue,v.position,false,v.context);return}syncMetadata(a);const exp=expires.current;if(exp&&exp*1000<Date.now()&&v.track.id>=0)void select(v.track,v.queue,a.currentTime,true);else void play()}
 function toggle(){const a=audio.current,v=usePlayer.getState();if(!a||!v.track)return;
  // Match the visible control: a stale Play triangle must never act as Pause.
  if(v.busy){pause();return}
  if(!v.paused){pause();return}
  requestPlay()
 }
 function recover(manual=false,reason:"manual"|"waiting"|"stalled"|"network"|"refresh"="manual"){
  const a=audio.current,v=usePlayer.getState();if(!a||!v.track||(!manual&&!desiredPlaying.current))return;
  if(!navigator.onLine&&v.track.id>=0){if(!offlinePlaying.current&&cachedOffline(user.current.id,v.track.id)&&v.track.mode!=="external"){void select(v.track,v.queue,a.currentTime,true,v.context);return}reconnect.current=desiredPlaying.current;setPhase("interrupted");update({error:"Нет подключения к сети"});return}
  if(!manual&&refreshCount.current>=1){log("recovery_limit",reason);setPhase("error");desiredPlaying.current=false;reconnect.current=false;playEpoch.current++;a.pause();update({paused:true,busy:false,error:"Не удалось загрузить трек. Нажмите, чтобы продолжить"});return}
  if(manual&&v.busy)return;
  if(manual&&ios&&iosBassWanted.current)setBassWanted(false);
  clearStall();recoveryAttempts.current++;refreshCount.current++;setPhase("recovering");log("recover",reason,true);
  const position=isCurrent(a)&&Number.isFinite(a.currentTime)?a.currentTime:v.position;
  // A manual complaint can be a silent but moving clock: replace the native
  // element once, preserve intent/position/queue, and never raise volume.
  if(manual&&expectedSource.current&&!v.busy){
    const source=expectedSource.current,wasPlaying=desiredPlaying.current;
    if(ios||unsafeGraphElement.current===a){if(ios){if(iosBassWanted.current)setBassWanted(false);if(graph.current){iosEQWanted.current=false;setIosEQ(false);log("eq_off")}}nativeOnly.current=unsafeGraphElement.current===a&&!graph.current;if(resetElement(generation.current,a,source,position,wasPlaying)){update({error:wasPlaying?"Восстанавливаем воспроизведение":"",paused:!wasPlaying});return}}
  }
  if(manual&&!desiredPlaying.current){update({error:"Нажмите, чтобы продолжить"});return}
  if(v.track.id>=0){update({error:"Восстанавливаем воспроизведение"});void select(v.track,v.queue,position,true,v.context)}
  else if(isCurrent(a)){resumeTarget.current=position;a.load();void play()}
 }
 function markStall(a:HTMLAudioElement,reason:"waiting"|"stalled"){
  if(!isCurrent(a)||!desiredPlaying.current||a.paused||a.ended)return;
  setPhase("buffering");log(reason,undefined,true);if(stallTimer.current||document.hidden)return;
  const gen=generation.current,at=a.currentTime;
  stallTimer.current=window.setTimeout(()=>{stallTimer.current=0;if(!isCurrent(a)||generation.current!==gen||!desiredPlaying.current||a.paused||a.ended||document.hidden)return;if(a.readyState<3&&Math.abs(a.currentTime-at)<.1)recover(false,reason)},8000)
 }
 useEffect(()=>{
  mounted.current=true;restore();void checkConnect();void loadReactions();void api<{enabled:boolean}>("data/history/privacy").then(p=>{if(mounted.current){historyEnabled.current=p.enabled;if(!p.enabled)historyBuffer.current=[]}}).catch(()=>{});try{channel.current=new BroadcastChannel("fd-library-"+u.id);channel.current.onmessage=e=>{if(e.data?.uid===user.current.id)refresh(e.data.scopes)}}catch{}
  function refresh(scopes?:string[]){if(!scopes||scopes.includes("account"))void checkConnect();if(!scopes||scopes.includes("library"))void loadReactions();if(!scopes||scopes.includes("history")){if(historyOpen.current)void loadHistory();else void api<{enabled:boolean}>("data/history/privacy").then(p=>{if(mounted.current){historyEnabled.current=p.enabled;if(!p.enabled)historyBuffer.current=[]}}).catch(()=>{})}}
  const changed=(e?:Event)=>{const detail=(e as CustomEvent|undefined)?.detail;if(detail?.uid&&detail.uid!==user.current.id)return;if(detail?.source==="player")return;refresh(detail?.scopes)};
  const online=()=>{log("online");changed();void checkConnect();void drainHistory();if(reconnect.current&&desiredPlaying.current){reconnect.current=false;recover(false,"network")}};
  const offline=()=>{log("offline",undefined,true);const v=usePlayer.getState();if(v.busy&&desiredPlaying.current){reconnect.current=true;generation.current++;const p=v.track&&pending.current.get(v.track.id);p?.controller.abort();if(v.track)pending.current.delete(v.track.id);if(audio.current)stopSource(audio.current);timing({errorType:"offline"});update({paused:true,busy:false,error:"Нет подключения к сети"})}};
  const visible=()=>{log("visibility",document.hidden?"hidden":"visible",true);if(document.hidden){clearStall();cancelAnimationFrame(timingRAF.current);if(ios)refreshMediaControls();return}changed();refreshMediaControls();const a=audio.current;if(a&&isCurrent(a)&&desiredPlaying.current&&a.paused&&!a.ended&&!a.seeking&&sourceStarted.current)interrupted(a);else if(a&&isCurrent(a)&&desiredPlaying.current&&!a.paused){if(graph.current&&graph.current.ctx.state!=="running")void play();else if(a.readyState<3)markStall(a,"waiting")}};const showPage=()=>{log("pageshow",undefined,true);refreshMediaControls()};const savePage=()=>{log("pagehide",undefined,true);persist()};
  const deviceChange=async()=>{const a=audio.current as (HTMLAudioElement&{sinkId?:string})|null;if(!a?.sinkId||a.sinkId==="default"||!navigator.mediaDevices?.enumerateDevices)return;try{const devices=await navigator.mediaDevices.enumerateDevices();if(!devices.some(d=>d.kind==="audiooutput"&&d.deviceId===a.sinkId)){pause();update({error:"Аудиоустройство отключено"})}}catch{}};
  window.addEventListener("fd-library-changed",changed);window.addEventListener("focus",changed);window.addEventListener("online",online);window.addEventListener("offline",offline);window.addEventListener("pagehide",savePage);window.addEventListener("pageshow",showPage);document.addEventListener("visibilitychange",visible);navigator.mediaDevices?.addEventListener?.("devicechange",deviceChange);
  const a=audio.current!;
  update({openDiagnostics,recoverSound:()=>recover(true),playTrack:(t,q,c)=>void select(t,q,0,false,c),continueTrack,setWaveOptions,enqueue:t=>mutateQueue(q=>q.some(x=>x.id===t.id)?q:[...q,t]),playNext:t=>mutateQueue((q,i)=>{if(q[i]?.id===t.id)return q;const arr=q.filter(x=>x.id!==t.id),idx=arr.findIndex(x=>x.id===usePlayer.getState().track?.id);arr.splice(idx+1,0,t);return arr}),remove:id=>mutateQueue(q=>q.filter(t=>t.id!==id||t.id===usePlayer.getState().track?.id)),reorder:(from,to)=>mutateQueue(q=>{if(from<0||to<0||from>=q.length||to>=q.length)return q;const a=[...q];a.splice(to,0,a.splice(from,1)[0]);return a}),clearQueue:()=>mutateQueue((q,i)=>q.slice(0,i+1)),shuffle:()=>{const v=usePlayer.getState();if(!["album","playlist","favorites"].includes(v.context)||v.queue.length<2)return;const next=toggleQueueShuffle(v.queue,v.track?.id,v.shuffleOrder);dirty.current=true;update({queue:next.queue,shuffleOrder:next.order});warm();persist()},pause,toggle,seek,next:()=>move(1),prev:previous,like:()=>void like(),dislike,openLocal:import.meta.env.MODE==="staging"?noop:()=>fileInput.current?.click()});
  const m=navigator.mediaSession;
  registerMediaActions();
  return()=>{clearStall();journal.current?.clear();persist();sendHistory("progress",audio.current?.currentTime||0);mounted.current=false;desiredPlaying.current=false;generation.current++;lyricController.current?.abort();lyricController.current=null;cancelAnimationFrame(volumeRAF.current);waveController.current?.abort();waveController.current=null;cancelAnimationFrame(timingRAF.current);for(const p of pending.current.values())p.controller.abort();pending.current.clear();for(const p of externalWarm.current.values())p.controller.abort();externalWarm.current.clear();externalGeneration.current.clear();channel.current?.close();window.removeEventListener('fd-library-changed',changed);window.removeEventListener('focus',changed);window.removeEventListener("online",online);window.removeEventListener("offline",offline);window.removeEventListener("pagehide",savePage);window.removeEventListener("pageshow",showPage);document.removeEventListener("visibilitychange",visible);navigator.mediaDevices?.removeEventListener?.("devicechange",deviceChange);if(audio.current)stopSource(audio.current);else stopSource(a);releaseURL();closeGraph();if(m){m.metadata=null;m.playbackState="none";for(const action of ["play","pause","stop","previoustrack","nexttrack","seekto","seekbackward","seekforward"] as MediaSessionAction[])try{m.setActionHandler(action,null)}catch{}}update({track:null,queue:[],shuffleOrder:null,analyser:null,paused:true,expanded:false,position:0,duration:0,openDiagnostics:noop,recoverSound:noop,playTrack:noop,continueTrack:noop,setWaveOptions:noop,pause:noop,toggle:noop,seek:noop,next:noop,prev:noop,like:noop,dislike:noop,openLocal:noop})}
 },[]);
 useEffect(()=>{if(history)void loadHistory()},[history]);
 useEffect(()=>{if(!mounted.current)return;persist();warm()},[s.track?.id,s.queue,s.repeatMode,s.context,s.volume]);
 useEffect(()=>{void publishConnect(true)},[s.track?.id,s.paused,s.busy]);
 useEffect(()=>{if(!mounted.current)return;const timer=setInterval(()=>{if(dirty.current&&performance.now()-lastPersistAt.current>=4000)persist();if(historyBuffer.current.length)void drainHistory();void publishConnect()},1000);const enable=setInterval(()=>void checkConnect(),15000);return()=>{clearInterval(timer);clearInterval(enable)}},[]);
 useEffect(()=>{const fn=(e:KeyboardEvent)=>{const target=e.target as HTMLElement|null;if(target?.closest("input,textarea,select,button,[contenteditable=true]")||e.metaKey||e.ctrlKey||e.altKey||e.repeat)return;const v=usePlayer.getState();if(e.code==="Space"){e.preventDefault();v.toggle()}else if(e.key==="ArrowRight"&&e.shiftKey){e.preventDefault();v.next()}else if(e.key==="ArrowLeft"&&e.shiftKey){e.preventDefault();v.prev()}else if(e.key==="ArrowRight"){e.preventDefault();v.seek(v.position+5)}else if(e.key==="ArrowLeft"){e.preventDefault();v.seek(v.position-5)}};document.addEventListener("keydown",fn);return()=>document.removeEventListener("keydown",fn)},[]);
 useEffect(()=>{const m=navigator.mediaSession;if(!m)return;if(!s.track){m.metadata=null;m.playbackState="none";return}let artwork:MediaImage[]=[];if(s.track.cover)try{artwork=[{src:safe(s.track.cover)}]}catch{};if(typeof MediaMetadata!=="undefined")try{m.metadata=new MediaMetadata({title:s.track.title,artist:s.track.artist,artwork})}catch{};},[s.track?.id,s.track?.title,s.track?.artist,s.track?.cover]);
 useEffect(()=>{if(!s.expanded){setMenu(false);return}const fn=(e:KeyboardEvent)=>{if(e.key==="Escape"){if(menu){e.stopImmediatePropagation();setMenu(false)}else s.closeFull()}};document.addEventListener("keydown",fn);return()=>document.removeEventListener("keydown",fn)},[s.expanded,menu]);
 useEffect(()=>{if(!mobileMenu)return;const fn=(e:KeyboardEvent)=>{if(e.key==="Escape")setMobileMenu(false)};document.addEventListener("keydown",fn);return()=>document.removeEventListener("keydown",fn)},[mobileMenu]);
 useEffect(()=>{if(!mobileActionSheets)setMobileMenu(false)},[mobileActionSheets]);
 async function save(){if(!eq||!access)return;try{setEq(await api<Eq>("equalizer",u.csrf,{...eq,presets:name.trim()?{...eq.presets,[name.trim()]:eq.gains}:eq.presets},"PUT"));rename("");setEqMessage("Сохранено");emitEvent(["account"])}catch{setEqMessage("Не удалось сохранить настройки")}}
 function volumeTo(volume:number){if(ios||!Number.isFinite(volume))return;volume=Math.min(1,Math.max(0,volume));dirty.current=true;update({volume});cancelAnimationFrame(volumeRAF.current);const a=audio.current;if(!a)return;const from=a.volume,start=performance.now();const raf=()=>{if(a!==audio.current)return;const fraction=Math.min(1,(performance.now()-start)/100);try{a.volume=from+(volume-from)*fraction}catch{return}if(fraction<1)volumeRAF.current=requestAnimationFrame(raf)};volumeRAF.current=requestAnimationFrame(raf)}
 function eqButton(){if(access)show(!open);else{s.closeFull();nav("/premium")}}
 const swipeTrack=(dir:SwipeDirection)=>{
  const v=usePlayer.getState(),i=v.queue.findIndex(t=>t.id===v.track?.id);
  if(!v.track||v.busy||i<0)return;
  // At an ordinary queue edge a swipe is a no-op, not an unexpected pause.
  if(dir<0&&i===0&&(v.repeatMode!=="queue"||v.context==="wave"))return;
  if(dir>0&&i===v.queue.length-1&&v.context!=="wave"&&v.repeatMode!=="queue")return;
  if(v.queue.length===1&&v.context!=="wave")return;
  void move(dir);
 };
 const neighbor=(dir:SwipeDirection)=>{const i=s.queue.findIndex(t=>t.id===s.track?.id);if(i<0||s.busy||s.queue.length<2)return null;const n=i+dir;const t=n>=0&&n<s.queue.length?s.queue[n]:s.repeatMode==="queue"&&s.context!=="wave"?s.queue[(n+s.queue.length)%s.queue.length]:null;if(!t)return null;const prepared=cache.current.get(t.id);return {...t,cover:prepared&&valid(prepared.value,prepared.at)?prepared.value.track.cover||t.cover:t.cover}};
 const miniSwipe=useTrackSwipe(mobileActionSheets,s.track?.id,swipeTrack,()=>setMobileMenu(true),{track:s.track,neighbor,selector:".fd-song"});
 const fullSwipe=useTrackSwipe(mobileActionSheets,s.track?.id,dir=>{showText(false);swipeTrack(dir)},undefined,{track:s.track,neighbor});
 useEffect(()=>subscribeOffline(()=>{const active=offlinePlaying.current,a=audio.current;if(!active||!a)return;const item=cachedOffline(user.current.id,active.id);if(item?.grant.sha256===active.sha256)return;pause();stopSource(a);releaseURL();update({error:"Офлайн-разрешение недействительно",paused:true,busy:false})}),[]);
 const actionSheet=(kind:"mini"|"full")=><PlayerActionSheet
   kind={kind} track={s.track} admin={u.rights.admin===true} busy={s.busy}
   ios={ios} equalizerAvailable={access} repeatMode={s.repeatMode} textMode={textMode}
   hasLyrics={s.lyrics.length>0} volume={s.volume} extras={<OfflineTrackControls uid={u.id} track={s.track} premium={u.rights.premium_active&&u.rights.available.offline_playback===true} download={u.rights.available.download_track===true}/>}
   onClose={()=>kind==="mini"?setMobileMenu(false):setMenu(false)}
   onQueue={()=>setQueueOpen(true)} onHistory={()=>showHistory(true)}
   onLyrics={()=>showText(!textMode)}
   onRepeat={()=>{const mode:RepeatMode=s.repeatMode==="off"?"track":s.repeatMode==="track"?"queue":"off";update({repeatMode:mode,repeat:mode!=="off"})}}
   onEqualizer={eqButton} onVolume={volumeTo} onDiagnostics={openDiagnostics} onRecover={quickRecover}/>;
 const coverStyle=(cover:string|null|undefined)=>cover?{backgroundImage:"url("+JSON.stringify(cover)+")"}:undefined;
 const art=coverStyle(s.track?.cover),miniTrack=miniSwipe.preview?.from??s.track,miniArt=coverStyle(miniTrack?.cover);
 const previewBase=(dir:SwipeDirection)=>({"--fd-preview-base":dir===1?"100%":"-100%"} as CSSProperties);
 const seekbar=(full=false)=><div className={"fd-seek"+(full?" fd-full-seek":"")}><time>{fmt(s.position)}</time><input aria-label="Перемотка" type="range" min={0} max={s.duration||1} step=".1" value={Math.min(s.position,s.duration||1)} disabled={!s.track||s.duration<=0} onChange={e=>s.seek(+e.target.value)} style={{"--played":(s.duration?s.position/s.duration*100:0)+"%"} as CSSProperties}/><time>{s.duration>0?fmt(s.duration):"--:--"}</time></div>;
 const transport=(full=false)=><div className="fd-transport"><button aria-label="Дизлайк" aria-pressed={!!s.track&&s.disliked.includes(s.track.id)} disabled={!s.track} onClick={s.dislike}><ThumbsDown/></button><button aria-label="Предыдущий трек" disabled={!s.track} onClick={s.prev}><SkipBack fill="currentColor"/></button><button className="fd-play" aria-label="Воспроизведение" disabled={!s.track} onClick={s.toggle}>{s.paused&&!s.busy?<Play fill="currentColor"/>:<Pause fill="currentColor"/>}</button><button aria-label="Следующий трек" disabled={!s.track} onClick={s.next}><SkipForward fill="currentColor"/></button><button aria-label="Лайк" aria-pressed={!!s.track?.liked} disabled={!s.track||s.track.id<0} onClick={s.like}><Heart fill={s.track?.liked?"currentColor":"none"}/></button>{full&&<button aria-label="Повтор" aria-pressed={s.repeat} onClick={()=>{dirty.current=true;const mode:RepeatMode=s.repeatMode==="off"?"track":s.repeatMode==="track"?"queue":"off";update({repeatMode:mode,repeat:mode!=="off"})}}>{s.repeatMode==="track"?<Repeat1/>:<Repeat/>}</button>}</div>;
 let activeLine=-1;s.lyrics.forEach((line,i)=>{if(line.time<=s.position+.035)activeLine=i});
 const activeRef=useRef<HTMLButtonElement>(null);
 useEffect(()=>{const row=activeRef.current,list=row?.closest<HTMLElement>(".fd-lines");if(s.expanded&&textMode&&row&&list&&Date.now()>manualLyricsUntil.current){const top=row.getBoundingClientRect().top-list.getBoundingClientRect().top+list.scrollTop-(list.clientHeight-row.clientHeight)/2;list.scrollTo({top,behavior:"smooth"})}},[activeLine,s.expanded,textMode]);
 return <>
 <output hidden data-testid="playback-diagnostics">{JSON.stringify(s.diagnostics)}</output>
 <audio key={audioKey} ref={audio} preload="metadata"
  onPlay={e=>{if(isCurrent(e.currentTarget)&&desiredPlaying.current&&!e.currentTarget.paused){setPhase("starting");log("play");update({paused:false})}}}
  onPlaying={e=>{const a=e.currentTarget,cur=usePlayer.getState();if(!isCurrent(a)||a.paused||a.readyState<2)return;if(!desiredPlaying.current&&systemInterrupted.current){desiredPlaying.current=true;systemInterrupted.current=false}if(!desiredPlaying.current)return;sourceArmed.current=true;sourceStarted.current=true;if(!a.ended&&Number.isFinite(a.duration)&&a.currentTime<a.duration-.05)endedGeneration.current=-1;clearStall();setPhase("playing");lastProgress.current=a.currentTime;lastProgressAt.current=performance.now();update({paused:false,error:""});refreshMediaControls(a);reconnect.current=false;dirty.current=true;if(cur.diagnostics?.playing===undefined){const entries=performance.getEntriesByName(a.currentSrc).filter(x=>x.entryType==="resource") as PerformanceResourceTiming[];const last=entries.at(-1),now=performance.now();lastStart.current=cur.diagnostics?finite(now-cur.diagnostics.started):null;transitions.current++;timing({playing:now,ttfbMs:last&&last.responseStart>0?last.responseStart-last.requestStart:undefined});if(!document.hidden)startDiagnostic(a);publishDiagnostic()}log("playing",undefined,true);warm();sendHistory("playing",a.currentTime);if(cur.track)update({recent:[cur.track,...cur.recent.filter(x=>x.id!==cur.track?.id)].slice(0,30)})}}
  onCanPlay={e=>{if(!isCurrent(e.currentTarget))return;if(e.currentTarget.readyState>=2)syncMetadata(e.currentTarget);log("canplay");if(usePlayer.getState().diagnostics?.canPlay===undefined)timing({canPlay:performance.now()})}}
  onPause={e=>{const a=e.currentTarget;if(!isCurrent(a)||!a.paused)return;
    clearStall();log("pause",undefined,true);
    // Natural completion is part of continuous playback. Do not send an
    // artificial pause to the OS before the next source is selected.
    if(a.ended&&desiredPlaying.current&&autoCanContinue())return;
    if(!a.ended&&!a.seeking&&desiredPlaying.current&&sourceStarted.current)interrupted(a);
    else {setPhase(a.ended?"ended":desiredPlaying.current?"interrupted":"paused");update({paused:true});if(navigator.mediaSession)try{navigator.mediaSession.playbackState="paused"}catch{}}
    publishMediaPosition(a,true);const p=activePlay.current;if(p?.started&&a.currentTime>p.progress){p.progress=a.currentTime;sendHistory("progress",a.currentTime)}persist()}}
  onTimeUpdate={e=>{const a=e.currentTarget;if(offlinePlaying.current&&!cachedOffline(user.current.id,offlinePlaying.current.id)){pause();stopSource(a);releaseURL();update({error:"Офлайн-разрешение недействительно"});return;}if(!isCurrent(a))return;if(resumeTarget.current!==null)syncMetadata(a);if(Math.abs(a.currentTime-lastProgress.current)>.05){
      lastProgress.current=a.currentTime;lastProgressAt.current=performance.now();
      if(a.readyState>=1&&Number.isFinite(a.duration))sourceArmed.current=true;
      if(!a.paused&&systemInterrupted.current){desiredPlaying.current=true;systemInterrupted.current=false}
      if(!a.paused&&desiredPlaying.current){
        sourceStarted.current=true;
        if(!a.ended&&Number.isFinite(a.duration)&&a.currentTime<a.duration-.05)endedGeneration.current=-1;
        if(phase.current==="buffering"||phase.current==="starting"||phase.current==="interrupted"||usePlayer.getState().paused){
          clearStall();setPhase("playing");update({paused:false,error:""});refreshMediaControls(a);warm()
        }
      }
    }
    if(a.paused&&!a.ended&&!a.seeking&&desiredPlaying.current&&sourceStarted.current)interrupted(a);
    warmNearEnd(a);dirty.current=true;update({position:a.currentTime});const p=activePlay.current;if(p?.started&&Math.abs(a.currentTime-p.progress)>=10){p.progress=a.currentTime;sendHistory("progress",a.currentTime)}publishMediaPosition(a);const now=performance.now();if(!document.hidden&&now-lastSample.current>=5000){lastSample.current=now;log("sample",undefined,true)}}}
  onLoadedMetadata={e=>{const a=e.currentTarget;if(!isCurrent(a)||a.readyState<1)return;syncMetadata(a);timing({loadedMetadata:performance.now()});log("loadedmetadata",undefined,true);refreshMediaControls(a)}}
  onDurationChange={e=>{syncMetadata(e.currentTarget);publishMediaPosition(e.currentTarget,true)}}
  onSeeking={e=>{if(isCurrent(e.currentTarget)){setPhase("seeking");log("seeking")}}}
  onSeeked={e=>{const a=e.currentTarget;if(isCurrent(a)){if(a.paused&&!a.ended&&desiredPlaying.current&&sourceStarted.current)interrupted(a);else setPhase(a.paused?"paused":"playing");log("seeked");publishMediaPosition(a,true)}}}
  onRateChange={e=>publishMediaPosition(e.currentTarget,true)}
  onEnded={e=>{const a=e.currentTarget,gen=generation.current;if(!isCurrent(a)||!sourceArmed.current||!a.ended||endedGeneration.current===gen||!desiredPlaying.current)return;endedGeneration.current=gen;clearStall();setPhase("ended");log("ended",undefined,true);sendHistory("ended",a.currentTime);const v=usePlayer.getState();if(v.repeatMode==="track"&&v.track){activePlay.current={id:crypto.randomUUID(),track:v.track.id,context:v.context,started:false,progress:0};seek(0);void play()}else void move(1,true)}}
  onWaiting={e=>{if(!isCurrent(e.currentTarget))return;const t=usePlayer.getState().diagnostics;if(t)timing({stalls:(t.stalls||0)+1});markStall(e.currentTarget,"waiting")}}
  onStalled={e=>markStall(e.currentTarget,"stalled")}
  onAbort={e=>{if(isCurrent(e.currentTarget))log("abort")}}
  onEmptied={e=>{if(e.currentTarget===audio.current)log("emptied")}}
  onSuspend={e=>{if(isCurrent(e.currentTarget))log("suspend")}}
  onVolumeChange={e=>{if(isCurrent(e.currentTarget))log("volumechange",undefined,true)}}
  onError={e=>{const a=e.currentTarget;if((!isCurrent(a)&&!(!a.currentSrc&&isCurrent(a,true)))||!desiredPlaying.current||!a.error)return;const v=usePlayer.getState(),code=!navigator.onLine?"offline":("media_"+(a.error.code||0));timing({errorType:code});lastError.current=code;log("error",code,true);publishDiagnostic(!navigator.onLine?"network":a.error.code===3?"decode":"stream");if(!navigator.onLine){reconnect.current=true;setPhase("interrupted");update({error:"Нет подключения к сети",paused:true,busy:false})}else if(v.track&&v.track.id>=0)recover(false,"refresh");else {setPhase("error");desiredPlaying.current=false;update({error:"Не удалось загрузить трек",paused:true,busy:false})}}}/>

 <footer {...(mobileActionSheets?miniSwipe.bindings:{})} className={"fd-player"+(s.track?" has-track":"")}>
 <div className="fd-song"><button className="fd-cover" aria-label="Открыть расширенный плеер" onClick={s.openFull} style={miniArt}>{!miniTrack?.cover&&<Music2/>}</button><div className="fd-songmeta"><button className="fd-songmeta-open" onClick={s.openFull} aria-label="Открыть плеер" disabled={!s.track}><b title={miniTrack?.title}>{miniTrack?.title||"Открыть аудио"}</b><small>{miniTrack?.artist||" "}</small></button></div>{miniSwipe.preview&&<div className="fd-swipe-mini-next" aria-hidden="true" style={previewBase(miniSwipe.preview.dir)}><span className="fd-swipe-mini-art" style={coverStyle(miniSwipe.preview.to.cover)}>{!miniSwipe.preview.to.cover&&<Music2 size={20}/>}</span><span className="fd-swipe-mini-text"><b>{miniSwipe.preview.to.title}</b><small>{miniSwipe.preview.to.artist}</small></span></div>}{import.meta.env.MODE!=="staging"&&<label className="fd-pick" title="Открыть аудиофайл"><FolderOpen size={18}/><input ref={fileInput} data-testid="local-audio" hidden type="file" accept="audio/*" onChange={e=>{if(e.target.files?.[0])local(e.target.files[0]);e.target.value=""}}/></label>}</div>
 <div className="fd-maincontrols">{transport()}{seekbar()}</div>
 <div className="fd-tools"><button aria-label="Эквалайзер" onClick={eqButton}><SlidersHorizontal/>{!access&&<small>Premium</small>}</button><button aria-label="История" onClick={()=>showHistory(!history)}><History/></button><button aria-label="Очередь" onClick={()=>setQueueOpen(!queueOpen)}><ListMusic/></button><button aria-label="Расширенный плеер" onClick={s.openFull}><Maximize2/></button></div>
 {s.track&&<button className="fd-mobile-player-menu" aria-label="Действия воспроизведения" aria-haspopup="dialog" aria-expanded={mobileMenu} onClick={()=>setMobileMenu(!mobileMenu)}><MoreHorizontal/></button>}
 </footer>
 {mobileMenu&&mobileActionSheets&&actionSheet("mini")}
 {s.error&&<div role="status" className="fd-error">{s.error}</div>}
 {history&&<section className="fd-history"><button aria-label="Закрыть" onClick={()=>showHistory(false)}><X/></button><h3>История</h3><div className="fd-history-options"><label><input type="checkbox" checked={historyPrivacy} onChange={async e=>{try{const p=await api<{enabled:boolean}>("data/history/privacy",u.csrf,{enabled:e.target.checked},"PUT");setHistoryPrivacy(p.enabled);historyEnabled.current=p.enabled;if(!p.enabled)historyBuffer.current=[];emitEvent(["history"])}catch{setHistoryError("Не удалось изменить настройку")}}}/> Сохранять историю</label><button onClick={async()=>{if(!confirm("Очистить историю прослушиваний?"))return;try{historyBuffer.current=[];await api("data/history?confirm=true",u.csrf,{},"DELETE");void loadHistory();emitEvent(["history"])}catch{setHistoryError("Не удалось очистить историю")}}}>Очистить</button></div>{(["today","yesterday","earlier"] as const).map(group=>{const rows=historyRows.filter(x=>x.group===group);return rows.length?<div key={group}><h4>{{today:"Сегодня",yesterday:"Вчера",earlier:"Ранее"}[group]}</h4>{rows.map(row=><div className="fd-history-row" key={row.play_id}><button onClick={()=>s.playTrack(row.track,[row.track],"library")}><span>{row.track.title}<small>{row.track.artist} · {fmt(row.position)} · {new Date(row.started_at*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"})}</small></span></button><button aria-label="Удалить запись" onClick={async()=>{try{await api("data/history/"+row.play_id,u.csrf,{},"DELETE");void loadHistory();emitEvent(["history"])}catch{setHistoryError("Не удалось удалить запись")}}}><Trash2 size={16}/></button></div>)}</div>:null})}{!historyRows.length&&<p>Пока нет прослушиваний</p>}{historyRows.length<historyTotal&&<button onClick={()=>void loadHistory(historyRows.length)}>Ещё</button>}<p role="status">{historyError}</p></section>}
 {queueOpen&&<section className="fd-history fd-queue"><button aria-label="Закрыть" onClick={()=>setQueueOpen(false)}><X/></button><h3>Очередь</h3><div className="fd-history-options">{["playlist","album","favorites"].includes(s.context)&&<button aria-label="Перемешать" aria-pressed={!!s.shuffleOrder} onClick={s.shuffle}><Shuffle/></button>}<button onClick={s.clearQueue}>Очистить будущие</button><button onClick={()=>{const mode:RepeatMode=s.repeatMode==="off"?"track":s.repeatMode==="track"?"queue":"off";update({repeatMode:mode,repeat:mode!=="off"})}}>Повтор: {{off:"нет",track:"трек",queue:"очередь"}[s.repeatMode]}</button></div>{s.queue.map((track,i)=><div className="fd-history-row" key={track.id}><button aria-current={track.id===s.track?.id} onClick={()=>s.playTrack(track,s.queue,s.context)}>{track.title}</button><button aria-label="Выше" disabled={i===0} onClick={()=>s.reorder(i,i-1)}><ArrowUp size={16}/></button><button aria-label="Ниже" disabled={i===s.queue.length-1} onClick={()=>s.reorder(i,i+1)}><ArrowDown size={16}/></button><button aria-label="Удалить из очереди" disabled={track.id===s.track?.id} onClick={()=>s.remove(track.id)}><X size={16}/></button></div>)}</section>}
 {(s.expanded||fullPresent)&&<div {...fullDismiss} role="dialog" aria-modal={s.expanded?true:undefined} aria-hidden={!s.expanded?true:undefined} inert={!s.expanded} aria-label="Расширенный плеер" className={"fd-full"+(s.expanded?"":" fd-full-exiting")}><div className="fd-fullbg" style={art}/><div className="fd-fullbody"><span className="fd-caption">СЕЙЧАС ИГРАЕТ</span><button className="fd-close" aria-label="Закрыть" onClick={s.closeFull}><X/></button>
 <div className="fd-left">{textMode&&s.lyrics.length?<div className="fd-lines" onWheel={()=>{manualLyricsUntil.current=Date.now()+5000}} onTouchMove={()=>{manualLyricsUntil.current=Date.now()+5000}} onPointerDown={()=>{manualLyricsUntil.current=Date.now()+5000}}>{s.lyrics.map((line,i)=><button key={i} ref={i===activeLine?activeRef:null} className={i===activeLine?"current":""} onClick={()=>{manualLyricsUntil.current=0;s.seek(line.time)}}>{line.text}</button>)}</div>:<div {...(mobileActionSheets?fullSwipe.bindings:{})} className="fd-large" style={art}>{fullSwipe.preview?<><div className="fd-swipe-art-current" aria-hidden="true" style={coverStyle(fullSwipe.preview.from.cover)}>{!fullSwipe.preview.from.cover&&<Music2/>}</div><div className="fd-swipe-art-next" data-direction={fullSwipe.preview.dir} aria-hidden="true" style={{...coverStyle(fullSwipe.preview.to.cover),...previewBase(fullSwipe.preview.dir)}}>{!fullSwipe.preview.to.cover&&<Music2/>}<span>{fullSwipe.preview.to.title}</span></div></>:!s.track?.cover&&<Music2/>}</div>}</div>
 <div className="fd-right"><div className="fd-meta"><div><h2>{s.track?.title||"Моя волна"}</h2><button className="fd-artist" onClick={()=>{s.closeFull();s.track?.artist&&nav("/artist/"+encodeURIComponent(s.track.artist))}}>{s.track?.artist}</button></div><button aria-label="Лайк" onClick={s.like} aria-pressed={!!s.track?.liked}><Heart fill={s.track?.liked?"currentColor":"none"}/></button><button aria-label="Дополнительные действия" aria-haspopup="dialog" aria-expanded={menu} onClick={()=>setMenu(!menu)}><MoreHorizontal/></button></div>{seekbar(true)}{transport(true)}<div className="fd-fpextras"><button aria-label="Текст" aria-pressed={textMode} onClick={()=>showText(!textMode)}><Mic2/></button><button aria-label="Эквалайзер" onClick={eqButton}><SlidersHorizontal/>{!access&&<small>Premium</small>}</button></div>{mobileActionSheets&&<><div className="fd-mobile-extra-actions" aria-label="Дополнительные кнопки плеера"><button aria-label={"Повтор: "+({off:"нет",track:"трек",queue:"очередь"}[s.repeatMode])} aria-pressed={s.repeatMode!=="off"} onClick={()=>{dirty.current=true;const mode:RepeatMode=s.repeatMode==="off"?"track":s.repeatMode==="track"?"queue":"off";update({repeatMode:mode,repeat:mode!=="off"})}}>{s.repeatMode==="track"?<Repeat1/>:<Repeat/>}<span>Повтор</span></button><button aria-label="Текст песни" aria-pressed={textMode&&s.lyrics.length>0} disabled={!s.lyrics.length} title={!s.lyrics.length?"Текст недоступен":undefined} onClick={()=>showText(!textMode)}><Mic2/><span>Текст</span></button><button aria-label="Перемешать" aria-pressed={!!s.shuffleOrder} disabled={!["playlist","album","favorites"].includes(s.context)||s.queue.length<2} title={!["playlist","album","favorites"].includes(s.context)?"Доступно в плейлистах, альбомах и любимых треках":undefined} onClick={s.shuffle}><Shuffle/><span>Перемешать</span></button></div>{s.track&&<TrackWaveTeaser track={s.track} active={s.expanded}/>}</>}</div>
 {menu&&mobileActionSheets&&actionSheet("full")}
 {menu&&!mobileActionSheets&&<><div className="fd-menu-scrim" onClick={()=>setMenu(false)}/><div className="fd-menu" role="dialog" aria-modal="true" aria-label="Дополнительные действия"><OfflineTrackControls uid={u.id} track={s.track} premium={u.rights.premium_active&&u.rights.available.offline_playback===true} download={u.rights.available.download_track===true}/><button onClick={()=>{setMenu(false);setQueueOpen(true)}}>Очередь</button><button onClick={()=>{setMenu(false);showHistory(true)}}>История</button><button onClick={()=>{setMenu(false);showText(!textMode)}}>Текст песни</button><button onClick={()=>{const mode:RepeatMode=s.repeatMode==="off"?"track":s.repeatMode==="track"?"queue":"off";update({repeatMode:mode,repeat:mode!=="off"})}}>Повтор: {{off:"нет",track:"трек",queue:"очередь"}[s.repeatMode]}</button>{u.rights.admin===true&&<><button onClick={openDiagnostics}>Диагностика воспроизведения</button><button onClick={quickRecover} disabled={s.busy||!s.track}>Восстановить звук</button></>}<button aria-label="Эквалайзер" onClick={eqButton}><SlidersHorizontal/> Эквалайзер {!access&&"Premium"}</button>{ios?<span>Громкость регулируется на устройстве</span>:<label><Volume2/><input aria-label="Громкость" type="range" min={0} max={1} step=".01" value={s.volume} onChange={e=>volumeTo(+e.target.value)}/></label>}</div></>}
 </div></div>}
 {open&&access&&<section className="fd-eq"><button aria-label="Закрыть" onClick={()=>show(false)}><X/></button><h3>Эквалайзер</h3>{ios&&<><p>На iPhone/iPad по умолчанию используется системное воспроизведение. Обработка эквалайзером может прерывать звук в фоне.</p><button disabled={s.busy||!eq} onClick={toggleIosEQ}>{iosEQ?"Вернуться к системному воспроизведению":"Включить обработку звука"}</button></>}{eq?<><label>Включён <input type="checkbox" checked={eq.enabled} onChange={e=>{setEq({...eq,enabled:e.target.checked});if(ios&&!e.target.checked&&iosEQWanted.current){iosEQWanted.current=false;setIosEQ(false);log("eq_off");switchToNative()}}}/></label>{bands.map((f,i)=><label key={f}>{f} Гц<input type="range" min="-12" max="12" value={eq.gains[i]} onChange={e=>setEq({...eq,gains:eq.gains.map((n,j)=>j===i?+e.target.value:n)})}/>{eq.gains[i]}</label>)}{Object.entries(eq.presets).map(([key,gains])=><button key={key} onClick={()=>setEq({...eq,gains})}>{key}</button>)}<input placeholder="Название пресета" value={name} maxLength={32} onChange={e=>rename(e.target.value)}/><button className="primary" onClick={save}>Сохранить</button></>:<p>Настройки недоступны</p>}<p role="status">{eqMessage}</p></section>}
 {diagnosticsOpen&&u.rights.admin===true&&<PlaybackDiagnostics journal={journal.current!} snapshot={snapshot} onReport={recordLoss} onRecover={()=>recover(true)} onClose={()=>setDiagnosticsOpen(false)} iosBass={iosBassAllowed?{enabled:iosBass,toggle:toggleIosBass,disabled:s.busy}:undefined}/>}
 </>;
}
