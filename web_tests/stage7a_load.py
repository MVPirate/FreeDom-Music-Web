"""Service-level metadata load (8 concurrent clients, no HTTP/network/media)."""
import asyncio,json,statistics,time
from pathlib import Path
from web_stage.metadata_search import SnapshotSource,SearchService
OUT=Path(__file__).resolve().parents[1]/'evidence-stage7a'
fixture=json.loads((OUT/'fixture-20261224.json').read_text(encoding='utf8'))
async def main():
 s=SearchService((SnapshotSource(OUT/'catalog-index-v2.sqlite3',expected_sha=fixture['snapshot_id'],approved=True),))
 lane=asyncio.Semaphore(8)
 async def one(c):
  async with lane:
   started=time.perf_counter();r=await s.page('yandex',c['q'],10)
   return {'kind':c['kind'],'status':r['status'],'ms':(time.perf_counter()-started)*1000}
 start=time.perf_counter();out=await asyncio.gather(*(one(c) for c in fixture['cases']))
 lat=sorted(x['ms'] for x in out);report={'concurrency':8,'queries':len(out),'elapsed_s':time.perf_counter()-start,'p50_ms':statistics.median(lat),'p95_ms':lat[int(.95*(len(lat)-1))],'statuses':{k:sum(r['status']==k for r in out) for k in sorted({r['status'] for r in out})}}
 (OUT/'service-load-8.json').write_text(json.dumps(report,indent=2),encoding='utf8');print(report)
asyncio.run(main())
