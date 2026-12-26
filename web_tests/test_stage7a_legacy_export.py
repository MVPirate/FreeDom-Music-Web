import ast,asyncio,hashlib,json
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from web_stage.legacy_metadata import LegacyMetadataExport
from web_stage.metadata_search import MetadataError,SearchService,configured_snapshot
from web_stage.app import create
from web_stage.store import prepare,connect
from web_tests.provider import ORIGIN,BOT,service
from web_tests.test_web import twa
from web_tests.test_stage7a_metadata_search import snap

def row(sid,title,artist="Opaque artist",**kw):
    return dict(source_id=sid,title=title,artists=[artist],duration_ms=23456,explicit=False,**kw)

def export(tmp_path,provider,rows,origin="test_fixture"):
    p=tmp_path/(provider+".json")
    raw=json.dumps(dict(schema="freedom.metadata-export.v1",origin=origin,provider=provider,cards=rows),ensure_ascii=False).encode()
    p.write_bytes(raw)
    return p,hashlib.sha256(raw).hexdigest()

def load(path,h,provider,mode="preview",approved=True):
    return LegacyMetadataExport(path,provider=provider,expected_sha=h,mode=mode,approved=approved)

def test_rank_page_exact_version_and_cross_provider(tmp_path):
    p,h=export(tmp_path,"soundcloud",[row("a","One Night (Live)"),row("b","One Night")])
    source=load(p,h,"soundcloud")
    rows,more=source.search("Opaque artist One Night",0,1)
    assert rows[0]["source_id"]=="b" and more
    rows,more=source.search("Opaque artist One Night",1,1)
    assert rows[0]["source_id"]=="a" and not more
    assert source.search("One Night Live",0,10)[0][0]["source_id"]=="a"
    assert source.search("not present",0,10)==([],False)
    rows,_=source.search("Opaq One Nig",0,10)
    assert rows
    q,h2=export(tmp_path,"hitmo",[row("b","One Night")])
    async def verify():
        s=SearchService([source.source(),load(q,h2,"hitmo").source()])
        sc=await s.page("soundcloud","One Night",1)
        hm=await s.page("hitmo","One Night",1)
        assert sc["items"][0]["key"]!=hm["items"][0]["key"]
        assert sc["items"][0]["source_origin"]=="test_fixture"
        assert not sc["items"][0]["playable"]
        second=await s.page("soundcloud","One Night",1,sc["next_cursor"])
        assert second["items"][0]["source_id"]!="b"
    asyncio.run(verify())

@pytest.mark.parametrize("invalid",["duplicate","url","token","digest","preview_only","approval","provider"])
def test_export_rejects_bad_input(tmp_path,invalid):
    cards=[row("a","One Night")]
    if invalid=="duplicate":cards*=2
    if invalid=="url":cards[0]["stream_url"]="https://example.invalid"
    if invalid=="token":cards[0]["token"]="opaque-private"
    p,h=export(tmp_path,"soundcloud",cards)
    with pytest.raises(MetadataError):
        load(p,"0"*64 if invalid=="digest" else h,"hitmo" if invalid=="provider" else "soundcloud",mode="staging" if invalid=="preview_only" else "preview",approved=invalid!="approval")

def test_configured_real_endpoint_fallback_no_mutation(tmp_path,monkeypatch,snap):
    a,ha=export(tmp_path,"soundcloud",[row("b","One Night")])
    b,hb=export(tmp_path,"hitmo",[row("b","One Night")])
    for provider,p,h in (("SOUNDCLOUD",a,ha),("HITMO",b,hb)):
        k="FM_WEB_METADATA_"+provider+"_EXPORT"
        monkeypatch.setenv(k+"_ENABLED","1");monkeypatch.setenv(k,str(p));monkeypatch.setenv(k+"_SHA",h)
    monkeypatch.setenv("FM_WEB_METADATA_INDEX_ENABLED","1")
    monkeypatch.setenv("FM_WEB_METADATA_INDEX",str(snap.path))
    monkeypatch.setenv("FM_WEB_METADATA_SNAPSHOT_SHA",snap.revision)
    monkeypatch.setenv("FM_WEB_METADATA_INDEX_SHA",hashlib.sha256(snap.path.read_bytes()).hexdigest())
    # Corrupted supplement not enabled; local and other sources remain.
    monkeypatch.setenv("FM_WEB_METADATA_HITMO_EXPORT_SHA","0"*64)
    svc=configured_snapshot(mode="preview")
    assert svc.enabled==("yandex","soundcloud")
    path=prepare("stage4unit")
    app=create(path,service,BOT,metadata_search=svc)
    def state():
        with connect(path) as db:return tuple(db.execute("SELECT COUNT(*) FROM "+n).fetchone()[0] for n in ("tracks","likes","user_playlists","playlist_tracks"))
    before=state()
    original={x:x.read_bytes() for x in (a,b,snap.path)}
    with TestClient(app,base_url=ORIGIN) as c:
        for provider in svc.enabled:
            r=c.get("/api/web/music/search/metadata",params={"q":"One Night","provider":provider},headers=twa(1))
            assert r.status_code==200 and r.json()["items"]
            assert all(not x["playable"] and "url" not in x for x in r.json()["items"])
        assert c.get("/api/web/music/search",params={"q":"Studio"},headers=twa(1)).json()["tracks"]
    assert before==state()
    assert all(x.read_bytes()==data for x,data in original.items())

def test_legacy_isolation_imports_and_calls():
    # Structural regression to prevent accidentally reconnecting old clients,
    # downloader/playback/Tide binding, HTTP calls, or SQLite mutation.
    source=Path("web_stage/legacy_metadata.py").read_text(encoding="utf-8")
    tree=ast.parse(source)
    imported={x.module for x in ast.walk(tree) if isinstance(x,ast.ImportFrom)}
    assert imported <= {"__future__","bisect","collections","web_stage.metadata_search"}
    allowed={"asyncio","hashlib","json"}
    assert all(a.name in allowed for x in ast.walk(tree) if isinstance(x,ast.Import) for a in x.names)
    assert all(x.func.attr not in {"execute","connect","get","post","download","stream","write","write_bytes","unlink","system","Popen"} for x in ast.walk(tree) if isinstance(x,ast.Call) and isinstance(x.func,ast.Attribute))
