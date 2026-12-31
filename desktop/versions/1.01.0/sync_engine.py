"""Background sync coordinator. The worker never uses the GUI thread's database handle."""
import json
import os
import re
import threading
import time
import uuid

from PySide6.QtCore import QObject, QTimer, Signal
from sqlcipher3 import dbapi2 as sqlite3
from cryptography.exceptions import InvalidTag

import sync_records as records
from sync_transport import Drive, Folder, MAX_BYTES, VaultError, authorize, decrypt, encode, encrypt, unlock


def exchange(db, remote, key, cancel):
    """Network I/O happens outside SQLite transactions. Commit a cursor only after a whole page."""
    device = records.get(db, 'device')
    changed = False
    unreadable = False
    pages = (remote.updates(records.get(db, 'cursor')) if isinstance(remote, Drive)
             else [(remote.list_files(), '')])
    for items, cursor in pages:
        for item in items:
            if cancel.is_set():
                return changed
            tag, ident, version = item['name'], item['id'], item['version']
            if not re.fullmatch('cn1-[0-9a-f]{32}-[0-9a-f]{32}', tag) or tag.startswith('cn1-'+device+'-'):
                continue
            if db.execute('SELECT 1 FROM sync_files WHERE id=? AND version=?', (ident, version)).fetchone():
                continue
            try:
                obj = json.loads(decrypt(key, remote.read(ident), tag))
            except (InvalidTag, ValueError):
                unreadable = True
                continue
            if cancel.is_set():
                return changed
            with db:
                db.execute("BEGIN IMMEDIATE")
                records.flush(db)
                changed |= records.apply_record(db, obj)
                db.execute('INSERT OR REPLACE INTO sync_files VALUES(?,?)', (ident, version))
        if not unreadable and cursor:
            with db:
                records.put(db, 'cursor', cursor)
    # A bounded upload pass prevents a large first import from starving incoming changes.
    with db:
        db.execute("BEGIN IMMEDIATE")
        records.flush(db)
        keys = db.execute("SELECT k FROM sync_rows WHERE dirty=1 ORDER BY k LIMIT 64").fetchall()
    for (k,) in keys:
        if cancel.is_set():
            break
        with db:
            db.execute("BEGIN IMMEDIATE")
            records.flush(db)
            row = db.execute("SELECT clocks,remote FROM sync_rows WHERE k=?", (k,)).fetchone()
            data = records.snapshot(db, k, json.loads(row[0]))
            if data is None:
                # Local retention removed the payload. It must not become a propagated delete.
                db.execute("UPDATE sync_rows SET dirty=0 WHERE k=?", (k,))
                continue
            name, ident = json.loads(row[1]) if row[1] else ('cn1-'+device+'-'+uuid.uuid4().hex, None)
            if not row[1]:
                db.execute('UPDATE sync_rows SET remote=? WHERE k=?', (json.dumps([name,None]),k))
        payload = encrypt(key, encode(data), name)
        if len(payload) > MAX_BYTES:
            raise VaultError('large')
        if cancel.is_set():
            break
        file_id = remote.write(name, payload, ident)
        with db:
            # Updates made during upload stay in sync_pending until the next pass.
            db.execute('UPDATE sync_rows SET remote=?,dirty=0 WHERE k=? AND clocks=?',
                       (json.dumps([name, file_id]), k, row[0]))
    if unreadable:
        raise InvalidTag
    return changed


class SyncEngine(QObject):
    statusChanged = Signal()
    completed = Signal(object)

    def __init__(self, shelf, path, protect, set_key):
        super().__init__(shelf)
        self.shelf, self.path = shelf, path
        self.protect, self.set_key = protect, set_key
        self.busy = False
        self.cancel = threading.Event()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.start)
        self.completed.connect(self.finish)
        self.settings = None
        self.errors = 0
        self.status = '尚未连接'
        self.last = ''
        if path.exists():
            try:
                self.settings = json.loads(protect(path.read_bytes(), decrypt=True))
                self.status = '等待同步'
                self.timer.start(2500)
            except (ValueError, OSError):
                self.status = '请重新连接'

    def save(self, config):
        """Keep tokens and derived keys outside the database, scoped to this Windows user."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        temp.write_bytes(self.protect(encode(config)))
        os.replace(temp, self.path)

    def stop_current(self):
        self.cancel.set()
        self.status = '同步已取消'
        self.statusChanged.emit()

    def disconnect(self):
        self.timer.stop()
        self.cancel.set()
        self.path.unlink(missing_ok=True)
        self.settings = None
        self.last = ''
        self.status = '尚未连接'
        self.statusChanged.emit()

    def start(self, setup=None):
        if self.busy or (not self.settings and not setup):
            return
        self.timer.stop()
        self.busy = True
        self.cancel = threading.Event()
        self.status = '正在连接…' if setup else '正在同步…'
        self.statusChanged.emit()
        store = self.shelf.store
        threading.Thread(target=self.worker, args=(store.path, store.key, self.settings,
                                                  setup, self.cancel), daemon=True).start()

    def worker(self, path, local_key, config, setup, cancel):
        result = {}
        pairing = bool(setup)
        db = None
        try:
            if setup:
                method, location, password, create = setup
                if create:
                    db = sqlite3.connect(path, timeout=5)
                    self.set_key(db, local_key)
                    if (db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_meta'").fetchone()
                            and records.get(db,'vault')):
                        raise VaultError('account')
                    db.close()
                    db = None
                config = {'method': method}
                if method == 'drive':
                    config['auth'] = authorize(location)
                else:
                    config['path'] = location
            remote = Drive(config['auth']) if config['method'] == 'drive' else Folder(config['path'])
            if cancel.is_set():
                return
            if setup:
                if create and config['method'] == 'folder' and any(remote.path.iterdir()):
                    raise VaultError('notempty')
                key, vault = unlock(remote, password=password, create=create)
                config.update(key=key.hex(), vault=vault)
                del password, setup
            else:
                key, vault = unlock(remote, key=bytes.fromhex(config['key']))
                if vault != config['vault']:
                    raise VaultError('conflict')
            if cancel.is_set():
                return
            db = sqlite3.connect(path, timeout=5)
            self.set_key(db, local_key)
            initialized = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_meta'").fetchone()
            if not initialized or not records.get(db,'vault'):
                if not pairing:
                    raise VaultError('auth')
                records.install(db)
            if records.get(db, 'vault') not in ('', vault):
                raise VaultError('account')
            with db:
                if not records.get(db,'vault'):
                    records.put(db, 'vault', vault)
            # Return pairing details even when a transfer is interrupted.
            result['config'] = config
            before = db.total_changes
            try:
                result['changed'] = exchange(db, remote, key, cancel)
            finally:
                if db.total_changes > before and 'changed' not in result:
                    result['changed'] = True
            result['more'] = bool(db.execute("SELECT 1 FROM sync_rows WHERE dirty=1 UNION ALL "
                                             "SELECT 1 FROM sync_pending LIMIT 1").fetchone())
        except InvalidTag:
            result['error'] = '同步密码错误或数据已损坏'
        except VaultError as exc:
            result['error'] = {'notempty':'文件夹内已有其他文件，请选择空文件夹。', 'missing':'找不到同步空间', 'conflict':'同步空间冲突',
                               'large':'记录过大', 'auth':'请重新连接',
                               'account':'本机已配对其他同步空间'}.get(str(exc), '同步失败')
        except Exception as exc:
            # Never expose clipboard data, callback URLs or tokens in a notification.
            result['error'] = '请重新连接' if type(exc).__name__ == 'RefreshError' else '同步失败'
            if db is not None:
                result['changed'] = True
        finally:
            if db is not None:
                db.close()
            try:
                self.completed.emit(result)
            except RuntimeError:
                pass

    def refresh_shelf(self):
        shelf = self.shelf
        shelf.store.prune()
        if shelf.board_id and not any(b['id'] == shelf.board_id for b in shelf.store.boards()):
            shelf.board_id = None
        shelf.refresh_tabs()
        shelf.refresh_preserving_view()

    def finish(self, result):
        self.busy = False
        if self.cancel.is_set():
            if result.get('changed'):
                self.refresh_shelf()
            if self.settings:
                self.timer.start(30000)
            self.statusChanged.emit()
            return
        if result.get('config'):
            self.shelf.store.sync_ready = True
        if result.get('config') and self.settings != result['config']:
            try:
                self.save(result['config'])
                self.settings = result['config']
            except OSError:
                result['error'] = '无法保存连接'
        if result.get('changed'):
            self.refresh_shelf()
        if 'error' in result:
            self.status = result['error']
            self.errors = min(self.errors + 1, 5)
        else:
            self.errors = 0
            self.last = time.strftime('%H:%M')
            completed = '已写入文件夹' if self.settings and self.settings['method'] == 'folder' else '已同步'
            self.status = '等待同步' if result.get('more') else completed
        if self.settings:
            delay = 1000 if result.get('more') else 30000 * (2 ** self.errors)
            self.timer.start(delay)
        self.statusChanged.emit()
