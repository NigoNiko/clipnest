"""Encrypted-store sync journal. SQL triggers capture changes in the writer's transaction."""
import base64
import hashlib
import re
import json
import uuid


def install(db):
    """Enable journaling only after opt-in. Existing data has lower priority than later edits."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sync_meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sync_rows(
            k TEXT PRIMARY KEY, clocks TEXT NOT NULL, dirty INTEGER NOT NULL, remote TEXT);
        CREATE TABLE IF NOT EXISTS sync_pending(
            k TEXT NOT NULL, field TEXT NOT NULL, stamp INTEGER NOT NULL, PRIMARY KEY(k,field));
        CREATE TABLE IF NOT EXISTS sync_files(id TEXT PRIMARY KEY, version TEXT NOT NULL);
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sync_meta WHERE k='device'").fetchone():
            put(db, 'device', uuid.uuid4().hex)
            put(db, 'clock', '0')
            # Preserve relative paste order while moving local ranks into the millisecond range.
            base = db.execute("SELECT COALESCE(MAX(captured_at),0)*1000 - COUNT(*) FROM clips").fetchone()[0]
            ids = db.execute("SELECT id FROM clips ORDER BY activity_order,id").fetchall()
            db.executemany("UPDATE clips SET activity_order=? WHERE id=?",
                           ((base+i, row[0]) for i, row in enumerate(ids, 1)))
            put(db, 'applying', '0')
            for row in db.execute("SELECT name FROM boards"):
                seed(db, 'b'+row[0], ['body'])
            for digest, title, board, captured in db.execute(
                    "SELECT content_hash,user_title,board_id,captured_at FROM clips WHERE kind!='files'"):
                fields = ['body'] + (['name'] if title else []) + (['folder'] if board else [])
                seed(db, 'c'+digest, fields, captured)
            put(db, 'clock', db.execute('SELECT COALESCE(MAX(captured_at),0)*1000 FROM clips').fetchone()[0])
        rules = [
            ('boards', 'INSERT', "'b'||NEW.name", 'body', '1'),
            ('boards', 'UPDATE OF color,sort_order', "'b'||NEW.name", 'body', '1'),
            ('boards', 'DELETE', "'b'||OLD.name", 'deleted', '1'),
            ('clips', 'INSERT', "'c'||NEW.content_hash", 'body', "NEW.kind!='files'"),
            ('clips', 'UPDATE OF captured_at', "'c'||NEW.content_hash", 'body', "NEW.kind!='files'"),
            ('clips', 'UPDATE OF user_title', "'c'||NEW.content_hash", 'name', "NEW.kind!='files'"),
            ('clips', 'UPDATE OF board_id,board_order', "'c'||NEW.content_hash", 'folder', "NEW.kind!='files'"),
            ('clips', 'UPDATE OF content_hash', "'c'||OLD.content_hash", 'deleted', 'NEW.content_hash!=OLD.content_hash'),
            ('clips', 'UPDATE OF content_hash', "'c'||NEW.content_hash", 'body', 'NEW.content_hash!=OLD.content_hash'),
            ('clips', 'DELETE', "'c'||OLD.content_hash", 'deleted', "OLD.kind!='files'"),
        ]
        for i, (table, op, key, field, condition) in enumerate(rules):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS sync_{i} AFTER {op} ON {table}
                WHEN ({condition}) AND (SELECT v FROM sync_meta WHERE k='applying')='0'
                BEGIN
                    UPDATE sync_meta SET v=max(CAST(v AS INTEGER)+1,
                        CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)) WHERE k='clock';
                    INSERT INTO sync_pending VALUES({key},'{field}',(SELECT v FROM sync_meta WHERE k='clock'))
                    ON CONFLICT(k,field) DO UPDATE SET stamp=excluded.stamp;
                END""")


def get(db, key):
    row = db.execute("SELECT v FROM sync_meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else ''


def put(db, key, value):
    db.execute("INSERT INTO sync_meta VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
               (key, str(value)))


def seed(db, key, fields, captured=0):
    clocks = {f: [int(captured)*1000 if f == 'body' else 1, get(db, 'device')] for f in fields}
    db.execute("INSERT INTO sync_rows VALUES(?,?,1,NULL)", (key, json.dumps(clocks)))


def state(db, key):
    row = db.execute("SELECT clocks FROM sync_rows WHERE k=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def mark(db, key, clocks, dirty):
    db.execute("""INSERT INTO sync_rows(k,clocks,dirty) VALUES(?,?,?)
                  ON CONFLICT(k) DO UPDATE SET clocks=excluded.clocks, dirty=excluded.dirty""",
               (key, json.dumps(clocks, sort_keys=True), int(dirty)))


ZERO = [0, '']


def alive(clocks):
    return clocks.get('body', ZERO) > clocks.get('deleted', ZERO)


def flush(db):
    """Fold committed local mutations into independent field clocks before *each* remote merge."""
    device = get(db, 'device')
    for key, field, stamp in db.execute("SELECT k,field,stamp FROM sync_pending ORDER BY stamp").fetchall():
        clocks = state(db, key)
        clocks[field] = [stamp, device]
        if field == 'body' and key.startswith('c'):
            row = db.execute("SELECT user_title,board_id FROM clips WHERE content_hash=?", (key[1:],)).fetchone()
            if row:
                for f, value in zip(('name','folder'), row):
                    if value and clocks.get(f, ZERO) <= clocks.get('deleted', ZERO):
                        clocks[f] = clocks[field]
        mark(db, key, clocks, True)
    db.execute("DELETE FROM sync_pending")


def snapshot(db, key, clocks):
    """Build one portable record. Local paths, settings and OAuth tokens never enter the payload."""
    obj = {'k': key, 'v': clocks}
    if not alive(clocks):
        return obj
    if key.startswith('b'):
        row = db.execute("SELECT color,sort_order FROM boards WHERE name=?", (key[1:],)).fetchone()
        if row:
            obj['data'] = list(row)
    else:
        row = db.execute("""SELECT kind,clips.title,text_data,html_data,image_data,mime_data,source,captured_at,
                            created_at,clipboard_title,user_title,boards.name,board_order
                            FROM clips LEFT JOIN boards ON boards.id=clips.board_id
                            WHERE content_hash=? AND kind!='files'""",
                         (key[1:],)).fetchone()
        if row:
            values = list(row)
            for i in (4, 5):
                values[i] = base64.b64encode(values[i] or b'').decode('ascii')
            obj['data'] = values
    return obj if 'data' in obj else None


def apply_record(db, obj):
    """Caller holds a write transaction. Remote writes cannot generate new local operations."""
    key, incoming = obj['k'], obj['v']
    if not isinstance(key, str) or len(key) < 2 or key[0] not in 'bc' or not incoming:
        raise ValueError('invalid record')
    for field, stamp in incoming.items():
        if (field not in {'body','folder','name','deleted'} or not isinstance(stamp, list)
                or len(stamp) != 2 or type(stamp[0]) is not int or not 0 <= stamp[0] < 2**62
                or not isinstance(stamp[1], str)):
            raise ValueError('invalid clock')
    if key.startswith('c') and not re.fullmatch(r'c[0-9a-f]{64}', key):
        raise ValueError('invalid identity')
    old = state(db, key)
    merged = {f: max(old.get(f, ZERO), incoming.get(f, ZERO)) for f in old.keys() | incoming.keys()}
    if merged == old:
        return False
    put(db, 'clock', max(int(get(db, 'clock')), max(t[0] for t in merged.values())))
    put(db, 'applying', 1)
    local = db.execute("SELECT dirty,remote FROM sync_rows WHERE k=?", (key,)).fetchone()
    # A device updates its own cloud copy after a remote deletion, never another device's file.
    dirty = bool(local and (local[0] or (local[1] and not alive(merged))))
    if key.startswith('b'):
        if not alive(merged):
            db.execute("UPDATE clips SET board_id=NULL,board_order=NULL WHERE board_id IN "
                       "(SELECT id FROM boards WHERE name=?)", (key[1:],))
            db.execute("DELETE FROM boards WHERE name=?", (key[1:],))
        elif merged['body'] != old.get('body'):
            color, order = obj['data']
            db.execute("""INSERT INTO boards(name,color,sort_order) VALUES(?,?,?)
                          ON CONFLICT(name) DO UPDATE SET color=excluded.color,sort_order=excluded.sort_order""",
                       (key[1:], color, order))
    elif not alive(merged):
        db.execute("DELETE FROM clips WHERE content_hash=? AND kind!='files'", (key[1:],))
    else:
        merge_clip(db, key, old, merged, obj)
    mark(db, key, merged, dirty)
    put(db, 'applying', 0)
    return True


def merge_clip(db, key, old, merged, obj):
    """Content identity follows ClipNest deduplication. Names and folder moves merge separately."""
    row = db.execute("SELECT id,user_title,board_id,board_order FROM clips WHERE content_hash=?",
                     (key[1:],)).fetchone()
    if not alive(obj['v']):
        return
    kind, title, text, html, image, mime, source, captured, created, caption, name, folder, order = obj['data']
    if kind not in {'image','link','text','markdown','color','code'}:
        raise ValueError('invalid type')
    image = base64.b64decode(image, validate=True)
    mime = base64.b64decode(mime, validate=True)
    if len(text) > 2_000_000 or len(image) > 12_000_000 or len(mime) > 45_000_000:
        raise ValueError('oversized clipboard item')
    digest = hashlib.sha256(b'\0'.join([kind.encode(), text.encode(), html.encode(), image, b'[]', mime]))
    if digest.hexdigest() != key[1:]:
        raise ValueError('content does not match identity')
    death = merged.get('deleted', ZERO)
    if merged.get('name', ZERO) <= death:
        name = None
    elif row and merged.get('name') == old.get('name'):
        name = row[1]
    board = None
    folder_state = state(db, 'b'+folder) if folder else {}
    if merged.get('folder', ZERO) <= death:
        order = None
    elif row and merged.get('folder') == old.get('folder'):
        board, order = row[2], row[3]
    elif (folder and ('deleted' not in folder_state or alive(folder_state))
          and folder_state.get('deleted', ZERO) < merged['folder']):
        # A folder can arrive after its first clip. A later board record supplies its color.
        db.execute("INSERT OR IGNORE INTO boards(name,color) VALUES(?,?)", (folder, '#4d78dc'))
        board = db.execute("SELECT id FROM boards WHERE name=?", (folder,)).fetchone()[0]
    if row:
        db.execute("UPDATE clips SET user_title=?,board_id=?,board_order=? WHERE id=?",
                   (name, board, order, row[0]))
        if merged['body'] == old.get('body'):
            return
    # Capture timestamps sort imports independently of the transport's directory listing.
    activity = int(captured) * 1000
    db.execute("""INSERT INTO clips(kind,title,text_data,html_data,image_data,mime_data,files_data,
                  content_hash,source,captured_at,created_at,clipboard_title,user_title,board_id,
                  board_order,activity_order) VALUES(?,?,?,?,?,?,'[]',?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(content_hash) DO UPDATE SET captured_at=excluded.captured_at,
                  source=excluded.source,activity_order=excluded.activity_order""",
               (kind, title, text, html, image or None,
                mime or None, key[1:], source, captured, created,
                caption, name, board, order, activity))
