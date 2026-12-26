"""Authorized browser route to original coordinator, mocked upstream only."""
import asyncio, os, socket
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient
from web_stage.app import create
from web_stage.external_adapter import ExternalIntegration
from web_stage.store import prepare
from web_tests.provider import Provider, ORIGIN, BOT, service
from web_tests.test_web import login, headers

def test_external_route_generation_and_auth():
    from backend import external_playback as pb, downloader
    path=prepare("musicresolver")
    pb._streams.clear();pb._negative.clear()
    track=dict(artist="Stage Test Artist",title="External Integration Test",duration=180,provider="yandex",
               source_id="87654321",url="https://music.yandex.ru/track/87654321",cover_url=None)
    page="https://ru.hitmox.net/song/87654321"
    old="https://cdn1.deliciousoranges.com/current.mp3"
    new="https://cdn1.deliciousoranges.com/refreshed.mp3"
    known=dict(provider="hitmo",page_url=page,source_id="87654321",format="mp3",duration=180,plays=2,last_probe_status=None)
    async def lookup(id,uid):
        return track if id==101 and uid in (1,2) else None
    ext=ExternalIntegration(pb,lookup,enabled=True)
    p=Provider();prefix="/api/web/music/external"
    def deny(*a,**k): raise AssertionError("Unexpected external network")
    orig_connect=socket.socket.connect;orig_ex=socket.socket.connect_ex;orig_dns=socket.getaddrinfo
    def connect(self,addr):
        return orig_connect(self,addr) if isinstance(addr,tuple) and addr[0] in ("127.0.0.1","::1") else deny()
    def connect_ex(self,addr):
        return orig_ex(self,addr) if isinstance(addr,tuple) and addr[0] in ("127.0.0.1","::1") else deny()
    def dns(host,*a,**k):
        return orig_dns(host,*a,**k) if host in ("127.0.0.1","::1","localhost",None) else deny()
    with (patch.dict(os.environ,{"PUBLIC_BETA":"1","BETA_YANDEX_METADATA_ONLY":"1","BETA_ORDERED_SOURCES":"1","BETA_PLAYBACK_ROLLOUT":"all","BETA_PLAYBACK_ADMISSION_DIR":"","BETA_SOUNDCLOUD_RELEASE_BINDINGS":"{}"}),
          patch("requests.sessions.Session.request",side_effect=deny),patch.object(socket.socket,"connect",connect),
          patch.object(socket.socket,"connect_ex",connect_ex),patch.object(socket,"getaddrinfo",dns),
          patch.object(downloader,"_sc_trusted_page",return_value=(None,"")),
          patch.object(pb,"soundcloud_cooldown_remaining",return_value=0),
          patch.object(pb,"_yandex_token",return_value=""),
          patch.object(pb.memory,"known",new=AsyncMock(return_value=[known])),
          patch.object(pb,"_probe_provider",return_value=(("87654321",page,old,None),False,False)) as probe,
          TestClient(create(path,service,BOT,mode="external",external=ext),base_url=ORIGIN,follow_redirects=False) as c,p.mock()):
        try:
            assert c.post(prefix+"/resolve",json={"track_id":101},headers={"origin":ORIGIN}).status_code==401
            login((c,p),1)
            assert c.get("/api/web/music/mode").json()["external_enabled"] is True
            assert c.post(prefix+"/resolve",json={"track_id":999},headers=headers(c)).status_code==404
            r=c.post(prefix+"/resolve",json={"track_id":101},headers=headers(c))
            assert r.status_code==200,r.text
            first=r.json();assert first["status"]=="ready" and first["url"]==old
            assert all(x.args[1]!="yandex" for x in probe.call_args_list)
            assert c.post(prefix+"/refresh",json={"track_id":101,"generation":"invalid"},headers=headers(c)).status_code==409
            login((c,p),2)
            assert c.post(prefix+"/refresh",json={"track_id":101,"generation":first["generation"]},headers=headers(c)).status_code==409
            login((c,p),1)
            probe.return_value=(("87654321",page,new,None),False,False)
            r=c.post(prefix+"/refresh",json={"track_id":101,"generation":first["generation"]},headers=headers(c))
            assert r.status_code==200,r.text
            refreshed=r.json()
            assert refreshed["status"]=="ready" and refreshed["url"]==new and refreshed["generation"]!=first["generation"],refreshed
        finally:
            async def close():
                await pb.stop_pending_playback()
                await asyncio.gather(*tuple(pb._candidate_writes))
                pb._refreshes.clear()
            c.portal.call(close)
