import asyncio
from web_stage.live_catalog import hitmo_rows, soundcloud_rows, live_source
from web_stage.metadata_search import AuthorizedMetadataSource, SearchService


def test_card_projection():
    html = """<div class="muzmo-track"><span class="muzmo-track__artist">Demo</span>
      <a class="muzmo-track__title" href="/track/example">Song</a>
      <span class="short-track__time">3:20</span></div>"""
    row, = hitmo_rows(html)
    assert row['duration_ms']==200000 and row['source_id']=='hitmo:/track/example'
    assert not list(hitmo_rows(html.replace('/track/', 'https://other.invalid/track/')))
    rows = list(soundcloud_rows([dict(title="Song",uploader="Demo",webpage_url="https://soundcloud.com/demo/song",duration=200,url="private"),{}]))
    assert len(rows)==1 and rows[0]['source_id']=='sc:demo/song'
    assert 'private' not in str(rows)


def test_combined_search():
    async def run():
        existing=dict(source_id='hitmo:1',title='Existing',artists=['A'],duration_ms=1000,explicit=None)
        async def offline(q,offset,limit): return [existing],False
        base=AuthorizedMetadataSource('hitmo','a'*64,offline,approved=True)
        calls=[]
        def lookup(q):
            calls.append(q)
            if q=='failed':raise RuntimeError('down')
            return [existing,dict(existing,source_id='hitmo:2')]
        service=SearchService([live_source(base,lookup)])
        first=await service.page('hitmo','test',1)
        second=await service.page('hitmo','test',1,first['next_cursor'])
        assert first['items'][0]['source_origin']=='authorized_export'
        assert second['items'][0]['source_origin']=='metadata_api'
        assert not second['items'][0]['playable'] and not second['next_cursor']
        assert calls==['test']
        assert (await service.page('hitmo','failed',2))['items']==first['items']
    asyncio.run(run())
