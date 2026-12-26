"""Stage4 staging source, proxy and reviewed import tests; no production DB."""
import hashlib
import io
import json
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from web_stage import STAGE,database,artist_catalog_store
from web_stage.staging import StagingConfig,initialize_stage,create_staging
from web_stage.store import connect
from web_stage.media_proxy import Authorization,MediaProxy,SourceResponse,public_address
from web_stage.provision_cc0 import provision,FORMATS
from web_stage.staging_music import StagingMusic
from web_stage.catalog_stage import CatalogManifest,load
from web_stage.approved_import import ApprovedPlaylistSource
from web_tests.provider import Provider

M="/api/web/music"
A="/api/web/auth"
I="/api/web/data/imports"

@pytest.fixture
def config(tmp_path):
    p=tmp_path/"freedom-web-stage4-media";p.mkdir(mode=0o700)
    before=(database.DB_PATH,database.CATALOG_DB_PATH,artist_catalog_store.CATALOG_DB_PATH)
    cfg=StagingConfig("https://freedommusic.test","12345","local-test-credential-only-987",frozenset({890000000001,890000000002}),p,p/"staging.sqlite3")
    initialize_stage(cfg)
    try:yield cfg
    finally:database.DB_PATH,database.CATALOG_DB_PATH,artist_catalog_store.CATALOG_DB_PATH=before

def login(c,p,cfg,uid=1):
    loc=c.get(A+"/login").headers["location"]
    r=c.get(p.callback(loc,uid,client=cfg.telegram))
    assert r.status_code==303,r.text
    return c.get(A+"/me").json()

def h(c):
    return {"Origin":str(c.base_url).rstrip("/"),"x-csrf":c.get(A+"/me").json()["csrf"]}

def test_verified_cc0_staging_source(config):
    name,digest,size,_=FORMATS["ogg"]
    source=STAGE/name
    if not source.exists():pytest.skip("explicit verified CC0 sample not available")
    r=provision(config,source,"ogg")
    assert provision(config,source,"ogg")["track_id"]==r["track_id"]
    tid=r["track_id"];p=Provider()
    app=create_staging(config,media_manifest=Path(r["media_manifest"]))
    with TestClient(app,base_url=config.origin,follow_redirects=False) as c,p.mock():
        assert c.get(M+f"/stream/{tid}",headers={"Range":"bytes=0-4095"}).status_code==401
        assert c.get(M+"/credits").status_code==401
        login(c,p,config)
        mode=c.get(M+"/mode").json()
        assert mode["mode"]=="staging" and mode["authorized_assets"]==1 and not mode["external_enabled"]
        result=c.get(M+"/search?q=Prelude&category=tracks").json()["tracks"]
        assert len(result)==1 and result[0]["id"]==tid and result[0]["playable"]
        assert result[0]["version_label"]=="2024 CC0 recording"
        assert "CC0" in result[0]["rights_reference"]
        credits=c.get(M+"/credits").json()["items"]
        assert len(credits)==1 and credits[0]["id"]==tid and "CC0" in credits[0]["rights_reference"]
        assert {link["kind"] for link in credits[0]["links"]}=={"source","license"}
        assert set(credits[0])=={"id","title","artist","rights_reference","links"}
        prep=c.get(M+f"/prepare/{tid}").json()
        assert prep["track"]["duration"]>154 and prep["track"]["mode"]=="staging"
        part=c.get(prep["url"],headers={"Range":"bytes=0-4095"})
        assert part.status_code==206 and part.content[:4]==b"OggS" and len(part.content)==4096
        assert c.head(prep["url"]).status_code==200
        assert c.get(M+f"/stream/{tid}",headers={"Range":"bytes=999999999-"}).status_code==416
        assert c.get(M+f"/lyrics/{tid}").json()["lines"]==[]
        wave=c.get(M+"/wave").json()
        assert wave["source"]=="wave_v1" and wave["tracks"][0]["id"]==tid
        with connect(config.db_path) as db:
            db.execute("INSERT INTO web_dislikes(uid,tid,created) VALUES(?,?,1)",(c.get(A+"/me").json()["id"],tid))
        assert c.get(M+"/wave").json()["tracks"]==[]
        assert c.get(M+"/prepare/101").status_code==404
        # Mutability protection: change only the staged copy, never original.
        # Warm public metadata must not cache permission or file availability.
        dst=Path(r["asset"])
        with dst.open("ab") as f:f.write(b"x")
        hits=app.state.public_music_pages.hits
        changed=c.get(M+"/search?q=Prelude&category=tracks").json()["tracks"]
        assert app.state.public_music_pages.hits>hits and len(changed)==1 and not changed[0]["playable"]
        assert changed[0]["rights_reference"] is None
        assert c.get(M+"/credits").json()["items"]==[]
        assert c.get(M+f"/prepare/{tid}").status_code==503
        assert c.get(M+f"/stream/{tid}").status_code==503
        assert app.state.catalog_playable_ids()==set()
    assert hashlib.sha256(source.read_bytes()).hexdigest()==digest

def test_reviewed_playlist_exact_metadata(config):
    path=config.db_path
    m=CatalogManifest.model_validate(dict(schema_version=1,synthetic=True,artists=[dict(id="test-art",name="Approved Artist")],
        albums=[],recordings=[dict(recording_id="test-record",version_id="original",source_id="123456789",title="Approved Song",artist_id="test-art",duration_ms=24000)],memberships=[]))
    load(path,m)
    url="https://music.yandex.ru/users/demo/playlists/1"
    src=ApprovedPlaylistSource(path,[dict(provider="yandex",url=url,title="Reviewed test metadata",provenance="Offline explicitly synthetic test only",
        tracks=[dict(source_id="123456789",title="Approved Song",artist="Approved Artist",duration=24),
                dict(source_id="123456789",title="Wrong version",artist="Approved Artist",duration=24),
                dict(source_id="987654321",title="Unavailable",artist="Nobody",duration=22)])])
    p=Provider();app=create_staging(config,import_adapter=src)
    with TestClient(app,base_url=config.origin,follow_redirects=False) as c,p.mock():
        login(c,p,config)
        assert c.post(I+"/preview",json={"provider":"yandex","url":"https://music.yandex.ru/users/demo/playlists/2"},headers=h(c)).status_code==503
        body={"provider":"yandex","url":url}
        r=c.post(I+"/preview",json=body,headers=h(c));assert r.status_code==200,r.text
        preview=r.json();assert preview["synthetic"] is False
        assert [x["status"] for x in preview["preview_tracks"]]==["matched","review","unavailable"]
        again=c.post(I+"/preview",json=body,headers=h(c)).json()
        assert again["id"]==preview["id"]
        start={"preview_id":preview["id"],"title":"Staging reviewed metadata"}
        r=c.post(I,json=start,headers=h(c));assert r.status_code==200,r.text
        final=c.get(I+"/"+preview["id"]).json()
        assert final["status"]=="completed" and final["added"]==1 and final["not_found"]==2
        prior=c.post(I,json=start,headers=h(c)).json()
        assert prior["playlist_id"]==final["playlist_id"]
        with connect(path) as db:
            assert db.execute("SELECT COUNT(*) FROM user_playlists").fetchone()[0]==1
        login(c,p,config,2)
        assert c.get(I+"/"+preview["id"]).status_code==404

def test_proxy_owner_range_and_hls_rewrite():
    manifest="https://media.example.test/song/master.m3u8"
    audio="https://media.example.test/song/audio.ogg"
    segment="https://media.example.test/song/a.m4s"
    init="https://media.example.test/song/init.mp4"
    called=[]
    def fetch(url,method,byte_range):
        called.append((url,method,byte_range))
        if url==manifest:
            body=b'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4,\na.m4s\n#EXT-X-ENDLIST\n'
            return SourceResponse(200,{"content-type":"application/vnd.apple.mpegurl"},[body],lambda:None)
        if url==audio:
            return SourceResponse(206 if byte_range else 200,{"content-type":"application/ogg","content-length":"4",**({"content-range":"bytes 0-3/8"} if byte_range else {})},[b"OggS"],lambda:None)
        return SourceResponse(200,{"content-type":"video/mp4","content-length":"4"},[b"test"],lambda:None)
    proxy=MediaProxy([Authorization(1,frozenset({manifest,audio,segment,init}),"explicit offline test rights",direct=True)],fetch=fetch)
    app=FastAPI()
    @app.api_route(M+"/external/media/{token}",methods=["GET","HEAD"])
    def media(req:Request,token:str):
        return proxy.deliver(int(req.headers["test-owner"]),token,req.method,req.headers.get("range"))
    with TestClient(app) as c:
        u=proxy.issue(1,1,"g",audio)
        assert proxy.issue(1,1,"g",audio,allow_direct=True)==audio
        assert c.get(u,headers={"test-owner":"2"}).status_code==404
        assert c.head(u,headers={"test-owner":"1"}).status_code==200
        r=c.get(u,headers={"test-owner":"1","Range":"bytes=0-3"})
        assert r.status_code==206 and r.content==b"OggS"
        assert c.get(u,headers={"test-owner":"1","Range":"bytes=0-3,5-9"}).status_code==416
        assert c.get(u,headers={"test-owner":"1","Range":"bytes=4-7"}).status_code==502
        hls=proxy.issue(1,1,"g",manifest);r=c.get(hls,headers={"test-owner":"1"})
        assert r.status_code==200 and "https://" not in r.text and "a.m4s" not in r.text
        seg=[line for line in r.text.splitlines() if line.startswith("/api/")][0]
        assert c.get(seg,headers={"test-owner":"1"}).content==b"test"
        assert c.get(seg,headers={"test-owner":"2"}).status_code==404
        proxy.revoke(1,1,"g")
        assert c.get(seg,headers={"test-owner":"1"}).status_code==404
    with patch("web_stage.media_proxy.socket.getaddrinfo",return_value=[(0,0,0,"",("127.0.0.1",443))]):
        with pytest.raises(ValueError):public_address("media.example.test")
    with pytest.raises(ValueError):Authorization(1,frozenset({"https://127.0.0.1/a"}),"test")

def test_hls_rejects_unapproved_and_encrypted_urls():
    manifest="https://media.example.test/song/master.m3u8"
    proxy=MediaProxy([Authorization(1,frozenset({manifest}),"offline test rights")],fetch=lambda *a:None)
    token=proxy.issue(1,1,"g",manifest).rsplit("/",1)[1]
    grant=proxy.get(1,token)
    from fastapi import HTTPException
    with pytest.raises(HTTPException):proxy.rewrite_hls(b"#EXTM3U\nhttps://other.example.test/a.mp3\n",grant)
    with pytest.raises(HTTPException):proxy.rewrite_hls(b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n',grant)

def test_staging_external_coordinator_and_proxy_generation(config):
    """Actual original resolver with explicitly mocked upstream; no external sockets."""
    import asyncio,os,socket
    from unittest.mock import AsyncMock
    from backend import external_playback as pb,downloader
    from web_stage.external_adapter import ExternalIntegration
    path=config.db_path
    m=CatalogManifest.model_validate(dict(schema_version=1,synthetic=True,artists=[dict(id="external-test-artist",name="Stage Test Artist")],
        albums=[],recordings=[dict(recording_id="external-test-record",version_id="original",source_id="87654321",title="External Integration Test",artist_id="external-test-artist",duration_ms=180000)],memberships=[]))
    load(path,m)
    with connect(path) as db:tid=db.execute("SELECT track_id FROM web_catalog_recordings WHERE source_id='87654321'").fetchone()[0]
    pb._streams.clear();pb._negative.clear()
    track=dict(artist="Stage Test Artist",title="External Integration Test",duration=180,provider="yandex",
               source_id="87654321",url="https://music.yandex.ru/track/87654321",cover_url=None)
    page="https://ru.hitmox.net/song/87654321"
    old="https://cdn1.deliciousoranges.com/current.mp3"
    new="https://cdn1.deliciousoranges.com/refreshed.mp3"
    known=dict(provider="hitmo",page_url=page,source_id="87654321",format="mp3",duration=180,plays=2,last_probe_status=None)
    async def lookup(id,uid):
        return track if id==tid else None
    def fetch(url,method,byte_range):
        assert url in (old,new)
        body=b"old!" if url==old else b"new!"
        return SourceResponse(206 if byte_range else 200,{"content-type":"audio/mpeg","content-length":"4",**({"content-range":"bytes 0-3/8"} if byte_range else {})},[body],lambda:None)
    proxy=MediaProxy([Authorization(tid,frozenset({old,new}),"offline test fixture")],fetch=fetch)
    external=ExternalIntegration(pb,lookup,enabled=True,proxy=proxy)
    p=Provider();prefix=M+"/external"
    def deny(*a,**k):raise AssertionError("Unexpected external network")
    orig_connect=socket.socket.connect;orig_ex=socket.socket.connect_ex;orig_dns=socket.getaddrinfo
    def connect_socket(self,addr):return orig_connect(self,addr) if isinstance(addr,tuple) and addr[0] in ("127.0.0.1","::1") else deny()
    def connect_ex(self,addr):return orig_ex(self,addr) if isinstance(addr,tuple) and addr[0] in ("127.0.0.1","::1") else deny()
    def dns(host,*a,**k):return orig_dns(host,*a,**k) if host in ("127.0.0.1","::1","localhost",None) else deny()
    with (patch.dict(os.environ,{"PUBLIC_BETA":"1","BETA_YANDEX_METADATA_ONLY":"1","BETA_ORDERED_SOURCES":"1","BETA_PLAYBACK_ROLLOUT":"all","BETA_PLAYBACK_ADMISSION_DIR":"","BETA_SOUNDCLOUD_RELEASE_BINDINGS":"{}"}),
          patch("requests.sessions.Session.request",side_effect=deny),patch.object(socket.socket,"connect",connect_socket),
          patch.object(socket.socket,"connect_ex",connect_ex),patch.object(socket,"getaddrinfo",dns),
          patch.object(downloader,"_sc_trusted_page",return_value=(None,"")),patch.object(pb,"soundcloud_cooldown_remaining",return_value=0),
          patch.object(pb,"_yandex_token",return_value=""),patch.object(pb.memory,"known",new=AsyncMock(return_value=[known])),
          patch.object(pb,"_probe_provider",return_value=(("87654321",page,old,None),False,False)) as probe,
          TestClient(create_staging(config,external=external),base_url=config.origin,follow_redirects=False) as c,p.mock()):
        try:
            login(c,p,config)
            cards=c.get(M+"/search?q=External Integration&category=tracks").json()["tracks"]
            assert cards and cards[0]["id"]==tid and cards[0]["playable"] and cards[0]["mode"]=="external"
            r=c.post(prefix+"/resolve",json={"track_id":tid},headers=h(c));assert r.status_code==200,r.text
            first=r.json();assert first["url"].startswith(prefix+"/media/") and old not in first["url"]
            assert c.get(first["url"],headers={"Range":"bytes=0-3"}).content==b"old!"
            assert all(x.args[1]!="yandex" for x in probe.call_args_list)
            login(c,p,config,2)
            assert c.get(first["url"]).status_code==404
            login(c,p,config,1)
            probe.return_value=(("87654321",page,new,None),False,False)
            r=c.post(prefix+"/refresh",json={"track_id":tid,"generation":first["generation"]},headers=h(c));assert r.status_code==200,r.text
            refreshed=r.json()
            assert refreshed["status"]=="ready" and refreshed["generation"]!=first["generation"]
            assert c.get(first["url"]).status_code==404
            assert c.get(refreshed["url"],headers={"Range":"bytes=0-3"}).content==b"new!"
        finally:
            async def close():
                await pb.stop_pending_playback()
                await asyncio.gather(*tuple(pb._candidate_writes));pb._refreshes.clear()
            c.portal.call(close)
