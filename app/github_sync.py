"""Private encrypted GitHub synchronization. Credentials never enter public builds."""
import base64
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib

from account_vault import Vault, atomic, canonical, protect
from sync_sources import ProfileSources, canonical_session

REPO = 'Emberhost92/AdultClient-Daten'
SETUP_FORMAT = 'adultclient-sync-device'
MAX_CHUNK = 8 * 1024 * 1024
ABSENT = object()
SESSION_PREFIX = 'file/cam_sessions.json/'
PERSONAL_PREFIXES = ('file/web_ui.json/', SESSION_PREFIX, 'file/cam_favorites.json/',
                     'file/performer_favorites.json/', 'file/custom_collections.json/',
                     'secret/account_credentials.json/')
PERSONAL_LIMIT = 2 * 1024 * 1024


def merge_session(base, local, remote, conflicts):
    base, local, remote = (canonical_session(v) if isinstance(v, dict) else v for v in (base, local, remote))
    def identity(value):
        return {k: v for k, v in value.items() if k != 'at'} if isinstance(value, dict) else value
    if identity(local) == identity(remote):
        if isinstance(local, dict):
            combined = dict(local)
            combined['at'] = max(local.get('at') or 0, remote.get('at') or 0)
            return combined
        return local
    if identity(local) == identity(base):
        return remote
    if identity(remote) == identity(base):
        return local
    conflicts.append({'path': '', 'local': None if local is ABSENT else local,
                      'remote': None if remote is ABSENT else remote})
    return local


def legacy_session_field(rows, key, value):
    from urllib.parse import unquote
    suffix = key[len(SESSION_PREFIX):]
    if '/' not in suffix:
        return
    site, field = map(unquote, suffix.split('/', 1))
    if not field:
        return
    row = rows.setdefault(site, {})
    if value is None:
        row.pop(field, None)
    else:
        row[field] = value


class SyncError(Exception):
    pass


def transfer_key(value):
    if isinstance(value, str):
        value = value.strip()
        if len(value) in (43, 44):
            try:
                raw = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
                if len(raw) == 32:
                    return base64.urlsafe_b64encode(raw).decode('ascii')
            except ValueError:
                pass
    raise SyncError('Der Übertragungsschlüssel ist unvollständig.')


def saved_github_access():
    """Use the credential helper only when the user chooses the saved login."""
    git = shutil.which('git')
    if git:
        owner = REPO.split('/', 1)[0]
        query = f'protocol=https\nhost=github.com\nusername={owner}\npath={REPO}.git\n\n'
        environment = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'Never'}
        try:
            result = subprocess.run(
                [git, '-c', 'credential.interactive=false', 'credential', 'fill'],
                input=query, capture_output=True, text=True, timeout=8, env=environment,
                cwd=Path(os.environ['SystemRoot']) if os.name == 'nt' else '/',
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    if line.startswith('password=') and line[9:].strip():
                        return line[9:].strip()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    raise SyncError('Auf diesem PC ist kein GitHub-Zugang für AdultClient verfügbar. Öffne „GitHub-Zugang eingeben“.')


def merge(base, local, remote, conflicts, path='', context=''):
    if local == remote:
        return local
    if local == base:
        return remote
    if remote == base:
        return local
    if isinstance(local, dict) and isinstance(remote, dict) and (isinstance(base, dict) or base is ABSENT):
        original = base if isinstance(base, dict) else {}
        result = {}
        for key in sorted(set(local) | set(remote) | set(original)):
            value = merge(original.get(key, ABSENT), local.get(key, ABSENT), remote.get(key, ABSENT), conflicts, path + '/' + key.replace('~', '~0').replace('/', '~1'), context + '/' + key)
            if value is not ABSENT:
                result[key] = value
        return result
    if isinstance(local, list) and isinstance(remote, list) and (isinstance(base, list) or base is ABSENT):
        original = [] if base is ABSENT else base
        if 'livecam-usage-v1' in context and all(isinstance(v, list) and len(v) == 2 and all(isinstance(n, (int, float)) for n in v) for v in local + remote):
            intervals = []
            for start, end in sorted(local + remote):
                if intervals and start <= intervals[-1][1] + 1:
                    intervals[-1][1] = max(intervals[-1][1], end)
                else:
                    intervals.append([start, end])
            return intervals
        if local + remote and all(isinstance(v, dict) for v in local + remote + original):
            for identity in ('id', 'key', 'url'):
                if not all(all(isinstance(v.get(identity), (str, int)) for v in values) and len({v[identity] for v in values}) == len(values) for values in (local, remote, original)):
                    continue
                left, right, before = ({str(v[identity]): v for v in values} for values in (local, remote, original))
                nested = []
                combined = merge(before, left, right, nested, path, context)
                if not nested:
                    order = list(dict.fromkeys(list(left) + list(right) + list(before)))
                    return [combined[k] for k in order if k in combined]
                break
        # Set-like string lists (favorites/tags): combine independent adds/removals.
        if all(isinstance(v, str) for v in local + remote + ([] if base is ABSENT else base)):
            original = set() if base is ABSENT else set(base)
            deleted = (original - set(local)) | (original - set(remote))
            return list(dict.fromkeys(v for v in local + remote if v not in deleted))
    conflicts.append({'path': path, 'local': None if local is ABSENT else local,
                      'remote': None if remote is ABSENT else remote,
                      'localAbsent': local is ABSENT, 'remoteAbsent': remote is ABSENT})
    return local


class State:
    def __init__(self, profile):
        self.root = Path(profile) / 'github_sync'
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / 'state.sqlite3', timeout=20, check_same_thread=False)
        self.lock = threading.RLock()
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS entries(key TEXT PRIMARY KEY, value BLOB NOT NULL, base BLOB,
             part TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 1);
          CREATE INDEX IF NOT EXISTS entries_part ON entries(part);
          CREATE INDEX IF NOT EXISTS entries_dirty ON entries(part) WHERE dirty=1;
          CREATE TABLE IF NOT EXISTS pending(key TEXT PRIMARY KEY, old BLOB, value BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS conflicts(id TEXT PRIMARY KEY, key TEXT NOT NULL, details BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS undo(key TEXT PRIMARY KEY, old BLOB, base BLOB);
          CREATE TABLE IF NOT EXISTS browser_staging(batch TEXT,key TEXT,value BLOB,at REAL,PRIMARY KEY(batch,key));
        ''')
        self.db.commit()
        self.backup = None

    @staticmethod
    def pack(value, private=True):
        compressed = zlib.compress(canonical(value), 1)
        return b'P' + protect(compressed) if private else b'Z' + compressed

    @staticmethod
    def unpack(value):
        return json.loads(zlib.decompress(protect(value[1:], True) if value[:1] == b'P' else value[1:] if value[:1] == b'Z' else value))

    def meta(self, key, default=None):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, canonical(value).decode()))

    def get(self, key):
        row = self.db.execute('SELECT value FROM entries WHERE key=?', (key,)).fetchone()
        return self.unpack(row[0]) if row else None

    def set(self, key, value):
        row = self.db.execute('SELECT value FROM entries WHERE key=?', (key,)).fetchone()
        if row and self.unpack(row[0]) == value:
            return
        raw = self.pack(value, private=not key.startswith('db/'))
        part = hashlib.sha256(key.encode()).hexdigest()[:2]
        self.db.execute('INSERT INTO entries(key,value,part,dirty) VALUES(?,?,?,1) ON CONFLICT(key) DO UPDATE SET value=excluded.value,dirty=1', (key, raw, part))

    def receive(self, key, value, remote):
        self.set(key, value)
        if value == remote:
            self.db.execute('UPDATE entries SET base=value,dirty=0 WHERE key=?', (key,))
        else:
            self.db.execute('UPDATE entries SET base=?,dirty=1 WHERE key=?',
                            (self.pack(remote, private=not key.startswith('db/')), key))

    def keys(self, prefix):
        return (r[0] for r in self.db.execute('SELECT key FROM entries WHERE key>=? AND key<?', (prefix, prefix+'\uffff')))

    def values(self, prefix):
        for key, raw in self.db.execute('SELECT key,value FROM entries WHERE key>=? AND key<? ORDER BY key', (prefix, prefix+'\uffff')):
            yield key, self.unpack(raw)

    def flush(self):
        self.db.commit()

    def backup_file(self, path):
        if self.backup is None:
            raise SyncError('Importsicherung fehlt.')
        relative = path.resolve().relative_to(self.root.parent.resolve())
        target = self.backup / relative
        if target.exists() or target.with_name(target.name + '.absent').exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.copy2(path, target)
        else:
            target.with_name(target.name + '.absent').touch()

    def backup_database(self, filename, db):
        # The pending table retains the previous logical rows durably. SQLite
        # transaction rollback protects this database; no repeated 4GB copies.
        self.set_meta('import-database:' + filename, True)
        self.flush()


class GitHub:
    def __init__(self, token, repository=REPO):
        if repository != REPO:
            raise SyncError('Bitte das private AdultClient-Daten-Repository verwenden.')
        self.token, self.repo = token, repository
        self.repo_id = None

    def request(self, method, path, body=None):
        data = canonical(body) if body is not None else None
        req = urllib.request.Request('https://api.github.com' + path, data=data, method=method, headers={
            'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2026-03-10', 'User-Agent': 'AdultClient-Private-Sync', 'Content-Type': 'application/json'})
        # Never forward the bearer token to a redirected host.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=30) as response:
                raw = response.read(64 * 1024 * 1024 + 1)
                if len(raw) > 64 * 1024 * 1024:
                    raise SyncError('GitHub-Antwort überschreitet das Größenlimit.')
                return json.loads(raw)
        except urllib.error.HTTPError as error:
            if error.code in (409, 422):
                raise SyncError('Der entfernte Stand wurde gleichzeitig geändert. Bitte starte den Abgleich erneut.') from None
            if error.code in (403, 429):
                raise SyncError('GitHub-Zugriff oder Anfragelimit erreicht. Bitte versuche es später erneut.') from None
            if error.code == 401:
                raise SyncError('GitHub-Zugang abgelaufen. Bitte die Verbindung erneuern.') from None
            raise SyncError('GitHub konnte die Anfrage nicht ausführen (HTTP %s).' % error.code) from None
        except (OSError, ValueError):
            raise SyncError('GitHub ist derzeit nicht erreichbar. Deine lokalen Daten bleiben erhalten.') from None

    def verify(self, expected=None):
        info = self.request('GET', '/repos/' + self.repo)
        if not info.get('private') or info.get('full_name', '').lower() != self.repo.lower() or (expected and info['id'] != expected):
            raise SyncError('Das Datenrepository ist nicht mehr privat oder wurde ersetzt. Übertragung angehalten.')
        self.repo_id = info['id']
        self.branch = info['default_branch']
        return self.repo_id

    def head(self):
        ref = self.request('GET', '/repos/' + self.repo + '/git/ref/heads/' + self.branch)
        commit = self.request('GET', '/repos/' + self.repo + '/git/commits/' + ref['object']['sha'])
        tree = self.request('GET', '/repos/' + self.repo + '/git/trees/' + commit['tree']['sha'])
        sha = next((r['sha'] for r in tree['tree'] if r['path'] == 'sync-manifest.enc'), None)
        return ref['object']['sha'], commit['tree']['sha'], sha

    def blob(self, sha):
        row = self.request('GET', '/repos/' + self.repo + '/git/blobs/' + sha)
        if row.get('encoding') != 'base64':
            raise SyncError('Unlesbarer GitHub-Datenteil.')
        return base64.b64decode(row['content'])

    def put_blob(self, raw):
        if len(raw) > 48 * 1024 * 1024:
            raise SyncError('Ein Datenteil ist zu groß für den Abgleich.')
        return self.request('POST', '/repos/' + self.repo + '/git/blobs', {'encoding': 'base64', 'content': base64.b64encode(raw).decode()})['sha']

    def commit(self, parent, tree, manifest, parts):
        self.verify(self.repo_id)
        root = self.request('GET', '/repos/' + self.repo + '/git/trees/' + tree)
        chunk_tree = next((row['sha'] for row in root['tree'] if row['path'] == 'chunks' and row['type'] == 'tree'), None)
        # GitHub timed out creating a tree with hundreds of nested binary paths.
        # Build the chunk subtree in bounded batches, then publish two root nodes.
        unique = list(dict.fromkeys(parts))
        for start in range(0, len(unique), 32):
            body = {'tree': [{'path': sha, 'mode': '100644', 'type': 'blob', 'sha': sha} for sha in unique[start:start+32]]}
            if chunk_tree:
                body['base_tree'] = chunk_tree
            chunk_tree = self.request('POST', '/repos/' + self.repo + '/git/trees', body)['sha']
        changes = [{'path': 'sync-manifest.enc', 'mode': '100644', 'type': 'blob', 'sha': self.put_blob(manifest)}]
        if chunk_tree:
            changes.append({'path': 'chunks', 'mode': '040000', 'type': 'tree', 'sha': chunk_tree})
        new_tree = self.request('POST', '/repos/' + self.repo + '/git/trees', {'base_tree': tree, 'tree': changes})['sha']
        commit = self.request('POST', '/repos/' + self.repo + '/git/commits', {
            'message': 'AdultClient private synchronization', 'tree': new_tree, 'parents': [parent]})['sha']
        self.request('PATCH', '/repos/' + self.repo + '/git/refs/heads/' + self.branch, {'sha': commit, 'force': False})
        return commit


class Changes:
    def __init__(self, state, old=False):
        self.state, self.old = state, old

    def items(self):
        for key, old, raw in self.state.db.execute('SELECT key,old,value FROM pending ORDER BY key'):
            yield key, self.state.unpack(old if self.old and old is not None else raw) if not self.old or old is not None else None


    def items_light(self):
        for (key,) in self.state.db.execute('SELECT key FROM pending ORDER BY key'):
            yield key, self.state.get(key) if key.startswith('asset/') else None

    def database_rows(self, filename):
        prefix = 'db/' + filename + '/'
        for (key,) in self.state.db.execute('SELECT key FROM pending WHERE key>=? AND key<? ORDER BY key', (prefix, prefix+'\uffff')):
            table, encoded = key[len(prefix):].split('/', 1)
            yield table, encoded

    def source_count(self):
        return sum(self.state.db.execute('SELECT count(*) FROM pending WHERE key>=? AND key<?',
                   (prefix, prefix+'\uffff')).fetchone()[0] for prefix in ('file/', 'secret/', 'asset/', 'db/'))


class UndoChanges(Changes):
    def items_light(self):
        for key, raw in self.state.db.execute("SELECT p.key,CASE WHEN p.key LIKE 'asset/%' THEN u.old END FROM pending p JOIN undo u USING(key) ORDER BY p.key"):
            yield key, self.state.unpack(raw) if raw is not None else None

    def written_value(self, key):
        row = self.state.db.execute('SELECT value FROM pending WHERE key=?', (key,)).fetchone()
        return self.state.unpack(row[0]) if row else ABSENT


class Sync:
    def __init__(self, profile, lock_for=None, changed=None, before=None, transport=None):
        self.profile = Path(profile)
        self.state = State(profile)
        self.vault = Vault(profile, 'github_sync_credentials.json')
        self.sources = ProfileSources(profile, self.state, lock_for, changed, self.throttle)
        self.before = before or (lambda: None)
        self.transport_factory = transport or GitHub
        self.stop_event, self.wake, self.cancel = threading.Event(), threading.Event(), threading.Event()
        self.request_lock = threading.Lock()
        self.run_lock = threading.Lock()
        self.error = ''
        self.set_stage('Bereit')
        self.active_until = 0
        self.last_browser = 0
        self.thread = None
        self.cached_status = {}
        self.ui_changed_at = self.state.meta('uiChangedAt')
        self.personal_ready = bool(self.state.meta('personal-ready'))
        self.background_mode = False

    def set_stage(self, phase, kind=None, total=None):
        # Replace the snapshot so status reads stay coherent even during a long import.
        activity = dict(kind=kind, completed=0, total=total, bytes=0) if kind else None
        self.progress_state = {'phase': phase, 'progress': 100 if phase == 'Aktuell' else 0, 'activity': activity}

    def advance(self, completed=None, transferred=0):
        snapshot = self.progress_state
        update = dict(snapshot['activity'])
        if completed is not None:
            update['completed'] = completed
        update['bytes'] += transferred
        percent = update['completed'] * 100 // update['total'] if update['total'] else 0
        self.progress_state = {**snapshot, 'progress': percent, 'activity': update}

    def apply_pending(self):
        changes = Changes(self.state)
        total = changes.source_count()
        if total:
            self.set_stage('Daten auf diesem PC übernehmen', 'apply', total)
            self.sources.apply(changes, progress=self.advance)
        else:
            self.sources.apply(changes)

    def throttle(self):
        if self.stop_event.is_set() or self.cancel.is_set():
            raise SyncError('Abgleich angehalten.')
        active = self.active_until > time.time()
        if os.name == 'nt' and active != self.background_mode:
            import ctypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.GetCurrentThread.restype = ctypes.c_void_p
            kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
            if kernel.SetThreadPriority(kernel.GetCurrentThread(), 0x10000 if active else 0x20000):
                self.background_mode = active
        self.stop_event.wait(.04 if active else .002)

    def configured(self):
        return bool(self.vault.get('connection').get('token'))

    def status(self):
        details = dict(self.cached_status)
        if self.state.lock.acquire(False):
            try:
                details = {'lastSuccess': self.state.meta('lastSuccess'),
                           'lastTransfer': self.state.meta('lastTransfer'),
                           'conflicts': self.state.db.execute('SELECT count(*) FROM conflicts').fetchone()[0],
                           'browserPending': self.state.db.execute("SELECT count(*) FROM pending WHERE key LIKE 'browser/%' OR key LIKE 'local/%'").fetchone()[0],
                           'device': self.state.meta('device')}
                self.cached_status = details
            finally:
                self.state.lock.release()
        return {'ok': True, 'connected': self.configured(),
                'running': self.wake.is_set() and not self.stop_event.is_set(),
                'canceling': self.cancel.is_set(),
                **self.progress_state, 'error': self.error,
                'repository': REPO, 'browserSeen': self.last_browser, 'uiChangedAt': self.ui_changed_at,
                'personalReady': self.personal_ready, **details}

    def setup_file(self):
        connection = self.vault.get('connection')
        if not (connection.get('token') and connection.get('key') and connection.get('repo_id')):
            raise SyncError('Dieser PC muss zuerst mit GitHub verbunden sein.')
        return {'format': SETUP_FORMAT, 'version': 1, 'repository': REPO,
                'repositoryId': connection['repo_id'], 'key': connection['key']}

    def configure(self, token, key=None, setup=None):
        if not isinstance(token, str) or not 10 <= len(token.strip()) <= 500:
            raise SyncError('Bitte einen gültigen GitHub-Zugang eingeben.')
        expected = None
        if setup is not None:
            if (not isinstance(setup, dict) or setup.get('format') != SETUP_FORMAT
                    or setup.get('version') != 1 or setup.get('repository') != REPO
                    or type(setup.get('repositoryId')) is not int or setup['repositoryId'] <= 0):
                raise SyncError('Bitte die Einrichtungsdatei wählen, die AdultClient auf dem verbundenen PC gespeichert hat.')
            key = transfer_key(setup.get('key'))
            expected = setup['repositoryId']
        old = self.vault.get('connection')
        transport = self.transport_factory(token.strip())
        identity = transport.verify(old.get('repo_id') or expected)
        if expected is not None and identity != expected:
            raise SyncError('Die Einrichtungsdatei gehört zu einem anderen Datenrepository.')
        _, _, remote = transport.head()
        key = key or old.get('key')
        if remote and not key:
            raise SyncError('Auf GitHub liegen bereits deine Daten. Bitte wähle die Einrichtungsdatei vom verbundenen PC.')
        key = transfer_key(key) if key else base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('ascii')
        if remote:
            # Validate the file against the existing data before saving anything.
            self.unpack(transport.blob(remote), 'manifest', key=key)
        with self.state.lock:
            current = self.vault.get('connection')
            if current.get('key') and current['key'] != key and (not remote or self.state.meta('lastSuccess')):
                raise SyncError('Auf diesem PC ist bereits eine andere Synchronisierung eingerichtet.')
            self.vault.put('connection', token=token.strip(), key=key, repo_id=identity)
            self.state.set_meta('device', self.state.meta('device') or uuid.uuid4().hex)
            self.state.flush()

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self.worker, name='AdultClient-private-sync', daemon=True)
            self.thread.start()

    def close(self):
        self.stop_event.set()
        self.wake.set()

    def worker(self):
        while not self.stop_event.is_set():
            self.wake.wait()
            if self.stop_event.is_set():
                return
            try:
                self.run()
            except Exception as error:
                if self.cancel.is_set():
                    self.error = ''
                    self.set_stage('Abgleich angehalten')
                else:
                    self.error = str(error) if isinstance(error, SyncError) else 'Abgleich fehlgeschlagen. Der letzte bestätigte Stand bleibt erhalten.'
                    self.set_stage('Erneut manuell starten')
            finally:
                with self.request_lock:
                    self.cancel.clear()
                    self.wake.clear()

    def crypt(self, raw, label, decrypt=False, key=None):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = base64.urlsafe_b64decode(key or self.vault.get('connection')['key'])
        aad = ('AdultClient|1|' + REPO + '|' + label).encode()
        cipher = AESGCM(key)
        if decrypt:
            if len(raw) < 29 or raw[:1] != b'1':
                raise SyncError('Unbekanntes Übertragungsformat.')
            try:
                return cipher.decrypt(raw[1:13], raw[13:], aad)
            except Exception:
                raise SyncError('Übertragungsschlüssel passt nicht oder Daten wurden beschädigt.') from None
        nonce = secrets.token_bytes(12)
        return b'1' + nonce + cipher.encrypt(nonce, raw, aad)

    def packet(self, value, label):
        return self.crypt(zlib.compress(canonical(value), 6), label)

    def unpack(self, raw, label, key=None):
        compressed = self.crypt(raw, label, True, key)
        decoder = zlib.decompressobj()
        data = decoder.decompress(compressed, 48 * 1024 * 1024 + 1)
        if len(data) > 48 * 1024 * 1024 or decoder.unconsumed_tail or not decoder.eof:
            raise SyncError('Datenteil überschreitet das Größenlimit oder ist unvollständig.')
        return json.loads(data)

    def restore_pending(self):
        if not self.state.meta('import-active'):
            return
        db = self.state.db
        total = db.execute('SELECT count(*) FROM undo').fetchone()[0]
        self.set_stage('Unterbrochenen Import wiederherstellen', 'restore', total)
        completed, cursor = 0, ''
        # The undo journal already contains the original protected blobs. Restore
        # them in bounded SQL batches instead of decrypting and repacking every row.
        while keys := db.execute('SELECT key FROM undo WHERE key>? ORDER BY key LIMIT 8192', (cursor,)).fetchall():
            end = keys[-1][0]
            db.execute('DELETE FROM entries WHERE key IN (SELECT key FROM undo WHERE old IS NULL AND key>? AND key<=?)', (cursor, end))
            db.execute('''UPDATE entries SET value=u.old,base=u.base,
                          dirty=CASE WHEN u.old=u.base THEN 0 ELSE 1 END
                          FROM undo u WHERE entries.key=u.key AND u.old IS NOT NULL AND u.key>? AND u.key<=?''', (cursor, end))
            self.state.flush()
            completed += len(keys)
            self.advance(completed)
            cursor = end
        if self.state.meta('sources-applying', False):
            previous_backup = self.state.meta('import-backup')
            backup = Path(previous_backup).resolve() if previous_backup else None
            backup_root = (self.state.root / 'backups').resolve()
            if backup is None or backup.parent != backup_root:
                raise SyncError('Die Sicherung des unterbrochenen Imports wurde nicht gefunden.')
            self.state.backup = backup
            undo = UndoChanges(self.state)
            self.set_stage('Lokale Einträge wiederherstellen', 'restore', undo.source_count())
            self.sources.apply(undo, validate=False, progress=self.advance)
            if backup.exists():
                for marker in backup.rglob('*.absent'):
                    relative = marker.relative_to(backup)
                    target = self.sources.secure_path(str(relative)[:-7])
                    target.unlink(missing_ok=True)
        self.state.set_meta('sources-applying', False)
        self.state.set_meta('import-active', False)
        self.state.db.execute("DELETE FROM pending WHERE key NOT LIKE 'browser/%' AND key NOT LIKE 'local/%'")
        self.state.db.execute('DELETE FROM undo')
        self.state.flush()
        self.ui_changed_at = self.state.meta('uiChangedAt')

    def begin_import(self):
        self.state.backup = self.state.root / 'backups' / (time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
        self.state.db.execute('DELETE FROM undo')
        self.state.set_meta('import-active', True)
        self.state.set_meta('sources-applying', False)
        self.state.set_meta('import-backup', str(self.state.backup))
        self.state.flush()

    def finish_import(self, remote_parts=None, personal_sha=None):
        self.state.set_meta('sources-applying', True)
        self.state.flush()
        self.apply_pending()
        self.state.set_meta('import-active', False)
        self.state.set_meta('sources-applying', False)
        if remote_parts is not None:
            self.state.set_meta('remote-parts', remote_parts)
        if personal_sha is not None:
            self.state.set_meta('personal-ready', personal_sha)
        self.state.db.execute("DELETE FROM pending WHERE key NOT LIKE 'browser/%' AND key NOT LIKE 'local/%'")
        self.state.db.execute('DELETE FROM undo')
        self.state.flush()
        self.ui_changed_at = self.state.meta('uiChangedAt')
        if personal_sha is not None:
            self.personal_ready = True

    def personal_snapshot(self):
        documents, size = {}, 0
        for prefix in PERSONAL_PREFIXES:
            for key, value in self.state.values(prefix):
                size += len(canonical({key: value}))
                if size > PERSONAL_LIMIT:
                    return None
                documents[key] = value
        return documents or None

    def receive_document(self, key, incoming):
        db = self.state.db
        row = db.execute('SELECT value,base FROM entries WHERE key=?', (key,)).fetchone()
        db.execute('INSERT OR IGNORE INTO undo VALUES(?,?,?)', (key, row[0] if row else None, row[1] if row else None))
        local = self.state.unpack(row[0]) if row else ABSENT
        base = self.state.unpack(row[1]) if row and row[1] is not None else ABSENT
        conflicts = []
        if base is ABSENT and key.startswith('local/'):
            local = ABSENT
        public_seed = False
        if base is ABSENT and key.startswith('db/') and isinstance(incoming, dict):
            table = key.split('/')[2]
            columns = incoming.get('columns', {})
            public_seed = table in ('source_catalog', 'source_gallery', 'source_links', 'box_scenes') or (table == 'records' and columns.get('bucket') in ('profiles', 'lang', 'people')) or (table == 'cache' and columns.get('kind') in ('sources', 'source-coverage', 'box-features', 'box-state', 'box-summary', 'metadata-features', 'translation'))
        # A provider login or session is a single identity.
        if public_seed:
            value = incoming
        elif key.startswith(SESSION_PREFIX) and '/' not in key[len(SESSION_PREFIX):]:
            value = merge_session(base, local, incoming, conflicts)
        elif key.startswith(('secret/', SESSION_PREFIX)) and local is not ABSENT and local != incoming and base != local and base != incoming:
            conflicts.append({'path': '', 'local': local, 'remote': incoming})
            value = local
        else:
            value = merge(base, local, incoming, conflicts, context=key)
        if value is ABSENT:
            value = None
        for conflict in conflicts:
            ident = hashlib.sha256(canonical([key, conflict])).hexdigest()
            db.execute('INSERT OR IGNORE INTO conflicts VALUES(?,?,?)', (ident, key, self.state.pack(conflict)))
            self.state.set('conflict/' + ident, {'key': key, 'details': conflict})
        if local is ABSENT or value != local:
            db.execute('INSERT OR REPLACE INTO pending VALUES(?,?,?)', (key, row[0] if row else None, self.state.pack(value, private=not key.startswith('db/'))))
        if key.startswith('conflict/'):
            ident = key.split('/', 1)[1]
            if value is None:
                db.execute('DELETE FROM conflicts WHERE id=?', (ident,))
            else:
                db.execute('INSERT OR IGNORE INTO conflicts VALUES(?,?,?)', (ident, value['key'], self.state.pack(value['details'])))
        self.state.receive(key, value, incoming)

    def apply_personal_snapshot(self, snapshot, remote_sha):
        if not snapshot or self.state.meta('lastSuccess') or self.state.meta('personal-ready') == remote_sha:
            return
        if not isinstance(snapshot, dict) or len(canonical(snapshot)) > PERSONAL_LIMIT:
            raise SyncError('Ungültiger persönlicher Datenstand.')
        if any(not key.startswith(PERSONAL_PREFIXES) for key in snapshot):
            raise SyncError('Unbekannter Bereich im persönlichen Datenstand.')
        self.begin_import()
        for key, value in snapshot.items():
            self.receive_document(key, value)
        self.finish_import(personal_sha=remote_sha)

    def run(self):
        if not self.run_lock.acquire(False):
            raise SyncError('Auf diesem PC läuft bereits ein Abgleich.')
        try:
            with (self.state.root / 'worker.lock').open('a+b') as process_lock:
                try:
                    if os.name == 'nt':
                        import msvcrt
                        process_lock.seek(0)
                        msvcrt.locking(process_lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(process_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise SyncError('Auf diesem PC läuft bereits ein Abgleich.') from None
                with self.state.lock:
                    try:
                        self._run()
                    except Exception:
                        if (self.progress_state['activity'] or {}).get('kind') != 'restore':
                            self.restore_pending()
                        raise
        finally:
            self.run_lock.release()

    def _run(self):
        self.error = ''
        self.restore_pending()
        self.throttle()
        self.set_stage('Verbindung zu GitHub prüfen', 'check')
        credentials = self.vault.get('connection')
        transport = self.transport_factory(credentials['token'])
        transport.verify(credentials.get('repo_id'))
        self.set_stage('Lokale Daten prüfen', 'scan')
        self.before()
        decisions = list(self.state.db.execute("SELECT key,old,value FROM pending WHERE key NOT LIKE 'browser/%' AND key NOT LIKE 'local/%'"))
        self.sources.collect_files()
        self.sources.collect_databases(progress=self.advance)
        if decisions:
            self.begin_import()
            for key, old, selected in decisions:
                current = self.state.db.execute('SELECT value,base FROM entries WHERE key=?', (key,)).fetchone()
                self.state.db.execute('INSERT INTO undo VALUES(?,?,?)', (key, current[0] if current else None, current[1] if current else None))
                conflicts = []
                if key.startswith(SESSION_PREFIX):
                    value = merge_session(self.state.unpack(old) if old is not None else ABSENT, self.state.get(key), self.state.unpack(selected), conflicts)
                else:
                    value = merge(self.state.unpack(old) if old is not None else ABSENT, self.state.get(key), self.state.unpack(selected), conflicts, context=key)
                self.state.set(key, value)
                self.state.db.execute('UPDATE pending SET value=? WHERE key=?', (self.state.pack(value), key))
                for detail in conflicts:
                    ident = hashlib.sha256(canonical([key, detail])).hexdigest()
                    self.state.db.execute('INSERT OR IGNORE INTO conflicts VALUES(?,?,?)', (ident, key, self.state.pack(detail)))
                    self.state.set('conflict/' + ident, {'key': key, 'details': detail})
            self.finish_import()
        self.state.flush()
        self.throttle()
        self.set_stage('Datenstand auf GitHub prüfen', 'check')
        parent, tree, remote_sha = transport.head()
        remote = self.unpack(transport.blob(remote_sha), 'manifest') if remote_sha else {'format': 1, 'parts': {}}
        if remote.get('format') not in (1, 2) or not isinstance(remote.get('parts'), dict):
            raise SyncError('Die entfernten Daten benötigen eine andere AdultClient-Version.')
        self.apply_personal_snapshot(remote.get('personal'), remote_sha)
        known = self.state.meta('remote-parts', {})
        legacy_base = {}
        if remote.get('format') == 1:
            for key, raw in self.state.db.execute('SELECT key,base FROM entries WHERE key>=? AND key<? AND base IS NOT NULL', (SESSION_PREFIX, SESSION_PREFIX+'\uffff')):
                legacy_session_field(legacy_base, key, self.state.unpack(raw))
        legacy_remote = copy.deepcopy(legacy_base)
        self.begin_import()
        download_parts = []
        for part, shas in remote['parts'].items():
            if len(part) != 2 or any(c not in '0123456789abcdef' for c in part) or not isinstance(shas, list):
                raise SyncError('Ungültiges Manifest.')
            if known.get(part) != shas and shas:
                download_parts.append((part, shas))
        downloaded = 0
        completed = 0
        if download_parts:
            self.set_stage('Daten von GitHub herunterladen', 'download', sum(len(shas) for _, shas in download_parts))
        for part, shas in download_parts:
            for sha in shas:
                self.throttle()
                packet = transport.blob(sha)
                downloaded += len(packet)
                self.advance(transferred=len(packet))
                documents = self.unpack(packet, 'part:' + part)
                if not isinstance(documents, dict):
                    raise SyncError('Ungültiger Datenteil.')
                for key, incoming in documents.items():
                    if hashlib.sha256(key.encode()).hexdigest()[:2] != part:
                        raise SyncError('Ein Datensatz liegt im falschen Datenteil.')
                    if remote.get('format') == 1 and key.startswith(SESSION_PREFIX):
                        row = self.state.db.execute('SELECT value,base FROM entries WHERE key=?', (key,)).fetchone()
                        self.state.db.execute('INSERT OR IGNORE INTO undo VALUES(?,?,?)', (key, row[0] if row else None, row[1] if row else None))
                        legacy_session_field(legacy_remote, key, incoming)
                        self.state.receive(key, None, incoming)
                    else:
                        self.receive_document(key, incoming)
                completed += 1
                self.advance(completed)
            self.state.flush()
        if remote.get('format') == 1:
            for site in set(legacy_base) | set(legacy_remote):
                key = SESSION_PREFIX + site
                row = self.state.db.execute('SELECT value,base FROM entries WHERE key=?', (key,)).fetchone()
                self.state.db.execute('INSERT OR IGNORE INTO undo VALUES(?,?,?)', (key, row[0] if row else None, row[1] if row else None))
                local = self.state.unpack(row[0]) if row else ABSENT
                base = self.state.unpack(row[1]) if row and row[1] is not None else canonical_session(legacy_base[site]) if site in legacy_base else ABSENT
                incoming = canonical_session(legacy_remote.get(site))
                conflicts = []
                value = merge_session(base, local, incoming, conflicts)
                if value is ABSENT:
                    value = None
                for detail in conflicts:
                    ident = hashlib.sha256(canonical([key, detail])).hexdigest()
                    self.state.db.execute('INSERT OR IGNORE INTO conflicts VALUES(?,?,?)', (ident, key, self.state.pack(detail)))
                    self.state.set('conflict/' + ident, {'key': key, 'details': detail})
                if local is ABSENT or local != value:
                    self.state.db.execute('INSERT OR REPLACE INTO pending VALUES(?,?,?)', (key, row[0] if row else None, self.state.pack(value)))
                self.state.receive(key, value, incoming)
        # Record the imported baseline before uploading any independent changes.
        # A failed upload must not cause another full download on the next run.
        self.finish_import(remote_parts=remote['parts'], personal_sha=remote_sha)
        parts = dict(remote['parts'])
        uploaded = []
        sent = 0
        dirty_parts = [r[0] for r in self.state.db.execute('SELECT DISTINCT part FROM entries WHERE dirty=1')]
        if dirty_parts:
            self.set_stage('Änderungen zu GitHub hochladen', 'upload', len(dirty_parts))
        for index, part in enumerate(dirty_parts):
            documents, size, shas = {}, 0, []
            for key, raw in self.state.db.execute('SELECT key,value FROM entries WHERE part=? ORDER BY key', (part,)):
                value = self.state.unpack(raw)
                length = len(canonical({key: value}))
                if length > 40 * 1024 * 1024:
                    raise SyncError('Ein einzelner Datensatz ist zu groß. Keine Daten wurden verworfen.')
                if documents and size + length > MAX_CHUNK:
                    shas.append(self.upload_packet(transport, documents, part))
                    documents, size = {}, 0
                documents[key] = value
                size += length
            if documents:
                shas.append(self.upload_packet(transport, documents, part))
            parts[part] = shas
            uploaded.extend(shas)
            self.advance(index + 1)
        if dirty_parts or (remote_sha and 'personal' not in remote):
            self.throttle()
            if dirty_parts:
                sent = self.progress_state['activity']['bytes']
            self.set_stage('Datenstand auf GitHub bestätigen', 'commit')
            counts = dict(self.state.db.execute("SELECT substr(key,1,instr(key,'/')-1),count(*) FROM entries GROUP BY 1"))
            manifest = {'format': 2, 'minimum_program': '0.3.14-beta.2', 'parts': parts, 'counts': counts, 'device': self.state.meta('device'), 'updated': time.time()}
            manifest['personal'] = self.personal_snapshot()
            transport.commit(parent, tree, self.packet(manifest, 'manifest'), uploaded)
        self.state.db.execute('UPDATE entries SET base=value,dirty=0 WHERE dirty=1')
        self.state.set_meta('remote-parts', parts)
        now = time.time()
        if downloaded or sent:
            self.state.set_meta('lastTransfer', {'at': now, 'downloaded': downloaded, 'uploaded': sent})
        self.state.set_meta('lastSuccess', now)
        self.state.flush()
        self.set_stage('Aktuell')

    def upload_packet(self, transport, documents, part):
        digest = hashlib.sha256(canonical(documents)).hexdigest()
        cache_key = 'uploaded:' + part + ':' + digest
        sha = self.state.meta(cache_key)
        if not sha:
            self.throttle()
            packet = self.packet(documents, 'part:' + part)
            sha = transport.put_blob(packet)
            self.advance(transferred=len(packet))
            self.state.set_meta(cache_key, sha)
            self.state.flush()
        return sha

    def browser(self, entries, deleted, active=False, batch=None, final=True):
        self.last_browser = time.time()
        if active:
            self.active_until = time.time() + 45
        allowed = ('browser/adulthideout.livecam.studio/', 'browser/adulthideout.multitube/',
                   'browser/adultclient-offline-posters/', 'local/')
        if not self.state.lock.acquire(False):
            return {'ok': True, 'busy': True, 'pending': {}, 'uiChangedAt': self.ui_changed_at}
        try:
            pending_keys = {r[0] for r in self.state.db.execute("SELECT key FROM pending WHERE key LIKE 'browser/%' OR key LIKE 'local/%'")}
            if batch:
                if not isinstance(batch,str) or len(batch)>100:
                    raise SyncError('Ungültige Übertragungskennung.')
                for key,value in list(entries.items())+[(key,None) for key in deleted]:
                    if not key.startswith(allowed):
                        raise SyncError('Unbekannter Browserbereich.')
                    self.state.db.execute('INSERT OR REPLACE INTO browser_staging VALUES(?,?,?,?)',(batch,key,self.state.pack(value),time.time()))
                if not final:
                    self.state.flush()
                    return {'ok':True,'pending':{}}
                documents=((key,self.state.unpack(raw)) for key,raw in self.state.db.execute('SELECT key,value FROM browser_staging WHERE batch=?',(batch,)))
            else:
                documents=iter(list(entries.items())+[(key,None) for key in deleted])
            for key,value in documents:
                if not key.startswith(allowed):
                    raise SyncError('Unbekannter Browserbereich.')
                if key in pending_keys:
                    row=self.state.db.execute('SELECT old,value FROM pending WHERE key=?',(key,)).fetchone()
                    conflicts=[]
                    value=merge(self.state.unpack(row[0]) if row[0] is not None else ABSENT,value,self.state.unpack(row[1]),conflicts,context=key)
                    for detail in conflicts:
                        ident=hashlib.sha256(canonical([key,detail])).hexdigest()
                        self.state.db.execute('INSERT OR IGNORE INTO conflicts VALUES(?,?,?)',(ident,key,self.state.pack(detail)))
                        self.state.set('conflict/'+ident,{'key':key,'details':detail})
                    self.state.db.execute('UPDATE pending SET value=? WHERE key=?',(self.state.pack(value),key))
                self.state.set(key,value)
            if batch:
                self.state.db.execute('DELETE FROM browser_staging WHERE batch=? OR at<?',(batch,time.time()-86400))
            pending, budget = {}, 0
            for key, value in Changes(self.state).items():
                if key not in pending_keys:
                    continue
                size = len(canonical({key: value}))
                if pending and budget + size > 8 * 1024 * 1024:
                    break
                pending[key] = value
                budget += size
            self.state.flush()
        finally:
            self.state.lock.release()
        return {'ok': True, 'pending': pending, 'uiChangedAt': self.ui_changed_at, 'more': len(pending_keys)>len(pending)}

    def command(self, body):
        op = body.get('op')
        if op in ('connect', 'connect-saved'):
            token = saved_github_access() if op == 'connect-saved' else body.get('token')
            self.configure(token, body.get('key'), body.get('setup'))
        elif op == 'setup-file':
            return {'ok': True, 'setup': self.setup_file()}
        elif op == 'now':
            with self.request_lock:
                if not self.configured():
                    raise SyncError('Bitte zuerst diesen PC mit GitHub verbinden.')
                if not self.wake.is_set():
                    self.error = ''
                    self.set_stage('Abgleich starten')
                    self.start()
                    self.wake.set()
        elif op == 'cancel':
            with self.request_lock:
                if self.wake.is_set():
                    self.cancel.set()
        elif op == 'disconnect':
            with self.request_lock:
                if self.wake.is_set():
                    raise SyncError('Bitte den laufenden Abgleich zuerst beenden lassen.')
                self.vault.put('connection', token='')
        elif op == 'browser':
            return self.browser(body.get('entries', {}), body.get('deleted', []), body.get('active', False), body.get('batch'), body.get('final', True))
        elif op == 'ack':
            with self.state.lock:
                for key, value in body.get('entries', {}).items():
                    row = self.state.db.execute('SELECT value FROM pending WHERE key=?', (key,)).fetchone()
                    if row and self.state.unpack(row[0]) == value:
                        self.state.set(key, value)
                        self.state.db.execute('DELETE FROM pending WHERE key=?', (key,))
                self.state.flush()
        elif op == 'downloads':
            with self.state.lock:
                return {'ok': True, 'items': [value for key, value in self.state.values('download/') if value is not None]}
        elif op == 'conflicts':
            with self.state.lock:
                # No credential values in this view. Choice is made by origin.
                return {'ok': True, 'items': [{'id': r[0], 'area': {'secret':'Anbieterzugänge','file':'Persönliche Daten und Einstellungen','db':'Modeldaten und Notizen','browser':'Browserdaten','local':'Browsereinstellungen'}.get(r[1].split('/')[0], 'Gespeicherte Daten')} for r in self.state.db.execute('SELECT id,key FROM conflicts LIMIT 100')]}
        elif op == 'resolve':
            with self.state.lock:
                row = self.state.db.execute('SELECT key,details FROM conflicts WHERE id=?', (body.get('id'),)).fetchone()
                if not row:
                    raise SyncError('Der Konflikt ist bereits erledigt.')
                detail = self.state.unpack(row[1])
                choice = body.get('choice')
                if choice not in ('local', 'remote'):
                    raise SyncError('Bitte eine Variante auswählen.')
                value = self.state.get(row[0])
                parts = [p.replace('~1', '/').replace('~0', '~') for p in detail['path'].split('/')[1:]]
                if not parts:
                    value = detail[choice]
                else:
                    target = value
                    for key in parts[:-1]:
                        target = target[key]
                    if detail.get(choice + 'Absent'):
                        target.pop(parts[-1], None)
                    else:
                        target[parts[-1]] = detail[choice]
                old = self.state.db.execute('SELECT value FROM entries WHERE key=?', (row[0],)).fetchone()[0]
                self.state.db.execute('INSERT OR REPLACE INTO pending VALUES(?,?,?)', (row[0], old, self.state.pack(value)))
                self.state.db.execute('DELETE FROM conflicts WHERE id=?', (body.get('id'),))
                self.state.set('conflict/' + body['id'], None)
                self.state.flush()
        elif op != 'status':
            raise SyncError('Unbekannte Synchronisierungsaktion.')
        return self.status()
