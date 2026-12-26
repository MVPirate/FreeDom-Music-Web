export type WaveMood="calm"|"balanced"|"energetic";
export type WavePrefs={mode:"v1"|"v2";mood:WaveMood;manualEnergy:boolean;energy:number;novelty:number;diversity:number};
export const defaultWavePrefs:WavePrefs={mode:"v1",mood:"balanced",manualEnergy:false,energy:0,novelty:0,diversity:0};
export type WaveCapabilities={eligible:boolean;available:boolean;consent:boolean;fallback:string|null;mode:string;reason:string;synthetic?:boolean;supported?:{mood?:WaveMood[];energy?:{min:number;max:number};novelty?:{min:number;max:number};diversity?:{min:number;max:number}}};
const bounded=(n:number,r:{min:number;max:number})=>String(Math.min(r.max,Math.max(r.min,Number.isFinite(n)?n:0)));
export function previewV2Allowed(status:WaveCapabilities|undefined,previewBuild:boolean){return !!previewBuild&&status?.available===true&&status.eligible===true&&status.consent===true&&status.synthetic===true;}
export function waveRequest(prefs:WavePrefs,status:WaveCapabilities|undefined,previewBuild:boolean,session:string){
 if(prefs.mode!=="v2"||!previewV2Allowed(status,previewBuild))return "wave?limit=20";
 const p=new URLSearchParams({limit:"20",session});
 const supported=status?.supported??{};
 if(prefs.manualEnergy&&supported.energy)p.set("energy",bounded(prefs.energy,supported.energy));
 else if(supported.mood?.includes(prefs.mood))p.set("mood",prefs.mood);
 if(supported.novelty)p.set("novelty",bounded(prefs.novelty,supported.novelty));
 if(supported.diversity)p.set("diversity",bounded(prefs.diversity,supported.diversity));
 return "wave-v2/recommend?"+p.toString()
}
