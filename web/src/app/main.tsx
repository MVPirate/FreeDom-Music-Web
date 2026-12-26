import { createRoot } from "react-dom/client";
import { Component, useEffect, useRef, type ReactNode } from "react";
import { BrowserRouter, useLocation } from "react-router-dom";
import { LegalPage } from "../pages/Legal";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useAccount } from "../hooks/useAccount";
import { Login } from "../auth/Login";
import { Shell } from "../layouts/Shell";
import { PhonePortraitGuard } from "../layouts/PhonePortraitGuard";
import "../styles/base.css";
import "../styles/stage2.css";
const client = new QueryClient({
  defaultOptions: { queries: { gcTime: 0, retry: false } },
});
function Startup({pending=false,onRetry}:{pending?:boolean;onRetry?:()=>void}) {
  return <div className="fd-startup" role="status">
    <strong>FreeDom Music</strong>
    <p>{pending?"Проверяем подключение…":!navigator.onLine?"Нет подключения к интернету. Как только связь появится, повторим проверку.":"Не удалось подключиться к сервису. Проверьте интернет и повторите попытку."}</p>
    {pending&&<p className="fd-startup-delayed">Если проверка затянулась, можно повторить загрузку приложения.</p>}
    {onRetry?<button type="button" className="fd-startup-action" disabled={pending} onClick={onRetry}>Повторить</button>:<a className="fd-startup-action" href="/">Повторить загрузку</a>}
  </div>;
}
class StartupBoundary extends Component<{children:ReactNode},{failed:boolean}> {
  state={failed:false};
  static getDerivedStateFromError(){return {failed:true}}
  render(){return this.state.failed?<Startup/>:this.props.children}
}
function App() {
  const q = useAccount();
  const loc=useLocation();
  const legal=loc.pathname==="/profile" ? new URLSearchParams(loc.search).get("legal") : null;
  const confirmed=useRef<number|null>(null);
  const old=useRef<number|null>(null);
  const denied=q.isError && ["401","403"].includes(q.error.message);
  if (denied) confirmed.current=null;
  else if (q.isSuccess) confirmed.current=q.data.id;
  // A transient network/server error cannot destroy the mounted player.
  // A denied session may never be resurrected from stale cached account data.
  const user=q.data && q.data.id===confirmed.current ? q.data : undefined;
  const uid=user?.id ?? null;
  useEffect(()=>{
    if (old.current!==null && old.current!==uid) {
      const predicate=(query: import("@tanstack/react-query").Query) =>
        query.queryKey[0]!=="me" && !query.isActive();
      void client.cancelQueries({predicate});
      client.removeQueries({predicate});
    }
    old.current=uid;
  },[uid]);
  if (user) return <Shell key={user.id} u={user} />;
  if (denied) return <Login error={q.error?.message} legalKind={legal==="terms"||legal==="privacy"?legal:undefined} />;
  if(legal==="terms"||legal==="privacy")return <main className="fd-legal-public"><LegalPage kind={legal} publicView/></main>;
  if (q.isPending || q.isFetching) return <Startup pending/>;
  return <Startup onRetry={()=>void q.refetch()} />;
}
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={client}>
    <BrowserRouter>
      <StartupBoundary><App /><PhonePortraitGuard/></StartupBoundary>
    </BrowserRouter>
  </QueryClientProvider>,
);
