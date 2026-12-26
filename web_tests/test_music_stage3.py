import io
import wave
import time
from fastapi.testclient import TestClient
from web_stage.app import create
from web_stage.store import prepare,connect
from web_tests.provider import Provider, ORIGIN, BOT, service
from web_tests.test_web import login, headers
from web_stage.music import synthetic_audio

PREFIX="/api/web/music"
def test_local_upload_is_private_and_deduplicated():
    path=prepare("mediaunit")
    p=Provider()
    with TestClient(create(path,service,BOT,mode="local"),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        assert c.get(PREFIX+"/mode").json()["mode"]=="local"
        assert c.get(PREFIX+"/prepare/101").status_code==503
        b=io.BytesIO()
        with wave.open(b,"wb") as w:
            w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000);w.writeframes(b"\0\0"*8000)
        data=b.getvalue()
        h=headers(c)
        assert c.post(PREFIX+"/local?filename=bad.exe",content=data,headers=h).status_code==415
        assert c.post(PREFIX+"/local?filename=spoof.wav",content=b"not wav",headers=h).status_code==415
        u=PREFIX+"/local?filename=private.wav"
        first=c.post(u,content=data,headers=h)
        assert first.status_code==200,first.text
        id=first.json()["track"]["id"]
        assert id>=1000000000
        try:
            assert first.json()["track"]["duration"]==1
            again=c.post(u,content=data,headers=h)
            assert again.json()["duplicate"] and again.json()["track"]["id"]==id
            assert id in [t["id"] for t in c.get(PREFIX+"/search?q=private").json()["tracks"]]
            prep=c.get(PREFIX+f"/prepare/{id}").json()
            r=c.get(prep["url"],headers={"Range":"bytes=0-43"})
            assert r.status_code==206 and r.content[:4]==b"RIFF",r.text
            assert c.head(prep["url"]).status_code==200
            login((c,p),2)
            assert c.get(PREFIX+f"/prepare/{id}").status_code==404
            assert c.get(prep["url"]).status_code==404
            assert c.delete(PREFIX+f"/local/{id}",headers=headers(c)).status_code==404
            assert id not in [t["id"] for t in c.get(PREFIX+"/search?q=private").json()["tracks"]]
        finally:
            login((c,p),1)
            assert c.delete(PREFIX+f"/local/{id}",headers=headers(c)).status_code==200
        assert c.get(PREFIX+f"/prepare/{id}").status_code==404

def test_paginated_search_wave_and_dislike():
    path=prepare("waveunit");p=Provider()
    with TestClient(create(path,service,BOT),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        a=c.get(PREFIX+"/search?q=&category=tracks&limit=2").json()
        b=c.get(PREFIX+"/search?q=&category=tracks&limit=2&offset="+str(a["next_offset"])).json()
        assert len(a["tracks"])==2 and len(b["tracks"])==2
        assert {t["id"] for t in a["tracks"]}.isdisjoint(t["id"] for t in b["tracks"])
        with connect(path) as db:
            db.execute("INSERT OR REPLACE INTO web_dislikes(uid,tid,created) VALUES(1,101,?)",(time.time(),))
        try:
            wave=c.get(PREFIX+"/wave?limit=20")
            assert wave.status_code==200,wave.text
            body=wave.json()
            assert body["source"]=="wave_v1" and body["tracks"]
            assert 101 not in [t["id"] for t in body["tracks"]]
        finally:
            with connect(path) as db: db.execute("DELETE FROM web_dislikes WHERE uid=1 AND tid=101")
        assert c.post(PREFIX+"/external/resolve",json={"track_id":101},headers=headers(c)).status_code==503

def test_pcm_cache_performance():
    # CPU-only measured WAV construction; browser playback timing separate.
    cold=[]; warm=[]
    for i in range(20):
        synthetic_audio.cache_clear()
        t=time.perf_counter();a=synthetic_audio(101);cold.append((time.perf_counter()-t)*1000)
        t=time.perf_counter();b=synthetic_audio(101);warm.append((time.perf_counter()-t)*1000)
        assert a is b and a[:4]==b"RIFF"
    def stats(x):
        x=sorted(x)
        return {"p50":round((x[9]+x[10])/2,3),"p95":round(x[18],3),"max":round(x[-1],3)}
    print("PCM cold ms",stats(cold),"warm ms",stats(warm))

def test_all_supported_formats_and_tagged_local_media():
    import shutil,subprocess,tempfile
    import pytest
    from web_stage import STAGE
    from web_stage.local_media import parse
    ffmpeg=shutil.which("ffmpeg")
    if not ffmpeg:pytest.skip("ffmpeg not installed for synthetic fixture generation")
    codecs={"mp3":["-c:a","libmp3lame"],"flac":["-c:a","flac"],"wav":["-c:a","pcm_s16le"],"ogg":["-c:a","libvorbis"],"m4a":["-c:a","aac"],"aac":["-c:a","aac","-f","adts"]}
    with tempfile.TemporaryDirectory(dir=STAGE) as folder:
        from pathlib import Path
        for ext,codec in codecs.items():
            f=Path(folder)/("synthetic."+ext)
            subprocess.run([ffmpeg,"-nostdin","-hide_banner","-loglevel","error","-f","lavfi","-i","sine=frequency=440:sample_rate=44100","-t","1",*codec,str(f)],check=True,timeout=20,capture_output=True)
            result=parse(f.read_bytes(),f.name,ext)
            assert result["duration"]>0.8,(ext,result)

def test_tagged_audio_casefold_cover_and_lyrics():
    from mutagen.wave import WAVE
    from mutagen.id3 import TIT2,TPE1,TALB,TRCK,TDRC,APIC,USLT
    from PIL import Image
    path=prepare("mediaunit");p=Provider()
    b=io.BytesIO()
    with wave.open(b,"wb") as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000);w.writeframes(b"\0\0"*8000)
    pic=io.BytesIO();Image.new("RGB",(8,8),(20,30,40)).save(pic,format="PNG")
    media=WAVE(b);media.add_tags()
    for tag in [TIT2(encoding=3,text=["Тестовый ТРЕК"]),TPE1(encoding=3,text=["Автор","Гость"]),TALB(encoding=3,text=["АЛЬБОМ"]),
                TRCK(encoding=3,text=["2/3"]),TDRC(encoding=3,text=["2025"]),APIC(encoding=3,mime="image/png",type=3,desc="",data=pic.getvalue()),
                USLT(encoding=3,lang="rus",desc="",text="[00:00.00]Тестовая строка\n[00:00.50]Вторая")]:
        media.tags.add(tag)
    media.save(b)
    with TestClient(create(path,service,BOT,mode="local"),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        r=c.post(PREFIX+"/local?filename=tagged.wav",content=b.getvalue(),headers=headers(c))
        assert r.status_code==200,r.text
        t=r.json()["track"];id=t["id"]
        try:
            assert t["title"]=="Тестовый ТРЕК" and t["album"]=="АЛЬБОМ"
            assert t["artists"]==["Автор","Гость"] and t["track_number"]=="2/3"
            assert t["year"]=="2025" and t["cover"]
            assert c.get(t["cover"]).headers["content-type"]=="image/png"
            assert c.get(PREFIX+"/local?q=тЕсТоВыЙ&sort=title").json()["tracks"][0]["id"]==id
            assert c.get(PREFIX+"/search?q=альбом&category=albums").json()["albums"][0]["id"]==t["album_id"]
            assert c.get(PREFIX+f"/album/{t['album_id']}").json()["tracks"][0]["id"]==id
            assert c.get(PREFIX+"/artist/Автор").json()["tracks"][0]["id"]==id
            assert len(c.get(PREFIX+f"/lyrics/{id}").json()["lines"])==2
        finally:
            assert c.delete(PREFIX+f"/local/{id}",headers=headers(c)).status_code==200


def test_local_delete_open_file_defers_exact_private_copy(monkeypatch):
    import hashlib
    import pathlib
    from web_stage.local_media import filefor, initialize
    path=prepare("mediaunit");p=Provider()
    b=io.BytesIO()
    with wave.open(b,"wb") as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000);w.writeframes(b"\x05\x11"*8000)
    data=b.getvalue();digest=hashlib.sha256(data).hexdigest()
    f=filefor(path,dict(uid=1,sha256=digest,ext="wav"))
    with TestClient(create(path,service,BOT,mode="local"),base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        r=c.post(PREFIX+"/local?filename=open-preview.wav",content=data,headers=headers(c))
        assert r.status_code==200,r.text
        id=r.json()["track"]["id"]
        original_unlink=pathlib.Path.unlink
        def sharing_violation(self,*args,**kwargs):
            if self==f:raise PermissionError(13,"simulated Windows sharing violation",str(f))
            return original_unlink(self,*args,**kwargs)
        try:
            with monkeypatch.context() as m:
                m.setattr(pathlib.Path,"unlink",sharing_violation)
                r=c.delete(PREFIX+f"/local/{id}",headers=headers(c))
                assert r.status_code==200 and r.json()=={"ok":True,"cleanup_pending":True}
                assert f.exists() and c.get(PREFIX+f"/stream/{id}").status_code==404
                assert c.get(PREFIX+f"/prepare/{id}").status_code==404
                initialize(path)
                assert f.exists()
        finally:
            initialize(path)
        assert not f.exists()
        with connect(path) as db:
            assert not db.execute("SELECT 1 FROM web_local_cleanup WHERE uid=1 AND sha256=?",(digest,)).fetchone()
