export const LIBRARY_UI_VERSION=2;
type LibraryPrefs={version:number;cat:string;query:string;sort:string};
const categories=["tracks","likes","dislikes","playlists","albums","artists","local"];
const sorts=["recent","title","artist"];
export function initialLibraryPrefs(raw:unknown,{owner,staging}:{owner:boolean;staging:boolean}):LibraryPrefs{
 const v=raw&&typeof raw==="object"?raw as Record<string,unknown>:{};
 const valid=typeof v.cat==="string"&&categories.includes(v.cat)&&(!staging||v.cat!=="local");
 const cat=valid?v.cat as string:"tracks";
 // Existing owner PWA often persisted the legacy default "tracks". Migrate once;
 // subsequent explicit choices are not overwritten on reload or Home navigation.
 if(owner&&v.version!==LIBRARY_UI_VERSION&&cat==="tracks"){
  return {version:LIBRARY_UI_VERSION,cat:"likes",query:"",sort:"recent"};
 }
 return {version:LIBRARY_UI_VERSION,cat,query:typeof v.query==="string"?v.query:"",sort:typeof v.sort==="string"&&sorts.includes(v.sort)?v.sort:"recent"};
}
