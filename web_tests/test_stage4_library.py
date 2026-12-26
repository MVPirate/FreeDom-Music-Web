"""Stage4 metadata, synchronization, reversible offline V2 checks.
No external HTTP or real catalog data; mock transport only for OIDC signatures.
"""
import asyncio, io, base64, struct, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from web_stage import database,artist_catalog_store
from web_stage.catalog_stage import CatalogManifest,load,metadata_for_track
from web_stage.staging import StagingConfig,initialize_stage,create_staging
from web_stage.store import connect
from web_stage import wave_v2_rehearsal as rehearsal
from web_tests.provider import Provider

P='/api/web/data'
AUTH='/api/web/auth'

@pytest.fixture
def catalog_config(tmp_path):
    p=tmp_path/'freedom-web-stage4-library';p.mkdir(mode=0o700)
    before=(database.DB_PATH,database.CATALOG_DB_PATH,artist_catalog_store.CATALOG_DB_PATH)
    cfg=StagingConfig('https://freedommusic.test','12345','local-test-credential-only-987',frozenset({890000000001,890000000002}),p,p/'staging.sqlite3')
    initialize_stage(cfg)
    try:yield cfg
    finally:database.DB_PATH,database.CATALOG_DB_PATH,artist_catalog_store.CATALOG_DB_PATH=before


def manifest(n=2, with_cover=False):
    cover=None
    if with_cover:
        f=io.BytesIO();Image.new('RGB',(16,16),'blue').save(f,format='PNG');cover='data:image/png;base64,'+base64.b64encode(f.getvalue()).decode()
    return CatalogManifest.model_validate(dict(schema_version=1,synthetic=True,artists=[dict(id='stage4-artist',name='Scale Artist')],albums=[dict(id='stage4-album',artist_id='stage4-artist',title='Scale Album',year=2026,cover=cover)],recordings=[dict(recording_id='synthetic-wave-recording'+str(i//2),version_id='v'+str(i%2),version_label='live' if i%2 else 'original',source_id='stage4-source'+str(i),artist_id='stage4-artist',title=f'Scale Track {i:06}',duration_ms=24000) for i in range(n)],memberships=[dict(album_id='stage4-album',recording_id='synthetic-wave-recording'+str(i//2),version_id='v'+str(i%2),disc=i//10000+1,position=i%10000+1) for i in range(n)]))


def test_catalog_integrity_and_versions(catalog_config):
    path=catalog_config.db_path;m=manifest(with_cover=True)
    assert load(path,m)['added']==2
    assert load(path,m)['added']==0
    with connect(path) as db:
        rows=db.execute('SELECT track_id,recording_id,version_id FROM web_catalog_recordings ORDER BY track_id').fetchall()
        assert len(rows)==2 and rows[0][1]==rows[1][1] and rows[0][2]!=rows[1][2]
        assert metadata_for_track(db,rows[0][0])['version_label']=='original'
        assert len(db.execute('SELECT * FROM yandex_recording_releases').fetchall())==2
        assert db.execute('SELECT cover_mime FROM artist_catalog_albums').fetchone()[0]=='image/png'
        assert db.execute('SELECT count(*) FROM tracks WHERE file_path IS NOT NULL OR source_url IS NOT NULL OR uploaded_by IS NOT NULL').fetchone()[0]==0
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    wrong=m.model_copy(deep=True);wrong.recordings[0].title='conflicting metadata'
    with pytest.raises(ValueError,match='recording version conflict'):load(path,wrong)
    with connect(path) as db:assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==2

@pytest.mark.parametrize('bad_field,value',[('source_url','https://invalid.test/song'),('uploaded_by',1),('file_path','/secret'),('token','not-allowed')])
def test_manifest_refuses_nonmetadata(bad_field,value):
    raw=manifest().model_dump();raw['recordings'][0][bad_field]=value
    with pytest.raises(ValueError):CatalogManifest.model_validate(raw)


def test_manifest_rejects_unreviewed_real(catalog_config):
    raw=manifest().model_copy(update={'synthetic':False})
    with pytest.raises(ValueError,match='approval'):load(catalog_config.db_path,raw)
    with pytest.raises(RuntimeError):load(catalog_config.db_path,manifest(),mode='preview')


def test_manifest_conflict_atomic(catalog_config):
    m=manifest(3);m.memberships[0].version_id='missing'
    with pytest.raises(ValueError,match='unknown membership'):load(catalog_config.db_path,m)
    with connect(catalog_config.db_path) as db:assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==0


def test_metadata_catalog_scale(catalog_config):
    path=catalog_config.db_path;t=time.perf_counter();m=manifest(162000)
    result=load(path,m);elapsed=time.perf_counter()-t
    assert result['added']==162000
    start=time.perf_counter()
    pages=asyncio.run(database.search_tracks('Scale Track 161999',limit=20))
    search_ms=(time.perf_counter()-start)*1000
    assert len(pages)==1 and pages[0]['title']=='Scale Track 161999'
    with connect(path) as db:
        assert db.execute('SELECT count(*) FROM web_catalog_recordings').fetchone()[0]==162000
        assert db.execute('SELECT count(*) FROM artist_catalog_tracks').fetchone()[0]==162000
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    print(f'162k metadata load+validation={elapsed:.2f}s; FTS exact lookup={search_ms:.2f}ms; DB size={path.stat().st_size/1024/1024:.2f} MiB')


def login(c,p,cfg,uid):
    loc=c.get(AUTH+'/login').headers['location']
    callback=p.callback(loc,uid,client=cfg.telegram)
    r=c.get(callback);assert r.status_code==303,r.text
    return c.get(AUTH+'/me').json()


def h(c):return {'Origin':str(c.base_url).rstrip('/'),'x-csrf':c.get(AUTH+'/me').json()['csrf']}


def test_two_browser_sync_and_retry(catalog_config):
    cfg=catalog_config;path=cfg.db_path;load(path,manifest(with_cover=True));p=Provider()
    app=create_staging(cfg)
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as a, TestClient(app,base_url=cfg.origin,follow_redirects=False) as b, TestClient(app,base_url=cfg.origin,follow_redirects=False) as other, p.mock():
        u=login(a,p,cfg,1);u2=login(b,p,cfg,1);u3=login(other,p,cfg,2)
        uid=u['id'];assert u2['id']==uid and u3['id']!=uid
        assert a.cookies.get('__Host-fm')!=b.cookies.get('__Host-fm')
        with connect(path) as db:
            ids=[r[0] for r in db.execute('SELECT track_id FROM web_catalog_recordings ORDER BY track_id')]
        au=h(a);bu=h(b);so=other.get(P+'/sync').json()
        initial=a.get(P+'/sync').json();assert initial==b.get(P+'/sync').json()
        assert a.put(P+'/reactions/'+str(ids[0]),json={'reaction':'like'},headers=au).status_code==200
        assert b.get(P+'/reactions').json()['reactions'][str(ids[0])]=='like'
        reaction_rev=b.get(P+'/sync').json();assert int(reaction_rev['library_revision'])>int(initial['library_revision']) and reaction_rev['history_revision']==initial['history_revision']
        assert a.put(P+'/reactions/'+str(ids[1]),json={'reaction':'dislike'},headers=au).status_code==200
        assert b.get(P+'/reactions').json()['reactions'][str(ids[1])]=='dislike'
        payload={'title':'Cross-browser playlist','request_id':'create-qa-1'}
        made=a.post(P+'/playlists',json=payload,headers=au);assert made.status_code==200,made.text
        pl=made.json();pid=pl['id'];uri=P+'/playlists/'+str(pid)
        # Request replay after lost response and reconnect: same account, new browser cookie.
        assert b.post(P+'/playlists',json=payload,headers=bu).json()['id']==pid
        assert b.post(P+'/playlists',json={**payload,'title':'new title'},headers=bu).status_code==409
        assert b.get(P+'/playlists').json()['total']==1
        assert other.get(uri).status_code==404
        p1=a.post(uri+'/tracks',json={'track_ids':ids,'version':pl['version']},headers=au).json()
        assert b.get(uri).json()['count']==2
        assert all(t['playable'] is False for t in b.get(uri).json()['tracks'])
        assert b.get(uri).json()['covers']
        assert all(t['playable'] is False for t in a.get(P+'/library?category=tracks').json()['items'])
        # Real simultaneous stale edits on independent sessions: exactly one succeeds.
        cover=manifest(with_cover=True).albums[0].cover
        def write1():return a.patch(uri,json={'version':p1['version'],'title':'Browser A','cover':cover},headers=au)
        def write2():return b.patch(uri,json={'version':p1['version'],'title':'Browser B'},headers=bu)
        with ThreadPoolExecutor(max_workers=2) as pool:
            q1,q2=pool.submit(write1),pool.submit(write2);r1,r2=q1.result(),q2.result()
        assert sorted((r1.status_code,r2.status_code))==[200,409]
        current=b.get(uri).json();assert current['title'] in ('Browser A','Browser B')
        latest=b.patch(uri,json={'version':current['version'],'cover':cover,'title':'Final title'},headers=bu).json()
        reordered=b.put(uri+'/order',json={'version':latest['version'],'track_ids':ids[::-1]},headers=bu).json()
        assert [x['id'] for x in a.get(uri).json()['tracks']]==ids[::-1]
        assert a.get(uri).json()['cover']==cover and a.get(uri).json()['title']=='Final title'
        copybody={'title':'Copy','request_id':'copy-qa-1'}
        copyid=a.post(uri+'/copy',json=copybody,headers=au).json()['id']
        assert b.post(uri+'/copy',json=copybody,headers=bu).json()['id']==copyid
        event={'event_id':'sync-event','play_id':'sync-play','track_id':ids[0],'position':0.0,'event':'playing','context':'playlist'}
        before_history=a.get(P+'/sync').json()
        assert a.post(P+'/history',json=event,headers=au).json()['recorded']
        after_history=b.get(P+'/sync').json();assert int(after_history['history_revision'])>int(before_history['history_revision']) and after_history['library_revision']==before_history['library_revision']
        assert b.post(P+'/history',json=event,headers=bu).json()['duplicate']
        assert b.get(P+'/history').json()['total']==1
        album=a.get(P+'/library?category=albums').json()['items'][0]['id']
        assert a.put(P+'/albums/'+album+'/save',json={'active':True},headers=au).status_code==200
        assert b.get(P+'/albums/'+album+'/save').json()['active']
        assert b.put(P+'/artists/Scale Artist/follow',json={'active':True},headers=bu).status_code==200
        assert a.get(P+'/artists/Scale Artist/follow').json()['active']
        with connect(path) as db:
            db.execute('UPDATE users SET is_premium=1,premium_expires_at=? WHERE id=?',((datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),uid))
        assert a.get(P+'/sync').json()['premium_active'] and b.get(P+'/sync').json()['premium_active']
        eq={'enabled':True,'gains':[1,2,3,4,5],'presets':{'Shared':[5,4,3,2,1]}}
        assert a.put('/api/web/equalizer',json=eq,headers=au).json()==eq
        assert b.get('/api/web/equalizer').json()==eq
        assert b.put('/api/web/consent',json={'consent':True},headers=bu).status_code==200
        assert a.get('/api/web/music/wave-v2/status').json()['available'] is False
        assert a.get('/api/web/music/wave-v2/status').json()['fallback']=='v1'
        final=a.get(P+'/sync').json();assert final==b.get(P+'/sync').json() and int(final['revision'])>int(initial['revision'])
        assert other.get(P+'/sync').json()==so and other.get(P+'/history').json()['total']==0
        # Explicit logout/re-login, state persisted, no new account.
        assert b.post(AUTH+'/logout',headers=bu).status_code==200
        assert login(b,p,cfg,1)['id']==uid
        assert b.get(uri).json()['version']==reordered['version']
        with connect(path) as db:
            db.execute('UPDATE users SET premium_expires_at=? WHERE id=?',((datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),uid))
        assert not a.get(P+'/sync').json()['premium_active'] and not b.get(P+'/sync').json()['premium_active']
        assert a.get('/api/web/equalizer').status_code==403
        with connect(path) as db:assert db.execute('SELECT count(*) FROM users').fetchone()[0]==2


def test_v2_rehearsal_and_rollback(catalog_config):
    # Only this freshly created test DB is explicitly converted to synthetic mode;
    # production/staging marker is never accepted by the rehearsal.
    path=catalog_config.db_path
    with connect(path) as db:
        with pytest.raises(RuntimeError):rehearsal.migrate(db)
        db.execute('DROP TABLE web_staging');db.execute('CREATE TABLE web_synthetic(version INTEGER)');db.execute('INSERT INTO web_synthetic VALUES(1)')
    load(path,manifest(),mode='preview')
    with connect(path) as db:
        before=[tuple(r) for r in db.execute('SELECT id,title,artist FROM tracks ORDER BY id')]
        db.execute('BEGIN IMMEDIATE');rehearsal.migrate(db);rehearsal.migrate(db)
        ids=[r[0] for r in db.execute('SELECT track_id FROM web_catalog_recordings ORDER BY track_id')]
        a=rehearsal.bind_synthetic(db,ids[0]);b=rehearsal.bind_synthetic(db,ids[1]);assert a[0]==b[0] and a[1]!=b[1]
        one=struct.pack('<512f',1,*([0]*511));two=struct.pack('<512f',0,1,*([0]*510))
        assert rehearsal.put_synthetic(db,*a,one) and rehearsal.put_synthetic(db,*a,one)
        assert rehearsal.put_synthetic(db,*b,two,strategy='B')
        with pytest.raises(ValueError,match='conflicting vector replay'):rehearsal.put_synthetic(db,*a,two)
        with pytest.raises(ValueError,match='unapproved'):rehearsal.put_synthetic(db,a[0],'0'*64,one)
        assert db.execute('SELECT count(*) FROM web_wave_rehearsal_vectors').fetchone()[0]==2
        rehearsal.rollback(db);rehearsal.rollback(db)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'web_wave_rehearsal_%'").fetchone()
        assert [tuple(r) for r in db.execute('SELECT id,title,artist FROM tracks ORDER BY id')]==before
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'

@pytest.mark.parametrize('body',[b'',struct.pack('<512f',*([0]*512)),struct.pack('<512f',float('nan'),*([0]*511)),struct.pack('<512f',float('inf'),*([0]*511)),struct.pack('<512f',2,*([0]*511))])
def test_vectors_reject_invalid(body):
    with pytest.raises(ValueError):rehearsal.unpack_vector(body)

@pytest.mark.parametrize('premium',[False,True])
@pytest.mark.parametrize('consent',[False,True])
@pytest.mark.parametrize('tester',[False,True])
@pytest.mark.parametrize('v1',[False,True])
def test_v2_closed_status_independent_of_eligibility(premium,consent,tester,v1):
    from backend.web_rights import Access,rights
    from web_stage.wave_v2_contract import closed_status
    expires=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
    u={'is_premium':premium,'premium_expires_at':expires if premium else None}
    enabled=frozenset({'wave_v2'} | ({'wave_v1'} if v1 else set()))
    state=closed_status(rights(u,Access(True,admin=True,tester=tester,consent=consent,enabled=enabled)))
    assert state['eligible'] is premium and state['consent'] is consent
    assert state['mode']=='off' and state['available'] is False
    assert state['fallback']==('v1' if v1 else None)
