import { useVisual } from "../stores/visual";
import { Brand } from "../components/Brand";
import { Glass } from "../wave/Glass";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { LegalPage } from "../pages/Legal";
import {parseLegal,legalMatches,legalBody,type LegalConfig,type DocumentRevisions} from "./legalPolicy";

type BotChallenge={challenge:string;code:string;telegramUrl:string;deadline:number};
// Temporary closed-beta texts approved separately; a revision must match the displayed text.
const publishedRevisions:DocumentRevisions={terms:"beta-2026-12-24-1-terms",privacy:"beta-2026-12-24-1-privacy"};
async function fetchLegal(signal:AbortSignal){
 const r=await fetch(prefix+"legal",{credentials:"same-origin",cache:"no-store",signal});
 if(!r.ok)throw new Error("legal_config_unavailable");
 return parseLegal(await r.json());
}
const prefix="/api/web/auth/";
const temporary="Сервис временно недоступен. Попробуйте ещё раз.";
const expiredMessage="Время подтверждения истекло. Получите новый код.";
const loginDeadline=12000;
function TelegramIcon(){
  return <svg width="21" height="21" viewBox="0 0 24 24" aria-hidden="true"><path fill="white" d="M21.7 3.3 18.5 20q-.3 1.4-1.7.6l-5.6-4.2q-.7-.5.1-1.4l6.4-6.1q.7-.9-.3-.4L8.1 14q-.8.5-1.7.2l-4.7-1.5q-1.1-.5.3-1.2L20.5 3q1.5-.6 1.2.3"/></svg>;
}
function telegramLink(raw:unknown){
  if(typeof raw!=="string")return null;
  try{
    const url=new URL(raw);
    if(url.protocol!=="https:"||url.hostname!=="t.me"||url.port||url.username||url.password||url.hash||!/^\/[A-Za-z0-9_]{3,64}$/.test(url.pathname)||!url.searchParams.get("start"))return null;
    return url.href;
  }catch{return null}
}

export function Login({ error,legalKind }: { error?: string; legalKind?:"terms"|"privacy" }) {
  const [message,setMessage]=useState(""),[busy,setBusy]=useState(false),[challenge,setChallenge]=useState<BotChallenge|null>(null),[remaining,setRemaining]=useState(0),[expired,setExpired]=useState(false);
  const settings=useVisual(s=>s.settings);
  const [legal,setLegal]=useState<LegalConfig|null>(null),[legalError,setLegalError]=useState(false),[terms,setTerms]=useState(false),[privacy,setPrivacy]=useState(false);
  const legalRef=useRef<LegalConfig|null>(null);
  const updateLegal=(v:LegalConfig)=>{
   const previous=legalRef.current;
   if(previous?.terms_revision!==v.terms_revision||previous?.privacy_revision!==v.privacy_revision||previous?.enabled!==v.enabled){setTerms(false);setPrivacy(false)}
   legalRef.current=v;setLegal(v);setLegalError(false);
  };
  useEffect(()=>{
   const c=new AbortController();let active=true;
   const limit=window.setTimeout(()=>{if(active){c.abort();setLegalError(true)}},loginDeadline);
   void fetchLegal(c.signal).then(v=>{if(active&&!c.signal.aborted)updateLegal(v)}).catch(()=>{if(active)setLegalError(true)}).finally(()=>window.clearTimeout(limit));
   return()=>{active=false;c.abort();window.clearTimeout(limit)};
  },[]);
  const startRequest=useRef<AbortController|null>(null);
  const resumeRequest=useRef<AbortController|null>(null);
  const start=async()=>{
    if(startRequest.current)return;
    resumeRequest.current?.abort();resumeRequest.current=null;
    const controller=new AbortController();startRequest.current=controller;
    setMessage("");setBusy(true);setChallenge(null);setExpired(false);
    const isCurrent=()=>startRequest.current===controller&&!controller.signal.aborted;
    const timeout=window.setTimeout(()=>{
      if(!isCurrent())return;
      controller.abort();startRequest.current=null;setBusy(false);setMessage(temporary);
    },loginDeadline);
    try{
      const fresh=await fetchLegal(controller.signal);
      if(!isCurrent())return;
      const previous=legalRef.current;updateLegal(fresh);
      const body=legalBody(fresh,previous,publishedRevisions,terms,privacy);
      if(body===null){
       setMessage(!legalMatches(fresh,publishedRevisions)?"Документы обновляются. Вход временно недоступен.":"Ознакомьтесь с обоими документами и подтвердите выбор.");return;
      }
      const ready=await fetch(prefix+"ready",{credentials:"same-origin",cache:"no-store",signal:controller.signal});
      if(!isCurrent())return;if(!ready.ok){setMessage(temporary);return}
      const status:{configured?:boolean;mode?:string}=await ready.json();
      if(!isCurrent())return;if(!status.configured){setMessage("Вход через Telegram пока недоступен.");return}
      // Preserve the explicitly configured OIDC route for isolated preview.
      if(status.mode==="oidc"){if(fresh.enabled){setMessage("Этот способ входа временно недоступен.");return}location.assign(prefix+"login");return}
      if(status.mode!=="bot"){setMessage("Вход через Telegram пока недоступен.");return}
      const result=await fetch(prefix+"bot/start",{method:"POST",credentials:"same-origin",cache:"no-store",signal:controller.signal,headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
      if(!isCurrent())return;if(result.status===428){setTerms(false);setPrivacy(false);setMessage("Условия обновились. Прочитайте документы и повторите вход.");return}if(!result.ok){setMessage(result.status===429?"Слишком много попыток. Попробуйте немного позже.":result.status===403?"Не удалось начать вход из этого окна. Обновите страницу.":temporary);return}
      const value:{challenge?:unknown;code?:unknown;telegram_url?:unknown;expires_in?:unknown}=await result.json();
      if(!isCurrent())return;const telegramUrl=telegramLink(value.telegram_url);
      if(typeof value.challenge!=="string"||!value.challenge||typeof value.code!=="string"||!/^[A-Za-z0-9 -]{4,16}$/.test(value.code)||!telegramUrl||typeof value.expires_in!=="number"||!Number.isFinite(value.expires_in)||value.expires_in<=0){
        setMessage(temporary);return;
      }
      const lifetime=Math.min(value.expires_in,300);
      setRemaining(Math.ceil(lifetime));
      setChallenge({challenge:value.challenge,code:value.code,telegramUrl,deadline:Date.now()+lifetime*1000});
      setMessage("Ожидаем подтверждение в Telegram.");
    }catch{if(isCurrent())setMessage(temporary)}
    finally{window.clearTimeout(timeout);if(startRequest.current===controller){startRequest.current=null;setBusy(false)}}
  };
  useEffect(()=>()=>{startRequest.current?.abort();startRequest.current=null},[]);
  useEffect(()=>{
    // A Telegram deeplink may return to a different tab or a reloaded page.
    // The server can resume only the already-approved request associated
    // with this browser's HttpOnly cookie; no identifier is stored in JS.
    if(challenge)return;
    let active=true,botMode:boolean|undefined,next:number|undefined;
    const resume=async()=>{
      if(!active||document.hidden||!navigator.onLine||startRequest.current||resumeRequest.current)return;
      const controller=new AbortController();resumeRequest.current=controller;
      const isCurrent=()=>active&&resumeRequest.current===controller&&!controller.signal.aborted&&!startRequest.current;
      const timeout=window.setTimeout(()=>{
        if(resumeRequest.current!==controller)return;
        controller.abort();resumeRequest.current=null;
      },loginDeadline);
      try{
        if(botMode===undefined){
          const ready=await fetch(prefix+"ready",{credentials:"same-origin",cache:"no-store",signal:controller.signal});
          if(!isCurrent()||!ready.ok)return;
          const state:{configured?:boolean;mode?:string}=await ready.json();
          if(!isCurrent())return;botMode=state.configured===true&&state.mode==="bot";
        }
        if(!botMode||!isCurrent())return;
        const response=await fetch(prefix+"bot/resume",{method:"POST",credentials:"same-origin",cache:"no-store",signal:controller.signal});
        if(!response.ok||!isCurrent())return;
        const result:{status?:string}=await response.json();
        if(!isCurrent())return;
        if(result.status==="approved"||result.status==="authenticated"){active=false;location.replace("/");return}
        if(result.status==="pending"){
          setMessage("Ожидаем подтверждения в Telegram. Можно получить новый код.");
          next=window.setTimeout(()=>void resume(),2000);
        }
      }catch{ /* no active request or network unavailable; can start a new code */ }
      finally{window.clearTimeout(timeout);if(resumeRequest.current===controller)resumeRequest.current=null}
    };
    const again=()=>{window.clearTimeout(next);void resume()};
    const suspend=()=>{window.clearTimeout(next)};
    window.addEventListener("focus",again);window.addEventListener("online",again);
    window.addEventListener("pagehide",suspend);window.addEventListener("pageshow",again);
    document.addEventListener("visibilitychange",again);
    void resume();
    return()=>{active=false;window.clearTimeout(next);resumeRequest.current?.abort();resumeRequest.current=null;
      window.removeEventListener("focus",again);window.removeEventListener("online",again);
      window.removeEventListener("pagehide",suspend);window.removeEventListener("pageshow",again);
      document.removeEventListener("visibilitychange",again)};
  },[challenge]);
  useEffect(()=>{
    if(!challenge||expired)return;
    let active=true,controller:AbortController|null=null,next:number|undefined;
    const finish=(text:string)=>{if(!active)return;setExpired(true);setMessage(text)};
    const count=()=>{const seconds=Math.max(0,Math.ceil((challenge.deadline-Date.now())/1000));setRemaining(seconds);if(seconds===0)finish(expiredMessage)};
    const schedule=(delay=2000)=>{if(active){window.clearTimeout(next);next=window.setTimeout(()=>void poll(),delay)}};
    const poll=async()=>{
      if(!active||controller||document.hidden||!navigator.onLine)return;
      if(Date.now()>=challenge.deadline){finish(expiredMessage);return}
      const current=new AbortController();controller=current;
      const isCurrent=()=>active&&controller===current&&!current.signal.aborted;
      const timeout=window.setTimeout(()=>{
        if(!isCurrent())return;
        current.abort();controller=null;
        setMessage("Связь временно недоступна. Проверяем снова.");
        if(!document.hidden)schedule(4000);
      },loginDeadline);
      let delay=2000;
      try{
        const r=await fetch(prefix+"bot/poll",{method:"POST",credentials:"same-origin",cache:"no-store",signal:current.signal,headers:{"Content-Type":"application/json"},body:JSON.stringify({challenge:challenge.challenge})});
        if(!isCurrent())return;
        if(r.status===410||r.status===404){finish(expiredMessage);return}
        if(r.status===403){finish("Не удалось подтвердить вход из этого окна. Получите новый код.");return}
        if(!r.ok){setMessage(r.status===429?"Ожидаем подтверждение. Следующая проверка чуть позже.":"Связь временно недоступна. Проверяем снова.");delay=4000;return}
        const state:{status?:string}=await r.json();
        if(!isCurrent())return;
        if(state.status==="approved"){
          active=false;setMessage("Вход подтверждён.");
          // The polling response has already committed the server-side session
          // and its HttpOnly cookie. Reload only this browser, no token in JS.
          location.assign("/");return;
        }
        if(state.status!=="pending"){finish("Подтверждение не удалось. Получите новый код.");return}
        setMessage("Ожидаем подтверждение в Telegram.");
      }catch{if(isCurrent()){setMessage("Связь временно недоступна. Проверяем снова.");delay=4000}}
      finally{window.clearTimeout(timeout);if(controller===current){controller=null;if(active&&!document.hidden)schedule(delay)}}
    };
    const resume=()=>{count();if(!document.hidden){window.clearTimeout(next);void poll()}};
    const suspend=()=>{window.clearTimeout(next)};
    const timer=window.setInterval(()=>{if(!document.hidden)count()},1000);
    window.addEventListener("pagehide",suspend);window.addEventListener("pageshow",resume);
    document.addEventListener("visibilitychange",resume);window.addEventListener("focus",resume);window.addEventListener("online",resume);
    void poll();
    return()=>{active=false;controller?.abort();window.clearTimeout(next);window.clearInterval(timer);document.removeEventListener("visibilitychange",resume);window.removeEventListener("focus",resume);window.removeEventListener("online",resume);window.removeEventListener("pagehide",suspend);window.removeEventListener("pageshow",resume)};
  },[challenge,expired]);
  const clock=Math.floor(remaining/60)+":"+String(remaining%60).padStart(2,"0");
  if(legalKind)return <main className="fd-legal-public"><LegalPage kind={legalKind} publicView/></main>;
  const enabled=legal?.enabled===true,matched=!!legal&&legalMatches(legal,publishedRevisions);
  const blocked=busy||(enabled&&(!matched||!terms||!privacy));
  return (
    <main className="login">
      <Brand />
      <Glass mode="ambient" settings={settings} />
      <section>
        <small>FREEDOM MUSIC</small>
        <h1>Музыка в твоём ритме</h1>
        <p>Твои треки и плейлисты на всех устройствах</p>
        {(!challenge||expired)&&<div className="fd-login-legal">
         <label><input type="checkbox" checked={terms} disabled={busy||!enabled||!matched} onChange={e=>setTerms(e.target.checked)}/><span>Принимаю <Link to="/profile?legal=terms">пользовательское соглашение</Link></span></label>
         <label><input type="checkbox" checked={privacy} disabled={busy||!enabled||!matched} onChange={e=>setPrivacy(e.target.checked)}/><span>Ознакомился с <Link to="/profile?legal=privacy">политикой конфиденциальности</Link></span></label>
         {!enabled&&<p className="fd-login-legal-note">{legalError?"Не удалось проверить актуальность документов. Повторите вход для новой проверки.":legal?"Временные документы закрытой беты: подтверждение не собирается в этом режиме.":"Проверяем актуальность документов…"}</p>}
         {enabled&&!matched&&<p className="fd-login-legal-note" role="alert">Документы обновляются. Вход временно недоступен.</p>}
        </div>}
        {!challenge?<button type="button" className="primary" disabled={blocked} onClick={()=>void start()}><TelegramIcon/>{busy?"Подготовка входа…":"Войти через Telegram"}</button>:expired?
          <button type="button" className="primary" disabled={blocked} onClick={()=>void start()}><TelegramIcon/>Получить новый код</button>:
          <div style={{maxWidth:360,margin:"25px auto 10px",padding:"18px 16px",border:"1px solid #ffffff25",borderRadius:20,background:"#0b1222bb",backdropFilter:"blur(18px)",color:"#eef4ff"}}>
            <small style={{margin:0,justifyContent:"center",color:"#a9bddd"}}>Код подтверждения</small>
            <strong aria-label={"Код подтверждения "+challenge.code} style={{display:"block",fontSize:"clamp(28px,6vw,42px)",fontVariantNumeric:"tabular-nums",letterSpacing:".13em",color:"#fff",margin:"8px 0",overflowWrap:"anywhere"}}>{challenge.code}</strong>
            <p style={{fontSize:14,margin:"8px 0"}}>Откройте Telegram и сравните код с кодом в боте. Подтвердите вход только при совпадении.</p>
            <a className="primary" href={challenge.telegramUrl} target="_blank" rel="noopener noreferrer" style={{margin:"16px auto 10px"}}><TelegramIcon/>Открыть Telegram</a>
            <p style={{fontSize:13,margin:"8px 0"}}>Код действует ещё {clock}</p>
            <button type="button" onClick={()=>void start()} disabled={busy} style={{display:"inline-flex",minHeight:44,color:"#bacee9"}}>Получить новый код</button>
          </div>}
        <p role="status" aria-live="polite">
          {message||(error==="403"?"Нет допуска к бете":error&&error!=="401"?"Не удалось загрузить профиль":"Закрытая бета")}
        </p>
      </section>
    </main>
  );
}
