"""Per-account change revisions and retry-safe playlist operations.

Revision is scoped to the authenticated user, not a global event counter.
No cross-account payload or device credentials are exposed.
"""
import hashlib
import hmac
import json
import secrets
import time
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
from backend.database import is_premium_active, parse_premium_expiry


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS web_account_revision(uid INTEGER PRIMARY KEY, revision INTEGER NOT NULL, library_revision INTEGER NOT NULL DEFAULT 0, history_revision INTEGER NOT NULL DEFAULT 0, account_revision INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS web_playlist_requests(
      uid INTEGER NOT NULL, operation TEXT NOT NULL, request_id TEXT NOT NULL,
      fingerprint TEXT NOT NULL, pid INTEGER NOT NULL, created REAL NOT NULL,
      PRIMARY KEY(uid,operation,request_id));
    CREATE INDEX IF NOT EXISTS web_playlist_request_age ON web_playlist_requests(uid,created);
    """)
    columns={r[1] for r in db.execute("PRAGMA table_info(web_account_revision)")}
    for col in ("library_revision","history_revision","account_revision"):
        if col not in columns:db.execute(f"ALTER TABLE web_account_revision ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    assignments = {
        'likes': 'user_id', 'web_local_likes': 'uid', 'web_local_audio': 'uid', 'web_dislikes': 'uid',
        'web_saved': 'uid', 'web_history_privacy': 'uid', 'web_plays': 'uid',
        'track_listen_history': 'user_id', 'user_playlists': 'user_id',
        'web_playlist_meta': '(SELECT user_id FROM user_playlists WHERE id={row}.pid)',
        'web_access': 'uid', 'users': 'id',
    }
    # Playlist membership mutations already bump web_playlist_meta via legacy triggers.
    for table, field in assignments.items():
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
            continue
        category='history_revision' if table in ('web_plays','track_listen_history','web_history_privacy') else 'account_revision' if table in ('web_access','users') else 'library_revision'
        for evt,row in [('INSERT','new'),('UPDATE','new'),('DELETE','old')]:
            # Account table profile edits need not produce a revision except premium state.
            on = 'UPDATE OF is_premium,premium_expires_at' if table=='users' and evt=='UPDATE' else evt
            uid = field.format(row=row) if field.startswith('(') else f'{row}.{field}'
            trigger=f"web_sync_{table}_{evt.lower()}"
            existing=db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",(trigger,)).fetchone()
            if existing and category in existing[0]:continue
            if existing:db.execute(f"DROP TRIGGER {trigger}")
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS {trigger} AFTER {on} ON {table}
            WHEN {uid} IS NOT NULL BEGIN
              INSERT INTO web_account_revision(uid,revision,{category}) VALUES({uid},1,1)
              ON CONFLICT(uid) DO UPDATE SET revision=revision+1,{category}={category}+1;
            END""")


def read_sync(db,u):
    row = db.execute("SELECT revision,library_revision,history_revision,account_revision FROM web_account_revision WHERE uid=?",(u['id'],)).fetchone()
    expiry = parse_premium_expiry(u.get('premium_expires_at'))
    return {**{k:str(row[k] if row else 0) for k in ('revision','library_revision','history_revision','account_revision')}, 'premium_active':is_premium_active(u),
            'premium_until':expiry.isoformat() if expiry else None}


_SYNC_ETAG_SECRET=secrets.token_bytes(32)


def sync_response(request,db,u):
    """Authenticated snapshot with a private, account-bound conditional tag.

    An in-memory client can retain the ETag but HTTP caches never store the
    response. Process restart deliberately invalidates all prior tags.
    Subscription expiry is included even without a database revision change.
    """
    snapshot=read_sync(db,u)
    encoded=json.dumps({"uid":u["id"],"snapshot":snapshot},sort_keys=True,
                       separators=(",",":"),ensure_ascii=True).encode("ascii")
    tag='"'+hmac.new(_SYNC_ETAG_SECRET,encoded,hashlib.sha256).hexdigest()+'"'
    headers={"ETag":tag,"Cache-Control":"private, no-store","Vary":"Cookie, Authorization"}
    supplied=request.headers.getlist("if-none-match")
    if len(supplied)==1 and supplied[0].isascii() and hmac.compare_digest(supplied[0],tag):
        return Response(status_code=304,headers=headers)
    return JSONResponse(snapshot,headers=headers)


def _fingerprint(body):
    return hashlib.sha256(body.model_dump_json(exclude={'request_id'}).encode('utf-8')).hexdigest()


def replay_playlist(db,uid,operation,body):
    if body.request_id is None:return None
    old=db.execute("SELECT fingerprint,pid FROM web_playlist_requests WHERE uid=? AND operation=? AND request_id=?",(uid,operation,body.request_id)).fetchone()
    if old:
        if old['fingerprint']!=_fingerprint(body):raise HTTPException(409,'reused_request_id')
        if not db.execute("SELECT 1 FROM user_playlists WHERE user_id=? AND id=?",(uid,old['pid'])).fetchone():
            raise HTTPException(409,'playlist_already_deleted')
        return old['pid']
    # Bounded retained idempotency keys; refuse new retry-key writes, never silently replay as new.
    if db.execute("SELECT count(*) FROM web_playlist_requests WHERE uid=?",(uid,)).fetchone()[0]>=100000:
        raise HTTPException(429,'idempotency_limit')
    return None


def save_playlist_request(db,uid,operation,body,pid):
    if body.request_id is not None:
        db.execute("INSERT INTO web_playlist_requests VALUES(?,?,?,?,?,?)",(uid,operation,body.request_id,_fingerprint(body),pid,time.time()))
