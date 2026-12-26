"""Owner-submitted touch diagnostics: fixed schema, short retention, no user text."""
import json
import math
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

BUILD = "tide-bonus-avatar-20261221"
MAX_BYTES = 96 * 1024
MAX_GESTURES = 100
KEEP = 12
TTL = 24 * 3600
ROOT = Path(__file__).resolve().parents[1] / "logs" / "touch-diagnostics"
LOCK = threading.Lock()
TARGETS = frozenset("""none other track track_cover track_title track_like track_menu wave
play_pause play_all next previous playlist album artist recent library search history likes
navigation settings admin back close modal glass overlay import section progress button editable""".split())
ACTIONS = frozenset("""play_track toggle_like open_track_menu toggle_wave toggle_play play_all
next_track prev_track open_playlist open_album open_artist open_recent open_library open_search
open_history open_likes navigate open_settings open_admin go_back close_dialog open_import open_section seek""".split())
KINDS = {"touch", "pen", "mouse", "unknown"}
PHASES = {"start", "end", "click", "cancel"}
CANCELS = {"none", "pointer_cancel", "touch_cancel", "moved", "target_removed", "prevented", "no_click", "unknown", "row_guard"}
VIEW_BOOL = {"expanded", "fullscreen"}
VIEW_NUM = set("w h vw vh vx vy scale innerH tgH tgStableH safeTop safeBottom contentTop contentBottom cssTop cssBottom scrollX scrollY".split())
GESTURE_BOOL = set("connected prevented bubbled sameNode".split())
GESTURE_NUM = set("x y upX upY ms clickMs actionMs pageX pageY upPageX upPageY vY vH vInnerH vScale vTgH vStableH vCssTop endVY endVH".split())
GESTURE_ENUM = {"kind": KINDS, "phase": PHASES, "target": TARGETS, "top": TARGETS,
                "expected": TARGETS, "action": ACTIONS, "cancel": CANCELS,
                "surface": {"home", "search", "library", "admin", "profile", "settings", "full_player", "other"}}

class InvalidReport(Exception):
    pass

class TooSoon(Exception):
    pass

def number(value):
    if type(value) not in (int, float) or not -200000 <= value <= 200000 or not math.isfinite(value):
        raise InvalidReport
    return round(value, 2)

def fixed_object(value, booleans, numbers, enums, *, rect=False):
    if type(value) is not dict:
        raise InvalidReport
    fields = booleans | numbers | set(enums) | ({"rect"} if rect else set())
    if not value.keys() <= fields:
        raise InvalidReport
    result = {}
    for key, v in value.items():
        if v is None:
            continue
        if key in booleans and type(v) is bool:
            result[key] = v
        elif key in numbers:
            result[key] = number(v)
        elif key in enums and type(v) is str and v in enums[key]:
            result[key] = v
        elif key == "rect" and type(v) is list and len(v) == 4:
            result[key] = [number(n) for n in v]
        else:
            raise InvalidReport
    return result

def decode(raw):
    if not 0 < len(raw) <= MAX_BYTES:
        raise InvalidReport
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise InvalidReport from None
    if type(value) is not dict or set(value) != {"build", "viewport", "gestures"} or value["build"] != BUILD:
        raise InvalidReport
    if type(value["gestures"]) is not list or not 1 <= len(value["gestures"]) <= MAX_GESTURES:
        raise InvalidReport
    view = fixed_object(value["viewport"], VIEW_BOOL, VIEW_NUM, {})
    gestures = [fixed_object(g, GESTURE_BOOL, GESTURE_NUM, GESTURE_ENUM, rect=True) for g in value["gestures"]]
    if any(not {"kind", "phase", "x", "y"} <= g.keys() for g in gestures):
        raise InvalidReport
    return {"build": BUILD, "viewport": view, "gestures": gestures}

def save(report, *, root=None):
    """Prune the private bounded archive on each submission; never log report bodies."""
    root = ROOT if root is None else root
    with LOCK:
        if root.exists() and (root.is_symlink() or not root.is_dir()):
            raise OSError("invalid report location")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and root.stat().st_mode & 0o077:
            raise OSError("touch report location is not private")
        now = time.time()
        files = []
        for f in root.glob("touch-*.json"):
            if f.is_symlink() or not f.is_file():
                continue
            stamp = f.stat().st_mtime
            if now - stamp >= TTL:
                f.unlink(missing_ok=True)
            else:
                files.append((stamp, f))
        files.sort(reverse=True)
        if files and now - files[0][0] < 4:
            raise TooSoon
        token = secrets.token_hex(5)
        dest = root / ("touch-" + token + ".json")
        fd, tmp = tempfile.mkstemp(prefix=".touch-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump({"received_at": int(now), **report}, out, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            os.replace(tmp, dest)
        finally:
            Path(tmp).unlink(missing_ok=True)
        for _, f in files[KEEP-1:]:
            f.unlink(missing_ok=True)
    return token
