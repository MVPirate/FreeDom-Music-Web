"""Wave recording identity, distinct from an audio version.

Only server-confirmed mappings (current audio binding or one-to-one catalogue
binding) and byte-identical current audio join cards. No fuzzy title merge.
No provider call, downloads, or persistence.
"""
from __future__ import annotations

import hashlib
import json
import re
from itertools import islice


_LABELS = ("recording_id", "wave_id", "playback_id", "id", "local_track_id", "saved_track_id")
_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,169}")
_NUM = re.compile(r"[1-9][0-9]{0,17}")
_PUBLIC = re.compile(r"(?:[1-9][0-9]{0,18}|[a-f0-9]{64})")
_CHUNK = 512
MAX_CARDS = 400


def _safe(v):
    if isinstance(v, bool) or v is None:
        return None
    v = str(v)
    return v if _SAFE.fullmatch(v) else None


def labels(track):
    return tuple(dict.fromkeys(x for name in _LABELS if (x := _safe(track.get(name)))))


def card_key(track):
    if "_wave_identity" in track:
        return str(track["_wave_identity"])
    return str(next(iter(labels(track)), ""))


def card_aliases(track):
    ids = track.get("_wave_aliases")
    return set(ids if isinstance(ids, (tuple, list, set)) else labels(track))


def public_aliases(track):
    return tuple(x for x in card_aliases(track) if _PUBLIC.fullmatch(x))
