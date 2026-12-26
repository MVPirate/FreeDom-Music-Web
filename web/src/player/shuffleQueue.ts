export type Identified={id:number};
/** Keep playback history/current position; only randomize the future queue. */
export function toggleQueueShuffle<T extends Identified>(queue:T[],currentId:number|undefined,order:number[]|null,random=Math.random){
 const i=queue.findIndex(t=>t.id===currentId);
 if(i<0||queue.length<2)return {queue,order:null};
 const head=queue.slice(0,i+1),tail=queue.slice(i+1);
 if(order){
  const rank=new Map(order.map((id,index)=>[id,index]));
  tail.sort((a,b)=>(rank.get(a.id)??Infinity)-(rank.get(b.id)??Infinity));
  return {queue:[...head,...tail],order:null};
 }
 for(let n=tail.length-1;n>0;n--){const j=Math.floor(random()*(n+1));[tail[n],tail[j]]=[tail[j],tail[n]]}
 return {queue:[...head,...tail],order:queue.map(t=>t.id)};
}
