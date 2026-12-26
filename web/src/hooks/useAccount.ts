import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { User } from "../types/models";

const channelName = "freedom-auth-v1";
const storageName = "freedom-auth-change";
export function publishAuthChange() {
  // No identity, token or account details in shared browser storage.
  try {
    const channel = new BroadcastChannel(channelName);
    channel.postMessage("refresh");
    channel.close();
  } catch {
    try { localStorage.setItem(storageName, String(Date.now())); } catch { /* unavailable */ }
  }
}

// A cold standalone launch must not wait forever for a stalled connection.
async function boundedAccount(signal:AbortSignal):Promise<User>{
  const controller=new AbortController();
  const cancel=()=>controller.abort();
  if(signal.aborted)cancel();
  else signal.addEventListener("abort",cancel,{once:true});
  let timer:number|undefined;
  const deadline=new Promise<never>((_,reject)=>{
    timer=window.setTimeout(()=>{reject(new Error("account_timeout"));controller.abort()},12000);
  });
  try {
    return await Promise.race([
      api<User>("auth/me",undefined,undefined,undefined,controller.signal),
      deadline,
    ]);
  } finally {
    window.clearTimeout(timer);
    signal.removeEventListener("abort",cancel);
  }
}

export function useAccount() {
  const qc = useQueryClient();
  useEffect(() => {
    const refresh = () => { void qc.invalidateQueries({queryKey:["me"], exact:true}); };
    // A resume can deliver focus, online and pageshow in quick succession.
    // Lifecycle signals may join the active request instead of restarting it.
    const recheck = () => { if (!document.hidden) void qc.invalidateQueries({queryKey:["me"], exact:true},{cancelRefetch:false}); };
    let channel: BroadcastChannel | undefined;
    try {
      channel = new BroadcastChannel(channelName);
      channel.onmessage = (e) => { if (e.data === "refresh") refresh(); };
    } catch { /* storage event below provides fallback */ }
    const storage = (e: StorageEvent) => { if (e.key === storageName) refresh(); };
    window.addEventListener("storage", storage);
    window.addEventListener("online", recheck);
    window.addEventListener("pageshow", recheck);
    return () => {
      channel?.close();
      window.removeEventListener("storage", storage);
      window.removeEventListener("online", recheck);
      window.removeEventListener("pageshow", recheck);
    };
  },[qc]);
  return useQuery({
    queryKey: ["me"],
    queryFn: ({signal}) => boundedAccount(signal),
    // Even when the browser reports offline, show an explicit connection error
    // instead of TanStack leaving the initial request paused indefinitely.
    networkMode: "always",
    retry: false,
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: "always",
    // Native online handler above already invalidates (networkMode always).
    refetchOnReconnect: false,
  });
}
