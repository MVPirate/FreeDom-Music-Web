import { useState,useEffect,useRef,type ReactNode } from "react";
import {providerPage,metadataProviders,sourceLabel,mergeMetadataTracks,type MetadataPage,type MetadataProvider,type MetadataTrack,type SearchEntry} from "../search/metadata";
import { useInfiniteQuery,useQuery,useQueryClient } from "@tanstack/react-query";
import { Link,useParams,useSearchParams,useNavigate,useLocation } from "react-router-dom";
import { Search, Check, Music2, Heart,ListMusic, Disc3, UserRound,Play,ArrowLeft,Plus,ThumbsDown,ListPlus,MoreHorizontal,Trash2,ArrowUp,ArrowDown,Upload,FolderOpen,Copy,Edit3,X,Shuffle,ChevronRight } from "lucide-react";
import { usePlayer,type MusicTrack } from "../player/Player";
import type { User } from "../types/models";
import "../styles/stage3.css";
import "../styles/stage4.css";
import "../styles/favorites.css";
import "../styles/stage6-pages.css";
import "../styles/stage6-context.css";
import "../styles/library.css";
import {initialLibraryPrefs,LIBRARY_UI_VERSION} from "../api/libraryPrefs";
import {changedScopes,normalizeScopes,type SyncScope,type SyncRevision} from "../api/syncRevision";

type Reaction="like"|"dislike"|"neutral";
type Track=MusicTrack & {album?:string;album_id?:string;artist_id?:string;reaction?:Reaction;mode?:"preview"|"local"|"external";year?:number;track_number?:number;disc?:number;artists?:string[];playable?:boolean;version_label?:string};
type Artist={id:string;name:string;cover?:string;photo?:string};
type Album={id:string;title:string;artist:string;artist_id?:string;cover?:string;year?:number};
type Playlist={id:number;title:string;description?:string;cover?:string|null;version:number;count?:number;total?:number;offset?:number;limit?:number;duration?:number;covers?:string[];tracks:Track[]};
export type MusicCatalog={tracks:Track[];artists:Artist[];albums:Album[];playlists:Playlist[];next_offset?:number|null;mode?:string;external_enabled?:boolean};
type Collection={items:(Track|Artist|Album|Playlist)[];total:number;offset:number;limit:number};
type MusicMode={mode:string;external_enabled:boolean;metadata_sources?:MetadataProvider[]};
type Context="wave"|"album"|"playlist"|"search"|"library"|"local"|"favorites";
type Cat="all"|"tracks"|"artists"|"albums"|"playlists";
const cats:{key:Cat;label:string}[]=[{key:"all",label:"Все"},{key:"tracks",label:"Треки"},{key:"artists",label:"Исполнители"},{key:"albums",label:"Альбомы"},{key:"playlists",label:"Плейлисты"}];
const pageSize=50;
export const MOBILE_PAGES_QUERY="(max-width:740px), (max-height:500px) and (orientation:landscape) and (max-width:950px)";
function useMobilePages(){
 const [mobile,setMobile]=useState(()=>window.matchMedia(MOBILE_PAGES_QUERY).matches);
 useEffect(()=>{const q=window.matchMedia(MOBILE_PAGES_QUERY),change=()=>setMobile(q.matches);change();q.addEventListener("change",change);return()=>q.removeEventListener("change",change)},[]);
 return mobile;
}
function useRecentSearches(uid:number){
 const key="fd-recent-search-"+uid;
 const read=()=>{try{const raw:unknown=JSON.parse(sessionStorage.getItem(key)||"[]");return Array.isArray(raw)?raw.filter((v):v is string=>typeof v==="string"&&v.length>0&&v.length<=120).slice(0,7):[]}catch{return []}};
 const [recent,setRecent]=useState<string[]>(read);
 useEffect(()=>{setRecent(read())},[key]);
 const remember=(value:string)=>{const term=value.trim().slice(0,120);if(!term)return;const next=[term,...recent.filter(x=>x.toLocaleLowerCase()!==term.toLocaleLowerCase())].slice(0,7);setRecent(next);try{sessionStorage.setItem(key,JSON.stringify(next))}catch{}};
 const clear=()=>{setRecent([]);try{sessionStorage.removeItem(key)}catch{}};
 return {recent,remember,clear};
}
function MorePages({onMore,canLoad,busy,automatic=false}:{onMore:()=>void;canLoad:boolean;busy:boolean;automatic?:boolean}){
 const ref=useRef<HTMLButtonElement>(null),status=useRef({onMore,canLoad,busy});status.current={onMore,canLoad,busy};
 useEffect(()=>{if(!automatic||!canLoad||busy||!ref.current||typeof IntersectionObserver==="undefined")return;const el=ref.current,root=el.closest(".stage-scroll");const obs=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting)&&status.current.canLoad&&!status.current.busy){obs.disconnect();status.current.onMore()}},{root,rootMargin:"160px 0px",threshold:0});obs.observe(el);return()=>obs.disconnect()},[automatic,canLoad,busy]);
 return canLoad?<button ref={ref} className="load-more music-action" disabled={busy} onClick={onMore}>{busy?"Загрузка…":"Показать ещё"}</button>:null;
}
export async function fetchMusic<T>(path:string,signal?:AbortSignal):Promise<T>{return request<T>("music/"+path,undefined,undefined,undefined,signal)}
async function request<T>(path:string,u?:User,body?:unknown,method?:string,signal?:AbortSignal):Promise<T>{
 const res=await fetch("/api/web/"+path,{credentials:"same-origin",cache:"no-store",signal,method:method??"GET",...(method&&method!=="GET"?{headers:{"X-CSRF":u?.csrf??"",...(body!==undefined?{"Content-Type":"application/json"}:{})},...(body!==undefined?{body:JSON.stringify(body)}:{})}:{})});
 if(!res.ok){let detail="";try{const e=await res.json();if(typeof e.detail==="string")detail=e.detail}catch{}throw new Error(detail==="no_new_matches"?"Новых совпадений пока нет.":res.status===409?"Данные изменились в другой вкладке. Обновите список.":res.status===415?"Формат файла не поддерживается.":res.status===413?"Файл слишком большой.":res.status===403?"Нет доступа к действию.":res.status===404?"Запись не найдена.":detail?"Ошибка сервера ("+res.status+"): "+detail:"Ошибка сервера ("+res.status+")")}
 return res.status===204?undefined as T:res.json();
}
const duration=(n:number|null|undefined)=>n==null?"—":Math.floor(n/60)+":"+String(Math.floor(n%60)).padStart(2,"0");
const requestToken=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,"0")).join("");
const errorText=(e:unknown)=>e instanceof Error?e.message:"Не удалось выполнить действие.";
// Account-scoped events and inexpensive active-device polling. History changes
// are independent of library revisions to avoid refetching long lists on progress.
const changed=(uid:number)=>{
 const detail={uid,scopes:["library"]};
 window.dispatchEvent(new CustomEvent("fd-library-changed",{detail}));
 if(typeof BroadcastChannel!=="undefined"){const c=new BroadcastChannel("fd-library-"+uid);c.postMessage(detail);c.close();}
};
export function useLibrarySync(uid:number){
 const qc=useQueryClient();
 useEffect(()=>{
   let active=true,revision:SyncRevision|undefined,etag:string|null=null,requestController:AbortController|null=null,refreshTimer:number|undefined;
   const pendingScopes=new Set<SyncScope>();
   const refresh=(scopes:unknown)=>{
     if(!active)return;
     for(const scope of normalizeScopes(scopes))pendingScopes.add(scope);
     if(!pendingScopes.size)return;
     // Coalesce a mutation, its channel message and a subsequent revision update.
     window.clearTimeout(refreshTimer);
     refreshTimer=window.setTimeout(()=>{
       const library=pendingScopes.has("library"),account=pendingScopes.has("account"),history=pendingScopes.has("history");pendingScopes.clear();
       if(library)void qc.invalidateQueries({predicate:q=>{const key=q.queryKey;return ["music","lib","data"].includes(String(key[0]))&&(key[2]===uid||key[1]===uid)},refetchType:"active"});
       if(history){void qc.invalidateQueries({queryKey:["data","profile-stats",uid],refetchType:"active"});void qc.invalidateQueries({queryKey:["data","history-privacy",uid],refetchType:"active"});}
       if(account){void qc.invalidateQueries({queryKey:["me"],refetchType:"active"});void qc.invalidateQueries({queryKey:["music","wave-settings",uid],refetchType:"active"});}
     },150);
   };
   const event=(e:Event)=>{const d=(e as CustomEvent<{uid:number;scopes?:unknown}>).detail;if(d?.uid==null||d.uid===uid)refresh(d?.scopes)};
   const c=typeof BroadcastChannel!=="undefined"?new BroadcastChannel("fd-library-"+uid):null;
   if(c)c.onmessage=e=>{if(e.data?.uid===uid)refresh(e.data.scopes)};
   const poll=async()=>{
     if(!active||document.hidden||!navigator.onLine||requestController)return;
     const controller=new AbortController();requestController=controller;
     try{
       const res=await fetch("/api/web/data/sync",{credentials:"same-origin",cache:"no-store",signal:controller.signal,headers:etag?{"If-None-Match":etag}:undefined});
       if(res.status===304)return;
       if(res.status===401||res.status===403){void qc.invalidateQueries({queryKey:["me"],exact:true});return}
       if(!res.ok)return;
       const next:SyncRevision=await res.json();
       if(!active||typeof next.revision!=="number"&&typeof next.revision!=="string")return;
       const scopes=changedScopes(revision,next);
       if(scopes.length)window.dispatchEvent(new CustomEvent("fd-library-changed",{detail:{uid,scopes,remote:true}}));
       revision=next;etag=res.headers.get("ETag");
     }catch{/* Offline/reconnect preserves the current in-memory library. */}
     finally{if(requestController===controller)requestController=null}
   };
   const resume=()=>{if(!document.hidden){void poll()}};
   window.addEventListener("fd-library-changed",event);
   window.addEventListener("focus",resume);window.addEventListener("online",resume);
   document.addEventListener("visibilitychange",resume);
   const timer=window.setInterval(()=>void poll(),10000);void poll();
   return()=>{active=false;requestController?.abort();window.clearInterval(timer);window.clearTimeout(refreshTimer);window.removeEventListener("fd-library-changed",event);window.removeEventListener("focus",resume);window.removeEventListener("online",resume);document.removeEventListener("visibilitychange",resume);c?.close()};
 },[qc,uid]);
}

export const useCatalog=(u:User)=>useQuery({queryKey:["music","catalog",u.id],queryFn:({signal})=>fetchMusic<MusicCatalog>("search?q=&limit=50",signal),staleTime:30000});
const usePlaylists=(u:User)=>{const q=useInfiniteQuery({queryKey:["data","playlists",u.id],queryFn:({signal,pageParam})=>request<{items:Playlist[];offset:number;total:number}>("data/playlists?offset="+pageParam+"&limit=50",undefined,undefined,undefined,signal),initialPageParam:0,getNextPageParam:p=>p.items.length&&p.offset+p.items.length<p.total?p.offset+p.items.length:undefined});return {...q,data:q.data?.pages.flatMap(p=>p.items)}};
function useReactionData(u:User){return useQuery({queryKey:["data","reactions",u.id],queryFn:({signal})=>request<{reactions:Record<number,Reaction>}>("data/reactions",undefined,undefined,undefined,signal),staleTime:0,refetchOnWindowFocus:true})}
function Dialog({title,onClose,children,variant}:{title:string,onClose:()=>void,children:ReactNode,variant?:"favorite-sheet"|"playlist-sheet"}){
 const ref=useRef<HTMLDialogElement>(null),dragStart=useRef<{id:number;x:number;y:number}|null>(null);
 useEffect(()=>{const d=ref.current;if(!d)return;const host=d.closest(".stage-scroll") as HTMLElement|null,previous=host?.style.overflowY;d.showModal();if(host)host.style.overflowY="hidden";return()=>{if(d.open)d.close();if(host)host.style.overflowY=previous??""}},[]);
 return <dialog ref={ref} className={"music-dialog"+(variant?" fd-context-sheet "+variant:"")} aria-label={title} onCancel={e=>{e.preventDefault();onClose()}} onClick={e=>{if(e.target===e.currentTarget)onClose()}}><div className="dialog-frame">{variant&&<div className="fd-context-grab" aria-hidden="true" onPointerDown={e=>{if(!e.isPrimary||e.button!==0)return;dragStart.current={id:e.pointerId,x:e.clientX,y:e.clientY};e.currentTarget.setPointerCapture(e.pointerId)}} onPointerUp={e=>{const start=dragStart.current;dragStart.current=null;if(start?.id===e.pointerId&&e.clientY-start.y>56&&e.clientY-start.y>Math.abs(e.clientX-start.x))onClose()}} onPointerCancel={()=>{dragStart.current=null}} onLostPointerCapture={()=>{dragStart.current=null}}><span/></div>}<header><h2>{title}</h2><button type="button" aria-label="Закрыть" onClick={onClose}><X size={20}/></button></header><div className="dialog-body">{children}</div></div></dialog>
}
function Cover({src,covers,Icon=Music2,className="album-art"}:{src?:string|null;covers?:string[];Icon?:typeof Music2;className?:string}){
 const [broken,setBroken]=useState(false);useEffect(()=>setBroken(false),[src]);
 return <span className={className}>{src&&!broken?<img loading="lazy" src={src} alt="" onError={()=>setBroken(true)}/>:covers?.length?<span className={"cover-collage"+(covers.length===1?" single":"")}>{covers.slice(0,4).map((c,i)=><img key={i} loading="lazy" src={c} alt=""/>)}</span>:<Icon size={className==="detail-cover"?64:24}/>}</span>;
}
function PlaylistEditor({u,value,onClose,onSaved}:{u:User,value?:Playlist,onClose:()=>void,onSaved:(p:Playlist)=>void}){
 const [title,setTitle]=useState(value?.title??""),[description,setDescription]=useState(value?.description??""),[cover,setCover]=useState<string|null>(value?.cover??null),[busy,setBusy]=useState(false),[err,setErr]=useState("");
 const createAttempt=useRef<{signature:string;id:string}|null>(null);
 const submit=async(e:React.FormEvent)=>{e.preventDefault();if(busy)return;setBusy(true);setErr("");try{const signature=JSON.stringify([title.trim(),description,cover]);if(!value&&createAttempt.current?.signature!==signature)createAttempt.current={signature,id:requestToken()};const p=await request<Playlist>(value?"data/playlists/"+value.id:"data/playlists",u,{title:title.trim(),description,cover,...(value?{version:value.version}:{request_id:createAttempt.current?.id})},value?"PATCH":"POST");changed(u.id);onSaved(p);onClose()}catch(e){setErr(errorText(e))}finally{setBusy(false)}};
 return <Dialog title={value?"Редактировать плейлист":"Новый плейлист"} onClose={onClose}><form className="music-form" onSubmit={submit}><label>Название<input autoFocus required maxLength={120} value={title} onChange={e=>setTitle(e.target.value)}/></label><label>Описание<textarea maxLength={500} value={description} onChange={e=>setDescription(e.target.value)}/></label><label className="cover-picker"><Cover src={cover} Icon={ListMusic}/><span>Своя обложка или автоматическая</span><input type="file" accept="image/png,image/jpeg,image/webp" onChange={e=>{const f=e.target.files?.[0];if(!f)return;if(f.size>400000){setErr("Выберите изображение до 400 КБ.");return}const reader=new FileReader();reader.onload=()=>setCover(String(reader.result));reader.readAsDataURL(f)}}/></label>{cover&&<button type="button" onClick={()=>setCover(null)}>Автоматическая обложка</button>}{err&&<p role="alert">{err}</p>}<button className="main-listen" type="submit" disabled={busy||!title.trim()}>{busy?"Сохраняем…":"Сохранить"}</button></form></Dialog>
}
function AddPlaylist({u,trackIds,onClose}:{u:User,trackIds:number[],onClose:()=>void}){
 const lists=usePlaylists(u),[err,setErr]=useState(""),[busy,setBusy]=useState(false),[create,setCreate]=useState(false);
 const add=async(p:Playlist)=>{setBusy(true);setErr("");try{await request("data/playlists/"+p.id+"/tracks",u,{track_ids:trackIds,version:p.version},"POST");changed(u.id);onClose()}catch(e){setErr(errorText(e));void lists.refetch()}finally{setBusy(false)}};
 return create?<PlaylistEditor u={u} onClose={()=>setCreate(false)} onSaved={p=>void add(p)}/>:<Dialog title={"Добавить в плейлист ("+trackIds.length+")"} onClose={onClose}><button className="music-action" onClick={()=>setCreate(true)} disabled={busy}><Plus size={18}/> Новый плейлист</button>{lists.isPending?<p>Загрузка…</p>:lists.isError?<p role="alert">Не удалось загрузить плейлисты.</p>:lists.data?.map(p=><button type="button" className="playlist-choice" key={p.id} onClick={()=>void add(p)} disabled={busy}><Cover src={p.cover} Icon={ListMusic}/><span>{p.title}</span></button>)}{lists.hasNextPage&&<button disabled={busy||lists.isFetchingNextPage} onClick={()=>void lists.fetchNextPage()}>Ещё плейлисты</button>}{err&&<p role="alert">{err}</p>}</Dialog>
}
function ChooseTracks({u,playlist,onClose,onSaved}:{u:User;playlist:Playlist;onClose:()=>void;onSaved:()=>void}){
 const [query,setQuery]=useState(""),[term,setTerm]=useState(""),[ids,setIds]=useState<number[]>([]),[busy,setBusy]=useState(false),[err,setErr]=useState("");
 useEffect(()=>{const t=setTimeout(()=>setTerm(query),250);return()=>clearTimeout(t)},[query]);
 const q=useInfiniteQuery({queryKey:["music","addTracks",u.id,term],queryFn:({signal,pageParam})=>fetchMusic<MusicCatalog>("search?"+new URLSearchParams({q:term,category:"tracks",offset:String(pageParam),limit:"50"}),signal),initialPageParam:0,getNextPageParam:last=>last.next_offset??undefined});
 const existing=new Set(playlist.tracks?.map(t=>t.id)??[]);
 const save=async()=>{setBusy(true);setErr("");try{await request("data/playlists/"+playlist.id+"/tracks",u,{track_ids:ids,version:playlist.version},"POST");changed(u.id);onSaved();onClose()}catch(e){setErr(errorText(e))}finally{setBusy(false)}};
 return <Dialog title="Добавить треки" onClose={onClose}><div className="music-form"><label>Поиск музыки<input autoFocus value={query} onChange={e=>setQuery(e.target.value)}/></label></div>{q.isPending?<p>Загрузка…</p>:q.isError?<p role="alert">{errorText(q.error)}</p>:<div className="choose-tracks">{q.data?.pages.flatMap(p=>p.tracks).map(t=><label className="playlist-choice" key={t.id}><input type="checkbox" disabled={existing.has(t.id)} checked={existing.has(t.id)||ids.includes(t.id)} onChange={e=>setIds(v=>e.target.checked?[...v,t.id]:v.filter(id=>id!==t.id))}/><Cover src={t.cover}/><span><strong>{t.title}</strong><br/><small>{t.artist}</small></span></label>)}{q.hasNextPage&&<button disabled={q.isFetchingNextPage} onClick={()=>void q.fetchNextPage()}>Показать ещё</button>}</div>}<p>Выбрано: {ids.length}</p><button className="main-listen" disabled={busy||!ids.length} onClick={()=>void save()}>Добавить выбранные</button>{err&&<p role="alert">{err}</p>}</Dialog>
}
function MetadataRow({track,compact=false}:{track:MetadataTrack;compact?:boolean}){
 const link=providerPage(track);
 const [open,setOpen]=useState(false);
 const dialog=useRef<HTMLDialogElement>(null);
 useEffect(()=>{
   if(!open)return;
   const node=dialog.current!;
   node.showModal();
   return usePlayer.subscribe(s=>{if(!s.paused && !s.busy)node.close()});
 },[open]);
 const caption=link?"Слушать в плеере SoundCloud":sourceLabel[track.provider]+(track.source_origin==="metadata_api"?" · Онлайн · Нет аудио":" · Нет аудио")+(track.source_origin==="test_fixture"?" · тест":track.source_origin==="authorized_export"?" · снимок":"");
 return <div className={(compact?"favorite-row":"music-row")+" metadata-search-row"} data-provider={track.provider} data-catalog-key={track.key}>
   {link?.embed?<button className="provider-action" aria-label={caption+" · "+track.title} onClick={()=>{
     const player=usePlayer.getState();
     if(player.track)player.pause();
     setOpen(true);
   }}><Play size={20}/></button>:<span className="metadata-cover"><Cover/></span>}
   {open&&link?.embed&&<dialog className="provider-dialog" ref={dialog} onClose={()=>setOpen(false)} aria-label="SoundCloud">
     <header><strong>{track.title}</strong><button aria-label="Закрыть" onClick={()=>dialog.current?.close()}><X/></button></header>
     <iframe title={"SoundCloud · "+track.title} src={link.embed} allow="autoplay" referrerPolicy="no-referrer"/>
   </dialog>}
   <span className={compact?"favorite-track-copy":"music-row-text"}><strong>{track.title}</strong><span>{track.artists.join(", ")}</span><small title={caption}>{caption}</small></span>
   <time>{duration(track.duration_ms==null?null:track.duration_ms/1000)}</time>
 </div>;
}
type RowsProps={tracks:Track[];u:User;context?:Context;onRemove?:(id:number)=>void;onMove?:(from:number,to:number)=>void;numbered?:boolean;onLocalDelete?:(id:number)=>void;busy?:boolean;preview?:number;compactFavorites?:boolean;searchEntries?:SearchEntry<Track>[]};
export function Rows({tracks,preview,u,context="library",onRemove,onMove,numbered,onLocalDelete,busy=false,compactFavorites=false,searchEntries}:RowsProps){
 const reactions=useReactionData(u),qc=useQueryClient(),play=usePlayer(s=>s.playTrack),active=usePlayer(s=>s.track?.id),[pending,setPending]=useState<number[]>([]),locks=useRef(new Set<number>()),[err,setErr]=useState(""),[menu,setMenu]=useState<number|null>(null),[selection,setSelection]=useState<number[]>([]),[add,setAdd]=useState<number[]|null>(null),drag=useRef<number|null>(null);
 const react=async(t:Track,wanted:Reaction)=>{
   if(locks.current.has(t.id))return;locks.current.add(t.id);setPending(v=>[...v,t.id]);setErr("");
   const prior=reactions.data?(reactions.data.reactions[t.id]??"neutral"):(t.reaction??(t.liked?"like":"neutral"));
   try{const r=await request<{reaction:Reaction;liked:boolean}>("data/reactions/"+t.id,u,{reaction:prior===wanted?"neutral":wanted},"PUT");qc.setQueryData<{reactions:Record<number,Reaction>}>(["data","reactions",u.id],old=>({reactions:{...(old?.reactions??{}),[t.id]:r.reaction}}));const player=usePlayer.getState();usePlayer.setState({reactions:{...player.reactions,[t.id]:r.reaction},queue:player.queue.map(x=>x.id===t.id?{...x,liked:r.liked}:x),...(player.track?.id===t.id?{track:{...player.track,liked:r.liked}}:{})});changed(u.id)}catch(e){setErr(errorText(e))}finally{locks.current.delete(t.id);setPending(v=>v.filter(id=>id!==t.id))}
 };
 const reactionFor=(t:Track):Reaction=>reactions.data?(reactions.data.reactions[t.id]??"neutral"):(t.reaction??(t.liked?"like":"neutral"));
 const mobile=useMobilePages(),compact=compactFavorites||mobile;
 const favoriteTrack=compact?tracks.find(t=>t.id===menu):undefined;
 const entries:SearchEntry<Track>[]=searchEntries??tracks.map(track=>({kind:"local",track}));
 const toggleSelection=(id:number)=>setSelection(v=>v.includes(id)?v.filter(x=>x!==id):[...v,id]);
 if(compact)return <div className="music-list favorite-list">
   {err&&<p role="alert">{err}</p>}
   {selection.length>0&&<div className="selection-bar"><span>Выбрано: {selection.length}</span><button className="music-action" onClick={()=>setAdd(selection)}><ListPlus size={17}/> В плейлист</button><button onClick={()=>setSelection([])}>Снять выбор</button></div>}
   {entries.slice(0,preview).map(entry=>{if(entry.kind==="metadata")return <MetadataRow key={entry.track.key} track={entry.track} compact/>;const t=entry.track;return <div key={t.id} className={"favorite-row"+(active===t.id?" active-track":"")+(selection.includes(t.id)?" selected-track":"")}>
     <button type="button" className="favorite-play" disabled={t.playable===false} aria-label={(t.playable===false?"Недоступно: ":"Слушать ")+t.title+" — "+t.artist} aria-current={active===t.id?true:undefined} onClick={()=>play(t,tracks.filter(x=>x.playable!==false),context)}>
       <span className="favorite-cover"><Cover src={t.cover}/>{selection.includes(t.id)?<Check className="favorite-play-mark" size={18}/>:active===t.id?<Play className="favorite-play-mark" size={16} fill="currentColor"/>:null}</span>
       <span className="favorite-track-copy"><strong>{compactFavorites&&/\s*\(explicit\)$/i.test(t.title)?<>{t.title.replace(/\s*\(explicit\)$/i,"")} <b className="lib-explicit" title="Ненормативная лексика">E</b></>:t.title}</strong><span>{t.artist}{numbered&&t.track_number!=null?" · № "+t.track_number:""}</span>{t.playable===false&&<small>Нет доступного аудио</small>}{t.version_label&&<small>{t.version_label}</small>}{entry.matchedSource&&<small data-matched-source={entry.matchedSource}>{sourceLabel[entry.matchedSource]} · из библиотеки</small>}</span>
     </button>
     {compactFavorites&&<>
      <button className="lib-like" aria-label={(reactionFor(t)==="like"?"Убрать из любимых: ":"Добавить в любимые: ")+t.title} aria-pressed={reactionFor(t)==="like"} disabled={pending.includes(t.id)} onClick={()=>void react(t,"like")}><Heart size={18} fill={reactionFor(t)==="like"?"currentColor":"none"}/></button>
      <span className="lib-time">{duration(t.duration)}</span>
     </>}
     <button type="button" className="favorite-overflow" aria-label={"Действия: "+t.title} aria-haspopup="dialog" aria-expanded={menu===t.id} onClick={()=>setMenu(t.id)}><MoreHorizontal size={22}/></button>
   </div>})}
   {favoriteTrack&&<Dialog title="Действия с треком" variant="favorite-sheet" onClose={()=>setMenu(null)}><div className="favorite-menu-heading"><Cover src={favoriteTrack.cover}/><div><strong>{favoriteTrack.title}</strong><small>{favoriteTrack.artist}{favoriteTrack.duration!=null&&Number.isFinite(favoriteTrack.duration)?" · "+duration(favoriteTrack.duration):""}</small>{favoriteTrack.playable===false&&<small>Нет доступного аудио</small>}</div></div><div className="favorite-quick-actions">
     <button type="button" aria-label="Воспроизвести следующим" disabled={favoriteTrack.playable===false} onClick={()=>{usePlayer.getState().playNext(favoriteTrack);setMenu(null)}}><span><Play size={22}/></span><small>Следующим</small></button>
     <button type="button" aria-label="Добавить в очередь" disabled={favoriteTrack.playable===false} onClick={()=>{usePlayer.getState().enqueue(favoriteTrack);setMenu(null)}}><span><ListPlus size={22}/></span><small>В очередь</small></button>
     <button type="button" aria-label="Добавить в плейлист" onClick={()=>{setAdd([favoriteTrack.id]);setMenu(null)}}><span><ListMusic size={22}/></span><small>В плейлист</small></button>
   </div><div className="favorite-menu-actions fd-context-group">
     <button type="button" className={reactionFor(favoriteTrack)==="like"?"fd-context-selected":""} disabled={pending.includes(favoriteTrack.id)} onClick={()=>{void react(favoriteTrack,"like");setMenu(null)}}><Heart size={20} aria-hidden="true" fill={reactionFor(favoriteTrack)==="like"?"currentColor":"none"}/><span>{reactionFor(favoriteTrack)==="like"?"Убрать из любимых":"Добавить в любимые"}</span></button>
     <button type="button" className={reactionFor(favoriteTrack)==="dislike"?"fd-context-selected":""} disabled={pending.includes(favoriteTrack.id)} onClick={()=>{void react(favoriteTrack,"dislike");setMenu(null)}}><ThumbsDown size={20} aria-hidden="true" fill={reactionFor(favoriteTrack)==="dislike"?"currentColor":"none"}/><span>{reactionFor(favoriteTrack)==="dislike"?"Отменить дизлайк":"Не нравится"}</span></button>
     <button type="button" onClick={()=>{toggleSelection(favoriteTrack.id);setMenu(null)}}><Check size={20} aria-hidden="true"/><span>{selection.includes(favoriteTrack.id)?"Снять выбор":"Выбрать трек"}</span></button>
   </div><div className="favorite-menu-actions fd-context-group">
     <Link to={"/artist/"+encodeURIComponent(favoriteTrack.artist_id??favoriteTrack.artist)} state={{name:favoriteTrack.artist}} onClick={()=>setMenu(null)}><UserRound size={20} aria-hidden="true"/><span>К исполнителю</span><ChevronRight className="fd-context-chevron" size={17} aria-hidden="true"/></Link>
     {favoriteTrack.album&&favoriteTrack.album_id&&<Link to={"/album/"+encodeURIComponent(favoriteTrack.album_id)} state={{title:favoriteTrack.album,artist:favoriteTrack.artist}} onClick={()=>setMenu(null)}><Disc3 size={20} aria-hidden="true"/><span>К альбому</span><ChevronRight className="fd-context-chevron" size={17} aria-hidden="true"/></Link>}
   </div>{(onMove||onRemove||onLocalDelete)&&<div className="favorite-menu-actions fd-context-group">
     {onMove&&<><button type="button" disabled={busy||tracks[0]?.id===favoriteTrack.id} onClick={()=>{const i=tracks.findIndex(t=>t.id===favoriteTrack.id);onMove(i,i-1);setMenu(null)}}><ArrowUp size={20} aria-hidden="true"/><span>Выше</span></button><button type="button" disabled={busy||tracks.at(-1)?.id===favoriteTrack.id} onClick={()=>{const i=tracks.findIndex(t=>t.id===favoriteTrack.id);onMove(i,i+1);setMenu(null)}}><ArrowDown size={20} aria-hidden="true"/><span>Ниже</span></button></>}
     {onRemove&&<button type="button" className="fd-context-danger" disabled={busy} onClick={()=>{onRemove(favoriteTrack.id);setMenu(null)}}><Trash2 size={20} aria-hidden="true"/><span>Убрать из плейлиста</span></button>}
     {onLocalDelete&&<button type="button" className="fd-context-danger" disabled={busy} onClick={()=>{onLocalDelete(favoriteTrack.id);setMenu(null)}}><Trash2 size={20} aria-hidden="true"/><span>Удалить локальную копию</span></button>}
   </div>}
</Dialog>}
   {add&&<AddPlaylist u={u} trackIds={add} onClose={()=>{setAdd(null);setSelection([])}}/>}
 </div>;
 return <div className="music-list">{err&&<p role="alert">{err}</p>}{selection.length>0&&<div className="selection-bar"><span>Выбрано: {selection.length}</span><button className="music-action" onClick={()=>setAdd(selection)}><ListPlus size={17}/> В плейлист</button><button onClick={()=>setSelection([])}>Снять выбор</button></div>}
 {entries.map((entry,i)=>{if(entry.kind==="metadata")return <MetadataRow key={entry.track.key} track={entry.track}/>;const t=entry.track;const reaction=reactions.data?(reactions.data.reactions[t.id]??"neutral"):(t.reaction??(t.liked?"like":"neutral"));return <div key={t.id} className={"music-row"+(active===t.id?" active-track":"")} draggable={!!onMove&&!busy} onDragStart={e=>{drag.current=i;e.dataTransfer.setData("text/plain",String(t.id));e.dataTransfer.effectAllowed="move"}} onDragOver={e=>{if(onMove)e.preventDefault()}} onDrop={e=>{e.preventDefault();if(drag.current!==null&&drag.current!==i)onMove?.(drag.current,i);drag.current=null}}>
 <input className="track-check" type="checkbox" aria-label={"Выбрать "+t.title} checked={selection.includes(t.id)} onChange={e=>setSelection(v=>e.target.checked?[...v,t.id]:v.filter(id=>id!==t.id))}/>
 {numbered&&<span className="track-index">{t.track_number??i+1}</span>}
 <button className="track-play" disabled={t.playable===false} onClick={()=>play(t,tracks.filter(x=>x.playable!==false),context)} aria-label={t.playable===false?"Недоступно: "+t.title:"Слушать "+t.title}><Cover src={t.cover}/><Play size={16} className="track-play-icon"/></button>
 <span className="music-row-text"><button className="title-button" disabled={t.playable===false} onClick={()=>play(t,tracks.filter(x=>x.playable!==false),context)}>{t.title}</button><Link className="artist-link" to={"/artist/"+encodeURIComponent(t.artist_id??t.artist)} state={{name:t.artist}}>{t.artist}</Link>{t.album&&t.album_id&&<Link className="album-link" to={"/album/"+encodeURIComponent(t.album_id)} state={{title:t.album,artist:t.artist}}> · {t.album}</Link>}{t.playable===false&&<small className="local-meta">Нет разрешённого аудио</small>}{t.version_label&&<small className="local-meta">{t.version_label}</small>}{entry.matchedSource&&<small className="local-meta" data-matched-source={entry.matchedSource}>{sourceLabel[entry.matchedSource]} · из библиотеки</small>}{t.mode==="local"&&<small className="local-meta">{[t.year,t.track_number?"№ "+t.track_number:null,t.artists?.length? t.artists.join(", "):null].filter(Boolean).join(" · ")}</small>}</span>
 <time>{duration(t.duration)}</time><button aria-label={reaction==="like"?"Убрать из любимых":"Добавить в любимые"} title="Лайк" className={"fav"+(reaction==="like"?" on":"")} disabled={pending.includes(t.id)} onClick={()=>void react(t,"like")}><Heart size={20} fill={reaction==="like"?"currentColor":"none"}/></button>
 <button aria-label={reaction==="dislike"?"Отменить дизлайк":"Дизлайк"} title="Дизлайк" className={"fav dislike"+(reaction==="dislike"?" on":"")} disabled={pending.includes(t.id)} onClick={()=>void react(t,"dislike")}><ThumbsDown size={18} fill={reaction==="dislike"?"currentColor":"none"}/></button>
 <button aria-label={"Действия: "+t.title} onClick={()=>setMenu(menu===t.id?null:t.id)}><MoreHorizontal size={19}/></button>
 {menu===t.id&&<div className="track-actions"><button disabled={pending.includes(t.id)} onClick={()=>{void react(t,"dislike");setMenu(null)}}>{reaction==="dislike"?"Отменить дизлайк":"Дизлайк"}</button><button onClick={()=>{setAdd([t.id]);setMenu(null)}}>Добавить в плейлист</button><button disabled={t.playable===false} onClick={()=>{usePlayer.getState().enqueue(t);setMenu(null)}}>Добавить в очередь</button><button disabled={t.playable===false} onClick={()=>{usePlayer.getState().playNext(t);setMenu(null)}}>Воспроизвести следующим</button>{onMove&&<><button disabled={i===0||busy} onClick={()=>{onMove(i,i-1);setMenu(null)}}><ArrowUp size={15}/> Выше</button><button disabled={i===tracks.length-1||busy} onClick={()=>{onMove(i,i+1);setMenu(null)}}><ArrowDown size={15}/> Ниже</button></>}{onRemove&&<button disabled={busy} onClick={()=>{onRemove(t.id);setMenu(null)}}>Убрать из плейлиста</button>}{onLocalDelete&&<button onClick={()=>{onLocalDelete(t.id);setMenu(null)}}>Удалить локальную копию</button>}</div>}
 </div>})}{add&&<AddPlaylist u={u} trackIds={add} onClose={()=>{setAdd(null);setSelection([])}}/>}</div>;
}
function Tiles({data,cat,create}:{data:MusicCatalog;create?:()=>void;cat:"artists"|"albums"|"playlists"}){
 const items=cat==="artists"?data.artists.map(a=>({id:a.id,name:a.name,subtitle:"Исполнитель",icon:UserRound,link:"/artist/",cover:a.cover??a.photo,state:{name:a.name,cover:a.cover??a.photo}})):cat==="albums"?data.albums.map(a=>({id:a.id,name:a.title,subtitle:a.artist,icon:Disc3,link:"/album/",cover:a.cover,state:{title:a.title,artist:a.artist,year:a.year,cover:a.cover}})):data.playlists.map(p=>({id:p.id,name:p.title,subtitle:p.count!=null?trackCount(p.count):"Плейлист",icon:ListMusic,link:"/playlist/",cover:p.cover,state:{title:p.title,cover:p.cover,covers:p.covers}}));
 return <div className={"music-tiles "+cat}>{create&&<button className="music-tile lib-new" onClick={create}><span className="tile-cover"><Plus size={36}/></span><strong>Новый плейлист</strong></button>}{items.map(({id,name,subtitle,icon,link,cover,state})=><Link className="music-tile" key={id} to={link+encodeURIComponent(id)} state={state}><Cover className="tile-cover" Icon={icon} src={cover} covers={"covers" in state?state.covers as string[]:undefined}/><strong>{name}</strong><em>{subtitle}</em></Link>)}</div>;
}
function Tabs({items,selected,onPick}:{items:{key:string,label:string}[],selected:string,onPick:(c:string)=>void}){
 return <div className="music-tabs" role="tablist">{items.map((c,i)=><button type="button" key={c.key} role="tab" aria-selected={selected===c.key} tabIndex={selected===c.key?0:-1} className={selected===c.key?"selected":""} onClick={()=>onPick(c.key)} onKeyDown={e=>{if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();const n=(i+(e.key==="ArrowRight"?1:-1)+items.length)%items.length;onPick(items[n].key);(e.currentTarget.parentElement?.children[n] as HTMLElement)?.focus()}}}>{c.label}</button>)}</div>;
}
const emptyData=():MusicCatalog=>({tracks:[],artists:[],albums:[],playlists:[]});
function merged(pages:MusicCatalog[]):MusicCatalog {const d=emptyData();for(const p of pages){for(const k of ["tracks","artists","albums","playlists"] as const){const existing=new Set(d[k].map(x=>String(x.id)));(d[k] as {id:number|string}[]).push(...p[k].filter(x=>!existing.has(String(x.id))))}}return d}
function useMetadataSource(uid:number,q:string,category:Cat,provider:MetadataProvider,enabled:boolean){
 return useInfiniteQuery({queryKey:["music","metadata-search",uid,q,category,provider],
   queryFn:({signal,pageParam})=>fetchMusic<MetadataPage>("search/metadata?"+new URLSearchParams({q,provider,limit:"40",...(pageParam?{cursor:pageParam}:{})}),signal),
   initialPageParam:null as string|null,getNextPageParam:last=>last.next_cursor??undefined,
   enabled,staleTime:15000,gcTime:300000,retry:false});
}
export function SearchPage({u}:{u:User}){
 const mobile=useMobilePages(),{recent,remember,clear}=useRecentSearches(u.id),searchRef=useRef<HTMLInputElement>(null);
 const [params,setParams]=useSearchParams(),term=params.get("q")||"",[debounced,setDebounced]=useState(term),cat=(cats.some(c=>c.key===params.get("category"))?params.get("category"):"all") as Cat;
 useEffect(()=>{const t=setTimeout(()=>setDebounced(term),260);return()=>clearTimeout(t)},[term]);
 const result=useInfiniteQuery({queryKey:["music","search",u.id,debounced,cat],queryFn:({signal,pageParam})=>fetchMusic<MusicCatalog>("search?"+new URLSearchParams({q:debounced,category:cat,offset:String(pageParam),limit:String(pageSize)}),signal),initialPageParam:0,getNextPageParam:last=>last.next_offset??undefined,enabled:!!debounced.trim()&&debounced===term,staleTime:15000,gcTime:30*60*1000});
 const modeQuery=useQuery({queryKey:["music","mode",u.id],queryFn:({signal})=>fetchMusic<MusicMode>("mode",signal),staleTime:30000});
 const enabledSources=metadataProviders.filter(p=>modeQuery.data?.metadata_sources?.includes(p));
 const active=debounced===term&&debounced.trim().length>=2&&(cat==="all"||cat==="tracks");
 const yandex=useMetadataSource(u.id,debounced,cat,"yandex",active&&enabledSources.includes("yandex"));
 const soundcloud=useMetadataSource(u.id,debounced,cat,"soundcloud",active&&enabledSources.includes("soundcloud"));
 const hitmo=useMetadataSource(u.id,debounced,cat,"hitmo",active&&enabledSources.includes("hitmo"));
 const current=debounced===term&&!!term.trim(),showSources=current&&(cat==="all"||cat==="tracks")&&debounced.trim().length>=2;
 const sources={yandex,soundcloud,hitmo};
 const data=current&&result.data?merged(result.data.pages):null;
 const entries=mergeMetadataTracks(data?.tracks??[],showSources?{yandex:enabledSources.includes("yandex")?yandex.data?.pages:undefined,soundcloud:enabledSources.includes("soundcloud")?soundcloud.data?.pages:undefined,hitmo:enabledSources.includes("hitmo")?hitmo.data?.pages:undefined}:{});
 const localOrdered=entries.flatMap(e=>e.kind==="local"?[e.track]:[]);
 const awaiting=current&&(result.isPending||showSources&&(modeQuery.isPending||enabledSources.some(p=>sources[p].isPending)));
 const hasAny=entries.length>0||!!data&&[data.artists,data.albums,data.playlists].some(v=>v.length>0);
 const mode=result.data?.pages[0]?.mode;
 const putTerm=(value:string)=>setParams(p=>{const next=new URLSearchParams(p);next.set("q",value);return next},{replace:true});
 const sourceErrors=showSources?enabledSources.filter(p=>sources[p].isError||sources[p].data?.pages.some(x=>x.status!=="ok"&&x.status!=="disabled")):[];
 const more=current&&(result.hasNextPage||showSources&&enabledSources.some(p=>sources[p].hasNextPage));
 const busy=result.isFetchingNextPage||metadataProviders.some(p=>sources[p].isFetchingNextPage);
 const loadMore=()=>{if(result.hasNextPage)void result.fetchNextPage();if(showSources)for(const p of enabledSources)if(sources[p].hasNextPage)void sources[p].fetchNextPage()};
 return <section className="content-page music-page search-page"><h1>{mobile?"Поиск":"Результаты поиска"}</h1>{mobile&&<form className="mobile-search-form" role="search" autoComplete="off" onSubmit={e=>{e.preventDefault();remember(term);searchRef.current?.blur()}}><Search size={20}/><input ref={searchRef} aria-label="Поиск музыки" placeholder="Трек, исполнитель, альбом" type="search" id="fd-music-search" name="music-search-query" inputMode="search" enterKeyHint="search" autoComplete="off" autoCorrect="off" autoCapitalize="off" spellCheck={false} maxLength={160} value={term} onChange={e=>putTerm(e.target.value)}/>{term&&<button type="button" aria-label="Очистить поиск" onClick={()=>{putTerm("");searchRef.current?.focus()}}><X size={20}/></button>}</form>}
 {mobile&&!term.trim()&&recent.length>0&&<div className="recent-searches"><header><h2>Недавние запросы</h2><button type="button" onClick={clear}>Очистить</button></header>{recent.map(query=><button key={query} type="button" onClick={()=>putTerm(query)}><Search size={18}/><span>{query}</span></button>)}</div>}{import.meta.env.MODE!=="staging"&&mode==="preview"&&<p className="subtle">Демонстрационный каталог</p>}<Tabs items={cats} selected={cat} onPick={c=>setParams(p=>{const next=new URLSearchParams(p);next.set("category",c);return next},{replace:true})}/>
 {!term.trim()?<p className="subtle">Введите название трека, исполнителя, альбома или плейлиста.</p>:debounced!==term?<p role="status">Поиск…</p>:<>
 {result.isError&&<p role="alert">Локальный поиск временно недоступен. <button onClick={()=>void result.refetch()}>Повторить</button></p>}
 {sourceErrors.map(p=><p className="subtle" role="status" key={p}>{sourceLabel[p]}: источник временно недоступен. <button onClick={()=>void sources[p].refetch()}>Повторить</button></p>)}
 {awaiting&&<p role="status">{hasAny?"Дополнительный поиск…":"Поиск…"}</p>}
 {!awaiting&&!hasAny&&!result.isError&&!sourceErrors.length&&<p>Ничего не найдено.</p>}
 {hasAny&&<div className="search-results" onClickCapture={e=>{if(mobile&&(e.target as HTMLElement).closest("a,.favorite-play,.track-play,.title-button"))remember(term)}}>
 {(cat==="tracks"||cat==="all")&&(entries.length>0?<><h2>Треки</h2><Rows tracks={localOrdered} searchEntries={entries} u={u} context="search"/></>:cat==="tracks"&&!awaiting&&<p>Треки не найдены.</p>)}
 {data&&(["artists","albums","playlists"] as const).map(k=>(cat==="all"||cat===k)&&(data[k].length>0?<div key={k}><h2>{cats.find(c=>c.key===k)?.label}</h2><Tiles data={data} cat={k}/></div>:cat===k&&!awaiting&&<p key={k}>Нет результатов в этой категории.</p>))}
 {more&&<button className="load-more music-action" disabled={busy} onClick={loadMore}>{busy?"Загрузка…":"Показать ещё"}</button>}
 </div>}</>}</section>;
}
type ImportPreview={id:string|number;title:string;total:number;cover?:string;synthetic?:boolean;status?:string;preview_tracks?:{title:string;artist:string;duration?:number;status?:string;track_id?:number|null}[]};
type ImportJob={id:string|number;status:string;total:number;added:number;duplicates:number;not_found:number;review:number;errors:number;playlist_id?:number;synthetic?:boolean;processed?:number};
function ImportDialog({u,onClose}:{u:User,onClose:()=>void}){
 const [provider,setProvider]=useState<"yandex"|"vk">("yandex"),[url,setUrl]=useState(""),[preview,setPreview]=useState<ImportPreview|null>(null),[target,setTarget]=useState(""),[title,setTitle]=useState(""),[err,setErr]=useState(""),[busy,setBusy]=useState(false);
 const playlists=usePlaylists(u),mode=useQuery({queryKey:["music","mode",u.id],queryFn:()=>fetchMusic<MusicMode>("mode")});
 const syntheticMode=import.meta.env.MODE!=="staging"&&mode.data?.mode==="preview";const allowed=!!u.rights.available[provider==="yandex"?"import_yandex":"import_vk"]&&(syntheticMode||mode.data?.mode==="staging"||mode.data?.mode==="external");
 const example=import.meta.env.MODE==="staging"?"":provider==="yandex"?"https://music.yandex.ru/users/demo/playlists/1?fixture_count=5":"https://vk.com/music/playlist/0_1?fixture_count=5";
 const inspect=async(e:React.FormEvent)=>{e.preventDefault();setBusy(true);setErr("");try{const p=await request<ImportPreview>("data/imports/preview",u,{provider,url},"POST");setPreview(p);setTitle(p.title)}catch(e){setErr(errorText(e))}finally{setBusy(false)}};
 const start=async()=>{if(!preview)return;setBusy(true);setErr("");try{await request<ImportJob>("data/imports",u,{preview_id:preview.id,...(target?{playlist_id:Number(target)}:{title})},"POST");changed(u.id);onClose()}catch(e){setErr(errorText(e))}finally{setBusy(false)}};
 return <Dialog title="Импорт плейлиста" onClose={onClose}><p className="subtle">{import.meta.env.MODE!=="staging"&&syntheticMode?"Локальная проверка на синтетических данных, без реальных запросов.":allowed?"Разрешённый тестовый импорт. Используйте согласованный небольшой плейлист.":"Импорт пока недоступен в этом режиме."}</p>{!preview?<form className="music-form" onSubmit={inspect}><label>Сервис<select value={provider} onChange={e=>{setProvider(e.target.value as "yandex"|"vk");setUrl("")}}><option value="yandex">Яндекс Музыка</option><option value="vk">ВКонтакте</option></select></label><label>Ссылка на плейлист<input type="url" required value={url} onChange={e=>setUrl(e.target.value)} placeholder="https://..."/></label>{import.meta.env.MODE!=="staging"&&syntheticMode&&<button type="button" className="music-action" onClick={()=>setUrl(example)}>Использовать тестовый пример</button>}<button className="main-listen" disabled={busy||!allowed}>Предпросмотр</button></form>:<div className="music-form"><div className="import-summary"><Cover src={preview.cover} Icon={ListMusic}/><strong>{preview.title}</strong><span>{preview.total} треков</span></div>{preview.status&&preview.status!=="preview"&&<p role="status">Такая операция уже существует. Проверьте раздел прогресса импорта.</p>}{preview.preview_tracks?.length?<ul className="import-preview-list">{preview.preview_tracks.map((t,i)=><li key={i}><strong>{t.title}</strong><small>{t.artist} · {duration(t.duration)}{t.track_id==null?" · нет соответствия":""}</small></li>)}</ul>:null}<label>Добавить в<select value={target} onChange={e=>setTarget(e.target.value)}><option value="">Создать новый плейлист</option>{playlists.data?.map(p=><option key={p.id} value={p.id}>{p.title}</option>)}</select></label>{playlists.hasNextPage&&<button onClick={()=>void playlists.fetchNextPage()} disabled={playlists.isFetchingNextPage}>Ещё плейлисты</button>}{!target&&<label>Название<input value={title} onChange={e=>setTitle(e.target.value)}/></label>}<button className="main-listen" disabled={busy||(!target&&!title.trim())||!!preview.status&&preview.status!=="preview"} onClick={()=>void start()}>{import.meta.env.MODE!=="staging"&&preview.synthetic?"Подтвердить локальный импорт":"Подтвердить импорт"}</button><button onClick={()=>setPreview(null)}>Назад</button></div>}{err&&<p role="alert">{err}</p>}</Dialog>;
}
function ImportStatus({u}:{u:User}){
 const qc=useQueryClient(),lastDone=useRef("");
 const q=useQuery({queryKey:["data","imports",u.id],queryFn:()=>request<ImportJob[]|{items?:ImportJob[];jobs?:ImportJob[];imports?:ImportJob[]}>("data/imports"),refetchInterval:q=>{const x=q.state.data;const a=Array.isArray(x)?x:(x?.items??x?.jobs??[]);return a.some(j=>["running","queued","pending","processing","preview"].includes(j.status))?1000:false},select:r=>Array.isArray(r)?r:(r.items??r.jobs??r.imports??[])});
 const [err,setErr]=useState("");
 const jobs=q.data??[];useEffect(()=>{const done=jobs.filter(j=>["completed","cancelled","failed"].includes(j.status)).map(j=>j.id+":"+j.status).join(",");if(done!==lastDone.current){lastDone.current=done;void qc.invalidateQueries({queryKey:["data","library"]});void qc.invalidateQueries({queryKey:["data","playlists"]})}},[jobs,qc]);if(!jobs.length&&!err)return null;
 return <div className="import-status"><h2>Импорт</h2>{jobs.slice(0,20).map(j=><div className="import-job" key={j.id}><strong>{import.meta.env.MODE!=="staging"&&j.synthetic?"Тестовый импорт":"Импорт"} · {({preview:"Предпросмотр",running:"Выполняется",queued:"В очереди",completed:"Завершён",cancelled:"Отменён",failed:"Ошибка",error:"Ошибка"} as Record<string,string>)[j.status]??j.status}</strong><progress value={Math.min(j.total,j.processed??j.added+j.duplicates+j.not_found+j.review+j.errors)} max={j.total||1}/><p>Всего: {j.total} · Добавлено: {j.added} · Уже было: {j.duplicates} · Не найдено: {j.not_found} · Проверка: {j.review} · Ошибки: {j.errors}</p>{["queued","running","pending","processing","preview"].includes(j.status)&&<button onClick={async()=>{try{await request("data/imports/"+j.id+"/cancel",u,{},"POST");changed(u.id)}catch(e){setErr(errorText(e))}}}>Отменить</button>}{(["cancelled","error","failed"].includes(j.status)||(j.status==="completed"&&(j.not_found>0||j.errors>0)))&&<button onClick={async()=>{try{const retried=await request<ImportJob>("data/imports/"+j.id+"/retry",u,{},"POST");changed(u.id);if(retried.status==="preview")setErr("Повторите предпросмотр с той же ссылкой и подтвердите импорт.")}catch(e){setErr(errorText(e))}}}>Повторить попытку</button>}</div>)}{err&&<p role="alert">{err}</p>}</div>
}
type LocalResult={track:Track;duplicate:boolean};
export function LocalFiles({u,onClose}:{u:User,onClose:()=>void}){
 const [files,setFiles]=useState<File[]>([]),[results,setResults]=useState<string[]>([]),[busy,setBusy]=useState(false);
 const mode=useQuery({queryKey:["music","mode",u.id],queryFn:()=>fetchMusic<MusicMode>("mode")});
 const input=useRef<HTMLInputElement>(null);
 const folder=useRef<HTMLInputElement>(null);
 useEffect(()=>{folder.current?.setAttribute("webkitdirectory","");folder.current?.setAttribute("directory","")},[]);
 const choose=(list:FileList|File[])=>{const selected=Array.from(list);setFiles(v=>{const keys=new Set(v.map(f=>f.name+":"+f.size+":"+f.lastModified));return [...v,...selected.filter(f=>{const key=f.name+":"+f.size+":"+f.lastModified;if(keys.has(key))return false;keys.add(key);return true})]})};
 const upload=async()=>{setBusy(true);setResults([]);for(const file of files){try{if(!/\.(mp3|flac|wav|ogg|m4a|aac)$/i.test(file.name))throw new Error("неподдерживаемый формат");const res=await fetch("/api/web/music/local?"+new URLSearchParams({filename:file.name}),{method:"POST",credentials:"same-origin",headers:{"X-CSRF":u.csrf,"Content-Type":"application/octet-stream"},body:file});if(!res.ok){let detail="HTTP "+res.status;try{const json=await res.json();detail=typeof json.detail==="string"?json.detail:detail}catch{}throw new Error(detail)}const r:LocalResult=await res.json();setResults(v=>[...v,file.name+" — "+(r.duplicate?"уже есть":"добавлен: "+r.track.artist+" — "+r.track.title)])}catch(e){setResults(v=>[...v,file.name+" — ошибка: "+errorText(e)])}}setBusy(false);changed(u.id)};
 return <Dialog title="Добавить свою музыку" onClose={()=>{if(!busy)onClose()}}><p>Выберите файлы или папку. Только после подтверждения выбранные файлы копируются на локальный сервер, не во внешние сервисы.</p>{mode.data?.mode!=="local"&&<p role="status">{mode.isPending?"Проверяем локальный режим…":mode.isError?"Не удалось проверить режим работы.":"В демонстрационном режиме загрузка отключена. Для добавления музыки запустите локальный режим."}</p>}<div className="file-drop" onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();if(!busy)choose(e.dataTransfer.files)}}><button disabled={busy} onClick={()=>input.current?.click()}><Upload size={19}/> Выбрать файлы</button><button disabled={busy} onClick={()=>folder.current?.click()}><FolderOpen size={19}/> Выбрать папку</button><span>Или перетащите аудиофайлы сюда</span><input hidden type="file" multiple ref={input} accept=".mp3,.flac,.wav,.ogg,.m4a,.aac" onChange={e=>{if(e.target.files)choose(e.target.files);e.target.value=""}}/><input hidden type="file" multiple ref={folder} onChange={e=>{if(e.target.files)choose(e.target.files);e.target.value=""}}/></div><p>Выбрано файлов: {files.length}</p><ul className="local-selection">{files.map((f,i)=><li key={f.name+":"+i}>{f.name}<button disabled={busy} aria-label={"Убрать "+f.name} onClick={()=>setFiles(v=>v.filter((_,n)=>n!==i))}><X size={15}/></button></li>)}</ul><button className="main-listen" disabled={busy||!files.length||mode.data?.mode!=="local"} onClick={()=>void upload()}>{busy?"Копирование…":"Добавить в локальный каталог"}</button>{results.length>0&&<ul className="local-selection" role="status">{results.map((r,i)=><li key={i}>{r}</li>)}</ul>}</Dialog>;
}
function trackCount(n:number){
 const form=n%100>=11&&n%100<=14?"треков":n%10===1?"трек":n%10>=2&&n%10<=4?"трека":"треков";
 return n.toLocaleString("ru-RU")+" "+form;
}

function useLibraryShelf(uid:number,category:"artists"|"albums"|"playlists"){
 return useQuery({
  queryKey:["data","library",uid,category,"overview"],
  queryFn:({signal})=>request<Collection>("data/library?"+new URLSearchParams({
   category,sort:"recent",saved_only:String(category!=="playlists"),offset:"0",limit:"6"
  }),undefined,undefined,undefined,signal),
  staleTime:60000,gcTime:300000
 });
}

function LibraryOverview({u,tracks,total,open,create,importList,status,search}:{
 u:User;tracks:Track[];total?:number;open:(key:string)=>void;create:()=>void;importList:()=>void;status:ReactNode;search:()=>void
}){
 const playlists=useLibraryShelf(u.id,"playlists"),artists=useLibraryShelf(u.id,"artists"),albums=useLibraryShelf(u.id,"albums");
 const mobile=useMobilePages(),play=usePlayer(s=>s.playTrack);
 const available=tracks.filter(t=>t.playable!==false);
 const covers=Array.from(new Set(available.map(t=>t.cover).filter((src):src is string=>!!src))).slice(0,3);
 const start=(random:boolean)=>{
  if(!available.length)return;
  const queue=available.slice();
  if(random)for(let i=queue.length-1;i>0;i--){
   const j=Math.floor(Math.random()*(i+1));
   [queue[i],queue[j]]=[queue[j],queue[i]];
  }
  play(queue[0],queue,"favorites");
 };
 const fromLikes=new Map<string,Artist>(),releases=new Map<string,Album>();
 for(const t of tracks){
  const id=t.artist_id||t.artist;
  if(id&&(!fromLikes.has(id)||!fromLikes.get(id)?.cover))fromLikes.set(id,{id,name:id,cover:t.cover??undefined});
  if(t.album_id&&t.album&&!releases.has(t.album_id))releases.set(t.album_id,{id:t.album_id,title:t.album,artist:t.artist,cover:t.cover??undefined});
 }
 const data=emptyData();
 data.playlists=(playlists.data?.items??[]) as Playlist[];
 data.artists=artists.data?.total?(artists.data.items as Artist[]).map(a=>({...a,cover:a.cover||a.photo||fromLikes.get(a.id)?.cover})):Array.from(fromLikes.values()).slice(0,6);
 data.albums=albums.data?.total?(albums.data.items as Album[]).map(a=>({...a,cover:a.cover||releases.get(a.id)?.cover})):Array.from(releases.values()).slice(0,6);
 const shelf=(key:"artists"|"albums"|"playlists",title:string,result:ReturnType<typeof useLibraryShelf>)=>{
  const personal=key==="playlists"||!!result.data?.total;
  if(!personal&&!data[key].length&&!result.isError)return null;
  return <section className="lib-shelf">
   <div className="lib-line">
    <h2>{personal?<button onClick={()=>open(key)}>{title}<ChevronRight size={21}/></button>:title}</h2>
    {key==="playlists"&&<button className="lib-import" onClick={importList}><Upload size={17}/>Импорт</button>}
   </div>
   {result.isError&&<button className="music-action" onClick={()=>void result.refetch()}>Повторить загрузку</button>}
   <Tiles data={data} cat={key} create={key==="playlists"?create:undefined}/>
  </section>
 };
 return <div className="lib-overview">
  <div className="lib-line lib-lead">
   <h2><button onClick={()=>open("likes")}>
    <span className="lib-heart"><Heart fill="currentColor" strokeWidth={0}/></span>
    <span>Мне нравится<ChevronRight size={21}/>{total!=null&&<small>{trackCount(total)}</small>}</span>
   </button></h2>
   <div className="lib-fan" aria-hidden="true">
    {covers.map(src=><Cover key={src} src={src} className="lib-record"/>)}
   </div>
   <div className="lib-controls">
    <button className="lib-start" disabled={!available.length} aria-label="Слушать любимые треки" onClick={()=>start(false)}><Play size={18} fill="currentColor"/><span>Слушать</span></button>
    <button aria-label="Найти в любимых" title="Найти в любимых" onClick={search}><Search size={19}/></button>
    <button disabled={available.length<2} aria-label="Перемешать любимые треки" title="Перемешать загруженные треки" onClick={()=>start(true)}><Shuffle size={19}/></button>
   </div>
  </div>
  {status??(tracks.length?<Rows u={u} tracks={tracks} preview={mobile?4:8} context="favorites" compactFavorites/>:<Link className="lib-discover" to="/search">Найти музыку и добавить в любимые <ChevronRight size={18}/></Link>)}
  {shelf("playlists","Мои плейлисты",playlists)}
  {shelf("artists",artists.data?.total?"Любимые исполнители":"Исполнители из любимых",artists)}
  {shelf("albums",albums.data?.total?"Любимые альбомы":"Альбомы из любимых",albums)}
 </div>
}


const libraryTabs=[
 {key:"overview",label:"Обзор"},{key:"likes",label:"Любимые треки"},{key:"playlists",label:"Плейлисты"},
 {key:"artists",label:"Исполнители"},{key:"albums",label:"Альбомы"},{key:"tracks",label:"Треки"},
 {key:"dislikes",label:"Дизлайки"},...(import.meta.env.MODE==="staging"?[]:[{key:"local",label:"Своя музыка"}])
];
export function LibraryPage({u,asScroll=false}:{u:User,asScroll?:boolean}){
 const mobile=useMobilePages(),params=useSearchParams()[0],loc=useLocation();
 const memoryKey="fd-library-ui-"+u.id;const mem=()=>{try{return JSON.parse(sessionStorage.getItem(memoryKey)||"{}")}catch{return {}}};
 const [initial]=useState(()=>initialLibraryPrefs(mem(),{owner:u.rights.admin===true,staging:import.meta.env.MODE==="staging"}));
 const cat=libraryTabs.find(tab=>tab.key===params.get("section"))?.key??"overview";
 const overview=cat==="overview",category=overview?"likes":cat;
 const restore=cat===initial.cat&&cat!=="likes"&&!overview;
 const [query,setQuery]=useState(restore?initial.query:""),[debounced,setDebounced]=useState(query),[sort,setSort]=useState(restore?initial.sort:"recent"),[savedOnly,setSavedOnly]=useState(()=>mem().savedOnly!==false),[create,setCreate]=useState(false),[importing,setImporting]=useState(false),[local,setLocal]=useState(false),[err,setErr]=useState("");
 const go=useNavigate();
 const pageRef=useRef<HTMLElement>(null),focusSearch=useRef(false);
 // Desktop Home also mounts the library below the wave. Fetch it only as it enters view.
 const [seen,setSeen]=useState(false);
 const visible=seen||loc.pathname==="/library"||!asScroll;
 useEffect(()=>{
  if(visible)return;
  const el=pageRef.current;
  if(!el||typeof IntersectionObserver==="undefined"){setSeen(true);return}
  const observer=new IntersectionObserver(entries=>{
   if(entries.some(entry=>entry.intersectionRatio>0)){setSeen(true);observer.disconnect()}
  },{root:el.closest(".stage-scroll"),threshold:0.01});
  observer.observe(el);
  return ()=>observer.disconnect();
 },[visible]);
 const open=(section:string)=>{
  if(section===cat)return;
  setQuery("");setDebounced("");setSort("recent");
  if(overview)setSavedOnly(true);
  go(section==="overview"?"/library":"/library?section="+section);
 };
 useEffect(()=>{
  if(cat==="likes"&&focusSearch.current){
   focusSearch.current=false;
   pageRef.current?.querySelector<HTMLInputElement>(".favorite-search input")?.focus({preventScroll:true});
  }
  const tab=pageRef.current?.querySelector<HTMLElement>(".music-tabs .selected");
  const bar=tab?.parentElement;
  if(tab&&bar)bar.scrollLeft+=tab.getBoundingClientRect().left-bar.getBoundingClientRect().left-(bar.clientWidth-tab.offsetWidth)/2;
  if(overview){setQuery("");setDebounced("");setSort("recent")}
 },[cat]);
 useEffect(()=>{if(overview)return;try{sessionStorage.setItem(memoryKey,JSON.stringify({version:LIBRARY_UI_VERSION,cat,query,sort,savedOnly}))}catch{}},[memoryKey,cat,query,sort,savedOnly]);
 useEffect(()=>{const t=setTimeout(()=>setDebounced(query),240);return()=>clearTimeout(t)},[query]);
 const term=overview?"":debounced,order=overview?"recent":sort,onlySaved=savedOnly&&["artists","albums"].includes(category);
 const q=useInfiniteQuery({queryKey:["data","library",u.id,category,term,order,onlySaved],queryFn:({signal,pageParam})=>request<Collection>("data/library?"+new URLSearchParams({category,q:term,sort:order,saved_only:String(onlySaved),offset:String(pageParam),limit:String(pageSize)}),undefined,undefined,undefined,signal),initialPageParam:0,getNextPageParam:last=>last.offset+last.items.length<last.total&&last.items.length?last.offset+last.items.length:undefined,enabled:visible&&cat!=="local",gcTime:30*60*1000,staleTime:20000});
 const localQ=useInfiniteQuery({queryKey:["music","local",u.id,debounced,sort],queryFn:import.meta.env.MODE==="staging"?async()=>({tracks:[] as Track[],next_offset:null as number|null}):({signal,pageParam})=>fetchMusic<{tracks:Track[];next_offset:number|null}>("local?"+new URLSearchParams({q:debounced,sort,offset:String(pageParam),limit:String(pageSize)}),signal),initialPageParam:0,getNextPageParam:last=>last.next_offset??undefined,enabled:import.meta.env.MODE!=="staging"&&cat==="local",gcTime:30*60*1000,staleTime:20000});
 const delLocal=import.meta.env.MODE==="staging"?undefined:async(id:number)=>{if(!window.confirm("Удалить только локальную копию? Оригинал останется на вашем устройстве."))return;try{await request("music/local/"+id,u,undefined,"DELETE");changed(u.id)}catch(e){setErr(errorText(e))}};
 const favorites=cat==="likes",items=q.data?.pages.flatMap(p=>p.items)??[],d=emptyData();if(cat==="playlists")d.playlists=items as Playlist[];if(cat==="artists")d.artists=items as Artist[];if(cat==="albums")d.albums=items as Album[];
 return <section ref={pageRef} className={"content-page music-page library-page"+(asScroll?" scroll-library":"")+(favorites?" favorite-library":"")}>
 <h1>{mobile?"Медиатека":favorites?"Мне нравится":"Медиатека"}</h1>
 <Tabs items={libraryTabs} selected={cat} onPick={open}/>
 {overview?visible&&<LibraryOverview search={()=>{focusSearch.current=true;open("likes")}} u={u} tracks={items as Track[]} total={q.data?.pages[0]?.total} open={open}
  create={()=>setCreate(true)} importList={()=>setImporting(true)}
  status={q.isPending?<p role="status">Загружаем любимые треки…</p>:q.isError?<p role="alert">{errorText(q.error)} <button onClick={()=>void q.refetch()}>Повторить</button></p>:null}/>:<>
 {mobile&&favorites&&<div className="mobile-library-heading"><h2>Мне нравится</h2><div className="mobile-library-actions"><button className="music-action" onClick={()=>setCreate(true)} aria-label="Новый плейлист"><Plus size={18}/> Плейлист</button><button className="music-action" onClick={()=>setImporting(true)}><Upload size={18}/> Импорт</button>{import.meta.env.MODE!=="staging"&&<button className="music-action" onClick={()=>setLocal(true)}><FolderOpen size={18}/> Файлы</button>}</div></div>}{favorites?<div className="collection-bar favorite-toolbar"><label className="favorite-search"><Search size={19}/><input aria-label="Поиск в любимых треках" type="search" name="favorites-search-query" inputMode="search" autoComplete="off" autoCorrect="off" autoCapitalize="off" spellCheck={false} maxLength={160} value={query} onChange={e=>setQuery(e.target.value)} placeholder="Найти в любимых"/>{query&&<button type="button" aria-label="Очистить поиск в любимых" onClick={()=>setQuery("")}><X size={18}/></button>}</label><select aria-label="Сортировка" value={sort} onChange={e=>setSort(e.target.value)}><option value="recent">Недавно добавленные</option><option value="title">По названию</option><option value="artist">По исполнителю</option></select></div>:<div className="collection-bar">{["artists","albums"].includes(cat)&&<button className="music-action" aria-pressed={savedOnly} onClick={()=>setSavedOnly(v=>!v)}>{savedOnly?"Мои":"Все"}</button>}<input aria-label="Поиск в медиатеке" name="library-search-query" type="search" inputMode="search" autoComplete="off" autoCorrect="off" autoCapitalize="off" spellCheck={false} maxLength={160} value={query} onChange={e=>setQuery(e.target.value)} placeholder="Поиск в коллекции"/><select aria-label="Сортировка" value={sort} onChange={e=>setSort(e.target.value)}><option value="recent">Недавние</option><option value="title">По названию</option><option value="artist">По исполнителю</option></select><button className="music-action" onClick={()=>setCreate(true)}><Plus size={16}/> Плейлист</button><button className="music-action" onClick={()=>setImporting(true)}><Upload size={16}/> Импорт плейлиста</button>{import.meta.env.MODE!=="staging"&&<button className="music-action" onClick={()=>setLocal(true)}><FolderOpen size={16}/> Добавить файлы</button>}</div>}{err&&<p role="alert">{err}</p>}
 {import.meta.env.MODE!=="staging"&&cat==="local"?localQ.isPending?<p>Загрузка…</p>:localQ.isError?<p role="alert">{errorText(localQ.error)}</p>:<><Rows tracks={localQ.data?.pages.flatMap(p=>p.tracks)??[]} u={u} context="local" onLocalDelete={delLocal}/>{localQ.hasNextPage&&<button className="load-more music-action" disabled={localQ.isFetchingNextPage} onClick={()=>void localQ.fetchNextPage()}>Показать ещё</button>}</>:debounced!==query||q.isPending?<p role="status">Загружаем медиатеку…</p>:q.isError?<p role="alert">{errorText(q.error)} <button onClick={()=>void q.refetch()}>Повторить</button></p>:!items.length?<p>{favorites?(debounced.trim()?"В любимых ничего не найдено.":"Треки с отметкой «Нравится» появятся здесь."):"В этом разделе пока нет записей."}</p>:<>{["tracks","likes","dislikes"].includes(cat)?<Rows key={cat} tracks={items as Track[]} u={u} context={favorites?"favorites":"library"} compactFavorites/>:<Tiles data={d} cat={cat as "artists"|"albums"|"playlists"}/>}<p className="subtle">Показано {items.length} из {q.data?.pages[0]?.total??items.length}</p>{<MorePages canLoad={!!q.hasNextPage} busy={q.isFetchingNextPage} automatic={mobile&&!q.isFetchNextPageError} onMore={()=>void q.fetchNextPage()}/>}</>}
 </>}
 <ImportStatus u={u}/>{create&&<PlaylistEditor u={u} onClose={()=>setCreate(false)} onSaved={p=>go("/playlist/"+p.id)}/>} {importing&&<ImportDialog u={u} onClose={()=>setImporting(false)}/>} {import.meta.env.MODE!=="staging"&&local&&<LocalFiles u={u} onClose={()=>setLocal(false)}/>}</section>
}
type DetailModel={tracks:Track[];title?:string;name?:string;artist?:string;artist_id?:string;cover?:string;photo?:string;year?:number;track_count?:number;albums?:Album[];popular?:Track[];similar?:Artist[];singles?:Album[];collaborations?:Track[];next_offset?:number|null};
export function Detail({u,kind}:{u:User,kind:"artist"|"album"|"playlist"}){
 const {id=""}=useParams(),loc=useLocation(),go=useNavigate(),mobile=useMobilePages(),[playlistMenu,setPlaylistMenu]=useState(false),ctx=(kind==="artist"?"library":kind) as Context,play=usePlayer(s=>s.playTrack),[err,setErr]=useState(""),[busy,setBusy]=useState(false),[edit,setEdit]=useState(false),[choose,setChoose]=useState(false),[add,setAdd]=useState<Track[]|null>(null);
 useEffect(()=>setPlaylistMenu(false),[id,kind]);
 const q=useInfiniteQuery({queryKey:["music","detail",kind,u.id,id],queryFn:({signal,pageParam}):Promise<Playlist|DetailModel>=>kind==="playlist"?request<Playlist>("data/playlists/"+encodeURIComponent(id)+"?offset="+pageParam+"&limit=100",undefined,undefined,undefined,signal):fetchMusic<DetailModel>(kind+"/"+encodeURIComponent(id)+"?offset="+pageParam+"&limit=100",signal),initialPageParam:0,getNextPageParam:last=>kind==="playlist"&&"total" in last?(last.offset??0)+last.tracks.length<(last.total??0)&&last.tracks.length?(last.offset??0)+last.tracks.length:undefined:("next_offset" in last?last.next_offset??undefined:undefined)});
 const flagPath=kind==="artist"?"data/artists/"+encodeURIComponent(id)+"/follow":"data/albums/"+encodeURIComponent(id)+"/save";
 const flag=useQuery({queryKey:["data","detailFlag",u.id,kind,id],queryFn:()=>request<{active:boolean}>(flagPath),enabled:kind!=="playlist"});
 const data=q.data?.pages[0] as (Playlist&DetailModel)|undefined,state=(loc.state??{}) as DetailModel,tracks=q.data?.pages.flatMap(p=>p.tracks)??[],title=data?.name??data?.title??state.name??state.title??(kind==="artist"?id:kind==="album"?"Альбом":"Плейлист");
 const label=kind==="artist"?"Исполнитель":kind==="album"?"Альбом":"Плейлист";
 const mutate=async(action:()=>Promise<unknown>)=>{if(busy)return;setBusy(true);setErr("");try{await action();changed(u.id);await q.refetch();if(kind!=="playlist")void flag.refetch()}catch(e){setErr(errorText(e));await q.refetch()}finally{setBusy(false)}};
 const remove=(trackId:number)=>{if(!data)return;void mutate(()=>request("data/playlists/"+id+"/tracks/"+trackId+"?version="+data.version,u,undefined,"DELETE"))};
 const completePlaylist=async()=>{if(!data)return tracks;let all=[...tracks];if(kind!=="playlist"){let next=q.data?.pages.at(-1) as DetailModel|undefined;while(next?.next_offset!=null){next=await fetchMusic<DetailModel>(kind+"/"+encodeURIComponent(id)+"?offset="+next.next_offset+"&limit=100");if(!next.tracks.length)break;all.push(...next.tracks)}return all}while(all.length<(data.total??data.count??all.length)){const page=await request<Playlist>("data/playlists/"+id+"?offset="+all.length+"&limit=200");if(page.version!==data.version||!page.tracks.length)throw Error("Плейлист изменился, обновите страницу.");all.push(...page.tracks)}return all};
 const order=(from:number,to:number)=>{if(!data||from===to||to<0||to>=tracks.length)return;void mutate(async()=>{const ids=(await completePlaylist()).map(t=>t.id);const [one]=ids.splice(from,1);ids.splice(to,0,one);await request("data/playlists/"+id+"/order",u,{track_ids:ids,version:data.version},"PUT")})};
 const copyAttempt=useRef<{pid:string;id:string}|null>(null);
 const copy=()=>void mutate(async()=>{if(copyAttempt.current?.pid!==id)copyAttempt.current={pid:id,id:requestToken()};const p=await request<Playlist>("data/playlists/"+id+"/copy",u,{request_id:copyAttempt.current.id},"POST");copyAttempt.current=null;go("/playlist/"+p.id)});
 const del=()=>{if(data&&window.confirm("Удалить этот плейлист?"))void mutate(async()=>{await request("data/playlists/"+id+"?version="+data.version,u,undefined,"DELETE");go("/library")})};
 const cover=data?.cover??data?.photo??state.cover;
 return <section className="content-page music-page music-detail-page"><button className="back-link" onClick={()=>window.history.length>1?go(-1):go("/library")}><ArrowLeft size={17}/> Назад</button><div className="detail-banner"><Cover src={cover} covers={data?.covers??tracks.flatMap(t=>t.cover?[t.cover]:[]).slice(0,4)} Icon={kind==="artist"?UserRound:kind==="playlist"?ListMusic:Disc3} className="detail-cover"/><div><small>{label}</small><h1>{title}</h1>{(data?.artist??state.artist)&&<Link className="artist-link" to={"/artist/"+encodeURIComponent(data?.artist_id??data?.artist??state.artist??"")} state={{name:data?.artist??state.artist}}>{data?.artist??state.artist}</Link>}{(data?.year??state.year)&&<p>{data?.year??state.year}</p>}{data?.description&&<p>{data.description}</p>}{tracks.length>0&&<p>{data?.track_count??data?.count??tracks.length} треков · {duration(data?.duration??tracks.reduce((n,t)=>n+(t.duration??0),0))}</p>}
 <div className="detail-actions">{tracks.length>0&&<><button className="main-listen" disabled={tracks.every(t=>t.playable===false)} onClick={()=>void (async()=>{try{const ordered=(await completePlaylist()).filter(t=>t.playable!==false);if(ordered.length)play(ordered[0],ordered,ctx)}catch(e){setErr(errorText(e))}})()}><Play size={16} fill="currentColor"/>Слушать</button>{kind!=="artist"&&<button className="music-action" disabled={tracks.every(t=>t.playable===false)} onClick={()=>void (async()=>{try{const shuffled=(await completePlaylist()).filter(t=>t.playable!==false);for(let i=shuffled.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[shuffled[i],shuffled[j]]=[shuffled[j],shuffled[i]]}if(shuffled.length)play(shuffled[0],shuffled,ctx)}catch(e){setErr(errorText(e))}})()}><Shuffle size={17}/>Перемешать</button>}{!(mobile&&kind==="playlist")&&<button className="music-action" onClick={()=>void (async()=>{try{setAdd(await completePlaylist())}catch(e){setErr(errorText(e))}})()}><ListPlus size={17}/>В плейлист</button>}</>}{kind!=="playlist"&&<button className="music-action" disabled={busy||flag.isPending||flag.isError} onClick={()=>void mutate(()=>request(flagPath,u,{active:!flag.data?.active},"PUT"))}>{flag.data?.active?(kind==="artist"?"Вы подписаны":"В медиатеке"):(kind==="artist"?"Подписаться":"Сохранить альбом")}</button>}{kind==="playlist"&&data&&(mobile?<button type="button" className="music-action fd-context-trigger" disabled={busy} aria-label="Действия с плейлистом" aria-haspopup="dialog" aria-expanded={playlistMenu} onClick={()=>setPlaylistMenu(true)}><MoreHorizontal size={22} aria-hidden="true"/></button>:<><button className="music-action" disabled={busy} onClick={()=>setChoose(true)}><Plus size={16}/>Добавить треки</button><button className="music-action" disabled={busy} onClick={()=>setEdit(true)}><Edit3 size={16}/>Редактировать</button><button className="music-action" disabled={busy} onClick={copy}><Copy size={16}/>Копировать</button><button className="music-action" disabled={busy} onClick={del}><Trash2 size={16}/>Удалить</button></>)}</div></div></div>
 {err&&<p role="alert">{err}</p>}{flag.isError&&kind!=="playlist"&&<p role="alert">Не удалось получить состояние подписки.</p>}
 {q.isPending?<p>Загрузка…</p>:q.isError?<p role="alert">{errorText(q.error)}</p>:<>{kind==="artist"&&data?.popular?.length?<><h2>Популярные треки</h2><Rows tracks={data.popular} u={u} context="library"/></>:null}{tracks.length?<><h2>Треки</h2><Rows tracks={tracks} u={u} context={ctx} numbered={kind!=="artist"} busy={busy} onRemove={kind==="playlist"?remove:undefined} onMove={kind==="playlist"?order:undefined}/>{q.hasNextPage&&<button className="load-more music-action" disabled={q.isFetchingNextPage} onClick={()=>void q.fetchNextPage()}>Показать ещё</button>}</>:<p>Нет доступных треков.</p>}{data?.albums?.length?<><h2>{kind==="artist"?"Альбомы":"Другие альбомы"}</h2><Tiles data={{...emptyData(),albums:data.albums}} cat="albums"/></>:null}{data?.singles?.length?<><h2>Синглы и EP</h2><Tiles data={{...emptyData(),albums:data.singles}} cat="albums"/></>:null}{data?.collaborations?.length?<><h2>Совместные работы</h2><Rows tracks={data.collaborations} u={u}/></>:null}{data?.similar?.length?<><h2>Похожие исполнители</h2><Tiles data={{...emptyData(),artists:data.similar}} cat="artists"/></>:null}</>}
 {playlistMenu&&mobile&&kind==="playlist"&&data&&<Dialog title="Действия с плейлистом" variant="playlist-sheet" onClose={()=>setPlaylistMenu(false)}><div className="favorite-menu-heading"><Cover src={data.cover} covers={data.covers??tracks.flatMap(t=>t.cover?[t.cover]:[]).slice(0,4)} Icon={ListMusic}/><div><strong>{title}</strong><small>Плейлист · треков: {data.total??data.count??tracks.length}</small></div></div><div className="favorite-menu-actions fd-context-group">
 <button type="button" disabled={busy} onClick={()=>{setPlaylistMenu(false);setChoose(true)}}><Plus size={20} aria-hidden="true"/><span>Добавить треки</span><ChevronRight className="fd-context-chevron" size={17} aria-hidden="true"/></button>
 {tracks.length>0&&<button type="button" disabled={busy} onClick={()=>{setPlaylistMenu(false);void(async()=>{try{setAdd(await completePlaylist())}catch(e){setErr(errorText(e))}})()}}><ListPlus size={20} aria-hidden="true"/><span>В плейлист</span><ChevronRight className="fd-context-chevron" size={17} aria-hidden="true"/></button>}
 <button type="button" disabled={busy} onClick={()=>{setPlaylistMenu(false);setEdit(true)}}><Edit3 size={20} aria-hidden="true"/><span>Редактировать</span><ChevronRight className="fd-context-chevron" size={17} aria-hidden="true"/></button>
 <button type="button" disabled={busy} onClick={()=>{setPlaylistMenu(false);copy()}}><Copy size={20} aria-hidden="true"/><span>Копировать</span></button>
 </div><div className="favorite-menu-actions fd-context-group"><button type="button" className="fd-context-danger" disabled={busy} onClick={()=>{setPlaylistMenu(false);del()}}><Trash2 size={20} aria-hidden="true"/><span>Удалить</span></button></div></Dialog>}
 {choose&&data&&<ChooseTracks u={u} playlist={data} onClose={()=>setChoose(false)} onSaved={()=>void q.refetch()}/>} {edit&&data&&<PlaylistEditor value={data} u={u} onClose={()=>setEdit(false)} onSaved={()=>void q.refetch()}/>} {add&&<AddPlaylist u={u} trackIds={add.map(t=>t.id)} onClose={()=>setAdd(null)}/>}</section>;
}
