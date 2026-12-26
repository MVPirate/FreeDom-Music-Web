import { useEffect,useRef } from "react";
import { SlidersHorizontal,X,Play,Gem } from "lucide-react";
import { useNavigate } from "react-router-dom";
import type { User } from "../types/models";
import { defaultWavePrefs,previewV2Allowed,type WaveCapabilities,type WaveMood,type WavePrefs } from "./preferences";
const labels:Record<WaveMood,string>={calm:"Спокойное",balanced:"Сбалансированное",energetic:"Энергичное"};
export function WaveSettingsButton({onClick}:{onClick:()=>void}){return <button className="wave-settings-trigger" type="button" aria-label="Волна 2.0, настройки Волны" title="Настройки Волны" onClick={onClick}><SlidersHorizontal size={17}/><span>Волна 2.0</span></button>}
export function WaveSettings({u,status,prefs,onChange,onStart,onClose,busy}:{u:User,status?:WaveCapabilities;prefs:WavePrefs;onChange:(p:WavePrefs)=>void;onStart:()=>void;onClose:()=>void;busy:boolean}){
 const ref=useRef<HTMLDialogElement>(null),go=useNavigate();
 const allowed=previewV2Allowed(status,import.meta.env.MODE!=="staging");
 const v2=prefs.mode==="v2"&&allowed,supported=status?.supported;
 useEffect(()=>{const d=ref.current;d?.showModal();return()=>{if(d?.open)d.close()}},[]);
 const chooseV2=()=>{if(!u.rights.premium_active){onClose();go("/premium");return}if(allowed)onChange({...prefs,mode:"v2"})};
 const band=(key:"energy"|"novelty"|"diversity",name:string,left:string,right:string)=>{
   const limits=supported?.[key];if(!limits)return null;return <label className="wave-pref-range">{name}<input aria-label={name} type="range" min={limits.min} max={limits.max} step=".1" value={prefs[key]} onChange={e=>onChange({...prefs,[key]:Number(e.target.value)})}/><span><small>{left}</small><small>{right}</small></span></label>
 };
 return <dialog className="wave-settings-dialog" ref={ref} onCancel={e=>{e.preventDefault();onClose()}} onClick={e=>{if(e.target===e.currentTarget)onClose()}}>
 <div className="wave-settings-body"><header><h2>Настройки Волны</h2><button aria-label="Закрыть настройки Волны" onClick={onClose}><X size={20}/></button></header>
 <div className="wave-mode-choices"><button aria-pressed={!v2} onClick={()=>onChange({...prefs,mode:"v1"})}>Обычная Волна</button><button aria-pressed={v2} onClick={chooseV2} disabled={u.rights.premium_active&&!allowed}>Волна 2.0 <small><Gem size={13}/> Premium</small></button></div>
 {!u.rights.premium_active?<p className="subtle">Расширенная Волна — возможность Premium.</p>:!allowed?<p className="subtle">{status?.consent===false?"Персонализация выключена. ":""}Волна 2.0 пока в закрытом тестировании.</p>:<p className="subtle">Изолированный preview V2. Рекомендации рассчитаны на тестовых данных; настройка не открывает серверную V2.</p>}
 {v2&&<>
 {supported?.mood?.length?<fieldset><legend>Настроение</legend><div className="wave-mode-choices">{supported.mood.map(m=><button type="button" key={m} aria-pressed={!prefs.manualEnergy&&prefs.mood===m} onClick={()=>onChange({...prefs,mood:m,manualEnergy:false})}>{labels[m]??m}</button>)}</div></fieldset>:null}
 {supported?.energy&&<><label className="wave-energy"><input type="checkbox" checked={prefs.manualEnergy} onChange={e=>onChange({...prefs,manualEnergy:e.target.checked})}/> Настроить энергичность вручную</label>{prefs.manualEnergy&&band("energy","Энергичность","Спокойнее","Энергичнее")}</>}
 {band("novelty","Знакомство с музыкой","Знакомая","Новая")}
 {band("diversity","Разнообразие подборки","Более привычная","Более разнообразная")}
 <small className="subtle">Выбор языков пока не поддерживается.</small>
 <button className="music-action" onClick={()=>onChange({...defaultWavePrefs,mode:"v2"})}>Сбросить настройки</button>
 </>}
 <button type="button" className="main-listen" disabled={busy} onClick={()=>{onClose();onStart()}}><Play size={16} fill="currentColor"/>{busy?"Загрузка…":"Запустить волну"}</button>
 </div></dialog>
}
