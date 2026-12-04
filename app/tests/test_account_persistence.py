import ast
import http.cookiejar
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from account_vault import Vault, atomic, canonical
from live_cam_account import AccountHub


class PersistenceTests(unittest.TestCase):
    def test_chaturbate_statistics_key_survives_new_hub_and_is_not_public(self):
        with tempfile.TemporaryDirectory() as folder:
            backend = {'PROFILE': folder, 'urllib': urllib, 'http': http, '_CAM_UA': 'test',
                       '_cam_json_read': lambda path: json.loads(Path(path).read_bytes()) if Path(path).exists() else {},
                       '_cam_json_write': lambda path, value: atomic(path, canonical(value)),
                       '_cam_account_public': lambda: {}}
            backend['_cam_exchange'] = lambda *args: (200, canonical({'username': 'Synthetic', 'token_balance': 1}))
            hub = AccountHub(backend)
            hub.statistics({'site': 'chaturbate', 'username': 'Synthetic', 'token': 'a' * 24})
            reloaded = AccountHub(backend)
            result = reloaded.statistics({'site': 'chaturbate'})
            self.assertEqual(result['snapshot']['user'], 'Synthetic')
            self.assertTrue(reloaded.public()['credentials']['chaturbate:statistics']['tokenSaved'])
            self.assertNotIn('a' * 24, json.dumps(reloaded.public()))
            reloaded.handle(canonical({'op': 'forget-statistics'}))
            self.assertFalse(Vault(folder).get('chaturbate:statistics'))

    def test_both_providers_restore_cookie_attributes_without_network(self):
        with tempfile.TemporaryDirectory() as folder:
            tree = ast.parse((Path(__file__).resolve().parents[1] / 'server.py').read_text(encoding='utf-8'))
            names = {'_cam_sessions', '_cam_session_store', '_cam_jar'}
            backend = {'CAM_SESSION': str(Path(folder) / 'sessions.json'), 'threading': threading, 'http': http, 'time': time,
                       '_cam_session_lock': threading.RLock(),
                       '_cam_json_read': lambda path: json.loads(Path(path).read_bytes()) if Path(path).exists() else {},
                       '_cam_json_write': lambda path, value: atomic(path, canonical(value))}
            exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names], type_ignores=[]), 'cookie-persistence', 'exec'), backend)
            for site in ('stripchat', 'chaturbate'):
                jar = http.cookiejar.CookieJar()
                for i in range(20):
                    jar.set_cookie(http.cookiejar.Cookie(0, 'test'+str(i), 'synthetic', None, False, '.'+site+'.com', True, True, '/', True, True, 4000000000, False, None, None, {'HttpOnly': None, 'SameSite': 'Lax'}))
                backend['_cam_session_store'](site, 'Synthetic', jar)
                restored, username = backend['_cam_jar'](site)
                self.assertEqual(username, 'Synthetic')
                self.assertEqual(len(list(restored)), 20)
                self.assertTrue(all(c.secure and c.expires == 4000000000 and c.has_nonstandard_attr('HttpOnly') for c in restored))


if __name__ == '__main__':
    unittest.main()
