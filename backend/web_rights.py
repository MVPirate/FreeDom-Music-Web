"""Shared plan rules. Rollout, platform support and identity are server inputs."""
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from backend.database import is_premium_active, parse_premium_expiry

FREE = set("online_playback search catalog playlists favorites history artists albums import_yandex import_vk lyrics themes wave_v1".split())
WAVE = set("wave_v2 wave_moods wave_advanced_settings clap similarity".split())
OFFLINE = set("offline_playback download_track download_playlist download_album".split())
PAID = WAVE | OFFLINE | {"equalizer"}

@dataclass(frozen=True)
class Access:
    admitted: bool
    blocked: bool = False
    admin: bool = False
    tester: bool = False
    consent: bool = False
    enabled: frozenset = frozenset({"equalizer", "playlists", "favorites"})
    platform: frozenset = frozenset(FREE | WAVE | {"equalizer"})
    closed: bool = True

def rights(user, policy, now=None):
    now = now or datetime.now(timezone.utc)
    active = is_premium_active(user, now=now)
    expiry = parse_premium_expiry(user.get("premium_expires_at"))
    eligible = {k: k in FREE or active for k in sorted(FREE | PAID)}
    available = {k: v and policy.admitted and not policy.blocked and
                 k in policy.enabled and k in policy.platform
                 for k, v in eligible.items()}
    for k in WAVE:
        available[k] &= policy.consent and (not policy.closed or policy.tester)
    for k in WAVE - {"wave_v2"}:
        available[k] &= available["wave_v2"]
    mode = "v2" if available["wave_v2"] else "v1" if available["wave_v1"] else None
    return dict(plan="premium" if active else "free", premium_active=active,
                premium_until=expiry.isoformat() if expiry else None,
                server_time=now.isoformat(), features=eligible, available=available,
                wave_mode=mode, consent=policy.consent, admin=policy.admin,
                limits={"blocked":policy.blocked,"admitted":policy.admitted})

def offline_deadline(user, policy, kind, *, content_allowed, days=30, now=None):
    now = now or datetime.now(timezone.utc)
    result = rights(user, policy, now)
    if (kind not in OFFLINE or not content_allowed or days <= 0
            or not result["available"][kind] or not result["available"]["offline_playback"]):
        return None
    expiry = parse_premium_expiry(user.get("premium_expires_at"))
    cap = now + timedelta(days=days)
    return min(cap, expiry) if expiry else cap
