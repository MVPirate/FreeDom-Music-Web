import asyncio
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from web_stage import bind, database

@contextmanager
def connect(path):
    con = sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=3)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()

def prepare(name="local"):
    path = bind(name)
    if path.exists():
        with connect(path) as db:
            if db.execute("SELECT version FROM web_synthetic").fetchone()[0] != 1:
                raise RuntimeError("Unexpected database")
        from web_stage.music import seed
        if name != "localmedia": seed(path)
        from web_stage.local_media import initialize
        initialize(path)
        return path
    asyncio.run(database.init_db())
    with connect(path) as db:
        db.executescript("""
        CREATE TABLE web_synthetic(version INTEGER);
        CREATE TABLE web_access(uid INTEGER PRIMARY KEY, blocked INTEGER, tester INTEGER,
          admin INTEGER, consent INTEGER, eq TEXT);
        CREATE TABLE web_login(state TEXT PRIMARY KEY, browser TEXT, nonce TEXT, verifier TEXT, expiry INTEGER);
        CREATE TABLE web_sessions(hash TEXT PRIMARY KEY, sid TEXT UNIQUE, uid INTEGER, expires INTEGER, created INTEGER, photo TEXT);
        CREATE INDEX web_owner ON web_sessions(uid, expires);
        CREATE TABLE IF NOT EXISTS beta_admission(telegram_id INTEGER PRIMARY KEY, requested_at REAL NOT NULL, admitted_at REAL);
        """)
        now = datetime.now(timezone.utc)
        for i, label in enumerate(["Мира","Лев","Ия","Макс","Ян","Лика","Олег","Лина","Алекс"],1):
            tid = 890000000000+i
            expiry = now+timedelta(days=-2 if i==3 else 45)
            db.execute("INSERT INTO users(id,telegram_id,username,is_premium,premium_expires_at) VALUES(?,?,?,?,?)",
                       (i,tid,label,i in (2,3,6,7,8),expiry.isoformat() if i in (2,3,4,6,7,8) else None))
            if i!=5:
                db.execute("INSERT INTO beta_admission VALUES(?,1,1)", (tid,))
            db.execute("INSERT INTO web_access VALUES(?,?,?,?,?,NULL)",(i,i==6,i==8,i==9,i==8))
            if name == "localmedia":
                continue
            db.execute("INSERT INTO user_playlists(user_id,title) VALUES(?,?)",(i,"По вечернему городу" if i%2 else "Ночные маршруты"))
            db.execute("INSERT INTO tracks(id,title,artist,status) VALUES(?,?,?, 'approved')",(i,"Горизонт" if i%2 else "Линии света","Студия 0"+str(i)))
            db.execute("INSERT INTO likes(user_id,track_id) VALUES(?,?)",(i,i))
        db.execute("INSERT INTO web_synthetic VALUES(1)")
    from web_stage.music import seed
    if name != "localmedia": seed(path)
    from web_stage.local_media import initialize
    initialize(path)
    return path

if __name__ == "__main__":
    print(prepare())
