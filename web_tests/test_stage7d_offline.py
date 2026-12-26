"""Independent offline grant tests: silent generated WAV, isolated staging only."""
import hashlib,json,time,wave
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from web_tests.test_stage4_music import config,login,M,A
from web_tests.provider import Provider
from web_stage.staging import create_staging
from web_stage.store import connect

@pytest.fixture
def offline(config):
    root=config.data_dir/'authorized_media';root.mkdir()
    asset=root/'quiet.wav'
    with wave.open(str(asset),'wb') as f:f.setnchannels(1);f.setsampwidth(2);f.setframerate(8000);f.writeframes(b'\0\0'*8000*3)
    payload=asset.read_bytes();sha=hashlib.sha256(payload).hexdigest();tid=510
    with connect(config.db_path) as db:
        db.execute("INSERT INTO tracks(id,title,artist,duration,status) VALUES(?,?,?,3,'approved')",(tid,'Quiet fixture','Test'))
    media=config.data_dir/'media.json';media.write_text(json.dumps({'assets':[dict(track_id=tid,file=asset.name,sha256=sha,rights_reference='Generated silence test, no music')]}),encoding='utf-8')
    app=create_staging(config,media_manifest=media);p=Provider()
    with TestClient(app,base_url=config.origin,follow_redirects=False) as c,p.mock():
        url=f'{M}/offline/{tid}'
        assert c.get(url).status_code==401
        u=login(c,p,config)
        assert c.get(url+'/grant').status_code==403
        with connect(config.db_path) as db:db.execute("UPDATE users SET is_premium=1 WHERE id=?",(u['id'],))
        manifest=config.data_dir/'offline-grants.json'
        grant=dict(uid=u['id'],track_id=tid,sha256=sha,offline_allowed=True,download_allowed=True,expires_at=int(time.time())+600)
        yield c,p,config,url,manifest,grant,payload,asset

def put(path,rows):path.write_text(json.dumps({'grants':rows}),encoding='utf-8')

def test_permission_is_independent_and_exact(offline):
    c,p,config,url,manifest,g,blob,asset=offline
    assert c.get(f'{M}/prepare/{g["track_id"]}').status_code==200
    assert c.get(url+'/grant').status_code==403 and c.get(url).status_code==403
    put(manifest,[g]);meta=c.get(url+'/grant');assert meta.status_code==200
    assert meta.json()['sha256']==g['sha256'] and meta.json()['bytes']==len(blob)
    r=c.get(url);assert r.status_code==200 and r.content==blob
    assert r.headers['X-Offline-SHA256']==g['sha256'] and r.headers['content-disposition']=='inline' and 'no-store' in r.headers['cache-control']
    put(manifest,[dict(g,download_allowed=False)]);assert c.get(url).status_code==200 and c.get(url+"?export=true").status_code==403
    put(manifest,[g]);export=c.get(url+"?export=true");assert export.status_code==200 and "attachment" in export.headers["content-disposition"] and export.content==blob
    login(c,p,config,2);assert c.get(url).status_code==403
    login(c,p,config);put(manifest,[]);assert c.get(url+'/grant').status_code==403 and c.get(url).status_code==403

@pytest.mark.parametrize('change',[{'offline_allowed':False},{'expires_at':1},{'sha256':'a'*64},{'uid':999},{'track_id':999}])
def test_invalid_grant_no_bytes(offline,change):
    c,p,config,url,manifest,g,blob,asset=offline
    put(manifest,[dict(g,**change)]);assert c.get(url).status_code in (403,404)

def test_duplicate_malformed_and_changed_file(offline):
    c,p,config,url,manifest,g,blob,asset=offline
    put(manifest,[g,g]);assert c.get(url).status_code==403
    manifest.write_text('{');assert c.get(url).status_code==403
    put(manifest,[g]);asset.write_bytes(blob+b'x');assert c.get(url).status_code in (403,503)

def test_premium_gate_expiry_and_cap(offline):
    from datetime import datetime,timezone,timedelta
    c,p,config,url,manifest,g,blob,asset=offline
    put(manifest,[g]);uid=g['uid']
    with connect(config.db_path) as db:db.execute("UPDATE users SET is_premium=0 WHERE id=?",(uid,))
    assert c.get(url+'/grant').json()['detail']=='premium_required'
    assert c.get(url).status_code==403 and c.get(url+'?export=true').status_code==403
    with connect(config.db_path) as db:db.execute("UPDATE users SET is_premium=1,premium_expires_at=? WHERE id=?",((datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),uid))
    assert c.get(url+'/grant').json()['detail']=='premium_required'
    future=datetime.now(timezone.utc)+timedelta(seconds=45)
    with connect(config.db_path) as db:db.execute("UPDATE users SET premium_expires_at=? WHERE id=?",(future.isoformat(),uid))
    meta=c.get(url+'/grant');assert meta.status_code==200
    assert 0<meta.json()['expires_at']-time.time()<=45
    assert int(c.get(url).headers['X-Offline-Expires'])<=int(future.timestamp())
    with connect(config.db_path) as db:db.execute("UPDATE users SET is_premium=0 WHERE id=?",(uid,))
    assert c.get(url+'/grant').status_code==403 and c.get(url+'?export=true').status_code==403