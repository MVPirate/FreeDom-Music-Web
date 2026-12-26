"""Synthetic owner-only mount enrollment. No production files or real mounts."""
import hashlib
import json
from dataclasses import replace
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from web_stage.store import connect
from web_stage.staging import create_staging
from web_stage.owner_media import load_owner_media
from web_stage.staging_music import StagingMusic
from web_tests.test_stage4_music import config, login, M, A
from web_tests.provider import Provider


@pytest.mark.parametrize('ext,payload,mime',[
    ('mp3',b'ID3'+b'\0'*1021,'audio/mpeg'),
    # Synthetic ftyp container signature only; not a playable music recording.
    ('m4a',b'\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00isommp42'+b'\0'*1000,'audio/mp4'),
])
def test_owner_media_exact_enrollment_and_fail_closed(config,monkeypatch,ext,payload,mime):
    owner=890000000001;uid=27;batch='synthetic-owner-batch'
    with connect(config.db_path) as db:
        db.execute('INSERT INTO users(id,telegram_id,username) VALUES(?,?,?)',(uid,owner,'Synthetic owner'))
        db.execute('CREATE TABLE web_owner_pilot(owner_telegram_id INTEGER NOT NULL, owner_uid INTEGER NOT NULL, batch_id TEXT NOT NULL)')
        db.execute('INSERT INTO web_owner_pilot VALUES(?,?,?)',(owner,uid,batch))
        db.execute('CREATE TABLE web_owner_likes_map(source_id TEXT PRIMARY KEY, track_id INTEGER UNIQUE NOT NULL, audio_available INTEGER NOT NULL, fingerprint TEXT NOT NULL)')
        for tid,name,available in [(510,'Owner audio',1),(511,'Owner missing audio',0)]:
            db.execute("INSERT INTO tracks(id,title,artist,duration,status,uploaded_by,import_source) VALUES(?,?,?,24,'approved',?,'web_local')",(tid,name,'Synthetic Artist',uid))
            db.execute('INSERT INTO web_owner_likes_map VALUES(?,?,?,?)',(str(tid),tid,available,'synthetic'))
            db.execute('INSERT INTO likes(user_id,track_id) VALUES(?,?)',(uid,tid))
    cfg=replace(config,allowed_ids=frozenset({owner}),admin_ids=frozenset({owner}))
    with pytest.raises(RuntimeError):create_staging(cfg)
    root=cfg.data_dir/'owner_media';root.mkdir()
    name='a'*64+'.'+ext;asset=root/name;asset.write_bytes(payload)
    st=asset.stat()
    manifest=cfg.data_dir/'owner-media.json'
    data={'owner_telegram_id':owner,'batch_id':batch,'assets':[{'track_id':510,'file':name,'sha256':hashlib.sha256(payload).hexdigest(),'size':st.st_size,'mtime_ns':st.st_mtime_ns,'device':st.st_dev,'inode':st.st_ino,'duration':24}]}
    manifest.write_text(json.dumps(data),encoding='utf-8');manifest.chmod(0o600)
    # Normal file is NOT accepted, even when fingerprint matches.
    monkeypatch.setattr('web_stage.owner_media._read_only_mounts',lambda:set())
    with pytest.raises(RuntimeError,match='exact read-only mount'):create_staging(cfg,owner_media_manifest=manifest)
    monkeypatch.setattr('web_stage.owner_media._read_only_mounts',lambda:{asset})
    with pytest.raises(RuntimeError,match='singleton'):create_staging(config,owner_media_manifest=manifest)
    # Fingerprints/mounts alone cannot authorize an extension/container mismatch.
    wrong=root/('b'*64+('.mp3' if ext=='m4a' else '.m4a'));wrong.write_bytes(payload)
    ws=wrong.stat();bad=dict(data['assets'][0],file=wrong.name,size=ws.st_size,mtime_ns=ws.st_mtime_ns,device=ws.st_dev,inode=ws.st_ino)
    manifest.write_text(json.dumps(dict(data,assets=[bad])),encoding='utf-8')
    monkeypatch.setattr('web_stage.owner_media._read_only_mounts',lambda:{wrong})
    with pytest.raises(RuntimeError,match='fingerprint mismatch'):create_staging(cfg,owner_media_manifest=manifest)
    manifest.write_text(json.dumps(data),encoding='utf-8')
    monkeypatch.setattr('web_stage.owner_media._read_only_mounts',lambda:{asset})
    app=create_staging(cfg,owner_media_manifest=manifest);p=Provider()
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c,p.mock():
        assert c.get(M+'/stream/510').status_code==401
        assert c.get(M+'/search?q=Owner').status_code==401
        login(c,p,cfg)
        results=c.get(M+'/search?q=Owner&category=tracks').json()['tracks']
        assert {t['id']:t['playable'] for t in results}=={510:True,511:False}
        assert not app.state.public_music_pages.entries
        prepared=c.get(M+'/prepare/510');assert prepared.status_code==200
        head=c.head(M+'/stream/510');assert head.status_code==200 and head.headers['content-type']==mime
        assert prepared.json()['mime']==mime
        r=c.get(M+'/stream/510',headers={'Range':'bytes=0-31'});assert r.status_code==206 and r.content==payload[:32] and r.headers['content-type']==mime
        assert c.get(M+'/prepare/511').status_code==503
        assert c.get(M+'/credits').json()=={'items':[]}
        asset.write_bytes(payload+b'x')
        assert c.get(M+'/stream/510').status_code==503
        assert c.get(M+'/prepare/510').status_code==503
        assert app.state.catalog_playable_ids()==set()
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as other,p.mock():
        location=other.get(A+'/login').headers['location']
        other.get(p.callback(location,2,client=cfg.telegram))
        assert other.get(M+'/search?q=Owner').status_code in (401,403)
        assert other.get(M+'/stream/510').status_code in (401,403)
