"""Isolated adapter for the original V1 artist-affinity ranker.
Explicit authorization and session exclusions are never relaxed.
"""
import asyncio
import logging
import time

from backend import wave
from web_stage.store import connect
from web_stage import local_media

logger=logging.getLogger(__name__)

def rank_v1_candidates(candidates,credits,liked,saved,recent,links,limit,*,excluded=()):
    """Bounded authorized candidates only. Return fallback separately from V1."""
    limit=max(0,min(int(limit),50));excluded=set(excluded)
    raw=[t for t in candidates if t.get("id") is not None]
    blocked_recordings={t["recording_id"] for t in raw if t["id"] in excluded and t.get("recording_id")}
    ordered=sorted(raw,key=lambda t:(t["id"] not in liked,t["id"] in recent,t["id"]))
    selected=[];ids=set();recordings=set()
    for t in ordered:
        ident=t["id"];recording=t.get("recording_id")
        if (ident in excluded or ident in ids or t.get("status","approved")!="approved" or
                not (t.get("verified_source") or t.get("has_file")) or
                recording and (recording in recordings or recording in blocked_recordings)):
            continue
        ids.add(ident)
        if recording:recordings.add(recording)
        selected.append(t)
    if not selected or not limit:return [],"fallback","no_available_tracks"
    try:
        # Original implementation owns affinity, artist diversity, recency and randomization.
        ranked=wave.order_tracks(selected,credits,liked,saved,recent,links,limit)
        # Defense in depth: no future rank change can relax safety/exclusion rules.
        result=[];seen=set()
        for t in ranked:
            if t["id"] in ids and t["id"] not in seen:
                result.append(t);seen.add(t["id"])
        if result:return result[:limit],"wave_v1",None
        reason="empty_ranker"
    except Exception as exc:
        # No private titles, source URLs or evidence in log.
        logger.warning("Wave V1 local rank unavailable: %s",type(exc).__name__)
        reason="rank_unavailable"
    # Explicitly labeled fallback; retain authorization and dislike filtering.
    return sorted(selected,key=lambda t:(t["id"] in recent,t["id"] in saved,t["id"]))[:limit],"fallback",reason

async def recommend(path,uid,limit,mode,fixture_ids,excluded=(),authorized_ids=None):
    from web_stage.music import track_model
    with connect(path) as db:
        selected=sorted(set(authorized_ids or ()) if mode=="staging" else set(fixture_ids) if mode=="preview" else set())
        raw=[]
        has_catalog=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_catalog_recordings'").fetchone()
        # Chunk query to stay below SQLite host parameter bounds for large allowed sets.
        for start in range(0,len(selected),500):
            chunk=selected[start:start+500];marks=",".join("?" for _ in chunk)
            extras=", c.recording_id,c.version_id" if has_catalog else ""
            join=" LEFT JOIN web_catalog_recordings c ON c.track_id=t.id" if has_catalog else ""
            raw.extend(dict(r) for r in db.execute(f"""SELECT t.id,t.title,t.artist,t.duration,t.download_count,t.status{extras}
                   FROM tracks t{join} WHERE t.status='approved' AND t.id IN ({marks}) ORDER BY t.id""",chunk))
        liked={r[0] for r in db.execute("SELECT track_id FROM likes WHERE user_id=?",(uid,))}
        saved={r[0] for r in db.execute("""SELECT pt.track_id FROM playlist_tracks pt JOIN user_playlists p ON p.id=pt.playlist_id WHERE p.user_id=?""",(uid,))}
        recent={r[0] for r in db.execute("SELECT track_id FROM track_listen_history WHERE user_id=? AND last_listened_at>?",(uid,int(time.time())-wave.RECENT_SECONDS))}
        links=[(wave.project_key(r[0]),wave.project_key(r[1]),r[2]) for r in db.execute("""
            SELECT a.artist_key,b.artist_key,w.position FROM wave_artist_links w
             JOIN artist_catalog_bindings a ON a.yandex_artist_id=w.artist_id
             JOIN artist_catalog_bindings b ON b.yandex_artist_id=w.similar_artist_id""")]
        dislikes=set(excluded)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_local_likes'").fetchone():
            liked.update(r[0] for r in db.execute("SELECT tid FROM web_local_likes WHERE uid=?",(uid,)))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_local_playlist_tracks'").fetchone():
            saved.update(r[0] for r in db.execute("SELECT t.tid FROM web_local_playlist_tracks t JOIN user_playlists p ON p.id=t.pid WHERE p.user_id=?",(uid,)))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_plays'").fetchone():
            recent.update(r[0] for r in db.execute("SELECT tid FROM web_plays WHERE uid=? AND updated>?",(uid,time.time()-wave.RECENT_SECONDS)))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_dislikes'").fetchone():
            dislikes.update(r[0] for r in db.execute("SELECT tid FROM web_dislikes WHERE uid=?",(uid,)))
    candidates=[dict(t,has_file=True,verified_source=True) for t in raw]
    local={}
    if mode=="local":
        local={t["id"]:t for t in local_media.local_tracks(path,uid,limit=200)}
        candidates.extend(dict(t,download_count=0,has_file=True,verified_source=True) for t in local.values())
    credits={t["id"]:local.get(t["id"],{}).get("artists") or [t["artist"]] for t in candidates}
    ranked,source,reason=await asyncio.to_thread(rank_v1_candidates,candidates,credits,liked,saved,recent,links,limit,excluded=dislikes)
    result={"tracks":[local.get(t["id"]) or track_model(t,liked,dislikes,mode=mode,playable=True) for t in ranked],"source":source}
    if reason:result["reason"]=reason
    return result
