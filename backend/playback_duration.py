import os


def matching_duration_ms(legacy_ms):
    return 7000 if os.getenv("PUBLIC_BETA") == "1" else legacy_ms


def matching_duration_seconds(legacy_seconds=3):
    return matching_duration_ms(legacy_seconds * 1000) / 1000


def recording_duration_ms(recording):
    fields = recording.keys()
    exact = recording["duration_ms"] if "duration_ms" in fields else None
    seconds = recording["duration"] if "duration" in fields else None
    return exact or (seconds or 0) * 1000


def durations_match(expected_ms, observed_ms, legacy_ms=3000):
    return bool(expected_ms and observed_ms
                and abs(expected_ms - observed_ms) <= matching_duration_ms(legacy_ms))
