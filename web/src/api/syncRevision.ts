export type SyncScope="library"|"history"|"account";
export type SyncRevision={revision:string|number;library_revision?:string|number;history_revision?:string|number;account_revision?:string|number;premium_active?:boolean;premium_until?:string|null};
export const ALL_SCOPES:SyncScope[]=["library","history","account"];
/** Older staging versions may lack domain counters; then fall back to all domains. */
export function changedScopes(previous:SyncRevision|undefined,next:SyncRevision):SyncScope[]{
 if(!previous)return ALL_SCOPES.slice();
 const scopes=new Set<SyncScope>();
 const hasDomains=(a:SyncRevision)=>a.library_revision!==undefined&&a.history_revision!==undefined&&a.account_revision!==undefined;
 if(hasDomains(previous)&&hasDomains(next)){
   if(String(previous.library_revision)!==String(next.library_revision))scopes.add("library");
   if(String(previous.history_revision)!==String(next.history_revision))scopes.add("history");
   if(String(previous.account_revision)!==String(next.account_revision))scopes.add("account");
   if(!scopes.size&&String(previous.revision)!==String(next.revision))for(const scope of ALL_SCOPES)scopes.add(scope);
 }else if(String(previous.revision)!==String(next.revision))for(const scope of ALL_SCOPES)scopes.add(scope);
 if(previous.premium_active!==next.premium_active||previous.premium_until!==next.premium_until)scopes.add("account");
 return Array.from(scopes)
}
export function normalizeScopes(scopes:unknown):SyncScope[]{
 return Array.isArray(scopes)?ALL_SCOPES.filter(s=>scopes.includes(s)):ALL_SCOPES.slice()
}
