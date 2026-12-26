"""Recording and access rules for the closed beta playback experiment."""

import os
import re
import unicodedata

from backend import playback_source_policy
from backend.playback_duration import durations_match, recording_duration_ms


TRACKS = (('Чекист', ('ICEGERGERT', 'GUF')),
 ('Спонсор твоих проблем', ('GUF', 'A.V.G')),
 ('Ice Baby', ('GUF',)),
 ('Мутная', ('GUF',)),
 ('Константин', ('ICEGERGERT', 'GUF')),
 ('Ламбада', ('T-Fest', 'Скриптонит')),
 ('Космос', ('Скриптонит', 'Charusha')),
 ('Колизей', ('Баста', 'GUF')),
 ('Туман', ('GUF',)),
 ('Как сам', ('Баста', 'GUF')))

# Verified Yandex IDs and durations in slot order.
RECORDINGS = (
    ("158143495", 165), ("118652137", 237), None, ("42498658", 243),
    ("158143497", 123), ("48591748", 198), ("120428189", 228),
    ("150371706", 306), ("150820029", 207), ("150371707", 270),
)


def enabled(beta_enabled, telegram_id, admin_id):
    return bool(beta_enabled and admin_id and telegram_id == admin_id
                and os.getenv("BETA_PLAYBACK_LAB") == "1")


def normalized(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value or "").casefold())


def credits(value):
    aliases = {"гуф": "guf", "баста": "basta", "скриптонит": "scriptonite",
               "skriptonit": "scriptonite", "чаруша": "charusha", "тфест": "tfest",
               "айсгергерт": "icegergert"}
    parts = re.split(r"[,;&+/|×]|\s+(?:x|х|и|and|feat(?:uring)?\.?|ft\.?)\s+", value, flags=re.I)
    return {aliases.get(name, name) for part in parts if (name := normalized(part))}


def matches(track, slot):
    title, artists = TRACKS[slot]
    name = unicodedata.normalize("NFKC", track.get("title") or "").strip()
    name = re.sub(r"(?:\(\s*explicit\s*\)|\[\s*explicit\s*\]|\s+explicit)$", "", name, flags=re.I)
    guest = re.search(r"\s*[(\[]\s*(?:feat|ft)\.?\s+([^()\[\]]+)[)\]]\s*$", name, re.I)
    names = credits(track.get("artist") or "")
    if guest:
        names.update(credits(guest[1]))
        name = name[:guest.start()]
    return normalized(name) == normalized(title) and names == credits(",".join(artists))


def eligible(track, slot):
    if not 0 <= slot < len(TRACKS) or slot == 2 or not matches(track, slot):
        return False
    expected, duration = RECORDINGS[slot]
    source = str(track.get("source_id") or "")
    if playback_source_policy.excluded(track.get("provider"), source, track.get("url")):
        return False
    if track.get("provider") == "yandex" and source != expected:
        return False
    if str(track.get("yandex_track_id") or expected) != expected:
        return False
    try:
        return not track.get("duration") or durations_match(duration * 1000, recording_duration_ms(track))
    except (ValueError, TypeError):
        return False


def vps_allowed(track_id):
    return str(track_id) in os.getenv("BETA_PLAYBACK_LAB_VPS_IDS", "").replace(" ", "").split(",")
