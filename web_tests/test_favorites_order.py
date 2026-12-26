"""Regression for the actual favorites library route and owner import order."""
from fastapi import FastAPI,HTTPException
from fastapi.testclient import TestClient
from web_stage.library_data import install
from web_stage.store import connect
from web_tests.test_owner_likes_import import scope,sample,apply


def client(path,uid,playable=()):
    app=FastAPI();app.state.catalog_playable_ids=lambda:set(playable)
    def identity(req,db):return {'id':uid},None
    def check(v,code=403):
        if not v:raise HTTPException(code)
    install(app,path,identity,check,mode='staging')
    return TestClient(app)


def ids(c,offset=0,limit=50,sort='recent',q=''):
    r=c.get('/api/web/data/library',params={'category':'likes','sort':sort,'offset':offset,'limit':limit,'q':q});assert r.status_code==200,r.text
    return [t['id'] for t in r.json()['items']],r.json()['total']


def test_source_order_recent_and_newer_actions(scope):
    cfg,uid,old=scope;_,mapping=apply(cfg,sample(),False);path=cfg.db_path
    imported=[x['track_id'] for x in mapping];source=[imported[1],imported[2],imported[0]]
    # Deliberately non-monotonic ids, shared source timestamp, and pre-existing like.
    with connect(path) as db:
        db.execute("UPDATE likes SET created_at='2020-01-01 00:00:00' WHERE user_id=? AND track_id=?",(uid,old))
        for rank,tid in enumerate(source):
            db.execute("UPDATE tracks SET created_at='2021-01-01 00:00:00' WHERE id=?",(tid,))
            db.execute("UPDATE likes SET created_at='2021-01-01 00:00:00',position=? WHERE user_id=? AND track_id=?",(rank+1,uid,tid))
        extra=db.execute("INSERT INTO tracks(title,artist,status) VALUES('Newly liked','Other','approved')").lastrowid
        # Simulate the prior bug's post-import appended like already persisted.
        db.execute("INSERT INTO likes(user_id,track_id,created_at,position) VALUES(?,?,'2022-01-01 00:00:00',10)",(uid,extra))
        before=[tuple(r) for r in db.execute('SELECT rowid,track_id,created_at,position FROM likes WHERE user_id=? ORDER BY rowid',(uid,))]
    with client(path,uid,imported[:2]) as c:
        expected=[extra,*source,old]
        assert ids(c)==(expected,5)
        assert ids(c,0,2)[0]+ids(c,2,2)[0]+ids(c,4,2)[0]==expected
        assert ids(c,q='Synthetic')==(source,3)
        assert ids(c,sort='title')[0]==[old,extra,*imported]
        with connect(path) as db:assert [tuple(r) for r in db.execute('SELECT rowid,track_id,created_at,position FROM likes WHERE user_id=? ORDER BY rowid',(uid,))]==before
        # Existing low-ID card re-liked now must go to the head, not by catalog ID.
        route=f'/api/web/data/reactions/{old}'
        assert c.put(route,json={'reaction':'neutral'}).status_code==200
        assert c.put(route,json={'reaction':'like'}).status_code==200
        assert ids(c)[0]==[old,extra,*source]
        # Re-like one imported card: remove only user's chosen item then place at head.
        route=f'/api/web/data/reactions/{source[1]}'
        assert c.put(route,json={'reaction':'neutral'}).status_code==200
        assert ids(c)[0]==[old,extra,source[0],source[2]]
        assert c.put(route,json={'reaction':'like'}).status_code==200
        assert ids(c)[0]==[source[1],old,extra,source[0],source[2]]
        with connect(path) as db:when=db.execute('SELECT created_at,position FROM likes WHERE user_id=? AND track_id=?',(uid,source[1])).fetchone()
        assert c.put(route,json={'reaction':'like'}).status_code==200
        with connect(path) as db:assert tuple(db.execute('SELECT created_at,position FROM likes WHERE user_id=? AND track_id=?',(uid,source[1])).fetchone())==tuple(when)


def test_normal_recency_not_catalog_id(scope):
    cfg,uid,old=scope;path=cfg.db_path
    with connect(path) as db:
        a=db.execute("INSERT INTO tracks(title,artist,status) VALUES('New card','Artist','approved')").lastrowid
        b=db.execute("INSERT INTO tracks(title,artist,status) VALUES('Newest card','Artist','approved')").lastrowid
        db.execute("UPDATE likes SET created_at='2022-12-01 00:00:00' WHERE user_id=? AND track_id=?",(uid,old))
        db.execute("INSERT INTO likes(user_id,track_id,created_at,position) VALUES(?,?,'2021-01-01 00:00:00',1)",(uid,a))
        db.execute("INSERT INTO likes(user_id,track_id,created_at,position) VALUES(?,?,'2021-01-01 00:00:00',2)",(uid,b))
    with client(path,uid) as c:assert ids(c)==([old,b,a],3)


def test_owner_cover_link_only_authorized_map(scope):
    cfg,uid,old=scope;_,mapping=apply(cfg,sample(),False);path=cfg.db_path
    a,b,cid=[x['track_id'] for x in mapping]
    # One mapped audio asset authorized, one not authorized, one unavailable.
    with client(path,uid,[a,cid,old]) as c:
        rows={t['id']:t for t in c.get('/api/web/data/library?category=likes&sort=recent').json()['items']}
        assert rows[a]['cover']==f'/api/web/music/owner-cover/{a}'
        assert rows[b]['cover'] is None and rows[cid]['cover'] is None and rows[old]['cover'] is None
