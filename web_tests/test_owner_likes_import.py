"""Synthetic owner-only import proof; no production DB/files/credentials."""
import hashlib,json
import pytest
from web_stage import database,artist_catalog_store
from web_stage.staging import StagingConfig,initialize_stage
from web_stage.store import connect
from web_stage.owner_likes_import import Manifest,import_owner_likes,rollback_owner_likes,write_mapping

@pytest.fixture
def scope(tmp_path):
    p=tmp_path/'freedom-web-stage4-ownerlikes';p.mkdir(mode=0o700)
    before=(database.DB_PATH,database.CATALOG_DB_PATH,artist_catalog_store.CATALOG_DB_PATH)
    config=StagingConfig('https://freedommusic.test','12345','local-test-credential-only-987',frozenset({123456}),p,p/'staging.sqlite3',frozenset({123456}))
    initialize_stage(config)
    with connect(config.db_path) as db:
        uid=db.execute('INSERT INTO users(telegram_id) VALUES(123456)').lastrowid
        db.execute('INSERT INTO web_access(uid) VALUES(?)',(uid,));db.execute('INSERT INTO beta_admission(telegram_id,requested_at,admitted_at) VALUES(123456,1,1)')
        tid=db.execute("INSERT INTO tracks(title,artist,status) VALUES('Existing','Test','approved')").lastrowid
        db.execute('INSERT INTO likes(user_id,track_id) VALUES(?,?)',(uid,tid))
    try:yield config,uid,tid
    finally:database.DB_PATH,database.CATALOG_DB_PATH,artist_catalog_store.CATALOG_DB_PATH=before

def sample():return Manifest.model_validate({'schema_version':1,'items':[{'source_id':'owner-like:'+hashlib.sha256(str(i).encode()).hexdigest(),'title':f'Synthetic {i}','artist':'Test','duration_ms':24000 if i<2 else None,'audio_available':i<2} for i in range(3)]})

def apply(config,manifest,dry=True):return import_owner_likes(config,manifest,dry_run=dry,expected_count=3,expected_audio=2)

def test_dry_run_atomic_mapping_and_rollback(scope):
    cfg,uid,old=scope;m=sample()
    r,fake=apply(cfg,m);assert r['added']==3 and r['unavailable']==1
    with connect(cfg.db_path) as db:
        assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==1
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_owner_pilot'").fetchone()
    r,ids=apply(cfg,m,False);assert r['added']==3 and len(ids)==3
    assert ids[-1]['audio_available'] is False
    again,mapping=apply(cfg,m,False);assert again['added']==0 and ids==mapping
    with connect(cfg.db_path) as db:
        assert tuple(db.execute('SELECT owner_telegram_id,owner_uid FROM web_owner_pilot').fetchone())==(123456,uid)
        assert db.execute("SELECT count(*) FROM tracks WHERE import_source='web_local' AND uploaded_by=? AND file_path IS NULL AND source_url IS NULL",(uid,)).fetchone()[0]==3
        assert db.execute('SELECT count(*) FROM likes WHERE user_id=?',(uid,)).fetchone()[0]==4
    output=cfg.data_dir/'owner-like-map.json';write_mapping(cfg,output,ids);write_mapping(cfg,output,ids)
    assert json.loads(output.read_text())['items']==ids
    assert rollback_owner_likes(cfg,batch_id=r['batch_id'])['removed']==3
    with connect(cfg.db_path) as db:assert db.execute('SELECT count(*) FROM tracks').fetchone()[0]==4
    assert rollback_owner_likes(cfg,batch_id=r['batch_id'],dry_run=False)['removed']==3
    with connect(cfg.db_path) as db:
        assert [x[0] for x in db.execute('SELECT track_id FROM likes')]==[old]
        assert [x[0] for x in db.execute('SELECT id FROM tracks')]==[old]

def test_preserve_unlike_and_refuse_changed_manifest(scope):
    cfg,uid,old=scope;m=sample();r,ids=apply(cfg,m,False)
    with connect(cfg.db_path) as db:db.execute('DELETE FROM likes WHERE user_id=? AND track_id=?',(uid,ids[0]['track_id']))
    again,_=apply(cfg,m,False);assert again['currently_liked']==2 and again['added']==0
    m.items[0].title='Different';
    with pytest.raises(ValueError,match='different owner'):apply(cfg,m,False)
    with connect(cfg.db_path) as db:assert db.execute('SELECT count(*) FROM likes').fetchone()[0]==3

def test_refuses_new_history_dependency(scope):
    cfg,uid,_=scope;r,ids=apply(cfg,sample(),False)
    with connect(cfg.db_path) as db:db.execute('INSERT INTO track_listen_history(user_id,track_id,last_listened_at) VALUES(?,?,1)',(uid,ids[0]['track_id']))
    with pytest.raises(ValueError,match='dependency'):rollback_owner_likes(cfg,batch_id=r['batch_id'],dry_run=False)
    with connect(cfg.db_path) as db:assert db.execute('SELECT count(*) FROM web_owner_likes_map').fetchone()[0]==3

def test_manifest_rejects_raw_fields_and_duplicates(scope):
    cfg,_,_=scope;m=sample();raw=m.model_dump();raw['items'][0]['file_path']='/private'
    with pytest.raises(ValueError):Manifest.model_validate(raw)
    m.items[1].source_id=m.items[0].source_id
    with pytest.raises(ValueError,match='duplicate'):apply(cfg,m,False)
