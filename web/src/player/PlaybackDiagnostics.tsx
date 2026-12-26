import { useEffect, useState } from "react";
import { X, Download, Clipboard, RefreshCw, AlertTriangle } from "lucide-react";
import "./diagnostics.css";
import { pwaVersionSnapshot } from "../pwa/identity";

export type PlaybackPhase = "idle" | "preparing" | "loading" | "starting" | "playing" | "buffering" | "seeking" | "paused" | "interrupted" | "recovering" | "ended" | "error";
export type DiagnosticEvent = "select"|"prepare"|"source"|"play_request"|"play_resolved"|"play_rejected"|"play"|"loadedmetadata"|"canplay"|"playing"|"pause"|"waiting"|"stalled"|"ended"|"error"|"visibility"|"pagehide"|"pageshow"|"eq_on"|"eq_off"|"media_session"|"auto_next"|"manual_next"|"recover"|"recovery_limit"|"offline"|"online"|"abort"|"emptied"|"suspend"|"seeking"|"seeked"|"volumechange"|"audio_context"|"sound_loss"|"sample";
export type AudioSnapshot = {
  operation:number; phase:PlaybackPhase; engine:"native"|"web-audio"; contextState:string|null; eq:boolean;
  desiredPlaying:boolean; readyState:number|null; networkState:number|null; paused:boolean|null; ended:boolean|null;
  muted:boolean|null; defaultMuted:boolean|null; volume:number|null; playbackRate:number|null; position:number|null;
  duration:number|null; bufferedAhead:number|null; seekableEnd:number|null; sourceMatches:boolean; audioElements:number;
  mediaError:number|null; visibility:string; online:boolean; networkType:string|null; mode:"pwa"|"browser"; platform:"ios"|"android"|"desktop";
  transitions:number; recoveryAttempts:number; lastStartMs:number|null; lastError:string|null;
};
export type PlaybackJournalEntry = {ms:number;event:DiagnosticEvent;operation:number;phase:PlaybackPhase;detail?:number|string;sample?:AudioSnapshot};
export type DiagnosticReport = {schema:1; kind:"owner-playback-diagnostics"; version:{frontend:string;server:string;worker:string}; soundReported:boolean; snapshot:AudioSnapshot; events:PlaybackJournalEntry[]; viewport?:Record<string,number|null>; limitation:string};
const LIMIT=120;
const categories=new Set(["offline","prepare_failed","external_unavailable","play_failed","abort","not_allowed","not_supported","media_1","media_2","media_3","media_4","context_interrupted","system_pause","manual","waiting","stalled","network","refresh","native_reset","pause","resume","ready","hidden","visible","enabled","disabled","running","suspended","closed","interrupted","unknown"]);
export function safeDetail(detail:unknown):number|string|undefined {
  if(typeof detail==="number"&&Number.isFinite(detail))return Math.min(1e9,Math.max(-1e9,Math.round(detail)));
  return typeof detail==="string"&&categories.has(detail)?detail:undefined;
}
export class PlaybackJournal {
  private start=performance.now();
  private entries:PlaybackJournalEntry[]=[];
  captured:DiagnosticReport|null=null;
  record(event:DiagnosticEvent, snapshot:AudioSnapshot, detail?:unknown, includeSample=false){
    const row:PlaybackJournalEntry={ms:Math.max(0,Math.round(performance.now()-this.start)),event,operation:snapshot.operation,phase:snapshot.phase};
    const safe=safeDetail(detail);if(safe!==undefined)row.detail=safe;
    if(includeSample)row.sample=snapshot;
    this.entries.push(row);if(this.entries.length>LIMIT)this.entries.splice(0,this.entries.length-LIMIT);
  }
  read(){return this.entries.slice()}
  clear(){this.entries=[];this.captured=null;this.start=performance.now()}
}
export const finite=(v:number|undefined|null)=>typeof v==="number"&&Number.isFinite(v)?Math.round(v*100)/100:null;
export function bufferAhead(a:HTMLAudioElement|null){
  if(!a)return null;
  try { for(let i=0;i<a.buffered.length;i++){if(a.buffered.start(i)<=a.currentTime+.05&&a.buffered.end(i)>=a.currentTime)return finite(Math.max(0,a.buffered.end(i)-a.currentTime))}return 0 }catch{return null}
}
export function displayMode(){return matchMedia("(display-mode: standalone)").matches||(navigator as Navigator&{standalone?:boolean}).standalone===true?"pwa":"browser"}
export function networkType(){
  const connection=(navigator as Navigator&{connection?:{effectiveType?:string}}).connection;
  const type=connection?.effectiveType;return type&&["slow-2g","2g","3g","4g"].includes(type)?type:null;
}
function diagnosticVersion(){
  const v=pwaVersionSnapshot();
  return {frontend:v.frontendEntry||"local-dev",server:v.serverBuild||"не проверено",worker:v.serviceWorker};
}
function viewportNumbers():Record<string,number|null>|undefined{try{const raw=document.querySelector<HTMLElement>(".shell")?.dataset.fdViewport;if(!raw)return undefined;const parsed=JSON.parse(raw);const result:Record<string,number|null>={};for(const k of ["screenHeight","screenWidth","innerHeight","clientHeight","visualHeight","offsetTop","scale","safeTop","safeBottom","reserved","visible"]){const v=parsed[k];result[k]=typeof v==="number"&&Number.isFinite(v)?v:null}const nav=document.querySelector<HTMLElement>(".fd-tide-nav");const b=nav?.getBoundingClientRect();result.dockBottom=b&&b.height>0?Math.round(b.bottom*100)/100:null;return result}catch{return undefined}}
const help="Состояние браузера и буфер не подтверждают звук на динамике, Bluetooth или CarPlay.";
export function makePlaybackReport(journal:PlaybackJournal,snapshot:AudioSnapshot,soundReported:boolean):DiagnosticReport{
  return {schema:1,kind:"owner-playback-diagnostics",version:diagnosticVersion(),soundReported,snapshot,events:journal.read(),viewport:viewportNumbers(),limitation:help};
}
const phaseNames:Record<PlaybackPhase,string>={idle:"Нет трека",preparing:"Подготовка",loading:"Загрузка",starting:"Запуск",playing:"Воспроизведение",buffering:"Буферизация",seeking:"Перемотка",paused:"Пауза",interrupted:"Системное прерывание",recovering:"Восстановление",ended:"Завершено",error:"Ошибка"};
function reportDownload(report:DiagnosticReport){
  const url=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
  const link=document.createElement("a");link.href=url;link.download="freedom-playback-diagnostic.json";document.body.append(link);link.click();link.remove();window.setTimeout(()=>URL.revokeObjectURL(url),2000);
}
export function PlaybackDiagnostics({journal,snapshot,onReport,onRecover,onClose,iosBass}:{journal:PlaybackJournal;snapshot:()=>AudioSnapshot;onReport:()=>void;onRecover:()=>void;onClose:()=>void;iosBass?:{enabled:boolean;toggle:()=>void;disabled:boolean}}){
  const [state,setState]=useState(snapshot),[events,setEvents]=useState(()=>journal.read());
  const [version,setVersion]=useState(diagnosticVersion);
  const [report,setReport]=useState<DiagnosticReport|null>(()=>journal.captured),[status,setStatus]=useState("");
  useEffect(()=>{
    const previous=document.body.style.overflow;document.body.style.overflow="hidden";
    const read=()=>{if(!document.hidden){setState(snapshot());setEvents(journal.read());setVersion(diagnosticVersion())}};
    const close=(e:KeyboardEvent)=>{if(e.key==="Escape"){e.stopPropagation();onClose()}};
    const timer=window.setInterval(read,1000);document.addEventListener("visibilitychange",read);window.addEventListener("keydown",close,true);
    return()=>{document.body.style.overflow=previous;clearInterval(timer);document.removeEventListener("visibilitychange",read);window.removeEventListener("keydown",close,true)};

  },[]);
  const makeReport=(soundReported:boolean)=>makePlaybackReport(journal,snapshot(),soundReported);
  const capture=()=>{onReport();const captured=makeReport(true);journal.captured=captured;setReport(captured);setState(captured.snapshot);setEvents(captured.events);setStatus("Отчёт зафиксирован. Он не отправляется автоматически.")};
  const copy=async()=>{try{await navigator.clipboard.writeText(JSON.stringify(report||makeReport(false),null,2));setStatus("Отчёт скопирован")}catch{setStatus("Не удалось скопировать. Скачайте отчёт.")}};
  const value=(n:number|null)=>n===null?"—":String(n);const geometry=viewportNumbers();
  return <div className="fd-diagnostics-backdrop" onClick={e=>{if(e.target===e.currentTarget)onClose()}}>
    <section className="fd-playback-diagnostics" role="dialog" aria-modal="true" aria-label="Диагностика воспроизведения">
      <header><h2>Диагностика · Воспроизведение</h2><button aria-label="Закрыть диагностику" onClick={onClose}><X/></button></header>
      <p className="fd-diag-note">{help} Отчёт сохраняется только пока приложение открыто и не содержит названий треков, URL или данных аккаунта.</p>
      <div className="fd-diag-actions"><button onClick={capture}><AlertTriangle/> Пропал звук</button><button onClick={()=>{if(!report)capture();onRecover();setStatus("Запрошено восстановление. Снимок до него сохранён.");setState(snapshot())}}><RefreshCw/> Восстановить звук</button></div>
      {iosBass&&<div className="fd-diag-actions"><button aria-pressed={iosBass.enabled} disabled={iosBass.disabled} onClick={iosBass.toggle}>{iosBass.enabled?"Отключить реакцию баса iOS":"Включить реакцию баса iOS"}</button></div>}
      <dl>
        {geometry&&<><dt>Экран iPhone / видимая высота / учтённый отступ</dt><dd>{geometry.screenHeight} / {geometry.visible} / {geometry.reserved} px</dd></>}
        <dt>Приложение / сборка</dt><dd>{version.frontend}</dd><dt>Сервер</dt><dd>{version.server}</dd><dt>Service Worker</dt><dd>{version.worker}</dd>
        <dt>Режим / платформа</dt><dd>{state.mode} · {state.platform}</dd><dt>Движок / AudioContext</dt><dd>{state.engine} · {state.contextState||"—"}</dd>
        <dt>Эквалайзер</dt><dd>{state.eq?"Включён":"Выключен"}</dd><dt>Состояние</dt><dd>{phaseNames[state.phase]}</dd>
        <dt>Документ / сеть</dt><dd>{state.visibility} · {state.online?"online":"offline"} {state.networkType||""}</dd>
        <dt>Готовность / буфер</dt><dd>{value(state.readyState)} · {value(state.bufferedAhead)} с</dd><dt>Позиция / длительность</dt><dd>{value(state.position)} / {value(state.duration)} с</dd>
        <dt>Последнее событие</dt><dd>{events.at(-1)?.event||"—"}</dd><dt>Последняя ошибка</dt><dd>{state.lastError||"—"}</dd><dt>Время старта</dt><dd>{value(state.lastStartMs)} мс</dd>
        <dt>Переходы / восстановления</dt><dd>{state.transitions} / {state.recoveryAttempts}</dd>
      </dl>
      <div className="fd-diag-actions"><button onClick={()=>{reportDownload(report||makeReport(false));setStatus("Отчёт подготовлен")}}><Download/> Скачать отчёт</button><button onClick={()=>void copy()}><Clipboard/> Скопировать</button><button onClick={()=>{journal.clear();setEvents([]);setReport(null);setStatus("Журнал очищен")}}>Очистить</button></div>
      {status&&<p role="status">{status}</p>}{report&&<p>Запись жалобы сохранена до закрытия приложения или очистки журнала. Восстановление её не изменяет.</p>}
      <details><summary>Последние события ({events.length})</summary><ol>{events.slice(-18).reverse().map((e,i)=><li key={i}>{e.ms} мс · {e.event} · {e.phase}</li>)}</ol></details>
    </section>
  </div>
}
