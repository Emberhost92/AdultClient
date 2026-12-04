"""Local HTTP and live-store integration for private synchronization."""
import contextlib
import base64
import json
import threading
import time
from github_sync import Sync, SyncError


class Integration:
    def __init__(self, backend):
        self.b = backend
        self.sync = Sync(backend['PROFILE'], self.lock_for, self.changed, self.before)

    @contextlib.contextmanager
    def lock_for(self, name):
        with contextlib.ExitStack() as stack:
            if name == 'cam_library.json':
                stack.enter_context(self.b['_cam_lib_save_lock'])
                stack.enter_context(self.b['_cam_lib_lock'])
            elif name == 'web_ui.json':
                stack.enter_context(self.b['settings_design'].LOCK)
            elif name == 'settings.json':
                import xbmcaddon
                stack.enter_context(xbmcaddon._lock)
            elif name == 'cam_sessions.json':
                stack.enter_context(self.b['_cam_session_lock'])
            elif name == 'cam_user_snapshots.json':
                stack.enter_context(self.b['_cam_user_hub']().lock)
            elif name == 'star_data.sqlite3':
                stack.enter_context(self.b['_star_extra_lock'])
                store = self.b.get('_star_store')
                if store is not None:
                    stack.enter_context(store.lock)
            elif name == 'tube_consumption.sqlite3':
                stack.enter_context(self.b['_tube_consumption']().lock)
            yield

    def before(self):
        store = self.b.get('_star_store')
        if store is not None:
            with self.b['_star_extra_lock'], store.lock:
                if store.dirty:
                    store.flush()

    def changed(self, name, changes):
        if name == 'settings.json':
            import xbmcaddon
            xbmcaddon._settings = json.loads((self.sync.profile / name).read_bytes())
        elif name == 'web_ui.json':
            self.sync.state.set_meta('uiChangedAt', time.time())
        elif name == 'cam_library.json':
            current = self.b.get('_cam_lib_cache')
            if current is not None:
                current.clear()
                current.update(json.loads((self.sync.profile / name).read_bytes()))
        elif name == 'cam_user_snapshots.json':
            hub = self.b['_cam_user_hub']()
            hub.data = json.loads((self.sync.profile / name).read_bytes())
        elif name == 'cam_sessions.json':
            from live_cam_performance import resolver_cache
            for site in ('stripchat', 'chaturbate', 'bongacams', 'camsoda', 'cam4', 'xlovecam'):
                resolver_cache.invalidate(site)
        elif name == 'star_data.sqlite3':
            store = self.b.get('_star_store')
            if store is not None and store.state is not None:
                people_changed = False
                for table, encoded in changes:
                    identity = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
                    if table == 'records':
                        bucket, key = identity
                        target = store.people if bucket == 'people' else store.state.get(bucket)
                        if not isinstance(target, dict):
                            continue
                        row = store.db.execute('SELECT payload FROM records WHERE bucket=? AND key=?', identity).fetchone()
                        if row:
                            dict.__setitem__(target, key, json.loads(row[0]))
                        elif key in target:
                            dict.__delitem__(target, key)
                        people_changed |= bucket == 'people'
                    elif table == 'metadata' and identity == ['state']:
                        row = store.db.execute("SELECT payload FROM metadata WHERE key='state'").fetchone()
                        if row:
                            fresh = json.loads(row[0])
                            for key in list(store.state):
                                if key not in ('profiles', 'lang', 'people') and key not in fresh:
                                    store.state.pop(key, None)
                            store.state.update(fresh)
                            store.meta_stamp = store.encode(fresh)
                if people_changed:
                    store.state['people'] = list(store.people.values())
        # Other views refresh normally on their next fetch; active players remain alive.

    def handle(self, handler, method):
        if not self.b['_cam_user_request_allowed'](handler.headers):
            handler._send(403, '{"ok":false}', 'application/json', -1)
            return
        try:
            if method == 'GET':
                result = self.sync.status()
            else:
                length = int(handler.headers.get('Content-Length') or 0)
                if not 0 < length <= 48 * 1024 * 1024:
                    handler.close_connection = True
                    handler._send(413, '{"ok":false}', 'application/json', -1)
                    return
                body = json.loads(handler.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError()
                result = self.sync.command(body)
        except SyncError as error:
            result = {'ok': False, 'error': str(error)}
        except Exception:
            result = {'ok': False, 'error': 'Die Synchronisierungsaktion konnte nicht abgeschlossen werden. Deine Daten bleiben erhalten.'}
        handler._send(200, json.dumps(result), 'application/json; charset=utf-8', -1)
