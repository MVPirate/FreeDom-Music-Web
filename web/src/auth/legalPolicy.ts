export type LegalConfig={enabled:false;terms_revision:null;privacy_revision:null}|{enabled:true;terms_revision:string;privacy_revision:string};
export type DocumentRevisions={terms:string|null;privacy:string|null};
export type LegalAnswer={terms_accepted:true;privacy_read:true;terms_revision:string;privacy_revision:string};
export function parseLegal(value:unknown):LegalConfig{
 if(!value||typeof value!=="object")throw new Error("legal_config_invalid");
 const x=value as Record<string,unknown>;
 if(x.enabled===false&&x.terms_revision===null&&x.privacy_revision===null)return {enabled:false,terms_revision:null,privacy_revision:null};
 if(x.enabled===true&&typeof x.terms_revision==="string"&&x.terms_revision.length>0&&typeof x.privacy_revision==="string"&&x.privacy_revision.length>0)return {enabled:true,terms_revision:x.terms_revision,privacy_revision:x.privacy_revision};
 throw new Error("legal_config_invalid");
}
export const legalMatches=(l:LegalConfig,published:DocumentRevisions)=>!l.enabled||(l.terms_revision===published.terms&&l.privacy_revision===published.privacy);
export function legalBody(fresh:LegalConfig,previous:LegalConfig|null,published:DocumentRevisions,terms:boolean,privacy:boolean):LegalAnswer|Record<string,never>|null{
 if(!fresh.enabled)return {};
 if(!legalMatches(fresh,published)||!previous?.enabled||previous.terms_revision!==fresh.terms_revision||previous.privacy_revision!==fresh.privacy_revision||!terms||!privacy)return null;
 return {terms_accepted:true,privacy_read:true,terms_revision:fresh.terms_revision,privacy_revision:fresh.privacy_revision};
}

