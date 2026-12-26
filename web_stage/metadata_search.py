"""Stage 7A read-only, metadata-only search. No audio or user library acquisition.

A pinned, allowlisted Yandex metadata snapshot is a separate immutable index;
it is not the tracks/playback DB. Other providers require an explicitly
authorized server-composed metadata function. Never call legacy media resolvers.
"""
from __future__ import annotations
import asyncio,base64,gzip,hashlib,hmac,json,os,re,secrets,sqlite3,stat,time,unicodedata
from collections import OrderedDict
from pathlib import Path
from dataclasses import dataclass
from contextlib import closing
from typing import Callable,Awaitable
from fastapi import HTTPException, Query, Request

PROVIDERS=('yandex','soundcloud','hitmo')
SCHEMA=1
APP_ID=0x46534d37
MAX_ROWS=500000
MAX_COMPRESSED=128*1024**2
MAX_UNCOMPRESSED=256*1024**2
CAP=600
HEX=re.compile(r'[a-f0-9]{64}\Z')
NUMERIC=re.compile(r'[1-9][0-9]{0,17}\Z')
ID=re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z')
TRANSLIT=dict(zip('абвгдеёзийклмнопрстуфхцчшщъыьэюя',['a','b','v','g','d','e','yo','z','i','y','k','l','m','n','o','p','r','s','t','u','f','kh','ts','ch','sh','shch','','y','','e','yu','ya']))
class MetadataError(RuntimeError):pass

def req(ok,code='metadata_invalid'):
    if not ok:raise MetadataError(code)

def _safe(p):
    p=Path(p).absolute()
    req(not str(p).startswith(('\\\\','//')) and p.resolve()==p and p!=Path(p.anchor),'metadata_path')
    for s in (p,*p.parents):
        if s.exists() or s.is_symlink():
            st=s.lstat();req(not s.is_symlink() and not getattr(st,'st_file_attributes',0)&0x400,'metadata_path')
    return p

def _file(p,max_bytes):
    p=_safe(p);st=p.lstat()
    req(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and 0<st.st_size<=max_bytes,'metadata_path');return p

def _sha(f):
    return hashlib.file_digest(f,'sha256').hexdigest()

def _string(s,cap=300):return isinstance(s,str) and 0<len(s)<=cap and bool(s.strip()) and not re.search(r'[\x00-\x1f\x7f]|://',s)
def identity(value):return hashlib.sha256(('yandex:track:'+value).encode()).hexdigest()
def norm(s):return ' '.join(unicodedata.normalize('NFKC',s).casefold().split())
def fold(s):
    plain=''.join(TRANSLIT.get(c,c) for c in unicodedata.normalize('NFKC',s).casefold())
    plain=''.join(c for c in unicodedata.normalize('NFKD',plain) if not unicodedata.combining(c))
    # Apostrophes within names/words remain a single token (don't/dont).
    plain=re.sub(r"(?<=\w)['’](?=\w)","",plain)
    base=re.findall(r'[^\W_]+',plain)
    # Index both separated and joined spellings of hyphenated/dotted names.
    joined=[re.sub(r'[^\w]','',m) for m in re.findall(r'[^\W_]+(?:[.‐‑–—-][^\W_]+)+',plain)]
    return ' '.join([*base,*joined])
def words(q):
    tokens=fold(q).split()[:24]
    return tokens if any(len(w)>=2 for w in tokens) or len(tokens)>=3 else []

def validate_row(provider,row):
    req(provider in PROVIDERS and isinstance(row,dict),'metadata_row')
    sid=row.get('source_id');title=row.get('title');credits=row.get('artists');duration=row.get('duration_ms');explicit=row.get('explicit')
    req(isinstance(sid,str) and ID.fullmatch(sid) and '://' not in sid and '..' not in sid,'metadata_row')
    if provider=='yandex':req(NUMERIC.fullmatch(sid),'metadata_row')
    req(_string(title) and isinstance(credits,list) and 1<=len(credits)<=32 and all(_string(s,240) for s in credits),'metadata_row')
    req(duration is None or type(duration) is int and 0<duration<=86400000,'metadata_row')
    req(explicit is None or type(explicit) is bool,'metadata_row')
    return {'key':provider+':'+sid,'provider':provider,'source_id':sid,'title':title,'artists':list(credits),'duration_ms':duration,
            'explicit':explicit,'recording_id':identity(sid) if provider=='yandex' else None,'playable':False,'availability':'metadata_only'}

def snapshot_manifest(folder,expected):
    req(isinstance(expected,str) and HEX.fullmatch(expected),'metadata_digest')
    m=_file(folder/'manifest.json',65536)
    try:out=json.loads(m.read_bytes())
    except (ValueError,OSError):raise MetadataError('metadata_manifest') from None
    req(isinstance(out,dict) and set(out)=={'schema','created_at','snapshot_id','file','compression','sha256','bytes','uncompressed_bytes','row_count','counts'},'metadata_manifest')
    req(out['schema']=='freedom.catalog-snapshot.v1' and out['file']=='catalog.jsonl.gz' and out['compression']=='gzip' and out['sha256']==expected==out['snapshot_id'],'metadata_digest')
    req(type(out['row_count']) is int and 1<=out['row_count']<=MAX_ROWS and type(out['uncompressed_bytes']) is int and 1<=out['uncompressed_bytes']<=MAX_UNCOMPRESSED and type(out['bytes']) is int and 1<=out['bytes']<=MAX_COMPRESSED,'metadata_manifest')
    req(_string(out['created_at'],80),'metadata_manifest')
    return out

def build_snapshot(folder,out,*,expected_sha,approved=False):
    """Explicit local-only dry-run index build. Never overwrites an existing DB."""
    req(approved is True,'metadata_approval_required')
    folder=_safe(folder);out=_safe(out)
    req(folder.is_dir() and out.parent.is_dir() and not out.exists() and out.suffix=='.sqlite3','metadata_path')
    m=snapshot_manifest(folder,expected_sha);src=_file(folder/'catalog.jsonl.gz',MAX_COMPRESSED)
    req(src.stat().st_size==m['bytes'],'metadata_digest')
    tmp=out.with_name('.'+out.name+'.'+secrets.token_hex(8)+'.tmp')
    fd=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd);tmp_identity=tmp.stat()
    try:
        with src.open('rb') as raw:
            req(_sha(raw)==expected_sha,'metadata_digest');raw.seek(0)
            with closing(sqlite3.connect(tmp)) as db:
                db.executescript(f"""PRAGMA application_id={APP_ID};PRAGMA user_version={SCHEMA};
                CREATE TABLE info(snapshot_id TEXT NOT NULL, created_at TEXT NOT NULL,row_count INTEGER NOT NULL);
                CREATE TABLE cards(id INTEGER PRIMARY KEY, source_id TEXT NOT NULL UNIQUE,title TEXT NOT NULL, artists TEXT NOT NULL,
                    duration_ms INTEGER,explicit INTEGER,ftitle TEXT NOT NULL,fartist TEXT NOT NULL,combined TEXT NOT NULL);
                CREATE VIRTUAL TABLE fulltext USING fts5(ftitle,fartist,content='cards',content_rowid='id',tokenize='unicode61');
                """)
                count=0;uncompressed=0;batch=[]
                with gzip.GzipFile(fileobj=raw) as stream:
                    while line:=stream.readline(16385):
                        uncompressed+=len(line);req(len(line)<=16384 and uncompressed<=MAX_UNCOMPRESSED and line.endswith(b'\n'),'metadata_bounds')
                        r=json.loads(line);req(isinstance(r,dict) and set(r)=={'yandex_track_id','recording_id','title','artists','duration_ms','explicit','audio_hint','rights_status','historical_status','queue_ready'},'metadata_row')
                        sid=r['yandex_track_id'];req(isinstance(sid,str) and r['recording_id']==identity(sid),'metadata_identity')
                        item=validate_row('yandex',{'source_id':sid,**{k:r[k] for k in ('title','artists','duration_ms','explicit')}})
                        ft=fold(item['title']);fa=fold(' '.join(item['artists']))
                        batch.append((int(sid),sid,item['title'],json.dumps(item['artists'],ensure_ascii=False),item['duration_ms'],item['explicit'],ft,fa,fa+' '+ft))
                        count+=1;req(count<=m['row_count'],'metadata_bounds')
                        if len(batch)>=2000:
                            db.executemany('INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?)',batch);batch=[]
                if batch:db.executemany('INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?)',batch)
                req(count==m['row_count'] and uncompressed==m['uncompressed_bytes'],'metadata_count')
                # Verify the same exact input again before any publication.
                raw.seek(0);req(_sha(raw)==expected_sha,'metadata_digest')
                db.execute("INSERT INTO fulltext(fulltext) VALUES('rebuild')")
                db.execute('INSERT INTO info VALUES(?,?,?)',(expected_sha,m['created_at'],count))
                db.commit();req(db.execute('PRAGMA quick_check').fetchall()==[('ok',)],'metadata_index')
        # Link-new semantics: never replace an existing index accidentally.
        # Windows and POSIX local NTFS/ext4 support hard links. Remove only
        # our temp inode after publication; final file remains immutable.
        req(not out.exists(),'metadata_path')
        os.link(tmp,out)
        return {'rows':count,'snapshot_id':expected_sha,'bytes':out.stat().st_size}
    finally:
        if tmp.exists():
            st=tmp.stat()
            if (st.st_dev,st.st_ino)==(tmp_identity.st_dev,tmp_identity.st_ino):tmp.unlink()

def _edit_one(a,b):
    if a==b:return 0
    if not (4<=len(a)<=40 and 4<=len(b)<=40) or abs(len(a)-len(b))>1:return 2
    if len(a)==len(b):
        bad=[i for i,(x,y) in enumerate(zip(a,b)) if x!=y]
        return 1 if len(bad)==1 or len(bad)==2 and bad[1]==bad[0]+1 and a[bad[0]]==b[bad[1]] and a[bad[1]]==b[bad[0]] else 2
    if len(a)>len(b):a,b=b,a
    for i in range(len(b)):
        if b[:i]+b[i+1:]==a:return 1
    return 2

def _match_quality(query,fts,fas):
    tokens=fts.split()+fas.split()
    exact=prefix=typo=0
    for w in query:
        if w in tokens:exact+=1
        elif any(t.startswith(w) for t in tokens):prefix+=1
        elif any(_edit_one(w,t)==1 for t in tokens):typo+=1
        else:return None
    return exact,prefix,-typo

class SnapshotSource:
    provider='yandex'
    def __init__(self,path,*,expected_sha,approved=False,expected_index_sha=None):
        req(approved is True and isinstance(expected_sha,str) and HEX.fullmatch(expected_sha),'metadata_approval_required')
        self.path=_file(path,1024**3)
        self.file_id=self._identity()
        if expected_index_sha is not None:
            req(isinstance(expected_index_sha,str) and HEX.fullmatch(expected_index_sha),'metadata_digest')
            with self.path.open('rb') as f:req(_sha(f)==expected_index_sha,'metadata_digest')
            req(self._identity()==self.file_id,'metadata_index_changed')
        with closing(self._open()) as db:
            req(db.execute('PRAGMA application_id').fetchone()==(APP_ID,) and db.execute('PRAGMA user_version').fetchone()==(SCHEMA,),'metadata_index')
            data=db.execute('SELECT snapshot_id,created_at,row_count FROM info').fetchall()
            req(len(data)==1 and data[0][0]==expected_sha and 1<=data[0][2]<=MAX_ROWS,'metadata_index')
        self.revision=expected_sha;self.rows=int(data[0][2]);self.origin='catalog_snapshot'
    def _identity(self):
        st=self.path.stat();return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_nlink)
    def _open(self):
        req(self._identity()==self.file_id,'metadata_index_changed')
        db=sqlite3.connect(self.path.as_uri()+'?mode=ro&immutable=1',uri=True)
        db.execute('PRAGMA query_only=ON');db.execute('PRAGMA trusted_schema=OFF')
        deadline=time.monotonic()+1.6
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
        return db
    def search(self,q,offset,limit):
        tokens=words(q)
        if not tokens:return [],False
        with closing(self._open()) as db:
            # FTS prefix matching follows the legacy query rule but normalizes
            # Cyrillic/Latin spelling to a shared searchable projection.
            def candidates(terms,cap):
                expression=' AND '.join('"'+w+'"*' for w in terms)
                return db.execute("""SELECT c.source_id,c.title,c.artists,c.duration_ms,c.explicit,c.ftitle,c.fartist,bm25(fulltext,2.0,1.0)
                    FROM fulltext JOIN cards c ON c.id=fulltext.rowid WHERE fulltext MATCH ? ORDER BY bm25(fulltext,2.0,1.0),c.id LIMIT ?""",(expression,cap)).fetchall()
            found={r[0]:r for r in candidates(tokens,CAP)}
            # Only search one omitted token if strict results are scarce;
            # other query tokens remain an anchor. No unbounded fuzzy scan.
            if len(found)<10 and 2<=len(tokens)<=12:
                for i,w in enumerate(tokens):
                    if len(w)<4:continue
                    for r in candidates(tokens[:i]+tokens[i+1:],100):found.setdefault(r[0],r)
            ranked=[];full=' '.join(tokens)
            for item in found.values():
                sid,title,artist,ms,explicit,ft,fa,bm=item;quality=_match_quality(tokens,ft,fa)
                if quality is None:continue
                entire=int(full in (ft,fa,fa+' '+ft,ft+' '+fa))
                ranked.append(((-entire,-quality[0],-quality[1],-quality[2],bm,int(sid)),item))
            ranked.sort(key=lambda t:t[0])
            result=[]
            for _,r in ranked[offset:offset+limit]:
                sid,title,artist,ms,explicit,*_=r
                result.append(validate_row('yandex',{'source_id':sid,'title':title,'artists':json.loads(artist),'duration_ms':ms,'explicit':None if explicit is None else bool(explicit)}))
            req(self._identity()==self.file_id,'metadata_index_changed')
            return result,offset+limit<min(CAP,len(ranked))
    async def fetch(self,q,offset,limit):
        return await asyncio.to_thread(self.search,q,offset,limit)

class AuthorizedMetadataSource:
    """Trusted composition supplies only an approved metadata API callback.
    No legacy downloader, stream API or implicit provider credential use."""
    def __init__(self,provider,revision,fetch:Callable[...,Awaitable],*,approved=False):
        req(approved is True and provider in PROVIDERS and isinstance(revision,str) and HEX.fullmatch(revision) and callable(fetch),'metadata_approval_required')
        self.provider=provider;self.revision=revision;self.fetch=fetch;self.origin='metadata_api'

def map_provider_metadata(provider,raw):
    """Project permitted structured search data from the old metadata boundary.
    No imported downloader, requests, page probing, media URL or ticket.
    SoundCloud official API data may be projected only after the caller
    establishes authorized app access; the uploader alone is not artist proof.
    """
    req(provider in PROVIDERS and isinstance(raw,dict),'metadata_row')
    sid=raw.get('source_id')
    if provider=='soundcloud' and sid is None:
        sid=raw.get('urn') or raw.get('id')
    if type(sid) is int:sid=str(sid)
    names=raw.get('artists')
    if isinstance(names,list):
        names=[v.get('artist') or v.get('name') if isinstance(v,dict) else v for v in names]
    if not names:
        artist=raw.get('artist')
        if not artist and provider=='soundcloud':
            publisher=raw.get('publisher_metadata')
            if isinstance(publisher,dict):artist=publisher.get('artist')
        names=[artist] if isinstance(artist,str) and artist else []
    duration=raw.get('duration_ms')
    # Official SoundCloud duration is milliseconds; legacy converted rows
    # already carry duration_ms. Never guess units from a media URL.
    if duration is None and provider=='soundcloud' and raw.get('source_id') is None and type(raw.get('duration')) is int:
        duration=raw['duration']
    return validate_row(provider,{'source_id':sid,'title':raw.get('title'),'artists':names,'duration_ms':duration,'explicit':raw.get('explicit')})

def approved_metadata_provider(provider,revision,fetch_page,*,approved=False):
    """Bind the existing *metadata* producer through a strict projector.
    Caller must not supply a downloader, mixed playback/metadata endpoint,
    stream resolver or unreviewed parser/session.
    """
    req(approved is True and callable(fetch_page),'metadata_approval_required')
    async def fetch(q,offset,limit):
        rows,more=await fetch_page(q,offset,limit)
        req(isinstance(rows,(list,tuple)) and len(rows)<=limit and type(more) is bool,'metadata_row')
        result=[]
        for r in rows:
            try:result.append(map_provider_metadata(provider,r))
            except MetadataError:continue
        return result,more
    return AuthorizedMetadataSource(provider,revision,fetch,approved=True)

class SearchService:
    def __init__(self,sources=(),*,timeout=2.2,owner_links=None):
        self.sources={s.provider:s for s in sources}
        req(all(isinstance(s,(AuthorizedMetadataSource,SnapshotSource)) and k in PROVIDERS for k,s in self.sources.items()) and 0<timeout<=10,'metadata_source')
        self.owner_links=owner_links;self.timeout=timeout;self.signer=secrets.token_bytes(32);self.lane=asyncio.Semaphore(12)
        self.inflight={};self.snapshot_cache=OrderedDict()
    @property
    def enabled(self):return tuple(p for p in PROVIDERS if p in self.sources)
    def _cursor(self,provider,q,revision,offset,limit):
        raw=json.dumps([provider,hashlib.sha256(q.encode()).hexdigest(),revision,offset,limit],separators=(',',':')).encode()
        return base64.urlsafe_b64encode(raw+hmac.digest(self.signer,raw,'sha256')).decode().rstrip('=')
    def _offset(self,provider,q,rev,limit,cursor):
        if cursor is None:return 0
        try:
            raw=base64.b64decode(cursor+'='*(-len(cursor)%4),altchars=b'-_',validate=True)
            data,tag=raw[:-32],raw[-32:];req(hmac.compare_digest(tag,hmac.digest(self.signer,data,'sha256')),'metadata_cursor')
            p,d,r,o,l=json.loads(data);req((p,d,r,l)==(provider,hashlib.sha256(q.encode()).hexdigest(),rev,limit) and type(o) is int and 0<o<CAP,'metadata_cursor')
            return o
        except (ValueError,TypeError,MetadataError):raise HTTPException(409,'metadata_search_stale') from None
    async def _fetch(self,source,q,offset,limit):
        async with self.lane:
            return await source.fetch(q,offset,limit)
    async def page(self,provider,q,limit,cursor=None):
        q=norm(q)
        source=self.sources.get(provider)
        if source is None:return {'provider':provider,'status':'disabled','items':[],'next_cursor':None}
        offset=self._offset(provider,q,source.revision,limit,cursor)
        if len(q)<2 or not words(q):return {'provider':provider,'status':'ok','items':[],'next_cursor':None}
        key=(provider,hashlib.sha256(q.encode()).hexdigest(),offset,limit)
        cached=self.snapshot_cache.get(key)
        if isinstance(source,SnapshotSource) and cached and time.monotonic()-cached[0]<60:
            try:unchanged=source._identity()==source.file_id
            except OSError:unchanged=False
            if not unchanged:return {'provider':provider,'status':'unavailable','items':[],'next_cursor':None}
            self.snapshot_cache.move_to_end(key);return cached[1]
        # Bound actual outstanding operations; cancellation of a caller does
        # not release the lane until its bounded source call finishes.
        task=self.inflight.get(key)
        if task is None:
            if len(self.inflight)>=24:return {'provider':provider,'status':'busy','items':[],'next_cursor':None}
            task=asyncio.create_task(self._fetch(source,q,offset,limit));self.inflight[key]=task
            def done(t):
                self.inflight.pop(key,None)
                if not t.cancelled():t.exception()
            task.add_done_callback(done)
        try:
            raw,more=await asyncio.wait_for(asyncio.shield(task),9 if getattr(source,"live_catalog",False) else self.timeout)
            req(isinstance(raw,(tuple,list)) and len(raw)<=limit and type(more) is bool,'metadata_row')
            rows=[];seen=set()
            for item in raw:
                try:r=validate_row(provider,item)
                except MetadataError:continue
                if r['key'] in seen:continue
                origin=item['source_origin'] if getattr(source,'live_catalog',False) else source.origin
                seen.add(r['key']);rows.append({**r,'source_origin':origin})
            result={'provider':provider,'status':'ok','items':rows,'next_cursor':self._cursor(provider,q,source.revision,offset+limit,limit) if more and offset+limit<CAP else None}
            if isinstance(source,SnapshotSource):
                self.snapshot_cache[key]=(time.monotonic(),result);self.snapshot_cache.move_to_end(key)
                while len(self.snapshot_cache)>128:self.snapshot_cache.popitem(last=False)
            return result
        except asyncio.TimeoutError:
            # Snapshot query has a SQLite deadline. Network-capable callbacks
            # are required to be async/cancellable by the injection contract.
            if not isinstance(source,SnapshotSource):task.cancel()
            return {'provider':provider,'status':'timeout','items':[],'next_cursor':None}
        except (Exception,):
            return {'provider':provider,'status':'unavailable','items':[],'next_cursor':None}

def exact_local_links(db,rows):
    """A local ID is evidence of metadata equality only; never grant Play."""
    vals={r['source_id']:r for r in rows if r['provider']=='yandex'}
    if not vals:return {}
    marks=','.join('?' for _ in vals);found={}
    try:
        records=db.execute(f"""SELECT y.source_id,y.track_id,y.title,y.duration_ms,y.credits,t.title,t.artist
            FROM yandex_recordings y JOIN tracks t ON t.id=y.track_id WHERE t.status='approved' AND y.source_id IN ({marks})""",tuple(vals))
        for sid,tid,title,ms,credits,local_title,local_artist in records:
            r=vals[str(sid)]
            try:names=[a[1] for a in json.loads(credits)]
            except (TypeError,ValueError,IndexError,KeyError):continue
            if (type(tid) is int and tid>0 and all(isinstance(v,str) for v in (title,local_title,local_artist,*names)) and norm(title)==norm(r['title'])==norm(local_title)
                    and ms==r['duration_ms'] and [norm(x) for x in names]==[norm(x) for x in r['artists']]
                    and norm(local_artist)==norm(', '.join(r['artists']))):
                found[str(sid)]=tid
    except sqlite3.Error:return {}
    return found

def install(app,path,user,service=None,*,mode='preview',owner_models=None):
    from web_stage.store import connect
    svc=service if isinstance(service,SearchService) and mode!='local' else SearchService()
    app.state.metadata_search=svc
    @app.get('/api/web/music/search/metadata')
    async def metadata_search(request:Request,q:str=Query(min_length=2,max_length=160),provider:str=Query(pattern='^(yandex|soundcloud|hitmo)$'),limit:int=Query(40,ge=1,le=50),cursor:str|None=Query(default=None,max_length=512)):
        u=user(request) # Existing authenticated owner boundary on every request.
        result=await svc.page(provider,q,limit,cursor)
        if result['items'] and svc.owner_links is not None and owner_models is not None:
            proposals=[(r,svc.owner_links.resolve(r)) for r in result['items']]
            models=owner_models(u,[(r,proof) for r,proof in proposals if proof is not None])
            result={**result,'items':[{**r,**({'local_track_id':models[r['key']]['id'],'local_track':models[r['key']]} if r['key'] in models else {})} for r in result['items']]}
        elif result['items'] and provider=='yandex' and svc.owner_links is None:
            with connect(path) as db:links=exact_local_links(db,result['items'])
            result={**result,'items':[{**r,**({'local_track_id':links[r['source_id']]} if r['source_id'] in links else {})} for r in result['items']]}
        return result

def configured_snapshot(*,mode):
    """Explicit composition only; never auto-use a token, URL, or user input."""
    flag=os.getenv('FM_WEB_METADATA_INDEX_ENABLED','0')
    req(flag in ('0','1'),'metadata_config')
    sources=[]
    if flag=='1':
        req(mode in ('preview','staging'),'metadata_config')
        sources.append(SnapshotSource(os.environ.get('FM_WEB_METADATA_INDEX',''),expected_sha=os.environ.get('FM_WEB_METADATA_SNAPSHOT_SHA',''),approved=True,expected_index_sha=os.environ.get('FM_WEB_METADATA_INDEX_SHA','')))
    from web_stage.legacy_metadata import LegacyMetadataExport
    for provider in ('soundcloud','hitmo'):
        prefix='FM_WEB_METADATA_'+provider.upper()+'_EXPORT'
        enabled=os.getenv(prefix+'_ENABLED','0')
        req(enabled in ('0','1'),'metadata_config')
        if enabled=='1':
            try:
                sources.append(LegacyMetadataExport(os.getenv(prefix,''),provider=provider,expected_sha=os.getenv(prefix+'_SHA',''),mode=mode,approved=True).source())
            except (OSError,ValueError,TypeError,MetadataError):
                # An invalid supplementary export cannot take down Yandex or
                # existing local search. No implicit live source fallback.
                continue
    link_flag=os.getenv('FM_WEB_METADATA_OWNER_LINKS_ENABLED','0')
    req(link_flag in ('0','1'),'metadata_config')
    owner_links=None
    if link_flag=='1':
        req(mode=='staging','metadata_config')
        from web_stage.owner_metadata_links import OwnerMetadataLinks
        try:
            owner_links=OwnerMetadataLinks(os.getenv('FM_WEB_METADATA_OWNER_LINKS',''),expected_sha=os.getenv('FM_WEB_METADATA_OWNER_LINKS_SHA',''),approved=True)
        except (OSError,ValueError,TypeError,MetadataError):
            owner_links=None
    if mode=='staging' and (Path(__file__).parent/'live-catalog.enabled').is_file():
        from web_stage.live_catalog import live_source
        sources=[live_source(s) if s.origin=='authorized_export' else s for s in sources]
    return SearchService(sources,owner_links=owner_links)

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='Build isolated metadata-only search index')
    parser.add_argument('--snapshot-dir',required=True,type=Path);parser.add_argument('--out',required=True,type=Path);parser.add_argument('--sha256',required=True);parser.add_argument('--approved-metadata-only',action='store_true')
    arg=parser.parse_args()
    print(json.dumps(build_snapshot(arg.snapshot_dir,arg.out,expected_sha=arg.sha256,approved=arg.approved_metadata_only)))
