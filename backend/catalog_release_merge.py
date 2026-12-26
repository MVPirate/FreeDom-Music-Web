"""Combine confirmed release metadata with previously validated local files.

This is display/catalog merging only. Playback admission and source policy remain
in the existing API flow.
"""


def merge_verified_release(local, live):
    """Use only the exact, already validated upstream release and recording IDs."""
    release_id = str(local["album_id"])
    if str(live["album_id"]) != release_id or live.get("source") != "yandex_live":
        raise ValueError("Wrong release identity")
    rows = {}
    for row in local["tracks"]:
        key = (row["disc"], row["position"], str(row["yandex_track_id"]))
        rows[key] = row
    merged = []
    for item in live["tracks"]:
        recording = item["external"]
        source_id = str(recording["source_id"])
        identity = (item["disc"], item["position"], source_id)
        if (recording.get("provider") != "yandex" or
                str((recording.get("release") or {}).get("id")) != release_id):
            raise ValueError("Wrong release track identity")
        # Never guess an audio match by position, duration or title.
        row = rows.get(identity)
        merged.append({
            **(row or {"id": None, "file_path": None}),
            "disc": item["disc"], "position": item["position"], "title": item["title"],
            "artist": item["artist"], "duration_ms": item.get("duration_ms"),
            "yandex_track_id": source_id,
        })
    if not merged:
        raise ValueError("Empty verified release")
    return {**local, "cover_url": live.get("cover_url") or local.get("cover_url"),
            "tracks": merged, "track_count": len(merged)}
