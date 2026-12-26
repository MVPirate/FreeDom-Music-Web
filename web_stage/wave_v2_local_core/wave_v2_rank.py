"""Bounded deterministic Wave ranking. Audio availability is not taste evidence."""
from __future__ import annotations

import math
import random
import re
import time
from operator import mul
from collections import Counter
from dataclasses import dataclass, field
from itertools import islice
from heapq import nsmallest

from backend.wave import VAKULENKO_PROJECTS, project_key
from .wave_v2_index import RankVectorRef

MAX_CANDIDATES = 1000
MAX_EVENTS = 500
MAX_DIM = 512
DAY = 86400
EXPLICIT_NEGATIVE = {"dislike", "hide", "not_interested"}
TECHNICAL = {"error", "unavailable", "technical", "timeout", "buffering", "transport", "source_unavailable"}
POSITIVE = {"like": 3.0, "favorite": 3.0, "save": 1.8, "add_to_playlist": 1.5,
            "complete": 1.3, "completed": 1.3, "replay": 1.6, "unlike": -1.5, "legacy_listen": .32,
            "remove_from_playlist": -1.0}


def track_key(track):
    return str(next((track[k] for k in ("recording_id", "wave_id", "playback_id", "id")
                     if track.get(k) is not None and track[k] != ""), ""))


def _number(value, default=0.):
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (ValueError, TypeError, OverflowError):
        return default


def _artists(track):
    credits = track.get("artists") or track.get("artist") or track.get("performer") or ()
    if isinstance(credits, str):
        credits = re.split(r"\s*(?:[,;]|\bfeat\.?\s|\bft\.?\s|\s&\s)\s*", credits, flags=re.I)
    elif isinstance(credits, dict):
        credits = (credits,)
    elif not isinstance(credits, (tuple, list, set)):
        return frozenset()
    values = (a.get("name", "") if isinstance(a, dict) else a for a in credits)
    keys = [project_key(a) for a in values if isinstance(a, str) and a.strip()]
    return frozenset("basta-family" if key in VAKULENKO_PROJECTS else key for key in keys if key)


def _album(track):
    value = track.get("_wave_album_key") or track.get("album_id") or track.get("album_key") or track.get("album") or track.get("release")
    if isinstance(value, dict):
        value = value.get("id") or value.get("title")
    return str(value or "").casefold().strip()


def _vec(value):
    if isinstance(value,RankVectorRef):
        return value.normalized()
    return _normalize_vector_values(value)


def _normalize_vector_values(value):
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= MAX_DIM:
        return None
    vec = tuple(_number(x, math.nan) for x in value)
    if not all(map(math.isfinite, vec)):
        return None
    scale = max(map(abs, vec))
    if not scale:
        return None
    scaled = tuple(x / scale for x in vec)
    norm = math.sqrt(sum(x * x for x in scaled))
    return tuple(x / norm for x in scaled)


_sumprod = getattr(math, "sumprod", None)


def _cos(a, b):
    if not a or not b or len(a) != len(b):
        return 0.
    return _sumprod(a, b) if _sumprod else sum(map(mul, a, b))


def _weighted_centroids(samples):
    # Grow a new cluster only for recordings well outside existing centers.
    centers = []
    for vec, weight in samples:
        best = max((_cos(v, vec), i) for i, (v, _, _) in enumerate(centers)) if centers else (0., -1)
        if best[0] < .67 and len(centers) < 6:
            centers.append((vec, weight, 1))
        elif best[0] >= .50:
            i = best[1]
            old, mass, count = centers[i]
            vector = _vec([a * mass + b * weight for a, b in zip(old, vec)])
            if vector:
                centers[i] = (vector, mass + weight, count + 1)
    return tuple((v, min(1., n / 3.)) for v, _, n in centers)


@dataclass
class TasteProfile:
    tracks: Counter = field(default_factory=Counter)
    artists: Counter = field(default_factory=Counter)
    short: Counter = field(default_factory=Counter)
    session: Counter = field(default_factory=Counter)
    daypart: Counter = field(default_factory=Counter)
    last_heard: dict = field(default_factory=dict)
    blocked: set = field(default_factory=set)
    clusters: tuple = ()


def build_profile(evidence, *, tracks=None, embeddings=None, now=None, session_id=None, hour=None):
    """Use only intentional actions and actual listening; never use source failures."""
    now = time.time() if now is None else now
    hour = int(now // 3600 % 24 if hour is None else _number(hour)) % 24
    tracks, embeddings = tracks or {}, embeddings or {}
    profile = TasteProfile()
    samples = {}
    seen = set()
    explicit = set()
    negative_events = {}
    for event in islice(evidence, MAX_EVENTS):
        if not isinstance(event, dict):
            continue
        key = str(event.get("recording_id") or "")
        kind = str(event.get("type") or event.get("event_type") or "").lower()
        original_kind = kind
        kind = {"playback_progress": "progress", "playback_finished": "complete",
                "early_skip": "skip", "late_skip": "skip"}.get(kind, kind)
        reason = str(event.get("reason") or "").lower().replace("-", "_")
        if (not key or kind in TECHNICAL or
                any(token in reason for token in TECHNICAL)):
            continue
        event_id = event.get("event_id")
        if event_id and event_id in seen:
            continue
        seen.add(event_id)
        played = _number(event.get("played_ms", event.get("listened_ms")))
        ts = _number(event.get("occurred_at") or event.get("created_at") or event.get("timestamp"), now)
        if ts > 10**11:
            ts /= 1000.
        ts = min(ts, now)
        age = max(0., now - ts)
        if played >= 10000 or kind in {"complete", "completed", "legacy_listen"}:
            profile.last_heard[key] = max(ts, profile.last_heard.get(key, 0.))
        if kind in EXPLICIT_NEGATIVE or kind == "remove_dislike":
            previous_negative = negative_events.get(key)
            if previous_negative is None or ts > previous_negative[0]:
                negative_events[key] = (ts, kind != "remove_dislike")
            weight = -3. if kind != "remove_dislike" else 3.
        elif kind in {"skip", "skipped"}:
            intentional = reason in {"explicit", "user", "manual", "explicit_skip", "user_skip", "manual_skip"} or original_kind in {"early_skip", "late_skip"}
            weight = -.8 if intentional and played < 20000 else -.18 if intentional else 0.
        elif kind in {"progress", "listen", "listened"}:
            fraction = _number(event.get("listened_fraction"))
            weight = .72 if played >= 45000 and fraction >= .5 else .38 if played >= 45000 else 0.
        else:
            weight = POSITIVE.get(kind, 0.)
        if event.get("replay") and weight > 0 and kind in {"progress", "complete"}:
            weight += .32
        if not weight:
            continue
        # Prevent complete/progress repeats from giving one impression multiple votes.
        impression = event.get("impression_id")
        k2 = (key, impression, event.get("attempt_id"), "listen" if kind in {"progress", "listen", "listened", "complete", "completed"} else kind)
        if impression and k2 in explicit:
            continue
        explicit.add(k2)
        track = tracks.get(key, event)
        keys = _artists(track)
        track_decay = math.exp2(-age / (60 * DAY))
        profile.tracks[key] += weight * track_decay
        for artist in keys:
            share = weight / len(keys)
            profile.artists[artist] += share * track_decay
            profile.short[artist] += share * math.exp2(-age / (7 * DAY))
            if session_id is not None and event.get("session_id") == session_id:
                profile.session[artist] += share * math.exp2(-age / (3 * 3600))
            when = int(_number(event.get("local_hour"), ts // 3600 % 24)) % 24
            if min((hour - when) % 24, (when - hour) % 24) <= 2:
                profile.daypart[artist] += share * math.exp2(-age / (21 * DAY))
        if weight > 0 and kind != "remove_dislike":
            vector = _vec(embeddings.get(key) or event.get("embedding") or track.get("embedding"))
            if vector:
                samples[key] = (vector, max(samples.get(key, (None, 0.))[1], weight * track_decay))
    profile.blocked = {key for key, (_, active) in negative_events.items() if active}
    profile.clusters = _weighted_centroids(sorted(samples.values(), key=lambda p: p[1], reverse=True))
    return profile


@dataclass
class _Candidate:
    track: dict
    ident: str
    members: frozenset
    album: str
    vector: tuple | None
    score: float
    musical_score: float
    ready: bool
    fresh: bool
    recent: bool
    energy: float
    energy_confidence: float
    bpm: float
    bpm_confidence: float
    familiar: bool
    reasons: tuple
    features: dict | None = None
    lanes: tuple = ()
    diagnostics: dict | None = None


def _status(track, key, availability, now):
    value = availability.get(key)
    if isinstance(value, dict):
        # A stale boolean without an expiry is intentionally ignored.
        cooldown = _number(value.get("cooldown_until")) > now
        value = value.get("status")
    else:
        cooldown = value in {"cooldown", "temporarily_unavailable"}
    # An exact local file takes priority over an external failure. Historical
    # verification does not prove that a stream backing the card is still playable.
    ready = bool(track.get("has_file") or track.get("verified_source") or
                 value in {"available", "verified", "ready", "cached"})
    return ready, cooldown and not track.get("has_file")


def _audio_trait(track, key, low, high):
    # Active Wave callers supply the private server-validated container even
    # when empty. Trusted standalone rank callers can still use flat fields.
    source = track.get("_wave_traits", track)
    if not isinstance(source, dict) or isinstance(source.get(key), bool):
        return -1., 0.
    value = _number(source.get(key), -1.)
    confidence = source.get("confidence", 1. if source is track else 0.)
    if isinstance(confidence, dict):
        confidence = confidence.get(key, 0.)
    confidence = 0. if isinstance(confidence, bool) else _number(confidence)
    if not (low <= value <= high and .45 <= confidence <= 1.):
        return -1., 0.
    return value, confidence


def _mood_direction(settings):
    if "energy" in settings:
        return max(-1., min(1., _number(settings["energy"])))
    mood = settings.get("mood")
    if isinstance(mood, str):
        return {"calm": -1., "balanced": 0., "energetic": 1.}.get(mood, 0.)
    # Compatibility for callers passing an old absolute energy target.
    return max(-1., min(1., (_number(mood, .5) - .5) / .4))


def _apply_mood(pool, direction):
    """Bound a deterministic directional boost within already-eligible music.

    Center on the measured pool median so sparse tags gain no automatic
    advantage over unmeasured music. Coverage/sample size taper the effect;
    meaningful spread is required, not synthetic guesswork from loudness.
    """
    if not direction:
        return
    known = sorted(row.energy for row in pool if row.energy_confidence)
    if len(known) < 3 or known[-1] - known[0] < .05:
        return

    def quantile(p):
        at = p * (len(known) - 1)
        i = int(at)
        return known[i] + (at - i) * (known[min(i+1, len(known)-1)] - known[i])

    center = quantile(.50)
    # A quiet sample with tiny measured variation must not become an artificial
    # set of extreme moods merely because the data has a narrow distribution.
    half_spread = max(.15, (quantile(.90) - quantile(.10)) / 2)
    strength = .64 * math.sqrt(len(known) / len(pool))
    for candidate in pool:
        if not candidate.energy_confidence:
            continue
        relative = max(-1., min(1., (candidate.energy - center) / half_spread))
        adjustment = strength * direction * relative * candidate.energy_confidence
        candidate.score += adjustment
        if candidate.diagnostics is not None:
            candidate.diagnostics["mood_adjustment"] = round(adjustment, 5)
        if adjustment > .05:
            candidate.reasons += ("energy_preference",)


def _transition(candidate, previous, vector):
    energy_flow = tempo_flow = 0.
    if previous:
        energy_weight = min(candidate.energy_confidence, previous.energy_confidence)
        tempo_weight = min(candidate.bpm_confidence, previous.bpm_confidence)
        if energy_weight:
            energy_flow = .09 * energy_weight * (1. - abs(candidate.energy - previous.energy))
        if tempo_weight:
            tempo_flow = .07 * tempo_weight * (1. - min(1., abs(candidate.bpm - previous.bpm) / 55))
    return .13 * vector + energy_flow + tempo_flow - .28 * max(0., vector - .87)


def _signal(row, name, lo=0., hi=1.):
    value = row.get(name)
    if type(value) not in (int, float) or not math.isfinite(value) or not lo <= value <= hi:
        return 0.
    return float(value)


def _personal_signals(track, affinity, cluster, *, releases, popularity):
    # Only the backend's bounded bulk hydrator supplies this private container.
    row = track.get("_wave_signals")
    if not isinstance(row, dict):
        return 0., 0.
    artist_fit = max(0., min(1., affinity / 1.1))
    sound_fit = max(0., min(1., (cluster - .40) / .40))
    relevance = max(artist_fit, sound_fit)
    release = 0.
    if releases and isinstance(row.get("release_id"), str):
        recency = _signal(row, "release_recency", 0., .30)
        response = _signal(row, "release_response", -1., 1.)
        release = min(recency, recency * artist_fit * (1. + response))
    popular = 0.
    if popularity:
        # External artist-relative observations are not global chart ranks.
        ext = _signal(row, "external_popularity") * _signal(row, "external_confidence")
        if row.get("external_kind") != "chart":
            ext *= .5
        inside = _signal(row, "internal_popularity") * _signal(row, "internal_confidence")
        trend = _signal(row, "trend", -1., 1.) * _signal(row, "trend_confidence")
        popular = relevance * max(-.04, min(.18, .07 * ext + .08 * inside + .04 * trend))
    return release, popular


def _album_group(candidate, balanced):
    if not balanced:
        return (candidate.album, candidate.members)
    t=candidate.track
    confirmed=t.get("_wave_album_key") or (t.get("_wave_signals",{}).get("release_id") if isinstance(t.get("_wave_signals"),dict) else None)
    if isinstance(confirmed,str) and confirmed:
        return ("release",confirmed)
    release=t.get("release") if isinstance(t.get("release"),dict) else {}
    explicit=t.get("album_id") or t.get("album_key") or release.get("id")
    if explicit:
        return (str(release.get("source") or t.get("provider") or "local"),str(explicit))
    return (candidate.album,candidate.members)


def _lane_choice(candidate, counts, pos, targets):
    options = candidate.lanes or ("taste",)
    lane = max(options, key=lambda lane: (targets.get(lane, 0.) * (pos+1) - counts[lane],
                                          targets.get(lane, 0.), lane))
    deficit = targets.get(lane, 0.) * (pos+1) - counts[lane]
    # Soft credit only: a missing lane simply yields to other eligible music.
    return lane, .18 * max(0., min(1., deficit))


def rank_tracks(tracks, *, evidence=(), availability=None, embeddings=None, limit=30, mode="personal",
                session_id=None, seed_track=None, settings=None, now=None, explain=False, profile=None,
                capture=False, learned_model=None, exploration_counts=None, canonical_rank=False,
                balanced_lanes=False, release_signals=False, popularity_signals=False, cancel_event=None):
    """Reorder a legacy candidate list without touching metadata or issuing requests.

    Limits relax for sparse catalogs but explicit dislikes, duplicates and live cooldowns
    never relax. Discovery slots prefer unheard/unverified music if reasonably relevant.
    """
    now = time.time() if now is None else now
    availability, embeddings, settings = availability or {}, embeddings or {}, settings or {}
    if limit <= 0:
        return []
    limit = min(int(limit), 100)
    tracks = list(islice(tracks, MAX_CANDIDATES))
    if canonical_rank:
        from .wave_v2_identity import card_key, card_aliases
    else:
        card_key = track_key
        card_aliases = lambda track: {track_key(track)}
    aliases = {}
    for track in tracks:
        for label in ("recording_id", "wave_id", "playback_id", "id", "local_track_id", "saved_track_id"):
            ident = track.get(label)
            if ident is not None and ident != "":
                aliases.setdefault(str(ident), card_key(track))
        if canonical_rank:
            for label in card_aliases(track):
                aliases.setdefault(label, card_key(track))
    evidence = [dict(ev, recording_id=aliases.get(str(ev.get("recording_id") or ""),
                                                   str(ev.get("recording_id") or "")))
                for ev in islice(evidence, MAX_EVENTS) if isinstance(ev, dict)]
    if profile is None:
        profile = build_profile(evidence, tracks={card_key(t): t for t in tracks}, embeddings=embeddings,
                                now=now, session_id=session_id, hour=settings.get("local_hour"))
    seed = seed_track or {}
    seed_artist, seed_album = _artists(seed), _album(seed)
    seed_ident = card_key(seed)
    seed_aliases = card_aliases(seed)
    vector_cache = {}
    def vector_for(track, ident):
        if id(track) not in vector_cache:
            vector_cache[id(track)] = _vector_for(track,ident)
        return vector_cache[id(track)]
    def _vector_for(track, ident):
        data = embeddings.get(ident)
        if canonical_rank and data is None and "_wave_audio_pair" not in track:
            data = embeddings.get(track_key(track))
        # Annotated cards with no verified current audio pair must not inherit
        # an embedding through a stale local ID or unverified metadata.
        if canonical_rank and "_wave_audio_pair" in track:
            return _vec(data) if track["_wave_audio_pair"] and data is not None else None
        return _vec(data or track.get("embedding"))
    seed_vector = vector_for(seed, seed_ident)
    mode = str(mode).lower().replace("_", "-")
    mode = {"from-track": "track", "from-artist": "artist", "from-album": "album",
            "my-tracks": "favorites", "liked": "favorites", "forgotten-favorites": "forgotten"}.get(mode, mode)
    proximity = max(0., min(1., _number(settings.get("proximity"), .65)))
    mood_direction = _mood_direction(settings)
    novelty = max(-1., min(1., _number(settings.get("novelty"))))
    diversity = 1. + .45 * max(-1., min(1., _number(settings.get("diversity"))))
    exploration_default = (.37 if mode in {"discover", "discovery"} else .21) + .13 * novelty
    exploration = max(.10, min(.65, _number(settings.get("exploration"), exploration_default)))
    shuffle_key = str(int(now // DAY)) if mode == "daily" else f"{int(now // DAY)}:{session_id or ''}"
    rng = random.Random(shuffle_key)
    order_sensitive = canonical_rank and mode in {"track", "artist", "album"} and seed_vector is not None
    seed_similarities = {id(t):max(0.,_cos(seed_vector,vector_for(t,card_key(t))))
        for t in tracks if seed_aliases.isdisjoint(card_aliases(t))} if order_sensitive else {}
    best_seed_similarity = max(seed_similarities.values(),default=0.)
    strong_seed = order_sensitive and best_seed_similarity >= .60
    new_diagnostics = explain and (canonical_rank or balanced_lanes or release_signals or popularity_signals)
    seen, seen_recordings = set(), set()
    pool = []
    for i, track in enumerate(tracks):
        if cancel_event is not None and cancel_event.is_set():
            return []
        ident, members = card_key(track), _artists(track)
        identity_group = card_aliases(track)
        album = _album(track)
        if release_signals and isinstance(track.get("_wave_signals"),dict):
            verified_release = track["_wave_signals"].get("release_id")
            if isinstance(verified_release,str) and verified_release:
                album = verified_release
        title = project_key(str(track.get("title") or ""))
        # No fuzzy identity merging once canonical authority is enabled.
        # Distinct exact approved audio versions may share a title. Unverified
        # metadata-only cards can suppress obvious display duplicates without
        # joining recording identities or removing actual version labels.
        fingerprint = (members, title) if members and title else None
        if canonical_rank:
            fingerprint = ((members, title, _number(track.get("duration"), -1.))
                           if members and title and not track.get("_wave_audio_pair") else None)
        if not ident or not identity_group.isdisjoint(seen) or not identity_group.isdisjoint(profile.blocked):
            continue
        if canonical_rank and mode in {"track", "artist", "album"} and not identity_group.isdisjoint(seed_aliases):
            continue
        if fingerprint and fingerprint in seen_recordings:
            continue
        ready, cooldown = _status(track, ident, availability, now)
        if canonical_rank:
            for alias in identity_group:
                if alias != ident and alias in availability:
                    alt_ready, alt_cooldown = _status(track, alias, availability, now)
                    ready |= alt_ready
                    cooldown |= alt_cooldown
        if cooldown:
            continue
        seen.update(identity_group)
        if fingerprint:
            seen_recordings.add(fingerprint)
        vector = vector_for(track, ident)
        heard = max((profile.last_heard[k] for k in identity_group if k in profile.last_heard), default=None)
        recent = bool(track.get("recent")) or heard is not None and now - heard < DAY
        affinity = max((max(-1.5, min(1.5, .28 * profile.artists[a] + .22 * profile.short[a] +
                                      .22 * profile.session[a] + .07 * profile.daypart[a]))
                        for a in members), default=0.)
        # Profile may still carry older aliases; use one strongest observation,
        # not a sum which would count one recording twice.
        own_value = max((profile.tracks[k] for k in identity_group), key=lambda x: (abs(x), x), default=0.)
        own = max(-1.8, min(1.1, .34 * own_value))
        saved = bool(track.get("liked") or track.get("is_liked") or track.get("saved") or track.get("is_saved"))
        familiar = saved or own >= .3 or affinity >= .30
        prior_cap = (.18 if order_sensitive else .20 if (canonical_rank or balanced_lanes) and profile.clusters
                     else .55 if canonical_rank and (profile.artists or profile.tracks)
                     else .85 if canonical_rank else 1.25)
        prior = prior_cap / (1 + 4.5 * i / max(1, len(tracks)))
        taste_scale = .35 if strong_seed and mode == "track" else .70 if order_sensitive and mode == "track" else 1.
        score = prior + (affinity + own) * taste_scale
        cluster_scores = [(_cos(vector,v),strength) for v,strength in profile.clusters]
        cluster_cosine = max((v for v,_ in cluster_scores),default=0.)
        cluster_bonus = max((max(0.,v-.55)*strength for v,strength in cluster_scores),default=0.)*(1.10 if canonical_rank or balanced_lanes else .55)
        score += cluster_bonus * taste_scale
        score += .14 * ready - (1.5 if recent else 0.) + rng.random() * .025
        release_bonus, popularity_bonus = _personal_signals(track, affinity, cluster_cosine,
                            releases=release_signals, popularity=popularity_signals)
        if strong_seed and mode=="track":
            release_bonus *= taste_scale
            popularity_bonus *= taste_scale
        # Non-musical factors have a small combined cap, never substitute for taste.
        combined = release_bonus + popularity_bonus
        if combined>.35:
            release_bonus *= .35/combined
            popularity_bonus *= .35/combined
        score += release_bonus + popularity_bonus
        reasons = []
        if release_bonus > .005:
            reasons.append("new_release_artist_fit")
        if popularity_bonus > .005:
            reasons.append("popular_within_taste")
        similarity, seed_bonus = 0., 0.
        if familiar:
            reasons.append("familiar_music")
        if ready:
            reasons.append("audio_known")
        if recent:
            reasons.append("recently_heard")
        if mode in {"track", "artist", "album"}:
            similarity = seed_similarities[id(track)] if id(track) in seed_similarities else max(0., _cos(vector, seed_vector))
            same_artist = bool(seed_artist & members)
            confirmed_album = canonical_rank and seed.get("_wave_album_key") and track.get("_wave_album_key")==seed.get("_wave_album_key")
            same_album = bool(seed_album and album == seed_album and (confirmed_album or not seed_artist or same_artist))
            if same_artist or same_album or similarity > .65:
                reasons.append("seed_affinity")
            seed_weight = 2.0 if strong_seed and mode == "track" else 1.0 if order_sensitive else .65
            seed_bonus = proximity * (seed_weight * similarity + (.85 if same_artist else 0.) +
                                     (.65 if mode == "album" and same_album else 0.))
            # Relative guard only when good neighbors exist. It avoids allowing
            # catalogue position to substitute very distant known audio. Unknown
            # vectors and exact artist/album matches remain eligible.
            if strong_seed and mode == "track" and vector and not same_artist and similarity < max(.45,best_seed_similarity-.26):
                seed_bonus -= .45 * proximity
                reasons.append("distant_seed_sound")
            if strong_seed and similarity >= .60:
                reasons.append("seed_sound_match")
            score += seed_bonus
            if ident == seed_ident:
                continue
        elif mode in {"favorite", "favorites"}:
            score += .60 * saved + .2 * familiar
        elif mode in {"discover", "discovery"}:
            score += .32 * (not familiar)
        elif mode == "forgotten":
            score += .75 * bool(heard and now - heard > 28 * DAY)
        energy, energy_confidence = _audio_trait(track, "energy", 0., 1.)
        bpm, bpm_confidence = _audio_trait(track, "bpm", 30., 300.)
        features = None
        if capture or learned_model is not None:
            def affinity_for(weights):
                return math.tanh(max((weights[a] for a in members), default=0.))
            features = dict(long_artist_affinity=affinity_for(profile.artists),
                short_artist_affinity=affinity_for(profile.short), session_affinity=affinity_for(profile.session),
                daypart_affinity=affinity_for(profile.daypart), seed_similarity=max(-1., min(1., _cos(vector, seed_vector))),
                recording_affinity=math.tanh(own), novelty=float(heard is None and not recent),
                album_repeat=0., artist_repeat=0.)
        lanes = ["taste"]
        novel_artist = bool(members) and not any(a in profile.artists and profile.artists[a] > 0 for a in members)
        if balanced_lanes:
            fit = (affinity > .12 or cluster_cosine > .55 or similarity > .55 or
                   not (profile.artists or profile.clusters or seed_vector))
            if familiar:
                lanes.append("familiar")
            if release_bonus > .02:
                lanes.append("release")
            if novel_artist and fit:
                lanes.append("discovery")
            if popularity_bonus > .02 and fit:
                lanes.append("popular")
            if heard is None and not recent and not familiar and fit:
                lanes.append("experiment")
        diagnostics = None
        if new_diagnostics:
            diagnostics = {"clap_similarity": round(similarity,5), "seed_score": round(seed_bonus,5),
                "profile_cosine": round(cluster_cosine,5), "profile_cluster_score": round(cluster_bonus*taste_scale,5),
                "artist_long_term": round(max((.28*profile.artists[a] for a in members),default=0.),5),
                "artist_session": round(max((.22*profile.session[a] for a in members),default=0.),5),
                "artist_affinity": round(affinity*taste_scale,5), "recording_feedback": round(own*taste_scale,5),
                "negative_feedback": round(min(0.,affinity*taste_scale,own*taste_scale),5),
                "release_adjustment": round(release_bonus,5), "popularity_adjustment": round(popularity_bonus,5),
                "candidate_prior": round(prior,5), "mood_adjustment": 0.0, "verified_audio": bool(ready)}
        pool.append(_Candidate(track, ident, members, album, vector, score, score - prior - .14 * ready, ready,
                               heard is None and not recent, recent, energy, energy_confidence, bpm,
                               bpm_confidence, familiar, tuple(reasons), features, tuple(lanes), diagnostics))
    if not pool:
        return []
    _apply_mood(pool, mood_direction)

    chosen, artist_counts, album_counts = [], Counter(), Counter()
    lane_counts = Counter()
    lane_targets = {"taste": .40, "familiar": 5/30, "release": 4/30,
                    "discovery": 4/30, "popular": .10, "experiment": 2/30}
    if mode == "discover":
        lane_targets.update(taste=.28, familiar=.08, release=.04, discovery=.30, popular=.06, experiment=.24)
    elif mode in {"favorites", "forgotten"}:
        lane_targets.update(taste=.32, familiar=.40, release=.05, discovery=.08, experiment=.05)
    elif mode in {"track", "artist", "album"}:
        lane_targets.update(taste=.66, familiar=.10, release=.04, discovery=.12, popular=.05, experiment=.03)
    # Discovery compares music taste/fit without older cache-biased ordering or
    # readiness, but cannot override available evidence of a true relevance gap.
    interval = max(2, round(1 / exploration))
    bandit_used = False
    if learned_model is not None:
        from backend.wave_v2_learning import FEATURE_NAMES
    album_groups = {c.ident: _album_group(c,balanced_lanes or release_signals) for c in pool}
    for pos in range(min(limit, len(pool))):
        if cancel_event is not None and cancel_event.is_set():
            return []
        lane_choices = {}
        transition_cache = {}
        previous = chosen[-1][0] if chosen else None
        blocked_artists = set().union(*(c.members for c, _ in chosen[-2:]))
        pick_explore = (pos + 1) % interval == 0
        scored = []
        for candidate in pool:
            peak_artist = max((artist_counts[a] for a in candidate.members), default=0)
            album_key = album_groups[candidate.ident]
            album_repeat = album_counts[album_key] if candidate.album else 0
            strict = int(bool(candidate.members & blocked_artists))
            if pos < 10 and peak_artist >= 2:
                strict = 2
            duplicate_album = (previous and candidate.album and
                (album_key==album_groups[previous.ident] if balanced_lanes or release_signals else
                 candidate.album == previous.album and bool(candidate.members & previous.members)))
            if (balanced_lanes or release_signals) and album_repeat >= (3 if mode=="album" else 2):
                strict = max(strict, 2)
            diversity_penalty = diversity * (.23 * peak_artist + .16 * album_repeat + .37 * bool(duplicate_album))
            score = candidate.score - diversity_penalty
            if balanced_lanes:
                if candidate.lanes not in lane_choices:
                    lane_choices[candidate.lanes] = _lane_choice(candidate, lane_counts, pos, lane_targets)
                score += lane_choices[candidate.lanes][1]
            if candidate.features is not None:
                candidate.features["artist_repeat"] = float(bool(peak_artist))
                candidate.features["album_repeat"] = float(bool(album_repeat))
                if learned_model is not None:
                    logit = learned_model.intercept + sum(w * candidate.features[k] for w,k in zip(learned_model.weights,FEATURE_NAMES))
                    score += .12 * ((1. / (1. + math.exp(-max(-30.,min(30.,logit))))) - .5)
            scored.append((candidate.recent, strict, -score, candidate.ident, candidate))

        def transition_score(choice):
            recent, strict, negative, ident, candidate = choice
            if ident not in transition_cache:
                cosine = max(-1., min(1., _cos(candidate.vector, previous.vector))) if previous else 0.
                transition_cache[ident] = _transition(candidate, previous, cosine)
            return recent, strict, negative - transition_cache[ident], ident, candidate

        # Bound costly audio comparisons: sequence a relevance shortlist rather
        # than comparing every high-dimensional vector at every position.
        frontier = nsmallest(32, scored)
        best = min(map(transition_score, frontier))
        picked_discovery = False
        if pick_explore:
            can_explore = (v for v in scored if v[:2] == best[:2] and
                           v[-1].fresh and not v[-1].ready and
                           v[-1].musical_score >= best[-1].musical_score - .62)
            discovery = nsmallest(16, can_explore)
            if discovery:
                best = min(map(transition_score, discovery))
                picked_discovery = True
        picked_bandit = False
        if exploration_counts and pos >= 3 and not bandit_used and not picked_discovery:
            from backend.wave_v2_learning import EligibleOption
            from backend.wave_v2_learning_runtime import choose_exploration
            # One prospective trial opportunity per queue; never cross recency/spacing
            # constraints or trade away more than .08 relative sequence score.
            bandit_used = True
            same = [opt for opt in map(transition_score,frontier) if opt[:2] == best[:2]
                    and opt[2] <= best[2] + .08
                    and sum(exploration_counts.get(opt[-1].ident,(0,0))) >= 40]
            if any(opt[-1].ident == best[-1].ident for opt in same) and len(same) >= 2:
                baseline = best[-1]
                rest = {opt[-1].ident:opt for opt in same if opt[-1].ident != baseline.ident}
                def bt(opt):
                    candidate = opt[-1]
                    return EligibleOption(candidate.ident, max(0.,min(1., .5 - opt[2] / 8.)),
                                          *exploration_counts[candidate.ident])
                picked, picked_bandit = choose_exploration([bt(best), *(bt(opt) for opt in rest.values())],
                                                            enabled=True,rng=rng)
                if picked_bandit and picked in rest:
                    best = rest[picked]
        selected = best[-1]
        lane, lane_bonus = lane_choices[selected.lanes] if balanced_lanes else ("taste",0.)
        lane_counts[lane] += 1
        if selected.diagnostics is not None:
            peak_artist = max((artist_counts[a] for a in selected.members), default=0)
            album_repeat = album_counts[album_groups[selected.ident]] if selected.album else 0
            duplicate_album = (previous and selected.album and
                (album_groups[selected.ident]==album_groups[previous.ident] if balanced_lanes or release_signals else
                 selected.album == previous.album and bool(selected.members & previous.members)))
            diag = {**selected.diagnostics, "lane": lane, "lane_adjustment": round(lane_bonus,5),
                "diversity_penalty": round(diversity*(.23*peak_artist+.16*album_repeat+.37*bool(duplicate_album)),5)}
            selected.track = {**selected.track, "_wave_diagnostics": diag}
        if capture and selected.features is not None:
            selected.track = {**selected.track, "_wave_features":dict(selected.features),
                              "_wave_feature_as_of":now}
        pool = [c for c in pool if c.ident != selected.ident]
        artist_counts.update(selected.members)
        if selected.album:
            album_counts[album_groups[selected.ident]] += 1
        why = selected.reasons + (("exploration",) if picked_discovery or picked_bandit else ())
        if balanced_lanes:
            why += ("lane_" + lane,)
        chosen.append((selected, why or ("catalog_relevance",)))
    return [(c.track, why) for c, why in chosen] if explain else [c.track for c, _ in chosen]
