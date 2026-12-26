"""Server-owned enrollment for the beta preparation coordinator."""

import os


def mode():
    value = os.getenv("BETA_PLAYBACK_ROLLOUT", "yanix").strip().lower()
    return value if value in {"off", "yanix", "selected", "all"} else "yanix"


def audio_buffer_enabled():
    return os.getenv("BETA_PLAYBACK_AUDIO_BUFFER", "1") == "1"


def yandex_audio_disabled():
    return os.getenv("PUBLIC_BETA") == "1" and os.getenv("BETA_YANDEX_METADATA_ONLY") == "1"


def blocked_yandex_file(track):
    return yandex_audio_disabled() and track.get("source") in {"yandex", "yandex_direct"}


def configuration(*, beta_enabled):
    selected_mode = mode() if beta_enabled else "off"

    def values(name):
        return sorted({value.strip() for value in os.getenv(name, "").split(",") if value.strip()})

    return {
        "mode": selected_mode,
        "audio_buffer": audio_buffer_enabled(),
        "recording_keys": values("BETA_PLAYBACK_ROLLOUT_RECORDINGS") if selected_mode == "selected" else [],
        "yandex_artist_ids": values("BETA_PLAYBACK_ROLLOUT_YANDEX_ARTISTS") if selected_mode == "selected" else [],
    }


def prefers_soundcloud(track, recording_key, yandex_id):
    config = configuration(beta_enabled=os.getenv("PUBLIC_BETA") == "1")
    if config["mode"] == "all":
        return True
    if config["mode"] != "selected":
        return False
    source_id = str(track.get("source_id") or "")
    keys = {"playback:" + recording_key}
    if yandex_id:
        keys.add("yandex:" + yandex_id)
    if track["provider"] == "hitmo" and (source_id := source_id.removeprefix("hitmo:/song/")).isdigit():
        keys.add("hitmo:" + source_id)
    if track["provider"] == "soundcloud":
        keys.add("soundcloud:" + source_id.lower())
    return bool(keys.intersection(config["recording_keys"])) or any(
        (artist.get("source") or track["provider"]) == "yandex"
        and str(artist.get("id")) in config["yandex_artist_ids"]
        for artist in track.get("artists") or ()
    )
