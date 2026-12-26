"""Stage 7A fixture-only tests. No network, provider tokens, audio or working DB."""
import asyncio,gzip,hashlib,json,sqlite3,time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from web_stage.metadata_search import (SearchService,SnapshotSource,AuthorizedMetadataSource,MetadataError,build_snapshot,identity,exact_local_links)
from web_stage.app import create
from web_stage.store import prepare,connect
from web_tests.provider import Provider,ORIGIN,BOT,service
from web_tests.test_web import login,twa
H='a'*64
PREFIX='/api/web/music/search/metadata'
def row(sid,title='Opaque track',artists=None,**extra):return {'source_id':sid,'title':title,'artists':artists or ['Opaque artist'],'duration_ms':24000,'explicit':False,**extra}
def catalog(tmp_path):
    folder=tmp_path/'snapshot';folder.mkdir()
    rows=[row('100','Одна ночь',['Кино']),row('101','One Night (Live)',['Opaque artist']),row('102','One Night',['Opaque artist']),row('103','A.D.H.D',['Artist Name'])]
    raw=''.join(json.dumps({'yandex_track_id':r['source_id'],'recording_id':identity(r['source_id']),
                 **{k:r[k] for k in ('title','artists','duration_ms','explicit')},'audio_hint':'no_confirmed_local_or_verified_reference',
                 'rights_status':'unverified','historical_status':'new_metadata','queue_ready':False},ensure_ascii=False)+'\n' for r in rows).encode()
    gz=gzip.compress(raw,mtime=0);h=hashlib.sha256(gz).hexdigest()
    (folder/'catalog.jsonl.gz').write_bytes(gz)
    (folder/'manifest.json').write_text(json.dumps({'schema':'freedom.catalog-snapshot.v1','created_at':'2026-12-24T00:00:00Z','snapshot_id':h,'file':'catalog.jsonl.gz','compression':'gzip','sha256':h,'bytes':len(gz),'uncompressed_bytes':len(raw),'row_count':len(rows),'counts':{}}),encoding='utf8')
    return folder,h

@pytest.fixture
def snap(tmp_path):
    folder,h=catalog(tmp_path);out=tmp_path/'index.sqlite3'
    info=build_snapshot(folder,out,expected_sha=h,approved=True)
    assert info['rows']==4
    return SnapshotSource(out,expected_sha=h,approved=True)

def test_build_requires_approval_sha_no_overwrite(tmp_path):
    folder,h=catalog(tmp_path);out=tmp_path/'new.sqlite3'
    with pytest.raises(MetadataError):build_snapshot(folder,out,expected_sha=h)
    with pytest.raises(MetadataError):build_snapshot(folder,out,expected_sha=H,approved=True)
    assert not out.exists()
    build_snapshot(folder,out,expected_sha=h,approved=True)
    prev=out.read_bytes()
    with pytest.raises(MetadataError):build_snapshot(folder,out,expected_sha=h,approved=True)
    assert out.read_bytes()==prev and (folder/'catalog.jsonl.gz').exists()

def test_snapshot_rank_explicit_versions_and_translit(snap):
    rows,_=snap.search('Opaque artist One Night Live',0,10)
    assert rows[0]['source_id']=='101'
    rows,_=snap.search('Opaque artist One Night',0,10)
    assert {r['source_id'] for r in rows}=={'101','102'}
    assert rows[0]['source_id']=='102'
    rows,_=snap.search('kino odna noch',0,10)
    assert rows[0]['source_id']=='100'
    rows,_=snap.search('Artist Name A D H',0,10)
    assert rows[0]['source_id']=='103'
    assert all(r['playable'] is False for r in rows)
    assert snap.search('qzxnonexistent 81725',0,10)==([],False)

def test_read_index_immutable_and_cursor_scope(snap):
    before=snap.path.read_bytes()
    async def run():
        s=SearchService((snap,));first=await s.page('yandex','Opaque artist One Night',1)
        assert first['status']=='ok' and first['next_cursor']
        second=await s.page('yandex','Opaque artist One Night',1,first['next_cursor'])
        assert first['items'][0]['source_id']!=second['items'][0]['source_id']
        for q,p,l in [('other query','yandex',1),('Opaque artist One Night','yandex',2)]:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as e:await s.page(p,q,l,first['next_cursor'])
            assert e.value.status_code==409
        bad=first['next_cursor'][:-2]+'zz'
        with pytest.raises(Exception):await s.page('yandex','Opaque artist One Night',1,bad)
    asyncio.run(run());assert snap.path.read_bytes()==before

def test_explicit_provider_approval_and_egress_allowlist():
    async def f(q,o,l):
        return [row('sc:fixture/one',url='https://media.example.invalid/secret',token='PRIVATE_TOKEN',playable=True,rights_reference='private'),row('sc:fixture/one'),row('https://bad.invalid')],False
    with pytest.raises(MetadataError):AuthorizedMetadataSource('soundcloud',H,f)
    async def run():
        s=SearchService((AuthorizedMetadataSource('soundcloud',H,f,approved=True),))
        r=await s.page('soundcloud','opaque',10)
        assert r['status']=='ok' and len(r['items'])==1 and r['items'][0]['playable'] is False
        assert 'https://' not in json.dumps(r) and 'PRIVATE_TOKEN' not in json.dumps(r) and 'rights_reference' not in json.dumps(r)
        assert (await s.page('hitmo','opaque',10))['status']=='disabled'
    asyncio.run(run())

def test_partial_independent_timeout_and_failure():
    async def slow(*args):await asyncio.sleep(10);return [],False
    async def bad(*args):raise RuntimeError('private information')
    async def good(*args):return [row('123')],False
    async def run():
        s=SearchService([AuthorizedMetadataSource('yandex',H,good,approved=True),AuthorizedMetadataSource('soundcloud',H,slow,approved=True),AuthorizedMetadataSource('hitmo',H,bad,approved=True)],timeout=.05)
        results=await asyncio.gather(*(s.page(p,'opaque',10) for p in s.enabled))
        assert [x['status'] for x in results]==['ok','timeout','unavailable']
        assert 'private information' not in json.dumps(results)
        await asyncio.sleep(.01)
    asyncio.run(run())

def test_no_cross_provider_merge_and_exact_local_link_only(tmp_path):
    db=sqlite3.connect(tmp_path/'local.sqlite3')
    db.executescript("CREATE TABLE yandex_recordings(source_id TEXT,track_id INT,title TEXT,duration_ms INT,credits TEXT);CREATE TABLE tracks(id INT,title TEXT,artist TEXT,status TEXT);INSERT INTO tracks VALUES(1,'Opaque track','Opaque artist','approved')")
    db.execute('INSERT INTO yandex_recordings VALUES(?,?,?,?,?)',('123',1,'Opaque track',24000,json.dumps([['id','Opaque artist']])))
    async def f(*args):return [row('123'),row('124')],False
    async def sc(*args):return [row('123')],False
    async def run():
        s=SearchService((AuthorizedMetadataSource('yandex',H,f,approved=True),AuthorizedMetadataSource('soundcloud',H,sc,approved=True)))
        y=(await s.page('yandex','opaque',10))['items'];other=(await s.page('soundcloud','opaque',10))['items']
        assert len(y)==2 and len(other)==1
        assert exact_local_links(db,y)=={'123':1}; assert exact_local_links(db,other)=={}
        db.execute("UPDATE tracks SET status='pending'")
        assert exact_local_links(db,y)=={}
    asyncio.run(run());db.close()

def test_actual_web_auth_no_mutation_and_source_mode(snap):
    path=prepare('stage4unit')
    s=SearchService((snap,))
    app=create(path,service,BOT,metadata_search=s)
    def cardinalities():
        with connect(path) as db:return tuple(db.execute('SELECT count(*) FROM '+n).fetchone()[0] for n in ('tracks','likes','user_playlists','playlist_tracks'))
    before=cardinalities()
    with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c:
        assert c.get(PREFIX,params={'q':'one night','provider':'yandex'}).status_code==401
        assert c.get(PREFIX,params={'q':'one night','provider':'yandex'},headers=twa(5)).status_code==403
        assert c.get('/api/web/music/mode',headers=twa(1)).json()['metadata_sources']==['yandex']
        good=c.get(PREFIX,params={'q':'one night','provider':'yandex'},headers=twa(1))
        assert good.status_code==200 and good.headers['Cache-Control']=='private, no-store'
        assert all(x['playable'] is False and 'id' not in x for x in good.json()['items'])
        assert c.get(PREFIX,params={'q':'one night','provider':'soundcloud'},headers=twa(1)).json()['status']=='disabled'
        assert c.get('/api/web/music/search',params={'q':'Studio'},headers=twa(1)).json()['tracks']
        assert c.get('/api/web/music/prepare/102',headers=twa(1)).status_code==200 # existing local id unchanged
    assert cardinalities()==before

def test_default_disabled_and_local_mode(snap):
    for mode,meta in [('preview',None),('local',SearchService((snap,)))]:
        p=prepare('localmedia' if mode=='local' else 'stage5unit')
        app=create(p,service,BOT,mode=mode,metadata_search=meta)
        with TestClient(app,base_url=ORIGIN,follow_redirects=False) as c:
            assert c.get('/api/web/music/mode',headers=twa(1)).json()['metadata_sources']==[]
            assert c.get(PREFIX,params={'q':'one night','provider':'yandex'},headers=twa(1)).json()['status']=='disabled'


def test_provider_specific_projectors_and_no_implicit_access():
    from web_stage.metadata_search import map_provider_metadata,approved_metadata_provider
    y=map_provider_metadata('yandex',{'source_id':'123','title':'Live','artists':[{'id':'7','artist':'Exact'}],'duration_ms':1234,'url':'https://discard.invalid'})
    assert y['artists']==['Exact'] and y['recording_id']==identity('123') and 'url' not in y
    sc=map_provider_metadata('soundcloud',{'id':456,'title':'Mix','publisher_metadata':{'artist':'Exact'},'duration':4000,'stream_url':'https://discard.invalid'})
    assert sc['source_id']=='456' and sc['duration_ms']==4000 and 'stream_url' not in sc
    hitmo=map_provider_metadata('hitmo',{'source_id':'hitmo:/track/789','title':'Remix','artist':'Exact','duration_ms':7890,'url':'https://discard.invalid'})
    assert hitmo['source_id']=='hitmo:/track/789'
    with pytest.raises(MetadataError):map_provider_metadata('soundcloud',{'id':5,'title':'Track','user':{'username':'Uploader is not confirmed artist'},'duration':100})
    async def f(q,o,l):return [],False
    with pytest.raises(MetadataError):approved_metadata_provider('hitmo',H,f)

def test_runtime_index_digest_guard(snap):
    with pytest.raises(MetadataError):SnapshotSource(snap.path,expected_sha=snap.revision,expected_index_sha=H,approved=True)
    h=hashlib.sha256(snap.path.read_bytes()).hexdigest()
    assert SnapshotSource(snap.path,expected_sha=snap.revision,expected_index_sha=h,approved=True).rows==4
