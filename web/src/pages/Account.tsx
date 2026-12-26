import { VisualSettings } from "./VisualSettings";
import { useQuery,useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { LogOut,ArrowUpRight,Monitor,Clock,Heart,ListMusic,Music2,Activity,Info,ChevronDown } from "lucide-react";
import { useEffect,useState } from "react";
import { api } from "../api/client";
import { publishAuthChange } from "../hooks/useAccount";
import { date } from "../utils/date";
import type { User } from "../types/models";
import { ConnectPanel } from "./Connect";
import { PwaInstallOption,type PwaStatus } from "../pwa/Pwa";
import {OfflineLibrary} from "../pwa/OfflineControls";
import {clearOffline} from "../pwa/offline";
import { usePlayer } from "../player/Player";
import { LegalLinks } from "../pages/Legal";

export function Avatar({ u }: { u: User }) {
 const [error,setError]=useState(false);
 useEffect(()=>setError(false),[u.avatar]);
 return u.avatar&&!error?<img className="avatar" src={u.avatar} alt="" onError={()=>setError(true)}/>:<span className="avatar">{(u.name||"F")[0]}</span>;
}
type ProfileStats={listening_seconds:number;listened_tracks:number;plays:number;likes:number;playlists:number;top_artists:{name:string;plays:number;seconds:number}[];top_tracks:{id:number;title:string;artist:string;plays:number;seconds:number}[];history_enabled:boolean};
const number=(n:number)=>Math.max(0,Number.isFinite(n)?n:0).toLocaleString("ru-RU");
const listenTime=(n:number)=>{const s=Math.max(0,Math.floor(n||0)),hours=Math.floor(s/3600),minutes=Math.floor(s%3600/60);return hours?hours+" ч "+minutes+" мин":minutes?minutes+" мин":s+" сек"};
function ProfileStatistics({u}:{u:User}){
 const stats=useQuery({queryKey:["data","profile-stats",u.id],queryFn:({signal})=>api<ProfileStats>("data/profile/stats",undefined,undefined,undefined,signal),retry:false});
 const d=stats.data;
 return <section className="profile-section"><h3>Моя статистика</h3>{stats.isPending?<p role="status">Загрузка статистики…</p>:stats.isError?<p className="subtle">Статистика сейчас недоступна. <button onClick={()=>void stats.refetch()}>Повторить</button></p>:d&&<><div className="profile-stats-grid"><article><Clock size={19}/><strong>{listenTime(d.listening_seconds)}</strong><small>Время прослушивания</small></article><article><Music2 size={19}/><strong>{number(d.listened_tracks)}</strong><small>Прослушано треков</small></article><article><Heart size={19}/><strong>{number(d.likes)}</strong><small>Любимых треков</small></article><article><ListMusic size={19}/><strong>{number(d.playlists)}</strong><small>Плейлистов</small></article></div>{!d.history_enabled&&<p className="subtle">История отключена; новые прослушивания не учитываются.</p>}{d.top_artists.length>0&&<div className="profile-stats-list"><h4>Часто слушаемые исполнители</h4>{d.top_artists.map((a,i)=><div key={a.name+"-"+i}><span>{a.name}</span><small>{number(a.plays)} прослуш. · {listenTime(a.seconds)}</small></div>)}</div>}{d.top_tracks.length>0&&<div className="profile-stats-list"><h4>Часто слушаемые композиции</h4>{d.top_tracks.map(t=><div key={t.id}><span>{t.title} · {t.artist}</span><small>{number(t.plays)} прослуш. · {listenTime(t.seconds)}</small></div>)}</div>}{!d.top_artists.length&&!d.top_tracks.length&&<p className="subtle">Пока недостаточно прослушиваний.</p>}</>}</section>
}
function Credits({u}:{u:User}){
 const credits=useQuery({queryKey:["music","credits",u.id],queryFn:({signal})=>api<{items:{id:number;title:string;artist:string;rights_reference:string;links?:{kind:"license"|"source";url:string}[]}[]}>("music/credits",undefined,undefined,undefined,signal),retry:false,staleTime:60000});
 if(!credits.data?.items?.length)return null;
 const safeUrl=(value:string)=>{try{const url=new URL(value);return url.protocol==="https:"&&!url.username&&!url.password?url.href:undefined}catch{return undefined}};
 return <section className="profile-section"><details className="profile-credits"><summary><Info size={21} aria-hidden="true"/><span><strong>Сведения об аудио и правах</strong><small>Записей: {credits.data.items.length}</small></span><ChevronDown size={20} className="fd-credits-chevron" aria-hidden="true"/></summary><div className="credits-list">{credits.data.items.map(t=><article key={t.id}><strong>{t.title} · {t.artist}</strong><small>{t.rights_reference}</small>{(t.links??[]).map((link,i)=>{const href=safeUrl(link.url);return href?<a key={i} href={href} target="_blank" rel="noopener noreferrer">{link.kind==="license"?"Лицензия":"Источник"}</a>:null})}</article>)}</div></details></section>
}
export function Account({u,pwa}:{u:User;pwa?:PwaStatus}){
 const q=useQueryClient(),[busy,setBusy]=useState(""),[error,setError]=useState("");
 const devices=useQuery({queryKey:["sessions",u.id],queryFn:({signal})=>api<{sid:string;created:number;current:boolean}[]>("auth/sessions",undefined,undefined,undefined,signal),retry:false});
 const privacy=useQuery({queryKey:["data","history-privacy",u.id],queryFn:({signal})=>api<{enabled:boolean}>("data/history/privacy",undefined,undefined,undefined,signal),retry:false});
 const r=u.rights,openDiagnostics=usePlayer(s=>s.openDiagnostics);
 async function change(path:string,body?:unknown){
   if(busy)return;setBusy(path);setError("");
   try{
     if(path==="auth/logout")clearOffline();await api(path,u.csrf,body,path==="consent"||path==="data/history/privacy"?"PUT":"POST");
     const scope=path==="data/history/privacy"?"history":"account";
     if(path==="auth/logout"||path==="auth/sessions/revoke")publishAuthChange();
     else{const detail={uid:u.id,scopes:[scope]};window.dispatchEvent(new CustomEvent("fd-library-changed",{detail}));try{const c=new BroadcastChannel("fd-library-"+u.id);c.postMessage(detail);c.close()}catch{}}
     await Promise.all([q.invalidateQueries({queryKey:["me"],exact:true}),q.invalidateQueries({queryKey:["sessions",u.id]}),q.invalidateQueries({queryKey:["data","history-privacy",u.id]}),q.invalidateQueries({queryKey:["data","profile-stats",u.id]})]);
   }catch{setError("Не удалось сохранить изменение. Попробуйте снова.")}
   finally{setBusy("")}
 }
 return <>
  <h2>Профиль</h2>
  <div className="person"><Avatar u={u}/><div><h1>{u.name}</h1><p>{u.status==="admitted"?"Аккаунт активен · доступ к бете":"Статус аккаунта"}</p></div></div>
  <section className="plan"><small>Текущий тариф</small><h2>{r.premium_active?"Premium":"Free"}</h2><p>{r.premium_active?r.premium_until?"Активен до "+date(r.premium_until):"Без ограничения срока":"Бесплатный тариф"}</p><Link to="/premium">Преимущества Premium <ArrowUpRight size={17}/></Link></section>
  <ProfileStatistics u={u}/>
  <section className="profile-section profile-privacy"><h3>Конфиденциальность</h3>
   <div className="fd-profile-toggle-group"><label className="line fd-profile-toggle"><span className="fd-toggle-label">Персонализация рекомендаций</span><input type="checkbox" role="switch" checked={r.consent} disabled={!!busy} onChange={e=>void change("consent",{consent:e.target.checked})}/><span className="fd-toggle-track" aria-hidden="true"/></label>
   {privacy.data&&<label className="line fd-profile-toggle"><span className="fd-toggle-label">Сохранять историю прослушиваний</span><input type="checkbox" role="switch" checked={privacy.data.enabled} disabled={!!busy} onChange={e=>void change("data/history/privacy",{enabled:e.target.checked})}/><span className="fd-toggle-track" aria-hidden="true"/></label>}</div>
   {privacy.isError&&<p className="subtle">Не удалось загрузить настройку истории.</p>}
  </section>
  <section className="profile-section"><h3>Сессии и устройства</h3>{devices.isPending?<p>Загрузка…</p>:devices.isError?<p role="alert">Не удалось загрузить сессии.</p>:devices.data?.map(d=><div className="line" key={d.sid}><Monitor size={20}/>{d.current?"Этот браузер":"Другой браузер"} · {date(new Date(d.created*1000).toISOString())}{!d.current&&<button disabled={!!busy} onClick={()=>void change("auth/sessions/revoke",{sid:d.sid})}>Завершить</button>}</div>)}</section>
  <ConnectPanel u={u}/>
  {import.meta.env.MODE!=="staging"&&<section className="profile-section"><h3>Локальные файлы</h3><p className="subtle">Управляйте выбранными файлами на этом локальном стенде.</p><Link className="music-action" to="/library?section=local">Открыть локальную библиотеку</Link></section>}
  <VisualSettings/>
  {u.rights.admin===true&&<section className="profile-section playback-diagnostics"><h3><Activity size={21}/> Диагностика</h3><button type="button" className="music-action" onClick={openDiagnostics}>Воспроизведение</button><p className="subtle">Состояние плеера, журнал событий и восстановление звука.</p></section>}
  <OfflineLibrary uid={u.id} premium={u.rights.premium_active&&u.rights.available.offline_playback===true}/>{pwa&&<PwaInstallOption pwa={pwa}/>}<LegalLinks/><Credits u={u}/>
  {error&&<p role="alert">{error}</p>}
  <button className="logout" disabled={!!busy} onClick={()=>void change("auth/logout")}><LogOut size={18}/>Выйти</button>
 </>;
}
