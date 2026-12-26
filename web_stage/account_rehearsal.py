"""Synthetic-only rehearsal of a single canonical account service.

The rehearsal mirrors relevant bot/web table names, but opens only its own
new, separately marked synthetic databases. No production import entrypoint.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from collections import Counter

from web_stage import ROOT

SCHEMA="""
PRAGMA foreign_keys=ON;
CREATE TABLE rehearsal_marker(side TEXT NOT NULL,version INTEGER NOT NULL);
CREATE TABLE users(id INTEGER PRIMARY KEY,telegram_id INTEGER UNIQUE NOT NULL CHECK(telegram_id>0),username TEXT,is_premium INTEGER DEFAULT 0,premium_expires_at TEXT);
CREATE TABLE tracks(id INTEGER PRIMARY KEY,title TEXT NOT NULL,artist TEXT NOT NULL,duration INTEGER,status TEXT NOT NULL);
CREATE TABLE web_catalog_recordings(track_id INTEGER UNIQUE REFERENCES tracks(id),recording_id TEXT NOT NULL,version_id TEXT NOT NULL,version_label TEXT,source_id TEXT UNIQUE,fingerprint TEXT NOT NULL,UNIQUE(recording_id,version_id));
CREATE TABLE artist_catalog_bindings(artist_key TEXT PRIMARY KEY,artist_name TEXT NOT NULL);
CREATE TABLE artist_catalog_albums(artist_key TEXT REFERENCES artist_catalog_bindings(artist_key),album_id TEXT,title TEXT,PRIMARY KEY(artist_key,album_id));
CREATE TABLE likes(user_id INTEGER REFERENCES users(id),track_id INTEGER REFERENCES tracks(id),PRIMARY KEY(user_id,track_id));
CREATE TABLE web_dislikes(uid INTEGER REFERENCES users(id),tid INTEGER REFERENCES tracks(id),created REAL NOT NULL,PRIMARY KEY(uid,tid));
CREATE TABLE user_playlists(id INTEGER PRIMARY KEY,user_id INTEGER REFERENCES users(id),title TEXT NOT NULL,is_system INTEGER NOT NULL DEFAULT 0);
CREATE TABLE playlist_tracks(id INTEGER PRIMARY KEY,playlist_id INTEGER REFERENCES user_playlists(id),track_id INTEGER REFERENCES tracks(id),position INTEGER,UNIQUE(playlist_id,track_id));
CREATE TABLE web_playlist_meta(pid INTEGER PRIMARY KEY REFERENCES user_playlists(id),description TEXT NOT NULL DEFAULT '',cover TEXT,version INTEGER NOT NULL DEFAULT 0);
CREATE TABLE web_saved(uid INTEGER REFERENCES users(id),kind TEXT NOT NULL,entity TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(uid,kind,entity));
CREATE TABLE web_history_privacy(uid INTEGER PRIMARY KEY REFERENCES users(id),enabled INTEGER NOT NULL);
CREATE TABLE web_plays(uid INTEGER REFERENCES users(id),play_id TEXT NOT NULL,tid INTEGER REFERENCES tracks(id),started REAL NOT NULL,updated REAL NOT NULL,position REAL NOT NULL,duration REAL DEFAULT 0,completed INTEGER DEFAULT 0,skipped INTEGER DEFAULT 0,context TEXT NOT NULL,PRIMARY KEY(uid,play_id));
CREATE TABLE track_listen_history(user_id INTEGER REFERENCES users(id),track_id INTEGER REFERENCES tracks(id),last_listened_at INTEGER NOT NULL,PRIMARY KEY(user_id,track_id));
CREATE TABLE web_access(uid INTEGER PRIMARY KEY REFERENCES users(id),blocked INTEGER DEFAULT 0,tester INTEGER DEFAULT 0,admin INTEGER DEFAULT 0,consent INTEGER DEFAULT 0,eq TEXT);
CREATE TABLE rehearsal_import_map(kind TEXT NOT NULL,source_telegram_id INTEGER NOT NULL,source_key TEXT NOT NULL,target_uid INTEGER NOT NULL,target_key TEXT NOT NULL,fingerprint TEXT NOT NULL,PRIMARY KEY(kind,source_telegram_id,source_key));
"""
TABLES=("rehearsal_marker","users","tracks","web_catalog_recordings","artist_catalog_bindings",
        "artist_catalog_albums","likes","web_dislikes","user_playlists","playlist_tracks",
        "web_playlist_meta","web_saved","web_history_privacy","web_plays","track_listen_history",
        "web_access","rehearsal_import_map")


class RehearsalError(RuntimeError): pass


def _safe_dir(path):
    path=Path(path)
    if (not path.is_absolute() or path.resolve()!=path or not path.is_dir()
            or not path.name.startswith("freedom-account-rehearsal-")
            or path==ROOT or ROOT in path.parents or path in ROOT.parents):
        raise RehearsalError("separate dedicated synthetic rehearsal directory required")
    if os.name!="nt" and path.stat().st_mode&0o077:
        raise RehearsalError("private rehearsal directory required")
    return path


def _file(path):
    if path.resolve()!=path or not path.is_file() or path.stat().st_nlink!=1:
        raise RehearsalError("unsafe rehearsal file")
    return path


def _open(path,write=False):
    return sqlite3.connect(path.as_uri()+("?mode=rw" if write else "?mode=ro"),uri=True,timeout=5)


def _checked(path,side,write=False):
    _file(path)
    for suffix in ("-wal","-shm","-journal"):
        extra=Path(str(path)+suffix)
        if extra.exists() or extra.is_symlink():_file(extra)
    db=_open(path,write)
    db.row_factory=sqlite3.Row
    try:
        if [tuple(r) for r in db.execute("SELECT side,version FROM rehearsal_marker")]!=[(side,1)]:
            raise RehearsalError("unrecognized synthetic rehearsal marker")
        db.execute("PRAGMA foreign_keys=ON")
        return db
    except Exception:
        db.close()
        raise RehearsalError("refusing unmarked database") from None


@dataclass(frozen=True)
class Pair:
    directory: Path
    def __post_init__(self):
        object.__setattr__(self,"directory",_safe_dir(self.directory))
    @property
    def canonical(self):return self.directory/"bot.synthetic.sqlite3"
    @property
    def incoming(self):return self.directory/"web.synthetic.sqlite3"
    @property
    def backup(self):return self.directory/"bot.before.synthetic.sqlite3"
    def open(self,side,write=False):
        if side not in ("bot","web","backup"):
            raise RehearsalError("unknown rehearsal side")
        path={"bot":self.canonical,"web":self.incoming,"backup":self.backup}[side]
        return _checked(path,"bot" if side=="backup" else side,write)


def create_pair(directory):
    pair=Pair(directory)
    if any(pair.directory.iterdir()):
        raise RehearsalError("new synthetic rehearsal directory must be empty")
    for path,side in ((pair.canonical,"bot"),(pair.incoming,"web")):
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
        with closing(_open(path,True)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO rehearsal_marker VALUES(?,1)",(side,))
            db.commit()
    return pair


def _hash(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def checksum(db):
    value={}
    for table in TABLES:
        columns=len(db.execute("PRAGMA table_info("+table+")").fetchall())
        if not columns:raise RehearsalError("missing rehearsal schema")
        rows=db.execute("SELECT * FROM "+table+" ORDER BY "+",".join(str(i) for i in range(1,columns+1)))
        value[table]=[tuple(row) for row in rows]
    return _hash(value)


def integrity(db):
    return (db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
            and not db.execute("PRAGMA foreign_key_check").fetchone())


class CanonicalAccounts:
    """Rehearsal adapter: lookup takes a verified Telegram ID, never a web uid."""
    def __init__(self,pair):
        self.pair=pair
    def resolve(self,verified_telegram_id):
        if type(verified_telegram_id) is not int or not 0<verified_telegram_id<2**63:
            raise RehearsalError("verified numeric Telegram identity required")
        with closing(self.pair.open("bot")) as db:
            row=db.execute("SELECT id,telegram_id,is_premium,premium_expires_at FROM users WHERE telegram_id=?",(verified_telegram_id,)).fetchone()
            return dict(row) if row else None
    def entitlement(self,verified_telegram_id):
        from backend.web_rights import Access,rights
        user=self.resolve(verified_telegram_id)
        if user is None:return None
        # Same central plan computation as the actual web server.
        return rights(user,Access(True))


def _mapping(src,dst):
    target={(r["recording_id"],r["version_id"]):r for r in dst.execute(
        """SELECT r.*,t.status,t.title,t.artist,t.duration FROM web_catalog_recordings r JOIN tracks t ON t.id=r.track_id""")}
    mapped={}
    for r in src.execute("""SELECT r.*,t.status,t.title,t.artist,t.duration FROM web_catalog_recordings r JOIN tracks t ON t.id=r.track_id"""):
        cand=target.get((r["recording_id"],r["version_id"]))
        if (cand and cand["status"]==r["status"]=="approved" and
                all(cand[k]==r[k] for k in ("fingerprint","title","artist","duration"))):
            mapped[r["track_id"]]=cand["track_id"]
    return mapped


def _saved_entity(src,dst,kind,entity):
    try:
        if kind=="artists":name=entity;album=None
        elif kind=="albums":
            decoded=base64.urlsafe_b64decode(entity+"="*((-len(entity))%4)).decode("utf-8")
            name,album=decoded.split("\0",1)
        else:return None
        rows=src.execute("SELECT artist_key FROM artist_catalog_bindings WHERE artist_name=?",(name,)).fetchall()
        if len(rows)!=1:return None
        key=rows[0][0]
        dest=dst.execute("SELECT artist_name FROM artist_catalog_bindings WHERE artist_key=?",(key,)).fetchone()
        if dest is None:return None
        if album is None:return dest[0]
        for db in (src,dst):
            if not db.execute("SELECT 1 FROM artist_catalog_albums WHERE artist_key=? AND album_id=?",(key,album)).fetchone():return None
        return base64.urlsafe_b64encode((dest[0]+"\0"+album).encode()).decode().rstrip("=")
    except (ValueError,TypeError,UnicodeError):
        return None


def _tracks(db,pid):
    return [r[0] for r in db.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position,id",(pid,))]


def _valid_eq(value):
    try:
        if not isinstance(value,str) or len(value)>8192:return False
        obj=json.loads(value)
        def gains(v):return isinstance(v,list) and len(v)==5 and all(type(x) is int and -12<=x<=12 for x in v)
        return (set(obj)=={"enabled","gains","presets"} and type(obj["enabled"]) is bool and gains(obj["gains"])
                and isinstance(obj["presets"],dict) and len(obj["presets"])<=12 and
                all(isinstance(k,str) and 1<=len(k)<=32 and gains(v) for k,v in obj["presets"].items()))
    except (ValueError,TypeError,KeyError):
        return False


def _privacy(db,uid):
    row=db.execute("SELECT enabled FROM web_history_privacy WHERE uid=?",(uid,)).fetchone()
    return row is None or bool(row[0])


def _map_plan(src,dst):
    m=_mapping(src,dst)
    counts=Counter()
    operations=[]
    for user in src.execute("SELECT * FROM users ORDER BY id"):
        suid=user["id"]
        telegram_id=user["telegram_id"]
        if type(telegram_id) is not int or not 0<telegram_id<2**63:
            counts["invalid_identities"]+=1
            continue
        target=dst.execute("SELECT * FROM users WHERE telegram_id=?",(user["telegram_id"],)).fetchone()
        if target is None:
            counts["missing_accounts"]+=1
            continue
        uid=target["id"]
        counts["matched_accounts"]+=1
        if any(user[key]!=target[key] for key in ("is_premium","premium_expires_at")):
            counts["premium_conflicts_canonical_wins"]+=1
        a=src.execute("SELECT * FROM web_access WHERE uid=?",(suid,)).fetchone()
        b=dst.execute("SELECT * FROM web_access WHERE uid=?",(uid,)).fetchone()
        if not a or not b or a["blocked"] or b["blocked"]:
            counts["blocked_or_unadmitted"]+=1
            continue
        if a["consent"]==0 and b["consent"]!=0:
            counts["consent_opt_out"]+=1
            operations.append(("consent_off",uid))
        if a["eq"]!=b["eq"] and a["eq"] is not None:
            if b["eq"] is None and _valid_eq(a["eq"]):
                counts["preference_adds"]+=1
                operations.append(("eq",uid,a["eq"]))
            else:
                counts["preference_conflicts_canonical_wins"]+=1
        positive={r[0] for r in src.execute("SELECT track_id FROM likes WHERE user_id=?",(suid,))}
        negative={r[0] for r in src.execute("SELECT tid FROM web_dislikes WHERE uid=?",(suid,))}
        for kind,tids in (("like",positive),("dislike",negative)):
            for tid in sorted(tids):
                mapped=m.get(tid)
                if mapped is None:
                    counts["unmapped_reactions"]+=1
                    continue
                if tid in positive and tid in negative:
                    if kind=="like":counts["reaction_conflicts"]+=1
                    continue
                liked=dst.execute("SELECT 1 FROM likes WHERE user_id=? AND track_id=?",(uid,mapped)).fetchone()
                disliked=dst.execute("SELECT 1 FROM web_dislikes WHERE uid=? AND tid=?",(uid,mapped)).fetchone()
                if (kind=="like" and disliked) or (kind=="dislike" and liked):
                    counts["reaction_conflicts"]+=1
                elif (kind=="like" and liked) or (kind=="dislike" and disliked):
                    counts["reaction_duplicates"]+=1
                else:
                    counts[kind+"_adds"]+=1
                    operations.append((kind,uid,mapped))
        for p in src.execute("SELECT * FROM user_playlists WHERE user_id=? AND is_system=0 ORDER BY id",(suid,)):
            source_tracks=_tracks(src,p["id"])
            if any(t not in m for t in source_tracks):
                counts["unmapped_playlists"]+=1
                continue
            tids=[m[t] for t in source_tracks]
            meta=src.execute("SELECT description,cover FROM web_playlist_meta WHERE pid=?",(p["id"],)).fetchone()
            desc=meta["description"] if meta else ""
            if meta and meta["cover"]:counts["covers_not_transferred"]+=1
            fp=_hash([p["title"],desc,tids])
            old=dst.execute("SELECT * FROM rehearsal_import_map WHERE kind='playlist' AND source_telegram_id=? AND source_key=?",(telegram_id,str(p["id"]))).fetchone()
            if old:
                exists=dst.execute("SELECT 1 FROM user_playlists WHERE id=? AND user_id=?",(old["target_key"],uid)).fetchone()
                counts["playlist_duplicates" if old["fingerprint"]==fp and exists and old["target_uid"]==uid else "playlist_conflicts"]+=1
                continue
            equal=None
            same_title=dst.execute("SELECT id FROM user_playlists WHERE user_id=? AND title=? AND is_system=0",(uid,p["title"])).fetchall()
            for item in same_title:
                existing_meta=dst.execute("SELECT description FROM web_playlist_meta WHERE pid=?",(item[0],)).fetchone()
                if _tracks(dst,item[0])==tids and (existing_meta[0] if existing_meta else "")==desc:
                    equal=item[0];break
            if equal is not None:counts["playlist_links"]+=1
            else:
                counts["playlist_adds"]+=1
                if same_title:counts["playlist_name_conflicts"]+=1
            operations.append(("playlist",uid,telegram_id,str(p["id"]),p["title"],desc,tids,fp))
        for saved in src.execute("SELECT * FROM web_saved WHERE uid=? ORDER BY kind,entity",(suid,)):
            entity=_saved_entity(src,dst,saved["kind"],saved["entity"])
            if entity is None:
                counts["unmapped_saved"]+=1
                continue
            if dst.execute("SELECT 1 FROM web_saved WHERE uid=? AND kind=? AND entity=?",(uid,saved["kind"],entity)).fetchone():
                counts["saved_duplicates"]+=1
            else:
                counts["saved_adds"]+=1
                operations.append(("saved",uid,saved["kind"],entity,saved["created"]))
        if not _privacy(src,suid) or not _privacy(dst,uid):
            counts["history_opt_out"]+=1
            if _privacy(dst,uid):operations.append(("history_off",uid))
            continue
        for play in src.execute("SELECT * FROM web_plays WHERE uid=? ORDER BY play_id",(suid,)):
            tid=m.get(play["tid"])
            if tid is None:
                counts["unmapped_history"]+=1
                continue
            key=_hash(["web",user["telegram_id"],play["play_id"]])
            if dst.execute("SELECT 1 FROM web_plays WHERE uid=? AND play_id=?",(uid,key)).fetchone():
                counts["history_duplicates"]+=1
                continue
            vals=(uid,key,tid,play["started"],play["updated"],play["position"],play["duration"],
                  play["completed"],play["skipped"],play["context"])
            operations.append(("play",vals))
            counts["history_adds"]+=1
        for history in src.execute("SELECT * FROM track_listen_history WHERE user_id=?",(suid,)):
            tid=m.get(history["track_id"])
            if tid is not None:
                old=dst.execute("SELECT last_listened_at FROM track_listen_history WHERE user_id=? AND track_id=?",(uid,tid)).fetchone()
                if old is None or old[0]<history["last_listened_at"]:
                    operations.append(("latest",uid,tid,history["last_listened_at"]))
                    counts["history_latest_updates"]+=1
    counts["operations"]=len(operations)
    return dict(counts),operations


@dataclass(frozen=True)
class Plan:
    source_checksum: str
    target_checksum: str
    counts: dict


def dry_run(pair):
    with closing(pair.open("web")) as src,closing(pair.open("bot")) as dst:
        src.execute("BEGIN");dst.execute("BEGIN")
        if not integrity(src) or not integrity(dst):raise RehearsalError("synthetic integrity failure")
        counts,_=_map_plan(src,dst)
        return Plan(checksum(src),checksum(dst),counts)


def _apply(db,op):
    kind=op[0]
    if kind=="like":db.execute("INSERT OR IGNORE INTO likes VALUES(?,?)",op[1:])
    elif kind=="dislike":db.execute("INSERT OR IGNORE INTO web_dislikes VALUES(?,?,0)",op[1:])
    elif kind=="saved":db.execute("INSERT OR IGNORE INTO web_saved VALUES(?,?,?,?)",op[1:])
    elif kind=="consent_off":db.execute("UPDATE web_access SET consent=0 WHERE uid=?",op[1:])
    elif kind=="eq":db.execute("UPDATE web_access SET eq=? WHERE uid=? AND eq IS NULL",(op[2],op[1]))
    elif kind=="history_off":
        db.execute("INSERT INTO web_history_privacy VALUES(?,0) ON CONFLICT(uid) DO UPDATE SET enabled=0",op[1:])
    elif kind=="latest":
        db.execute("""INSERT INTO track_listen_history VALUES(?,?,?) ON CONFLICT(user_id,track_id)
                      DO UPDATE SET last_listened_at=max(last_listened_at,excluded.last_listened_at)""",op[1:])
    elif kind=="play":
        vals=op[1]
        db.execute("INSERT OR IGNORE INTO web_plays VALUES(?,?,?,?,?,?,?,?,?,?)",vals)
        db.execute("""INSERT INTO track_listen_history VALUES(?,?,?) ON CONFLICT(user_id,track_id)
                      DO UPDATE SET last_listened_at=max(last_listened_at,excluded.last_listened_at)""",
                   (vals[0],vals[2],int(vals[3])))
    elif kind=="playlist":
        _,uid,telegram_id,key,title,desc,tids,fp=op
        pid=None
        for row in db.execute("SELECT id FROM user_playlists WHERE user_id=? AND title=? AND is_system=0",(uid,title)):
            meta=db.execute("SELECT description FROM web_playlist_meta WHERE pid=?",(row[0],)).fetchone()
            if _tracks(db,row[0])==tids and (meta[0] if meta else "")==desc:
                pid=row[0];break
        if pid is None:
            name=title
            suffix=1
            while db.execute("SELECT 1 FROM user_playlists WHERE user_id=? AND title=?",(uid,name)).fetchone():
                tag=" (web)" if suffix==1 else f" (web {suffix})"
                name=title[:120-len(tag)]+tag;suffix+=1
            pid=db.execute("INSERT INTO user_playlists(user_id,title) VALUES(?,?)",(uid,name)).lastrowid
            db.execute("INSERT INTO web_playlist_meta(pid,description) VALUES(?,?)",(pid,desc))
            db.executemany("INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES(?,?,?)",
                           [(pid,t,i) for i,t in enumerate(tids)])
        db.execute("INSERT INTO rehearsal_import_map VALUES('playlist',?,?,?,?,?)",(telegram_id,key,uid,str(pid),fp))
    else:raise RehearsalError("unknown internal operation")


@dataclass(frozen=True)
class Result:
    before: str
    after: str
    source: str
    counts: dict


def backup(pair,expected):
    if pair.backup.exists():
        raise RehearsalError("do not overwrite existing synthetic backup")
    fd=os.open(pair.backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
    with closing(pair.open("bot")) as src,closing(_open(pair.backup,True)) as dst:
        src.backup(dst)
    with closing(pair.open("backup")) as db:
        if checksum(db)!=expected or not integrity(db):
            raise RehearsalError("backup checksum mismatch")


def apply(pair,plan,*,fail_after=None):
    """Checked dry-run execution; injected rollback only in this synthetic API."""
    if not isinstance(plan,Plan):
        raise RehearsalError("checked plan required")
    # A true idempotent retry is a read-only no-op and must not overwrite
    # the original rollback checkpoint. Recompute the zero-operation plan.
    if plan.counts.get("operations")==0:
        actual=dry_run(pair)
        if actual.source_checksum!=plan.source_checksum or actual.target_checksum!=plan.target_checksum or actual.counts!=plan.counts:
            raise RehearsalError("stale dry-run; no writes committed")
        return Result(plan.target_checksum,plan.target_checksum,plan.source_checksum,actual.counts)
    backup(pair,plan.target_checksum)
    with closing(pair.open("web")) as src,closing(pair.open("bot",True)) as dst:
        src.execute("BEGIN")
        dst.execute("BEGIN IMMEDIATE")
        try:
            if checksum(src)!=plan.source_checksum or checksum(dst)!=plan.target_checksum:
                raise RehearsalError("stale dry-run; no writes committed")
            counts,operations=_map_plan(src,dst)
            for i,op in enumerate(operations,1):
                _apply(dst,op)
                if fail_after==i:raise RehearsalError("injected synthetic failure")
            if not integrity(dst):raise RehearsalError("target integrity failure")
            after=checksum(dst)
            dst.commit()
        except BaseException:
            dst.rollback()
            raise
    return Result(plan.target_checksum,after,plan.source_checksum,counts)


def rollback(pair,result):
    """Restore only the exact synthetic backup, never overwriting later edits."""
    if not isinstance(result,Result):raise RehearsalError("checked result required")
    with closing(pair.open("backup")) as src,closing(pair.open("bot",True)) as dst:
        if checksum(src)!=result.before or checksum(dst)!=result.after:
            raise RehearsalError("rollback checkpoint mismatch; refusing overwrite")
        src.backup(dst)
        if checksum(dst)!=result.before or not integrity(dst):
            raise RehearsalError("restored synthetic integrity failure")
