"""Stage 5 synthetic catalog cache and guarded source regressions."""
import asyncio
import time
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from web_stage.app import create
from web_stage.store import prepare,connect
from web_stage.music import _PublicPages
from web_tests.provider import Provider,ORIGIN,BOT,service
from web_tests.test_web import login,headers


def test_search_cache_coalesces_bounded_and_revision_keys():
    async def run():
        cache=_PublicPages();calls=[]
        async def loader():
            calls.append(1);await asyncio.sleep(.01);return ([],[],[])
        results=await asyncio.gather(*(cache.get((1,'studio',0,50,'all'),loader) for _ in range(10)))
        assert len(calls)==1 and len(results)==10 and cache.hits==9
        await cache.get((2,'studio',0,50,'all'),loader)
        assert len(calls)==2
        async def cheap():return ([],[],[])
        for revision in range(3,140):await cache.get((revision,'studio',0,50,'all'),cheap)
        assert len(cache.entries)==128
    asyncio.run(run())


def test_cached_public_search_never_shares_user_state_and_invalidates():
    path=prepare('musicunit');p=Provider();app=create(path,service,BOT)
    q='/api/web/music/search?q=Studio';reaction='/api/web/music/reaction/101'
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        assert c.put(reaction,json={'liked':True},headers=headers(c)).status_code==200
        first=c.get(q);assert first.status_code==200,first.text
        assert next(t for t in first.json()['tracks'] if t['id']==101)['liked']
        login((c,p),2)
        assert c.put(reaction,json={'liked':False},headers=headers(c)).status_code==200
        second=c.get(q);assert second.status_code==200,second.text
        assert not next(t for t in second.json()['tracks'] if t['id']==101)['liked']
        assert app.state.public_music_pages.hits>=1
        try:
            with connect(path) as db:db.execute("UPDATE tracks SET status='rejected' WHERE id=101")
            edited=c.get(q);assert edited.status_code==200,edited.text
            assert not any(t['id']==101 for t in edited.json()['tracks'])
        finally:
            with connect(path) as db:db.execute("UPDATE tracks SET status='approved' WHERE id=101")
            login((c,p),1);c.put(reaction,json={'liked':False},headers=headers(c))
        assert any(t['id']==101 for t in c.get(q).json()['tracks'])
        assert app.state.public_music_pages.misses>=3


def test_hls_refresh_during_upstream_fetch_cannot_mint_new_tokens():
    from web_stage.media_proxy import Authorization,MediaProxy,SourceResponse
    manifest='https://media.example.test/song/master.m3u8';segment='https://media.example.test/song/a.m4s'
    def fetch(url,method,byte_range):
        proxy.revoke(1,1,'g')
        return SourceResponse(200,{'content-type':'application/vnd.apple.mpegurl'},[b'#EXTM3U\na.m4s\n'],lambda:None)
    proxy=MediaProxy([Authorization(1,frozenset({manifest,segment}),'offline test rights')],fetch=fetch)
    token=proxy.issue(1,1,'g',manifest).rsplit('/',1)[1]
    with pytest.raises(HTTPException) as exc:proxy.deliver(1,token,'GET',None)
    assert exc.value.status_code==404 and not proxy.tokens


def test_expired_proxy_token_rejects_before_network():
    from web_stage.media_proxy import Authorization,MediaProxy
    now=[0.0];url='https://media.example.test/song/audio.ogg'
    def deny(*args):raise AssertionError('must not fetch')
    proxy=MediaProxy([Authorization(1,frozenset({url}),'offline test rights')],fetch=deny,clock=lambda:now[0])
    token=proxy.issue(1,1,'g',url,ttl=1).rsplit('/',1)[1];now[0]=1
    with pytest.raises(HTTPException) as exc:proxy.deliver(1,token,'GET',None)
    assert exc.value.status_code==410


def test_credits_reference_filters_urls_and_keeps_reviewed_public_links():
    from web_stage.staging_music import public_credit_reference
    ref='Example Title by Kevin MacLeod; CC BY 4.0; https://creativecommons.org/licenses/by/4.0/; https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100012; https://private.example.test/track?token=secret; https://incompetech.com/music/royalty-free/index.html?token=secret; https://creativecommons.org/licenses/by/4.0/?auth=secret'
    cleaned,links=public_credit_reference(ref)
    assert 'Kevin MacLeod' in cleaned and 'CC BY 4.0' in cleaned and 'secret' not in cleaned
    assert links==[{'kind':'license','url':'https://creativecommons.org/licenses/by/4.0/'},{'kind':'source','url':'https://incompetech.com/music/royalty-free/index.html?isrc=USUAN1100012'}]


def test_playlist_only_search_never_enters_public_cache():
    path=prepare('musicunit');p=Provider();app=create(path,service,BOT)
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c,p.mock():
        login((c,p),1)
        with connect(path) as db:
            title=db.execute('SELECT title FROM user_playlists WHERE user_id=1 ORDER BY id LIMIT 1').fetchone()[0]
        # A truly private category must not put even its raw query in the global LRU.
        for query in (title,'private-not-a-public-search'):
            r=c.get('/api/web/music/search',params={'q':query,'category':'playlists'})
            assert r.status_code==200,r.text
            assert not app.state.public_music_pages.entries
            assert app.state.public_music_pages.hits==app.state.public_music_pages.misses==0
            if query==title:assert any(p['title']==title for p in r.json()['playlists'])
