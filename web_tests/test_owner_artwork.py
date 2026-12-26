"""Synthetic ID3 APIC / BMFF covr bytes test lazy owner artwork, no real audio."""
import hashlib
import io
import json
from dataclasses import replace
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from web_stage.owner_media import _apic,_covr,_thumbnail
from web_stage.staging import create_staging
from web_stage.store import connect
from web_tests.test_stage4_music import config,login,M
from web_tests.provider import Provider


def box(name,data):return (len(data)+8).to_bytes(4,'big')+name+data

def syncsafe(n):return bytes((n>>21&127,n>>14&127,n>>7&127,n&127))

def tagged(ext,picture):
    if ext=='mp3':
        frame=b'\0image/png\0\x03\0'+picture
        frames=b'APIC'+len(frame).to_bytes(4,'big')+b'\0\0'+frame
        return b'ID3\x03\0\0'+syncsafe(len(frames))+frames+b'\0'*100
    data=box(b'data',b'\0\0\0\x0e'+b'\0'*4+picture)
    return box(b'ftyp',b'M4A '+b'\0'*4+b'isom')+box(b'mdat',b'\0'*100)+box(b'moov',box(b'udta',box(b'meta',b'\0'*4+box(b'ilst',box(b'covr',data)))))


def png(size=(400,320)):
    out=io.BytesIO();Image.new('RGB',size,(30,60,100)).save(out,format='PNG');return out.getvalue()


@pytest.mark.parametrize('ext',['mp3','m4a'])
def test_owner_artwork_lazy_private_route(config,monkeypatch,ext):
    owner=890000000001;uid=27;batch='synthetic-owner-cover'
    with connect(config.db_path) as db:
        db.execute('INSERT INTO users(id,telegram_id,username) VALUES(?,?,?)',(uid,owner,'Synthetic owner'))
        db.execute('CREATE TABLE web_owner_pilot(owner_telegram_id INTEGER NOT NULL, owner_uid INTEGER NOT NULL, batch_id TEXT NOT NULL)')
        db.execute('INSERT INTO web_owner_pilot VALUES(?,?,?)',(owner,uid,batch))
        db.execute('CREATE TABLE web_owner_likes_map(source_id TEXT PRIMARY KEY, track_id INTEGER UNIQUE NOT NULL, audio_available INTEGER NOT NULL, fingerprint TEXT NOT NULL)')
        for tid,name,available in [(510,'Owner cover',1),(511,'Owner missing audio',0),(512,'Owner no artwork',1)]:
            db.execute("INSERT INTO tracks(id,title,artist,duration,status,uploaded_by,import_source) VALUES(?,?,?,24,'approved',?,'web_local')",(tid,name,'Synthetic Artist',uid))
            db.execute('INSERT INTO web_owner_likes_map VALUES(?,?,?,?)',(str(tid),tid,available,'synthetic'))
    cfg=replace(config,allowed_ids=frozenset({owner}),admin_ids=frozenset({owner}))
    root=cfg.data_dir/'owner_media';root.mkdir();manifest=cfg.data_dir/'owner-media.json';assets=[];files=[]
    for tid,payload in [(510,tagged(ext,png())),(512,tagged(ext,b'not an image'))]:
        name=('a' if tid==510 else 'b')*64+'.'+ext;f=root/name;f.write_bytes(payload);files.append(f);st=f.stat()
        assets.append(dict(track_id=tid,file=name,sha256=hashlib.sha256(payload).hexdigest(),size=st.st_size,mtime_ns=st.st_mtime_ns,device=st.st_dev,inode=st.st_ino,duration=24))
    manifest.write_text(json.dumps(dict(owner_telegram_id=owner,batch_id=batch,assets=assets)),encoding='utf-8');manifest.chmod(0o600)
    monkeypatch.setattr('web_stage.owner_media._read_only_mounts',lambda:set(files))
    app=create_staging(cfg,owner_media_manifest=manifest);p=Provider()
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c,p.mock():
        url=M+'/owner-cover/510'
        assert c.get(url).status_code==401
        login(c,p,cfg)
        rows=c.get(M+'/search?q=Owner&category=tracks').json()['tracks'];assert next(t for t in rows if t['id']==510)['cover']==url
        assert next(t for t in rows if t['id']==511)['cover'] is None
        result=c.get(url);assert result.status_code==200 and result.headers['content-type']=='image/jpeg' and result.headers['cache-control']=='private, no-store'
        with Image.open(io.BytesIO(result.content)) as im:
            assert max(im.size)<=256 and im.format=='JPEG' and not im.getexif()
        assert c.get(url).content==result.content
        assert c.get(M+'/owner-cover/511').status_code==404
        assert c.get(M+'/owner-cover/512').status_code==404
        assert c.get(M+'/owner-cover/999').status_code==404
        files[0].write_bytes(files[0].read_bytes()+b'x')
        assert c.get(url).status_code==503


def test_cover_oversize_and_invalid_metadata_rejected():
    assert _thumbnail(png((2100,2100))) is None
    assert _thumbnail(b'<svg></svg>') is None
    assert _apic(io.BytesIO(b'ID3\x03\0\0'+syncsafe(5*1024*1024)),10) is None
    assert _covr(io.BytesIO(b'\x00\x00\x00\x03moov'),8) is None
