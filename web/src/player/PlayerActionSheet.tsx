import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import { Activity, ChevronRight, History, ListMusic, Mic2, Music2, RefreshCw, Repeat, Repeat1, SlidersHorizontal, Volume2, X, type LucideIcon } from "lucide-react";
import "./player-action-sheet.css";

// Same viewport boundary as Shell; the desktop menu never uses this component.
const MOBILE_QUERY = "(max-width:740px), (max-width:950px) and (max-height:500px) and (orientation:landscape)";
export function useMobilePlayerActionSheets() {
  const [mobile, setMobile] = useState(() => matchMedia(MOBILE_QUERY).matches);
  useEffect(() => {
    const query = matchMedia(MOBILE_QUERY), update = () => setMobile(query.matches);
    query.addEventListener("change", update); update();
    return () => query.removeEventListener("change", update);
  }, []);
  return mobile;
}

type TrackPreview = { id: number; title: string; artist: string; cover: string | null };
type RepeatMode = "off" | "track" | "queue";
type Props = {
  kind: "mini" | "full";
  track: TrackPreview | null;
  admin: boolean;
  busy: boolean;
  ios: boolean;
  equalizerAvailable: boolean;
  repeatMode: RepeatMode;
  textMode: boolean;
  hasLyrics: boolean;
  volume: number;
  extras?: ReactNode;
  onClose: () => void;
  onQueue: () => void;
  onHistory: () => void;
  onLyrics: () => void;
  onRepeat: () => void;
  onEqualizer: () => void;
  onVolume: (volume: number) => void;
  onDiagnostics: () => void;
  onRecover: () => void;
};
const repeatNames: Record<RepeatMode, string> = { off: "нет", track: "трек", queue: "очередь" };
const repeatValues: Record<RepeatMode, string> = { off: "Выкл.", track: "Один трек", queue: "Вся очередь" };

function ActionRow({ icon: Icon, label, name, subtitle, suffix, active = false, disabled = false, onClick, help = false }:
  { icon: LucideIcon; label: string; name?: string; subtitle?: string; suffix?: ReactNode; active?: boolean; disabled?: boolean; onClick: () => void; help?: boolean }) {
  return <button type="button" className={"fd-sheet-action"+(active?" is-active":"")+(help?" is-help":"")} aria-label={name||label} disabled={disabled} onClick={onClick}>
    <span className="fd-sheet-action-icon" aria-hidden="true"><Icon size={20} strokeWidth={1.85}/></span>
    <span className="fd-sheet-action-copy">
      <span className="fd-sheet-action-title">{label}</span>
      {subtitle&&<span className="fd-sheet-action-subtitle">{subtitle}</span>}
    </span>
    {suffix??<ChevronRight className="fd-sheet-chevron" size={17} strokeWidth={1.8} aria-hidden="true"/>}
  </button>;
}

function TrackCard({track}:{track:TrackPreview|null}) {
  const [failedCover,setFailedCover]=useState<string|null>(null);
  const cover=track?.cover;
  return <div className="fd-sheet-track">
    <div className="fd-sheet-art" aria-hidden="true">
      {cover&&cover!==failedCover?<img src={cover} alt="" draggable={false} onError={()=>setFailedCover(cover)}/>:<Music2 size={26} strokeWidth={1.75}/>}
    </div>
    <div className="fd-sheet-track-copy">
      <span className="fd-sheet-kicker">Сейчас играет</span>
      <strong title={track?.title}>{track?.title||"Воспроизведение"}</strong>
      {track?.artist&&<span className="fd-sheet-artist" title={track.artist}>{track.artist}</span>}
    </div>
  </div>;
}

/** UI-only modal. All actual operations are passed from the persistent Player. */
export function PlayerActionSheet(props:Props) {
  const {kind,track,admin,busy,ios,equalizerAvailable,repeatMode,textMode,hasLyrics,volume,onClose}=props;
  const panel=useRef<HTMLElement|null>(null),closeButton=useRef<HTMLButtonElement|null>(null);
  const closeRef=useRef(onClose),restoreFocus=useRef(true);
  closeRef.current=onClose;
  const gesture=useRef<{id:number;y:number}|null>(null);
  const dialogTitle=kind==="mini"?"Действия воспроизведения":"Дополнительные действия";

  useEffect(()=>{
    const previous=document.activeElement instanceof HTMLElement?document.activeElement:null;
    const frame=requestAnimationFrame(()=>closeButton.current?.focus({preventScroll:true}));
    const keyboard=(event:KeyboardEvent)=>{
      if(event.key==="Escape"){event.preventDefault();event.stopImmediatePropagation();closeRef.current();return}
      if(event.key!=="Tab"||!panel.current)return;
      const targets=Array.from(panel.current.querySelectorAll<HTMLElement>("button:not([disabled]), input:not([disabled]), [tabindex='0']")).filter(node=>node.getClientRects().length>0);
      if(!targets.length)return;
      const first=targets[0],last=targets[targets.length-1],active=document.activeElement;
      if(event.shiftKey&&(active===first||!panel.current.contains(active))){event.preventDefault();last.focus()}
      else if(!event.shiftKey&&(active===last||!panel.current.contains(active))){event.preventDefault();first.focus()}
    };
    window.addEventListener("keydown",keyboard,true);
    return()=>{
      cancelAnimationFrame(frame);window.removeEventListener("keydown",keyboard,true);
      if(restoreFocus.current&&previous?.isConnected)previous.focus({preventScroll:true});
    };
  },[]);

  const perform=(action:()=>void)=>{restoreFocus.current=false;onClose();action()};
  const dragStart=(event:ReactPointerEvent<HTMLDivElement>)=>{
    if(event.pointerType==="mouse"&&event.button!==0)return;
    gesture.current={id:event.pointerId,y:event.clientY};
    event.currentTarget.setPointerCapture?.(event.pointerId);
  };
  const dragMove=(event:ReactPointerEvent<HTMLDivElement>)=>{
    const g=gesture.current;if(!g||g.id!==event.pointerId)return;
    panel.current?.style.setProperty("--fd-sheet-drag",Math.min(170,Math.max(0,event.clientY-g.y))+"px");
  };
  const dragFinish=(event:ReactPointerEvent<HTMLDivElement>,cancel=false)=>{
    const g=gesture.current;if(!g||g.id!==event.pointerId)return;
    gesture.current=null;
    panel.current?.style.removeProperty("--fd-sheet-drag");
    if(!cancel&&event.clientY-g.y>74)onClose();
  };

  return <div className="fd-player-sheet-shell" data-testid="mobile-player-action-shell">
    <div className="fd-menu-scrim fd-action-sheet-scrim" onClick={onClose} aria-hidden="true"/>
    <section ref={panel} className="fd-menu fd-player-action-sheet" data-testid={"mobile-"+kind+"-action-sheet"} role="dialog" aria-modal="true" aria-label={dialogTitle}>
      <div className="fd-sheet-top">
        <div className="fd-sheet-drag-zone" aria-hidden="true" onPointerDown={dragStart} onPointerMove={dragMove} onPointerUp={dragFinish} onPointerCancel={e=>dragFinish(e,true)}>
          <span className="fd-sheet-grabber"/>
        </div>
        <div className="fd-sheet-header">
          <TrackCard track={track}/>
          <button type="button" className="fd-sheet-close" aria-label="Закрыть меню" ref={closeButton} onClick={onClose}><X size={20} strokeWidth={2}/></button>
        </div>
      </div>
      <div className="fd-sheet-scroll" data-testid="mobile-player-action-content">
        <section className="fd-sheet-group" aria-label="Воспроизведение">
          <h3>Воспроизведение</h3>
          <div className="fd-sheet-group-surface">
            <ActionRow icon={ListMusic} label="Очередь" onClick={()=>perform(props.onQueue)}/>
            <ActionRow icon={History} label="История" onClick={()=>perform(props.onHistory)}/>{props.extras}
            {kind==="full"&&<>
              <ActionRow icon={Mic2} label="Текст песни" subtitle={!hasLyrics?"Нет текста для этого трека":undefined} active={textMode} suffix={<span className="fd-sheet-value">{hasLyrics?(textMode?"Показан":"Скрыт"):(textMode?"Вкл.":"Выкл.")}</span>} onClick={()=>perform(props.onLyrics)}/>
              <ActionRow icon={repeatMode==="track"?Repeat1:Repeat} label="Повтор" name={"Повтор: "+repeatNames[repeatMode]} active={repeatMode!=="off"} suffix={<span className="fd-sheet-value">{repeatValues[repeatMode]}</span>} onClick={props.onRepeat}/>
              <ActionRow icon={SlidersHorizontal} label="Эквалайзер" suffix={equalizerAvailable?<ChevronRight className="fd-sheet-chevron" size={17} aria-hidden="true"/>:<span className="fd-sheet-premium">Premium</span>} onClick={()=>perform(props.onEqualizer)}/>
            </>}
          </div>
        </section>
        {admin&&<section className="fd-sheet-group fd-sheet-help" aria-label="Помощь с воспроизведением">
          <h3>Помощь с воспроизведением</h3>
          <div className="fd-sheet-group-surface">
            <ActionRow icon={Activity} label="Диагностика воспроизведения" subtitle="Снимок состояния и журнал" help onClick={()=>perform(props.onDiagnostics)}/>
            <ActionRow icon={RefreshCw} label="Восстановить звук" subtitle="Сохраняет отчёт перед восстановлением" help disabled={busy||!track} onClick={()=>perform(props.onRecover)}/>
          </div>
        </section>}
        {kind==="full"&&(ios?<p className="fd-sheet-device-volume"><Volume2 size={16} aria-hidden="true"/><span>Громкость регулируется на устройстве</span></p>:
          <label className="fd-sheet-volume"><Volume2 size={19} aria-hidden="true"/><span>Громкость</span><input aria-label="Громкость" type="range" min={0} max={1} step=".01" value={volume} onChange={event=>props.onVolume(+event.target.value)}/></label>)}
      </div>
    </section>
  </div>;
}
