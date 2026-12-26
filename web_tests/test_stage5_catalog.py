"""Stage 5 focused catalogue, import lease and actual profile statistics tests."""
import json,multiprocessing, time
import pytest
from fastapi.testclient import TestClient
from web_stage.catalog_stage import dry_run,load,rollback_batch
from web_stage.library_data import init,new_playlist,add_tracks
from web_stage.imports_web import init as init_imports,claim,release,process,_process_batches
from web_stage.store import connect
from web_stage.staging import create_staging
from web_tests.test_stage4_library import catalog_config,manifest,login,h
from web_tests.provider import Provider


def test_catalog_dryrun_incremental_rollback(catalog_config):
    p=catalog_config.db_path;m=manifest(2,with_cover=True)
    with connect(p) as db:before=[tuple(x) for x in db.execute('SELECT name,sql FROM sqlite_master ORDER BY name')]
    estimate=dry_run(p,m)
    assert estimate['transferable']==2 and estimate['conflicts']==0 and estimate['without_audio']==2 and estimate['missing_cover']==0
    assert estimate['estimated_db_bytes']>0 and estimate['estimated_seconds']>=0
    with connect(p) as db:
        assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==0
        assert [tuple(x) for x in db.execute('SELECT name,sql FROM sqlite_master ORDER BY name')]==before
    first=load(p,m);batch1=first['batch_id'];assert first['added']==2 and batch1
    repeat=load(p,m);assert repeat['added']==0 and repeat['batch_id'] is None
    with connect(p) as db:old=[tuple(r) for r in db.execute('SELECT track_id,recording_id,version_id FROM web_catalog_recordings ORDER BY track_id')]
    add=dry_run(p,manifest(3,with_cover=True),authorized_ids={old[0][0]})
    assert add['transferable']==1 and add['duplicates']==2 and add['without_audio']==2
    second=load(p,manifest(3,with_cover=True));assert second['added']==1
    with pytest.raises(ValueError,match='latest'):rollback_batch(p,batch1,approved=True)
    assert rollback_batch(p,second['batch_id'],approved=True)['removed']>0
    with connect(p) as db:assert [tuple(r) for r in db.execute('SELECT track_id,recording_id,version_id FROM web_catalog_recordings ORDER BY track_id')]==old
    assert rollback_batch(p,second['batch_id'],approved=True)['already_rolled_back']
    assert rollback_batch(p,batch1,approved=True)['removed']>0
    with connect(p) as db:
        assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==0
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'


def test_dryrun_reports_multiple_conflicts(catalog_config):
    p=catalog_config.db_path;load(p,manifest(2));bad=manifest(2)
    bad.recordings[0].title='conflict 1';bad.recordings[1].title='conflict 2'
    result=dry_run(p,bad);assert result['conflicts']==2 and result['conflicts_complete'] and result['transferable']==0
    assert result['conflict_categories']=={'recordings':2}
    bad=manifest(2);bad.memberships[0].version_id='unmapped';result=dry_run(p,bad)
    assert result['conflicts']==1 and result['transferable']==0


def test_rollback_refuses_account_reference(catalog_config):
    p=catalog_config.db_path;b=load(p,manifest(2))['batch_id'];init(p,'staging')
    with connect(p) as db:
        uid=db.execute('INSERT INTO users(telegram_id) VALUES(123)').lastrowid
        tid=db.execute('SELECT track_id FROM web_catalog_recordings LIMIT 1').fetchone()[0]
        db.execute('INSERT INTO likes(user_id,track_id) VALUES(?,?)',(uid,tid))
    with pytest.raises(ValueError,match='dependent'):rollback_batch(p,b,approved=True)
    with connect(p) as db:assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==2 and db.execute('SELECT count(*) FROM likes').fetchone()[0]==1


def _job(path):
    load(path,manifest(2));init(path,'staging');init_imports(path,'staging')
    with connect(path) as db:
        uid=db.execute('INSERT INTO users(telegram_id) VALUES(123)').lastrowid
        pid=new_playlist(db,uid,'Import lease QA')
        ids=[r[0] for r in db.execute('SELECT track_id FROM web_catalog_recordings')];seq=ids*125
        db.execute("INSERT INTO web_import_jobs(id,uid,provider,title,total,track_ids,status,playlist_id,created,synthetic) VALUES('lease-job',?,'yandex','QA',?,?,'running',?,?,0)",(uid,len(seq),json.dumps(seq),pid,time.time()))
    return uid,pid,seq


def test_cross_process_lease_recovery(catalog_config):
    path=catalog_config.db_path;uid,pid,seq=_job(path)
    old=claim(path,uid,'lease-job');assert old and claim(path,uid,'lease-job') is None
    # Simulate one committed batch then process death before next batch. Lease is
    # still held by the dead process, cursor and membership were committed together.
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE');added=add_tracks(db,uid,pid,seq[:100]);assert added==2
        db.execute("UPDATE web_import_jobs SET cursor=100,added=2,duplicates=98,lease_until=? WHERE id='lease-job'",(time.time()-1,))
    ctx=multiprocessing.get_context('spawn')
    workers=[ctx.Process(target=process,args=(path,uid,'lease-job')) for _ in range(2)]
    for w in workers:w.start()
    try:
        for w in workers:w.join(30);assert w.exitcode==0
    finally:
        for w in workers:
            if w.is_alive():w.terminate();w.join()
    _process_batches(path,uid,'lease-job',old)  # stale token cannot touch job
    with connect(path) as db:
        row=db.execute("SELECT * FROM web_import_jobs WHERE id='lease-job'").fetchone()
        assert row['status']=='completed' and row['cursor']==len(seq) and row['added']==2
        assert row['duplicates']==len(seq)-2 and row['lease_token'] is None
        assert db.execute('SELECT count(*) FROM playlist_tracks WHERE playlist_id=?',(pid,)).fetchone()[0]==2


def test_cancel_fences_old_lease(catalog_config):
    path=catalog_config.db_path;uid,pid,seq=_job(path)
    token=claim(path,uid,'lease-job');assert token
    with connect(path) as db:
        db.execute("UPDATE web_import_jobs SET status='cancelled',lease_token=NULL,lease_until=0 WHERE id='lease-job'")
    _process_batches(path,uid,'lease-job',token)
    with connect(path) as db:
        assert db.execute("SELECT cursor FROM web_import_jobs WHERE id='lease-job'").fetchone()[0]==0
        db.execute("UPDATE web_import_jobs SET status='running' WHERE id='lease-job'")
    new=claim(path,uid,'lease-job');assert new and new!=token
    release(path,uid,'lease-job',token)
    assert claim(path,uid,'lease-job') is None
    _process_batches(path,uid,'lease-job',new)
    with connect(path) as db:assert db.execute("SELECT cursor FROM web_import_jobs WHERE id='lease-job'").fetchone()[0]==len(seq)


def test_profile_stats_real_private_state(catalog_config):
    cfg=catalog_config;path=cfg.db_path;load(path,manifest(2));provider=Provider();app=create_staging(cfg)
    endpoint='/api/web/data/profile/stats';prefix='/api/web/data'
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c, TestClient(app,base_url=cfg.origin,follow_redirects=False) as other, provider.mock():
        assert c.get(endpoint).status_code==401
        login(c,provider,cfg,1);login(other,provider,cfg,2);headers=h(c)
        empty=c.get(endpoint).json();assert empty['listening_seconds']==0 and empty['plays']==0 and empty['likes']==0 and empty['top_tracks']==[]
        with connect(path) as db:tid=db.execute('SELECT track_id FROM web_catalog_recordings LIMIT 1').fetchone()[0]
        assert c.put(prefix+'/reactions/'+str(tid),json={'reaction':'like'},headers=headers).status_code==200
        assert c.post(prefix+'/playlists',json={'title':'A playlist'},headers=headers).status_code==200
        event={'event_id':'profile-start','play_id':'profile-play','track_id':tid,'event':'playing','position':0.0,'context':'search'}
        assert c.post(prefix+'/history',json=event,headers=headers).status_code==200
        assert c.post(prefix+'/history',json={**event,'event_id':'profile-progress','event':'progress','position':1.0},headers=headers).status_code==200
        stats=c.get(endpoint).json();assert stats['listening_seconds']>0 and stats['plays']==1 and stats['listened_tracks']==1 and stats['likes']==1 and stats['playlists']==1
        assert stats['top_tracks'][0]['id']==tid and stats['top_artists'][0]['name']=='Scale Artist'
        assert other.get(endpoint).json()==empty


def test_approved_import_partial_retry(catalog_config):
    from web_stage.approved_import import ApprovedPlaylistSource
    cfg=catalog_config;path=cfg.db_path
    m=manifest(1);m.recordings[0].source_id='12345';load(path,m)
    url='https://music.yandex.ru/users/demo/playlists/1'
    approved=[dict(provider='yandex',url=url,title='Reviewed QA',provenance='isolated offline fixture',tracks=[dict(source_id='12345',title='Scale Track 000000',artist='Scale Artist',duration=24),dict(source_id='12346',title='Scale Track 000001',artist='Scale Artist',duration=24)])]
    source=ApprovedPlaylistSource(path,approved)
    provider=Provider();app=create_staging(cfg,import_adapter=source);api='/api/web/data/imports'
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c,provider.mock():
        login(c,provider,cfg,1);headers=h(c)
        preview=c.post(api+'/preview',json={'provider':'yandex','url':url},headers=headers).json();assert preview['total']==2
        payload={'preview_id':preview['id'],'title':'Retry QA'}
        assert c.post(api,json=payload,headers=headers).status_code==200
        first=c.get(api+'/'+preview['id']).json();assert first['status']=='completed' and first['added']==1 and first['not_found']==1
        assert c.post(api,json={**payload,'title':'different'},headers=headers).status_code==409
        assert c.post(api+'/'+preview['id']+'/retry',headers=headers).status_code==409
        bigger=manifest(2);bigger.recordings[0].source_id='12345';bigger.recordings[1].source_id='12346';load(path,bigger)
        assert c.post(api+'/'+preview['id']+'/retry',headers=headers).status_code==200
        final=c.get(api+'/'+preview['id']).json();assert final['playlist_id']==first['playlist_id'] and final['added']==1 and final['duplicates']==1 and final['not_found']==0
        assert c.get('/api/web/data/playlists/'+str(first['playlist_id'])).json()['count']==2
