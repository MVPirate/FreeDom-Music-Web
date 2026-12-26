"""Private beta favorites. Visits never populate this table."""
from backend.database import get_db


async def favorites(user_id, album=None):
    async with get_db() as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS tide_album_likes (
            user_id INTEGER NOT NULL, provider TEXT NOT NULL, id TEXT NOT NULL,
            source TEXT NOT NULL, title TEXT NOT NULL, artist TEXT NOT NULL,
            external INTEGER NOT NULL, UNIQUE(user_id,provider,id))""")
        if album is not None:
            key = (user_id, "vk" if album.source == "vk" else "yandex", album.id)
            if album.liked:
                await db.execute("""INSERT OR IGNORE INTO tide_album_likes
                    (user_id,provider,id,source,title,artist,external) VALUES (?,?,?,?,?,?,?)""",
                    (*key, album.source, album.title, album.artist, int(album.external)))
            else:
                await db.execute("DELETE FROM tide_album_likes WHERE user_id=? AND provider=? AND id=?", key)
        await db.commit()
        async with db.execute("""SELECT id,source,title,artist,external FROM tide_album_likes
                                 WHERE user_id=? ORDER BY rowid DESC""", (user_id,)) as rows:
            return [dict(row) for row in await rows.fetchall()]
