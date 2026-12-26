from web_tests.test_web import context, login, headers
import pytest
from web_stage.store import prepare

@pytest.fixture(scope="module")
def path():
    return prepare("musicunit")

PREFIX="/api/web/music"
def test_search_prepare_stream(context):
    c,_=context
    assert c.get(PREFIX+"/search?q=Studio").status_code==401
    login(context,1)
    catalog=c.get(PREFIX+"/search?q=").json()
    assert {101,102,103,104,105} <= {t["id"] for t in catalog["tracks"]}
    results=c.get(PREFIX+"/search?q=Studio").json()
    assert {101,102,103,104,105} <= {t["id"] for t in results["tracks"]},results
    assert results["artists"] and results["albums"]
    r=c.get(PREFIX+"/prepare/101")
    assert r.status_code==200,r.text
    data=r.json(); assert data["track"]["duration"]==24
    u=data["url"]
    resp=c.get(u,headers={"Range":"bytes=0-43"})
    assert resp.status_code==206 and resp.content[:4]==b"RIFF"
    assert len(resp.content)==44 and resp.headers["content-range"].startswith("bytes 0-43/")
    assert c.head(u).status_code==200 and int(c.head(u).headers["content-length"])>44
    assert c.get(u,headers={"Range":"bytes=999999999-"}).status_code==416
    assert c.get(PREFIX+"/prepare/999999").status_code==404
    assert c.get(PREFIX+"/lyrics/101").json()["lines"]
    assert c.get(PREFIX+"/lyrics/102").json()["lines"]==[]

def test_categories_and_reaction(context):
    c,_=context;login(context,2)
    result=c.get(PREFIX+"/search?q=Studio").json()
    a=result["artists"][0]; r=c.get(PREFIX+"/artist/"+a["id"])
    assert r.status_code==200,r.text
    album=result["albums"][0]
    r=c.get(PREFIX+"/album/"+album["id"])
    assert r.status_code==200,r.text
    assert r.json()["tracks"],r.text
    playlists=c.get("/api/web/library").json()["playlists"]
    assert playlists
    r=c.get(PREFIX+"/playlist/"+str(playlists[0]["id"]))
    assert r.status_code==200,r.text
    u=PREFIX+"/reaction/101"
    assert c.put(u,json={"liked":True},headers={"origin":headers(c)["origin"]}).status_code==403
    assert c.put(u,json={"liked":True},headers=headers(c)).json()=={"liked":True}
    assert c.get(PREFIX+"/prepare/101").json()["track"]["liked"]
    assert c.put(u,json={"liked":False},headers=headers(c)).json()=={"liked":False}
    assert not c.get(PREFIX+"/prepare/101").json()["track"]["liked"]
