"""Freeze old bot LOCAL search against the dated allowed metadata fixture.
No auth, media, provider requests, bot import or working database.
"""
import ast,asyncio,contextlib,gzip,hashlib,json,re,sqlite3,statistics,sys,time,tempfile
from pathlib import Path
from typing import Any
import aiosqlite
ROOT=Path(__file__).resolve().parents[1]
SNAP=Path(sys.argv[1])
BOT=Path(sys.argv[2])
OUT=ROOT/'evidence-stage7a'
IDS=[
'103627500','109324355','109324356','123515274','129979638','107280502','109383456','110196382',
'103949655','105184859','107411985','100638606','105726576','108103901','103871097','103871095',
'10037901','10375','10378','10019610','10019611','122492169','122622801','126087906',
'38263018','35646000','143187','330765','18494556','36723261','133060','14672459',
'107697871','143490892','38633715','38634578']
TRANS=dict(zip('абвгдеёзийклмнопрстуфхцчшщъыьэюя',['a','b','v','g','d','e','yo','z','i','y','k','l','m','n','o','p','r','s','t','u','f','kh','ts','ch','sh','shch','','y','','e','yu','ya']))
def roman(s):return ''.join(TRANS.get(c,c) for c in s.casefold())
def words(s):return re.findall(r'[^\W_]+',s,re.UNICODE)
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
raw=(BOT/'backend/database.py').read_text(encoding='utf-8-sig')
node=next(n for n in ast.parse(raw).body if isinstance(n,ast.AsyncFunctionDef) and n.name=='search_tracks')
source=ast.get_source_segment(raw,node)
manifest=json.loads((SNAP.parent/'manifest.json').read_text(encoding='utf-8-sig'))
assert manifest['sha256']==digest(SNAP) and manifest['row_count']==162758
rows=[]; anchors={}
with gzip.open(SNAP,'rt',encoding='utf8') as f:
 for line in f:
  x=json.loads(line); sid=x['yandex_track_id']; title=x['title']; artist=', '.join(x['artists'])
  rows.append((int(sid),title,artist))
  if sid in IDS:anchors[sid]={'id':sid,'title':title,'artists':x['artists'],'duration_ms':x['duration_ms'],'explicit':x['explicit']}
assert len(rows)==len(set(r[0] for r in rows))==manifest['row_count'] and len(anchors)==len(IDS)
cases=[]
for i,sid in enumerate(IDS):
 row=anchors[sid]; title=row['title']; artist=row['artists'][0]; credit=' '.join(row['artists'])
 # Independent target label is the pre-selected known source ID, not a result of any ranker.
 cases.extend([
  {'q':artist+' '+title,'kind':'exact_artist_title','acceptable':[sid]},
  {'q':title+' '+credit,'kind':'title_and_all_credits','acceptable':[sid]},
  {'q':artist+' '+' '.join(w[:max(2,len(w)-1)] for w in words(title)[:3]),'kind':'prefix','acceptable':[sid]},
 ])
 if any('а'<=c.casefold()<='я' or c.casefold()=='ё' for c in artist+title):
  q=roman(artist+' '+title);kind='romanized'
 else:
  ws=(artist+' '+title).split(); wi=next((k for k,w in enumerate(ws) if len(w)>=5),0);w=ws[wi];ws[wi]=w[:-2]+w[-1]+w[-2];q=' '.join(ws);kind='one_transposition'
 cases.append({'q':q,'kind':kind,'acceptable':[sid]})
for q in ('kjqxzzzd never exists 7240281','不存在的标记 8172628','!?.','qzxvzz непесня 9198'):
 cases.append({'q':q,'kind':'empty','acceptable':[]})
fixture={'schema':'freedom.stage7a.fixture.v1','snapshot_id':manifest['snapshot_id'],'created_at':manifest['created_at'],'labels':'Preselected canonical ID anchored in snapshot; incomplete/romanized queries are target retrieval checks, not equivalence assertions. No artist/album IDs in source. No provider-live result capture.', 'anchors':[anchors[v] for v in IDS], 'cases':cases, 'bot_search_source_sha256':hashlib.sha256(source.encode()).hexdigest()}
fixture_path=OUT/'fixture-20261224.json'
assert not fixture_path.exists()
fixture_path.write_text(json.dumps(fixture,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
with tempfile.TemporaryDirectory(prefix='stage7a-old-bot-') as td:
 path=Path(td)/'fixture.sqlite'
 c=sqlite3.connect(path)
 c.executescript("""CREATE TABLE tracks(id INTEGER PRIMARY KEY,title TEXT,artist TEXT,status TEXT,download_count INTEGER);
 CREATE VIRTUAL TABLE tracks_fts USING fts5(title,artist,content='tracks',content_rowid='id',tokenize='unicode61');""")
 c.executemany("INSERT INTO tracks VALUES(?,?,?,'approved',0)",rows);c.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')");c.commit();c.close()
 @contextlib.asynccontextmanager
 async def get_db():
  async with aiosqlite.connect(path.as_uri()+'?mode=ro',uri=True) as db:
   db.row_factory=aiosqlite.Row;yield db
 namespace={'re':re,'get_db':get_db,'Any':Any};module=ast.Module(body=[node],type_ignores=[]);exec(compile(module,'frozen_bot_search_tracks','exec'),namespace)
 async def baseline():
  results=[]
  for x in cases:
   t=time.perf_counter(); found=await namespace['search_tracks'](x['q'],limit=10,offset=0)
   results.append({'q':x['q'],'kind':x['kind'],'acceptable':x['acceptable'],'ids':[str(r['id']) for r in found],'ms':(time.perf_counter()-t)*1000})
  return results
 result=asyncio.run(baseline())
 target=[r for r in result if r['acceptable']]; latency=sorted(x['ms'] for x in result)
 summary={'source':'Executed frozen beta search_tracks AST verbatim on same metadata-only snapshot; fixture IDs set to Yandex ID and popularity=0 (no production tie-break data).','rows':len(rows),'queries':len(result),'targets':len(target),'hit1':sum(bool(set(x['ids'][:1])&set(x['acceptable'])) for x in target),'hit10':sum(bool(set(x['ids'])&set(x['acceptable'])) for x in target),'empty_pass':sum(not x['ids'] for x in result if not x['acceptable']),'p50_ms':statistics.median(latency),'p95_ms':latency[int(.95*(len(latency)-1))], 'query_errors':0}
 # Bot external aggregation is provider-page ordered by completion in UI; old fallback concatenates SC before Yandex.
 report={'summary':summary,'results':result,'legacy_function':source,'fixture_sha256':digest(fixture_path)}
 (OUT/'baseline-bot.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
 print(summary)
