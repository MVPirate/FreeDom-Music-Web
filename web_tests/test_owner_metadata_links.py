"""Owner-only exact metadata links. All media here is an opaque synthetic header."""
import hashlib,json
from dataclasses import replace
from fastapi.testclient import TestClient
from web_stage.store import connect
from web_stage.staging import create_staging
from web_stage.owner_metadata_links import OwnerMetadataLinks
from web_stage.metadata_search import MetadataError
from web_tests.test_stage4_music import config,login,M,A
from web_tests.provider import Provider
import pytest

def write(path,obj):
    raw=json.dumps(obj).encode();path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()

def test_owner_link_actual_authenticated_endpoint(config,monkeypatch):
    owner=890000000001;uid=27;batch="test-owner";tid=510
    with connect(config.db_path) as db:
        db.execute("INSERT INTO users(id,telegram_id,username) VALUES(?,?,?)",(uid,owner,"Synthetic owner"))
        db.execute("CREATE TABLE web_owner_pilot(owner_telegram_id INTEGER,owner_uid INTEGER,batch_id TEXT)")
        db.execute("INSERT INTO web_owner_pilot VALUES(?,?,?)",(owner,uid,batch))
        db.execute("CREATE TABLE web_owner_likes_map(source_id TEXT PRIMARY KEY,track_id INTEGER UNIQUE,audio_available INTEGER,fingerprint TEXT)")
        db.execute("INSERT INTO tracks(id,title,artist,duration,status,uploaded_by,import_source) VALUES(?,?,?,24,'approved',?,'web_local')",(tid,"Owner audio","Synthetic Artist",uid))
        db.execute("INSERT INTO web_owner_likes_map VALUES(?,?,?,?)",("opaque",tid,1,"synthetic"))
    cfg=replace(config,allowed_ids=frozenset({owner}),admin_ids=frozenset({owner}))
    root=cfg.data_dir/"owner_media";root.mkdir()
    asset=root/("a"*64+".mp3");payload=b"ID3"+b"\0"*1021;asset.write_bytes(payload);st=asset.stat()
    manifest=cfg.data_dir/"owner-media.json"
    h=hashlib.sha256(payload).hexdigest()
    write(manifest,{"owner_telegram_id":owner,"batch_id":batch,"assets":[{"track_id":tid,"file":asset.name,"sha256":h,"size":st.st_size,"mtime_ns":st.st_mtime_ns,"device":st.st_dev,"inode":st.st_ino,"duration":24}]})
    manifest.chmod(0o600);monkeypatch.setattr("web_stage.owner_media._read_only_mounts",lambda:{asset})
    card={"source_id":"sc:opaque/song","title":"Owner audio","artists":["Synthetic Artist"],"duration_ms":24000,"explicit":None}
    wrong={**card,"source_id":"sc:opaque/other","title":"Owner audio (Live)"}
    export=cfg.data_dir/"approved-sc.json";eh=write(export,{"schema":"freedom.metadata-export.v1","provider":"soundcloud","origin":"authorized_export","cards":[card,wrong]})
    links=cfg.data_dir/"links.json"
    lh=write(links,{"schema":"freedom.owner-metadata-links.v1","links":[{"provider":"soundcloud",**card,"local_track_id":tid,"sha256":h,"asset_identity":[st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns]}]})
    for k,v in {"FM_WEB_METADATA_SOUNDCLOUD_EXPORT_ENABLED":"1","FM_WEB_METADATA_SOUNDCLOUD_EXPORT":str(export),"FM_WEB_METADATA_SOUNDCLOUD_EXPORT_SHA":eh,"FM_WEB_METADATA_OWNER_LINKS_ENABLED":"1","FM_WEB_METADATA_OWNER_LINKS":str(links),"FM_WEB_METADATA_OWNER_LINKS_SHA":lh}.items():monkeypatch.setenv(k,v)
    app=create_staging(cfg,owner_media_manifest=manifest);p=Provider()
    from web_stage.owner_link_refresh import enrolled_grant_projection
    from web_stage.owner_media import load_owner_media
    from web_stage.staging_music import StagingMusic
    owner_media=load_owner_media(cfg,StagingMusic.load(cfg.db_path),manifest)
    with connect(cfg.db_path) as db:
        projection=enrolled_grant_projection(db,owner_media)
    assert projection["grants"]==[{"local_track_id":tid,"title":card["title"],"artist":"Synthetic Artist","duration_ms":24000,"sha256":h,"asset_identity":[st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns],"approved":True}]
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c,p.mock():
        path=M+"/search/metadata?q=Owner+audio&provider=soundcloud"
        assert c.get(path).status_code==401
        login(c,p,cfg)
        rows=c.get(path).json()["items"]
        assert rows[0]["source_id"]==card["source_id"] and rows[0]["local_track_id"]==tid
        assert rows[0]["local_track"]["playable"] is True
        assert rows[0]["local_track"]["id"]==tid and "url" not in rows[0]["local_track"]
        assert "local_track" not in rows[1] and rows[1]["playable"] is False
        assert c.get(M+"/prepare/510").status_code==200 # existing grant, no media retrieval
        # Correct inode/title and a wrong enrolled SHA cannot bind a source.
        svc=app.state.metadata_search;valid_links=svc.owner_links
        wrong_sha=cfg.data_dir/"wrong-sha.json"
        bad={"provider":"soundcloud",**card,"local_track_id":tid,"sha256":"0"*64,"asset_identity":[st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns]}
        bad_digest=write(wrong_sha,{"schema":"freedom.owner-metadata-links.v1","links":[bad]})
        svc.owner_links=OwnerMetadataLinks(wrong_sha,expected_sha=bad_digest,approved=True)
        assert all("local_track" not in r for r in c.get(path).json()["items"])
        svc.owner_links=valid_links
        # Asset mutation invalidates both metadata link and existing prepare path.
        asset.write_bytes(payload+b"x")
        rows=c.get(path).json()["items"]
        assert all("local_track" not in r for r in rows)
        assert c.get(M+"/prepare/510").status_code==503
    with TestClient(app,base_url=cfg.origin,follow_redirects=False) as c,p.mock():
        loc=c.get(A+"/login").headers["location"];c.get(p.callback(loc,2,client=cfg.telegram))
        assert c.get(M+"/search/metadata?q=Owner+audio&provider=soundcloud").status_code in (401,403)

def test_link_pin_duplicate_and_exact_version(tmp_path):
    p=tmp_path/"links.json";card={"provider":"hitmo","source_id":"hitmo:12","title":"Song","artists":["Artist"],"duration_ms":12345,"explicit":False,"local_track_id":42,"sha256":"a"*64,"asset_identity":[1,2,3,4]}
    obj={"schema":"freedom.owner-metadata-links.v1","links":[card]};h=write(p,obj)
    with pytest.raises(MetadataError):OwnerMetadataLinks(p,expected_sha="0"*64,approved=True)
    links=OwnerMetadataLinks(p,expected_sha=h,approved=True)
    row={"key":"hitmo:hitmo:12",**card}
    assert links.resolve(row)==(42,(1,2,3,4),'a'*64)
    for k,v in (("title","Song (Live)"),("duration_ms",12346),("explicit",True),("artists",["Other"])):
        assert links.resolve({**row,k:v}) is None
    h=write(p,{"schema":obj["schema"],"links":[card,card]})
    with pytest.raises(MetadataError):OwnerMetadataLinks(p,expected_sha=h,approved=True)
