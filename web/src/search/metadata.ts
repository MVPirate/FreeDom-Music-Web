import type {MusicTrack} from '../player/Player';
export const metadataProviders = ["yandex","soundcloud","hitmo"] as const;
export type MetadataProvider=typeof metadataProviders[number];
export const sourceLabel:Record<MetadataProvider,string>={yandex:"Яндекс Музыка",soundcloud:"SoundCloud",hitmo:"Hitmo"};
export type MetadataTrack={key:string;provider:MetadataProvider;source_id:string;title:string;artists:string[];duration_ms:number|null;explicit:boolean|null;recording_id:string|null;playable:false;availability:"metadata_only";local_track_id?:number;local_track?:(MusicTrack&{playable:true});source_origin?:"metadata_api"|"catalog_snapshot"|"authorized_export"|"test_fixture"};
export type MetadataPage={provider:MetadataProvider;status:"ok"|"disabled"|"timeout"|"busy"|"unavailable";items:MetadataTrack[];next_cursor:string|null};
export type SearchEntry<T>={kind:"local";track:T;matchedSource?:MetadataProvider}|{kind:"metadata";track:MetadataTrack};
export function mergeMetadataTracks<T extends {id:number}>(local:T[],pages:Partial<Record<MetadataProvider,MetadataPage[]>>):SearchEntry<T>[] {
 const out:SearchEntry<T>[]=[],localMap=new Map(local.map(t=>[t.id,t])),usedLocal=new Set<number>(),seen=new Set<string>();
 const add=(provider:MetadataProvider)=>{
   for(const p of pages[provider]??[])for(const t of p.items){
     if(t.provider!==provider||t.availability!=="metadata_only"||t.playable!==false)continue;
     const key=provider+":"+t.source_id;
     if(t.key!==key||seen.has(key))continue;
     seen.add(key);
     // A private server-verified grant may supply a normal local model
     // even if the local search page did not contain it (e.g. transliteration).
     // No external ID or metadata card is ever turned into a player action.
     const linked=t.local_track;
     const verified=linked?.id===t.local_track_id&&linked?.playable===true&&Number.isInteger(linked.id)&&linked.id>0?linked as unknown as T:undefined;
     const existing=provider==="yandex"&&t.local_track_id!=null?localMap.get(t.local_track_id):undefined;
     const exact=verified??existing;
     if(exact){if(!usedLocal.has(exact.id)){out.push({kind:"local",track:exact,...(verified?{matchedSource:provider}:{})});usedLocal.add(exact.id)}}
     else out.push({kind:"metadata",track:t});
   }
 };
 add("yandex");
 for(const t of local)if(!usedLocal.has(t.id)){out.push({kind:"local",track:t});usedLocal.add(t.id)}
 add("soundcloud");add("hitmo");
 return out;
}

export function providerPage(t:MetadataTrack){
 if((t.source_origin!=="authorized_export"&&t.source_origin!=="metadata_api")||t.key!==t.provider+":"+t.source_id)return null;
 const id=t.source_id;
 if(t.provider==="soundcloud" && /^sc:[a-z0-9_-]+\/[a-z0-9_-]+$/.test(id)){
   const path=id.slice(3);
   return {page:"https://soundcloud.com/"+path,embed:"https://w.soundcloud.com/player/?"+new URLSearchParams({
     url:"https://soundcloud.com/"+path,auto_play:"true",download:"false",show_comments:"false",color:"#4386ff"
   })};
 }
 return null;
}
