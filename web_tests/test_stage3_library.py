import pytest,time
from web_tests.test_web import context, login, headers
from web_stage.store import prepare,connect
P="/api/web/data"
@pytest.fixture(scope="module")
def path():
    return prepare("libraryunit")
def test_playlist_reaction_history(context):
    c,_=context
    assert c.get(P+"/library").status_code==401
    login(context,1)
    h=headers(c)
    assert c.post(P+"/playlists",json={"title":"Test"},headers={"origin":h["origin"]}).status_code==403
    r=c.post(P+"/playlists",json={"title":"Stage 3 QA","description":"check"},headers=h)
    assert r.status_code==200,r.text
    p=r.json();pid=p["id"]
    r=c.post(P+f"/playlists/{pid}/tracks",json={"track_ids":[101,102,101],"version":p["version"]},headers=h)
    assert r.status_code==200,r.text
    p=r.json();assert [t["id"] for t in p["tracks"]]==[101,102]
    assert c.patch(P+f"/playlists/{pid}",json={"title":"stale","version":0},headers=h).status_code==409
    r=c.put(P+f"/playlists/{pid}/order",json={"track_ids":[102,101],"version":p["version"]},headers=h)
    assert r.status_code==200,r.text
    p=r.json();assert [t["id"] for t in p["tracks"]]==[102,101]
    assert c.put(P+"/reactions/101",json={"reaction":"like"},headers=h).json()=={"reaction":"like","liked":True}
    assert c.put(P+"/reactions/101",json={"reaction":"like"},headers=h).json()["liked"]
    assert c.put(P+"/reactions/101",json={"reaction":"dislike"},headers=h).json()=={"reaction":"dislike","liked":False}
    assert c.get(P+"/library?category=dislikes").json()["total"]>=1
    assert c.get(P+f"/playlists/{pid}").json()["count"]==2
    play={"event_id":"test-playing-"+str(pid),"play_id":"test-play-"+str(pid),"track_id":101,"position":0.0,"event":"playing","context":"playlist"}
    r=c.post(P+"/history",json={**play,"event":"progress"},headers=h)
    assert r.status_code==409,r.text
    r=c.post(P+"/history",json=play,headers=h)
    assert r.status_code==200,r.text
    assert c.post(P+"/history",json=play,headers=h).json()["duplicate"]
    assert c.post(P+"/history",json={**play,"event_id":"test-end-"+str(pid),"event":"ended","position":24.0},headers=h).status_code==200
    assert any(p["play_id"]==play["play_id"] and p["completed"] for p in c.get(P+"/history").json()["items"])
    assert c.post(P+"/playlists/"+str(pid)+"/copy",json={"title":"Copy"},headers=h).status_code==200
    c.post("/api/web/auth/logout",headers=h)
    login(context,2)
    assert c.get(P+f"/playlists/{pid}").status_code==404
    assert c.delete(P+f"/playlists/{pid}?version={p['version']}",headers=headers(c)).status_code==404
    assert not any(a["play_id"]==play["play_id"] for a in c.get(P+"/history").json()["items"])
    c.post("/api/web/auth/logout",headers=headers(c))
    login(context,1)
    assert c.delete(P+f"/history/{play['play_id']}",headers=headers(c)).status_code==200
    assert c.delete(P+f"/playlists/{pid}?version={p['version']}",headers=headers(c)).status_code==200
def test_import_preview(context):
    c,_=context;login(context,2);h=headers(c)
    r=c.post(P+"/imports/preview",json={"provider":"yandex","url":"https://music.yandex.ru/users/demo/playlists/1?fixture_count=1000"},headers=h)
    assert r.status_code==200,r.text
    x=r.json(); assert x["synthetic"] and x["total"]==1000
    r=c.post(P+"/imports",json={"preview_id":x["id"],"title":"Import QA"},headers=h)
    assert r.status_code==200,r.text
    r=c.get(P+"/imports/"+x["id"]);assert r.status_code==200,r.text
    y=r.json();assert y["status"]=="completed" and y["added"]==5 and y["duplicates"]==995
    assert c.get(P+"/playlists/"+str(y["playlist_id"])).json()["count"]==5
@pytest.mark.parametrize('count',[1000,10000,100000])
def test_pagination_scale(context,path,count):
    c,_=context;login(context,1)
    with connect(path) as db:
        db.executemany("INSERT OR IGNORE INTO tracks(id,title,artist,status) VALUES(?,?,?,'approved')",((100000+i,f"Scale {i:05d}","Stage 3 QA") for i in range(count)))
    try:
        for i in (0,count//2,count-50):
            r=c.get(P+f"/library?category=tracks&q=Scale&offset={i}&limit=50")
            assert r.status_code==200,r.text
            x=r.json();assert x["total"]==count and len(x["items"])==50
    finally:
        with connect(path) as db:db.execute("DELETE FROM tracks WHERE id>=100000 AND id<200000 AND artist='Stage 3 QA'")

def test_private_local_data(context,path):
    c,_=context
    with connect(path) as db:
        rid=db.execute("INSERT INTO web_local_audio(uid,sha256,filename,ext,mime,bytes,title,artist,album,duration,artists) VALUES(1,lower(hex(randomblob(32))),'qa.wav','wav','audio/wav',44,'Private QA','Private Artist','Private Album',3,'[]')").lastrowid
    tid=1000000000+rid
    pid=None
    try:
        login(context,1);h=headers(c)
        r=c.get(P+"/library?category=tracks&q=Private QA")
        assert r.status_code==200,r.text
        assert any(t["id"]==tid and t["album"]=="Private Album" for t in r.json()["items"])
        p=c.post(P+"/playlists",json={"title":"Private playlist QA"},headers=h).json();pid=p["id"]
        r=c.post(P+f"/playlists/{pid}/tracks",json={"track_ids":[tid,101],"version":p["version"]},headers=h)
        assert r.status_code==200,r.text
        p=r.json();assert [t["id"] for t in p["tracks"]]==[tid,101]
        assert c.put(P+"/reactions/"+str(tid),json={"reaction":"like"},headers=h).json()["liked"]
        e={"event_id":"private-"+str(tid),"play_id":"private-"+str(tid),"track_id":tid,"event":"playing","position":0.0,"context":"local"}
        assert c.post(P+"/history",json=e,headers=h).status_code==200
        assert any(t["track_id"]==tid for t in c.get(P+"/history").json()["items"])
        c.post("/api/web/auth/logout",headers=h)
        login(context,2);h=headers(c)
        assert c.get(P+"/library?category=tracks&q=Private QA").json()["total"]==0
        assert c.put(P+"/reactions/"+str(tid),json={"reaction":"like"},headers=h).status_code==404
        assert c.post(P+"/history",json=e,headers=h).status_code==404
        q=c.post(P+"/playlists",json={"title":"Cross-account attempt"},headers=h).json()
        assert c.post(P+f"/playlists/{q['id']}/tracks",json={"track_ids":[tid],"version":q["version"]},headers=h).status_code==404
        c.delete(P+f"/playlists/{q['id']}?version={q['version']}",headers=h)
    finally:
        with connect(path) as db:
            if pid is not None:
                db.execute("DELETE FROM web_local_playlist_tracks WHERE pid=?",(pid,))
                db.execute("DELETE FROM playlist_tracks WHERE playlist_id=?",(pid,))
                db.execute("DELETE FROM user_playlists WHERE id=?",(pid,))
                db.execute("DELETE FROM web_playlist_meta WHERE pid=?",(pid,))
            db.execute("DELETE FROM web_local_likes WHERE tid=?",(tid,))
            db.execute("DELETE FROM web_plays WHERE tid=?",(tid,))
            db.execute("DELETE FROM web_local_audio WHERE id=?",(rid,))

def test_saved_entities(context):
    c,_=context;login(context,1);h=headers(c)
    artists=c.get(P+"/library?category=artists").json()["items"]
    artist=next(a for a in artists if a["id"]=="Studio 01")
    assert c.put(P+"/artists/Studio%2001/follow",json={"active":True},headers=h).json()["active"]
    assert any(a["id"]==artist["id"] for a in c.get(P+"/library?category=artists&saved_only=true").json()["items"])
    albums=c.get(P+"/library?category=albums").json()
    assert albums["items"]
    a=albums["items"][0]
    assert c.put(P+"/albums/"+a["id"]+"/save",json={"active":True},headers=h).json()["active"]
    assert any(x["id"]==a["id"] for x in c.get(P+"/library?category=albums&saved_only=true").json()["items"])

def test_import_real_urls_fail_closed(context):
    c,_=context;login(context,1);h=headers(c)
    assert c.post(P+"/imports/preview",json={"provider":"yandex","url":"https://music.yandex.ru/users/real-account/playlists/42"},headers=h).status_code==503
    assert c.post(P+"/imports/preview",json={"provider":"vk","url":"https://vk.com/music/playlist/123_456"},headers=h).status_code==503
    r=c.post(P+"/imports/preview",json={"provider":"vk","url":"https://vk.com/music/playlist/0_1?fixture_count=3"},headers=h)
    assert r.status_code==200,r.text
    assert r.json()["synthetic"] and r.json()["total"]==3

def test_cancel_worker(context,path):
    import threading,time,json,uuid
    from web_stage.imports_web import process
    from web_stage.library_data import new_playlist
    c,_=context;login(context,1);h=headers(c)
    job=uuid.uuid4().hex;total=10000
    with connect(path) as db:
        pid=new_playlist(db,1,"Cancel QA")
        db.execute("INSERT INTO web_import_jobs(id,uid,provider,title,total,track_ids,status,playlist_id,created) VALUES(?,?,?,?,?,?,?,?,?)",(job,1,"yandex","Cancel QA",total,json.dumps([101,102]*5000),"running",pid,time.time()))
    worker=threading.Thread(target=process,args=(path,1,job));worker.start()
    try:
        until=time.monotonic()+5
        while time.monotonic()<until:
            r=c.get(P+"/imports/"+job).json()
            if r["processed"]>0:break
            time.sleep(.025)
        assert r["processed"]>0
        r=c.post(P+"/imports/"+job+"/cancel",headers=h)
        assert r.status_code==200,r.text
        worker.join(5)
        y=c.get(P+"/imports/"+job).json()
        assert not worker.is_alive() and y["status"]=="cancelled" and 0<y["processed"]<total
        assert y["added"]+y["duplicates"]+y["not_found"]+y["errors"]==y["processed"]
    finally:
        worker.join(5)
        with connect(path) as db:
            db.execute("DELETE FROM web_import_jobs WHERE id=?",(job,))
            db.execute("DELETE FROM playlist_tracks WHERE playlist_id=?",(pid,))
            db.execute("DELETE FROM user_playlists WHERE id=?",(pid,))
            db.execute("DELETE FROM web_playlist_meta WHERE pid=?",(pid,))

def test_legacy_import_boundary(path):
    import asyncio
    from fastapi import HTTPException
    from web_stage.imports_web import LegacyImportAdapter
    calls=[]
    class Service:
        async def preview(self,*a):calls.append(("preview",a));return {"id":"fixture"}
        async def start(self,*a,**k):calls.append(("start",a));return {"started":True}
        async def statuses(self,*a):calls.append(("status",a));return [{"id":"fixture"}]
    async def cancel(*a):calls.append(("cancel",a));return True
    async def scenario():
        url="https://music.yandex.ru/users/demo/playlists/1"
        a=LegacyImportAdapter(path,service=Service(),canceller=cancel)
        with pytest.raises(HTTPException) as e:await a.preview(1,"yandex",url)
        assert e.value.status_code==503 and not calls
        a=LegacyImportAdapter(path,authorized=True,service=Service(),canceller=cancel)
        assert (await a.preview(1,"yandex",url))["id"]=="fixture"
        await a.start(1,"fixture",None,"Fixture")
        await a.status(1,"fixture")
        await a.cancel(1,"fixture")
        assert [x[0] for x in calls]==["preview","start","status","cancel","status"]
        assert all(x[1][0]==1 for x in calls)
    asyncio.run(scenario())
