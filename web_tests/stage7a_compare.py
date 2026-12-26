"""Compare the already-frozen canonical target queries; no provider/network."""
import json,statistics,time
from pathlib import Path
from web_stage.metadata_search import SnapshotSource
ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'evidence-stage7a'
fixture=json.loads((OUT/'fixture-20261224.json').read_text(encoding='utf8'))
source=SnapshotSource(OUT/'catalog-index-v2.sqlite3',expected_sha=fixture['snapshot_id'],approved=True)
results=[]
for case in fixture['cases']:
 started=time.perf_counter();error=None
 try:rows,_=source.search(case['q'],0,10)
 except Exception as e:rows=[];error=type(e).__name__
 results.append({**case,'ids':[r['source_id'] for r in rows],'ms':(time.perf_counter()-started)*1000,'error':error})
target=[r for r in results if r['acceptable']];latency=sorted(x['ms'] for x in results)
summary={'rows':source.rows,'queries':len(results),'targets':len(target),'hit1':sum(bool(set(x['ids'][:1])&set(x['acceptable'])) for x in target),'hit10':sum(bool(set(x['ids'])&set(x['acceptable'])) for x in target),'empty_pass':sum(not x['ids'] for x in results if not x['acceptable']),'p50_ms':statistics.median(latency),'p95_ms':latency[int(.95*(len(latency)-1))],'query_errors':sum(bool(x['error']) for x in results)}
(OUT/'candidate-search.json').write_text(json.dumps({'summary':summary,'results':results},ensure_ascii=False,indent=2)+'\n',encoding='utf8')
print(summary)
for x in target:
 if not set(x['acceptable'])&set(x['ids']):print('MISS',x['kind'],x['q'],x['error'])
