import base64
import ast
import copy
from contextlib import closing
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.parse
import os
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from account_vault import Vault, canonical
from github_sync import Sync, SyncError, State, ABSENT, merge, GitHub
from star_store import StarStore


class Remote:
    def __init__(self):
        self.blobs = {}
        self.manifest = None
        self.revision = 0
        self.private = True
        self.fail_commit = False
        self.on_commit = None


class Transport:
    def __init__(self, remote):
        self.remote = remote

    def verify(self, expected=None):
        if not self.remote.private:
            raise SyncError('Repository ist nicht privat.')
        return 42

    def head(self):
        return self.remote.revision, 'tree', self.remote.manifest

    def put_blob(self, raw):
        import hashlib
        sha = hashlib.sha256(raw).hexdigest()
        self.remote.blobs[sha] = raw
        return sha

    def blob(self, sha):
        return self.remote.blobs[sha]

    def commit(self, parent, tree, manifest, parts):
        if self.remote.on_commit:
            action, self.remote.on_commit = self.remote.on_commit, None
            action()
        if parent != self.remote.revision or self.remote.fail_commit:
            raise SyncError('Konkurrierender Commit.')
        self.remote.manifest = self.put_blob(manifest)
        self.remote.revision += 1
        return self.remote.revision


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.remote = Remote()
        self.key = base64.urlsafe_b64encode(b'a' * 32).decode()
        self.clients = []

    def tearDown(self):
        for sync in self.clients:
            sync.close()
            if sync.thread:
                sync.thread.join(timeout=3)
            sync.state.db.close()
        self.temp.cleanup()

    def client(self, name):
        path = Path(self.temp.name) / name
        path.mkdir(exist_ok=True)
        store = StarStore(path)
        store.load()
        store.db.close()
        sync = Sync(path, transport=lambda token: Transport(self.remote))
        sync.vault.put('connection', token='test-token-value', key=self.key, repo_id=42)
        sync.state.set_meta('device', name)
        sync.state.flush()
        self.clients.append(sync)
        return sync

    def write(self, sync, name, value):
        (sync.profile / name).write_bytes(canonical(value))

    def read(self, sync, name):
        return json.loads((sync.profile / name).read_bytes())

    def wait_idle(self, sync):
        until = time.monotonic() + 5
        while sync.status()['running'] and time.monotonic() < until:
            time.sleep(.01)
        self.assertFalse(sync.status()['running'])

    def test_only_now_starts_a_run_and_repeated_clicks_are_coalesced(self):
        client = self.client('first')
        client.state.set_meta('paused', True)  # Legacy setting must not block a manual run.
        entered, finish = threading.Event(), threading.Event()

        def run():
            entered.set()
            finish.wait(timeout=3)

        with mock.patch.object(client, 'run', side_effect=run) as operation:
            client.start()
            client.configure('test-token-value')
            client.command({'op': 'browser', 'entries': {'local/ah-test': 'new'}})
            self.assertFalse(entered.wait(.1))
            client.command({'op': 'now'})
            self.assertTrue(entered.wait(2))
            client.command({'op': 'now'})
            finish.set()
            self.wait_idle(client)
            client.command({'op': 'browser', 'entries': {'local/ah-test': 'changed'}})
            time.sleep(.1)
            self.assertEqual(operation.call_count, 1)

    def test_two_profiles_add_edit_delete_and_restart_credentials(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'cam_library.json', {'models': {'first': {'saved': True, 'note': 'one'}}, 'favs': ['first']})
        Vault(a.profile).put('stripchat:login', username='Synthetic', password='TEST-SECRET-DO-NOT-LOG')
        a.run(); b.run()
        self.assertEqual(self.read(b, 'cam_library.json')['favs'], ['first'])
        self.assertEqual(Vault(b.profile).get('stripchat:login')['password'], 'TEST-SECRET-DO-NOT-LOG')
        for raw in self.remote.blobs.values():
            self.assertNotIn(b'TEST-SECRET', raw)
        self.write(a, 'cam_library.json', {'models': {'first': {'saved': True, 'note': 'changed'}}, 'favs': ['first']})
        self.write(b, 'cam_library.json', {'models': {'first': {'saved': True, 'note': 'one'}, 'second': {'saved': True}}, 'favs': ['first', 'second']})
        a.run(); b.run(); a.run()
        self.assertEqual(self.read(a, 'cam_library.json')['models']['first']['note'], 'changed')
        self.assertIn('second', self.read(a, 'cam_library.json')['models'])
        value = self.read(b, 'cam_library.json'); value['models'].pop('first'); value['favs'].remove('first')
        self.write(b, 'cam_library.json', value)
        b.run(); a.run(); b.run()
        self.assertNotIn('first', self.read(a, 'cam_library.json')['models'])
        self.assertNotIn('first', self.read(b, 'cam_library.json')['models'])

    def test_device_setup_file_pairs_existing_remote_without_exporting_github_token(self):
        a, b = self.client('first'), self.client('second')
        self.write(a, 'settings.json', {'deviceSetupTest': 'saved on first PC'})
        a.run()
        setup = a.command({'op': 'setup-file'})['setup']
        self.assertEqual(set(setup), {'format', 'version', 'repository', 'repositoryId', 'key'})
        self.assertNotIn('test-token-value', json.dumps(setup))
        b.vault.remove('connection')

        with mock.patch('github_sync.saved_github_access', return_value='synthetic-saved-github-login'), mock.patch.object(b, 'start'):
            wrong_repository = {**setup, 'repositoryId': setup['repositoryId'] + 1}
            with self.assertRaisesRegex(SyncError, 'anderen Datenrepository'):
                b.command({'op': 'connect-saved', 'setup': wrong_repository})
            wrong_key = {**setup, 'key': base64.urlsafe_b64encode(b'b' * 32).decode()}
            with self.assertRaisesRegex(SyncError, 'Übertragungsschlüssel passt nicht'):
                b.command({'op': 'connect-saved', 'setup': wrong_key})
            self.assertFalse(b.configured())
            self.assertFalse(b.vault.path.exists() and b.vault.get('connection'))
            self.assertTrue(b.command({'op': 'connect-saved', 'setup': setup})['connected'])

        b.run()
        self.assertEqual(self.read(b, 'settings.json'), {'deviceSetupTest': 'saved on first PC'})

    def test_first_connect_with_existing_remote_requires_setup_and_can_retry(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'one': 1})
        a.run()
        b.vault.remove('connection')
        with mock.patch.object(b, 'start'):
            with self.assertRaisesRegex(SyncError, 'Bitte wähle die Einrichtungsdatei'):
                b.command({'op': 'connect', 'token': 'synthetic-new-github-token'})
            self.assertFalse(b.configured())
            self.assertTrue(b.command({'op': 'connect', 'token': 'synthetic-new-github-token',
                                       'setup': a.command({'op': 'setup-file'})['setup']})['connected'])

    def test_progress_reports_download_apply_and_upload_with_worker_lock_held(self):
        a, b = self.client('first'), self.client('second')
        data = {f'preference{i}': i for i in range(8)}
        self.write(a, 'settings.json', data)
        up, down, commits, imports = [], [], [], []

        with ThreadPoolExecutor(max_workers=1) as readers:
            class UploadObserver(Transport):
                def put_blob(self, raw):
                    status = readers.submit(a.status).result(timeout=3)
                    if status['activity']['kind'] == 'upload':
                        up.append((status['activity'], len(raw)))
                    return super().put_blob(raw)

                def commit(self, parent, tree, manifest, parts):
                    commits.append(readers.submit(a.status).result(timeout=3)['activity'])
                    return super().commit(parent, tree, manifest, parts)

            class DownloadObserver(Transport):
                def blob(self, sha):
                    if sha != self.remote.manifest:
                        down.append(readers.submit(b.status).result(timeout=3)['activity'])
                    return super().blob(sha)

            a.transport_factory = lambda token: UploadObserver(self.remote)
            a.run()
            self.assertGreater(len(up), 1)
            self.assertEqual(up[0][0]['completed'], 0)
            self.assertGreater(up[1][0]['bytes'], 0)
            self.assertEqual(commits[0]['kind'], 'commit')
            self.assertIsNone(commits[0]['total'])
            self.assertEqual(a.status()['lastTransfer']['uploaded'], sum(size for _, size in up))

            def observed_change(name, changes):
                if name == 'settings.json':
                    imports.append(readers.submit(b.status).result(timeout=3)['activity'])

            b.sources.changed = observed_change
            b.transport_factory = lambda token: DownloadObserver(self.remote)
            b.run()

        self.assertEqual([status['completed'] for status in down], list(range(len(down))))
        self.assertTrue(all(status['kind'] == 'download' and status['total'] == len(down) for status in down))
        self.assertGreater(down[1]['bytes'], 0)
        self.assertEqual(imports[0]['kind'], 'apply')
        self.assertGreaterEqual(imports[0]['total'], len(data))
        self.assertEqual(self.read(b, 'settings.json'), data)
        self.assertIsNone(b.status()['activity'])
        last_transfer = b.status()['lastTransfer']
        self.assertGreater(last_transfer['downloaded'], 0)
        b.sources.changed = lambda name, changes: None
        b.transport_factory = lambda token: Transport(self.remote)
        b.run()
        self.assertEqual(b.status()['lastTransfer'], last_transfer)

    def test_failed_worker_stops_progress_and_keeps_last_success(self):
        a = self.client('first')
        self.write(a, 'settings.json', {'one': 1})
        a.run()
        last = a.status()['lastSuccess']
        self.write(a, 'settings.json', {'one': 2})
        self.remote.fail_commit = True
        a.command({'op': 'now'})
        self.wait_idle(a)
        status = a.status()
        self.assertEqual(status['phase'], 'Erneut manuell starten')
        self.assertTrue(status['error'])
        self.assertIsNone(status['activity'])
        self.assertEqual(status['lastSuccess'], last)
        self.remote.fail_commit = False
        a.command({'op': 'browser', 'entries': {'local/ah-test': 'changed'}})
        self.assertFalse(a.status()['running'])
        self.assertEqual(self.remote.revision, 1)
        a.command({'op': 'now'})
        self.wait_idle(a)
        self.assertEqual(self.remote.revision, 2)

    def test_database_changes_are_incremental_and_preserve_json(self):
        a, b = self.client('a'), self.client('b')
        db = sqlite3.connect(a.profile / 'star_data.sqlite3')
        db.execute("INSERT INTO records VALUES('profiles','person',?)", (json.dumps({'note': 'A'}),)); db.commit()
        a.run(); b.run()
        target = sqlite3.connect(b.profile / 'star_data.sqlite3')
        self.assertEqual(json.loads(target.execute("SELECT payload FROM records WHERE key='person'").fetchone()[0])['note'], 'A')
        db.execute("UPDATE records SET payload=? WHERE key='person'", (json.dumps({'note': 'B'}),)); db.commit()
        a.run(); b.run()
        self.assertEqual(json.loads(target.execute("SELECT payload FROM records WHERE key='person'").fetchone()[0])['note'], 'B')
        cursor = a.state.meta('db-cursor:star_data.sqlite3')
        a.run()
        self.assertEqual(a.state.meta('db-cursor:star_data.sqlite3'), cursor)
        db.close(); target.close()

    def test_video_files_excluded_images_and_list_json_preserved(self):
        a, b = self.client('a'), self.client('b')
        (a.profile / 'downloads').mkdir()
        (a.profile / 'downloads' / 'video.mp4').write_bytes(b'VIDEO-BINARY-SENTINEL')
        (a.profile / 'star_covers').mkdir()
        (a.profile / 'star_covers' / 'cover.png').write_bytes(b'IMAGE-SENTINEL')
        self.write(a, 'performer_favorites.json', ['A', 'B'])
        a.run(); b.run()
        self.assertFalse((b.profile / 'downloads').exists())
        self.assertEqual((b.profile / 'star_covers' / 'cover.png').read_bytes(), b'IMAGE-SENTINEL')
        self.assertEqual(self.read(b, 'performer_favorites.json'), ['A', 'B'])
        self.assertFalse(any('video.mp4' in k for k in a.state.keys('')))

    def test_wrong_key_and_visibility_never_apply_remote(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'setting': True}); a.run()
        b.vault.put('connection', key=base64.urlsafe_b64encode(b'b' * 32).decode())
        with self.assertRaises(SyncError): b.run()
        self.assertFalse((b.profile / 'settings.json').exists())
        self.remote.private = False
        with self.assertRaises(SyncError): a.run()

    def test_failed_publish_preserves_dirty_and_retries(self):
        a = self.client('a')
        self.write(a, 'settings.json', {'setting': 1})
        self.remote.fail_commit = True
        with self.assertRaises(SyncError): a.run()
        self.assertIsNone(self.remote.manifest)
        self.remote.fail_commit = False
        a.run(); b = self.client('b'); b.run()
        self.assertEqual(self.read(b, 'settings.json'), {'setting': 1})

    def test_conflict_retains_both_values_and_resolves(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'theme': 'base'}); a.run(); b.run()
        self.write(a, 'settings.json', {'theme': 'one'})
        self.write(b, 'settings.json', {'theme': 'two'})
        a.run(); b.run()
        conflict = b.command({'op': 'conflicts'})['items'][0]
        b.command({'op': 'resolve', 'id': conflict['id'], 'choice': 'remote'})
        b.run(); a.run()
        self.assertEqual(self.read(b, 'settings.json')['theme'], 'one')

    def test_browser_pending_survives_multiple_syncs_until_ack(self):
        a, b = self.client('a'), self.client('b')
        key = 'local/ah-ui-language'
        a.browser({key: 'en'}, []); a.run(); b.run(); b.run()
        pending = b.browser({}, [])['pending']
        self.assertEqual(pending[key], 'en')
        b.command({'op': 'ack', 'entries': pending})
        self.assertFalse(b.browser({}, [])['pending'])

    def test_browser_snapshot_is_published_only_after_final_batch(self):
        a, b = self.client('a'), self.client('b')
        key = 'local/ah-ui-language'
        a.browser({key: 'en'}, [], batch='snapshot', final=False)
        self.assertIsNone(a.state.get(key))
        a.run(); b.run()
        self.assertNotIn(key, b.browser({}, [])['pending'])
        a.browser({}, [], batch='snapshot', final=True)
        a.run(); b.run()
        self.assertEqual(b.browser({}, [])['pending'][key], 'en')

    def test_waiting_browser_import_keeps_new_local_edits(self):
        a, b = self.client('a'), self.client('b')
        key = 'browser/adulthideout.livecam.studio/cache/preferences'
        a.browser({key: {'one': 1, 'two': 1}}, []); a.run(); b.run()
        b.command({'op': 'ack', 'entries': b.browser({}, [])['pending']})
        a.browser({key: {'one': 2, 'two': 1}}, []); a.run(); b.run()
        pending = b.browser({key: {'one': 1, 'two': 2}}, [], active=True)['pending']
        self.assertEqual(pending[key], {'one': 2, 'two': 2})

    def test_competing_commit_retries_without_losing_either_profile(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'one': 1})
        self.write(b, 'settings.json', {'two': 2})
        self.remote.on_commit = b.run
        with self.assertRaises(SyncError):
            a.run()
        a.run(); b.run()
        self.assertEqual(self.read(a, 'settings.json'), {'one': 1, 'two': 2})
        self.assertEqual(self.read(b, 'settings.json'), {'one': 1, 'two': 2})

    def test_github_large_tree_is_published_in_bounded_subtree_batches(self):
        client = GitHub('synthetic-token')
        client.repo_id = 42; client.branch = 'main'
        client.verify = lambda expected: 42
        client.put_blob = lambda raw: 'manifest-sha'
        calls = []
        def request(method, path, body=None):
            calls.append((method, path, body))
            if method == 'GET':
                return {'tree': []}
            if path.endswith('/git/trees'):
                self.assertLessEqual(len(body['tree']), 32)
                self.assertTrue(all('/' not in row['path'] for row in body['tree']))
                return {'sha': 'tree-' + str(len(calls))}
            if path.endswith('/git/commits'):
                return {'sha': 'new-commit'}
            self.assertFalse(body['force'])
            return {}
        client.request = request
        parts = [format(i, '040x') for i in range(696)]
        self.assertEqual(client.commit('parent', 'root', b'encrypted', parts), 'new-commit')
        trees = [body for method, path, body in calls if method == 'POST' and path.endswith('/git/trees')]
        self.assertEqual(len(trees), 23)
        self.assertEqual(trees[-1]['tree'][1]['path'], 'chunks')
        self.assertEqual(trees[-1]['tree'][1]['type'], 'tree')

    def test_real_http_handler_serves_new_browser_module(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / 'server.py').read_text(encoding='utf-8'))
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Handler')
        scope = {'BaseHTTPRequestHandler': BaseHTTPRequestHandler, 'ROOT': str(root),
                 'urllib': urllib, 'os': os, 'note_ui': lambda *a: None}
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'real-static-handler', 'exec'), scope)
        sent = []
        handler = types.SimpleNamespace(path='/static/github_sync.js',
                                        _send=lambda *args: sent.append(args))
        scope['Handler'].do_GET(handler)
        self.assertEqual(sent[0][0], 200)
        self.assertIn('root.AdultClientSync', sent[0][1])

    def test_simultaneous_account_switch_and_refresh_never_mix_user_and_cookies(self):
        for site in ('chaturbate', 'stripchat'):
            self.remote = Remote()
            a, b = self.client('a-'+site), self.client('b-'+site)
            def session(user, cookie, at):
                return {'user': user, 'cookies': [{'name': 'sessionid', 'value': user+':'+cookie, 'domain': '.'+site+'.com', 'path': '/'}], 'at': at}
            self.write(a, 'cam_sessions.json', {site: session('AccountA', 'one', 1)})
            a.run(); b.run()
            self.write(a, 'cam_sessions.json', {site: session('AccountB', 'new', 2)})
            self.write(b, 'cam_sessions.json', {site: session('AccountA', 'renewed', 3)})
            a.run(); b.run()
            restored = self.read(b, 'cam_sessions.json')[site]
            self.assertTrue(restored['cookies'][0]['value'].startswith(restored['user']+':'))

    def test_same_account_timestamp_refresh_does_not_create_auth_conflicts(self):
        a, b = self.client('a'), self.client('b')
        original = {'user': 'AccountA', 'cookies': [{'name': 'sessionid', 'value': 'A', 'domain': '.stripchat.com', 'path': '/'}], 'at': 1}
        self.write(a, 'cam_sessions.json', {'stripchat': original}); a.run(); b.run()
        self.write(a, 'cam_sessions.json', {'stripchat': {**original, 'at': 2}})
        self.write(b, 'cam_sessions.json', {'stripchat': {**original, 'at': 3}})
        a.run(); b.run(); a.run()
        self.assertFalse(a.command({'op': 'conflicts'})['items'])
        self.assertFalse(b.command({'op': 'conflicts'})['items'])
        self.assertEqual(self.read(a, 'cam_sessions.json')['stripchat']['at'], 3)

    def test_legacy_remote_session_fields_migrate_as_one_identity(self):
        a = self.client('a')
        transport = Transport(self.remote)
        prefix = 'file/cam_sessions.json/chaturbate/'
        docs = {prefix+'user': 'AccountA', prefix+'cookies': [{'name': 'sessionid', 'value': 'AccountA:old', 'domain': '.chaturbate.com', 'path': '/'}], prefix+'at': 1, prefix: {}}
        import hashlib
        groups = {}
        for key, value in docs.items():
            groups.setdefault(hashlib.sha256(key.encode()).hexdigest()[:2], {})[key] = value
        parts = {part: [transport.put_blob(a.packet(values, 'part:'+part))] for part, values in groups.items()}
        self.remote.manifest = transport.put_blob(a.packet({'format': 1, 'parts': parts}, 'manifest'))
        local = {'user': 'AccountB', 'cookies': [{'name': 'sessionid', 'value': 'AccountB:new', 'domain': '.chaturbate.com', 'path': '/'}], 'at': 2}
        self.write(a, 'cam_sessions.json', {'chaturbate': local})
        a.run()
        restored = self.read(a, 'cam_sessions.json')['chaturbate']
        self.assertEqual(restored['user'], 'AccountB')
        self.assertTrue(restored['cookies'][0]['value'].startswith('AccountB:'))
        self.assertEqual(a.unpack(self.remote.blobs[self.remote.manifest], 'manifest')['format'], 2)
        conflict = a.command({'op': 'conflicts'})['items'][0]
        a.command({'op': 'resolve', 'id': conflict['id'], 'choice': 'remote'})
        a.run()
        restored = self.read(a, 'cam_sessions.json')['chaturbate']
        self.assertEqual(restored['user'], 'AccountA')
        self.assertTrue(restored['cookies'][0]['value'].startswith('AccountA:'))

    def test_idle_sync_does_not_publish_again(self):
        a = self.client('a')
        self.write(a, 'settings.json', {'one': 1})
        a.run()
        revision = self.remote.revision
        before = a.state.db.total_changes
        a.run(); a.run()
        self.assertLess(a.state.db.total_changes-before, 30)
        self.assertEqual(self.remote.revision, revision)

    def test_conflict_decision_reaches_both_profiles(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'one': 0}); a.run(); b.run()
        self.write(a, 'settings.json', {'one': 1})
        self.write(b, 'settings.json', {'one': 2})
        a.run(); b.run(); a.run()
        self.assertTrue(a.command({'op': 'conflicts'})['items'])
        item = b.command({'op': 'conflicts'})['items'][0]
        b.command({'op': 'resolve', 'id': item['id'], 'choice': 'remote'})
        b.run(); a.run(); b.run()
        self.assertEqual(self.read(a, 'settings.json')['one'], 1)
        self.assertEqual(self.read(b, 'settings.json')['one'], 1)
        self.assertFalse(a.command({'op': 'conflicts'})['items'])

    def test_corrupt_chunk_never_applies_a_partial_remote_profile(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'one': 1, 'two': 2})
        a.run()
        manifest = a.unpack(self.remote.blobs[self.remote.manifest], 'manifest')
        sha = list(manifest['parts'].values())[-1][0]
        saved = self.remote.blobs[sha]
        self.remote.blobs[sha] = b'corrupt'
        with self.assertRaises(SyncError): b.run()
        self.assertFalse(b.state.meta('import-active'))
        self.assertFalse((b.profile / 'settings.json').exists())
        self.remote.blobs[sha] = saved
        b.run()
        self.assertEqual(self.read(b, 'settings.json'), {'one': 1, 'two': 2})

    def test_apply_failure_rolls_back_preceding_sources(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'settings.json', {'one': 'before'})
        a.run(); b.run()
        self.write(a, 'settings.json', {'one': 'after'})
        self.write(a, 'cam.json', {'wm': 'synthetic'})
        a.run()
        original = b.sources.changed
        failed = [False]
        def once(name, changes):
            if not failed[0]:
                failed[0] = True
                raise OSError('synthetic disk failure')
            original(name, changes)
        b.sources.changed = once
        with self.assertRaises(OSError): b.run()
        self.assertEqual(self.read(b, 'settings.json'), {'one': 'before'})
        b.sources.changed = original
        b.run()
        self.assertEqual(self.read(b, 'settings.json'), {'one': 'after'})

    def test_downloads_are_metadata_without_jobs_or_paths(self):
        a, b = self.client('a'), self.client('b')
        self.write(a, 'download_jobs.json', [{'id': 'test', 'title': 'Saved video', 'file': 'C:/PRIVATE/example.mp4', 'path': 'PRIVATE', 'folder': 'PRIVATE', 'status': 'done'}])
        a.run(); b.run()
        self.assertFalse((b.profile / 'download_jobs.json').exists())
        item = b.command({'op': 'downloads'})['items'][0]
        self.assertEqual(item['title'], 'Saved video')
        self.assertNotIn('PRIVATE', json.dumps(item))

    def test_recover_large_legacy_download_journal_even_when_github_is_unavailable(self):
        b = self.client('receiver')
        self.write(b, 'web_ui.json', {'groups': [{'id': '12345678', 'name': 'Existing group'}]})
        b.sources.collect_files()
        key = 'file/web_ui.json/groups'
        old = b.state.db.execute('SELECT value FROM entries WHERE key=?', (key,)).fetchone()[0]
        b.state.db.execute('UPDATE entries SET base=value,dirty=0 WHERE key=?', (key,))
        b.state.db.execute('INSERT INTO undo VALUES(?,?,?)', (key, old, old))
        b.state.set(key, [])
        # An interrupted beta.4 download saved many new records in entries and undo
        # but had not applied any profile files yet.
        large = [(f'db/star_data.sqlite3/records/{i:06}', b.state.pack({'synthetic': i}, private=False), '00') for i in range(16500)]
        b.state.db.executemany('INSERT INTO entries(key,value,part) VALUES(?,?,?)', large)
        b.state.db.executemany('INSERT INTO undo(key) VALUES(?)', ((row[0],) for row in large))
        b.state.set_meta('import-active', True)
        b.state.set_meta('sources-applying', False)
        b.state.flush()
        self.remote.private = False
        with mock.patch.object(b.state, 'unpack', side_effect=AssertionError('recovery must reuse original blobs')):
            with self.assertRaisesRegex(SyncError, 'nicht privat'):
                b.run()
        self.assertFalse(b.state.meta('import-active'))
        self.assertEqual(list(b.state.keys('db/')), [])
        self.assertEqual(b.state.get(key), self.read(b, 'web_ui.json')['groups'])
        self.assertEqual(b.state.db.execute('SELECT dirty FROM entries WHERE key=?', (key,)).fetchone(), (0,))

    def test_interrupted_apply_rolls_back_committed_rows_but_preserves_new_local_edits(self):
        b = self.client('receiver')
        database = b.profile / 'star_data.sqlite3'
        with closing(sqlite3.connect(database)) as db, db:
            db.executemany("INSERT INTO records VALUES('profiles',?,?)", [('one', '"before one"'), ('two', '"before two"')])
        b.sources.collect_databases()
        b.begin_import()
        for identity in ('one', 'two'):
            key = b.sources.document_key('star_data.sqlite3', 'records', ['profiles', identity])
            pending = b.sources.encode_row(['bucket', 'key', 'payload'], ['profiles', identity, '"imported"'])
            b.receive_document(key, pending)
        b.state.set_meta('sources-applying', True)
        b.state.flush()
        # Simulate the SQLite commit before the end of the interrupted import.
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE records SET payload='\"imported\"' WHERE bucket='profiles'")
            db.execute("UPDATE records SET payload='\"new user edit\"' WHERE key='two'")
        b.cancel.set()
        b.restore_pending()
        self.assertFalse(b.state.meta('import-active'))
        with closing(sqlite3.connect(database)) as db:
            values = dict(db.execute("SELECT key,payload FROM records WHERE bucket='profiles'"))
        self.assertEqual(values['one'], '"before one"')
        self.assertEqual(values['two'], '"new user edit"')

    def test_first_restore_exposes_favorites_and_both_sessions_even_if_bulk_download_fails(self):
        a, b = self.client('sender'), self.client('receiver')
        groups = [{'id': '12345678', 'name': 'Synthetic group', 'items': []}]
        sessions = {site: {'user': site + '-synthetic', 'at': 1, 'cookies': [{'name': 'session', 'value': site + '-test'}]}
                    for site in ('chaturbate', 'stripchat')}
        self.write(a, 'web_ui.json', {'groups': groups, 'favorites': ['synthetic']})
        self.write(a, 'cam_sessions.json', sessions)
        self.write(a, 'playback_history.json', [{'id': 1}])
        a.run()
        before = self.remote.revision
        test = self

        class BulkUnavailable(Transport):
            def blob(self, sha):
                if sha != self.remote.manifest:
                    test.assertTrue(b.status()['personalReady'])
                    test.assertEqual(test.read(b, 'web_ui.json')['groups'], groups)
                    for site, data in sessions.items():
                        loaded = test.read(b, 'cam_sessions.json')[site]
                        test.assertEqual(loaded['user'], data['user'])
                        test.assertEqual(loaded['cookies'][0]['value'], data['cookies'][0]['value'])
                    raise SyncError('Synthetic archive interruption.')
                return super().blob(sha)

        b.transport_factory = lambda token: BulkUnavailable(self.remote)
        with self.assertRaisesRegex(SyncError, 'archive interruption'):
            b.run()
        self.assertFalse((b.profile / 'playback_history.json').exists())
        self.assertEqual(self.read(b, 'web_ui.json')['groups'], groups)
        b.transport_factory = lambda token: Transport(self.remote)
        b.run()
        self.assertEqual(self.read(b, 'playback_history.json'), [{'id': 1}])
        self.assertEqual(self.remote.revision, before, 'a receiver must not republish received data')

    def test_retry_after_upload_failure_does_not_download_the_same_data_again(self):
        a, b = self.client('sender'), self.client('receiver')
        self.write(a, 'playback_history.json', [{'id': 'remote-only'}])
        self.write(b, 'settings.json', {'theme-for-b': 'local change'})
        a.run()
        self.remote.fail_commit = True
        with self.assertRaises(SyncError):
            b.run()
        self.assertEqual(self.read(b, 'playback_history.json'), [{'id': 'remote-only'}])
        self.remote.fail_commit = False

        class ManifestOnly(Transport):
            def blob(self, sha):
                if sha != self.remote.manifest:
                    raise AssertionError('This data was already successfully imported.')
                return super().blob(sha)

        b.transport_factory = lambda token: ManifestOnly(self.remote)
        b.run()
        self.assertEqual(self.read(b, 'settings.json'), {'theme-for-b': 'local change'})


if __name__ == '__main__':
    unittest.main()
