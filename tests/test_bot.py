import json, threading, time, io, sys, os, hashlib, base64, shutil, tempfile
"""End-to-end test with a fake Telegram API and a fake camera. Run: python tests/test_bot.py (needs Pillow)."""
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import MyIPCameraBot as M

buf = io.BytesIO(); Image.new('RGB', (64, 48), 'red').save(buf, 'JPEG'); JPG = buf.getvalue()
calls = []; updates = []; cam_hits = []

class TG(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        method = self.path.rsplit('/', 1)[1]
        ln = int(self.headers.get('Content-Length', 0)); body = self.rfile.read(ln)
        ct = self.headers.get('Content-Type', '')
        if ct.startswith('application/json'): params = json.loads(body or b'{}')
        else: params = {'multipart': True, 'len': len(body), 'has_jpeg': JPG[:20] in body}
        calls.append((method, params))
        if method == 'getUpdates':
            time.sleep(0.2); res = [updates.pop(0)] if updates else []
        elif method == 'getMe': res = {'username': 'testbot'}
        else: res = True
        out = json.dumps({'ok': True, 'result': res}).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(out)

class CAM(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        auth = self.headers.get('Authorization', '')
        if self.path.startswith('/digest'):
            if not auth.startswith('Digest'):
                self.send_response(401); self.send_header('WWW-Authenticate', 'Digest realm="cam", nonce="abc", qop="auth"'); self.end_headers(); return
        elif auth != 'Basic ' + base64.b64encode(b'viewer:pw').decode():
            self.send_response(401); self.end_headers(); return
        cam_hits.append(self.path)
        self.send_response(200); self.end_headers(); self.wfile.write(JPG if 'jpeg' in self.path or 'picture' in self.path else b'OK')

tg = HTTPServer(('127.0.0.1', 0), TG); cam = HTTPServer(('127.0.0.1', 0), CAM)
for s in (tg, cam): threading.Thread(target=s.serve_forever, daemon=True).start()
C = f'http://127.0.0.1:{cam.server_port}'
d = Path(tempfile.mkdtemp())
cfgp = d / 'config.toml'
cfgp.write_text(f'''
[telegram]
token = "123:x"
api_url = "http://127.0.0.1:{tg.server_port}"
[general]
images_path = "{d}/img"
min_seconds_between_alerts = 2
[[users]]
name = "Ale"
chat_id = 42
[[users]]
name = "Moglie"
chat_id = 43
push = false
[[cameras]]
name = "ingresso"
user = "viewer"
password = "pw"
snapshot_url = "{C}/image/jpeg.cgi"
motion_on_url = "{C}/motion.cgi?MotionDetectionEnable=1"
ir_on_url = "{C}/daynight.cgi?DayNightMode=2"
[[cameras]]
name = "giardino"
user = "viewer"
password = "pw"
auth = "digest"
snapshot_url = "{C}/digest/picture"
''')
M.setup_logging('', False)
cfg = M.load_config(cfgp); bot = M.Bot(cfg)
threading.Thread(target=bot.run, daemon=True).start(); time.sleep(1)
def msg(cid, text):
    updates.append({'update_id': len(calls) + 1000 + len(updates), 'message': {'chat': {'id': cid}, 'text': text}})
def sent(method, after):
    return [p for m, p in calls[after:] if m == method]
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name)

n = len(calls); msg(42, '/jpg'); time.sleep(1.5)
ph = sent('sendPhoto', n); check('/jpg sends 2 snapshots (basic + digest)', len(ph) == 2 and all(p['has_jpeg'] for p in ph))
n = len(calls); msg(42, 'IR on'); time.sleep(1)
check('IR on calls night URL (not motion URL)', any('daynight' in h for h in cam_hits) )
n = len(calls); msg(999, '/status'); time.sleep(1)
check('unknown chat ignored', not sent('sendMessage', n))
n = len(calls); msg(42, 'Motion detection ON'); time.sleep(1)
check('motion ON notifies with requester name', any('by Ale' in p.get('text', '') for p in sent('sendMessage', n)))
# FTP-style partial write then completion
(d/'img/2026-12-19').mkdir(parents=True)
n = len(calls); f = d/'img/2026-12-19/MDalarm_1.JPG'
with open(f, 'wb') as fh:
    fh.write(JPG[:100]); fh.flush(); time.sleep(1.2); fh.write(JPG[100:])
time.sleep(2.5)
ph = sent('sendPhoto', n); check('alert for .JPG in subfolder, sent once, complete, only to push user', len(ph) == 1 and ph[0]['has_jpeg'])
time.sleep(2.2); n = len(calls); (d/'img/a.jpg').write_bytes(JPG); time.sleep(0.3); (d/'img/a2.jpg').write_bytes(JPG); time.sleep(1.5)
check('second alert within 2 s is throttled', len(sent('sendPhoto', n)) == 1)
time.sleep(1.5); n = len(calls); (d/'img/tmp.part').write_bytes(JPG); os.rename(d/'img/tmp.part', d/'img/b.jpg'); time.sleep(2)
check('renamed upload (FTP temp file) triggers alert', len(sent('sendPhoto', n)) == 1)
n = len(calls); msg(42, '/pause'); time.sleep(0.8); time.sleep(2); (d/'img/c.jpg').write_bytes(JPG); time.sleep(2)
check('/pause stops alerts', not sent('sendPhoto', n))
n = len(calls); msg(42, '/rep'); time.sleep(0.8)
check('/rep counts pictures', any('holds 5' in p.get('text','') for p in sent('sendMessage', n)))
n = len(calls); msg(42, 'Clear repository'); time.sleep(0.8)
check('clear deletes them', not list(bot.iter_images()))
check('setMyCommands registered', any(m == 'setMyCommands' and len(p['commands']) == 8 for m, p in calls))
print('ALL OK' if ok else 'SOME FAILED')
