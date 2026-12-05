"""Disposable full UI, fake GitHub and synthetic profiles; no real providers."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_cam_browser_fixture import BrowserFixture
from test_github_sync import Remote, Transport
import github_sync
from github_sync import Sync
from star_store import StarStore


def main():
    remote = Remote()
    gates = {name: threading.Event() for name in ('upload', 'download')}
    calls = dict.fromkeys(gates, 0)
    calls_lock = threading.Lock()

    def wait_on_second_packet(direction):
        with calls_lock:
            calls[direction] += 1
            hold = calls[direction] == 2
        if hold:
            gates[direction].wait(timeout=20)

    class TestTransport(Transport):
        def put_blob(self, raw):
            wait_on_second_packet('upload')
            return super().put_blob(raw)

        def blob(self, sha):
            if sha != remote.manifest:
                wait_on_second_packet('download')
            return super().blob(sha)

    github_sync.saved_github_access = lambda: 'synthetic-github-login-on-this-pc'
    with tempfile.TemporaryDirectory(prefix='adultclient-sync-browser-') as folder:
        servers = []
        for index in range(2):
            profile = Path(folder) / str(index)
            profile.mkdir()
            if index == 0:
                (profile / 'settings.json').write_text(json.dumps({f'fixture{i}': i for i in range(8)}))
                (profile / 'web_ui.json').write_text(json.dumps({'groups': [{'id': '12345678', 'name': 'Transfer-Testgruppe', 'items': [], 'children': []}]}))
            store = StarStore(profile); store.load(); store.db.close()
            sync = Sync(profile, transport=lambda token: TestTransport(remote))
            def notify_profile_change(name, changes, synchronizer=sync):
                if name == 'web_ui.json':
                    synchronizer.state.set_meta('uiChangedAt', time.time())
            sync.sources.changed = notify_profile_change
            class Fixture(BrowserFixture):
                synchronizer = sync

                def do_GET(self):
                    path = urlsplit(self.path).path
                    if path == '/api/github-sync':
                        self._send(200, json.dumps(self.synchronizer.status()), 'application/json', -1)
                    elif path == '/api/distribution':
                        self._send(404, '{"ok":false,"error":"Kein Update-Dienst im Testprofil."}', 'application/json', -1)
                    elif path == '/api/ui' and (ui := self.synchronizer.profile / 'web_ui.json').exists():
                        profile_ui = {'theme': {}, 'groups': [], 'favorites': [], 'recent': []}
                        profile_ui.update(json.loads(ui.read_bytes()))
                        self._send(200, json.dumps(profile_ui), 'application/json', -1)
                    else:
                        super().do_GET()

                def do_POST(self):
                    url = urlsplit(self.path)
                    if url.path == '/__test__/continue-sync':
                        gates[parse_qs(url.query)['direction'][0]].set()
                        self._send(200, '{"ok":true}', 'application/json', -1)
                    elif url.path == '/api/github-sync':
                        raw = self.rfile.read(int(self.headers['Content-Length']))
                        try:
                            value = self.synchronizer.command(json.loads(raw))
                        except Exception:
                            value = {'ok': False, 'error': 'Testaktion fehlgeschlagen.'}
                        self._send(200, json.dumps(value), 'application/json', -1)
                    else:
                        super().do_POST()
            server = ThreadingHTTPServer(('127.0.0.1', 20808 + index), Fixture)
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append((server, sync))
        print('Disposable sync fixtures ready on 20808 and 20809', flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            for gate in gates.values():
                gate.set()
            for server, sync in servers:
                sync.close(); server.shutdown(); server.server_close()


if __name__ == '__main__':
    main()
