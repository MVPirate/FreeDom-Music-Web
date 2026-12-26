"""Stage 3 integration boundary checks; synthetic accounts/data only."""
import io,wave
from fastapi.testclient import TestClient
from web_stage.app import create
from web_stage.store import prepare
from web_tests.provider import ORIGIN, service, Provider
from web_tests.test_web import login, headers

def test_closed_v2_and_modes():
    path=prepare("stage3unit")
    for mode in ("preview","local","external"):
        app=create(path,service,mode=mode)
        provider=Provider()
        with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c,provider.mock():
            assert c.get("/api/web/music/wave-v2/status").status_code==401
            login((c,provider),2)
            v2=c.get("/api/web/music/wave-v2/status").json()
            assert v2["eligible"] and not v2["available"] and v2["mode"]=="off"
            assert v2["fallback"]=="v1"
            info=c.get("/api/web/music/mode").json()
            assert info["mode"]==mode and not info["external_enabled"]
            if mode=="local":
                result=c.get("/api/web/music/search?q=").json()
                assert all(t.get("mode")=="local" for t in result["tracks"]),result
            assert c.get("/api/web/entitlements").json()["available"]["wave_v2"] is False

def test_local_upload_is_owner_scoped():
    path=prepare("stage3unit");app=create(path,service,mode="local")
    buff=io.BytesIO()
    with wave.open(buff,"wb") as w:
        w.setparams((1,2,8000,0,"NONE","not compressed"));w.writeframes(bytes(16000))
    data=buff.getvalue()
    p=Provider()
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        h=headers(c)|{"Content-Type":"audio/wav"}
        r=c.post("/api/web/music/local?filename=stage3_boundary.wav",headers=h,content=data)
        assert r.status_code==200,r.text
        tid=r.json()["track"]["id"]
        assert tid>=1_000_000_000
        again=c.post("/api/web/music/local?filename=stage3_boundary.wav",headers=h,content=data)
        assert again.status_code==200 and again.json()["duplicate"]
        assert again.json()["track"]["id"]==tid
        assert c.get(f"/api/web/music/prepare/{tid}").status_code==200
        other=Provider()
        with TestClient(app,base_url=ORIGIN,follow_redirects=False) as d,other.mock():
            login((d,other),2)
            assert all(t["id"]!=tid for t in d.get("/api/web/music/local").json()["tracks"])
            assert d.get(f"/api/web/music/prepare/{tid}").status_code in (403,404)
            assert d.get(f"/api/web/music/stream/{tid}").status_code in (403,404)
            assert d.delete(f"/api/web/music/local/{tid}",headers=headers(d)).status_code in (403,404)
        assert c.delete(f"/api/web/music/local/{tid}",headers=headers(c)).status_code==200
