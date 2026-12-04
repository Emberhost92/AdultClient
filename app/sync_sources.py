"""Explicit private-sync inventory; no video bytes, logs or live WAL copies."""
import base64
import contextlib
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import quote, unquote
import zlib

from account_vault import Vault, atomic, canonical

JSON_FILES = ('settings.json', 'web_ui.json', 'cam.json', 'cam_library.json',
              'cam_sessions.json', 'cam_user_snapshots.json', 'cam_notifications.json',
              'custom_collections.json', 'performer_favorites.json', 'queries.json', 'global_search.json',
              'vault.json', 'custom_streams.json', 'performer_matrix.json', 'playback_history.json', 'cam_favorites.json')
ASSET_FILES = ('nm_cookies.jar',)
ASSET_DIRS = ('brand', 'cam_biographies', 'cam_covers', 'cam_profiles', 'design_assets',
              'group_logos', 'star_covers', 'source_sessions', 'addon_data', 'offline-model-images')
TABLES = {'star_data.sqlite3': ('records', 'metadata', 'cache', 'box_scenes', 'source_catalog', 'source_gallery', 'source_links'),
          'tube_consumption.sqlite3': ('videos', 'sessions', 'settings'),
          'offline-model-images.sqlite3': ('images',)}
VIDEO_SUFFIXES = {'.mp4', '.webm', '.mkv', '.mov', '.ts', '.m4v', '.avi', '.flv', '.m3u8', '.mpd'}
ASSET_SUFFIXES = {'.json', '.xml', '.txt', '.jar', '.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg', '.woff', '.woff2', '.ttf', '.otf'}
LOCAL_FIELDS = {'downloadFolder', 'download_folder', 'downloadPath', 'localPath', 'local_path',
                'filepath', 'filePath', 'outputPath', 'targetPath', 'downloadFolders', 'themeRevision', 'result_cache', 'owner', 'lease', 'leases',
                'recordingOwner', 'activeCapture', 'processId'}


def portable(value):
    if isinstance(value, dict):
        return {k: portable(v) for k, v in value.items() if k not in LOCAL_FIELDS}
    if isinstance(value, list):
        return [portable(v) for v in value]
    return value


def keep_local(old, incoming):
    if not isinstance(incoming, dict):
        return incoming
    old = old if isinstance(old, dict) else {}
    result = {k: keep_local(old.get(k), v) for k, v in incoming.items()}
    result.update({k: v for k, v in old.items() if k in LOCAL_FIELDS})
    return result


def qi(name):
    return '"' + name.replace('"', '""') + '"'


def canonical_session(value):
    if not value:
        return None
    result = dict(value)
    cookies = []
    for raw in result.get('cookies', []):
        cookie = dict(raw)
        domain = str(cookie.get('domain') or '')
        cookie.setdefault('expires', None)
        cookie.setdefault('secure', False)
        cookie.setdefault('discard', True)
        cookie.setdefault('rest', {})
        cookie.setdefault('domain_specified', bool(domain))
        cookie.setdefault('domain_initial_dot', domain.startswith('.'))
        cookie.setdefault('path_specified', True)
        cookies.append(cookie)
    result['cookies'] = sorted(cookies, key=lambda c: (c.get('domain', ''), c.get('path', '/'), c.get('name', '')))
    return result


class ProfileSources:
    def __init__(self, profile, state, lock_for=None, changed=None, throttle=None):
        self.profile = Path(profile).resolve()
        self.state = state
        self.lock_for = lock_for or (lambda name: contextlib.nullcontext())
        self.changed = changed or (lambda name, changes: None)
        self.throttle = throttle or (lambda: None)
        self.schemas = {}

    def meta(self, key, default=None):
        return self.state.meta(key, default)

    def secure_path(self, rel):
        path = (self.profile / rel).resolve()
        if not path.is_relative_to(self.profile):
            raise ValueError('Ungültiger Synchronisierungspfad.')
        return path

    def collect_files(self):
        for name in JSON_FILES:
            path = self.profile / name
            stamp = [path.stat().st_mtime_ns, path.stat().st_size] if path.exists() else None
            previous = self.meta('stamp:' + name)
            migrate_sessions = name == 'cam_sessions.json' and self.meta('session-adapter', 1) != 2
            if stamp == previous and not migrate_sessions:
                continue
            # A writer still replacing its file will be retried on the next pass.
            with self.lock_for(name):
                raw = json.loads(path.read_bytes()) if path.exists() else {}
            prefix = 'file/' + name + '/'
            entries = {}
            if not isinstance(raw, dict):
                raw = {'$root': raw}
            for key, value in raw.items():
                if key in LOCAL_FIELDS:
                    continue
                if name == 'cam_sessions.json':
                    entries[prefix + quote(key, safe='')] = canonical_session(value)
                elif isinstance(value, dict):
                    for child, payload in value.items():
                        entries[prefix + quote(key, safe='') + '/' + quote(str(child), safe='')] = portable(payload)
                    # Preserve empty sections as a distinct, non-overlapping document.
                    entries[prefix + quote(key, safe='') + '/'] = {}
                else:
                    entries[prefix + quote(key, safe='')] = portable(value)
            for key in self.state.keys(prefix):
                if key not in entries:
                    self.state.set(key, None)
            for key, value in entries.items():
                self.state.set(key, value)
            self.state.set_meta('stamp:' + name, stamp)
            if name == 'cam_sessions.json':
                self.state.set_meta('session-adapter', 2)
            self.throttle()
        jobs_path = self.profile / 'download_jobs.json'
        if jobs_path.exists():
            jobs = json.loads(jobs_path.read_bytes())
            for row in jobs if isinstance(jobs, list) else []:
                if not isinstance(row, dict) or not row.get('id'):
                    continue
                metadata = {k: row[k] for k in ('id', 'title', 'label', 'kind', 'bytes', 'total', 'created', 'updated', 'status', 'source', 'url') if k in row}
                metadata['device'] = self.meta('device')
                metadata['localUnavailable'] = True
                self.state.set('download/' + str(self.meta('device')) + '/' + quote(str(row['id']), safe=''), metadata)
        # The DPAPI envelope is deliberately decoded only in memory.
        for name in ('account_credentials.json', 'star_source_credentials.json'):
            path = self.profile / name
            stamp = [path.stat().st_mtime_ns, path.stat().st_size] if path.exists() else None
            if stamp == self.meta('stamp:' + name):
                continue
            rows = Vault(self.profile, name).read()
            prefix = 'secret/' + name + '/'
            for key in self.state.keys(prefix):
                if unquote(key[len(prefix):]) not in rows:
                    self.state.set(key, None)
            for key, value in rows.items():
                self.state.set(prefix + quote(key, safe=''), value)
            self.state.set_meta('stamp:' + name, stamp)
        for name in ASSET_FILES:
            path = self.profile / name
            stamp = [path.stat().st_mtime_ns, path.stat().st_size] if path.exists() else None
            if stamp != self.meta('stamp:' + name):
                self.state.set('asset/' + name, {'data': base64.b64encode(path.read_bytes()).decode('ascii')} if path.exists() else None)
                self.state.set_meta('stamp:' + name, stamp)
        for folder in ASSET_DIRS:
            base = self.profile / folder
            present = set()
            if base.exists():
                for path in base.rglob('*'):
                    if not path.is_file() or (path.suffix.lower() not in ASSET_SUFFIXES and not (folder == 'offline-model-images' and len(path.name) == 64 and all(c in '0123456789abcdef' for c in path.name))) or path.is_symlink():
                        continue
                    if not path.resolve().is_relative_to(self.profile):
                        continue
                    rel = path.relative_to(self.profile).as_posix()
                    key = 'asset/' + rel
                    present.add(key)
                    stamp = [path.stat().st_mtime_ns, path.stat().st_size]
                    if stamp == self.meta('stamp:' + rel):
                        continue
                    if path.stat().st_size > 128 * 1024 * 1024:
                        raise ValueError('Eine Adapterdatei ist zu groß: ' + rel)
                    if path.stat().st_size <= 4 * 1024 * 1024:
                        self.state.set(key, {'data': base64.b64encode(path.read_bytes()).decode('ascii')})
                    else:
                        parts = []
                        with path.open('rb') as handle:
                            while block := handle.read(1024 * 1024):
                                digest = hashlib.sha256(block).hexdigest()
                                self.state.set('asset-part/' + digest, {'data': base64.b64encode(block).decode('ascii')})
                                parts.append(digest)
                                self.throttle()
                        self.state.set(key, {'parts': parts, 'bytes': path.stat().st_size})
                    self.state.set_meta('stamp:' + rel, stamp)
                    self.throttle()
            for key in self.state.keys('asset/' + folder + '/'):
                if key not in present:
                    self.state.set(key, None)

    def schema(self, db, table):
        rows = db.execute('PRAGMA table_info(' + qi(table) + ')').fetchall()
        cols = [r[1] for r in rows]
        primary = [r[1] for r in sorted(rows, key=lambda r: r[5]) if r[5]]
        if not primary:
            raise ValueError('Eine Datenbanktabelle hat keinen stabilen Schlüssel: ' + table)
        return cols, primary

    def prepare_db(self, filename, create=False):
        path = self.profile / filename
        if not path.exists():
            if not create:
                return None
            if filename == 'tube_consumption.sqlite3':
                from tube_consumption import ConsumptionStore
                initialized = ConsumptionStore(self.profile)
                initialized.db.close()
            elif filename == 'offline-model-images.sqlite3':
                with contextlib.closing(sqlite3.connect(path)) as initial, initial:
                    initial.execute('CREATE TABLE images(key TEXT PRIMARY KEY,url TEXT,status TEXT,bytes INTEGER,mime TEXT)')
            else:
                return None
        db = sqlite3.connect(path, timeout=5)
        db.execute('PRAGMA busy_timeout=5000')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        schemas = {}
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS ac_sync_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT, tab TEXT NOT NULL, ident TEXT NOT NULL)')
            for table in TABLES[filename]:
                if table not in tables:
                    continue
                cols, pk = schemas[table] = self.schema(db, table)
                for operation in ('INSERT', 'UPDATE', 'DELETE'):
                    oldnew = 'old' if operation == 'DELETE' else 'new'
                    expr = 'json_array(' + ','.join(oldnew + '.' + qi(k) for k in pk) + ')'
                    name = qi('ac_sync_' + table + '_' + operation.lower())
                    db.execute('CREATE TRIGGER IF NOT EXISTS ' + name + ' AFTER ' + operation + ' ON ' + qi(table) +
                               ' BEGIN INSERT INTO ac_sync_changes(tab,ident) VALUES(' + "'" + table + "'," + expr + '); END')
                    if operation == 'UPDATE':
                        # A changed primary key needs a tombstone for the old identity as well.
                        oldexpr = 'json_array(' + ','.join('old.' + qi(k) for k in pk) + ')'
                        db.execute('CREATE TRIGGER IF NOT EXISTS ' + qi('ac_sync_' + table + '_oldkey') +
                                   ' AFTER UPDATE ON ' + qi(table) + ' WHEN ' + oldexpr + ' <> ' + expr +
                                   ' BEGIN INSERT INTO ac_sync_changes(tab,ident) VALUES(' + "'" + table + "'," + oldexpr + '); END')
        self.schemas[filename] = schemas
        return db

    @staticmethod
    def document_key(filename, table, ident):
        encoded = base64.urlsafe_b64encode(canonical(ident)).decode('ascii').rstrip('=')
        return 'db/' + filename + '/' + table + '/' + encoded

    @staticmethod
    def encode_row(cols, row):
        values, encodings = {}, {}
        for name, value in zip(cols, row):
            if name == 'payload' and value is not None:
                if isinstance(value, bytes) and value.startswith(b'AHZ1'):
                    value, encodings[name] = json.loads(zlib.decompress(value[4:])), 'ahz1'
                else:
                    try:
                        value, encodings[name] = json.loads(value), 'json'
                    except (ValueError, TypeError):
                        pass
            if isinstance(value, bytes):
                value, encodings[name] = base64.b64encode(value).decode('ascii'), 'bytes'
            values[name] = portable(value)
        return {'columns': values, 'encodings': encodings}

    @staticmethod
    def decode_row(document):
        values = dict(document['columns'])
        for name, mode in document['encodings'].items():
            if mode == 'ahz1':
                values[name] = b'AHZ1' + zlib.compress(canonical(values[name]), 3)
            elif mode == 'json':
                values[name] = canonical(values[name]).decode('utf-8')
            elif mode == 'bytes':
                values[name] = base64.b64decode(values[name], validate=True)
            else:
                raise ValueError('Unbekannte Datenbankkodierung.')
        return values

    def collect_databases(self, progress=None):
        checked = 0
        for filename in TABLES:
            db = self.prepare_db(filename)
            if db is None:
                continue
            try:
                cursor_key = 'db-cursor:' + filename
                cursor = self.meta(cursor_key)
                db.execute('BEGIN')
                high = db.execute('SELECT coalesce(max(seq),0) FROM ac_sync_changes').fetchone()[0]
                schemas = self.schemas[filename]
                if cursor is None:
                    for table, (cols, pk) in schemas.items():
                        query = db.execute('SELECT ' + ','.join(map(qi, cols)) + ' FROM ' + qi(table) + (" WHERE kind <> 'http'" if table == 'cache' else ''))
                        count = 0
                        for row in query:
                            ident = [row[cols.index(k)] for k in pk]
                            self.state.set(self.document_key(filename, table, ident), self.encode_row(cols, row))
                            count += 1
                            if count % 200 == 0:
                                if progress:
                                    progress(checked + count)
                                self.state.flush()
                                self.throttle()
                        checked += count
                else:
                    changes = db.execute('SELECT DISTINCT tab,ident FROM ac_sync_changes WHERE seq>? AND seq<=?', (cursor, high))
                    for table, raw in changes:
                        if table not in schemas:
                            continue
                        cols, pk = schemas[table]
                        ident = json.loads(raw)
                        row = db.execute('SELECT ' + ','.join(map(qi, cols)) + ' FROM ' + qi(table) + ' WHERE ' +
                                         ' AND '.join(qi(k) + '=?' for k in pk), ident).fetchone()
                        if table == 'cache' and ident[0] == 'http':
                            continue
                        self.state.set(self.document_key(filename, table, ident), self.encode_row(cols, row) if row else None)
                        checked += 1
                        if progress and checked % 200 == 0:
                            progress(checked)
                if progress:
                    progress(checked)
                db.rollback()
                self.state.set_meta(cursor_key, high)
                self.state.flush()
                # Keep the trigger journal bounded after its durable consumer checkpoint.
                with db:
                    db.execute('DELETE FROM ac_sync_changes WHERE seq<=?', (max(0, high - 10000),))
            finally:
                db.close()

    def check_unchanged(self, rel):
        path = self.secure_path(rel)
        current = [path.stat().st_mtime_ns, path.stat().st_size] if path.exists() else None
        if current != self.meta('stamp:' + rel):
            raise ValueError('Dieser lokale Bereich wurde während des Abgleichs geändert. Er wird neu eingelesen.')

    def apply(self, changes, validate=True, progress=None):
        """Called with the global import guard; each source has a rollback backup."""
        files, secrets, databases = {}, {}, {}
        completed = 0

        def finish(count):
            nonlocal completed
            completed += count
            if progress:
                progress(completed)

        iterator = changes.items_light() if hasattr(changes, "items_light") else changes.items()
        for key, value in iterator:
            kind, rest = key.split('/', 1)
            if kind == 'file':
                name = rest.split('/', 1)[0]
                if name not in JSON_FILES:
                    raise ValueError('Unbekannter Profilbereich.')
                files[name] = files.get(name, 0) + 1
            elif kind == 'secret':
                name = rest.split('/', 1)[0]
                if name not in ('account_credentials.json', 'star_source_credentials.json'):
                    raise ValueError('Unbekannter Zugangsspeicher.')
                secrets[name] = secrets.get(name, 0) + 1
            elif kind == 'db':
                filename, table, encoded = rest.split('/', 2)
                if filename not in TABLES or table not in TABLES[filename]:
                    raise ValueError('Unbekannter Datenbankbereich.')
                if hasattr(changes, 'database_rows'):
                    databases[filename] = None
                else:
                    databases.setdefault(filename, []).append((table, encoded))
            elif kind == 'asset':
                rel = rest
                if rel not in ASSET_FILES and (rel.split('/')[0] not in ASSET_DIRS or (Path(rel).suffix.lower() not in ASSET_SUFFIXES and not (rel.startswith('offline-model-images/') and len(Path(rel).name) == 64 and all(c in '0123456789abcdef' for c in Path(rel).name)))):
                    raise ValueError('Unbekannte Profildatei.')
                path = self.secure_path(rel)
                if validate:
                    self.check_unchanged(rel)
                self.state.backup_file(path)
                if value is None:
                    path.unlink(missing_ok=True)
                else:
                    if 'parts' in value:
                        blocks = []
                        for digest in value['parts']:
                            block = base64.b64decode(self.state.get('asset-part/' + digest)['data'], validate=True)
                            if hashlib.sha256(block).hexdigest() != digest:
                                raise ValueError('Ein Bildteil wurde beschädigt.')
                            blocks.append(block)
                        raw = b''.join(blocks)
                        if len(raw) != value['bytes']:
                            raise ValueError('Ein Bild ist unvollständig.')
                    else:
                        raw = base64.b64decode(value['data'], validate=True)
                    atomic(path, raw)
                self.state.set_meta('stamp:' + rel, None)
                finish(1)
        for name in files:
            with self.lock_for(name):
                path = self.profile / name
                if validate:
                    self.check_unchanged(name)
                old = json.loads(path.read_bytes()) if path.exists() else {}
                result = {}
                prefix = 'file/' + name + '/'
                for key, value in self.state.values(prefix):
                    if value is None:
                        continue
                    parts = key[len(prefix):].split('/', 1)
                    top = unquote(parts[0])
                    if len(parts) == 1:
                        result[top] = value
                    else:
                        result.setdefault(top, {})
                        if parts[1]:
                            result[top][unquote(parts[1])] = value
                self.state.backup_file(path)
                result = result['$root'] if '$root' in result else keep_local(old, result)
                if name == 'web_ui.json':
                    result['themeRevision'] = int(old.get('themeRevision') or 0) + 1
                atomic(path, canonical(result))
                self.changed(name, changes)
                self.state.set_meta('stamp:' + name, None)
                finish(files[name])
        for name in secrets:
            if validate:
                self.check_unchanged(name)
            self.state.backup_file(self.profile / name)
            prefix = 'secret/' + name + '/'
            Vault(self.profile, name).write({unquote(k[len(prefix):]): v for k, v in self.state.values(prefix) if v is not None})
            self.state.set_meta('stamp:' + name, None)
            finish(secrets[name])
        for filename, rows in databases.items():
            with self.lock_for(filename):
                db = self.prepare_db(filename, create=True)
                if db is None:
                    raise ValueError('Zieldatenbank ist noch nicht initialisiert: ' + filename)
                try:
                    high = db.execute('SELECT coalesce(max(seq),0) FROM ac_sync_changes').fetchone()[0]
                    if validate and self.meta('db-cursor:' + filename) not in (None, high):
                        raise ValueError('Die lokale Datenbank wurde während des Abgleichs geändert und wird neu eingelesen.')
                    self.state.backup_database(filename, db)
                    count = 0
                    with db:
                        selected = changes.database_rows(filename) if rows is None else iter(rows)
                        for count, (table, encoded) in enumerate(selected, 1):
                            if (count - 1) % 200 == 0:
                                if progress:
                                    progress(completed + count - 1)
                                if validate:
                                    self.throttle()
                            key = 'db/' + filename + '/' + table + '/' + encoded
                            schema = self.schemas[filename].get(table)
                            if schema is None:
                                if not validate:
                                    continue
                                raise ValueError('Eine Tabelle fehlt in der lokalen Datenbank: ' + table)
                            cols, pk = schema
                            ident = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
                            if not validate and hasattr(changes, 'written_value'):
                                current = db.execute('SELECT ' + ','.join(map(qi, cols)) + ' FROM ' + qi(table) + ' WHERE ' +
                                                     ' AND '.join(qi(k) + '=?' for k in pk), ident).fetchone()
                                if (self.encode_row(cols, current) if current else None) != changes.written_value(key):
                                    continue
                            value = self.state.get(key)
                            if value is None:
                                db.execute('DELETE FROM ' + qi(table) + ' WHERE ' + ' AND '.join(qi(k) + '=?' for k in pk), ident)
                            else:
                                data = self.decode_row(value)
                                if set(data) != set(cols):
                                    raise ValueError('Datenbankschema passt nicht zur Programmversion.')
                                db.execute('INSERT INTO ' + qi(table) + '(' + ','.join(map(qi, cols)) + ') VALUES(' +
                                           ','.join('?' for _ in cols) + ') ON CONFLICT(' + ','.join(map(qi, pk)) +
                                           ') DO UPDATE SET ' + ','.join(qi(c) + '=excluded.' + qi(c) for c in cols), [data[c] for c in cols])
                    self.state.set_meta('db-cursor:' + filename, db.execute('SELECT coalesce(max(seq),0) FROM ac_sync_changes').fetchone()[0])
                    self.changed(filename, changes.database_rows(filename) if rows is None else rows)
                    finish(count)
                finally:
                    db.close()
