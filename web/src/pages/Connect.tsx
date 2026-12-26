import { useRef,useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { MonitorSmartphone,Play } from "lucide-react";
import { api } from "../api/client";
import { usePlayer,type MusicTrack,type Context } from "../player/Player";
import type { User } from "../types/models";

type ConnectTrack={id:number;title:string;artist:string;duration:number|null;playable:boolean;cover:string|null};
type Device={sid:string;current:boolean;last_active:number|null;active:boolean;track:ConnectTrack|null;position:number;context:string;playing:boolean;seq:number};
type ConnectResponse={enabled:boolean;devices:Device[]};
type Continuation={track:ConnectTrack;position:number;context:string};
const contexts:Context[]=["wave","album","playlist","search","library","local","favorites","artist","queue","unknown"];
const clock=(value:number)=>{const s=Math.max(0,Math.floor(value||0));return Math.floor(s/60)+":"+String(s%60).padStart(2,"0")};
function useConnect(u:User){
 return useQuery({queryKey:["data","connect",u.id],queryFn:({signal})=>api<ConnectResponse>("connect",undefined,undefined,undefined,signal),retry:false,staleTime:0,refetchInterval:q=>q.state.data?.enabled?10000:false,refetchIntervalInBackground:false,refetchOnWindowFocus:true,refetchOnReconnect:true});
}
function ContinueButton({u,device,compact=false}:{u:User;device:Device;compact?:boolean}){
 const [busy,setBusy]=useState(false),[error,setError]=useState(""),lock=useRef(false);
 const resume=async()=>{if(lock.current||!device.track?.playable)return;lock.current=true;setBusy(true);setError("");try{
    const r=await api<Continuation>("connect/continue",u.csrf,{sid:device.sid},"POST");
    if(!r.track?.playable||!Number.isFinite(r.position))throw Error("unavailable");
    const context=contexts.includes(r.context as Context)?r.context as Context:"unknown";
    const t:MusicTrack={id:r.track.id,title:r.track.title,artist:r.track.artist,duration:r.track.duration,cover:r.track.cover,liked:usePlayer.getState().reactions[r.track.id]==="like"};
    // Explicit continuation selects a paused track only; the user initiates Play separately.
    usePlayer.getState().continueTrack(t,r.position,context);
 }catch{setError("Композиция недоступна на этом устройстве.")}finally{lock.current=false;setBusy(false)}};
 return <div className={compact?"connect-continue compact":"connect-continue"}><button className="music-action" type="button" disabled={busy||!device.track?.playable||device.current} onClick={()=>void resume()}><Play size={16}/>{busy?"Загрузка…":"Продолжить на этом устройстве"}</button>{error&&<p role="alert">{error}</p>}</div>
}
export function ConnectOffer({u}:{u:User}){
 const q=useConnect(u),track=usePlayer(s=>s.track);
 if(track||!q.data?.enabled)return null;
 const latest=[...q.data.devices].filter(d=>!d.current&&d.track?.playable).sort((a,b)=>(b.last_active??0)-(a.last_active??0))[0];
 if(!latest?.track)return null;
 return <div className="connect-offer" role="region" aria-label="Продолжение прослушивания"><MonitorSmartphone size={17}/><div><small>Продолжить с другого устройства</small><span>{latest.track.title} · {clock(latest.position)}</span><ContinueButton u={u} device={latest} compact/></div></div>
}
export function ConnectPanel({u}:{u:User}){
 const q=useConnect(u);
 if(q.isPending)return null;
 if(q.isError||!q.data?.enabled)return import.meta.env.MODE==="staging"?null:<section className="profile-section"><h3>FreeDom Connect</h3><p className="subtle">Экспериментальная функция выключена.</p></section>;
 const devices=[...q.data.devices].sort((a,b)=>Number(b.current)-Number(a.current)||(b.last_active??0)-(a.last_active??0));
 return <section className="profile-section"><h3>FreeDom Connect <small>Preview</small></h3><p className="subtle">Продолжение между браузерами этого аккаунта. Другие устройства не останавливаются, звук не включается автоматически.</p>{devices.length===0?<p>Нет активных устройств.</p>:devices.map((d,i)=><div className="connect-device" key={d.sid}><MonitorSmartphone size={23}/><div><strong>{d.current?"Это устройство":"Устройство "+(i+1)}</strong><small>{d.active?"Недавно активно":"Неактивно"}{d.last_active?" · "+new Date(d.last_active*1000).toLocaleString("ru-RU"):""}</small>{d.track&&<><span>{d.track.title} · {d.track.artist}</span><small>{clock(d.position)} · {d.playing?"Воспроизведение":"Пауза"}{!d.track.playable?" · Аудио недоступно":""}</small></>}{!d.current&&d.track&&<ContinueButton u={u} device={d}/>}</div></div>)}</section>
}
