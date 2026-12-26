/** Home is a Wave surface, not a second now-playing screen for library tracks. */
export function waveHomeView(context:string,track:unknown,paused:boolean):{inWave:boolean;mode:"ambient"|"paused"|"reactive"}{
 const inWave=context==="wave"&&!!track;
 return {inWave,mode:inWave?(paused?"paused":"reactive"):"ambient"};
}

