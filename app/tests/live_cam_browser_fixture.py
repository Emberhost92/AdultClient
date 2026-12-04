"""Full production UI with synthetic cam data and a public HLS test video.

Run with python -B tests/live_cam_browser_fixture.py. No real app profile,
account, provider API or background synchronisation is used.
"""
import argparse
import json
import threading
import time
import urllib.parse
from http.server import ThreadingHTTPServer

from test_live_cam import ROOT, cam_namespace

scope = cam_namespace()
Handler = scope["Handler"]
TEST_VIDEO = "https://storage.googleapis.com/shaka-demo-assets/angel-one-hls/hls.m3u8"
ROOMS = [{"site": "stripchat", "name": name, "stream": "demo_" + str(index),
          "online": True, "show": "public", "viewers": 50 - index, "subject": "Synthetic test room",
          "thumb": "/api/image?url=test", "tags": ["test"], "hd": True}
         for index, name in enumerate(["Demo_Alpha", "Demo_Beta", "Demo_Gamma", "Demo_Slow", "Demo_Error"])]
TEST_ORIGINS = []
VIDEOS = {}
LOCAL_VIDEO = False
BASE_ORIGIN = ''


class BrowserFixture(Handler):
    favs = []
    calls = []
    groups = []
    personal = {}
    note_fail = False
    profile_fail = False
    profile_reads = 0
    note_calls = []
    connections = {}
    account_snapshots = {}
    account_stats = {}
    def handle(self):
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if parsed.path.startswith('/static/'):
            source = ROOT / 'static' / parsed.path.rsplit('/', 1)[-1]
            if parsed.path != '/static/' + source.name or not source.is_file() or source.suffix not in ('.js', '.css', '.json', '.ttf'):
                self._send(404, 'Not found')
                return
            mime = {'.css':'text/css', '.js':'text/javascript', '.json':'application/json', '.ttf':'font/ttf'}[source.suffix]
            self._send(200, source.read_bytes(), mime, -1)
            return
        if parsed.path == '/__test__/official-room':
            self._send(200, '<!doctype html><meta charset="utf-8"><title>Offizielle Test-Raumseite</title><body style="margin:0;display:flex;height:100vh;background:#203c51;color:white"><main style="flex:1"><h2>Öffentlicher Test-Raum</h2>Einbettungsprüfung ohne echten Anbieter.</main><aside style="width:240px;background:#573751">Chat-Testbereich</aside></body>')
            return
        if parsed.path == '/__test__/video-factory':
            self._send(200, '''<!doctype html><html lang="de"><meta charset="utf-8"><title>Lokale Testvideos erzeugen</title><button id="go">Testvideos erzeugen</button><p id="note">Zwei bewegte Testbilder mit unterschiedlichen Seitenverhältnissen.</p><script>
            document.querySelector('#go').onclick=async()=>{
              document.querySelector('#go').disabled=true;document.querySelector('#note').textContent='Erzeuge zwei echte Videodateien …';
              const audio=new AudioContext();await audio.resume();
              await Promise.all(['portrait','landscape'].map(async(kind)=>{
                const canvas=document.createElement('canvas');canvas.width=kind==='portrait'?240:426;canvas.height=kind==='portrait'?426:240;
                document.body.append(canvas);const ctx=canvas.getContext('2d');let tick=0,done=false;
                const draw=()=>{if(done)return;tick++;ctx.fillStyle=kind==='portrait'?'#19445c':'#543557';ctx.fillRect(0,0,canvas.width,canvas.height);ctx.fillStyle='#78ddbb';ctx.fillRect((tick*4)%(canvas.width+50)-50,30,50,canvas.height-60);ctx.fillStyle='white';ctx.font='22px sans-serif';ctx.fillText(kind,20,60);ctx.fillText(String(tick),20,95);requestAnimationFrame(draw);};draw();
                const stream=canvas.captureStream(24),osc=audio.createOscillator(),gain=audio.createGain(),destination=audio.createMediaStreamDestination();gain.gain.value=.015;osc.connect(gain);gain.connect(destination);osc.start();stream.addTrack(destination.stream.getAudioTracks()[0]);
                const mime=['video/webm;codecs=vp8,opus','video/webm'].find(m=>MediaRecorder.isTypeSupported(m));const recorder=new MediaRecorder(stream,{mimeType:mime,videoBitsPerSecond:400000});const chunks=[];
                recorder.ondataavailable=e=>chunks.push(e.data);const stopped=new Promise(resolve=>recorder.onstop=resolve);recorder.start(500);setTimeout(()=>recorder.stop(),7000);await stopped;done=true;osc.stop();stream.getTracks().forEach(t=>t.stop());
                await fetch('/__test__/video/'+kind+'.webm',{method:'POST',body:new Blob(chunks,{type:mime})});
              }));await audio.close();document.querySelector('#note').textContent='Beide Testvideos bereit.';
            };</script></html>''')
            return
        if parsed.path.startswith('/__test__/video/'):
            blob = VIDEOS.get(parsed.path)
            if blob is None:
                self._send(404, 'Noch kein Testvideo')
                return
            start, end, status = 0, len(blob) - 1, 200
            byte_range = self.headers.get('Range', '')
            if byte_range.startswith('bytes='):
                left, right = byte_range[6:].split('-', 1)
                start = int(left or 0)
                end = min(end, int(right) if right else end)
                status = 206
            self.send_response(status)
            self.send_header('Content-Type', 'video/webm')
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(max(0, end-start+1)))
            if status == 206:
                self.send_header('Content-Range', 'bytes %s-%s/%s' % (start, end, len(blob)))
            self._cors()
            self.end_headers()
            self.wfile.write(blob[start:end+1])
            return
        if parsed.path == "/":
            page = (ROOT / "static/app.html").read_text(encoding="utf-8")
            page = page.replace('const MEDIA = "http://127.0.0.1:8766";', 'const MEDIA = location.origin;')
            page = page.replace('const MULTI_ORIGINS = [];', 'const MULTI_ORIGINS = ' + json.dumps(TEST_ORIGINS) + ';')
            page = page.replace('for (let port = 8767; port <= 8786; port += 1) MULTI_ORIGINS.push("http://127.0.0.1:" + port);', '')
            page = page.replace('<title>AdultHideout</title>', '<title>Live-Cam Testbetrieb</title>')
            video_label = 'lokale Testvideos im Hoch- und Querformat' if LOCAL_VIDEO else 'öffentliches HLS-Testvideo'
            page = page.replace('<body>', '<body><p style="padding:8px;background:#243b55">Testbetrieb: synthetische Räume, ' + video_label + '. Keine persönlichen Daten.</p>')
            # Observe real presented frames, rather than treating an attached
            # video or advancing audio/currentTime as successful playback.
            instrumentation = '''<script>
            for (const type of ['dragstart','drop','dragend']) document.addEventListener(type, e => console.info('fixture-drag',type,e.target.closest('[data-model]')?.dataset.model||e.target.className),true);
            new MutationObserver(() => {
              document.querySelectorAll('video').forEach(video => {
                if (video.dataset.testFrames !== undefined) return;
                video.dataset.testFrames = '0';
                video.loop = true;
                if (video.requestVideoFrameCallback) {
                  const frame = () => {
                    if (!video.isConnected) return;
                    video.dataset.testFrames = String(Number(video.dataset.testFrames) + 1);
                    video.requestVideoFrameCallback(frame);
                  };
                  video.requestVideoFrameCallback(frame);
                }
              });
            }).observe(document.body, {childList: true, subtree: true});
            </script>'''
            page = page.replace('// The Live-Cam workspace modules', "window.LiveCamDomain.publicURL = identity => location.origin + '/__test__/official-room?identity=' + encodeURIComponent(identity);\n// The Live-Cam workspace modules")
            page = page.replace('</body>', instrumentation + '</body>')
            self._send(200, page)
            return
        if parsed.path == "/api/stream":
            self._proxy_stream(parsed.query)
            return
        if parsed.path == "/api/image":
            self._send(200, '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#284c67"/><text x="90" y="95" fill="white">Live-Cam Test</text></svg>', "image/svg+xml")
            return
        payload = {"ok": True, "items": []}
        if parsed.path == "/api/catalog":
            payload = {"sites": [], "recent": [], "favorites": []}
        elif parsed.path == "/api/ui":
            payload = {"theme": {}, "groups": [], "favorites": [], "recent": []}
        elif parsed.path == "/api/prefs":
            payload = {"sort": "0", "sorts": [{"id": "0", "label": "A–Z"}]}
        elif parsed.path == "/api/cam-rooms":
            payload = {"ok": True, "items": [room for room in ROOMS if query.get('site', 'all') in ('all', room['site'])], "site": query.get('site', 'all'), "paged": False}
        elif parsed.path == '/api/cam-profile':
            BrowserFixture.profile_reads += 1
            identity=query.get('site','')+':'+query.get('name','')
            payload={'ok': False, 'error': 'Kontrollierter Profilfehler'} if self.profile_fail else {'ok': True, 'profile': {'id':identity, 'displayName':query.get('name'), 'bio':'Öffentlicher synthetischer Profiltext', 'sections':[{'label':'Interessen','text':'Testprofil für die Singlecam-Prüfung'}], 'tags':['test','portrait'], 'links':['https://example.com/public-profile'], 'sourceUrl':'https://'+query.get('site','')+'.com/'+query.get('name','')+'/', 'observedAt':int(time.time()*1000), 'parserVersion':1}}
        elif parsed.path == '/api/cam-user':
            payload={'ok':True,'connections':self.connections,'accounts':self.account_snapshots,'stats':self.account_stats}
        elif parsed.path == '/api/cam-account':
            payload={'ok':True,'accounts':self.connections}
        elif parsed.path == "/api/cam-library":
            part = query.get("part", "meta")
            rows = [dict(room) for room in ROOMS if query.get("q", "").lower() in room["name"].lower()]
            if part == 'single':
                rows=[row for row in rows if row['site']==query.get('site') and row['name']==query.get('name')]
            if part == "favs":
                rows = [row for row in rows if row["site"] + ":" + row["name"] in self.favs]
            for row in rows:
                row['personal'] = self.personal.get(row['site']+':'+row['name'], {})
                row['fav'] = row['site']+':'+row['name'] in self.favs
                row['accountFav'] = int(row['name'].split('_')[-1]) % 3 == 0 if row['name'].split('_')[-1].isdigit() else False
            offset = int(query.get('offset', 0))
            payload = {"ok": True, "items": [] if part == "meta" else rows[offset:offset+(250 if part == 'studio' else 60)], "total": len(rows), "count": len(ROOMS), "favs": self.favs, "groups": self.groups, "accounts": {}}
        elif parsed.path == "/api/cam-play":
            self.calls.append({"name": query.get("name"), "at": time.monotonic()})
            if query.get("name") == "Demo_Slow":
                time.sleep(2)
            last = query.get('name','').split('_')[-1]
            path = BASE_ORIGIN + '/__test__/video/' + ('portrait' if last.isdigit() and int(last) % 2 else 'landscape') + '.webm' if LOCAL_VIDEO else TEST_VIDEO
            payload = {"ok": False, "error": "Kontrollierter Testfehler"} if query.get("name") == "Demo_Error" else {"ok": True, "path": path, "sources": [{"label": "Live", "path": path}], "title": query.get("name"), "facts": {"site": query.get('site')}}
        elif parsed.path == "/__test__/metrics":
            payload = {"calls": self.calls, 'notes':self.note_calls, 'profile_reads':self.profile_reads}
        elif parsed.path == "/api/cam-key":
            payload = {"ok": True, "has_key": False}
        self._send(200, json.dumps(payload), "application/json; charset=utf-8", -1)

    def do_POST(self):
        if self.path.startswith('/__test__/video/'):
            length = int(self.headers.get('Content-Length', 0))
            if length > 10_000_000:
                self._send(413, 'Zu groß')
                return
            VIDEOS[self.path] = self.rfile.read(length)
            self._send(200, '{"ok":true}', 'application/json')
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == '/api/cam-account':
            site=body.get('site');op=body.get('op')
            if op=='login' and body.get('username')=='RejectedAccount':
                self._send(200,json.dumps({'ok':False,'error':'Test: Zugang abgelehnt.'}),'application/json');return
            if op=='logout':self.connections.pop(site,None)
            elif op in ('login','session'):self.connections[site]={'on':True,'user':body.get('username') or 'FixtureAccount'}
            self._send(200,json.dumps({'ok':True,'user':self.connections.get(site,{}).get('user'),'accounts':self.connections}),'application/json');return
        if self.path == '/api/cam-user':
            import uuid
            op=body.get('op');site=body.get('site','chaturbate');user=self.connections.get(site,{}).get('user','FixtureAccount');result={'ok':True}
            if op=='refresh':
                items=[r for i,r in enumerate(ROOMS) if r['site']==site and i%3==0];snap={'id':uuid.uuid4().hex,'site':site,'user':user,'at':int(time.time()*1000),'items':items,'observedCount':len(items),'complete':site in ('chaturbate','stripchat'),'warning':'Test-Ausschnitt' if site in ('bongacams','camsoda') else '', 'history':[]};self.account_snapshots[site+':'+user]=snap;result['snapshot']=snap
            elif op=='stats':
                user=body.get('username');snapshot={'id':uuid.uuid4().hex,'site':'chaturbate','user':user,'at':int(time.time()*1000),'source':'https://chaturbate.com/statsapi/','values':{'token_balance':123,'num_followers':456,'num_viewers':7,'tips_in_last_hour':None}};self.account_stats.setdefault('chaturbate:'+user,[]).append(snapshot);result['snapshot']=snapshot
            elif op=='preview':
                snap=self.account_snapshots[body['account']];result.update(preview='fixture-preview',count=len(snap['items']),alreadySaved=0,newlySaved=len(snap['items']),complete=snap['complete'],sample=[r['site']+':'+r['name'] for r in snap['items'][:3]])
            elif op=='commit':result.update(count=3,backup='fixture-backup.json')
            elif op=='clear-stats':self.account_stats.pop(body.get('account'),None)
            self._send(200,json.dumps(result),'application/json');return
        if self.path == "/api/cam-library" and body.get("op") == "fav":
            key = body["site"] + ":" + body["name"]
            if body.get("on") and key not in self.favs:
                self.favs.append(key)
            elif not body.get("on") and key in self.favs:
                self.favs.remove(key)
        if self.path == '/__test__/control':
            for name in ('note_fail','profile_fail'):
                if name in body:
                    setattr(BrowserFixture,name,bool(body[name]))
            if isinstance(body.get('restore_personal'), dict):
                BrowserFixture.personal = body['restore_personal']
            if isinstance(body.get('restore_groups'), list):
                BrowserFixture.groups = body['restore_groups']
            if isinstance(body.get('restore_favs'), list):
                BrowserFixture.favs = body['restore_favs']
            self._send(200, '{"ok":true}', 'application/json')
            return
        op = body.get('op')
        if op == 'model-save':
            identity=body['site']+':'+body['name']
            personal=self.personal.get(identity,{}).copy()
            if 'notes' in body or 'tags' in body:
                BrowserFixture.note_calls.append({'identity':identity,'revision':body.get('expected_notes_revision'),'length':len(body.get('notes',''))})
                if self.note_fail:
                    self._send(200, '{"ok":false,"error":"Kontrollierter Notiz-Speicherfehler"}', 'application/json')
                    return
                if 'expected_notes_revision' in body and body['expected_notes_revision']!=personal.get('notesRevision',0):
                    self._send(200,json.dumps({'ok':False,'conflict':True,'personal':personal,'error':'Notizkonflikt im Test'}),'application/json')
                    return
                personal['notesRevision']=personal.get('notesRevision',0)+1
            personal.update({k:body[k] for k in ('notes','tags','rating','priority','bookmarked','compare') if k in body})
            personal['saved']=True
            self.personal[identity]=personal
            self._send(200,json.dumps({'ok':True,'personal':personal}),'application/json')
            return
        if op == 'group-add':
            self.groups.append({'id':'group_'+str(len(self.groups)), 'name':body['name'], 'items':[]})
        elif op == 'group-item':
            for group in self.groups:
                if group['id'] == body['id']:
                    identity = body['site']+':'+body['name']
                    if body.get('on') and identity not in group['items']:
                        group['items'].append(identity)
                    elif not body.get('on') and identity in group['items']:
                        group['items'].remove(identity)
        self._send(200, json.dumps({"ok": True, "id": self.groups[-1]['id'] if self.groups else '', "favs": self.favs, "groups": self.groups}), "application/json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=19876)
    parser.add_argument("--rooms", type=int, default=5)
    parser.add_argument("--providers", action='store_true')
    parser.add_argument("--local-video", action='store_true')
    parser.add_argument("--stale-status", action='store_true')
    args = parser.parse_args()
    LOCAL_VIDEO = args.local_video
    BASE_ORIGIN = 'http://127.0.0.1:%s' % args.port
    if args.rooms != 5:
        ROOMS = [dict(ROOMS[0], name="Demo_%03d" % index, stream="demo_%s" % index, viewers=200-index)
                 for index in range(min(120, max(1, args.rooms)))]
    if args.providers:
        for index, room in enumerate(ROOMS):
            room['site'] = ['stripchat','chaturbate','bongacams','camsoda','cam4','xlovecam'][index%6]
    if args.stale_status:
        ROOMS[0].update(online=False,show='offline',seen=1)
    media_servers = [ThreadingHTTPServer(("127.0.0.1", 0), BrowserFixture) for _ in range(20)]
    TEST_ORIGINS = ["http://127.0.0.1:%s" % media.server_port for media in media_servers]
    for media in media_servers:
        media.daemon_threads = True
        threading.Thread(target=media.serve_forever, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), BrowserFixture)
    server.daemon_threads = True
    print("Live-cam browser fixture: http://127.0.0.1:%d/" % server.server_port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        for media in media_servers:
            media.shutdown()
            media.server_close()
