"""Generate original, diverse *test compositions*, not third-party recordings.
No online AI, copyrighted samples, lyrics, artist simulation or download.
Each arrangement has its own motif, harmonic progression, tempo and sound.
Only use in isolated test inventory (explicitly labeled procedural).
"""
import argparse, hashlib, json, math, os, shutil, subprocess, wave
from pathlib import Path
import numpy as np
from mutagen import File as MediaFile

SR=24000
# title, album, genre, tempo, tonic midi, chord roots, motif scale degrees, mode, arrangement
SPECS=[
("Signal at Dawn","Stage5 Electronic Sketches","electronic",112,57,[0,5,7,3],[0,2,4,5,4,2,0,-1],"major","synth"),
("Orbit Lantern","Stage5 Electronic Sketches","ambient electronic",82,55,[0,8,3,10],[4,2,6,3,1,0,2,4],"minor","pad"),
("Night Tram","Stage5 Electronic Sketches","dance",126,48,[0,7,10,5],[0,0,3,4,6,4,3,1],"minor","dance"),
("Copper Pulses","Stage5 Electronic Sketches","bass synth",104,50,[0,3,5,8],[0,4,1,5,2,6,3,0],"dorian","bass"),
("Kinetic Glass","Stage5 Electronic Sketches","chiptune",142,60,[0,9,5,7],[0,4,7,2,5,3,6,1],"major","chip"),
("Blue Courtyard","Stage5 Acoustic Sketches","piano",74,60,[0,5,9,7],[0,1,2,4,3,2,0,5],"major","piano"),
("Paper Boats","Stage5 Acoustic Sketches","folk instrumental",96,55,[0,7,5,0],[1,3,4,6,5,3,2,1],"major","pluck"),
("Amber Study","Stage5 Acoustic Sketches","classical-inspired",88,58,[0,3,8,7],[0,2,1,3,4,6,5,4],"minor","piano"),
("Window Rain","Stage5 Acoustic Sketches","calm instrumental",66,53,[0,5,2,7],[4,3,2,1,0,2,3,1],"major","pad"),
("Lantern Waltz","Stage5 Acoustic Sketches","triple-meter",102,62,[0,7,9,5],[0,2,4,2,1,3,5,4],"major","waltz"),
("Midnight Arcade","Stage5 Beat Sketches","funk bass",106,45,[0,3,5,10],[0,2,0,4,3,2,6,4],"dorian","funk"),
("Granite Steps","Stage5 Beat Sketches","hip-hop beat",88,50,[0,5,8,10],[3,1,0,0,4,3,2,1],"minor","beat"),
("Mosaic Runner","Stage5 Beat Sketches","energetic rock-inspired",132,52,[0,7,8,10],[0,4,0,2,5,4,3,1],"minor","rock"),
("Late Coffee","Stage5 Beat Sketches","lounge",94,53,[0,2,7,9],[0,1,3,4,6,5,3,2],"dorian","jazz"),
("Tidal Drive","Stage5 Beat Sketches","synth groove",118,51,[0,8,10,7],[0,2,5,2,3,6,4,1],"minor","dance"),
("Quiet Harbor","Stage5 Atmosphere Sketches","ambient",62,55,[0,5,7,9],[0,4,2,5,3,6,1,2],"major","pad"),
("Silver Thread","Stage5 Atmosphere Sketches","melodic instrumental",78,59,[0,4,5,7],[5,4,1,3,2,4,0,2],"major","pluck"),
("Red Horizon","Stage5 Atmosphere Sketches","cinematic",97,48,[0,8,3,7],[0,2,4,6,5,3,2,0],"minor","cinematic"),
("Sunlit Circuit","Stage5 Atmosphere Sketches","bright electronic",124,56,[0,7,9,5],[2,4,6,5,0,3,1,4],"major","chip"),
("Glasswater","Stage5 Atmosphere Sketches","slow bass and keys",72,50,[0,3,7,10],[0,3,5,4,2,0,1,4],"dorian","bass"),
]
SCALES={"major":[0,2,4,5,7,9,11],"minor":[0,2,3,5,7,8,10],"dorian":[0,2,3,5,7,9,10]}
def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def note_freq(m):return 440.*2**((m-69)/12)
def note(m,dur,kind):
    n=max(1,int(SR*dur));t=np.arange(n,dtype=np.float32)/SR;f=note_freq(m);p=2*np.pi*f*t
    a=np.minimum(1,t/(.012 if kind not in ('pad','cinematic') else .14))
    rel=np.minimum(1,np.maximum(0,(dur-t)/(.10 if kind not in ('pad','cinematic') else .35)))
    if kind=='piano':
        y=(np.sin(p)+.42*np.sin(2*p)*np.exp(-2*t)+.18*np.sin(3*p)*np.exp(-3.5*t))*np.exp(-1.6*t)
    elif kind=='pluck':
        y=(np.sin(p)+.5*np.sin(2*p)+.19*np.sin(4*p))*np.exp(-4.2*t)
    elif kind=='bass':
        y=(np.sin(p)+.20*np.sin(2*p)+.13*np.sin(3*p))*np.exp(-.4*t)
    elif kind=='chip':
        y=.75*np.sign(np.sin(p))+.20*np.sin(2*p)
    elif kind in ('pad','cinematic'):
        y=.45*np.sin(p)+.27*np.sin(p*1.003)+.25*np.sin(p*.997)+.12*np.sin(2*p)*np.sin(.8*t+1)
    else:
        y=(np.sin(p)+.27*np.sin(2*p)+.16*np.sin(3*p))*np.exp(-.7*t)
    return (y*a*rel).astype('float32')
def add(x,start,y,amp,pan=0):
    p=max(0,int(start*SR));n=min(len(y),len(x)-p)
    if n<=0:return
    g=np.sqrt((1+np.array([-pan,pan],dtype=np.float32))/2)
    x[p:p+n]+=y[:n,None]*np.float32(amp)*g
def drum(kind,rng):
    dur={'kick':.22,'snare':.15,'hat':.08}[kind];t=np.arange(int(dur*SR),dtype=np.float32)/SR
    if kind=='kick':return (np.sin(2*np.pi*(44*t+65*.038*(1-np.exp(-t/.038))))*np.exp(-t*18)).astype('float32')
    noise=rng.normal(0,1,len(t)).astype('float32')
    hp=np.diff(noise,prepend=0).astype('float32')*.4
    return (hp*np.exp(-t*(28 if kind=='snare' else 55))).astype('float32')
def render(spec,index):
    title,album,genre,bpm,tonic,chords,motif,mode,kind=spec
    bpm=float(bpm);beat=60/bpm; meter=3 if kind=='waltz' else 4
    bars=24 if bpm>105 else 20; bar=beat*meter;total=bars*bar+.6
    x=np.zeros((int(total*SR),2),dtype=np.float32)
    scale=SCALES[mode];rng=np.random.default_rng(18000+index); percussion=kind in ('dance','chip','bass','beat','funk','rock','jazz','synth')
    def degree(k):return scale[k%7]+12*(k//7)
    for i in range(bars):
        root=chords[(i+(1 if 12<=i<20 and index%2 else 0))%len(chords)];base=i*bar
        # The B section changes melody contour and voicing, rather than duplicating a recording.
        if i<2 or i>=bars-2:layer=.56
        else:layer=1
        major=mode=='major' or root in (5,8,10)
        chord=[tonic+root,tonic+root+(4 if major else 3),tonic+root+7]
        if kind in ('pad','cinematic','synth','dance'):
            for j,m in enumerate(chord):add(x,base+.05*j,note(m,bar*.92,'pad'),.070*layer,(-.45+.45*j))
        else:
            for j in range(meter*2):
                m=chord[(j+(1 if i%2 else 0))%3]+(12 if j%3==2 else 0)
                add(x,base+j*beat/2,note(m,beat*.68,'piano' if kind in ('piano','waltz','jazz') else 'pluck'),.11*layer,(-.25 if j%2 else .25))
        if percussion or kind in ('bass','cinematic'):
            for j in range(meter):
                if (kind in ('beat','funk') and j==2 and i%2==0):continue
                m=tonic+root-12+(7 if j==3 and i%2 else 0)
                add(x,base+j*beat,note(m,beat*.80,'bass'),.18*layer,0)
        if i>=2 and i<bars-1:
            pattern=motif if i<12 else list(reversed(motif))
            step=beat/2 if kind in ('chip','dance','funk','rock') else beat
            for j in range(int(bar/step)):
                if (i+j+index)%7==0:continue
                v=pattern[(j+i*2)%len(pattern)]
                m=tonic+12+degree(v)+(root if i%4==3 else 0)
                add(x,base+j*step,note(m,step*1.13 if kind in ('pad','cinematic') else step*.82,kind),.12*layer, .18 if (j+i)%2 else -.18)
        if percussion and 2<=i<bars-2:
            for j in range(meter):
                if kind in ('dance','chip','synth') or j in (0,2) or (kind=='beat' and j==3 and i%2==0):
                    add(x,base+j*beat,drum('kick',rng),.24)
                if j%2==1:add(x,base+j*beat,drum('snare',rng),.13,.08)
                for off in (0,.5):add(x,base+(j+off)*beat,drum('hat',rng),.05,-.3 if off else .3)
    fade=int(SR*.5);x[:fade]*=np.linspace(0,1,fade,dtype=np.float32)[:,None];x[-fade:]*=np.linspace(1,0,fade,dtype=np.float32)[:,None]
    x=np.tanh(x*1.15);peak=float(np.max(np.abs(x)))
    if peak>0.85:x*=.85/peak
    return (x*32767).astype('<i2')
def main():
    p=argparse.ArgumentParser();p.add_argument('--out',required=True);a=p.parse_args()
    root=Path(a.out).resolve(); expected=(Path.cwd()/'.stage'/'stage5-own').resolve()
    if root!=expected:raise SystemExit('Only private .stage/stage5-own output permitted')
    root.mkdir(exist_ok=True);serve=root/'serving';serve.mkdir(exist_ok=True);items=[]
    try:
        import psutil
        proc=psutil.Process()
        if os.name=='nt':proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:pass
    for i,spec in enumerate(SPECS,1):
        title,album,genre,*_=spec
        file=serve/f'fd-original-stage5-{i:02d}.mp3'
        if not file.exists():
            x=render(spec,i)
            tmp=root/f'fd-original-stage5-{i:02d}.wav'
            if tmp.exists():raise SystemExit('Existing temp file, inspect before retry')
            with wave.open(str(tmp),'wb') as w:w.setparams((2,2,SR,len(x),'NONE','not compressed'));w.writeframes(x.tobytes())
            del x
            transcode=['ffmpeg','-hide_banner','-loglevel','error','-nostdin','-threads','1','-i',str(tmp),'-codec:a','libmp3lame','-b:a','112k',str(file)]
            subprocess.run(transcode,check=True,timeout=60)
            tmp.unlink()
        dur=round(MediaFile(file).info.length*1000)
        item=dict(title=title,artist='FreeDom Test Studio (original)',album=album,genre=genre,source_id=f'freedom-test-studio:stage5-original-{i:02d}',license='Original procedural test composition; generated specifically for the owner project, no third-party recording or sample',source_page='Local FreeDom Music Stage5 original score program: deployment/staging/original_test_music.py',source_url=None,file=file.name,sha256=sha(file),size=file.stat().st_size,duration_ms=dur,format='mp3',transcoded=True)
        items.append(item)
        (root/'inventory.json').write_text(json.dumps({'tracks':items},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print('PASS',i,title,dur,file.stat().st_size,flush=True)
    print('unique',len({x['sha256'] for x in items}),'of',len(items),flush=True)
if __name__=='__main__':main()
