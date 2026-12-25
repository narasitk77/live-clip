"""Self-check for the YouTube API destination (a destination that makes its own YouTube live on a
connected channel). Runs a fake Google (OAuth + YouTube Data API), a fake ffmpeg and a fake MediaMTX:
no network. Run: python test_youtube_api.py"""
import base64, json, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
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
app.YT_LIVE_POLL = 0.05             # Go Live asks YouTube for "live" this often (2 s in production)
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

# ---- fake Google: OAuth token endpoint + the parts of the YouTube Data API the app uses ----
G = {'token_ok': True, 'force_privacy': None, 'n': 0, 'fail_insert': 0, 'fail_transition': False, 'fail_channels': False,
     'fail_bind': 0, 'slow_insert': 0, 'lose_insert': False, 'late_insert': False, 'cut_get': 0,
     'channel': 'UCk1v3FzlMu3r34LYgoHpH2w', 'api_401': False, 'made_504': False, 'active': True,
     'airs_on_bind': False, 'ignore_cd_put': False, 'transition_504': False, 'stuck_starting': False, 'fail_cd_put': False,
     'fail_thumb': False}
STREAMS, BROADCASTS, CALLS, THUMBS = {}, {'OTHER': {'life': 'live', 'privacy': 'public', 'stream': 'THEIRS'}}, [], {}


class Google(BaseHTTPRequestHandler):
    def reply(self, code, obj=None):
        raw = b'' if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass        # a late answer the app had already given up on (the lost-answer cases)

    def cut(self):
        """Headers promise more than is sent, then the connection closes: http.client.IncompleteRead."""
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', '500')
        self.end_headers()
        self.wfile.write(b'{"items": [')
        self.wfile.flush()
        self.close_connection = True

    def handle_any(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n) if n else b''
        if u.path == '/token':
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            CALLS.append(('TOKEN', form.get('grant_type')))
            if not G['token_ok']:
                return self.reply(400, {'error': 'invalid_grant', 'error_description': 'Token has been expired or revoked.'})
            return self.reply(200, {'access_token': 'at-' + str(time.time()), 'expires_in': 3600})
        if self.headers.get('Authorization', '')[:10] != 'Bearer at-':
            return self.reply(401, {'error': {'code': 401, 'message': 'no token'}})
        if G['api_401']:
            return self.reply(401, {'error': {'code': 401, 'message': 'Invalid Credentials', 'errors': [{'reason': 'authError'}]}})
        if u.path == '/upload/youtube/v3/thumbnails/set':     # thumbnails.set: the image is the body
            CALLS.append(('THUMB', q.get('videoId'), self.headers.get('Content-Type')))
            if G['fail_thumb']:
                return self.reply(403, {'error': {'code': 403, 'message': 'The authenticated user cannot set custom thumbnails', 'errors': [{'reason': 'forbidden'}]}})
            if q.get('videoId') not in BROADCASTS:
                return self.reply(404, {'error': {'code': 404, 'message': 'video not found', 'errors': [{'reason': 'videoNotFound'}]}})
            THUMBS[q['videoId']] = body
            return self.reply(200, {'items': [{'default': {'url': 'https://i.ytimg.com/x.jpg'}}]})
        path, method = u.path.replace('/youtube/v3/', ''), self.command
        data = json.loads(body) if body else {}
        CALLS.append((method, path, q.get('id'), data))
        if path == 'channels':
            if G['fail_channels']:
                return self.reply(503, {'error': {'code': 503, 'message': 'backend error', 'errors': [{'reason': 'backendError'}]}})
            return self.reply(200, {'items': [{'id': G['channel'], 'snippet': {'title': 'THE STANDARD' if G['channel'].startswith('UCk1') else 'อีกช่อง'}}]})
        if path == 'liveStreams' and method == 'POST':
            sid = f'S{len(STREAMS) + 1}'
            STREAMS[sid] = {'title': data['snippet']['title']}
            return self.reply(200, {'id': sid, 'cdn': {'ingestionInfo': {'rtmpsIngestionAddress': 'rtmps://a.rtmps.youtube.com/live2',
                                                                       'ingestionAddress': 'rtmp://a.rtmp.youtube.com/live2', 'streamName': f'yt-key-{sid}'}}})
        if path == 'liveStreams' and method == 'GET':
            sid = q.get('id')
            items = [{'id': sid, 'cdn': {'ingestionInfo': {'rtmpsIngestionAddress': 'rtmps://a.rtmps.youtube.com/live2',
                                                         'streamName': f'yt-key-{sid}'}},
                      'status': {'streamStatus': 'active' if G['active'] else 'ready', 'healthStatus': {'status': 'good'}}}] if sid in STREAMS else []
            return self.reply(200, {'items': items})
        if path == 'liveStreams' and method == 'DELETE':
            STREAMS.pop(q['id'], None)
            return self.reply(204)
        if path == 'liveBroadcasts' and method == 'POST' and G['fail_insert']:
            G['fail_insert'] -= 1
            return self.reply(500, {'error': {'code': 500, 'message': 'backend error', 'errors': [{'reason': 'backendError'}]}})
        if path == 'liveBroadcasts' and method == 'POST' and G['late_insert']:
            G['late_insert'] = False          # still being made when the app gives up and looks: it lands later
            time.sleep(1.0)
        if path == 'liveBroadcasts' and method == 'POST':
            G['n'] += 1
            bid = f'B{G["n"]}'
            privacy = G['force_privacy'] or data['status']['privacyStatus']
            BROADCASTS[bid] = {'life': 'created', 'privacy': privacy, 'title': data['snippet']['title'], 'stream': None,
                               'description': data['snippet'].get('description'),
                               'auto': data['contentDetails'], 'start': data['snippet']['scheduledStartTime'].replace('Z', '.000Z')}
            if G['made_504']:             # made, but the gateway gave up on the backend: a 5xx is not a "no"
                G['made_504'] = False
                return self.reply(504, {'error': {'code': 504, 'message': 'Deadline exceeded', 'errors': [{'reason': 'backendError'}]}})
            if G['slow_insert']:          # made on YouTube's side, the answer comes too late (or never)
                G['slow_insert'] -= 1
                time.sleep(1.0)
                return self.reply(200, {'id': bid})
            if G['lose_insert']:          # the request never got through: nothing made
                G['lose_insert'] = False
                BROADCASTS.pop(bid)
                G['n'] -= 1
                time.sleep(1.0)
                return self.reply(500, {})
            return self.reply(200, {'id': bid, 'status': {'privacyStatus': privacy, 'lifeCycleStatus': 'created'}})
        if path == 'liveBroadcasts' and method == 'GET' and q.get('broadcastStatus') == 'upcoming':
            return self.reply(200, {'items': [{'id': k, 'snippet': {'title': b.get('title'), 'scheduledStartTime': b.get('start')},
                                               'status': {'lifeCycleStatus': b['life'], 'privacyStatus': b['privacy']}}
                                              for k, b in BROADCASTS.items() if b['life'] in ('created', 'ready')]})
        if path == 'liveBroadcasts' and method == 'GET':
            if G['cut_get']:
                G['cut_get'] -= 1
                return self.cut()
            b = BROADCASTS.get(q.get('id'))
            return self.reply(200, {'items': [{'id': q['id'], 'status': {'lifeCycleStatus': b['life'], 'privacyStatus': b['privacy']},
                                               'contentDetails': {**(b.get('auto') or {}), 'boundStreamId': b['stream'],
                                                                  'enableAutoStart': (b.get('auto') or {}).get('enableAutoStart', True)}}] if b else []})
        if path == 'liveBroadcasts/bind':
            if G['fail_bind']:
                G['fail_bind'] -= 1
                return self.reply(503, {'error': {'code': 503, 'message': 'backend error', 'errors': [{'reason': 'backendError'}]}})
            BROADCASTS[q['id']]['stream'] = q['streamId']
            if BROADCASTS[q['id']]['life'] == 'created':
                BROADCASTS[q['id']]['life'] = 'ready'
            if G['airs_on_bind'] and (BROADCASTS[q['id']].get('auto') or {}).get('enableAutoStart', True) and G['active']:
                BROADCASTS[q['id']]['life'] = 'live'
            return self.reply(200, {'id': q['id']})
        if path == 'liveBroadcasts' and method == 'PUT':      # update: the parts sent; what is left out is kept
            b = BROADCASTS.get(data.get('id'))
            if not b:
                return self.reply(404, {'error': {'code': 404, 'message': 'broadcast not found', 'errors': [{'reason': 'liveBroadcastNotFound'}]}})
            sn, stt = data.get('snippet') or {}, data.get('status') or {}
            b.update({k: v for k, v in (('title', sn.get('title')), ('description', sn.get('description')),
                                        ('start', (sn.get('scheduledStartTime') or '').replace('Z', '.000Z') or None),
                                        ('privacy', stt.get('privacyStatus'))) if v is not None})
            if 'contentDetails' in data and G['fail_cd_put']:
                return self.reply(503, {'error': {'code': 503, 'message': 'backend error', 'errors': [{'reason': 'backendError'}]}})
            if 'broadcastStreamDelayMs' not in ((data.get('contentDetails') or {}).get('monitorStream') or {'broadcastStreamDelayMs': 0}):
                return self.reply(400, {'error': {'code': 400, 'message': 'broadcastStreamDelayMs required', 'errors': [{'reason': 'required'}]}})
            if 'contentDetails' in data and not G['ignore_cd_put']:
                b['auto'] = dict(data['contentDetails'])
            return self.reply(200, {'id': data['id'], 'status': {'privacyStatus': b['privacy']}})
        if path == 'liveBroadcasts/transition' and q.get('broadcastStatus') == 'live':
            b = BROADCASTS[q['id']]
            if (b.get('auto') or {}).get('monitorStream', {}).get('enableMonitorStream', True) and b['life'] != 'testing':
                return self.reply(403, {'error': {'code': 403, 'message': 'Invalid transition', 'errors': [{'reason': 'invalidTransition'}]}})
            if not G['active']:
                return self.reply(403, {'error': {'code': 403, 'message': 'stream inactive', 'errors': [{'reason': 'errorStreamInactive'}]}})
            b['life'] = 'liveStarting' if G['stuck_starting'] else 'live'
            if G['transition_504']:
                G['transition_504'] = False
                return self.reply(504, {'error': {'code': 504, 'message': 'Deadline exceeded', 'errors': [{'reason': 'backendError'}]}})
            return self.reply(200, {'id': q['id'], 'status': {'lifeCycleStatus': 'liveStarting'}})
        if path == 'liveBroadcasts/transition':
            if G['fail_transition']:
                return self.reply(503, {'error': {'code': 503, 'message': 'backend error', 'errors': [{'reason': 'backendError'}]}})
            b = BROADCASTS[q['id']]
            if b['life'] not in ('testing', 'live'):
                return self.reply(403, {'error': {'code': 403, 'message': 'Invalid transition', 'errors': [{'reason': 'invalidTransition'}]}})
            b['life'] = 'complete'
            return self.reply(200, {'id': q['id'], 'status': {'lifeCycleStatus': 'complete'}})
        if path == 'liveBroadcasts' and method == 'DELETE':
            BROADCASTS.pop(q['id'], None)
            return self.reply(204)
        return self.reply(404, {'error': {'code': 404, 'message': 'unknown ' + path}})

    do_GET = do_POST = do_DELETE = do_PUT = handle_any

    def log_message(self, *a):
        pass


google = ThreadingHTTPServer(('127.0.0.1', 0), Google)
threading.Thread(target=google.serve_forever, daemon=True).start()
app.YT_OAUTH = f'http://127.0.0.1:{google.server_port}/token'
app.YT_BASE = f'http://127.0.0.1:{google.server_port}/youtube/v3'
app.YT_UPLOAD = f'http://127.0.0.1:{google.server_port}/upload/youtube/v3'
app.SHOW_LEAD = 0
PNG = b'\x89PNG\r\n\x1a\n' + b'x' * 64


def sets():
    return {x['id']: x for x in app.restream_state([STAGE])['stages'][STAGE]['shows']}


def bkk(t):
    return datetime.fromtimestamp(t, app.BKK).strftime('%Y-%m-%dT%H:%M')
STAGE = 'relay1'


def until(cond, timeout=6, what=''):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.03)
    raise AssertionError(f'timed out waiting for: {what} (rows: {[(d["name"], d["status"], d.get("text")) for d in app.restream_state([STAGE])["stages"][STAGE]["dests"]]})')


def plan(key, *steps):
    (tmp / 'plan.json').write_text(json.dumps({key: list(steps)}))
    for f in list(tmp.glob('count-*')) + list(tmp.glob('calls-*')):
        f.unlink()


def pushes(key):
    f = tmp / f'calls-{key}'
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def view(did):
    return next(d for d in app.restream_state([STAGE])['stages'][STAGE]['dests'] if d['id'] == did)


def rec(did):
    return next(d for d in app.load_dests(STAGE) if d['id'] == did)


def mutating():
    """Every call that changes something on the channel, by the broadcast or stream it touched."""
    return [(c[0], c[1], c[2]) for c in CALLS if c[0] in ('POST', 'DELETE', 'PUT') and c[1] != 'channels']


def settle():
    """Let the repair pass that a delete started finish (two passes never run at once: a second is skipped)."""
    for th in threading.enumerate():
        if th.name == 'ytapi-repair':
            th.join()


def refused(fn, kind):
    try:
        fn()
    except kind as e:
        return str(e) or True
    return False


def main():
    # ---- not connected: the kind cannot be saved, the page is told ----
    assert app.yt_state()['connected'] is False
    assert 'ยังไม่ได้เชื่อม' in refused(lambda: app.save_restream_dest(STAGE, {'kind': 'ytapi', 'name': 'YT'}), BadRequest)
    app.YTAPI.mkdir(parents=True, exist_ok=True)
    (app.YTAPI / 'client.json').write_text(json.dumps({'id': '1-abc.apps.googleusercontent.com', 'secret': 'GOCSPX-secret'}))
    (app.YTAPI / 'token.json').write_text(json.dumps({'refresh_token': '1//refresh'}))
    app.yt_check()
    st = app.yt_state()
    assert st['connected'] and st['channel'] == 'THE STANDARD' and st['privacies'] == ['private', 'unlisted'], st

    # ---- saving: private or unlisted only, unless the server allows public ----
    assert 'YOUTUBE_API_PUBLIC' in refused(lambda: app.save_restream_dest(STAGE, {'kind': 'ytapi', 'name': 'YT', 'privacy': 'public'}), BadRequest)
    v = app.save_restream_dest(STAGE, {'kind': 'ytapi', 'name': 'YouTube ช่องหลัก (Private)', 'title': 'ทดสอบ <b>สด</b>'})
    did = v['id']
    assert v['kind'] == 'ytapi' and v['privacy'] == 'private' and v['has_key'] and v['broadcast'] is None, v
    assert rec(did)['title'] == 'ทดสอบ bสด/b' and 'key' not in rec(did), 'YouTube refuses < > in a title; no key is kept for this kind'
    assert 'เปลี่ยนชนิด' in refused(lambda: app.save_restream_dest(STAGE, {'id': did, 'name': 'x', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'k'}), BadRequest), \
        'saving it as a key destination would turn it into one, broadcast id and all'
    rd = app.save_restream_dest(STAGE, {'name': 'RTMP เดิม', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'plain-key'})['id']
    assert 'เปลี่ยนชนิด' in refused(lambda: app.save_restream_dest(STAGE, {'kind': 'ytapi', 'id': rd, 'name': 'x'}), BadRequest)
    app.delete_restream_dest(STAGE, rd)

    # ---- a Relay source may send out to it by itself (it has no key, and needs none) ----
    assert app.RELAY_STAGE == STAGE
    app.RELAY.mkdir(parents=True, exist_ok=True)
    src = app.save_relay_source({'name': 'ทดสอบ', 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'out': [did]})
    assert src['out'] == [did], src
    app.delete_relay_source(src['id'])

    # ---- start: a stream of its own, a new PRIVATE broadcast bound to it, then the push ----
    READY.add(STAGE); DELIVERING.add(STAGE)
    plan('yt-key-S1', 'hang')
    res = app.start_restream(STAGE, [did])
    assert res == [{'id': did, 'ok': True, 'note': None}], res
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    b1 = rec(did)['yt_broadcast']['id']
    assert BROADCASTS[b1]['description'] is None, 'no caption: nothing extra shows on the watch page'
    assert BROADCASTS[b1]['privacy'] == 'private' and BROADCASTS[b1]['stream'] == 'S1' and rec(did)['yt_stream'] == 'S1'
    assert BROADCASTS[b1]['title'] == 'ทดสอบ bสด/b'
    assert BROADCASTS[b1]['auto']['enableAutoStart'] is True and BROADCASTS[b1]['auto']['enableAutoStop'] is False, \
        'live as soon as the picture arrives; a re-pull gap must not end it'
    cmd = pushes('yt-key-S1')[0]
    assert cmd[cmd.index('-rtmp_playpath') + 1] == 'yt-key-S1' and cmd[-1].startswith('rtmps://a.rtmps.youtube.com'), cmd
    assert view(did)['broadcast'] == b1 and 'yt-key' not in json.dumps(app.restream_state([STAGE]), ensure_ascii=False), \
        'the page sees the broadcast, never the stream key'
    BROADCASTS[b1]['life'] = 'live'
    # a drop: the same broadcast, no second one
    (tmp / 'plan.json').write_text(json.dumps({'yt-key-S1': ['air0.5', 'hang']}))
    for f in tmp.glob('count-*'):
        f.unlink()
    procs = [r['proc'] for r in app.RESTREAM_RUN.values()]
    procs[0].kill()
    until(lambda: len(pushes('yt-key-S1')) >= 2 and view(did)['status'] == 'streaming', what='the reconnect')
    assert sum(1 for c in CALLS if c[:2] == ('POST', 'liveBroadcasts')) == 1, 'a reconnect carries on the same broadcast'
    # stop: the broadcast this server made is ended, and only it
    app.stop_restream(STAGE, [did])
    until(lambda: did not in [r['id'] for r in app.RESTREAM_RUN.values()], what='the stop')
    assert BROADCASTS[b1]['life'] == 'complete' and rec(did).get('yt_broadcast') is None
    assert 'จบไลฟ์บน YouTube แล้ว' in view(did)['text'], view(did)

    # ---- a push that never gets through: its broadcast never aired, so it is deleted, not left "upcoming" ----
    plan('yt-key-S1', 'refuse')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the refusal')
    b2 = f'B{G["n"]}'
    assert b2 != b1 and b2 not in BROADCASTS, 'deleted'
    assert sum(1 for c in CALLS if c[:2] == ('POST', 'liveStreams')) == 1, 'its own stream is made once and reused'
    assert 'ยังไม่ได้ออกอากาศ ลบรายการทิ้งแล้ว' in view(did)['text'], view(did)

    # ---- YouTube makes it something other than asked: deleted, nothing pushed ----
    G['force_privacy'] = 'public'
    plan('yt-key-S1', 'hang')
    made = G['n']
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the refusal to push into a public broadcast')
    assert not pushes('yt-key-S1') and f'B{G["n"]}' not in BROADCASTS and 'ทั้งที่ขอ private' in view(did)['text'], view(did)
    assert G['n'] == made + 1, 'thrown away once, not made again on a retry'
    G['force_privacy'] = None

    # ---- ended on YouTube's side: the push stops, no new broadcast in its place ----
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    b4 = rec(did)['yt_broadcast']['id']
    BROADCASTS[b4]['life'] = 'complete'            # someone pressed End in YouTube Studio
    made = G['n']
    [r['proc'] for r in app.RESTREAM_RUN.values()][0].kill()
    until(lambda: did not in [r['id'] for r in app.RESTREAM_RUN.values()], what='the push to stop')
    v = view(did)
    assert G['n'] == made and v['status'] == 'stopped' and v['by'] == 'system' and 'จบไปแล้วจากฝั่ง YouTube' in v['text'], v
    assert 'จบอยู่ก่อนแล้ว' not in v['text'] and BROADCASTS[b4]['life'] == 'complete', ('said once, by the push that found it', v)
    assert 'จบอยู่ก่อนแล้ว' not in (app.RESTREAM / f'{STAGE}.log').read_text(), 'nor a second time in the stage\'s events'
    app.restream_state([STAGE])
    assert any(k.startswith('rs:') for k in app.WARNINGS), 'said in the yellow bar'
    app.sync_warnings('rs:', {})

    # ---- Stop, and the broadcast is over already (ended in YouTube Studio while the push never noticed): SAID, and
    # nothing is ended or deleted - "stopped" alone would read as "this server ended it just now" ----
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    bo = rec(did)['yt_broadcast']['id']
    BROADCASTS[bo]['life'] = 'complete'
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    v = view(did)
    assert BROADCASTS[bo]['life'] == 'complete' and rec(did).get('yt_broadcast') is None, 'left as it is, and forgotten'
    assert v['status'] == 'stopped' and 'มีคนกดหยุด' in v['text'] and 'จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ complete)' in v['text'] and bo in v['text'], v
    assert f'(สถานะ complete) จึงไม่ได้จบหรือลบอะไรเพิ่ม https://youtu.be/{bo}' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'and in the stage\'s events'
    # ... and one that is not there any more (deleted in YouTube Studio)
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    bg = rec(did)['yt_broadcast']['id']
    BROADCASTS.pop(bg)
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    assert rec(did).get('yt_broadcast') is None and f'({bg}) ไม่อยู่ในช่องแล้วตอนที่ระบบไปจบ' in view(did)['text'], view(did)
    assert f'({bg}) ไม่อยู่ในช่องแล้ว' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'and in the stage\'s events'

    # ---- the permission was taken back: loud, not "nothing happened" ----
    G['token_ok'] = False
    app.YT_ACCESS.clear()
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the failure')
    assert 'ถูกยกเลิก' in view(did)['text'] and 'Stream key' not in view(did)['text'] and not pushes('yt-key-S1'), view(did)
    G['token_ok'] = True

    # ---- YouTube itself fails: said as that, not as a wrong server or key ----
    G['fail_insert'] = 5
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'failed', what='the failure')
    v = view(did)
    assert 'เตรียมไลฟ์บน YouTube ไม่สำเร็จ' in v['text'] and 'backendError' in v['text'] and 'Stream key' not in v['text'], v
    G['fail_insert'] = 0
    # a 5xx is not a definite "no": each try is written down, looked for, and dropped only when it never shows up
    assert len(rec(did)['yt_pending']) == 2, rec(did)['yt_pending']
    app.YT_PENDING_WAIT = app.YT_PENDING_GIVEUP = 0
    app.repair_ytapi()
    assert not rec(did)['yt_pending']
    app.YT_PENDING_WAIT, app.YT_PENDING_GIVEUP = 120, 1800

    # ---- after a restart: carries on its broadcast; one ended meanwhile is not replaced ----
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    b6 = rec(did)['yt_broadcast']['id']
    BROADCASTS[b6]['life'] = 'live'
    run = app.RESTREAM_RUN[(STAGE, did)]
    run['stop'].set(); run['proc'].kill()            # the app "dies": no stop written, still armed
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the thread to end')
    # (its finally ended the broadcast: put the record back as a crash would have left it)
    BROADCASTS[b6]['life'] = 'live'
    app.set_dest(STAGE, did, armed=True, yt_broadcast={'id': b6, 'at': time.time()}, last=None)
    (app.RESTREAM / '.alive').touch()
    made = G['n']
    app.resume_restreams()
    until(lambda: view(did)['status'] == 'streaming', what='the resumed push')
    assert G['n'] == made and rec(did)['yt_broadcast']['id'] == b6, 'the same broadcast after a restart'
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    app.set_dest(STAGE, did, armed=True, yt_broadcast={'id': b6, 'at': time.time()}, last=None)   # b6 is complete now
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN and view(did)['status'] == 'stopped', what='the resumed push to give up')
    assert G['n'] == made and 'จบไปแล้วจากฝั่ง YouTube' in view(did)['text'], view(did)
    # a live set's member resumed after a restart keeps its hold: Auto-start turned on meanwhile is turned off before the
    # picture returns to the broadcast
    rs_sid = app.save_show(STAGE, {'name': 'ต่อหลังเริ่มใหม่', 'dests': [did]})['id']
    app.set_show(rs_sid, live=True, phase='backstage', started_at=time.time(), went={})
    BROADCASTS['B70'] = {'life': 'ready', 'privacy': 'private', 'stream': 'S1', 'title': 't',
                         'auto': {'enableAutoStart': True, 'enableAutoStop': False, 'enableDvr': True, 'monitorStream': {'enableMonitorStream': False}}}
    plan('yt-key-S1', 'hang')
    app.set_dest(STAGE, did, armed=True, yt_broadcast={'id': 'B70', 'at': time.time()}, last=None)
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    until(lambda: view(did)['status'] == 'streaming', what='the resumed member')
    assert app.RESTREAM_RUN[(STAGE, did)]['meta'].get('hold') and BROADCASTS['B70']['auto']['enableAutoStart'] is False, BROADCASTS['B70']
    assert app.RESTREAM_RUN[(STAGE, did)]['meta'].get('set') == rs_sid
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    # ... but once its set is on air (another member out in public), Auto-start someone turned on is left alone
    app.set_show(rs_sid, live=True, phase='live', went={'x-out': time.time()})
    BROADCASTS['B71'] = {'life': 'ready', 'privacy': 'private', 'stream': 'S1', 'title': 't',
                         'auto': {'enableAutoStart': True, 'enableAutoStop': False, 'enableDvr': True, 'monitorStream': {'enableMonitorStream': False}}}
    app.set_dest(STAGE, did, armed=True, yt_broadcast={'id': 'B71', 'at': time.time()}, last=None)
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    until(lambda: view(did)['status'] == 'streaming', what='the resumed member of a set on air')
    assert BROADCASTS['B71']['auto']['enableAutoStart'] is True, BROADCASTS['B71']
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    app.set_show(rs_sid, live=False, phase=None)
    app.delete_show(STAGE, rs_sid)
    settle()

    # ---- a bind that fails once: the retry binds the broadcast it already made, never pushes into an unbound one ----
    G['fail_bind'] = 1
    plan('yt-key-S1', 'hang')
    made = G['n']
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push after a failed bind')
    bb = rec(did)['yt_broadcast']['id']
    assert G['n'] == made + 1 and BROADCASTS[bb]['stream'] == 'S1', (G['n'] - made, BROADCASTS[bb])
    binds = sum(1 for c in CALLS if c[1] == 'liveBroadcasts/bind')
    BROADCASTS[bb]['life'] = 'live'
    until(lambda: rec(did)['proven'], what='a steady push')   # a drop before that would count as a second failure
    (tmp / 'plan.json').write_text(json.dumps({'yt-key-S1': ['air0.5', 'hang']}))
    [r['proc'] for r in app.RESTREAM_RUN.values()][0].kill()
    until(lambda: len(pushes('yt-key-S1')) >= 2 and view(did)['status'] == 'streaming', what='the reconnect')
    assert sum(1 for c in CALLS if c[1] == 'liveBroadcasts/bind') == binds, 'already bound: a reconnect does not bind again'
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')

    # ---- a Start that finds the recorded broadcast over already: said before the new one is made (the event line is the
    # only place it is said) ----
    BROADCASTS['B52'] = {'life': 'complete', 'privacy': 'private', 'stream': 'S1'}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B52', 'at': time.time()})
    made = G['n']
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    assert BROADCASTS['B52']['life'] == 'complete' and G['n'] == made + 1 and rec(did)['yt_broadcast']['id'] != 'B52', rec(did)
    assert '(สถานะ complete) จึงไม่ได้จบหรือลบอะไรเพิ่ม https://youtu.be/B52' in (app.RESTREAM / f'{STAGE}.log').read_text(), 'said by the Start that found it'
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')

    # ---- a caption (a live set sets one on its YouTube API members) goes up as the broadcast's description ----
    app.set_dest(STAGE, did, yt_broadcast=None)
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did], None, {'caption': 'แคปชั่นทดสอบ\nบรรทัดสอง', 'title': 'ชื่อจากชุด'})
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    b = BROADCASTS[rec(did)['yt_broadcast']['id']]
    assert (b['description'], b['title']) == ('แคปชั่นทดสอบ\nบรรทัดสอง', 'ชื่อจากชุด'), b
    assert 'caption' not in rec(did) and rec(did).get('title') != 'ชื่อจากชุด', 'the destination keeps its own'
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')

    # ---- a live set's backstage: the broadcast is held (no auto start, no monitor stream), Go Live is one transition
    # straight to live, refused while YouTube does not see the picture ----
    sx = app.save_show(STAGE, {'name': 'ชุด YT', 'dests': [did], 'title': 'ชื่อชุด', 'caption': 'แคปชั่นชุด'})['id']
    plan('yt-key-S1', 'hang')
    G['active'] = False
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    bh = rec(did)['yt_broadcast']['id']
    assert BROADCASTS[bh]['auto']['enableAutoStart'] is False and BROADCASTS[bh]['auto']['monitorStream'] == {'enableMonitorStream': False}
    assert (BROADCASTS[bh]['life'], BROADCASTS[bh]['title'], BROADCASTS[bh]['description']) == ('ready', 'ชื่อชุด', 'แคปชั่นชุด'), BROADCASTS[bh]
    assert 'YouTube ยังไม่เห็นภาพ' in (refused(lambda: app.show_golive(STAGE, sx), ClipError) or '') and BROADCASTS[bh]['life'] == 'ready'
    # mid-backstage someone turns Auto-start on in Studio: the next hold check (every SHOW_HOLD_EVERY) holds it again
    raw = lambda: next(y for y in app.load_shows() if y['id'] == sx)     # noqa: E731
    BROADCASTS[bh]['auto'] = {**BROADCASTS[bh]['auto'], 'enableAutoStart': True}
    app.YT_HOLD_SEEN.clear(); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert BROADCASTS[bh]['auto']['enableAutoStart'] is False and BROADCASTS[bh]['life'] == 'ready', BROADCASTS[bh]
    assert any('ระหว่าง Backstage' in e['text'] and 'ปิดให้แล้ว' in e['text'] for e in app.rs_log(STAGE)), [e['text'] for e in app.rs_log(STAGE)][-3:]
    asked = lambda: sum(1 for c in CALLS if c[0] == 'GET' and c[1] == 'liveBroadcasts' and c[2] == bh)     # noqa: E731
    n_asked = asked()
    app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert asked() == n_asked, 'asked every SHOW_HOLD_EVERY, not at every readiness turn (quota)'
    # ... turned Private in Studio while the destination says unlisted/public: said before Go Live (which would not change it)
    was, kind = BROADCASTS[bh]['privacy'], rec(did)['privacy']
    for dest_is, yt_is, told in (('unlisted', 'private', True), ('unlisted', 'unlisted', False), ('private', 'unlisted', False)):
        app.set_dest(STAGE, did, privacy=dest_is); BROADCASTS[bh]['privacy'] = yt_is
        app.YT_HOLD_SEEN[bh] = (0, (app.YT_HOLD_SEEN.get(bh) or (0, None))[1]); app.SHOW_READY.pop(sx, None)
        app.show_tick_backstage(raw(), time.time())
        assert ('ถูกเปลี่ยนเป็น private' in (app.WARNINGS.get(f'show:{sx}:{did}') or '')) is told, (dest_is, yt_is, app.WARNINGS.get(f'show:{sx}:{did}'))
    app.set_dest(STAGE, did, privacy=kind); BROADCASTS[bh]['privacy'] = was
    n_asked = asked()
    # ... an update YouTube does not answer is tried again at the next check, not at every readiness turn (50 units each)
    BROADCASTS[bh]['auto'] = {**BROADCASTS[bh]['auto'], 'enableAutoStart': True}
    G['fail_cd_put'] = True
    app.YT_HOLD_SEEN.clear()
    for _ in range(2):
        app.SHOW_READY.pop(sx, None)
        app.show_tick_backstage(raw(), time.time())
    G['fail_cd_put'] = False
    assert sum(1 for c in CALLS if c[0] == 'PUT' and c[2] is None and 'contentDetails' in c[3] and c[3].get('id') == bh) >= 1
    assert asked() == n_asked + 1, 'one question, then quiet until the next check'
    BROADCASTS[bh]['auto'] = {**BROADCASTS[bh]['auto'], 'enableAutoStart': False}
    # ... monitor stream alone, and it does not stick: Go Live would fail - said so, not "may air by itself any moment"
    BROADCASTS[bh]['auto'] = {**BROADCASTS[bh]['auto'], 'monitorStream': {'enableMonitorStream': True, 'broadcastStreamDelayMs': 0}}
    G['ignore_cd_put'] = True
    app.YT_HOLD_SEEN.clear(); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    G['ignore_cd_put'] = False
    why = app.SHOW_READY[sx][did]['why']
    assert 'monitor stream' in why and 'Go Live จะไม่ผ่าน' in why and 'อาจออกอากาศเองได้ทุกเมื่อ' not in why, why
    assert app.WARNINGS.get(f'show:{sx}:{did}'), 'the member\'s own alert line'
    # ... held again at a later check: its alert is over
    G['ignore_cd_put'] = False
    app.YT_HOLD_SEEN[bh] = (0, app.YT_HOLD_SEEN[bh][1])
    app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert BROADCASTS[bh]['auto']['monitorStream']['enableMonitorStream'] is False and not app.WARNINGS.get(f'show:{sx}:{did}'), app.WARNINGS.get(f'show:{sx}:{did}')
    # ... one that went on air by itself before Go Live is said loud (event + the set's alert), once
    BROADCASTS[bh]['life'] = 'live'
    app.YT_HOLD_SEEN.clear(); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert 'ออกอากาศไปเองแล้วก่อน Go Live' in app.SHOW_READY[sx][did]['why'], app.SHOW_READY[sx]
    assert 'ออกอากาศไปเองแล้วก่อน Go Live' in (app.WARNINGS.get(f'show:{sx}:{did}') or ''), app.WARNINGS.get(f'show:{sx}:{did}')
    said = lambda: sum('ออกอากาศไปเองแล้ว' in e['text'] for e in app.rs_log(STAGE))     # noqa: E731
    n_said = said()
    app.YT_HOLD_SEEN[bh] = (0, app.YT_HOLD_SEEN[bh][1])       # due again, the same answer
    app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert said() == n_said, 'said once, not at every check'
    BROADCASTS[bh]['life'] = 'liveStarting'                     # (the same event a state earlier: not said again)
    app.YT_HOLD_SEEN[bh] = (0, app.YT_HOLD_SEEN[bh][1]); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert said() == n_said, 'liveStarting then live is one event'
    # ... testing (only the channel sees it, and Go Live from here cannot take it) is said as what it is
    BROADCASTS[bh]['life'] = 'testing'
    app.YT_HOLD_SEEN.clear(); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    why = app.SHOW_READY[sx][did]['why']
    assert 'ขั้นทดสอบ' in why and 'ยังไม่มีผู้ชม' in why and 'ออกอากาศไปเอง' not in why, why
    BROADCASTS[bh]['life'] = 'live'                            # the operator did as told: live from Studio
    app.YT_HOLD_SEEN[bh] = (0, app.YT_HOLD_SEEN[bh][1]); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    why = app.SHOW_READY[sx][did]['why']
    assert 'จาก YouTube Studio' in why and 'Auto-start' not in why, why
    n_said = said()
    app.YT_HOLD_SEEN[bh] = (0, app.YT_HOLD_SEEN[bh][1]); app.SHOW_READY.pop(sx, None)     # ... and at the next check too
    app.show_tick_backstage(raw(), time.time())
    assert 'จาก YouTube Studio' in app.SHOW_READY[sx][did]['why'] and said() == n_said, app.SHOW_READY[sx]
    BROADCASTS[bh]['life'] = 'complete'                        # ended in Studio: said, not taken for "held again"
    app.YT_HOLD_SEEN[bh] = (0, app.YT_HOLD_SEEN[bh][1]); app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert 'จบไปแล้ว' in app.SHOW_READY[sx][did]['why'] and 'จบไปแล้ว' in (app.WARNINGS.get(f'show:{sx}:{did}') or ''), app.SHOW_READY[sx]
    BROADCASTS[bh]['life'] = 'live'
    # ... once the set is on air (a YouTube member still to go), it is the operator's: neither said nor held again
    app.YT_HOLD_SEEN.clear(); app.set_warning(f'show:{sx}:{did}', None); app.SHOW_READY.pop(sx, None)
    app.set_show(sx, phase='live', went={'x-out': time.time()})     # (another member is out in public)
    BROADCASTS[bh]['life'] = 'ready'                           # (still to go: someone may bring it up from Studio)
    BROADCASTS[bh]['auto'] = {**BROADCASTS[bh]['auto'], 'enableAutoStart': True}
    app.show_tick_backstage(raw(), time.time())
    assert not app.WARNINGS.get(f'show:{sx}:{did}') and BROADCASTS[bh]['auto']['enableAutoStart'] is True, (app.WARNINGS.get(f'show:{sx}:{did}'), BROADCASTS[bh])
    # ... but a Go Live where only a Facebook rehearsal went (phase 'live', nothing out in public) is still before air
    app.YT_HOLD_SEEN.clear(); app.SHOW_READY.pop(sx, None)
    app.set_show(sx, went={'x-fb': time.time()}, rehearsed=['x-fb'])
    app.show_tick_backstage(raw(), time.time())
    assert BROADCASTS[bh]['auto']['enableAutoStart'] is False, 'held again: a rehearsal is not on air'
    BROADCASTS[bh]['life'] = 'live'
    app.set_show(sx, phase='backstage', went={}, rehearsed=[])
    # ... but on air because a Go Live is putting it there (a press while this check runs) is not "by itself"
    app.YT_HOLD_SEEN.clear(); app.set_warning(f'show:{sx}:{did}', None); app.SHOW_READY.pop(sx, None)
    stale = raw()                                              # the snapshot the check started from
    app.SHOW_GOING.add(sx)
    try:
        assert app.yt_hold_watch(STAGE, sx, rec(did), time.time()) is None and not app.WARNINGS.get(f'show:{sx}:{did}'), 'a Go Live under way'
    finally:
        app.SHOW_GOING.discard(sx)
    app.set_show(sx, went={did: time.time()})                  # ... or has just counted it
    app.YT_HOLD_SEEN.clear()
    app.show_tick_backstage(stale, time.time())
    assert not app.WARNINGS.get(f'show:{sx}:{did}') and 'ออกอากาศไปเอง' not in app.SHOW_READY[sx][did]['why'], (app.WARNINGS.get(f'show:{sx}:{did}'), app.SHOW_READY[sx])
    app.set_show(sx, went={})
    BROADCASTS[bh]['life'] = 'ready'                           # (back to the path below)
    app.YT_HOLD_SEEN.clear(); app.set_warning(f'show:{sx}:{did}', None)
    G['active'] = True
    G['cut_get'] = 1                # a read before the transition is cut: nothing was asked of YouTube - "not yet", not "may be on air"
    got = app.show_golive(STAGE, sx)
    assert not got['ok'] and 'อาจออกอากาศ' not in got['text'] and 'ยังไม่ออก' in got['text'] and BROADCASTS[bh]['life'] == 'ready', got
    G['transition_504'] = True      # made on YouTube's side, the answer lost: never said as "not on air"
    got = app.show_golive(STAGE, sx)
    assert not got['ok'] and BROADCASTS[bh]['life'] == 'live', (got, BROADCASTS[bh])
    assert 'อาจออกอากาศไปแล้ว' in got['text'] and 'ไม่รู้ผล' in got['text'] and 'ยังไม่ออก' not in got['text'], got['text']
    assert 'ยังไม่มีช่องไหนออกอากาศ' not in got['text'], 'no answer is not "nothing aired"'
    assert [e['text'] for e in app.rs_log(STAGE) if e['dest'] == rec(did)['name']][-1].startswith('Go Live ไม่รู้ผล'), 'not "failed": it may be on air'
    app.YT_HOLD_SEEN.clear(); app.SHOW_READY.pop(sx, None)       # the next hold check finds it on air: its own Go Live, not Auto-start
    app.show_tick_backstage(raw(), time.time())
    assert 'ออกอากาศไปเอง' not in app.SHOW_READY[sx][did]['why'] and not app.WARNINGS.get(f'show:{sx}:{did}'), (app.SHOW_READY[sx], app.WARNINGS.get(f'show:{sx}:{did}'))
    assert 'ไม่รู้ผล' in (app.WARNINGS.get(f'show:{sx}') or ''), 'the Go Live\'s own (true) alert stays'
    n_asked = asked()
    app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert asked() == n_asked, 'a quiet answer waits SHOW_HOLD_EVERY too'
    G['cut_get'] = 1                # a press again whose first question is cut (before any transition): the lost answer stays
    app.show_golive(STAGE, sx)
    assert did in (raw().get('golive_unsure') or []), raw().get('golive_unsure')
    got = app.show_golive(STAGE, sx)       # a press again: YouTube says it is on air, the set counts it
    assert got['ok'] and 'อยู่แล้ว' in got['results'][0]['note'] and BROADCASTS[bh]['life'] == 'live' and sets()[sx]['state'] == 'live', (got, BROADCASTS[bh])
    app.show_stop(STAGE, sx)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    assert BROADCASTS[bh]['life'] == 'complete' and rec(did).get('yt_broadcast') is None
    # a reconnect in backstage takes its broadcast on again only once it is held (Auto-start turned on meanwhile would
    # air it as the picture comes back)
    plan('yt-key-S1', 'air3', 'hang')
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    bh2 = rec(did)['yt_broadcast']['id']
    BROADCASTS[bh2]['auto'] = {**BROADCASTS[bh2]['auto'], 'enableAutoStart': True}
    until(lambda: len(pushes('yt-key-S1')) >= 2 and view(did)['status'] == 'streaming', timeout=10, what='the reconnect')
    assert rec(did)['yt_broadcast']['id'] == bh2 and BROADCASTS[bh2]['auto']['enableAutoStart'] is False and BROADCASTS[bh2]['life'] == 'ready', BROADCASTS[bh2]
    app.show_stop(STAGE, sx)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    # ---- made ahead: an upcoming broadcast on the channel from the moment the set is saved, kept in step with it ----
    t0 = time.time()
    v = app.save_show(STAGE, {'id': sx, 'name': 'ชุด YT', 'dests': [did], 'title': 'ชื่อล่วงหน้า', 'caption': 'แคปชั่นล่วงหน้า',
                              'ahead': True, 'start': bkk(t0 + 3600)})
    ev = v['events'][did]['id']
    b = BROADCASTS[ev]
    assert (b['life'], b['title'], b['description'], b['privacy']) == ('created', 'ชื่อล่วงหน้า', 'แคปชั่นล่วงหน้า', 'private'), b
    assert b['auto']['enableAutoStart'] is False and b['start'].startswith(datetime.fromtimestamp(v['start_at'], timezone.utc).strftime('%Y-%m-%dT%H:%M'))
    assert v['events'][did]['link'] == f'https://youtu.be/{ev}' and not v['sync_error'], v
    n = G['n']
    v = app.save_show(STAGE, {'id': sx, 'name': 'ชุด YT', 'dests': [did], 'title': 'ชื่อใหม่', 'caption': 'แคปชั่นใหม่',
                              'ahead': True, 'start': bkk(t0 + 7200)})
    assert v['events'][did]['id'] == ev and G['n'] == n and (BROADCASTS[ev]['title'], BROADCASTS[ev]['description']) == ('ชื่อใหม่', 'แคปชั่นใหม่')
    assert BROADCASTS[ev]['start'].startswith(datetime.fromtimestamp(v['start_at'], timezone.utc).strftime('%Y-%m-%dT%H:%M')), 'the start time moves with it'
    # its thumbnail goes up as soon as it is given (JPEG/PNG only, 2 MB at most)
    assert 'JPEG หรือ PNG' in (refused(lambda: app.show_thumb(STAGE, sx, {'did': did, 'data': base64.b64encode(b'GIF89a...').decode()}), BadRequest) or '')
    keep_max, app.SHOW_THUMB_MAX = app.SHOW_THUMB_MAX, 10
    assert 'ใหญ่เกิน' in (refused(lambda: app.show_thumb(STAGE, sx, {'did': did, 'data': base64.b64encode(PNG).decode()}), BadRequest) or '')
    app.SHOW_THUMB_MAX = keep_max
    app.show_thumb(STAGE, sx, {'did': did, 'data': base64.b64encode(PNG).decode()})
    assert THUMBS.get(ev) == PNG and sets()[sx]['events'][did]['thumb'] and did in sets()[sx]['thumbs']
    # backstage takes it on (nothing new made); a Stop before Go Live hands it back - the upcoming entry and its link stay
    n = G['n']
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    assert rec(did)['yt_broadcast']['id'] == ev and rec(did)['yt_broadcast'].get('keep') and G['n'] == n, rec(did)
    app.show_stop(STAGE, sx)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    assert ev in BROADCASTS and BROADCASTS[ev]['life'] == 'ready' and rec(did).get('yt_broadcast') is None, BROADCASTS.get(ev)
    assert 'เก็บรายการ "กำลังจะมาถึง" ไว้' in view(did)['text'] and sets()[sx]['events'][did]['id'] == ev, view(did)
    # someone turns Auto-start (and the monitor stream) on in YouTube Studio, and DVR off: bound like that, YouTube would
    # put the entry on air the moment the picture arrives - in backstage, before Go Live. First the update does not
    # stick: refused, never bound
    BROADCASTS[ev]['auto'] = {**BROADCASTS[ev]['auto'], 'enableAutoStart': True, 'enableDvr': False,
                              'monitorStream': {'enableMonitorStream': True, 'broadcastStreamDelayMs': 0}}
    G['airs_on_bind'] = G['ignore_cd_put'] = True
    binds = sum(1 for c in CALLS if c[1] == 'liveBroadcasts/bind')
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the refused push')
    assert 'พบว่าเปิด Auto-start' in view(did)['text'] and 'ออกอากาศเองทันทีที่ภาพเข้า' in view(did)['text'] and BROADCASTS[ev]['life'] == 'ready', (view(did), BROADCASTS[ev])
    assert sum(1 for c in CALLS if c[1] == 'liveBroadcasts/bind') == binds, 'never bound while it would air by itself'
    app.show_stop(STAGE, sx)
    until(lambda: sets()[sx]['state'] not in ('backstage', 'live'), what='the set out of backstage')   # (scheduled: it has a start)
    # ... then it sticks: held again before the bind, what Studio set otherwise sent back as it was, and said
    G['ignore_cd_put'] = False
    app.show_start(STAGE, sx, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    a = BROADCASTS[ev]['auto']
    assert BROADCASTS[ev]['life'] == 'ready' and a['enableAutoStart'] is False and a['monitorStream'] == {'enableMonitorStream': False, 'broadcastStreamDelayMs': 0}, BROADCASTS[ev]
    assert a.get('enableDvr') is False and a.get('latencyPreference') == 'normal' and a.get('enableAutoStop') is False, a
    assert any('ปิดให้แล้ว' in e['text'] for e in app.rs_log(STAGE)), [e['text'] for e in app.rs_log(STAGE)][-4:]
    G['airs_on_bind'] = False
    # only the monitor stream on (Auto-start off): held again, and said for what it is (Go Live would not go through),
    # not as "it would air by itself"
    BROADCASTS['B90'] = {'life': 'ready', 'privacy': 'private', 'stream': None,
                         'auto': {'enableAutoStart': False, 'monitorStream': {'enableMonitorStream': True, 'broadcastStreamDelayMs': 0}}}
    app.yt_hold_ahead(STAGE, rec(did), 'B90', BROADCASTS['B90']['auto'])
    last = [e['text'] for e in app.rs_log(STAGE)][-1]
    assert BROADCASTS['B90']['auto']['monitorStream']['enableMonitorStream'] is False and 'monitor stream' in last and 'Auto-start ไว้' not in last, last
    BROADCASTS.pop('B90')
    # ... and this time on air: once it has ended, the set has used it (the repair forgets it, nothing is deleted).
    # YouTube takes the transition and stays in liveStarting: counted (it took it), but never said as "on air"
    G['stuck_starting'], keep_wait, app.YT_LIVE_WAIT = True, app.YT_LIVE_WAIT, 0.5
    try:
        got = app.show_golive(STAGE, sx)
    finally:
        G['stuck_starting'], app.YT_LIVE_WAIT = False, keep_wait
    note = got['results'][0]['note']
    assert got['ok'] and 'ยังไม่ขึ้นว่า live' in note and 'liveStarting' in note and 'ออกอากาศบน YouTube แล้ว' not in note, got
    assert got['results'][0]['unconfirmed'] and 'ทั้งชุด' not in got['text'] and 'รอ YouTube ยืนยัน' in got['text'], got['text']
    assert 'รอ YouTube ยืนยัน' in (app.WARNINGS.get(f'show:{sx}') or ''), 'said loud, not only in the event log'
    assert raw()['golive_unconf'] == [did] and sets()[sx]['golive_unconf'] == [did], 'the page is told it waits'
    BROADCASTS[ev]['life'] = 'live'                            # YouTube gets there: the next readiness turn sees it
    app.set_show(sx, golive_failed='x-other:YouTube ตอบ 403')     # (the same alert line also says another member's failure)
    app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert raw()['golive_unconf'] == [] and 'รอ YouTube ยืนยัน' in (app.WARNINGS.get(f'show:{sx}') or ''), 'a failure that holds is not wiped'
    app.set_show(sx, golive_failed=None, golive_unconf=[did])
    app.SHOW_READY.pop(sx, None)
    app.show_tick_backstage(raw(), time.time())
    assert raw()['golive_unconf'] == [] and not app.WARNINGS.get(f'show:{sx}'), (raw().get('golive_unconf'), app.WARNINGS.get(f'show:{sx}'))
    assert 'รอ YouTube ยืนยัน' not in raw()['text'] and 'ออกอากาศทั้งชุดแล้ว (YouTube ยืนยันแล้ว)' in raw()['text'], raw()['text']
    assert app.SHOW_READY[sx][did]['why'] == 'ออกอากาศแล้ว', app.SHOW_READY[sx]
    BROADCASTS[ev]['life'] = 'live'                            # (YouTube gets there)
    app.show_stop(STAGE, sx)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    app.show_sync(sx)
    settle()
    assert BROADCASTS[ev]['life'] == 'complete' and sets()[sx]['events'] == {}, sets()[sx]['events']
    # a set deleted with an entry made ahead that never aired: deleted from the channel, not left "upcoming" for ever
    v = app.save_show(STAGE, {'id': sx, 'name': 'ชุด YT', 'dests': [did], 'ahead': True, 'start': bkk(t0 + 10800)})
    ev2 = v['events'][did]['id']
    assert ev2 != ev and BROADCASTS[ev2]['life'] == 'created'
    app.delete_show(STAGE, sx)
    settle()
    assert ev2 not in BROADCASTS and not app.yt_load_orphans() and not app.show_thumb_path(sx, did).exists(), app.yt_load_orphans()
    puts = lambda: len([c for c in CALLS if c[0] == 'PUT'])     # noqa: E731
    # a made-ahead entry with no title anywhere keeps the title it was made with (its start, not the clock: a clock title
    # would differ at every sync - a write a minute on the real channel, the quota gone in hours)
    keep_title, keep_time = rec(did).get('title'), app.time
    app.set_dest(STAGE, did, title='')

    class Later:
        off = 0
        def __getattr__(self, k): return getattr(time, k)
        def time(self): return time.time() + self.off
    app.time = later = Later()
    try:
        sy = app.save_show(STAGE, {'name': 'ไม่มีชื่อ', 'dests': [did], 'ahead': True, 'start': bkk(time.time() + 86400)})['id']
        n0 = puts()
        for _ in range(3):
            later.off += 61
            app.show_tick()
        assert puts() == n0, 'nothing changed: nothing is written'
    finally:
        app.time = keep_time
        app.set_dest(STAGE, did, title=keep_title)
    # one deleted in Studio is noticed when the set is saved, and made again (the destination's title came back
    # above: synced first, so nothing but the save's own check can notice the entry is gone)
    app.show_sync(sy)
    n0 = puts()
    app.show_sync(sy)
    assert puts() == n0, 'in step: a sync writes nothing'
    evy = sets()[sy]['events'][did]['id']
    BROADCASTS.pop(evy)
    v = app.save_show(STAGE, {'id': sy, 'name': 'ไม่มีชื่อ', 'dests': [did], 'ahead': True, 'start': bkk(sets()[sy]['start_at'])})
    assert v['events'][did]['id'] not in (None, evy) and BROADCASTS[v['events'][did]['id']]['life'] == 'created', v['events']
    # a lost insert never matches an id a set holds (a set's members share its title and start)
    assert v['events'][did]['id'] in app.yt_recorded()
    app.delete_show(STAGE, sy)
    settle()
    # YouTube makes the entry with another privacy: deleted, no link left, and not made again at every sync
    G['force_privacy'] = 'unlisted'
    n = G['n']
    v = app.save_show(STAGE, {'name': 'ผิดความเป็นส่วนตัว', 'dests': [did], 'ahead': True, 'start': bkk(time.time() + 7200)})
    settle()
    sy = v['id']
    assert v['events'][did]['id'] is None and 'unlisted' in (v['sync_error'] or '') and f'B{n + 1}' not in BROADCASTS, v
    app.show_sync(sy)
    assert G['n'] == n + 1 and 'unlisted' in (sets()[sy]['sync_error'] or ''), 'not made again, still said'
    G['force_privacy'] = None
    app.delete_show(STAGE, sy)
    settle()
    # changed to Public after the set was saved: the clock never turns its entry PUBLIC (nobody confirmed that)
    app.YT_PUBLIC = True
    v = app.save_show(STAGE, {'name': 'จะเป็น public', 'dests': [did], 'ahead': True, 'start': bkk(time.time() + 7200)})
    sy, evp = v['id'], v['events'][did]['id']
    app.save_restream_dest(STAGE, {'id': did, 'kind': 'ytapi', 'name': rec(did)['name'], 'privacy': 'public'})
    app.show_sync(sy)
    assert BROADCASTS[evp]['privacy'] == 'private' and 'หลังบันทึกชุด' in (sets()[sy]['sync_error'] or ''), sets()[sy]
    app.save_show(STAGE, {'id': sy, 'name': 'จะเป็น public', 'dests': [did], 'ahead': True, 'start': bkk(sets()[sy]['start_at'])})
    assert BROADCASTS[evp]['privacy'] == 'public' and not sets()[sy]['sync_error'], 'saved again (the page asked first): public'
    app.save_restream_dest(STAGE, {'id': did, 'kind': 'ytapi', 'name': rec(did)['name'], 'privacy': 'private'})
    app.YT_PUBLIC = False
    app.delete_show(STAGE, sy)
    settle()
    # a set whose YouTube member never went on air (only its key member "went") has not used its entry: kept for the
    # next try, not deleted from the channel
    kd = app.save_restream_dest(STAGE, {'name': 'Key', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'plain-key'})['id']
    (tmp / 'plan.json').write_text(json.dumps({'yt-key-S1': ['hang'], 'plain-key': ['hang']}))
    v = app.save_show(STAGE, {'name': 'ชุดผสม', 'dests': [did, kd], 'ahead': True, 'start': bkk(time.time() + 3600)})
    sy, evk = v['id'], v['events'][did]['id']
    app.show_start(STAGE, sy, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming' and view(kd)['status'] == 'streaming', what='both in backstage')
    G['active'] = False
    real_ready = app.yt_ready
    app.yt_ready = lambda d: (True, 'ok')       # (past the check, YouTube then refuses the transition)
    try:
        got = app.show_golive(STAGE, sy)
    finally:
        app.yt_ready = real_ready
        G['active'] = True
    assert not got['ok'] and sets()[sy]['went'] == [kd], got
    app.show_stop(STAGE, sy)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN and (STAGE, kd) not in app.RESTREAM_RUN, what='the stop')
    app.show_sync(sy)
    settle()
    assert evk in BROADCASTS and BROADCASTS[evk]['life'] == 'ready' and sets()[sy]['events'][did]['id'] == evk, 'kept for the next try'
    app.delete_show(STAGE, sy)
    settle()
    app.delete_restream_dest(STAGE, kd)
    # backstage never takes on an old broadcast that aired (its end failed): ended, and a held one of its own is made
    plan('yt-key-S1', 'hang')
    BROADCASTS['B60'] = {'life': 'live', 'privacy': 'private', 'stream': 'S1', 'auto': {'enableAutoStart': True}}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B60', 'at': time.time()})
    sy = app.save_show(STAGE, {'name': 'ต่อจากรายการก่อน', 'dests': [did]})['id']
    app.show_start(STAGE, sy, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    assert BROADCASTS['B60']['life'] == 'complete' and rec(did)['yt_broadcast']['id'] != 'B60', ('not on air before Go Live', rec(did))
    assert BROADCASTS[rec(did)['yt_broadcast']['id']]['auto']['enableAutoStart'] is False
    app.show_stop(STAGE, sy)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    # a member made at backstage (not ahead) gets its thumbnail on the broadcast made for it, once it exists
    app.show_thumb(STAGE, sy, {'did': did, 'data': base64.b64encode(PNG).decode()})
    app.show_start(STAGE, sy, ['ytapi', 'fbapi'])
    until(lambda: view(did)['status'] == 'streaming', what='the backstage push')
    bt = rec(did)['yt_broadcast']['id']
    until(lambda: THUMBS.get(bt) == PNG, what='the thumbnail on the broadcast made at backstage')
    # ... and one set while the set is in backstage goes on that broadcast at once
    app.show_thumb(STAGE, sy, {'did': did, 'data': base64.b64encode(PNG + b'2').decode()})
    until(lambda: THUMBS.get(bt) == PNG + b'2', what='the thumbnail set in backstage, on the broadcast')
    # ... and one YouTube does not take is kept, but never answered as done: said to whoever sent it, and on the set until one is taken
    G['fail_thumb'] = True
    got = app.show_thumb(STAGE, sy, {'did': did, 'data': base64.b64encode(PNG + b'3').decode()})
    assert 'ยังไม่ขึ้น YouTube' in got['note'] and '403' in got['note'] and THUMBS.get(bt) == PNG + b'2', got
    assert '403' in sets()[sy]['thumb_errors'][0], sets()[sy]
    G['fail_thumb'], sig = False, sets()[sy]['thumb_sigs'][did]
    got = app.show_thumb(STAGE, sy, {'did': did, 'data': base64.b64encode(PNG + b'four').decode()})
    assert got == {'ok': True, 'note': None} and sets()[sy]['thumb_errors'] == [] and THUMBS.get(bt) == PNG + b'four', got
    assert sets()[sy]['thumbs'] == [did] and sets()[sy]['thumb_sigs'][did] != sig, 'another picture, another sig: a page asks for it again'
    app.show_stop(STAGE, sy)
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    app.delete_show(STAGE, sy)

    # ---- a leftover whose end failed: reused if it is what was asked (and the "end it" bar goes), ended if not ----
    BROADCASTS['B50'] = {'life': 'live', 'privacy': 'unlisted', 'stream': 'S1'}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B50', 'at': time.time()})
    app.set_warning('ytend:B50', 'จบไลฟ์ไม่ได้ · กดจบเองใน YouTube Studio')
    made = G['n']
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])           # the destination is private now
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    assert BROADCASTS['B50']['life'] == 'complete' and G['n'] == made + 1, 'the unlisted leftover is ended, a private one made'
    assert BROADCASTS[rec(did)['yt_broadcast']['id']]['privacy'] == 'private'
    assert 'ytend:B50' not in app.WARNINGS
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    BROADCASTS['B51'] = {'life': 'live', 'privacy': 'private', 'stream': 'S1'}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B51', 'at': time.time()})
    app.set_warning('ytend:B51', 'จบไลฟ์ไม่ได้ · กดจบเองใน YouTube Studio')
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push')
    assert rec(did)['yt_broadcast']['id'] == 'B51' and G['n'] == made + 1 and 'ytend:B51' not in app.WARNINGS, \
        'carrying the show now: the bar must not tell anyone to end it'

    # ---- an end that cannot read YouTube's answer (cut connection): the row still ends, the record stays ----
    G['cut_get'] = 1
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop despite a cut answer')
    v = view(did)
    assert v['status'] == 'stopped' and rec(did)['yt_broadcast']['id'] == 'B51' and 'ytend:B51' in app.WARNINGS, (v, app.WARNINGS)
    app.repair_ytapi()
    assert BROADCASTS['B51']['life'] == 'complete' and rec(did).get('yt_broadcast') is None and 'ytend:B51' not in app.WARNINGS

    # ---- the insert's answer is lost but the broadcast was made: found by its title and start time, not made twice ----
    app.YT_TIMEOUT = 0.4
    G['slow_insert'] = 1
    made = G['n']
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push after a lost answer')
    assert G['n'] == made + 1 and rec(did)['yt_broadcast']['id'] == f'B{made + 1}', (G['n'] - made, rec(did))
    assert BROADCASTS[f'B{made + 1}']['stream'] == 'S1' and not any(k.startswith('ytlost') for k in app.WARNINGS)
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    assert f'B{made + 1}' not in BROADCASTS, 'never aired: deleted'
    # ...and lost where nothing was made: none to take on, made once on the retry, nothing to warn about
    G['lose_insert'] = True
    made = G['n']
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push after a lost request')
    assert G['n'] == made + 1 and not any(k.startswith('ytlost') for k in app.WARNINGS), app.WARNINGS
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    lost = rec(did)['yt_pending']
    assert len(lost) == 1, ('the lost one is written down to be looked for', lost)
    app.YT_PENDING_WAIT = 0
    G['api_401'] = True          # the look-up itself fails: said
    app.repair_ytapi()
    assert any(k.startswith('ytpending:') for k in app.WARNINGS) and len(rec(did)['yt_pending']) == 1, app.WARNINGS
    G['api_401'] = False
    app.repair_ytapi()
    assert len(rec(did)['yt_pending']) == 1, 'not there yet: kept, looked for again'
    assert not any(k.startswith('ytpending:') for k in app.WARNINGS), 'the look-up works again: nothing to say'
    app.YT_PENDING_GIVEUP = 0
    app.repair_ytapi()
    assert not rec(did)['yt_pending'], 'still not there long after: it was never made'
    app.YT_PENDING_GIVEUP = 1800
    # ...and still being made when the app looked: the retry makes another; the late one is found and deleted
    G['late_insert'] = True
    made = G['n']
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push after a late insert')
    until(lambda: G['n'] == made + 2, what='the late insert to land')
    late = f'B{made + 1}' if rec(did)['yt_broadcast']['id'] == f'B{made + 2}' else f'B{made + 2}'
    assert late in BROADCASTS and BROADCASTS[late]['stream'] is None
    app.repair_ytapi()       # (while the push runs: a push is done with its lost insert by then)
    assert late not in BROADCASTS and not rec(did)['yt_pending'] and view(did)['status'] == 'streaming', \
        'the late one is deleted; the one on air is not touched'
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    app.YT_PENDING_WAIT = 120
    app.YT_TIMEOUT = 20
    # a request that never left (refused connection) is not "maybe made"
    base, app.YT_BASE = app.YT_BASE, 'http://127.0.0.1:9'
    try:
        app.yt_call('GET', 'channels', {'part': 'id', 'mine': 'true'})
    except app.YTError as e:
        assert not isinstance(e, app.YTNoAnswer), e
    app.YT_BASE = base
    # a 504 on the insert is not a "no" either: the one that was made is found and used, not made twice
    G['made_504'] = True
    made = G['n']
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push after a 504')
    assert G['n'] == made + 1 and rec(did)['yt_broadcast']['id'] == f'B{made + 1}' and not rec(did)['yt_pending'], rec(did)
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')
    # while a push is still deciding a lost insert, the repair keeps its hands off it
    G['n'] += 1
    BROADCASTS['B60'] = {'life': 'ready', 'privacy': 'private', 'stream': 'S1', 'title': 'กำลังรับ', 'start': '2026-12-03T11:00:00.000Z'}
    app.set_dest(STAGE, did, yt_pending=[{'title': 'กำลังรับ', 'start': '2026-12-03T11:00:00Z', 'at': time.time() - 999}])
    app.YT_PENDING_WAIT = 0
    app.YT_INFLIGHT.add('2026-12-03T11:00:00Z')
    app.repair_ytapi()
    assert 'B60' in BROADCASTS and rec(did)['yt_pending'], 'in flight: not looked for, not deleted'
    app.YT_INFLIGHT.discard('2026-12-03T11:00:00Z')
    app.repair_ytapi()
    assert 'B60' not in BROADCASTS and not rec(did)['yt_pending'], 'given up by its push: the repair takes it back'
    app.YT_PENDING_WAIT = 120
    # preparing the broadcast may take longer than the first-picture limit: that clock starts with ffmpeg
    slow, real_dest = [], app.yt_dest
    app.yt_dest = lambda *a: (slow.append(1), time.sleep(app.RESTREAM_CONNECT + 0.4), real_dest(*a))[2]
    plan('yt-key-S1', 'hang')
    app.start_restream(STAGE, [did])
    until(lambda: view(did)['status'] == 'streaming', what='the push after a slow preparation')
    assert slow and len(pushes('yt-key-S1')) == 1 and view(did)['retries'] == 0, (len(pushes('yt-key-S1')), view(did))
    app.yt_dest = real_dest
    app.stop_restream(STAGE, [did])
    until(lambda: (STAGE, did) not in app.RESTREAM_RUN, what='the stop')

    # ---- a destination belongs to its channel: with a token for another one, nothing is done for it ----
    def new_token_file():        # what connecting again does: a new token.json (its mtime is how the app notices)
        f = app.YTAPI / 'token.json'
        f.write_text(f.read_text())
        os.utime(f, (time.time() + 5, time.time() + 5))
    BROADCASTS['B77'] = {'life': 'live', 'privacy': 'private', 'stream': 'S1'}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B77', 'at': time.time()})
    G['channel'] = 'UCsomeoneelse'
    new_token_file()
    app.repair_ytapi()
    assert rec(did)['yt_broadcast']['id'] == 'B77' and 'ytend:B77' in app.WARNINGS and BROADCASTS['B77']['life'] == 'live'
    assert 'ไม่ใช่ช่องที่เชื่อมอยู่ตอนนี้' in view(did)['server'], view(did)['server']
    assert 'ผูกกับช่อง' in app.start_restream(STAGE, [did])[0].get('error', '') or \
        (until(lambda: view(did)['status'] == 'failed', what='the refusal') and 'ผูกกับช่อง' in view(did)['text'])
    G['channel'] = 'UCk1v3FzlMu3r34LYgoHpH2w'
    new_token_file()
    app.repair_ytapi()
    assert BROADCASTS['B77']['life'] == 'complete' and rec(did).get('yt_broadcast') is None and 'ytend:B77' not in app.WARNINGS
    # the same after the grant was revoked first (a 401, then no token at all): the reconnect to another channel is noticed
    BROADCASTS['B78'] = {'life': 'live', 'privacy': 'private', 'stream': 'S1'}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B78', 'at': time.time()})
    G['api_401'], G['token_ok'] = True, False
    app.repair_ytapi()
    assert rec(did)['yt_broadcast']['id'] == 'B78' and 'ytend:B78' in app.WARNINGS
    G['api_401'], G['token_ok'], G['channel'] = False, True, 'UCsomeoneelse'
    new_token_file()
    app.repair_ytapi()
    assert rec(did)['yt_broadcast']['id'] == 'B78' and BROADCASTS['B78']['life'] == 'live', 'not read as "over" by another channel'
    assert app.yt_state()['channel'] == 'อีกช่อง' and 'ไม่ใช่ช่องที่เชื่อมอยู่ตอนนี้' in view(did)['server']
    G['channel'] = 'UCk1v3FzlMu3r34LYgoHpH2w'
    new_token_file()
    app.repair_ytapi()
    assert BROADCASTS['B78']['life'] == 'complete' and rec(did).get('yt_broadcast') is None

    # ---- an unreadable token file: a refusal that says so, and a yellow bar - not a dead thread ----
    good = (app.YTAPI / 'token.json').read_text()
    (app.YTAPI / 'token.json').write_text('{"foo": 1}')
    app.YT_ACCESS.clear()
    assert 'อ่านไฟล์ใน youtube-api ไม่ได้' in refused(app.yt_token, app.YTRefused)
    app.yt_check()
    assert 'ytapi' in app.WARNINGS and app.yt_state()['error']
    (app.YTAPI / 'token.json').write_text(good)
    app.yt_check()
    assert 'ytapi' not in app.WARNINGS

    # ---- a missed end is found and ended - only that broadcast; one that fails stays yellow until it works ----
    BROADCASTS['B99'] = {'life': 'live', 'privacy': 'private', 'stream': 'S1'}
    app.set_dest(STAGE, did, armed=False, yt_broadcast={'id': 'B99', 'at': time.time()})
    G['fail_transition'] = True
    app.repair_ytapi()
    assert BROADCASTS['B99']['life'] == 'live' and rec(did)['yt_broadcast']['id'] == 'B99', 'kept to try again'
    assert 'กดจบเองใน YouTube Studio' in (app.WARNINGS.get('ytend:B99') or ''), app.WARNINGS
    app.YT_ENDING.add((STAGE, did))
    assert 'กำลังจบไลฟ์ครั้งก่อน' in app.start_restream(STAGE, [did])[0]['error'], 'no start while its old broadcast is being ended'
    app.YT_ENDING.discard((STAGE, did))
    G['fail_transition'] = False
    app.repair_ytapi()
    assert BROADCASTS['B99']['life'] == 'complete' and rec(did).get('yt_broadcast') is None
    assert 'ytend:B99' not in app.WARNINGS, 'the yellow bar goes once it worked'
    # ... and one that is over already when the pass gets to it (ended in YouTube Studio, as the yellow bar asks): only
    # forgotten, and SAID - once
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B99', 'at': time.time()})
    app.repair_ytapi()
    assert rec(did).get('yt_broadcast') is None and BROADCASTS['B99']['life'] == 'complete' and 'ytend:B99' not in app.WARNINGS, 'over: only forgotten'
    said = (app.RESTREAM / f'{STAGE}.log').read_text()
    app.repair_ytapi()
    assert '(สถานะ complete) จึงไม่ได้จบหรือลบอะไรเพิ่ม https://youtu.be/B99' in said and (app.RESTREAM / f'{STAGE}.log').read_text() == said, 'said, once'
    # a look from a stale copy (the record holds this id no more: deleted, or started again, meanwhile) says nothing again
    assert app.yt_end(STAGE, {**rec(did), 'yt_broadcast': {'id': 'B99'}}) is None and (app.RESTREAM / f'{STAGE}.log').read_text() == said, 'only the call that cleared it says it'
    # a channel check that failed (no network at start) is tried again, and clears
    G['fail_channels'] = True
    app.yt_check()
    assert 'ytapi' in app.WARNINGS and app.yt_state()['error']
    G['fail_channels'] = False
    app.repair_ytapi()
    assert 'ytapi' not in app.WARNINGS and app.yt_state()['error'] is None

    # ---- the channel's own broadcast and stream are never touched ----
    touched = mutating()
    assert not any(c[2] in ('OTHER', 'THEIRS') for c in touched), touched
    assert BROADCASTS['OTHER']['life'] == 'live'

    # ---- the title of a relay: the relayed live's own ----
    with app.RESTREAM_LOCK:
        app.RELAY_RUN['x'] = {'video': {'title': 'การประชุมสภา <สด>'}}
    assert app.yt_title('relay1', {'title': ''}) == 'การประชุมสภา สด'
    with app.RESTREAM_LOCK:
        app.RELAY_RUN.pop('x')
    assert app.yt_title('main', {'title': ''}).startswith('live-clip main')

    # ---- public only when the server allows it ----
    app.YT_PUBLIC = True
    assert app.save_restream_dest(STAGE, {'id': did, 'kind': 'ytapi', 'name': 'YT', 'privacy': 'public'})['privacy'] == 'public'
    app.YT_PUBLIC = False
    assert 'แต่เซิร์ฟเวอร์ยอมให้' in refused(lambda: app.yt_broadcast(STAGE, rec(did)), app.YTError), \
        'a destination saved as public cannot make a public broadcast once the server stops allowing it'
    # ---- deleting never forgets what is left on the channel: an unended broadcast, a lost insert, its stream ----
    app.save_restream_dest(STAGE, {'id': did, 'kind': 'ytapi', 'name': 'YT', 'privacy': 'private'})
    assert 'S1' in STREAMS
    BROADCASTS['B88'] = {'life': 'live', 'privacy': 'private', 'stream': 'S1'}
    G['n'] += 1
    BROADCASTS['B89'] = {'life': 'created', 'privacy': 'private', 'stream': None, 'title': 'หาย', 'start': '2026-12-03T10:00:00.000Z'}
    app.set_dest(STAGE, did, yt_broadcast={'id': 'B88', 'at': time.time()},
                 yt_pending=[{'title': 'หาย', 'start': '2026-12-03T10:00:00Z', 'at': time.time() - 999}])
    G['fail_transition'] = True
    app.YT_PENDING_WAIT = 0
    app.delete_restream_dest(STAGE, did)       # never refused: the leftovers move to the orphan list
    assert not [d for d in app.load_dests(STAGE) if d['id'] == did] and app.yt_load_orphans()[0]['yt_broadcast']['id'] == 'B88'
    settle()
    assert 'B89' not in BROADCASTS, 'the lost insert is found and deleted'
    assert BROADCASTS['B88']['life'] == 'live' and app.yt_load_orphans(), 'its end failed: kept, and said'
    assert 'orphans.json' in app.WARNINGS.get('ytend:B88', ''), app.WARNINGS.get('ytend:B88')
    G['fail_transition'] = False
    app.repair_ytapi()
    assert BROADCASTS['B88']['life'] == 'complete' and 'S1' not in STREAMS and app.yt_load_orphans() == [], app.yt_load_orphans()
    app.YT_PENDING_WAIT = 120
    # what a deleted destination left on a channel that is not the connected one: said once, with the real way out
    d2 = app.save_restream_dest(STAGE, {'kind': 'ytapi', 'name': 'YT2'})['id']
    STREAMS['S9'] = {'title': 'x'}
    app.set_dest(STAGE, d2, yt_stream='S9')
    G['channel'] = 'UCsomeoneelse'
    new_token_file()
    app.delete_restream_dest(STAGE, d2)
    settle()
    app.repair_ytapi()
    w = app.WARNINGS.get(f'ytorphan:{d2}', '')
    assert 'S9' in STREAMS and app.yt_load_orphans() and 'orphans.json' in w and 'THE STANDARD' in w, (w, app.WARNINGS)
    assert not any(k.startswith('ytstream') for k in app.WARNINGS), 'no promise of retries that cannot work'
    # the way out the bar names: cleaned up in that channel's Studio, the entry removed by hand - the bar goes
    kept = app.yt_load_orphans()
    app.yt_save_orphans([])
    app.repair_ytapi()
    assert f'ytorphan:{d2}' not in app.WARNINGS, app.WARNINGS
    app.yt_save_orphans(kept)
    app.repair_ytapi()
    assert f'ytorphan:{d2}' in app.WARNINGS
    G['channel'] = 'UCk1v3FzlMu3r34LYgoHpH2w'
    new_token_file()
    app.repair_ytapi()
    assert 'S9' not in STREAMS and app.yt_load_orphans() == [] and f'ytorphan:{d2}' not in app.WARNINGS
    # a delete whose write failed half way leaves an orphan entry AND the destination: the destination keeps its things
    d3 = app.save_restream_dest(STAGE, {'kind': 'ytapi', 'name': 'YT3'})['id']
    STREAMS['S10'] = {'title': 'x'}
    app.set_dest(STAGE, d3, yt_stream='S10')
    app.yt_save_orphans([{'id': d3, 'stage': STAGE, 'name': 'YT3', 'orphan': True, 'channel': 'UCk1v3FzlMu3r34LYgoHpH2w', 'yt_stream': 'S10'}])
    app.repair_ytapi()
    assert 'S10' in STREAMS and app.yt_load_orphans() == [] and rec(d3)['yt_stream'] == 'S10'
    app.delete_restream_dest(STAGE, d3)
    settle()
    assert 'S10' not in STREAMS and app.yt_load_orphans() == [], 'its stream is deleted with it'
    # what a deleted destination left is over already (ended in Studio, as the bar asked), or gone: SAID once, nothing touched
    BROADCASTS['BOVER'] = {'life': 'complete', 'privacy': 'private', 'stream': None}
    ch = 'UCk1v3FzlMu3r34LYgoHpH2w'
    app.yt_save_orphans([{'id': 'x' * 32, 'stage': STAGE, 'name': 'YTX', 'orphan': True, 'channel': ch, 'yt_broadcast': {'id': 'BOVER'}},
                         {'id': 'y' * 32, 'stage': STAGE, 'name': 'YTY', 'orphan': True, 'channel': ch, 'yt_broadcast': {'id': 'BGONE'}}])
    app.repair_ytapi()
    said = (app.RESTREAM / f'{STAGE}.log').read_text()
    app.repair_ytapi()
    assert BROADCASTS['BOVER']['life'] == 'complete' and app.yt_load_orphans() == [] and (app.RESTREAM / f'{STAGE}.log').read_text() == said
    assert said.count('(สถานะ complete) จึงไม่ได้จบหรือลบอะไรเพิ่ม https://youtu.be/BOVER') == 1 and said.count('(BGONE) ไม่อยู่ในช่องแล้วตอนที่ระบบไปจบ') == 1, 'said, once'
    assert not any(c[2] in ('OTHER', 'THEIRS') for c in mutating())
    print('test_youtube_api: all checks passed')


if __name__ == '__main__':
    main()
