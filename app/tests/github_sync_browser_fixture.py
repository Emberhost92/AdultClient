"""Disposable full UI, fake GitHub and synthetic profiles; no real providers."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_cam_browser_fixture import BrowserFixture
from test_github_sync import Remote, Transport
import github_sync
from github_sync import Sync
from star_store import StarStore


def main():
    remote = Remote()
    github_sync.saved_github_access = lambda: 'synthetic-github-login-on-this-pc'
    with tempfile.TemporaryDirectory(prefix='adultclient-sync-browser-') as folder:
        servers = []
        for index in range(2):
            profile = Path(folder) / str(index)
            profile.mkdir()
            store = StarStore(profile); store.load(); store.db.close()
            sync = Sync(profile, transport=lambda token: Transport(remote))
            class Fixture(BrowserFixture):
                synchronizer = sync

                def do_GET(self):
                    if urlsplit(self.path).path == '/api/github-sync':
                        self._send(200, json.dumps(self.synchronizer.status()), 'application/json', -1)
                    else:
                        super().do_GET()

                def do_POST(self):
                    if urlsplit(self.path).path == '/api/github-sync':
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
            for server, sync in servers:
                sync.close(); server.shutdown(); server.server_close()


if __name__ == '__main__':
    main()
