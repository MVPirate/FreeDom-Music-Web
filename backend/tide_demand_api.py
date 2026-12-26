"""Application adapter for Tide demand. All job/diagnostic access uses require_tide_admin."""
from __future__ import annotations

import asyncio
from collections import Counter
import logging
from pathlib import Path
import re
import sqlite3
import time
from weakref import WeakKeyDictionary, ref

from fastapi import Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from backend import beta, database, external_catalog, external_playback, tide_demand as demand

LOG = logging.getLogger(__name__)
_FAILURES = {"wave_skipped","next_unavailable","failed","source_error","media_error",
             "timeout","interrupted","observation_timeout","aborted","play_error",
             "wave_empty","not_found","unavailable","decode_error"}
failure_tasks = set()
_rank_limits = WeakKeyDictionary()


def rank_pool():
    # ASGI runs one loop per worker. Avoid carrying bound semaphores between
    # loops in tests, and don't keep an inactive loop alive.
    loop = asyncio.get_running_loop()
    held = tuple(pointer() for pointer in _rank_limits.get(loop, ()))
    if len(held) == 2 and all(value is not None for value in held):
        return held
    active = asyncio.Semaphore(4), asyncio.Semaphore(2)
    _rank_limits[loop] = tuple(ref(value) for value in active)
    return active
library_blocked = lambda track: track.get("source") in {"yandex","yandex_direct"}
KEY = re.compile(r"(?:local:[1-9][0-9]{0,18}|yandex:[1-9][0-9]{0,18}|external:[0-9a-f]{64})\Z")

class SearchEvent(BaseModel):
    session: str = Field(pattern=r"^[a-f0-9]{32}$")
    kind: str = Field(pattern=r"^(search|search_match|search_click)$")
    track_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    ticket: str | None = Field(default=None, max_length=8192)
    query: str | None = Field(default=None,max_length=160)
    no_matches: bool = False

class Order(BaseModel):
    nonce: str = Field(pattern=r"^[a-f0-9]{32}$")
    mode: str = Field(pattern=r"^(all|selected|single|album|retry)$")
    keys: list[str] = Field(default_factory=list,max_length=100)
    job: str | None = Field(default=None,max_length=32)
    album: str | None = Field(default=None,max_length=130)
    preview: bool = True

async def identify(track, *, local=False, default_album=None):
    if not track:
        return None
    local_id = track.get("id") if local else None
    yandex = external_catalog.yandex_track_id(track) if not local else (
        (await database.get_local_yandex_recording_ids([local_id])).get(local_id)
    )
    if yandex and not local:
        local_id = (await database.get_catalog_local_recording_ids([yandex])).get(yandex)
    if not local and track.get("provider") == "library":
        raw_id, _, _ = str(track.get("source_id","")).partition(":")
        if raw_id.isdecimal():
            return await identify(await database.get_track_by_id(int(raw_id),approved_only=True),local=True)
    release = default_album or (track.get("release") if not local else None)
    if not release and local_id:
        candidate = await database.get_confirmed_track_release(local_id)
        if candidate:
            rid = candidate["album_id"]
            found = await database.get_artist_album(candidate["artist"],rid)
            if found:
                release = {"id":rid,"title":found.get("title"),"source":found["source"]}
    album_key = album = None
    if isinstance(release,dict):
        src, rid = str(release.get("source") or ""),str(release.get("id") or "")
        if src in ("yandex","vk") and re.fullmatch(r"[a-z0-9:_-]{1,120}",rid):
            album_key, album = f"{src}/{rid}",release.get("title")
    cover = f"/api/cover/{local_id}" if local_id else None
    result = {
        "key": f"yandex:{yandex}" if yandex else (
            f"local:{local_id}" if local else ("external:" + external_playback.recording_key(track))),
        "artist":track.get("artist"),"title":track.get("title"),"version":track.get("version"),
        "album":album,"album_key":album_key,"cover":cover,"local_id":local_id,"duration":track.get("duration"),
        "revision":external_playback._recording_revision(track) if not local else None,
    }
    return result if KEY.fullmatch(result["key"]) else None

async def write_event(user_id, token, kind, track, *, local=False):
    if not beta.enabled() or not token or not demand.TOKEN.fullmatch(token):
        return
    observed_at = time.time()
    try:
        if recording := await identify(track,local=local):
            available = None
            if kind == "play":
                try:
                    available = await has_local_copy(recording, track if local else None)
                except (OSError, sqlite3.Error):
                    # An unavailable status check is not evidence that the file is absent.
                    LOG.warning("Tide demand local status unavailable")
            await asyncio.to_thread(lambda: demand.configured().event(user_id,token,kind,recording,
                                    now=observed_at,local_at_play=available))
    except Exception as exc:
        # Demand telemetry must never prevent playback/history; log only the exception type.
        LOG.warning("Tide demand event not recorded: %s",type(exc).__name__)

def observe_failure(row):
    if row.get("outcome") in _FAILURES and len(failure_tasks)<32:
        task=asyncio.create_task(record_failure(0,row))
        failure_tasks.add(task)
        task.add_done_callback(failure_tasks.discard)


async def record_failure(user_id, row):
    if not beta.enabled() or row.get("outcome") not in _FAILURES:
        return
    try:
        if key := row.get("recording_key"):
            if demand.REV.fullmatch(key):
                saved = await external_playback.saved(key)
                if saved and saved["recording"]:
                    import json
                    return await write_event(user_id,row["id"],"failure",json.loads(saved["recording"]))
        if track_id := row.get("track_id"):
            local = await database.get_track_by_id(track_id,approved_only=True)
            await write_event(user_id,row["id"],"failure",local,local=True)
    except Exception as exc:
        LOG.warning("Tide demand failure not recorded: %s",type(exc).__name__)

def _catalog_key(row):
    key = row["key"]
    if key.startswith("external:"):
        return key.split(":",1)[1]
    if key.startswith("yandex:"):
        return external_playback.recording_key({"provider":"yandex","source_id":key.split(":",1)[1]})
    return None

async def approved_local_file(row, track=None):
    if not row.get("local_id"):
        return False
    if not track:
        track = await database.get_track_by_id(row["local_id"],approved_only=True)
    file_path = track and track.get("file_path")
    return bool(file_path and not library_blocked(track)
                and await asyncio.to_thread(demand.readable_local_file, file_path))


async def has_local_copy(row, track=None):
    if await approved_local_file(row, track):
        return True
    cache = demand.durable_cache()
    if not cache or not row.get("revision"):
        return False
    key = _catalog_key(row)
    if key:
        saved = await external_playback.saved(key)
        if saved and saved["moderated"]:
            return False
    return await asyncio.to_thread(demand.durable_ready,cache,row["revision"],row.get("duration"))


async def eligibility(row, *, report_io=None):
    if await approved_local_file(row):
        return {"reason":"already_local","bytes":0}
    key = _catalog_key(row)
    if key:
        saved = await external_playback.saved(key)
        if saved and saved["moderated"]:
            return {"reason":"manual_choice","bytes":0}
    cache = demand.durable_cache()
    if not cache:
        return {"reason":"licensed_store_off","bytes":0}
    revision, duration = row.get("revision"),row.get("duration")
    def authorized_file():
        match = demand.license_master(cache,revision,duration)
        return match, bool(match and cache.ready(revision, match))
    if report_io is not None:
        # Keep full first-time licensed file verification away from Play's pool
        # of requests. Unchanged files use the cache's verified fingerprints.
        async with report_io:
            match, ready = await asyncio.to_thread(authorized_file)
    else:
        match, ready = await asyncio.to_thread(authorized_file)
    if ready:
        return {"reason":"already_local","bytes":0}
    return {"reason":None,"bytes":match.size} if match else {"reason":"not_authorized","bytes":0}

async def missing_top(store, first_page, period, sort, now):
    """Apply the current local-file predicate before choosing up to 100 rows."""
    selected = []
    offset = 0
    page = first_page
    seen = set()
    work, licensed_io = rank_pool()
    while page and len(selected) < demand.LIMIT:
        async def inspect(row):
            async with work:
                return await eligibility(row, report_io=licensed_io)
        for start in range(0,len(page),8):
            batch=[]
            for row in page[start:start+8]:
                if row["key"] not in seen:
                    seen.add(row["key"])
                    batch.append(row)
            specs = await asyncio.gather(*(inspect(row) for row in batch))
            for row,spec in zip(batch,specs):
                if spec["reason"] != "already_local":
                    selected.append({**row, **spec, "rank": len(selected)+1})
                    if len(selected)==demand.LIMIT:
                        break
            if len(selected)==demand.LIMIT:
                break
        if len(page) < demand.LIMIT or len(selected)==demand.LIMIT:
            break
        offset += len(page)
        page = await asyncio.to_thread(store.rank_page, period, sort, offset=offset, now=now)
    states = await asyncio.to_thread(store.recent_job_states, [row["key"] for row in selected])
    for row in selected:
        row.pop("revision",None); row.pop("local_id",None)
        row["job_state"] = states.get(row["key"])
    return selected


async def worker():
    from time import monotonic
    next_prune = 0
    while True:
        sleep = 10
        try:
            if demand.PATH.is_file():
                store = demand.configured()
                if monotonic()>next_prune:
                    await asyncio.to_thread(store.prune)
                    next_prune = monotonic()+3600
                cache = demand.durable_cache()
                if cache and not external_playback.viewport_busy():
                    if item := await asyncio.to_thread(store.claim):
                        row = await asyncio.to_thread(store.recording,item["row_key"])
                        if row:
                            spec = await eligibility(row)
                        else:
                            spec = {"reason":"not_authorized"}
                        if (not row or spec["reason"] or item["revision"] != row.get("revision")):
                            await asyncio.to_thread(store.settle,item,"skipped",spec["reason"] or "recording_changed")
                        else:
                            await asyncio.to_thread(demand.run_one,store,cache,item,external_playback.viewport_busy)
                        sleep = .8
        except Exception as exc:
            LOG.warning("Tide demand queue retained: %s",type(exc).__name__)
        await asyncio.sleep(sleep)

def install(app, *, current_user, require_tide_admin, verify_external, check_local=None):
    if check_local is not None:
        global library_blocked
        library_blocked = check_local
    @app.get("/assets/tide-demand.js",include_in_schema=False)
    async def demand_script():
        return FileResponse(Path(__file__).parent.parent/"frontend"/"tide-demand.js",
                            media_type="text/javascript",headers={"Cache-Control":"no-store"})

    @app.post("/api/tide/demand-search")
    async def search_event(event: SearchEvent,response: Response,user: dict=Depends(current_user)):
        response.headers["Cache-Control"]="private, no-store"
        if not beta.enabled():
            raise HTTPException(404)
        if event.kind=="search":
            text = event.query if event.no_matches else None
            try:
                await asyncio.to_thread(lambda: demand.configured().event(user["id"],event.session,"search",query=text))
            except (OSError,sqlite3.Error):
                pass
        elif bool(event.ticket)!=bool(event.track_id):
            track = (await verify_external(event,user,response) if event.ticket else
                     await database.get_track_by_id(event.track_id,approved_only=True))
            if event.kind=="search_match" and track:
                query=demand.safe_query(event.query)
                values={demand.safe_query(track["title"]),demand.safe_query(f'{track["artist"]} {track["title"]}')}
                if not query or query not in values:
                    return {"ok":False}
            await write_event(user["id"],event.session,event.kind,track,local=not event.ticket)
        return {"ok":True}

    @app.get("/api/admin/tide-demand",dependencies=[Depends(require_tide_admin)])
    async def demand_report(response: Response,period: str="today",sort: str="plays"):
        response.headers["Cache-Control"]="private, no-store"
        try:
            store=demand.configured()
            now=time.time()
            result=await asyncio.to_thread(store.report,period,sort,now)
        except ValueError:
            raise HTTPException(422,"Неизвестный период или сортировка.") from None
        result["tracks"] = await missing_top(store, result["tracks"], period, sort, now)
        result["job"]=await asyncio.to_thread(store.job)
        return result

    @app.post("/api/admin/tide-demand/job",dependencies=[Depends(require_tide_admin)])
    async def make_job(order: Order,response: Response):
        response.headers["Cache-Control"]="private, no-store"
        store=demand.configured()
        rows=[]
        if order.mode=="album":
            if not order.album:
                raise HTTPException(422,"Укажите релиз.")
            rows=await asyncio.to_thread(store.album_recordings,order.album)
            if not rows:
                raise HTTPException(404,"Релиз не найден.")
            # A ranked album isn't necessarily a complete roster. Fail closed unless the
            # checked project catalog contains the same complete canonical set.
            from backend.database import get_db
            src,_,album_id=order.album.partition("/")
            query = ("""SELECT DISTINCT e.yandex_track_id,e.track_id FROM artist_catalog_tracks e
                        JOIN artist_catalog_albums a USING(artist_key,album_id) WHERE e.album_id=?"""
                     if src=="yandex" else """SELECT DISTINCT NULL AS yandex_track_id,track_id
                                                FROM vk_catalog_entries WHERE album_id=?""")
            async with get_db(read_only=True) as db,db.execute(query,(album_id,)) as cur:
                checked=await cur.fetchall()
            identities=set()
            for item in checked:
                if item["yandex_track_id"] and str(item["yandex_track_id"]).isdecimal():
                    identities.add("yandex:"+str(item["yandex_track_id"]))
                elif item["track_id"]:
                    local=await database.get_track_by_id(item["track_id"],approved_only=True)
                    if parsed:=await identify(local,local=True):
                        identities.add(parsed["key"])
            row_keys={r["key"] for r in rows}
            if not identities or len(checked)!=len(identities) or not identities.issubset(row_keys):
                raise HTTPException(409,"Полный подтверждённый состав альбома пока недоступен.")
            rows=[r for r in rows if r["key"] in identities]
        else:
            keys=list(dict.fromkeys(order.keys))
            if order.mode=="retry":
                job=await asyncio.to_thread(store.job,order.job) if order.job else None
                keys=[i["row_key"] for i in job["items"] if i["state"]=="failed"] if job else []
            if not keys or (order.mode=="single" and len(keys)!=1) or any(not KEY.fullmatch(k) for k in keys):
                raise HTTPException(422,"Выберите записи.")
            for key in keys:
                if not (row:=await asyncio.to_thread(store.recording,key)):
                    raise HTTPException(409,"Рейтинг изменился. Обновите список.")
                rows.append(row)
        items=[{**r,**await eligibility(r)} for r in rows]
        tally=Counter(r["reason"] or "eligible" for r in items)
        need=sum(r["bytes"] for r in items)
        cache=demand.durable_cache()
        capacity=not need or bool(cache and await asyncio.to_thread(demand.capacity,cache,need))
        result={"counts":dict(tally),"bytes":need,"space_ok":capacity,"total":len(items)}
        if order.preview:
            return result
        if not capacity:
            raise HTTPException(409,"Недостаточно места с учётом резерва.")
        try:
            job=await asyncio.to_thread(store.enqueue,order.nonce,items)
        except RuntimeError:
            raise HTTPException(409,"Уже есть выполняющееся задание.") from None
        return result | {"job":await asyncio.to_thread(store.job,job)}

    @app.post("/api/admin/tide-demand/cancel/{job}",dependencies=[Depends(require_tide_admin)])
    async def cancel_job(job: str,response: Response):
        response.headers["Cache-Control"]="private, no-store"
        store=demand.configured()
        if not demand.TOKEN.fullmatch(job) or not await asyncio.to_thread(store.cancel,job):
            raise HTTPException(404)
        return {"job":await asyncio.to_thread(store.job,job)}
