"""Offline contract test through the actual e5942dd9 coordinator.

All provider probes and outbound HTTP/socket connects are intercepted.
No endpoint registers this adapter; stage playback stays WAV fixtures.
"""
import asyncio
import os
import socket
from unittest.mock import patch, AsyncMock
from web_stage.store import prepare
from web_stage.external_adapter import LegacyPlaybackAdapter

TRACK=dict(artist="Example Artist",title="Example Song",duration=180,provider="yandex",
           source_id="42",url="https://music.yandex.ru/track/42",cover_url=None)
SOURCE_PAGE="https://ru.hitmox.net/song/42"
STREAM="https://cdn1.deliciousoranges.com/current.mp3"
HLS_PAGE="https://soundcloud.com/example-artist/example-song"

def test_original_resolver_with_mock_probes():
    async def exercise():
        from backend import external_playback as playback, downloader

        playback._streams.clear()
        playback._negative.clear()
        adapter=LegacyPlaybackAdapter(playback)
        known=dict(provider="hitmo",page_url=SOURCE_PAGE,source_id="42",
                   format="mp3",duration=180,plays=2,last_probe_status=None)
        try:
            with (patch.dict(os.environ, {"PUBLIC_BETA":"1","BETA_YANDEX_METADATA_ONLY":"1",
                    "BETA_ORDERED_SOURCES":"1","BETA_PLAYBACK_ROLLOUT":"all",
                    "BETA_PLAYBACK_ADMISSION_DIR":"","BETA_SOUNDCLOUD_RELEASE_BINDINGS":"{}"}),
                  patch.object(downloader,"_sc_trusted_page",return_value=(None,"")),
                  patch.object(playback,"soundcloud_cooldown_remaining",return_value=0),
                  patch.object(playback,"_yandex_token",return_value=""),
                  patch.object(playback.memory,"known",new=AsyncMock(return_value=[known])),
                  patch.object(playback,"_probe_provider",return_value=(("42",SOURCE_PAGE,STREAM,None),False,False)) as probe):
                first=await adapter.resolve(TRACK,user_id=1)
                assert first["status"]=="ready",first
                assert first["provider"]=="hitmo"
                assert first["url"]==STREAM and probe.called
                assert all(x.args[1]!="yandex" for x in probe.call_args_list)
                playback._streams.clear()
                # Actual prepare coordinator and generation reuse; no external call.
                gen=await adapter.prepare(TRACK)
                assert gen
                assert await adapter.prepare(TRACK)==gen
                ready=await adapter.resolve(TRACK,user_id=1)
                assert ready["status"]=="ready" and ready["generation"]==gen,ready
        finally:
            await playback.stop_pending_playback()
            await asyncio.gather(*tuple(playback._candidate_writes))
            playback._refreshes.clear()
    def deny(*args,**kwargs):
        raise AssertionError("Unexpected external network")
    # Windows asyncio may use a local socketpair; deny HTTP and non-loopback socket addresses.
    getaddrinfo=socket.getaddrinfo
    def guarded_dns(host,*args,**kwargs):
        if host in ("127.0.0.1","::1","localhost",None): return getaddrinfo(host,*args,**kwargs)
        return deny()
    connect=socket.socket.connect
    connect_ex=socket.socket.connect_ex
    def guarded(self,address):
        if isinstance(address,tuple) and address[0] in ("127.0.0.1","::1"): return connect(self,address)
        return deny()
    def guarded_ex(self,address):
        if isinstance(address,tuple) and address[0] in ("127.0.0.1","::1"): return connect_ex(self,address)
        return deny()
    with (patch("requests.sessions.Session.request",side_effect=deny),
          patch.object(socket,"getaddrinfo",guarded_dns),
          patch.object(socket.socket,"connect",guarded),
          patch.object(socket.socket,"connect_ex",guarded_ex)):
        prepare("musicresolver")
        asyncio.run(exercise())
