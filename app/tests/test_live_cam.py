"""Live-cam regressions, without importing the app or touching its profile."""
import ast
import concurrent.futures as futures
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from live_cam_http import CamMediaTransport


def cam_namespace():
    tree = ast.parse((ROOT / "server.py").read_text(encoding="utf-8"))
    functions = {"_cam_cached", "_cam_timeout", "_cam_read", "_cam_all_rooms", "cam_play", "_cam_play_uncached", "split_kodi_url", "rewrite_playlist", "_live_playlist", "Handler", "MediaHandler"}
    selected = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in functions]
    concurrency = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "_CAM_PLAY_CONCURRENCY" for target in node.targets))
    scope = dict(futures=futures, time=time, threading=threading, urllib=urllib, re=re, json=json, socket=socket,
                 BaseHTTPRequestHandler=BaseHTTPRequestHandler, debug_log=lambda *args: None, _stream_log_url=lambda url: urllib.parse.urlsplit(url).hostname,
                 _cam_cache={}, _cam_pending={}, _cam_cache_lock=threading.Lock(),
                 _cam_request=threading.local(), _cam_play_slots=threading.BoundedSemaphore(concurrency),
                 _stream_slots=threading.BoundedSemaphore(48),
                 _CAM_NAME=re.compile(r"^[A-Za-z0-9_-]{2,40}$"), _CAM_CHILD=re.compile(r"underage", re.I))
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / "server.py"), "exec"), scope)
    return scope


class CamSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.cam = cam_namespace()

    def test_36_source_resolvers_can_run_together_without_the_old_eight_slot_gate(self):
        entered = threading.Barrier(37)
        release = threading.Event()
        def resolve(name, stream):
            entered.wait(timeout=3)
            release.wait(4)
            return {"ok": True, "path": "https://example.test/" + name + ".m3u8"}
        self.cam["_sc_play"] = resolve
        with futures.ThreadPoolExecutor(max_workers=36) as pool:
            tasks = [pool.submit(self.cam["cam_play"], {"site": "stripchat", "name": "test_%s" % i}) for i in range(36)]
            try:
                entered.wait(timeout=3)
            finally:
                release.set()
            self.assertTrue(all(task.result(timeout=2)["ok"] for task in tasks))

    def test_media_ports_serve_cam_discovery_but_do_not_expose_other_ui_endpoints(self):
        self.cam.update(note_ui=lambda *args: None, cam_play=lambda query, connection: {"ok": True, "title": query["name"]})
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.cam["MediaHandler"])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%s" % server.server_port
        try:
            request = urllib.request.Request(base + "/api/cam-play?site=stripchat&name=test_35", headers={"Origin": "http://127.0.0.1:8765"})
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(json.load(response)["title"], "test_35")
                self.assertIsNotNone(response.headers.get("Access-Control-Allow-Origin"))
            with self.assertRaises(urllib.error.HTTPError) as failed:
                urllib.request.urlopen(base + "/api/cam-library?part=models", timeout=2)
            self.assertEqual(failed.exception.code, 404)
            failed.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_slow_provider_does_not_block_another_provider(self):
        entered, release = threading.Event(), threading.Event()
        def slow():
            entered.set()
            release.wait(2)
            return {"ok": True, "items": []}
        with futures.ThreadPoolExecutor(max_workers=2) as pool:
            task = pool.submit(self.cam["_cam_cached"], ("slow",), slow)
            self.assertTrue(entered.wait(1))
            try:
                fast = pool.submit(self.cam["_cam_cached"], ("fast",), lambda: {"ok": True, "items": []})
                self.assertTrue(fast.result(timeout=0.3)["ok"])
            finally:
                release.set()
            task.result(timeout=1)

    def test_identical_list_requests_share_one_fetch_and_keep_local_data_separate(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def load():
            calls.append(1)
            entered.set()
            release.wait(2)
            return {"ok": True, "items": [{"name": "test"}]}
        with futures.ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [pool.submit(self.cam["_cam_cached"], ("same",), load) for _ in range(4)]
            self.assertTrue(entered.wait(1))
            release.set()
            results = [task.result(timeout=1) for task in tasks]
        self.assertEqual(len(calls), 1)
        results[0]["items"][0]["local"] = {"fav": True}
        self.assertNotIn("local", results[1]["items"][0])

    def test_all_providers_returns_partial_results_without_waiting_for_slowest(self):
        release = threading.Event()
        def slow(*args):
            release.wait(2)
            return {"ok": True, "items": []}
        with futures.ThreadPoolExecutor(max_workers=4) as pool:
            self.cam.update(_cam_list_pool=pool, _CAM_LIST_WAIT=1.5,
                            _sc_rooms=lambda *args: {"ok": True, "items": [{"site": "stripchat", "name": "test", "viewers": 1}]},
                            _cb_rooms=slow, _bc_rooms=lambda *args: {"ok": True, "items": []},
                            _cs_rooms=lambda *args: {"ok": True, "items": []},
                            _cam_extra_rooms=lambda *args: {"ok": True, "items": []})
            started = time.monotonic()
            try:
                result = self.cam["_cam_all_rooms"]("f", 0)
                self.assertLess(time.monotonic() - started, 0.4)
                self.assertTrue(result["ok"])
                self.assertTrue(result["pending"])
                self.assertEqual(result["items"][0]["name"], "test")
            finally:
                release.set()

    def test_resolver_budget_is_shared_and_cleaned_after_failure(self):
        def fail(*args):
            self.assertLessEqual(self.cam["_cam_timeout"](60), 18)
            self.cam["_cam_request"].deadline = time.monotonic() - 1
            self.cam["_cam_timeout"](8)
        self.cam["_cs_play"] = fail
        self.assertFalse(self.cam["cam_play"]({"site": "camsoda", "name": "test"})["ok"])
        self.assertEqual(self.cam["_cam_timeout"](60), 60)
        self.assertTrue(self.cam["_cam_play_slots"].acquire(blocking=False))
        self.cam["_cam_play_slots"].release()

    def test_chaturbate_play_urls_are_resolved_fresh_each_time(self):
        calls = []
        def resolve(name):
            calls.append(name)
            return {"ok": True, "path": "https://example.test/one-time-%s.m3u8" % len(calls)}
        self.cam["_cb_play"] = resolve
        first = self.cam["cam_play"]({"site": "chaturbate", "name": "test"})
        second = self.cam["cam_play"]({"site": "chaturbate", "name": "test"})
        self.assertNotEqual(first["path"], second["path"])

    def test_trickling_response_cannot_extend_resolver_deadline(self):
        class SlowResponse:
            def read1(self, size):
                time.sleep(0.02)
                return b"x"
        self.cam["_cam_request"].deadline = time.monotonic() + 0.05
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.cam["_cam_read"](SlowResponse(), 100, 8)
        self.assertLess(time.monotonic() - started, 0.2)

    def test_disconnected_browser_stops_further_resolver_requests(self):
        server, browser = socket.socketpair()
        try:
            self.cam["_cam_request"].connection = server
            self.assertEqual(self.cam["_cam_timeout"](8), 8)
            browser.close()
            with self.assertRaises(ConnectionAbortedError):
                self.cam["_cam_timeout"](8)
        finally:
            server.close()
            browser.close()


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections = []
    received_headers = []
    def log_message(self, *args):
        pass
    def handle(self):
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # The cancellation tests deliberately close an active connection.
    def do_GET(self):
        self.connections.append(self.client_address)
        self.received_headers.append(dict(self.headers))
        path = urllib.parse.urlsplit(self.path).path
        status = 200
        headers = {}
        if path == "/redirect":
            status, body, mime = 302, b"", "text/plain"
            headers["Location"] = "/hls/index.m3u8"
        elif path.endswith(".m3u8"):
            body, mime = b'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2,\nsegment.ts\n', "application/vnd.apple.mpegurl"
        elif path == "/fail":
            status, body, mime = 403, b"denied", "text/plain"
        else:
            body, mime = b"0123456789", "video/mp2t"
            if self.headers.get("Range"):
                status, body = 206, body[2:6]
                headers["Content-Range"] = "bytes 2-5/10"
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


class CamTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
    def setUp(self):
        self.transport = CamMediaTransport(use_system_proxy=False)
        Origin.connections.clear()
    def tearDown(self):
        self.transport.close()
    def test_segments_reuse_connection_and_preserve_range_headers(self):
        for _ in range(3):
            response = self.transport.open(self.base + "/segment.ts", {"Range": "bytes=2-5", "Referer": "https://example.test/"})
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(response.read(), b"2345")
            response.close()
        self.assertEqual(len(set(Origin.connections)), 1)
        self.assertEqual(Origin.received_headers[-1]["Referer"], "https://example.test/")
    def test_two_36_camera_segment_waves_reuse_all_connections(self):
        for _ in range(2):
            responses = [self.transport.open(self.base + "/segment.ts", {}) for _ in range(36)]
            for response in responses:
                self.assertEqual(response.read(), b"0123456789")
                response.close()
        self.assertEqual(len(Origin.connections), 72)
        self.assertEqual(len(set(Origin.connections)), 36)
    def test_partially_read_response_is_not_reused(self):
        first = self.transport.open(self.base + "/segment.ts", {})
        self.assertEqual(first.read(1), b"0")
        first.close()
        second = self.transport.open(self.base + "/segment.ts", {})
        second.read()
        second.close()
        self.assertEqual(len(set(Origin.connections)), 2)
    def test_redirect_uses_final_url_and_errors_do_not_poison_pool(self):
        response = self.transport.open(self.base + "/redirect", {})
        self.assertEqual(response.geturl(), self.base + "/hls/index.m3u8")
        response.read()
        response.close()
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.transport.open(self.base + "/fail", {})
        error.exception.close()
        response = self.transport.open(self.base + "/segment.ts", {})
        self.assertEqual(response.read(), b"0123456789")
        response.close()
    def test_proxy_is_scoped_to_cam_and_preserves_playlist_marker(self):
        scope = cam_namespace()
        Handler = scope["Handler"]
        class Proxy(Handler):
            def do_GET(self):
                self._proxy_stream(urllib.parse.urlsplit(self.path).query)
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        proxy.daemon_threads = True
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            with patch("live_cam_http.open_cam_media", side_effect=self.transport.open) as pooled:
                for cam in (False, True):
                    query = urllib.parse.urlencode({"url": self.base + "/hls/index.m3u8", **({"cam": "1"} if cam else {})})
                    with urllib.request.urlopen("http://127.0.0.1:%d/?%s" % (proxy.server_port, query)) as response:
                        playlist = response.read().decode()
                    self.assertEqual("cam=1" in playlist, cam)
                    if not cam:
                        pooled.assert_not_called()
                pooled.assert_called_once()
                segment = playlist.splitlines()[-1]
                with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:%d%s" % (proxy.server_port, segment), headers={"Range": "bytes=2-5"})) as response:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.read(), b"2345")
        finally:
            proxy.shutdown()
            proxy.server_close()


class CamRuntimeTests(unittest.TestCase):
    def test_studio_library_preserves_personal_models_and_complete_following_during_eviction(self):
        script = r'''
import json
import server
def post(value):
    result = server._cam_library_post(json.dumps(value).encode())
    assert result['ok'], result
    return result
post({'op':'model-save','site':'camsoda','name':'Saved_Model','notes':'Preserve notes','rating':4})
post({'op':'fav','site':'camsoda','name':'Favorite_Model','on':True})
group=post({'op':'group-add','name':'Kept group'})
post({'op':'group-item','id':group['id'],'site':'camsoda','name':'Group_Model','on':True})
library=server._cam_library_load()
library['account']['camsoda']=['camsoda:Following_Model']
models=[{'site':'camsoda','name':name,'online':True,'show':'public'} for name in ['Saved_Model','Favorite_Model','Group_Model','Following_Model']]
models += [{'site':'camsoda','name':'Catalog_%s'%index,'online':True,'show':'public'} for index in range(4100)]
server._cam_library_see(models)
for name in ['Saved_Model','Favorite_Model','Group_Model','Following_Model']:
    assert 'camsoda:'+name in library['models'], name
assert library['models']['camsoda:Saved_Model']['personal']['notes']=='Preserve notes'
assert 'camsoda:Favorite_Model' in library['favs']
first=server._cam_library_view({'part':'studio'})
second=server._cam_library_view({'part':'studio','offset':'250'})
assert len(first['items'])==250 and len(second['items'])==250
compact=server._cam_library_view({'part':'studio','compact':'1'})
next_page=server._cam_library_view({'part':'studio','compact':'1','snapshot':compact['snapshot'],'offset':'2000'})
assert len(compact['items'])==2000 and len(next_page['items'])==2000
assert not ({row['name'] for row in compact['items']} & {row['name'] for row in next_page['items']})
assert compact['groups'][0]['items']==['camsoda:Group_Model']
assert first['groups'][0]['items']==['camsoda:Group_Model']
assert not ({row['name'] for row in first['items']} & {row['name'] for row in second['items']})
server._cam_jar=lambda site:(None,'TestAccount')
server._cs_account_rooms=lambda jar:([{'site':'camsoda','name':'Partial_Model','online':True,'show':'public'}],'temporary error')
partial=server._cam_account_favs('camsoda')
assert partial['partial'] and library['account']['camsoda']==['camsoda:Following_Model']
server._cs_account_rooms=lambda jar:([{'site':'camsoda','name':'Complete_Model','online':True,'show':'public'}],'')
complete=server._cam_account_favs('camsoda')
assert not complete['partial'] and library['account']['camsoda']==['camsoda:Complete_Model']
assert library['account_meta']['camsoda']['user']=='TestAccount'
post({'op':'model-delete','site':'camsoda','name':'Group_Model'})
assert 'camsoda:Group_Model' not in library['models']
assert 'camsoda:Group_Model' not in library['groups'][0]['items']
server._cam_list_pool.shutdown(wait=True)
'''
        with tempfile.TemporaryDirectory(prefix="ah-studio-data-test-") as profile:
            env = {**os.environ, "AH_PROFILE": profile, "AH_ADDON": str(ROOT.parent / "AdultHideout" / "_src" / "plugin.video.adulthideout")}
            result = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, env=env, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_real_api_parallel_lists_and_menu_saves_use_an_isolated_profile(self):
        script = r'''
import concurrent.futures, json, threading, time, urllib.request
from pathlib import Path
import server
server._cs_rooms = lambda gender: {"ok": True, "site": "camsoda", "items": [{"site": "camsoda", "name": "Demo_Test", "online": True, "show": "public", "viewers": 1, "tags": [], "stream": ""}]}
server._cs_play = lambda name: {"ok": True, "path": "https://example.test/test.m3u8"}
server._cam_extra_rooms = lambda site,gender,offset: {"ok":True,"site":site,"items":[{"site":site,"name":"Demo_New","online":True,"show":"public","viewers":None}],"paged":False}
server._cam_extra_play = lambda site,name: {"ok":True,"path":"https://example.test/live.m3u8"}
write = server._cam_json_write
def slow_write(path, data):
    time.sleep(0.03)
    write(path, data)
server._cam_json_write = slow_write
api = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler, 8)
threading.Thread(target=api.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % api.server_port
def request(path, body=None):
    raw = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(base + path, data=raw, headers={"Content-Type": "application/json"}), timeout=5) as response:
        return json.load(response)
try:
    assert request("/api/health")["ok"]
    for filename, expected in [("live_cam_domain.js", b"LiveCamDomain"), ("live_cam_store.js", b"LiveCamStore"), ("live_cam_studio.js", b"LiveCamStudio"), ("live_cam_studio.css", b".lc-studio")]:
        with urllib.request.urlopen(base + "/static/" + filename, timeout=5) as response:
            assert response.status == 200
            assert expected in response.read()
            assert ("text/css" if filename.endswith(".css") else "text/javascript") in response.headers["Content-Type"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: request("/api/cam-rooms?site=camsoda&gender=f"), range(4)))
        assert all(result["ok"] for result in results)
        groups = list(pool.map(lambda name: request("/api/cam-library", {"op": "group-add", "name": name}), ["Group A", "Group B"]))
        assert all(group["ok"] for group in groups)
    assert request("/api/cam-user")["ok"]
    connections=request('/api/cam-account')['accounts']
    assert len(connections)==6 and connections['cam4']['accountSupported'] and not connections['cam4']['followingSupported']
    for site in ('cam4','xlovecam'):
        assert request('/api/cam-rooms?site='+site)['items'][0]['site']==site
        assert request('/api/cam-play?site='+site+'&name=Demo_New')['ok']
        assert request('/api/cam-library',{'op':'model-save','site':site,'name':'Demo_New','notes':'New provider note'})['ok']
        assert request('/api/cam-library?part=single&site='+site+'&name=Demo_New')['items'][0]['personal']['notes']=='New provider note'
        assert not request('/api/cam-account',{'op':'login','site':site})['ok']
        assert not request('/api/cam-user',{'op':'refresh','site':site,'requestId':'unsupported-test'})['ok']

    for filename in ("live_cam_user.js","live_cam_user.css","live_cam_analytics.js"):
        with urllib.request.urlopen(base+"/static/"+filename,timeout=5) as response:
            assert response.status==200 and response.read()
    try:
        urllib.request.urlopen(urllib.request.Request(base+"/api/cam-user",headers={"Origin":"https://example.test"}),timeout=5)
        raise AssertionError("Cross-origin account read accepted")
    except urllib.error.HTTPError as error:
        assert error.code==403
    assert request("/api/cam-play?site=camsoda&name=Demo_Test")["ok"]
    saved = json.loads(Path(server.CAM_LIBRARY).read_text(encoding="utf-8"))
    assert "camsoda:Demo_Test" in saved["models"]
    assert len(saved["groups"]) == 2
    assert len(request("/api/cam-library?part=meta")["groups"]) == 2
    note = request("/api/cam-library", {"op": "model-save", "site": "camsoda", "name": "Demo_Test", "notes": "First durable note", "tags": ["own"], "bookmarked": True, "expected_notes_revision": 0})
    assert note["personal"]["notesRevision"] == 1
    stale = request("/api/cam-library", {"op": "model-save", "site": "camsoda", "name": "Demo_Test", "notes": "Must not overwrite", "expected_notes_revision": 0})
    assert stale["conflict"] and not stale["ok"]
    single = request("/api/cam-library?part=single&site=camsoda&name=Demo_Test")
    assert len(single["items"]) == 1 and single["items"][0]["personal"]["notes"] == "First durable note"
    assert single["items"][0]["personal"]["bookmarked"]
    for filename in ("live_cam_single_domain.js", "live_cam_single.js", "live_cam_gallery.js", "live_cam_single.css"):
        with urllib.request.urlopen(base + "/static/" + filename, timeout=5) as response:
            assert response.status == 200 and response.read()
    server._cam_open = lambda *args, **kwargs: (200, b'<section data-testid="bio-tab-about-me-value">Published profile text</section>')
    for provider in ("stripchat", "chaturbate", "bongacams", "camsoda"):
        profile = request("/api/cam-profile?site=" + provider + "&name=Demo_Test")
        assert profile["ok"] and profile["profile"]["id"] == provider + ":Demo_Test"
        assert "Published profile text" in profile["profile"]["bio"]
    jar=server.http.cookiejar.CookieJar()
    server._cam_put_cookie(jar,"sessionid","synthetic-session-only",".chaturbate.com")
    server._cam_session_store("chaturbate","TestAccount",jar)
    server._cb_who=lambda jar:"TestAccount"
    server._cb_account_rooms=lambda jar:([{"site":"chaturbate","name":"Followed_Test","online":True,"show":"public"}],"")
    followed=request("/api/cam-user",{"op":"refresh","site":"chaturbate","requestId":"test-following-http-001"})
    assert followed["ok"] and followed["snapshot"]["complete"]
    preview=request("/api/cam-user",{"op":"preview","account":"chaturbate:TestAccount"})
    request("/api/cam-library",{"op":"model-save","site":"chaturbate","name":"Followed_Test","notes":"Keep HTTP note"})
    assert not request("/api/cam-user",{"op":"commit","preview":preview["preview"]})["ok"]
    preview=request("/api/cam-user",{"op":"preview","account":"chaturbate:TestAccount"})
    committed=request("/api/cam-user",{"op":"commit","preview":preview["preview"]})
    assert committed["ok"] and (Path(server.PROFILE)/"cam_user_backups"/committed["backup"]).exists()
    saved=json.loads(Path(server.CAM_LIBRARY).read_text(encoding="utf-8"))
    assert saved["models"]["chaturbate:Followed_Test"]["personal"]["saved"]
    assert saved["models"]["chaturbate:Followed_Test"]["personal"]["notes"]=="Keep HTTP note"
    assert saved["account_meta"]["chaturbate"]["user"]=="TestAccount"
    server._cam_exchange=lambda *args:(200,json.dumps({"username":"TestAccount","token_balance":123,"num_viewers":None}).encode())
    stat=request("/api/cam-user",{"op":"stats","site":"chaturbate","username":"TestAccount","token":"A"*24})
    assert stat["ok"] and stat["snapshot"]["values"]["num_viewers"] is None
    safe=Path(server.PROFILE,"cam_user_snapshots.json").read_text(encoding="utf-8")
    assert "synthetic-session-only" not in safe and "A"*24 not in safe
    def connect_synthetic(site):
        jar=server.http.cookiejar.CookieJar()
        server._cam_put_cookie(jar,"synthetic_session","test-only-session-"+site,"."+site+".com")
        server._cam_session_store(site,"Parallel_"+site,jar)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(connect_synthetic,("stripchat","chaturbate","bongacams","camsoda")))
    sessions=server._cam_sessions()
    assert all(sessions[site]["user"]=="Parallel_"+site for site in ("stripchat","chaturbate","bongacams","camsoda"))
finally:
    api.shutdown()
    api.server_close()
    server._cam_list_pool.shutdown(wait=True)
'''
        with tempfile.TemporaryDirectory(prefix="ah-live-api-test-") as profile:
            env = {**os.environ, "AH_PROFILE": profile, "AH_ADDON": str(ROOT.parent / "AdultHideout" / "_src" / "plugin.video.adulthideout")}
            result = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, env=env, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))


if __name__ == "__main__":
    unittest.main()


class CamCertificateTests(unittest.TestCase):
    def test_live_media_adds_available_ca_bundle_without_disabling_verification(self):
        import ssl
        import certifi
        transport=CamMediaTransport(use_system_proxy=False)
        with patch('live_cam_http.ssl.create_default_context',wraps=ssl.create_default_context) as create:
            context=transport.tls_context()
            self.assertIs(context,transport.tls_context())
            self.assertEqual(create.call_count,1)
            self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            self.assertGreater(len(context.get_ca_certs()),0)
        self.assertTrue(Path(certifi.where()).is_file())
