"""Insert ownership journal for reversible, LIFO-only catalogue batches."""
import hashlib,json,time,secrets

KEYS={
 'artist_catalog_bindings':('artist_key',),
 'artist_catalog_albums':('artist_key','album_id'),
 'tracks':('id',),
 'web_catalog_recordings':('track_id',),
 'yandex_recordings':('source_id',),
 'artist_catalog_tracks':('artist_key','album_id','disc','position'),
 'yandex_recording_releases':('source_id','album_id'),
}

def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS web_catalog_batches(id TEXT PRIMARY KEY, digest TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, inserted INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS web_catalog_batch_rows(batch_id TEXT NOT NULL, ordinal INTEGER NOT NULL, entity TEXT NOT NULL, entity_key TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(batch_id,ordinal))""")
    db.execute("CREATE INDEX IF NOT EXISTS web_catalog_batch_order ON web_catalog_batches(created,state)")

def _where(entity):return ' AND '.join(k+'=?' for k in KEYS[entity])

def _row(db,entity,key):
    return db.execute('SELECT * FROM '+entity+' WHERE '+_where(entity),key).fetchone()

def fingerprint(row):
    if row is None:return None
    values={k:({'bytes_sha256':hashlib.sha256(v).hexdigest()} if isinstance(v,bytes) else v) for k,v in dict(row).items()}
    return hashlib.sha256(json.dumps(values,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

class Journal:
    def __init__(self,db,digest):
        self.db=db;self.id=secrets.token_urlsafe(18);self.ordinal=0
        db.execute("INSERT INTO web_catalog_batches(id,digest,created,state) VALUES(?,?,?,'committed')",(self.id,digest,time.time()))
    def record(self,entity,key):
        self.ordinal+=1
        row=_row(self.db,entity,key)
        if row is None:raise RuntimeError('catalogue journal row absent')
        self.db.execute("INSERT INTO web_catalog_batch_rows VALUES(?,?,?,?,?)",(self.id,self.ordinal,entity,json.dumps(list(key)),fingerprint(row)))
    def finish(self):
        if not self.ordinal:
            self.db.execute('DELETE FROM web_catalog_batches WHERE id=?',(self.id,));return None
        self.db.execute('UPDATE web_catalog_batches SET inserted=? WHERE id=?',(self.ordinal,self.id));return self.id


def rollback(db,batch_id):
    batch=db.execute("SELECT id,state FROM web_catalog_batches WHERE id=?",(batch_id,)).fetchone()
    if not batch:raise ValueError('unknown catalogue batch')
    if batch['state']=='rolled_back':return {'batch_id':batch_id,'removed':0,'already_rolled_back':True}
    head=db.execute("SELECT id FROM web_catalog_batches WHERE state='committed' ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
    if head is None or head[0]!=batch_id:raise ValueError('rollback latest committed catalogue batch first')
    rows=[(r['entity'],json.loads(r['entity_key']),r['fingerprint']) for r in db.execute('SELECT * FROM web_catalog_batch_rows WHERE batch_id=? ORDER BY ordinal DESC',(batch_id,))]
    # Reject any altered row, including subsequently attached audio, moderation or metadata.
    for entity,key,fp in rows:
        if fingerprint(_row(db,entity,key))!=fp:raise ValueError('catalogue row changed since import')
    # A track may be referenced by user state despite no FK declaration. Never
    # delete such references or turn an existing playlist/history into invalid data.
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    track_ids={key[0] for entity,key,_ in rows if entity=='tracks'}
    artist_names={_row(db,entity,key)['artist_name'] for entity,key,_ in rows if entity=='artist_catalog_bindings'}
    album_keys={(key[0],key[1]) for entity,key,_ in rows if entity=='artist_catalog_albums'}
    references={'likes':'track_id','playlist_tracks':'track_id','track_listen_history':'track_id','web_plays':'tid','web_dislikes':'tid','vk_catalog_entries':'track_id','yandex_import_submissions':'track_id','web_wave_rehearsal_assets':'track_id'}
    for tid in track_ids:
        for table,col in references.items():
            if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE {col}=? LIMIT 1',(tid,)).fetchone():raise ValueError('catalogue track has dependent account or catalogue data')
        if 'web_import_jobs' in tables and db.execute("SELECT 1 FROM web_import_jobs j,json_each(j.track_ids) e WHERE e.value=? LIMIT 1",(tid,)).fetchone():raise ValueError('catalogue track has import history')
    if 'web_saved' in tables:
        import base64
        for name in artist_names:
            if db.execute("SELECT 1 FROM web_saved WHERE kind='artists' AND entity=? LIMIT 1",(name,)).fetchone():raise ValueError('catalogue artist is followed')
        for key,album_id in album_keys:
            row=db.execute('SELECT artist_name FROM artist_catalog_bindings WHERE artist_key=?',(key,)).fetchone()
            if row:
                aid=base64.urlsafe_b64encode((row[0]+'\0'+album_id).encode()).decode().rstrip('=')
                if db.execute("SELECT 1 FROM web_saved WHERE kind='albums' AND entity=? LIMIT 1",(aid,)).fetchone():raise ValueError('catalogue album is saved')
    own={(entity,tuple(key)) for entity,key,_ in rows}
    # Additional release or membership relations may have appeared outside this loader.
    for entity,key,_ in rows:
        if entity=='tracks':
            for row in db.execute('SELECT artist_key,album_id,disc,position FROM artist_catalog_tracks WHERE track_id=?',key):
                if ('artist_catalog_tracks',tuple(row)) not in own:raise ValueError('catalogue track has additional release membership')
            for row in db.execute('SELECT source_id FROM yandex_recordings WHERE track_id=?',key):
                if ('yandex_recordings',tuple(row)) not in own:raise ValueError('catalogue track has additional source identity')
        if entity=='artist_catalog_albums':
            for row in db.execute('SELECT artist_key,album_id,disc,position FROM artist_catalog_tracks WHERE artist_key=? AND album_id=?',key):
                if ('artist_catalog_tracks',tuple(row)) not in own:raise ValueError('catalogue album has additional membership')
        if entity=='artist_catalog_bindings':
            for row in db.execute('SELECT artist_key,album_id FROM artist_catalog_albums WHERE artist_key=?',key):
                if ('artist_catalog_albums',tuple(row)) not in own:raise ValueError('catalogue artist has additional album')
        if entity=='yandex_recordings':
            for row in db.execute('SELECT source_id,album_id FROM yandex_recording_releases WHERE source_id=?',key):
                if ('yandex_recording_releases',tuple(row)) not in own:raise ValueError('catalogue source has additional release')
    for entity,key,_ in rows:
        if db.execute('DELETE FROM '+entity+' WHERE '+_where(entity),key).rowcount!=1:raise RuntimeError('catalogue rollback changed unexpectedly')
    db.execute("UPDATE web_catalog_batches SET state='rolled_back' WHERE id=?",(batch_id,))
    return {'batch_id':batch_id,'removed':len(rows),'already_rolled_back':False}
