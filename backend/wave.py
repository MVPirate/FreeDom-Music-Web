"""Artist relationships and ordering for My Wave."""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections import Counter, defaultdict

from backend.artist_catalog_store import metadata_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS track_listen_history (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    last_listened_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, track_id)
);
CREATE TABLE IF NOT EXISTS external_track_listen_history (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recording_key TEXT NOT NULL,
    last_listened_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, recording_key)
);
CREATE TABLE IF NOT EXISTS wave_artist_links (
    artist_id TEXT NOT NULL,
    similar_artist_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    source TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (artist_id, similar_artist_id, source)
);
CREATE TABLE IF NOT EXISTS wave_artist_refresh (
    artist_id TEXT PRIMARY KEY,
    attempted_at INTEGER NOT NULL
);
"""

EDITORIAL = {
    "friendly thug 52 ngg": {
        "kion": ("alblak 52", "2hug", "whole lotta swag"),
    },
    "баста": {
        "kion": ("гуф", "смоки мо"),
        "apple": ("гуф", "смоки мо", "centr", "птаха", "slim", "триагрутрика", "каспийский груз"),
    },
}
# Directional overrides use normalized project names. Zero excludes a link.
LINK_OVERRIDES: dict[tuple[str, str], float] = {}
ALIASES = {"guf": "гуф", "basta": "баста", "centr (центр)": "centr", "slimus": "slim",
           "noggano": "ноггано", "nintendo": "n1nt3nd0", "нинтендо": "n1nt3nd0"}
VAKULENKO_PROJECTS = {"баста", "ноггано", "n1nt3nd0"}
RECENT_SECONDS = 86400


def project_key(name: str) -> str:
    key = metadata_key(name)
    return ALIASES.get(key, key)


def order_tracks(tracks, credits, liked, saved, recent, provider_links, limit):
    projects = {
        track["id"]: tuple(dict.fromkeys(project_key(name) for name in credits[track["id"]])) or ("",)
        for track in tracks
    }
    performers = {
        track_id: frozenset("баста" if key in VAKULENKO_PROJECTS else key for key in keys)
        for track_id, keys in projects.items()
    }
    votes = Counter()
    for track_id in liked & projects.keys():
        keys = projects[track_id]
        for key in keys:
            votes[key] += 1 / len(keys)
    favorites = {key: math.log1p(value) for key, value in votes.items()}

    related = defaultdict(dict)
    for source, target, position in provider_links:
        related[source][target] = max(related[source].get(target, 0), 0.65 / (1 + 0.08 * (position - 1)))
    for source, sources in EDITORIAL.items():
        counts = Counter(target for artists in sources.values() for target in artists)
        for target, count in counts.items():
            related[source][target] = min(0.9, max(0.5, related[source].get(target, 0)) + 0.12 * count)
    for keys in projects.values():
        for source in keys:
            if source in favorites:
                for target in keys:
                    if target != source:
                        related[source].setdefault(target, 0.25)
    for (source, target), weight in LINK_OVERRIDES.items():
        related[source][target] = weight

    affinity = dict(favorites)
    for source, weight in favorites.items():
        # A long run of likes for one artist shouldn't drown out another liked artist.
        for target, similarity in related[source].items():
            affinity[target] = max(affinity.get(target, 0), min(weight, 1.6) * similarity)

    pools = defaultdict(list)
    for track in tracks:
        key = max(projects[track["id"]], key=lambda artist: affinity.get(artist, 0))
        pools[key].append(track)
    for pool in pools.values():
        pool.sort(key=lambda track: (
            track["id"] in recent or track.get("wave_id") in recent, track["id"] in saved,
            -math.log1p(max(0, track["download_count"] or 0)) - random.random(),
        ))

    queue = []
    counts = Counter()
    last_two = []
    # Keep fresh tracks ahead of listened tracks, while first trying the spacing
    # and opening limits within each pool. Relax both when the catalog is small.
    for allow_recent in (False, True):
        while len(queue) < limit and pools:
            options = []
            blocked = set().union(*last_two)
            for artist, pool in pools.items():
                best = None
                for index, track in enumerate(pool):
                    if not allow_recent and (track["id"] in recent or track.get("wave_id") in recent):
                        break
                    members = performers[track["id"]]
                    over_limit = len(queue) < 10 and any(counts[key] >= 2 for key in members)
                    too_close = bool(blocked & members)
                    relaxation = 2 if over_limit else int(too_close)
                    score = (1 + 3 * affinity.get(artist, 0)) / (1 + max(counts[key] for key in members))
                    ready = track.get("verified_source", track.get("has_file"))
                    if (best is None or relaxation < best[0] or
                            not queue and ready and (track["id"] in saved) == (best[-1]["id"] in saved)):
                        best = (relaxation, -score, random.random(), artist, index, track)
                    if relaxation == 0 and (queue or ready):
                        break
                if best:
                    options.append(best)
            if not options:
                break
            # Use related artists before general discovery when both satisfy the diversity rules.
            if not queue:
                # Prefer a verified source among artists with comparable affinity.
                best_relaxation, best_score, *_ = min(options)
                ready = [option for option in options if option[0] == best_relaxation
                         and option[1] <= best_score * 0.9
                         and option[-1].get("verified_source", option[-1].get("has_file"))]
                options = ready or options
            _, _, _, artist, index, track = min(options)
            pools[artist].pop(index)
            if not pools[artist]:
                del pools[artist]
            queue.append(track)
            members = performers[track["id"]]
            counts.update(members)
            last_two = (last_two + [members])[-2:]
    return queue


def _yandex_similar(artist_id):
    import os
    from yandex_music import Client
    from backend.yandex_metadata import client_options

    result = Client(os.getenv("YANDEX_TOKEN") or None, **client_options()).artists_similar(artist_id, timeout=10)
    if result is None:
        raise ValueError("Empty artist response")
    return list(dict.fromkeys(str(artist.id) for artist in result.similar_artists if artist.id))


def preparation_settings():
    import os

    def setting(name, default, minimum, maximum):
        try:
            return max(minimum, min(maximum, int(os.getenv(name, str(default)))))
        except ValueError:
            return default

    return {
        "candidates": setting("BETA_WAVE_CANDIDATES", 10, 1, 25),
        "links": setting("BETA_WAVE_LINKS", 3, 0, 3),
        "selectionMs": setting("BETA_WAVE_SELECTION_MS", 135000, 15000, 300000),
    }


async def refresh_artist_links():
    from backend.database import get_db

    logger = logging.getLogger(__name__)
    while True:
        artist_ids = []
        try:
            async with get_db() as conn:
                async with conn.execute("""
                    SELECT a.yandex_artist_id FROM artist_catalog_bindings a
                    LEFT JOIN wave_artist_refresh r ON r.artist_id = a.yandex_artist_id
                    WHERE COALESCE(r.attempted_at, 0) <= ?
                    ORDER BY r.attempted_at, a.yandex_artist_id LIMIT 20
                """, (int(time.time()) - RECENT_SECONDS,)) as cursor:
                    artist_ids = [str(row[0]) for row in await cursor.fetchall()]
            for artist_id in artist_ids:
                now = int(time.time())
                try:
                    targets = await asyncio.to_thread(_yandex_similar, artist_id)
                except Exception as exc:
                    logger.warning("Wave artist %s: %s", artist_id, type(exc).__name__)
                    targets = None
                async with get_db() as conn:
                    if targets is not None:
                        await conn.execute(
                            "DELETE FROM wave_artist_links WHERE artist_id = ? AND source = 'yandex'", (artist_id,),
                        )
                        await conn.executemany("""
                            INSERT INTO wave_artist_links VALUES (?, ?, ?, 'yandex', ?)
                        """, ((artist_id, target, rank, now) for rank, target in enumerate(targets, 1) if target != artist_id))
                    await conn.execute("""
                        INSERT INTO wave_artist_refresh VALUES (?, ?)
                        ON CONFLICT(artist_id) DO UPDATE SET attempted_at = excluded.attempted_at
                    """, (artist_id, now))
                    await conn.commit()
        except Exception:
            logger.exception("Could not refresh Wave artist relationships")
        await asyncio.sleep(60 if artist_ids else 900)
