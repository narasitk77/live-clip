"""Self-check for the Facebook API destination (a destination that makes its own live video on a connected
Facebook Page). Runs a fake Graph API, a fake ffmpeg and a fake MediaMTX: no network.
Run: python test_facebook_api.py"""
import base64, http.client, json, logging, os, re, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

tmp = Path(tempfile.mkdtemp())
os.environ['DATA_DIR'] = str(tmp / 'data')
os.environ['MEDIAMTX_API_PASS'] = 'mtx-secret-pass'
import app  # noqa: E402  (reads DATA_DIR at import)
from app import BadRequest, ClipError  # noqa: E402

FAKE = tmp / 'fake_ffmpeg.py'
FAKE.write_text(r'''
import json, os, signal, sys, time
key = sys.argv[sys.argv.index('-rtmp_playpath') + 1]
d = os.environ['FAKE_DIR']
plan = json.load(open(d + '/plan.json'))[key]
cnt = d + '/count-' + key
n = int(open(cnt).read()) if os.path.exists(cnt) else 0
open(cnt, 'w').write(str(n + 1))
step = plan[min(n, len(plan) - 1)]
with open(d + '/calls-' + key, 'a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
signal.signal(signal.SIGTERM, lambda *a: sys.exit(255))
src, url = sys.argv[sys.argv.index('-i') + 1], sys.argv[-1]
def block(t):
    print('bitrate= 512.3kbits/s', file=sys.stderr)          # real ffmpeg pads some values
    print('speed=   1x', file=sys.stderr)
    print(f'total_size={int(t * 700000)}', file=sys.stderr)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
def on_air(seconds, frozen_after=None):
    t0 = time.time()
    while seconds is None or time.time() - t0 < seconds:
        t = max(0.05, time.time() - t0)
        block(min(t, frozen_after) if frozen_after else t)   # frozen: same numbers, lines keep coming
        time.sleep(0.05)
if step == 'refuse':                    # the platform refuses the key: output never opens
    print('[tls @ 0x1] IO error: End of file', file=sys.stderr)
    print(f'[out#0/flv @ 0x2] Error opening output {url}/{key} I/O error', file=sys.stderr)
    print(f'Error opening output file {url}/{key}.', file=sys.stderr)
    print('Error opening output files: I/O error', file=sys.stderr)
    sys.exit(1)
if step == 'nosrc':                     # ffmpeg cannot open the stage (RTSP off, no read permission)
    print('[in#0 @ 0x3] Error opening input: Server returned 401 Unauthorized', file=sys.stderr)
    print(f'Error opening input file {src}.', file=sys.stderr)
    sys.exit(8)
if step.startswith('air'):              # sending, then the platform drops the connection
    on_air(float(step[3:]))
    print(f'[out#0/flv @ 0x2] Error writing trailer of {url}/{key}: Broken pipe', file=sys.stderr)
    sys.exit(1)
if step.startswith('end'):              # sending, then the input ends: ffmpeg finishes with 0
    on_air(float(step[3:]))
    sys.exit(0)
if step == 'freeze':                    # sending, then nothing moves but the process stays and reports
    on_air(None, frozen_after=0.15)
if step == 'lag':                       # bytes keep leaving, but only half a second of picture per second
    t0 = time.time()
    while True:
        t = time.time() - t0
        print(f'total_size={int(t * 700000) + 500}', file=sys.stderr)
        print(f'out_time_us={int((0.05 + t * 0.5) * 1e6)}', file=sys.stderr)
        print('progress=continue', file=sys.stderr, flush=True)
        time.sleep(0.05)
if step == 'deaf':                      # sending, and slow to close when told to stop
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    on_air(None)
if step == 'slow':                      # never gets through to the platform, never says so
    while True:
        time.sleep(0.05)
on_air(None)                            # 'hang': sending until told to stop
''')
app.REPLAY_FFMPEG = [sys.executable, str(FAKE)]
app.REPLAY_STEADY = 0.4
app.RESTREAM_PIN = 'test-pin-abc123'
app.RESTREAM_TICK = 0.05
app.RESTREAM_SAMPLE_GAP = 0.05
app.RESTREAM_MIN_GAP = 0.01
app.RESTREAM_FRESH = 0.2
app.RESTREAM_STALL = 0.5
app.RESTREAM_CONNECT = 0.6
app.RESTREAM_GIVEUP = 1.2
app.RESTREAM_WARN_AFTER = 0.3
app.RESTREAM_BACKOFF = (0.05, 0.05)
app.RECONNECT_MIN = 0.02
app.host_addrs = lambda host: {'142.250.66.108'}
for d in (app.DVR, app.CLIPS, app.SETTINGS, app.REPLAYS, app.RESTREAM, app.YOUTUBE):
    d.mkdir(parents=True, exist_ok=True)
os.environ['FAKE_DIR'] = str(tmp)
READY, DELIVERING, BYTES = set(), set(), {}


def fake_paths():
    for name in DELIVERING:
        BYTES[name] = BYTES.get(name, 0) + 1000
    return {name: {'ready': True, 'bytesReceived': BYTES.get(name, 0), 'tracks': ['H264', 'MPEG-4 Audio']} for name in READY}


app.mediamtx_paths = fake_paths
threading.Thread(target=app.restream_watch_loop, daemon=True).start()

# ---- fake Facebook: the parts of the Graph API the app uses ----
PAGE, TOKEN = '1683658098593742', 'EAAG-page-token-secret'
G = {'n': 0, 'page': PAGE, 'bad_token': False, 'fail_create': 0, 'made_500': False, 'slow_create': False, 'force_status': None,
     'fail_end': False, 'cdn_fail': [], 'cdn_type': None, 'cdn_cut': 0, 'cdn_drop': False, 'preview_ver': 0, 'no_preview': False,
     'odd_preview': None}
LIVES, CALLS = {'OTHER': {'status': 'LIVE', 'title': 'ของทีมอื่น', 'made': time.time() - 500, 'aired': True}}, []


def stamp(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S+0000', time.gmtime(t))


class Facebook(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass        # a late answer the app had already given up on

    def fail(self, http, code, msg, sub=None, transient=False):
        return self.reply(http, {'error': {'message': msg, 'type': 'OAuthException', 'code': code, 'error_subcode': sub,
                                           'is_transient': transient, 'fbtrace_id': 'x'}})

    def cdn(self, u):
        """Facebook's CDN, where a live video's preview is: /cdn/k<lid>/live-dash/x/<lid>.mpd and its segments beside it."""
        assert 'Authorization' not in self.headers, 'the Page token is for the Graph API, never for the CDN'
        CALLS.append(('CDN', u.path, u.query))
        if G['cdn_drop']:       # no answer at all: the connection just closes
            G['cdn_drop'] = False
            self.close_connection = True
            return
        if G['cdn_fail']:
            code = G['cdn_fail'].pop(0)
            self.send_response(code)
            if code == 302:     # on to somewhere else: must not be followed
                self.send_header('Location', f'http://127.0.0.1:{facebook.server_port}/cdn/elsewhere/{u.path.split("/")[2]}/x.mpd')
            self.send_header('Content-Length', '0'); self.end_headers()
            return
        lid = u.path.split('/')[2][1:]
        mpd = u.path.endswith('.mpd')
        ok = lid in LIVES and (not mpd or u.query == f'oh=sig-{lid}&v={G["preview_ver"]}')     # (an older address: refused)
        raw = (f'<MPD type="dynamic"><!-- {lid} --><SegmentTemplate initialization="../live-md-v/init.m4v?ms=m_C&amp;p_bd=1"/></MPD>'.encode() if mpd
               else f'segment {u.path} ? {u.query}'.encode()) if ok else b''
        self.send_response(200 if ok else 404)
        self.send_header('Content-Type', G['cdn_type'] or ('application/dash+xml' if mpd else 'video/mp4'))
        self.send_header('Content-Length', str(len(raw) + (G['cdn_cut'] if ok else 0)))     # (cut: closes before that length)
        self.end_headers()
        self.wfile.write(raw)

    def handle_any(self):
        u = urlparse(self.path)
        if u.path.startswith('/cdn/'):
            return self.cdn(u)
        n = int(self.headers.get('Content-Length') or 0)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        q.update({k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()} if n else {})
        assert 'access_token' not in q and TOKEN not in self.path, 'the token travels in a header, never in a URL'
        if G['bad_token'] or self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            return self.fail(400, 190, 'Error validating access token: The session has been invalidated', 460)
        path, method = u.path.replace('/v27.0/', ''), self.command
        CALLS.append((method, path, q))
        if path == 'me':
            return self.reply(200, {'id': G['page'], 'name': 'THE STANDARD' if G['page'] == PAGE else 'อีกเพจ'})
        if path.endswith('/live_videos') and method == 'POST':
            if path.split('/')[0] != G['page']:
                return self.fail(400, 100, 'Unsupported post request', 33)
            if G['fail_create']:
                G['fail_create'] -= 1
                return self.fail(500, 2, 'An unexpected error has occurred. Please retry your request later.', transient=True)
            G['n'] += 1
            lid = f'L{G["n"]}'
            asked = q['status']
            status = G['force_status'] or ('UNPUBLISHED' if asked == 'UNPUBLISHED' else 'LIVE')
            LIVES[lid] = {'status': status, 'title': q.get('title'), 'made': time.time(), 'aired': False, 'asked': asked,
                          'stop_on_delete': q.get('stop_on_delete_stream'), 'description': q.get('description')}
            if G['made_500']:           # made, but the answer is an error that says "retry"
                G['made_500'] = False
                return self.fail(500, 2, 'An unexpected error has occurred. Please retry your request later.', transient=True)
            if G['slow_create']:        # made, the answer comes too late
                G['slow_create'] = False
                time.sleep(1.0)
            return self.reply(200, {'id': lid, 'stream_url': f'rtmp://x/rtmp/fb-{lid}', 'secure_stream_url': url_of(lid)})
        if path.endswith('/live_videos') and method == 'GET':
            want = json.loads(q.get('broadcast_status') or '[]')
            return self.reply(200, {'data': [{'id': k, 'title': v['title'], 'status': v['status'], 'creation_time': stamp(v['made']),
                                              'secure_stream_url': url_of(k)} for k, v in LIVES.items() if not want or v['status'] in want]})
        live = LIVES.get(path)
        if live is None or G['page'] != PAGE:       # another Page's token sees none of this Page's live videos
            return self.fail(400, 100, f"Unsupported {method.lower()} request. Object with ID '{path}' does not exist, cannot be loaded "
                                       'due to missing permissions, or does not support this operation.', 33)
        if method == 'GET':
            out = {'id': path, 'status': live['status'], 'permalink_url': f'/{PAGE}/videos/9{path[1:]}/'}
            if live['status'] in ('UNPUBLISHED', 'LIVE'):
                out['secure_stream_url'] = url_of(path) + '&again=1'    # asking again may give another address
            if live['aired']:
                out['broadcast_start_time'] = stamp(live['made'] + 3)
            if 'dash_preview_url' in q.get('fields', '') and live['status'] in ('UNPUBLISHED', 'LIVE') and not G['no_preview']:
                out['dash_preview_url'] = G['odd_preview'] or preview_of(path)
            return self.reply(200, out)
        if G['fail_end']:
            return self.fail(500, 2, 'An unexpected error has occurred. Please retry your request later.', transient=True)
        if method == 'POST' and q.get('status') == 'LIVE_NOW':      # Go Live on a preview: published
            if live['status'] not in ('UNPUBLISHED', 'LIVE'):
                return self.fail(400, 100, 'Invalid parameter')
            live['status'], live['published_by_go_live'] = 'LIVE', True
            return self.reply(200, {'id': path})
        if method == 'POST' and q.get('end_live_video') == 'true':
            if live['status'] != 'LIVE':
                return self.fail(400, 100, 'Invalid parameter')
            live['status'] = 'VOD'
            return self.reply(200, {'id': path})
        if method == 'DELETE':
            LIVES.pop(path)
            return self.reply(200, {'success': True})
        return self.fail(400, 100, 'Invalid parameter')

    do_GET = do_POST = do_DELETE = handle_any

    def log_message(self, *a):
        pass


def url_of(lid):
    return f'rtmps://live-api-s.facebook.com:443/rtmp/fb-{lid}?s_bl=1&a=tok{lid}'


def key_of(lid):
    return url_of(lid).split('/rtmp/')[1]


def preview_of(lid):
    return f'http://127.0.0.1:{facebook.server_port}/cdn/k{lid}/live-dash/x/{lid}.mpd?oh=sig-{lid}&v={G["preview_ver"]}'


def sets():
    return {x['id']: x for x in app.restream_state([STAGE])['stages'][STAGE]['shows']}


def cdn_calls():
    return [c for c in CALLS if c[0] == 'CDN']


facebook = ThreadingHTTPServer(('127.0.0.1', 0), Facebook)
threading.Thread(target=facebook.serve_forever, daemon=True).start()
app.FB_BASE = f'http://127.0.0.1:{facebook.server_port}/v27.0'
app.SHOW_LEAD = 0
# the real rule, checked for itself before the fake's address stands in for it: https, a host under fbcdn.net, nothing else
assert app.FB_PREVIEW_OK.match('https://video.fbkk5-1.fna.fbcdn.net/hvideo-atn/v/live-dash/dash-abr/1.mpd?oh=a')
for bad in ('http://video.xx.fbcdn.net/a.mpd', 'https://video.fbcdn.net.evil.example/a.mpd', 'https://evilfbcdn.net/a.mpd',
            'https://video.fbcdn.net@evil.example/a.mpd', 'https://evil.example/video.fbcdn.net/a.mpd',
            'https://evil.example?.fbcdn.net/a.mpd', 'https://evil.example#.fbcdn.net/a.mpd', 'https://video.fbcdn.net'):
    assert not app.FB_PREVIEW_OK.match(bad), bad
app.FB_PREVIEW_OK = re.compile(rf'http://127\.0\.0\.1:{facebook.server_port}/cdn/')
STAGE = 'relay1'


def until(cond, timeout=6, what=''):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.03)
    raise AssertionError(f'timed out waiting for: {what} (rows: {[(d["name"], d["status"], d.get("text")) for d in app.restream_state([STAGE])["stages"][STAGE]["dests"]]})')


def plan(*steps):
    """The same steps for whichever live videos come next (each has a key of its own)."""
    (tmp / 'plan.json').write_text(json.dumps({key_of(f'L{i}'): list(steps) for i in range(1, G['n'] + 8)}))
    for f in list(tmp.glob('count-*')) + list(tmp.glob('calls-*')):
        f.unlink()


def pushes(lid):
    f = tmp / f'calls-{key_of(lid)}'
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def view(did):
    return next(d for d in app.restream_state([STAGE])['stages'][STAGE]['dests'] if d['id'] == did)


def rec(did):
    return next(d for d in app.load_dests(STAGE) if d['id'] == did)


def running(did):
    return (STAGE, did) in app.RESTREAM_RUN


def created():
    return sum(1 for c in CALLS if c[0] == 'POST' and c[1].endswith('/live_videos'))


def settle():
    for th in threading.enumerate():
        if th.name == 'fbapi-repair':
            th.join()


def refused(fn, kind):
    try:
        fn()
    except kind as e:
        return str(e) or True
    return False


def new_page_file(page=PAGE):
    """What connecting again does: a new page.json (its mtime is how the app notices)."""
    G['page'] = page
    f = app.FBAPI / 'page.json'
    f.write_text(json.dumps({'id': page, 'name': 'x', 'access_token': TOKEN}))
    new_page_file.t = getattr(new_page_file, 't', time.time()) + 5
    os.utime(f, (new_page_file.t, new_page_file.t))


def main():
    # ---- not connected: the kind cannot be saved, the page is told ----
    assert app.fb_state()['connected'] is False
    assert 'ยังไม่ได้เชื่อม' in refused(lambda: app.save_restream_dest(STAGE, {'kind': 'fbapi', 'name': 'FB'}), BadRequest)
    app.FBAPI.mkdir(parents=True, exist_ok=True)
    new_page_file()
    app.fb_check()
    st = app.fb_state()
    assert st['connected'] and st['channel'] == 'THE STANDARD' and st['privacies'] == ['unpublished'], st

    # ---- saving: only an unpublished preview, unless the server allows public ----
    assert 'FACEBOOK_API_PUBLIC' in refused(lambda: app.save_restream_dest(STAGE, {'kind': 'fbapi', 'name': 'FB', 'privacy': 'public'}), BadRequest)
    v = app.save_restream_dest(STAGE, {'kind': 'fbapi', 'name': 'Facebook เพจหลัก (API)', 'title': 'ทดสอบ <b>สด</b>'})
    did = v['id']
    assert v['kind'] == 'fbapi' and v['privacy'] == 'unpublished' and v['has_key'] and v['broadcast'] is None and v['channel'] == 'THE STANDARD', v
    assert v['server'] == 'Facebook API (THE STANDARD)' and 'key' not in rec(did) and rec(did)['channel'] == PAGE
    assert 'เปลี่ยนชนิด' in refused(lambda: app.save_restream_dest(STAGE, {'id': did, 'name': 'x', 'server': 'rtmps://live-api-s.facebook.com:443/rtmp', 'key': 'k'}), BadRequest)
    rd = app.save_restream_dest(STAGE, {'name': 'RTMP เดิม', 'server': 'rtmps://live-api-s.facebook.com:443/rtmp', 'key': 'plain-key'})['id']
    assert 'เปลี่ยนชนิด' in refused(lambda: app.save_restream_dest(STAGE, {'kind': 'fbapi', 'id': rd, 'name': 'x'}), BadRequest)
    app.delete_restream_dest(STAGE, rd)
    # a Relay source may send out to it by itself (it has no key, and needs none)
    app.RELAY.mkdir(parents=True, exist_ok=True)
    src = app.save_relay_source({'name': 'ทดสอบ', 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'out': [did]})
    assert src['out'] == [did], src
    app.delete_relay_source(src['id'])

    # ---- start: a new UNPUBLISHED live video on the Page, then the push to the address it gave ----
    READY.add(STAGE); DELIVERING.add(STAGE)
    plan('hang')
    assert app.start_restream(STAGE, [did]) == [{'id': did, 'ok': True, 'note': None}]
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    l1 = rec(did)['fb_live']['id']
    assert LIVES[l1]['description'] is None, 'no caption: nothing extra on the post'
    assert LIVES[l1]['asked'] == 'UNPUBLISHED' and LIVES[l1]['stop_on_delete'] == 'false' and LIVES[l1]['title'] == 'ทดสอบ bสด/b', LIVES[l1]
    cmd = pushes(l1)[0]
    assert cmd[cmd.index('-rtmp_playpath') + 1] == key_of(l1) and cmd[-1].startswith('rtmps://live-api-s.facebook.com'), cmd
    v = view(did)
    assert v['broadcast'] == l1 and v['link'] == f'https://www.facebook.com/{PAGE}/videos/9{l1[1:]}/', v
    whole = json.dumps(app.restream_state([STAGE]), ensure_ascii=False) + json.dumps(app.fb_state())
    assert 'fb-L' not in whole and TOKEN not in whole and 'tokL' not in whole, 'the page sees the live, never its key or the token'
    until(lambda: rec(did)['proven'], what='a steady push')

    # ---- the preview: Facebook's own picture of this live video, passed through for the page's player (an unpublished
    # live cannot be opened on Facebook, and a browser may not read its preview address from another site) ----
    asks = lambda: sum(1 for c in CALLS if c[0] == 'GET' and c[1] == l1 and 'dash_preview_url' in c[2].get('fields', ''))
    app.FB_PREVIEW_EVERY = 0    # (one question per live video per few seconds is checked on its own below)
    # the event of a new unpublished live points at the preview, never at its link (nobody can open that on Facebook)
    assert 'ไม่ขึ้นบนเพจ ดูได้จากปุ่มพรีวิวในแถว' in (app.RESTREAM / f'{STAGE}.log').read_text() and f'videos/9{l1[1:]}' not in (app.RESTREAM / f'{STAGE}.log').read_text()
    code, ctype, body = app.fb_preview(STAGE, did, 'live', 'manifest.mpd')
    assert code == 200 and ctype == 'application/dash+xml' and f'<!-- {l1} -->'.encode() in body, (code, ctype, body)
    assert asks() == 1 and cdn_calls()[-1][1:] == (f'/cdn/k{l1}/live-dash/x/{l1}.mpd', f'oh=sig-{l1}&v=0'), cdn_calls()
    # what the manifest names, relative to it: fetched beside Facebook's manifest, its query passed on untouched
    code, ctype, body = app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v', 'ms=m_C&p_bd=1')
    assert (code, ctype, body) == (200, 'video/mp4', f'segment /cdn/k{l1}/live-dash/live-md-v/init.m4v ? ms=m_C&p_bd=1'.encode()), (code, body)
    app.fb_preview(STAGE, did, 'live', 'manifest.mpd')
    assert asks() == 1, 'the address is asked for once per live video, not on every refresh of the manifest'
    # a request cannot climb out of that address, or name another host
    for bad in (('..', 'x'), ('live', '..'), ('.', 'x'), ('a/b', 'x'), ('live', 'x y'), ('live', ''), ('live', 'x?y'), ('http:', 'x')):
        assert 'ไม่ถูกต้อง' in refused(lambda: app.fb_preview(STAGE, did, *bad), BadRequest), bad
    assert 'ไม่ถูกต้อง' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'x', 'a=1\r\nHost: evil'), BadRequest)
    assert 'ชื่อเวที' in refused(lambda: app.fb_preview('../x', did, 'live', 'manifest.mpd'), BadRequest)
    n = len(cdn_calls())
    # a segment Facebook does not have: its status is passed on (the player asks again by itself)
    G['cdn_fail'] = [404]
    assert app.fb_preview(STAGE, did, 'live-md-v', 'gone.m4v')[0] == 404 and asks() == 1
    # the manifest is refused (the address went stale): asked for again once, then it works
    G['cdn_fail'] = [403]
    assert app.fb_preview(STAGE, did, 'live', 'manifest.mpd')[0] == 200 and asks() == 2
    # Facebook hands out another address (the old one went stale): the new one is asked for, used, and kept
    G['preview_ver'] = 1
    assert app.fb_preview(STAGE, did, 'live', 'manifest.mpd')[0] == 200 and asks() == 3 and cdn_calls()[-1][2] == f'oh=sig-{l1}&v=1'
    app.fb_preview(STAGE, did, 'live', 'manifest.mpd')
    assert asks() == 3
    # not ready yet (Facebook answers 410 for the first half minute of a live): said as that, not as a broken player
    G['cdn_fail'] = [410, 410]
    assert 'ยังไม่พร้อม' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest)
    G['cdn_fail'] = [500, 500]
    assert 'ตอบ 500' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest)
    # the address points on to another one: not followed (only the address that was checked is read)
    G['cdn_fail'] = [302, 302]
    assert 'ตอบ 302' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest)
    G['cdn_fail'] = [302]
    assert app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v')[0] == 302 and not [c for c in cdn_calls() if 'elsewhere' in c[1]], cdn_calls()[-3:]
    # whatever the CDN calls its answer, it leaves this site as media or as plain bytes - never as a page or a script
    G['cdn_type'] = 'text/html; charset=utf-8'
    assert app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v')[1] == 'application/octet-stream'
    G['cdn_type'] = 'Audio/MP4; codecs="mp4a.40.2"'
    assert app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v')[1] == 'audio/mp4'
    G['cdn_type'] = None
    # the CDN closes before the length it announced: said, never passed on as a whole answer
    G['cdn_cut'] = 5
    for what in (('live', 'manifest.mpd'), ('live-md-v', 'init.m4v')):
        assert 'IncompleteRead' in (refused(lambda: app.fb_preview(STAGE, did, *what), BadRequest) or ''), what
    G['cdn_cut'] = 0
    # the CDN closes without an answer at all: said too
    G['cdn_drop'] = True
    assert 'ดึงพรีวิวจาก Facebook ไม่ได้' in (refused(lambda: app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v'), BadRequest) or '')
    # an answer far bigger than any segment is not passed on
    keep, app.FB_PREVIEW_MAX = app.FB_PREVIEW_MAX, 10
    assert 'ใหญ่ผิดปกติ' in (refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest) or '')
    app.FB_PREVIEW_MAX = keep
    # Facebook gives no address, or one that is not on its CDN: nothing is fetched
    app.FB_PREVIEW.clear()
    n = len(cdn_calls())
    G['no_preview'] = True
    assert 'ไม่ให้ที่อยู่พรีวิว' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest)
    G['no_preview'], G['odd_preview'] = False, preview_of(l1).replace('127.0.0.1', 'localhost')     # (the fake would see a fetch of it)
    assert 'fbcdn.net' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest) and len(cdn_calls()) == n
    G['odd_preview'] = None
    # the live video is gone on Facebook's side, or over: said, never a crash and never "no preview" without a reason
    app.FB_PREVIEW.clear()
    gone = LIVES.pop(l1)
    assert 'ไม่พบไลฟ์นี้แล้ว' in (refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest) or '')
    LIVES[l1], was, gone['status'] = gone, gone['status'], 'VOD'
    app.FB_PREVIEW.clear()
    assert '(สถานะ VOD)' in (refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest) or '')
    gone['status'] = was
    # another Page's token: refused before anything is asked or fetched - with the address already known, too (it could
    # not see this live video anyway, and a preview of the first Page must not go on through the cached address)
    app.fb_preview(STAGE, did, 'live', 'manifest.mpd')
    n, a = len(cdn_calls()), asks()
    new_page_file('999')
    assert 'ผูกกับเพจ' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), app.YTRefused)
    assert 'ผูกกับเพจ' in refused(lambda: app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v'), app.YTRefused) and (len(cdn_calls()), asks()) == (n, a)
    new_page_file()
    app.fb_check()
    # Graph is asked about one live video's preview at most once per FB_PREVIEW_EVERY, however many requests come, and a
    # failed answer stands for as long (a preview is read without the PIN; every question is a Graph call with the Page token)
    app.FB_PREVIEW_EVERY = 60
    app.FB_PREVIEW.clear()
    a = asks()
    G['cdn_fail'] = [410] * 10
    for _ in range(5):
        assert 'ยังไม่พร้อม' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest)
    assert asks() == a + 1 and G['cdn_fail'] == [], (asks() - a, G['cdn_fail'])
    app.FB_PREVIEW.clear()
    G['no_preview'] = True
    for _ in range(3):
        assert 'ไม่ให้ที่อยู่พรีวิว' in refused(lambda: app.fb_preview(STAGE, did, 'live', 'manifest.mpd'), BadRequest)
    assert asks() == a + 2, 'a failed answer stands, with its reason'
    G['no_preview'] = False
    # ... and a Page check that has just failed is not asked again for every segment
    G['bad_token'] = True
    app.fb_check()
    real_call, hits = app.fb_call, []
    app.fb_call = lambda *x, **k: (hits.append(x[1]), real_call(*x, **k))[1]
    for _ in range(3):
        assert 'ต้องเชื่อมเพจใหม่' in refused(lambda: app.fb_preview(STAGE, did, 'live-md-v', 'init.m4v'), BadRequest)
    app.fb_call = real_call
    assert hits == [], hits
    G['bad_token'] = False
    app.fb_check()
    app.FB_PREVIEW_EVERY = 0
    # at most 16 addresses are kept, the oldest go first - and one asked for again moves to the end, never evicted as old
    app.FB_PREVIEW.clear()
    app.FB_PREVIEW[l1] = (preview_of(l1).replace('&v=', '&v=old'), 0, None)     # first in line, and stale
    app.FB_PREVIEW.update({f'X{i}': ('u', 0, None) for i in range(16)})
    assert app.fb_preview(STAGE, did, 'live', 'manifest.mpd')[0] == 200
    assert len(app.FB_PREVIEW) == 16 and list(app.FB_PREVIEW)[-1] == l1 and app.FB_PREVIEW[l1][0] == preview_of(l1), list(app.FB_PREVIEW)[:3]
    # the destinations file cannot be read: said as that - never a dropped connection, never "no live"
    real_load = app.load_dests
    app.load_dests = lambda st: json.loads('{not json') if st == 'broken' else real_load(st)
    assert 'อ่านรายการปลายทาง' in (refused(lambda: app.fb_preview('broken', did, 'live', 'manifest.mpd'), BadRequest) or '')
    app.load_dests = real_load
    # only a Facebook destination that has a live video right now has a preview
    assert 'ไม่มีไลฟ์' in refused(lambda: app.fb_preview(STAGE, 'f' * 32, 'live', 'manifest.mpd'), BadRequest)
    # over HTTP: login, the answer and its headers, HEAD, a refusal as a reason (400/502), and the web log - which says
    # which preview request failed, never its query (that is Facebook's, signatures included)
    user0, pass0 = app.WEB_USER, app.WEB_PASSWORD
    app.WEB_USER, app.WEB_PASSWORD = 'editor', 'x' * 16
    srv = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    lines, tap, level = [], logging.Handler(), app.log.level
    tap.emit = lambda r: lines.append(r.getMessage())
    app.log.addHandler(tap)
    app.log.setLevel(logging.INFO)

    def get(path, auth=b'editor:' + b'x' * 16, method='GET'):
        h = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=10)
        h.request(method, path, headers={'Authorization': 'Basic ' + base64.b64encode(auth).decode()})
        r = h.getresponse()
        got = r.status, (r.getheader('Content-Type'), r.getheader('Cache-Control'), r.getheader('X-Content-Type-Options')), r.read()
        h.close()
        return got

    web, n = f'/fbpreview/{STAGE}/{did}', len(cdn_calls())
    assert get(web + '/live/manifest.mpd', b'editor:wrong')[0] == 401 and len(cdn_calls()) == n, 'no login, no preview'
    code, heads, body = get(web + '/live/manifest.mpd')
    assert code == 200 and heads == ('application/dash+xml', 'no-store', 'nosniff') and f'<!-- {l1} -->'.encode() in body, (code, heads, body)
    assert get(web + '/live-md-v/init.m4v?ms=m_C&p_bd=1')[2] == f'segment /cdn/k{l1}/live-dash/live-md-v/init.m4v ? ms=m_C&p_bd=1'.encode()
    assert get(web + '/live/manifest.mpd', method='HEAD')[::2] == (200, b'')
    code, heads, body = get(web + '/live/..')
    assert code == 400 and 'ไม่ถูกต้อง' in json.loads(body)['error'], (code, body)
    G['cdn_fail'] = [404, 302]
    assert get(web + '/live-md-v/gone.m4v?oh=sig-SECRET&p_bd=1')[0] == 404 and get(web + '/live-md-v/moved.m4v?oh=sig-SECRET')[0] == 302
    said = ' '.join(lines)
    assert f'fbpreview {web}/live-md-v/gone.m4v -> 404' in said and f'fbpreview {web}/live-md-v/moved.m4v -> 302' in said, lines
    assert 'sig-' not in said and 'init.m4v' not in said and 'manifest.mpd -> 200' not in said, lines
    new_page_file('999')
    code, heads, body = get(web + '/live/manifest.mpd')
    assert code == 502 and 'ผูกกับเพจ' in json.loads(body)['error'], (code, body)
    new_page_file()
    app.fb_check()
    app.log.removeHandler(tap)
    app.log.setLevel(level)
    srv.shutdown()
    app.WEB_USER, app.WEB_PASSWORD = user0, pass0
    # nothing here writes to Facebook, and neither the address nor its signature reaches the page's state or a log
    assert not [c for c in CALLS if c[0] in ('POST', 'DELETE') and c[1] == l1], 'reads only'
    whole = json.dumps(app.restream_state([STAGE]), ensure_ascii=False) + (app.RESTREAM / f'{STAGE}.log').read_text()
    assert 'sig-L' not in whole and '/cdn/' not in whole, 'the preview address stays on the server'

    # a drop: the same live video, no second one
    (tmp / 'plan.json').write_text(json.dumps({key_of(l1): ['air0.5', 'hang']}))
    for f in tmp.glob('count-*'):
        f.unlink()
    [r['proc'] for r in app.RESTREAM_RUN.values()][0].kill()
    until(lambda: len(pushes(l1)) >= 2 and view(did)['status'] == 'streaming', what='the reconnect')
    assert created() == 1, 'a reconnect carries on the same live video'
    # stop: a preview that was never published is deleted, and only it
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')
    assert l1 not in LIVES and rec(did).get('fb_live') is None and 'ลบทิ้งแล้ว' in view(did)['text'], view(did)

    # ---- Facebook makes it live although a preview was asked: deleted, nothing pushed, not tried again ----
    G['force_status'] = 'LIVE'
    plan('hang')
    made = created()
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the refusal to push into a published live')
    assert created() == made + 1 and f'L{G["n"]}' not in LIVES and not pushes(f'L{G["n"]}') and 'ทั้งที่ขอแบบไม่เผยแพร่' in view(did)['text'], view(did)
    G['force_status'] = None

    # ---- ended on Facebook's side: the push stops, no new live video in its place ----
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    l3 = rec(did)['fb_live']['id']
    LIVES[l3]['status'] = 'VOD'                 # someone ended it in Live Producer
    made = created()
    [r['proc'] for r in app.RESTREAM_RUN.values()][0].kill()
    until(lambda: not running(did), what='the push to stop')
    v = view(did)
    assert created() == made and v['status'] == 'stopped' and v['by'] == 'system' and 'จบไปแล้วจากฝั่ง Facebook' in v['text'], v
    assert 'จบอยู่ก่อนแล้ว' not in v['text'] and LIVES[l3]['status'] == 'VOD', ('said once, by the push that found it', v)
    assert 'จบอยู่ก่อนแล้ว' not in (app.RESTREAM / f'{STAGE}.log').read_text(), 'nor a second time in the stage\'s events'
    app.restream_state([STAGE])
    app.sync_warnings('rs:', {})

    # ---- Stop, and the live video is over already (ended on Facebook's side while the push never noticed): SAID, and
    # nothing is ended or deleted - "stopped" alone would read as "this server ended it just now" ----
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    lo = rec(did)['fb_live']['id']
    LIVES[lo]['status'] = 'VOD'
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')
    v = view(did)
    assert LIVES[lo]['status'] == 'VOD' and rec(did).get('fb_live') is None, 'left as it is, and forgotten'
    assert v['status'] == 'stopped' and 'มีคนกดหยุด' in v['text'] and f'({lo}) จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ VOD)' in v['text'], v
    assert f'({lo}) จบอยู่ก่อนแล้ว' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'and in the stage\'s events'
    # ... and one that is not there any more (deleted on Facebook's side)
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    lg = rec(did)['fb_live']['id']
    LIVES.pop(lg)
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')
    assert rec(did).get('fb_live') is None and f'ไม่พบไลฟ์ ({lg}) แล้วตอนที่ระบบไปจบ' in view(did)['text'], view(did)
    assert 'token นี้มองไม่เห็น' in view(did)['text'], 'not stated as a fact: "no such object" is also the answer for one this token may not see'
    assert f'ไม่พบไลฟ์ ({lg}) แล้ว' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'and in the stage\'s events'

    # ---- the token was taken back: loud, at once, and not blamed on a key ----
    G['bad_token'] = True
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the failure')
    assert 'ต้องเชื่อมเพจใหม่' in view(did)['text'] and 'Stream key' not in view(did)['text'], view(did)
    G['bad_token'] = False
    app.fb_check()

    # ---- Facebook itself fails: said as that ----
    G['fail_create'] = 5
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the failure')
    v = view(did)
    assert 'เตรียมไลฟ์บน Facebook ไม่สำเร็จ' in v['text'] and 'Stream key' not in v['text'], v
    G['fail_create'] = 0

    # ---- made, but the answer was an error or never came: made again and said; the first, never fed, is left to Facebook ----
    for knob in ('made_500', 'slow_create'):
        G[knob] = True
        app.FB_TIMEOUT = 0.4 if knob == 'slow_create' else 20
        plan('hang')
        made = created()
        app.start_restream(STAGE, [did])
        until(lambda: view(did)['status'] == 'streaming', what=f'the push after {knob}')
        lx, lost = rec(did)['fb_live']['id'], f'L{G["n"] - 1}'
        assert created() == made + 2 and lx == f'L{G["n"]}' and pushes(lx) and not pushes(lost), (knob, created() - made, lx)
        assert 'ไม่ได้คำตอบที่ชัดเจน' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'said in the stage\'s events'
        app.stop_restream(STAGE, [did])
        until(lambda: not running(did), what='the stop')
        assert lx not in LIVES and lost in LIVES, 'only the one this server wrote down is ended'
        LIVES.pop(lost)
    app.FB_TIMEOUT = 20
    # a request that never left (refused connection) is not "maybe made"
    base, app.FB_BASE = app.FB_BASE, 'http://127.0.0.1:9/v27.0'
    try:
        app.fb_call('GET', 'me')
    except app.YTError as e:
        assert not isinstance(e, app.YTNoAnswer), e
    app.FB_BASE = base

    # ---- after a restart: carries on its live video; one ended meanwhile is not replaced ----
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    l6 = rec(did)['fb_live']['id']
    run = app.RESTREAM_RUN[(STAGE, did)]
    run['stop'].set(); run['proc'].kill()            # the app "dies"
    until(lambda: not running(did), what='the thread to end')
    LIVES[l6] = {'status': 'UNPUBLISHED', 'title': 't', 'made': time.time(), 'aired': False, 'asked': 'UNPUBLISHED'}   # as a crash would have left it
    app.set_dest(STAGE, did, armed=True, fb_live={'id': l6, 'at': time.time(), 'url': url_of(l6)}, last=None)
    (app.RESTREAM / '.alive').touch()
    made = created()
    plan('hang')
    app.resume_restreams()
    until(lambda: view(did)['status'] == 'streaming', what='the resumed push')
    assert created() == made and rec(did)['fb_live']['id'] == l6 and pushes(l6), 'the same live video after a restart'
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')
    LIVES[l6] = {'status': 'VOD', 'title': 't', 'made': time.time(), 'aired': True}
    app.set_dest(STAGE, did, armed=True, fb_live={'id': l6, 'at': time.time(), 'url': url_of(l6)}, last=None)
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    until(lambda: not running(did) and view(did)['status'] == 'stopped', what='the resumed push to give up')
    assert created() == made and 'จบไปแล้วจากฝั่ง Facebook' in view(did)['text'], view(did)
    app.set_dest(STAGE, did, fb_live=None)
    app.sync_warnings('rs:', {})

    # ---- a status this code does not know: nothing is done to that live video, and it is said ----
    LIVES['L80'] = {'status': 'SOMETHING_NEW', 'title': 't', 'made': time.time(), 'aired': True}
    app.set_dest(STAGE, did, armed=False, fb_live={'id': 'L80', 'at': time.time(), 'url': url_of('L80')})
    app.repair_fbapi()
    assert 'L80' in LIVES and rec(did)['fb_live']['id'] == 'L80' and 'ไม่รู้จัก' in app.WARNINGS.get('fbend:L80', ''), app.WARNINGS
    LIVES['L80']['status'] = 'VOD'
    app.repair_fbapi()
    assert rec(did).get('fb_live') is None and 'fbend:L80' not in app.WARNINGS and LIVES['L80']['status'] == 'VOD', 'over: only forgotten'
    said = (app.RESTREAM / f'{STAGE}.log').read_text()
    app.repair_fbapi()
    assert '(L80) จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ VOD)' in said and (app.RESTREAM / f'{STAGE}.log').read_text() == said, 'said, once'
    # a look from a stale copy (the record holds this id no more: deleted, or started again, meanwhile) says nothing again
    assert app.fb_end(STAGE, {**rec(did), 'fb_live': {'id': 'L80'}}) is None and (app.RESTREAM / f'{STAGE}.log').read_text() == said, 'only the call that cleared it says it'

    # ---- a preview that the Page's team published by hand, its end failed, then Start again: that live is ENDED with its
    # recording kept (it aired), and the new push gets a preview of its own ----
    LIVES['L85'] = {'status': 'LIVE', 'title': 't', 'made': time.time(), 'aired': True}
    app.set_dest(STAGE, did, armed=False, fb_live={'id': 'L85', 'at': time.time(), 'url': url_of('L85')})
    plan('hang')
    made = created()
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    assert LIVES['L85']['status'] == 'VOD' and created() == made + 1 and rec(did)['fb_live']['id'] == f'L{G["n"]}', (LIVES['L85'], rec(did))
    assert LIVES[f'L{G["n"]}']['asked'] == 'UNPUBLISHED'
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')

    # ... and when that leftover is over already, the Start says so before it makes the new one (the event line is the
    # only place it is said: the row goes on to show the new push)
    LIVES['L86'] = {'status': 'VOD', 'title': 't', 'made': time.time(), 'aired': True}
    app.set_dest(STAGE, did, armed=False, fb_live={'id': 'L86', 'at': time.time(), 'url': url_of('L86')})
    plan('hang')
    made = created()
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    assert LIVES['L86']['status'] == 'VOD' and created() == made + 1 and rec(did)['fb_live']['id'] == f'L{G["n"]}', (LIVES['L86'], rec(did))
    assert '(L86) จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ VOD)' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'said by the Start that found it'
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')

    # ---- a caption (a live set sets one on its Facebook API members) goes up as the live video's description ----
    app.set_dest(STAGE, did, fb_live=None)
    plan('hang')
    app.start_restream(STAGE, [did], ['ytapi', 'fbapi'], {'caption': 'แคปชั่นทดสอบ\nบรรทัดสอง', 'title': 'ชื่อจากชุด'})
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    lv = LIVES[rec(did)['fb_live']['id']]
    assert (lv['description'], lv['title']) == ('แคปชั่นทดสอบ\nบรรทัดสอง', 'ชื่อจากชุด'), lv
    assert 'caption' not in rec(did) and rec(did).get('title') != 'ชื่อจากชุด', 'the destination keeps its own'
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop')

    # ---- a live set's backstage is an unpublished preview whatever the destination's privacy; Go Live publishes a public
    # one, leaves an unpublished one a preview (a rehearsal) ----
    sx = app.save_show(STAGE, {'name': 'ชุด FB', 'dests': [did], 'title': 'ชื่อชุด', 'caption': 'แคปชั่นชุด'})['id']
    plan('hang')
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    lb = rec(did)['fb_live']['id']
    assert (LIVES[lb]['asked'], LIVES[lb]['title'], LIVES[lb]['description']) == ('UNPUBLISHED', 'ชื่อชุด', 'แคปชั่นชุด'), LIVES[lb]
    # ready says what is known: the picture reaches Facebook (Facebook does not say whether it sees it)
    ok, why = app.fb_ready(rec(did))
    assert ok and why.startswith('ส่งภาพถึง Facebook แล้ว') and 'รับภาพแล้ว' not in why, why
    got = app.show_golive(STAGE, sx)
    assert got['ok'] and 'ซ้อม' in got['results'][0]['note'] and LIVES[lb]['status'] == 'UNPUBLISHED', (got, LIVES[lb])
    # ... and the set's own line does not say it aired: a rehearsal is a rehearsal
    assert 'ออกอากาศทั้งชุด' not in got['text'] and 'ยังไม่มีช่องไหนออกอากาศจริง' in got['text'] and 'ซ้อม' in got['text'], got['text']
    app.show_stop(STAGE, sx)
    until(lambda: not running(did), what='the stop')
    assert lb not in LIVES, 'a preview that never went out is deleted'
    # an unpublished destination whose preview someone published in Live Producer: Facebook says LIVE - it IS out,
    # not a rehearsal (what Facebook answered decides, not the destination's setting)
    plan('hang')
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    lp = rec(did)['fb_live']['id']
    LIVES[lp]['status'] = 'LIVE'
    got = app.show_golive(STAGE, sx)
    assert got['ok'] and 'อยู่แล้ว' in got['results'][0]['note'] and 'ซ้อม' not in got['text'] and sets()[sx]['rehearsed'] == [], (got, sets()[sx])
    app.show_stop(STAGE, sx)
    until(lambda: not running(did), what='the stop')
    # public: needs the server's permission; backstage is still a preview, and only Go Live puts it out
    app.FB_PUBLIC = True
    app.save_restream_dest(STAGE, {'id': did, 'kind': 'fbapi', 'name': 'FB', 'privacy': 'public'})
    plan('hang')
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    lp = rec(did)['fb_live']['id']
    assert LIVES[lp]['asked'] == 'UNPUBLISHED' and LIVES[lp]['status'] == 'UNPUBLISHED', ('backstage is never public', LIVES[lp])
    assert view(did)['held'], 'the page says it is still a preview, though the destination is public'
    app.FB_PUBLIC = False
    got = app.show_golive(STAGE, sx)
    assert not got['ok'] and 'FACEBOOK_API_PUBLIC' in got['results'][0]['error'] and LIVES[lp]['status'] == 'UNPUBLISHED', got
    app.FB_PUBLIC = True
    got = app.show_golive(STAGE, sx)
    assert got['ok'] and LIVES[lp]['status'] == 'LIVE' and LIVES[lp].get('published_by_go_live') and sets()[sx]['state'] == 'live', (got, LIVES[lp])
    assert rec(did)['fb_live'].get('link', '').startswith('https://www.facebook.com/') and not view(did)['held'], rec(did)
    until(lambda: app.RESTREAM_RUN[(STAGE, did)]['sent'] > 0, what='a picture going out')
    app.show_stop(STAGE, sx)
    until(lambda: not running(did), what='the stop')
    assert LIVES[lp]['status'] == 'VOD', 'on air: ended, its recording stays on the Page'
    app.save_restream_dest(STAGE, {'id': did, 'kind': 'fbapi', 'name': 'FB', 'privacy': 'unpublished'})
    app.FB_PUBLIC = False
    app.delete_show(STAGE, sx)
    # a thumbnail through the API is YouTube's only (Facebook has none for a live)
    s2 = app.save_show(STAGE, {'name': 'ชุด FB2', 'dests': [did]})['id']
    assert 'YouTube API' in (refused(lambda: app.show_thumb(STAGE, s2, {'did': did, 'data': 'iVBORw0KGgo='}), BadRequest) or '')
    app.delete_show(STAGE, s2)

    # ---- a missed end is found and ended; one that fails stays yellow until it works ----
    LIVES['L90'] = {'status': 'UNPUBLISHED', 'title': 't', 'made': time.time(), 'aired': False}
    app.set_dest(STAGE, did, armed=False, fb_live={'id': 'L90', 'at': time.time()})
    G['fail_end'] = True
    app.repair_fbapi()
    assert 'L90' in LIVES and rec(did)['fb_live']['id'] == 'L90' and 'Meta Business Suite' in (app.WARNINGS.get('fbend:L90') or ''), app.WARNINGS
    app.FB_ENDING.add((STAGE, did))
    assert 'กำลังจบไลฟ์ครั้งก่อน' in app.start_restream(STAGE, [did])[0]['error']
    app.FB_ENDING.discard((STAGE, did))
    G['fail_end'] = False
    app.repair_fbapi()
    assert 'L90' not in LIVES and rec(did).get('fb_live') is None and 'fbend:L90' not in app.WARNINGS

    # ---- a destination belongs to its Page: with a token for another one, nothing is done for it ----
    LIVES['L91'] = {'status': 'UNPUBLISHED', 'title': 't', 'made': time.time(), 'aired': False}
    app.set_dest(STAGE, did, fb_live={'id': 'L91', 'at': time.time()})
    new_page_file('999')
    app.repair_fbapi()
    assert rec(did)['fb_live']['id'] == 'L91' and 'L91' in LIVES and 'fbend:L91' in app.WARNINGS, 'not read as "over" by another Page'
    assert 'ไม่ใช่เพจที่เชื่อมอยู่ตอนนี้' in view(did)['server'] and app.fb_state()['channel'] == 'อีกเพจ'
    made = created()
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the refusal')
    assert 'ผูกกับเพจ' in view(did)['text'] and created() == made, view(did)
    new_page_file()
    app.repair_fbapi()
    assert 'L91' not in LIVES and rec(did).get('fb_live') is None and 'fbend:L91' not in app.WARNINGS

    # ---- public only when the server allows it; a live that went out is ended, its recording stays ----
    app.FB_PUBLIC = True
    assert app.fb_state()['privacies'] == ['unpublished', 'public']
    assert app.save_restream_dest(STAGE, {'id': did, 'kind': 'fbapi', 'name': 'FB', 'privacy': 'public'})['privacy'] == 'public'
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the public push')
    lp = rec(did)['fb_live']['id']
    assert LIVES[lp]['asked'] == 'LIVE_NOW'
    until(lambda: app.RESTREAM_RUN[(STAGE, did)]['sent'] > 0, what='a picture going out')
    app.stop_restream(STAGE, [did])        # (stopped before it was "proven": a picture went out, so it is a recording to keep)
    until(lambda: not running(did), what='the stop')
    assert LIVES[lp]['status'] == 'VOD' and 'จบไลฟ์บน Facebook แล้ว' in view(did)['text'], (LIVES[lp], view(did))
    # one that never got a single picture is deleted, not left as an empty post
    plan('refuse')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the refusal')
    assert f'L{G["n"]}' not in LIVES and 'ยังไม่มีภาพออก' in view(did)['text'], ('not a frame went out: deleted', view(did))
    # a live that aired and whose end failed, then Start again: carried on, and whatever the second push does, it is
    # ENDED with its recording kept - never deleted (this run did not make it, so "no picture this time" proves nothing)
    plan('hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the public push')
    la = rec(did)['fb_live']['id']
    until(lambda: app.RESTREAM_RUN[(STAGE, did)]['sent'] > 0, what='a picture going out')
    G['fail_end'] = True
    app.stop_restream(STAGE, [did])
    until(lambda: not running(did), what='the stop whose end fails')
    assert LIVES[la]['status'] == 'LIVE' and rec(did)['fb_live']['id'] == la
    G['fail_end'] = False
    plan('refuse')
    made = created()
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the second push to fail')
    assert created() == made and LIVES[la]['status'] == 'VOD', ('reused, then ended with its recording kept', LIVES.get(la))
    # the same from the repair pass: a LIVE leftover is ended, never deleted
    LIVES['L70'] = {'status': 'LIVE', 'title': 't', 'made': time.time(), 'aired': True}
    app.set_dest(STAGE, did, armed=False, proven=False, fb_live={'id': 'L70', 'at': time.time(), 'url': url_of('L70')})
    app.repair_fbapi()
    assert LIVES['L70']['status'] == 'VOD' and rec(did).get('fb_live') is None
    # a tab left open from before this kind existed cannot start it (it would not say what the start does)
    assert 'รีเฟรช' in app.start_restream(STAGE, [did], [])[0]['error'] and 'รีเฟรช' in app.start_restream(STAGE, [did], ['ytapi'])[0]['error']
    assert created() == made
    app.FB_PUBLIC = False
    assert 'แต่เซิร์ฟเวอร์ยอมให้' in refused(lambda: app.fb_live(STAGE, rec(did)), app.YTError), \
        'a destination saved as public cannot make a public live once the server stops allowing it'
    app.save_restream_dest(STAGE, {'id': did, 'kind': 'fbapi', 'name': 'FB', 'privacy': 'unpublished'})

    # ---- deleting never forgets a live video that is still to end ----
    LIVES['L95'] = {'status': 'UNPUBLISHED', 'title': 't', 'made': time.time(), 'aired': False}
    app.set_dest(STAGE, did, fb_live={'id': 'L95', 'at': time.time()})
    G['fail_end'] = True
    app.delete_restream_dest(STAGE, did)
    settle()
    assert not [d for d in app.load_dests(STAGE) if d['id'] == did] and app.fb_load_orphans()[0]['fb_live']['id'] == 'L95'
    assert 'L95' in LIVES and 'orphans.json' in app.WARNINGS.get('fbend:L95', ''), app.WARNINGS
    G['fail_end'] = False
    app.repair_fbapi()
    assert 'L95' not in LIVES and app.fb_load_orphans() == [] and 'fbend:L95' not in app.WARNINGS
    # left on a Page that is not the connected one: said once, with the real way out; removing the entry by hand clears it
    d2 = app.save_restream_dest(STAGE, {'kind': 'fbapi', 'name': 'FB2'})['id']
    LIVES['L96'] = {'status': 'UNPUBLISHED', 'title': 't', 'made': time.time(), 'aired': False}
    app.set_dest(STAGE, d2, fb_live={'id': 'L96', 'at': time.time()})
    new_page_file('999')
    app.delete_restream_dest(STAGE, d2)
    settle()
    app.repair_fbapi()
    w = app.WARNINGS.get(f'fborphan:{d2}', '')
    assert 'L96' in LIVES and app.fb_load_orphans() and 'orphans.json' in w and 'THE STANDARD' in w, (w, app.WARNINGS)
    kept = app.fb_load_orphans()
    app.fb_save_orphans([])
    app.repair_fbapi()
    assert f'fborphan:{d2}' not in app.WARNINGS and not any(k.startswith('fbend:') for k in app.WARNINGS), app.WARNINGS
    app.fb_save_orphans(kept)
    new_page_file()
    app.repair_fbapi()
    assert 'L96' not in LIVES and app.fb_load_orphans() == []
    # a delete whose write failed half way leaves an orphan entry AND the destination: the destination keeps its live
    d3 = app.save_restream_dest(STAGE, {'kind': 'fbapi', 'name': 'FB3'})['id']
    LIVES['L97'] = {'status': 'UNPUBLISHED', 'title': 't', 'made': time.time(), 'aired': False}
    app.set_dest(STAGE, d3, armed=True, fb_live={'id': 'L97', 'at': time.time()})
    app.fb_save_orphans([{'id': d3, 'stage': STAGE, 'name': 'FB3', 'orphan': True, 'channel': PAGE, 'fb_live': {'id': 'L97'}}])
    app.repair_fbapi()
    assert 'L97' in LIVES and app.fb_load_orphans() == [] and rec(d3)['fb_live']['id'] == 'L97'
    # what a deleted destination left is over already (ended by hand, as the bar asked), or gone: SAID once, nothing touched
    LIVES['L98'] = {'status': 'VOD', 'title': 't', 'made': time.time(), 'aired': True}
    app.fb_save_orphans([{'id': 'x' * 32, 'stage': STAGE, 'name': 'FBX', 'orphan': True, 'channel': PAGE, 'fb_live': {'id': 'L98'}},
                         {'id': 'y' * 32, 'stage': STAGE, 'name': 'FBY', 'orphan': True, 'channel': PAGE, 'fb_live': {'id': 'L99'}}])
    app.repair_fbapi()
    said = (app.RESTREAM / f'{STAGE}.log').read_text()
    app.repair_fbapi()
    assert LIVES['L98']['status'] == 'VOD' and app.fb_load_orphans() == [] and (app.RESTREAM / f'{STAGE}.log').read_text() == said
    assert said.count('(L98) จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ VOD)') == 1 and said.count('ไม่พบไลฟ์ (L99) แล้วตอนที่ระบบไปจบ') == 1, 'said, once'

    # ---- the Page's own live video is never touched, and the token is never in a log or a bar ----
    touched = [(c[0], c[1]) for c in CALLS if c[0] in ('POST', 'DELETE') and not c[1].endswith('/live_videos')]
    assert ('DELETE', 'OTHER') not in touched and ('POST', 'OTHER') not in touched and LIVES['OTHER']['status'] == 'LIVE', touched
    assert TOKEN not in json.dumps(app.WARNINGS, ensure_ascii=False)
    for f in app.RESTREAM.glob('*.log'):
        assert TOKEN not in f.read_text() and 'tokL' not in f.read_text(), f
    print('test_facebook_api: all checks passed')


if __name__ == '__main__':
    main()
