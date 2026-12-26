"""Opt-in state-based personalized profile; independent of candidate/rank implementation."""
from __future__ import annotations

from collections import defaultdict
import math
from . import wave_v2_rank as rank

MAX_PROFILE_EVENTS = 800
DAY = 86400
# Explicit preferences are state, not additive clicks.
LIBRARY = {"like": 3.0, "favorite": 3.0, "artist_seed": 2.8,
           "import_preference": 2.4, "add_to_playlist": 1.2, "save": 1.2}
PROFILE_HALF_LIFE = {"long": 60*DAY, "short": 7*DAY, "session": 3*3600, "daypart": 21*DAY}
TECHNICAL = {"playback_error", "buffering_error", "source_unavailable", "network_offline",
             "audio_version_complaint", "error", "unavailable", "timeout", "technical"}
LISTENS = {"playback_progress", "playback_finished", "playback_paused", "playback_stopped",
           "playback_seek", "manual_previous", "manual_next", "automatic_next", "app_closed",
           "context_changed", "legacy_listen", "early_skip", "late_skip", "progress", "complete"}

def _key(row):
    return str(row.get("recording_id") or "")

def _time(row, now):
    return min(now, max(0., rank._number(row.get("occurred_at"), now)))

def _serial(row, now):
    return (_time(row, now), int(rank._number(row.get("seq"))))

def latest_action(rows, now):
    """Client order wins within its own session; server arrival orders distinct sessions."""
    by_session = defaultdict(list)
    for row in rows:
        by_session[str(row.get("session_id") or "")].append(row)
    winners = []
    for group in by_session.values():
        # Legacy events do not have a client order. For mixed clients retain
        # server arrival order rather than inventing timestamps.
        if len(group) > 1 and all(type(r.get("client_order")) is int for r in group):
            winners.append(max(group,key=lambda r:(r["client_order"],_serial(r,now))))
        else:
            winners.append(max(group,key=lambda r:_serial(r,now)))
    return max(winners,key=lambda r:_serial(r,now)) if winners else None

def _listening_weight(event):
    kind=event.get("type")
    if event.get("technical") or event.get("offline_eligible") is False or kind in TECHNICAL:
        return 0.,False
    if str(event.get("reason") or "") in {"network","timeout","unavailable","decode","buffering","source_unavailable","playback_error","buffering_error"}:
        return 0.,False
    if kind == "legacy_listen":
        return .32,True
    played=max(0.,rank._number(event.get("played_ms")))
    duration=max(0.,rank._number(event.get("duration_ms")))
    fraction=min(1.,played/duration) if duration else 0.
    if kind in {"early_skip","late_skip"} and event.get("reason") == "user":
        # A late skip after substantial listening retains a small positive signal;
        # early skips are weak, repeated independent attempts matter gradually.
        if played >= 1000 and played < min(15000,duration*.15 if duration else 15000):
            return -.35,False
        if fraction >= .55 or played >= 45000:
            return .22,True
        if played >= 1000:
            return -.10,False
        return 0.,False
    if kind not in LISTENS or played < 1000:
        return 0.,False
    if kind in {"playback_finished","complete"} and fraction >= .85:
        value=1.30
    elif played >= 45000 and fraction >= .5:
        value=.72
    elif played >= 45000:
        value=.38
    elif played >= 15000:
        value=.18
    else:
        return 0.,False
    if event.get("replay") and value > 0:
        value+=.32
    return value,True

def build_profile(evidence, *, embeddings=None, now, session_id=None,hour=None):
    """One current explicit state per recording, bounded attempts, independent taste lanes."""
    profile=rank.TasteProfile(); embeddings=embeddings or {}
    hour=int(now//3600 if hour is None else hour)%24
    rows=list(evidence)[:MAX_PROFILE_EVENTS]
    library=defaultdict(list); reactions=defaultdict(list)
    attempts=defaultdict(list); aliases=defaultdict(set); seed_artists={}
    seen=set()
    for row in rows:
        key=_key(row); kind=row.get("type")
        if kind == "artist_seed":
            for artist in rank._artists(row): seed_artists[artist]=row
            continue
        if not key: continue
        aliases[key].update(str(k) for k in row.get("aliases",()) if k)
        if row.get("raw_recording_id"): aliases[key].add(str(row["raw_recording_id"]))
        eid=row.get("event_id") or (("seq",row["seq"]) if row.get("seq") is not None else None)
        if eid is not None:
            if eid in seen: continue
            seen.add(eid)
        if kind in {"dislike","remove_dislike"}:
            reactions[key].append(row); continue
        if kind in LIBRARY or kind in {"unlike","remove_from_playlist"}:
            library[key].append(row); continue
        if kind in LISTENS or kind in TECHNICAL:
            attempt=(key,row.get("impression_id"),row.get("attempt_id"))
            if not row.get("attempt_id") and kind=="legacy_listen":
                attempt=(key,"legacy",int(_time(row,now)//300))
            attempts[attempt].append(row)
    samples={}
    def contribute(row,key,weight,artist_factor=1.,recency=False):
        ts=_time(row,now); age=max(0.,now-ts)
        if recency and key:
            profile.last_heard[key]=max(ts,profile.last_heard.get(key,0.))
        if not weight:return
        long=math.exp2(-age/PROFILE_HALF_LIFE["long"])
        if key:profile.tracks[key]+=weight*long
        artists=rank._artists(row)
        for a in artists:
            w=weight*artist_factor/len(artists)
            profile.artists[a]+=w*long
            profile.short[a]+=w*math.exp2(-age/PROFILE_HALF_LIFE["short"])
            if session_id is not None and row.get("session_id")==session_id:
                profile.session[a]+=w*math.exp2(-age/PROFILE_HALF_LIFE["session"])
            when=row.get("local_hour")
            # No invented local-hour value for old history or library state.
            if type(when) is int and 0<=when<=23 and min((hour-when)%24,(when-hour)%24)<=2:
                profile.daypart[a]+=w*math.exp2(-age/PROFILE_HALF_LIFE["daypart"])
        if weight>0 and key:
            # Same audio version contributes at most one weighted sample. A
            # later stronger event changes only its weight, not its vector.
            previous=samples.get(key)
            if previous is not None:
                if weight*long>previous[1]: samples[key]=(previous[0],weight*long)
            else:
                vector=rank._vec(embeddings.get(key))
                if vector: samples[key]=(vector,weight*long)
    for a,row in seed_artists.items():
        # Selected artists provide immediate non-CLAP cold-start context; one seed per artist.
        contribute({**row,"artist":None,"artists":[a]},None,LIBRARY["artist_seed"])
    for key,group in library.items():
        # Durable local likes/memberships, if available, are the only authority
        # for local state. Telemetry-only explicit actions are collapsed by type.
        durable=[r for r in group if r.get("library_state")]
        if durable:
            winner=max(durable,key=lambda r:(LIBRARY.get(r["type"],0),_serial(r,now)))
        else:
            likes=latest_action([r for r in group if r["type"] in {"like","favorite","unlike"}],now)
            playlists=latest_action([r for r in group if r["type"] in {"add_to_playlist","save","remove_from_playlist"}],now)
            imports=latest_action([r for r in group if r["type"]=="import_preference"],now)
            candidates=[r for r in (likes,playlists,imports) if r is not None and r["type"] in LIBRARY]
            winner=max(candidates,key=lambda r:(LIBRARY[r["type"]],_serial(r,now))) if candidates else None
        if winner: contribute(winner,key,LIBRARY.get(winner["type"],0))
    per_track_skip=defaultdict(int)
    # A technical interruption invalidates the attempt even when its progress
    # and user-next arrive before the error. Technical attempts never train taste.
    ordered=sorted(attempts.values(),key=lambda g:max(_serial(r,now) for r in g),reverse=True)
    for group in ordered:
        if any(r.get("technical") or r.get("offline_eligible") is False or r.get("type") in TECHNICAL for r in group):continue
        row=max(group,key=lambda r:(rank._number(r.get("played_ms")),r.get("type") in {"playback_finished","early_skip","late_skip"},_serial(r,now)))
        key=_key(row); weight,heard=_listening_weight(row)
        if weight<0:
            # At most 5 independent negative attempts per recording; artist
            # effects attenuated so an accidental skip cannot erase its taste.
            if per_track_skip[key]>=5:continue
            per_track_skip[key]+=1
        contribute(row,key,weight,artist_factor=.25 if weight<0 else 1.,recency=heard)
    for key,group in reactions.items():
        row=latest_action(group,now)
        if row and row.get("type")=="dislike":
            profile.blocked.add(key)
            contribute(row,key,-3.0,artist_factor=.40)
            samples.pop(key,None)
    # A deliberate dislike must suppress all currently known aliases; alias
    # copies do not contribute additional taste or cluster votes.
    for key,keys in aliases.items():
        if key in profile.blocked:profile.blocked.update(keys)
        for alias in keys:
            if alias==key:continue
            if key in profile.tracks:profile.tracks[alias]=profile.tracks[key]
            if key in profile.last_heard:profile.last_heard[alias]=profile.last_heard[key]
    profile.clusters=rank._weighted_centroids(sorted(samples.values(),key=lambda p:p[1],reverse=True))
    return profile
