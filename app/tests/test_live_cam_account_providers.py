import ast
import base64
import http.cookiejar
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import live_cam_providers
from live_cam_account_providers import WebsiteAccounts


class WebsiteAccountTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.saved = [], []
        self.authenticated = False
        self.challenge = False
        self.reject = False
        self.identity_unavailable = False
        self.b = {'_CAM_UA': 'test', '_cam_exchange': self.exchange,
                  '_cam_blocked': lambda value: '<title>Just a moment' in value,
                  '_cam_put_cookie': self.cookie,
                  '_cam_session_store': lambda *args: self.saved.append(args)}
        self.accounts = WebsiteAccounts(self.b)

    @staticmethod
    def cookie(jar, name, value, domain):
        jar.set_cookie(http.cookiejar.Cookie(0, name, value, None, False, domain, True,
                                            domain.startswith('.'), '/', True, True, None,
                                            True, None, None, {}))

    def exchange(self, url, headers, data, timeout, limit, jar):
        self.calls.append((url, headers, data))
        site = 'cam4' if 'cam4.com/' in url else 'xlovecam'
        self.cookie(jar, 'JSESSIONID' if site == 'cam4' else 'PHPSESSID', 'synthetic-session',
                    '.cam4.com' if site == 'cam4' else 'www.xlovecam.com')
        if url.endswith('/en/login/'):
            value = '<script type="application/json" id="app-data">' + json.dumps({'Config': {'csrfProtectionToken': 'csrf-token'}, 'user': {'authPayload': 'identity-payload' if self.authenticated else ''}}) + '</script>'
            return 200, value.encode()
        if url.endswith('/login/popup/'):
            value = {'content': {'loginForm': {'securityToken': 'login-token', 'captcha': {'google': int(self.challenge), 'equation': 0}}, 'passwordKey': '10,20,30'}}
        elif url.endswith('/user/info/'):
            if self.identity_unavailable:
                return 503, b'not available'
            value = {'content': {'userInfo': {'isAuth': int(self.authenticated), 'nickname': 'VerifiedUser' if self.authenticated else 'Guest'}}}
        elif url.endswith('/login/user'):
            if self.identity_unavailable and self.authenticated:
                return 503, b'not available'
            value = {'userId': 123 if self.authenticated else 0, 'username': 'VerifiedUser' if self.authenticated else None}
        else:
            if self.reject:
                return 401, b'{"error":"invalid_password"}'
            if self.challenge:
                return 200, b'{"status":"TWO_FA_REQUIRED","username":"InputOnly"}'
            self.authenticated = True
            value = {'content': {'success': 1}} if site == 'xlovecam' else {'userId': 123, 'username': 'InputOnly'}
        return 200, json.dumps(value).encode()

    def test_both_logins_store_only_independently_verified_account_and_sessions(self):
        for site in ('cam4', 'xlovecam'):
            with self.subTest(site=site):
                self.authenticated = False
                self.assertEqual(self.accounts.login(site, 'InputOnly', 'p ä &+!?'), ('VerifiedUser', ''))
                self.assertEqual(self.saved[-1][0:2], (site, 'VerifiedUser'))
                self.assertNotIn('p ä &+!?', repr(self.saved))
        cam4 = next(call for call in self.calls if call[0].endswith('/rest/v2.0/login'))
        self.assertEqual(json.loads(cam4[2])['password'], 'p ä &+!?')
        self.assertTrue(all(url.startswith('https://www.') for url, *_ in self.calls))

    def test_xlove_uses_current_csrf_and_login_token_and_website_password_format(self):
        import urllib.parse
        password = 'p ä &+!?'
        self.accounts.login('xlovecam', 'InputOnly', password)
        submit = next(call for call in self.calls if call[0].endswith('/login/submit/'))
        fields = urllib.parse.parse_qs(submit[2].decode(), keep_blank_values=True)
        self.assertEqual(fields['csrfProtectionToken'], ['csrf-token'])
        self.assertEqual(fields['token'], ['login-token'])
        self.assertEqual(fields['password'], [''])
        raw = base64.b64decode(fields['passwordEncoded'][0][4:])
        size = raw[0] ^ 10
        self.assertEqual(bytes(c ^ [10,20,30][(i+1)%3] for i,c in enumerate(raw[1:]))[:size].decode(), password)
        self.assertEqual(submit[1]['Content-Type'], 'application/x-www-form-urlencoded')
        who = next(call for call in self.calls if call[0].endswith('/user/info/'))
        self.assertEqual(urllib.parse.parse_qs(who[2].decode())['authPayload'], ['identity-payload'])

    def test_rejected_password_and_challenges_never_replace_existing_session(self):
        for site in ('cam4', 'xlovecam'):
            for reason in ('reject', 'challenge'):
                with self.subTest(site=site, reason=reason):
                    self.reject = reason == 'reject'; self.challenge = reason == 'challenge'
                    self.authenticated = False
                    name, error = self.accounts.login(site, 'InputOnly', 'keep-secret')
                    self.assertEqual(name, ''); self.assertTrue(error)
                    self.assertNotIn('keep-secret', error); self.assertEqual(self.saved, [])

    def test_success_body_without_confirmed_current_identity_is_not_login(self):
        self.identity_unavailable = True
        for site in ('cam4','xlovecam'):
            self.authenticated = False
            self.assertFalse(self.accounts.login(site, 'InputOnly', 'secret')[0])
        self.assertEqual(self.saved, [])

    def test_guest_identity_is_never_connected(self):
        for site in ('cam4','xlovecam'):
            self.assertEqual(self.accounts.who(site, http.cookiejar.CookieJar()), '')
            self.assertFalse(self.accounts.session_take(site, 'synthetic-session')[0])
        self.assertEqual(self.saved, [])

    def test_cam4_multi_cookie_import_uses_only_allowed_names_and_fixed_domain(self):
        self.authenticated = True
        self.assertEqual(self.accounts.session_take('cam4', 'JSESSIONID=synthetic-first; cam4_SESSION_ID=synthetic-second; INGRESSCOOKIE=sticky-cookie; evil=not-saved; Domain=evil.test'), ('VerifiedUser', ''))
        jar = self.saved[-1][2]
        self.assertEqual({c.name for c in jar}, {'JSESSIONID', 'cam4_SESSION_ID', 'INGRESSCOOKIE'})
        self.assertTrue(all(c.domain == '.cam4.com' for c in jar))

    def test_xlove_session_accepts_raw_or_named_values(self):
        self.authenticated = True
        for value in ('synthetic-session', 'PHPSESSID=synthetic-session'):
            self.assertEqual(self.accounts.session_take('xlovecam', value), ('VerifiedUser', ''))
            self.assertEqual({c.name for c in self.saved[-1][2]}, {'PHPSESSID'})

    def test_unreadable_session_never_touches_provider_or_storage(self):
        for value in ('', None, 'Domain=evil.test', 'JSESSIONID=bad\x00value', 'x'*9000):
            self.assertFalse(self.accounts.session_take('cam4', value)[0])
        self.assertEqual(self.calls, []); self.assertEqual(self.saved, [])

    def test_malformed_public_responses_and_external_redirect_never_persist(self):
        for payload in (b'[]', b'not json', b'{"redirectUri":"https://evil.test/"}'):
            self.b['_cam_exchange'] = lambda *args: (200, payload)
            for site in ('cam4', 'xlovecam'):
                self.assertFalse(self.accounts.login(site, 'InputOnly', 'secret')[0])
        self.assertEqual(self.saved, [])

    def test_password_key_validation(self):
        for key in ('', '256,1', '1,no', [], '1'):
            with self.assertRaises(ValueError): self.accounts.xlove_password('abc', key)

    def test_server_dispatches_both_login_and_session_and_exposes_separate_following_capability(self):
        tree = ast.parse((ROOT/'server.py').read_text(encoding='utf-8'))
        names = {'cam_account_post', '_cam_site', '_cam_login_fields', '_cam_account_public', '_cam_account_favs'}
        temporary = tempfile.TemporaryDirectory(prefix='account-dispatch-')
        self.addCleanup(temporary.cleanup)
        scope = {'PROFILE': temporary.name, 'json': json, 're': re, '_CAM_SITES': live_cam_providers.SITES,
                 '_CAM_ACCOUNT_SITES': live_cam_providers.ACCOUNT_SITES, 'live_cam_providers': live_cam_providers,
                 '_cam_sessions': lambda: {'cam4': {'cookies':[{}], 'user':'VerifiedUser'}}}
        exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names], type_ignores=[]), 'server.py', 'exec'), scope)
        public = scope['_cam_account_public']()
        self.assertTrue(public['cam4']['on']); self.assertTrue(public['xlovecam']['accountSupported'])
        self.assertFalse(public['cam4']['followingSupported']); self.assertTrue(public['chaturbate']['followingSupported'])
        for site in ('cam4', 'xlovecam'):
            with patch.object(WebsiteAccounts, 'login', return_value=('VerifiedUser','')) as login:
                result = scope['cam_account_post'](json.dumps({'op':'login','site':site,'username':'InputOnly','password':'secret'}).encode())
                self.assertTrue(result['ok']); login.assert_called_once_with(site,'InputOnly','secret')
            with patch.object(WebsiteAccounts, 'session_take', return_value=('VerifiedUser','')) as session:
                self.assertTrue(scope['cam_account_post'](json.dumps({'op':'session','site':site,'session':'synthetic'}).encode())['ok'])
                session.assert_called_once_with(site,'synthetic')
            self.assertFalse(scope['cam_account_post'](json.dumps({'op':'favs','site':site}).encode())['ok'])


if __name__ == '__main__': unittest.main()
