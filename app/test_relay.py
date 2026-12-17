"""Self-check for relay (pull a YouTube live into a stage, by hand or on a schedule). Runs a fake
yt-dlp, a fake ffmpeg, a fake MediaMTX and a fake webhook: no network, no YouTube.
Run: python test_relay.py"""
import base64, http.client, json, os, sys, tempfile, threading, time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ['DATA_DIR'] = str(tmp / 'data')
os.environ['MEDIAMTX_API_PASS'] = 'mtx-secret-pass'
os.environ['FAKE_DIR'] = str(tmp)
import app  # noqa: E402  (reads DATA_DIR at import)
from app import BadRequest, ClipError, Forbidden  # noqa: E402

# Fake yt-dlp: what it answers is looked up by the kind of question and how often it was asked.
(tmp / 'fake_ytdlp.py').write_text(r'''
import json, os, sys, time
d = os.environ['FAKE_DIR']
a = sys.argv[1:]
kind = ('version' if '--version' in a else 'find' if '--flat-playlist' in a else 'live' if a[-1].endswith('/live')
        else 'state' if '--ignore-no-formats-error' in a else 'resolve')
if kind == 'version':
    print('2026.11.23'); sys.exit(0)
if not any(x.startswith('youtube:') and 'lang=th' in x for x in a):
    sys.stderr.write('ERROR: asked without lang=th: the titles would come back translated\n'); sys.exit(9)
plan = json.load(open(d + '/yt.json')).get(kind) or [{'rc': 1, 'err': 'ERROR: no plan for ' + kind}]
cnt = d + '/ytcount-' + kind
n = int(open(cnt).read()) if os.path.exists(cnt) else 0
open(cnt, 'w').write(str(n + 1))
who = next((x.partition('player_client=')[2] for x in a if 'player_client=' in x), '-')
with open(d + '/ytcalls', 'a') as f:
    f.write(kind + ' ' + who + ' ' + a[-1] + '\n')
step = plan[min(n, len(plan) - 1)]
time.sleep(step.get('sleep', 0))
sys.stdout.write(step.get('out', ''))
sys.stderr.write(step.get('err', ''))
sys.exit(step.get('rc', 0))
''')
# Fake ffmpeg for the pull. While "a picture arrives" it leaves its pid in relay-on, which the fake
# MediaMTX reads: the stage delivers exactly as long as that process lives.
(tmp / 'fake_pull.py').write_text(r'''
import json, os, sys, time
d = os.environ['FAKE_DIR']
plan = json.load(open(d + '/pull.json'))
cnt = d + '/pullcount'
n = int(open(cnt).read()) if os.path.exists(cnt) else 0
open(cnt, 'w').write(str(n + 1))
with open(d + '/pullcalls', 'a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
step, out = plan[min(n, len(plan) - 1)], sys.argv[-1]
def block(t, grow=True):
    print('speed=   1x', file=sys.stderr)
    print(f'total_size={int((t if grow else 0.1) * 700000)}', file=sys.stderr)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
def on_air(seconds, then=None):
    open(d + '/relay-on', 'w').write(str(os.getpid()))
    t0 = time.time()
    while seconds is None or time.time() - t0 < seconds:
        block(max(0.05, time.time() - t0))
        time.sleep(0.05)
    return time.time() - t0
if step == 'refuse':                    # MediaMTX does not take the publish
    print(f'[out#0/mpegts @ 0x1] Error opening output {out}: Input/output error', file=sys.stderr)
    print(f'Error opening output file {out}.', file=sys.stderr)
    print('Error opening output files: Input/output error', file=sys.stderr)
    sys.exit(1)
if step.startswith('cut'):              # MediaMTX takes the publish, then closes the connection on us
    on_air(float(step[3:]))
    print('[vost#0:0/copy @ 0x7] Error submitting a packet to the muxer: I/O error', file=sys.stderr)
    print('[out#0/mpegts @ 0x1] Task finished with error code: -5 (I/O error)', file=sys.stderr)
    print('[out#0/mpegts @ 0x1] Error writing trailer: I/O error', file=sys.stderr); sys.exit(251)
if step == 'silent':                    # never gets a first picture, never says so
    while True:
        time.sleep(0.05)
if step.startswith('air'):              # a picture, then the input ends: ffmpeg finishes with 0
    on_air(float(step[3:])); sys.exit(0)
if step.startswith('gone'):             # a picture, then YouTube refuses the next request
    on_air(float(step[4:]))
    print('[https @ 0x3] HTTP error 403 Forbidden', file=sys.stderr); sys.exit(1)
if step.startswith('freeze'):           # a picture, then nothing moves but the process stays and reports
    t = on_air(float(step[6:]))
    while True:
        block(t, grow=False); time.sleep(0.05)
if step.startswith('discont'):          # the two inputs stop being one programme
    on_air(float(step[7:]))
    print('[in#1/hls @ 0x4] timestamp discontinuity (stream id=0): -10000000, new offset= 10000000', file=sys.stderr, flush=True)
    on_air(None)
if step.startswith('onemiss') or step.startswith('allmiss'):   # routine lines, then one segment (or twenty) that cannot be fetched
    on_air(float(step[7:]))
    for i in range(25):
        print('[hls @ 0x6] keepalive request failed for https://rr1.googlevideo.com/x/seg.ts when opening url', file=sys.stderr)
    for i in range(1 if step.startswith('onemiss') else 20):
        print(f'[hls @ 0x6] Failed to open segment {i} of playlist 0', file=sys.stderr, flush=True)
    on_air(None)
if step.startswith('noisy'):            # routine lines by the dozen, then the one that matters
    on_air(float(step[5:]))
    for i in range(30):
        print(f'[aist#1:0/aac @ 0x5] Resumed reading at pts {i}.1 with rate 1.050 after a lag of 0.7s', file=sys.stderr)
        print('[hls @ 0x6] keepalive request failed for https://rr1.googlevideo.com/x/seg.ts when opening url', file=sys.stderr)
    print('[hls @ 0x6] Failed to reload playlist 0', file=sys.stderr, flush=True)
    on_air(None)
on_air(None)                            # 'hang': a picture until told to stop
''')
# Fake ffmpeg for the Restream pushes that auto-out starts: sends for ever, except to the key "k-bad".
(tmp / 'fake_push.py').write_text(r'''
import sys, time
key, url = sys.argv[sys.argv.index('-rtmp_playpath') + 1], sys.argv[-1]
if key == 'k-bad':
    print(f'[out#0/flv @ 0x2] Error opening output {url}/{key} I/O error', file=sys.stderr); sys.exit(1)
t0 = time.time()
while True:
    t = max(0.05, time.time() - t0)
    print(f'total_size={int(t * 700000)}', file=sys.stderr)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    time.sleep(0.05)
''')
app.RELAY_YTDLP = [sys.executable, str(tmp / 'fake_ytdlp.py')]
app.RELAY_FFMPEG = [sys.executable, str(tmp / 'fake_pull.py')]
app.REPLAY_FFMPEG = [sys.executable, str(tmp / 'fake_push.py')]
app.REPLAY_STEADY = 0.3
app.RESTREAM_TICK = app.RELAY_TICK = 0.05
app.RESTREAM_SAMPLE_GAP, app.RESTREAM_MIN_GAP, app.RESTREAM_FRESH = 0.05, 0.01, 0.3
app.RESTREAM_STALL, app.RESTREAM_CONNECT, app.RESTREAM_GIVEUP = 0.6, 0.8, 1.5
app.RESTREAM_LAG_WINDOW, app.RESTREAM_LAG_MAX, app.RESTREAM_WARN_AFTER = 5, 4, 0.5
app.RESTREAM_BACKOFF = app.RELAY_BACKOFF = (0.05, 0.05)
app.RECONNECT_MIN = 0.05                  # the reconnect window: 3 s here, so relay_gap() is 1.5 s
app.RELAY_TOOL_TIMEOUT, app.RELAY_FIND_EVERY = 1.0, 0.05
app.RELAY_STALL, app.RELAY_CONNECT = 0.5, 0.6
app.RELAY_HOUR, app.RELAY_MINUTE = 2, 0.2    # max_hours 0.5 = 1 s; wait_minutes 5 = 1 s
app.NOTIFY_WAIT, app.NOTIFY_AGAIN = 0.01, 600
app.host_addrs = lambda host: {'142.250.66.108'}
app.relay_weigh = lambda urls: 40.0 * len(urls) if any('/playlist_type/DVR' in u for u in urls) else 0.2   # no network here
for d in (app.DVR, app.CLIPS, app.SETTINGS, app.REPLAYS, app.RESTREAM, app.RELAY, app.YOUTUBE):
    d.mkdir(parents=True, exist_ok=True)
STAGE, NOW = app.RELAY_STAGE, time.time()
BYTES = {}


def pulling():
    try:
        os.kill(int((tmp / 'relay-on').read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def fake_paths():
    if not pulling():
        return {}
    BYTES[STAGE] = BYTES.get(STAGE, 0) + 1000
    return {STAGE: {'ready': True, 'bytesReceived': BYTES[STAGE], 'tracks': ['H264', 'MPEG-4 Audio']}}


app.mediamtx_paths = fake_paths
threading.Thread(target=app.restream_watch_loop, daemon=True).start()


def watch():
    while True:
        app.relay_watch_once()
        time.sleep(0.05)


threading.Thread(target=watch, daemon=True).start()

# Fake webhook: takes every message, or refuses them all.
HOOK, HOOK_OK, HOOK_SEEN, HOOK_PATHS = [], [True], [], []


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        HOOK_SEEN.append((self.headers['User-Agent'], body.get('allowed_mentions')))
        HOOK_PATHS.append(self.path)
        if HOOK_OK[0] is True:
            HOOK.append(body['content'])
        # Discord with ?wait=true answers 200 and the stored message; 'lark' = a webhook that answers 200
        # with a refusal in the body, which must not count as delivered
        out = {True: b'{"id": "1312"}', 'lark': b'{"code": 19024, "msg": "Key Words Not Found"}'}.get(HOOK_OK[0], b'')
        self.send_response(404 if HOOK_OK[0] is False else 200)
        self.send_header('Content-Length', str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


hook = ThreadingHTTPServer(('127.0.0.1', 0), Hook)
threading.Thread(target=hook.serve_forever, daemon=True).start()
HOOK_URL = f'http://127.0.0.1:{hook.server_port}/hook'
RELAY_DOORS = ['android', 'mweb,web_embedded', None]
TP = 'https://www.youtube.com/@TPchannel10'
V1, V2, V3 = 'aaaaaaaaaa1', 'bbbbbbbbbb2', 'ccccccccc_3'
SITTING = '[Live] การประชุมสภาผู้แทนราษฎร | 26 พฤศจิกายน 2569'


def until(cond, timeout=6, what=''):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.03)
    raise AssertionError(f'timed out waiting for: {what}')


def rows(*items):
    return ''.join(f'{vid}\t{status}\t{title}\n' for vid, status, title in items)


def resolved(vid=V1, title=SITTING, two=True, height=1080, live=True, vcodec='avc1.640028', protocol='m3u8_native',
             host='manifest.googlevideo.com', expire=None, kind='LIVE', sound='mp4a.40.2'):
    expire = int(expire or time.time() + 6 * 3600)
    u = f'https://{host}/api/manifest/hls_playlist/expire/{expire}/id/{vid}/playlist_type/{kind}/itag/'
    video = {'format_id': '270', 'url': u + '270/index.m3u8', 'vcodec': vcodec, 'acodec': 'none', 'height': height,
             'fps': 30.0, 'tbr': 5420.7, 'protocol': protocol}
    audio = {'format_id': '234', 'url': u + '234/index.m3u8', 'vcodec': 'none', 'acodec': None, 'protocol': protocol}
    info = {'id': vid, 'title': title, 'channel': 'TPchannel', 'is_live': live, 'live_status': 'is_live' if live else 'was_live'}
    info.update({'requested_formats': [video, audio]} if two else {**video, 'acodec': sound})
    return {'rc': 0, 'out': json.dumps(info)}


LIVE_NOW = {'rc': 0, 'out': rows((V1, 'is_live', SITTING), (V3, 'was_live', '[Live] การประชุมวุฒิสภา | 1 ธ.ค. 69'))}
BOT = {'rc': 1, 'err': "WARNING: x\nERROR: [youtube] aaaaaaaaaa1: Sign in to confirm you're not a bot. See https://github.com/yt-dlp/yt-dlp/wiki\n"}
# what yt-dlp says for <channel>/live while the channel is not live; and the list as it really comes when
# asked in Thai with nothing on air: rows, none of them with a status
NOT_LIVE = {'rc': 1, 'err': 'ERROR: [youtube:tab] @TPchannel10: The channel is not currently live\n'}
QUIET = {'rc': 0, 'out': rows((V3, 'NA', '[Live] การประชุมวุฒิสภา | 1 ธ.ค. 69'), (V2, 'NA', '[LIVE] 13.00 น. #สายด่วนรัฐสภา'))}


def plan(find=None, resolve=None, state=None, pull=('hang',), live=None):
    for f in list(tmp.glob('ytcount-*')) + [tmp / 'ytcalls', tmp / 'pullcount', tmp / 'pullcalls', tmp / 'relay-on']:
        f.unlink(missing_ok=True)
    (tmp / 'yt.json').write_text(json.dumps({'find': find or [LIVE_NOW], 'resolve': resolve or [resolved()], 'state': state or [],
                                             'live': live or [NOT_LIVE]}))
    (tmp / 'pull.json').write_text(json.dumps(list(pull)))


def asked(kind):
    f = tmp / 'ytcalls'
    return sum(1 for x in f.read_text().splitlines() if x.startswith(kind)) if f.exists() else 0


def pulls():
    f = tmp / 'pullcalls'
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def view(sid):
    return next(s for s in app.relay_state(time.time())['sources'] if s['id'] == sid)


def dest(did):
    return next(d for d in app.restream_state([STAGE])['stages'][STAGE]['dests'] if d['id'] == did)


def refused(fn, kind):
    try:
        fn()
    except kind as e:
        return str(e) or True
    return False


def source(**kw):
    body = {'name': 'ประชุมสภา', 'url': TP, 'keywords': ['ประชุมสภา'], **kw}
    return app.save_relay_source(body)['id']


def end(sid):
    """Stop a run and wait until nothing of it is left."""
    if sid in app.RELAY_RUN:
        try:
            app.stop_relay(sid)
        except ClipError:
            pass                # it ended between the look and the stop (a stop already sent, or its own end)
    until(lambda: sid not in app.RELAY_RUN and not pulling(), what='the relay to end')
    until(lambda: not app.RESTREAM_RUN, what='its outputs to end')


def at(day, hh, mm=0):
    # a week far from the day the test runs on: 6 Jan 2031 is a Monday, so day 2 is its Wednesday,
    # day 3 its Thursday, day 9 next Wednesday
    return (datetime(2031, 1, 6, hh, mm, tzinfo=app.BKK) + app.timedelta(days=day)).timestamp()


def slot(day, hh, mm=0):
    # how a source remembers which round it has started: the day and the time of that round
    return f'{app.relay_today(at(day, hh, mm))} {hh:02d}:{mm:02d}'


def widen_scene():
    """YouTube's three newest segments become the last RELAY_WINDOW, addressed by number; any other shape passes."""
    seg = 'https://rr1.googlevideo.com/videoplayback/id/x.1/itag/96/sq/{}/dur/1.000/file/seg.ts'
    yt = ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:4457\n'
          + ''.join(f'#EXTINF:1.0,\n{seg.format(n)}\n' for n in (4457, 4458, 4459)))
    w = app.relay_pl_widen(yt, window=30).splitlines()
    urls = [l for l in w if l.startswith('http')]
    assert urls == [seg.format(n) for n in range(4430, 4460)], urls[:2]
    assert '#EXT-X-MEDIA-SEQUENCE:4430' in w and w.count('#EXT-X-TARGETDURATION:1') == 1 and '#EXTINF:1.000,' in w, w[:6]
    assert app.relay_pl_widen(yt.replace('/sq/', '/q/')) == yt.replace('/sq/', '/q/'), 'no /sq/N/: passed on as it came'
    ended = yt + '#EXT-X-ENDLIST\n'
    assert app.relay_pl_widen(ended) == ended, 'an ended live: nothing invented after it'
    assert len([l for l in app.relay_pl_widen(yt.replace('4457', '1').replace('4458', '2').replace('4459', '3'), 30).splitlines()
                if l.startswith('http')]) == 4, 'never below segment 0'


def main():
    widen_scene()
    # ---- off until the server is set up for it ----
    assert 'RESTREAM_PIN' in app.relay_off(), 'no PIN: off'
    app.RESTREAM_PIN = 'test-pin-abc123'
    assert 'RELAY_PUBLISH_PASS' in app.relay_off()
    app.RELAY_PUBLISH_PASS, app.SRT_PASSPHRASE = 'bad pass&x', 'srt-secret-phrase'
    assert 'SRT streamid' in app.relay_off(), 'a password that would change the meaning of the SRT streamid'
    app.RELAY_PUBLISH_PASS = 'relay-publish-pass'
    assert app.relay_off() is None
    da = app.save_restream_dest(STAGE, {'name': 'YouTube', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'k-yt'})['id']
    db = app.save_restream_dest(STAGE, {'name': 'Facebook', 'server': 'rtmps://live-api-s.facebook.com:443/rtmp', 'key': 'k-fb'})['id']

    # ---- what may be saved ----
    for bad in ('http://www.youtube.com/@x', 'https://evil.example/@x', 'https://www.youtube.com.evil.io/@x',
                'https://www.youtube.com/playlist?list=PL1', 'file:///etc/passwd', ''):
        assert refused(lambda: source(url=bad), BadRequest), bad
    assert refused(lambda: source(at='08:00'), BadRequest), 'a time without a day'
    assert refused(lambda: source(at='8 โมง', days=[0]), BadRequest)
    assert refused(lambda: source(at='23:00', days=[0], wait_minutes=120), BadRequest), 'the search must not run past midnight'
    assert refused(lambda: source(out=['0' * 32]), BadRequest), 'a destination that is not saved on the relay stage'
    assert 'คีย์เวิร์ด' in refused(lambda: source(at='08:00', days=[0], out=[da], keywords=[]), BadRequest), \
        'scheduled + auto-out with no keyword = whatever the channel streams goes out by itself'
    assert 'NOTIFY_WEBHOOK' in refused(lambda: source(at='08:00', days=[0], out=[da]), BadRequest), \
        'a round nobody watches must be able to say what it did'
    app.NOTIFY_WEBHOOK, HOOK_OK[0] = HOOK_URL, False
    assert refused(lambda: source(at='08:00', days=[0], out=[da]), ClipError), 'a webhook that does not take the test message'
    assert any('NOTIFY_WEBHOOK' in w for w in app.WARNINGS.values()), 'and the yellow bar says the alerts do not work'
    HOOK_OK[0] = True
    today = datetime.fromtimestamp(NOW, app.BKK)
    other = (today.weekday() + 3) % 7
    s0 = app.save_relay_source({'name': 'ตาราง', 'url': TP + '/streams', 'keywords': 'ประชุม​สภา, วุฒิสภา ,', 'at': '08:00',
                                'days': [other], 'out': [da, db], 'repeat': True})
    assert HOOK and 'ทดสอบแจ้งเตือน' in HOOK[-1], 'the test message really arrived before the schedule was accepted'
    assert all(ua.startswith('live-clip') for ua, _ in HOOK_SEEN), 'Discord refuses urllib\'s own User-Agent'
    assert all(m == {'parse': []} for _, m in HOOK_SEEN), 'a title from someone else\'s channel must not ping anyone'
    assert s0['url'] == TP and s0['keywords'] == ['ประชุมสภา', 'วุฒิสภา'] and s0['note'] is None, s0
    nxt = datetime.fromtimestamp(s0['next'], app.BKK)
    assert nxt.weekday() == other and (nxt.hour, nxt.minute) == (8, 0) and s0['next'] > NOW, 'the server says when it starts next'
    inside = app.save_relay_source({'name': 'เลยเวลา', 'url': TP, 'keywords': ['ประชุมสภา'], 'at': '08:00', 'days': [2],
                                    'wait_minutes': 180}, now=at(2, 9, 30))
    assert '08:00' in inside['note'] and inside['last_fired'] == slot(2, 8), 'saved inside a round\'s window: that round does not start by itself'
    # several times a day, as one string or a list; rounds whose searches would run over each other are refused
    assert refused(lambda: source(at='08:00, 09:00', days=[0], wait_minutes=120), BadRequest), 'two rounds 60 minutes apart, each searching for 120'
    assert refused(lambda: source(at=['08:00', '25:00'], days=[0]), BadRequest)
    assert refused(lambda: source(at=' '.join(f'{h:02d}:00' for h in range(6, 13)), days=[0], wait_minutes=30), BadRequest), 'at most six times a day'
    assert refused(lambda: source(at='08:00 23:30', days=[0], wait_minutes=60), BadRequest), 'the last round of the day ends before midnight'
    assert refused(lambda: source(at={'08:00': 1}, days=[0]), BadRequest)
    assert not app.relay_due(app.get_source(inside['id']), at(2, 9, 31)) and inside['next'] == at(9, 8)
    app.delete_relay_source(inside['id'])
    app.delete_relay_source(s0['id'])

    # ---- three answers from YouTube: found, none, could not ask ----
    src = {'url': TP, 'keywords': ['ประชุมสภา']}
    plan()
    assert app.relay_find(src) == ('found', [{'id': V1, 'title': SITTING}])
    assert asked('live') == 0, 'a list that shows a live is believed: the /live page is not asked on top'
    plan(find=[{'rc': 0, 'out': rows((V1, 'is_live', '[Live] การ​ประชุมสภา'))}])
    assert app.relay_find(src)[0] == 'found', 'a title pasted with a zero-width character still matches'
    plan(find=[{'rc': 0, 'out': rows((V3, 'is_live', '[Live] การประชุมวุฒิสภา'), (V1, 'was_live', SITTING))}])
    assert app.relay_find(src) == ('none', {'live': ['[Live] การประชุมวุฒิสภา']}), 'no match: says what IS live'
    assert app.relay_find({'url': TP, 'keywords': []})[0] == 'found', 'no keyword = the channel\'s live'
    plan(find=[BOT])
    kind, why = app.relay_find(src)
    assert kind == 'unknown' and 'not a bot' in why and 'https://' not in why, why
    plan(find=[{'rc': 0, 'out': ''}])
    assert app.relay_find(src)[0] == 'unknown', 'no rows at all is "could not ask", not "nothing live"'
    # the list shows no live. Asked in Thai that is also how it looks when it stopped marking lives, so the
    # channel's /live page decides, and only its clear "not live" makes it "none"
    plan(find=[QUIET])
    assert app.relay_find(src) == ('none', {'live': []}) and asked('live') == 1, 'nothing on air: none, not "could not ask"'
    plan(find=[QUIET], live=[{'rc': 0, 'out': f'{V1}\tis_upcoming\t{SITTING}\n'}])
    assert app.relay_find(src)[0] == 'none', 'the sitting is scheduled, not started'
    plan(find=[QUIET], live=[{'rc': 0, 'out': f'{V1}\tis_live\t{SITTING}\n'}])
    assert app.relay_find(src) == ('found', [{'id': V1, 'title': SITTING}]), 'the list missed a live the channel is showing'
    plan(find=[QUIET], live=[{'rc': 0, 'out': f'{V3}\tis_live\t[Live] การประชุมวุฒิสภา\n'}])
    assert app.relay_find(src) == ('none', {'live': ['[Live] การประชุมวุฒิสภา']}), 'and the keyword still decides'
    for odd in (BOT, {'rc': 0, 'out': ''}, {'rc': 0, 'out': f'{V1}\tNA\t{SITTING}\n'}, {'rc': 0, 'out': 'x', 'sleep': 3},
                {'rc': 0, 'err': 'ERROR: The channel is not currently live\n', 'out': f'{V1}\tNA\tx\n'}):
        plan(find=[QUIET], live=[odd])
        assert app.relay_find(src)[0] == 'unknown', f'the second opinion could not be had either: never "no live" ({odd})'
    plan(find=[{'rc': 0, 'out': rows((V1, 'is_live', SITTING)), 'sleep': 3}])
    kind, why = app.relay_find(src)
    assert kind == 'unknown' and 'ไม่ตอบ' in why, 'a tool that hangs is cut off and said'
    plan(find=[{'rc': 0, 'out': rows((V1, 'is_live', SITTING), (V2, 'is_live', 'การประชุมสภา (ถ่ายทอดซ้ำ)'))}])
    assert len(app.relay_find(src)[1]) == 2, 'both matches come back: the caller decides what one of two means'
    assert app.relay_find({'url': f'https://youtu.be/{V2}', 'keywords': []}) == ('found', [{'id': V2, 'title': None}])

    plan()
    kind, info = app.relay_resolve(V1)
    assert kind == 'ok' and len(info['urls']) == 2 and info['height'] == 1080 and info['expire'] > NOW, info
    # who is asked, for what, in which order: the one-stream source first, the costly two-stream one last
    def doors():
        return [x.split(' ')[1] for x in (tmp / 'ytcalls').read_text().splitlines() if x.startswith('resolve ')]
    assert RELAY_DOORS == [c for c, _ in app.RELAY_ASKS]
    plan(resolve=[resolved(two=False)])
    kind, info = app.relay_resolve(V1)
    assert kind == 'ok' and len(info['urls']) == 1 and info['note'] is None and doors() == ['android'], (info, doors())
    cmd1 = app.relay_cmd(info)
    assert cmd1[cmd1.index('-map') + 1] == '0:v:0' and '-isync' not in cmd1 and cmd1.count('-i') == 1, 'one stream: one input, nothing to align'
    nofmt = {'rc': 1, 'err': 'ERROR: [youtube] x: Requested format is not available\n'}
    plan(resolve=[nofmt, resolved(two=False)], state=[{'rc': 0, 'out': 'is_live\n'}])
    assert app.relay_resolve(V1)[0] == 'ok' and doors() == ['android', 'mweb,web_embedded'] and asked('state') == 1, doors()
    plan(resolve=[nofmt, nofmt, resolved(kind='DVR')], state=[{'rc': 0, 'out': 'is_live\n'}])
    kind, info = app.relay_resolve(V1)
    assert kind == 'ok' and len(info['urls']) == 2 and doors() == ['android', 'mweb,web_embedded', '-'], doors()
    assert '80 Mbps' in info['note'], 'the last door works but is heavy on the line: said, with what it costs'
    plan(resolve=[resolved(two=False, kind='DVR')])
    app.RELAY_HEAVY, heavy = 50, app.RELAY_HEAVY
    assert app.relay_resolve(V1)[1]['note'] is None, 'a playlist marked DVR that weighs little is not called heavy'
    app.RELAY_HEAVY = heavy
    plan(resolve=[nofmt], state=[{'rc': 0, 'out': 'was_live\n'}])
    assert app.relay_resolve(V1)[0] == 'notlive' and doors() == ['android'], 'a live that is over costs two questions, not four'
    weigh, app.relay_weigh = app.relay_weigh, lambda urls: None
    plan(resolve=[nofmt, nofmt, resolved()], state=[{'rc': 0, 'out': 'is_live\n'}])
    assert 'ชั่งขนาด' in app.relay_resolve(V1)[1]['note'], 'two streams that could not be weighed are not called light'
    plan(resolve=[resolved(two=False)])
    assert app.relay_resolve(V1)[1]['note'] is None
    app.relay_weigh = weigh
    plan(resolve=[resolved(two=False, sound='none')])
    assert app.relay_resolve(V1)[0] == 'unknown', 'a single stream without sound is not sent on'
    plan(resolve=[resolved(live=False)])
    assert app.relay_resolve(V1) == ('notlive', 'ไลฟ์ต้นทางจบแล้ว')
    plan(resolve=[{'rc': 1, 'err': 'ERROR: [youtube] x: Requested format is not available\n'}], state=[{'rc': 0, 'out': 'was_live\n'}])
    assert app.relay_resolve(V1)[0] == 'notlive', 'no formats AND YouTube says it ended: over'
    plan(resolve=[{'rc': 1, 'err': 'ERROR: [youtube] x: Requested format is not available\n'}], state=[{'rc': 0, 'out': 'is_live\n'}])
    assert app.relay_resolve(V1)[0] == 'unknown', 'no formats while it is live: could not get it, never "over"'
    plan(resolve=[BOT], state=[BOT])
    assert app.relay_resolve(V1)[0] == 'unknown'
    for odd, why in ((resolved(height=360), '360p'), (resolved(vcodec='vp09.00.40.08'), 'vp09'), (resolved(protocol='https'), 'https'),
                     (resolved(host='evil.example'), 'YouTube')):
        plan(resolve=[odd])
        kind, text = app.relay_resolve(V1)
        assert kind == 'unknown' and why in text, (why, text)

    # ---- a run by hand: search, pull, stop ----
    plan()
    s1 = source()
    assert refused(lambda: app.start_relay('9' * 32), BadRequest)
    app.start_relay(s1, auto=False)
    until(lambda: view(s1)['status'] == 'pulling', what='the first picture')
    until(lambda: (app.get_source(s1).get('running') or {}).get('picture_at'), what='the run\'s progress on disk')
    v = view(s1)
    assert v['video'] == {'id': V1, 'title': SITTING} and v['deadline'] > time.time() and v['by'] == 'user', v
    cmd = pulls()[0]
    assert cmd.count('-readrate') == 2 and cmd[cmd.index('-readrate_catchup') + 1] == '2' and '-re' not in cmd and cmd[cmd.index('-isync') + 1] == '0' and '-shortest' in cmd, \
        'two inputs: the audio is aligned to the video\'s clock, and one of them ending ends the pull'
    assert cmd.index('-isync') > cmd.index('-i'), '-isync belongs to the second input'
    first = cmd[cmd.index('-i') + 1]
    assert first.startswith('http://127.0.0.1:') and '/relaypl/' in first, 'ffmpeg reads the widened copy of the playlist'
    assert '/itag/234/' in app.RELAY_PL[first.rsplit('/', 1)[1].removesuffix('.m3u8')]['url'] and cmd[cmd.index('-map') + 1] == '1:v:0', \
        'the audio is opened first: seconds of video alone at the head of the stream make MediaMTX close the connection'
    assert cmd.index('-probesize') < cmd.index('-i') and cmd[cmd.index('-probesize') + 1] == '8192'
    assert cmd.index('-analyzeduration') < cmd.index('-i') and cmd[cmd.index('-analyzeduration') + 1] == '200000', \
        'the audio is opened on the head of its first segment only: read further, ffmpeg stamps the sound a segment late'
    assert f'publish:{STAGE}:relay:relay-publish-pass' in cmd[-1] and 'passphrase=srt-secret-phrase' in cmd[-1]
    assert app.get_source(s1)['running']['picture_at'], 'the run\'s progress is on disk for a restart'
    assert refused(lambda: app.start_relay(s1), ClipError) and refused(lambda: source(id=s1), ClipError), 'one at a time; no edit while it runs'
    assert refused(lambda: app.delete_relay_source(s1), ClipError)
    assert app.stop_relay(s1)['ok']
    until(lambda: view(s1)['status'] == 'idle' and not pulling(), what='the stop')
    v = view(s1)
    assert v['last']['status'] == 'stopped' and app.get_source(s1)['running'] is None, v
    assert not any('relay' in k for k in app.WARNINGS), 'a stop by hand is not an alarm'
    log = ' '.join(e['text'] for e in app.rs_log(STAGE))
    assert 'พบ:' in log and f'watch?v={V1}' in log and 'relay-publish-pass' not in log and 'googlevideo' not in log

    # ---- "could not ask YouTube" is never "no live" ----
    plan(find=[BOT])
    s2 = source(name='บอทเช็ก', wait_minutes=15)      # 3 s here: room for three questions and their spacing on a busy machine
    app.start_relay(s2, by='schedule')
    until(lambda: any('ถาม YouTube ไม่ได้ 3 ครั้ง' in w for w in app.WARNINGS.values()), what='the early alarm')
    assert s2 in app.RELAY_RUN, 'said after 3 tries, while it still keeps trying - not when the wait is over'
    until(lambda: s2 not in app.RELAY_RUN, what='the wait to end')
    last = view(s2)['last']
    assert last['status'] == 'failed' and 'ถาม YouTube ไม่ได้' in last['text'] and 'not a bot' in last['text'], last
    assert 'ไม่พบไลฟ์' not in last['text'], 'the tool failed: that is not "parliament did not sit"'
    assert any('ล้มเหลว' in w and 'บอทเช็ก' in w for w in app.WARNINGS.values())
    until(lambda: any('บอทเช็ก' in m for m in HOOK), what='the failure to leave the page')

    plan(find=[{'rc': 0, 'out': rows((V3, 'is_live', '[Live] การประชุมวุฒิสภา'))}])
    app.save_relay_source({'id': s2, 'name': 'บอทเช็ก', 'url': TP, 'keywords': ['ประชุมสภา'], 'wait_minutes': 5})
    app.start_relay(s2)
    until(lambda: s2 not in app.RELAY_RUN, what='the wait to end')
    last = view(s2)['last']
    assert last['status'] == 'failed' and 'ยังไม่พบไลฟ์ที่ชื่อมีคำว่า ประชุมสภา' in last['text'] and 'การประชุมวุฒิสภา' in last['text'], \
        f'nothing matched: says so, and says what was live instead: {last}'
    app.delete_relay_source(s2)
    assert not any('บอทเช็ก' in w for w in app.WARNINGS.values()), 'a deleted source takes its warning along'

    # ---- our own side is not YouTube's: named, given up, and YouTube is not asked again and again ----
    plan(pull=['refuse'])
    app.start_relay(s1, auto=False)
    until(lambda: s1 not in app.RELAY_RUN, what='the give-up')
    last = view(s1)['last']
    assert last['status'] == 'failed' and 'MediaMTX ไม่รับสัญญาณ' in last['text'] and 'RELAY_PUBLISH_PASS' in last['text'], last
    assert 'relay-publish-pass' not in last['text'] and 'srt-secret-phrase' not in last['text'], 'no password in the reason'
    assert asked('resolve') == 1 and len(pulls()) == 3, 'three tries on the same URLs: YouTube was asked once'

    plan(pull=['silent'])
    app.start_relay(s1, auto=False)
    until(lambda: s1 not in app.RELAY_RUN, what='the give-up')
    assert 'ดึงภาพไม่ขึ้นตั้งแต่แรก' in view(s1)['last']['text'] and asked('resolve') <= 3

    # ---- drops: pull again, the same video only ----
    plan(pull=['freeze0.5', 'discont0.5', 'noisy0.5', 'hang'])
    app.start_relay(s1, auto=False)
    until(lambda: len(pulls()) == 4 and view(s1)['status'] == 'pulling', timeout=12, what='three drops and a fourth pull')
    log = [e['text'] for e in app.rs_log(STAGE)]
    assert any('ไม่มีภาพเข้ามา' in t for t in log) and any('ไม่ต่อเนื่องกัน' in t for t in log) and any('อ่านรายการของต้นทางต่อไม่ได้' in t for t in log), log[-8:]
    assert not any('Resumed reading' in t or 'keepalive' in t for t in log), 'routine lines never become the reason'
    end(s1)

    plan(pull=['air0.6', 'air0.01'], resolve=[resolved(), resolved(live=False)])
    app.start_relay(s1, auto=False)
    until(lambda: s1 not in app.RELAY_RUN, what='the end of the source')
    last = view(s1)['last']
    assert last == {**last, 'status': 'ended', 'text': 'ไลฟ์ต้นทางจบแล้ว'}, last
    assert not any('relay' in k for k in app.WARNINGS), 'a source that ended is not an alarm'

    # ---- follow: the live ends and the channel goes on in a new one (YouTube's 12 h cut, a new live after a break).
    # Same topic (keywords) and the same day (the date in the title: full month or abbreviated, the same day), never the
    # live that just ended; the output the relay runs stays on air across the gap, the run carries on ----
    assert app.relay_title_date(SITTING) == app.relay_title_date('x | 26 พ.ย. 69') == '26 11 69'
    assert app.relay_title_date('[Live] ... (วันที่ 2) | 8 ธ.ค. 69') == '8 12 69' and app.relay_title_date('วันที่ 2 ครั้งที่ 12') is None
    assert 'ลิงก์ช่อง' in refused(lambda: source(url=f'https://www.youtube.com/watch?v={V1}', follow=True), BadRequest)
    assert 'คีย์เวิร์ด' in refused(lambda: source(follow=True, keywords=[]), BadRequest), 'any live of the channel would be pulled on'
    FOLLOWED = '[Live] ติดตามต่อ การประชุมสภาผู้แทนราษฎร | 26 พ.ย. 69'
    sf = source(name='ตามไลฟ์', follow=True, out=[da])
    assert view(sf)['follow'] is True
    plan(find=[LIVE_NOW, {'rc': 0, 'out': rows((V3, 'is_live', '[Live] การประชุมสภาผู้แทนราษฎร | 27 พ.ย. 69'),
                                              (V1, 'was_live', SITTING), (V2, 'is_live', FOLLOWED))}],
         resolve=[resolved(), resolved(live=False), resolved(V2, title=FOLLOWED)], pull=['air1.5', 'air0.01', 'hang'])
    app.start_relay(sf, auto=True)
    until(lambda: dest(da)['status'] in ('connecting', 'streaming'), what='the relay\'s own output')
    app.start_restream(STAGE, [db])         # one started by hand: it too sends whatever reaches the stage
    until(lambda: (view(sf)['video'] or {}).get('id') == V2 and view(sf)['status'] == 'pulling', timeout=12, what='the new live, followed')
    v = view(sf)
    assert v['by'] == 'follow' and v['run_out'] == [da], f'the outputs it carries are shown as its own: {v}'
    first = pulls()[-1][pulls()[-1].index('-i') + 1]
    assert f'/id/{V2}/' in app.RELAY_PL[first.rsplit('/', 1)[1].removesuffix('.m3u8')]['url'], 'the new live, not the one that ended'
    assert (STAGE, da) in app.RESTREAM_RUN and da in app.get_source(sf)['out_started'], 'the output stayed on air, still the relay\'s'
    log = [e['text'] for e in app.rs_log(STAGE)]
    assert any('ค้นไลฟ์ใหม่ต่อทันที' in t for t in log) and any(FOLLOWED in t for t in log), log[-6:]
    assert any(t.startswith('ตามไลฟ์ใหม่แล้ว') and 'YouTube' in t and 'Facebook' in t for t in log), \
        'said as what it is: a new live on every output on air, the one started by hand too'
    assert not any('ยังไม่ได้ส่งออกไปไหน' in t for t in log[-4:])
    app.stop_restream(STAGE, [db])          # (a hand-started output is a person's to stop, not the relay's)
    end(sf)
    # the follow round cannot start: what the ended round kept on air stops now, said loudly - never left ownerless
    real_start = app.start_relay
    def broken_start(sid, by='user', **kw):
        if by == 'follow':
            raise OSError(28, 'No space left on device')
        return real_start(sid, by=by, **kw)
    app.start_relay = broken_start
    try:
        plan(find=[LIVE_NOW], resolve=[resolved(), resolved(live=False)], pull=['air1.5', 'air0.01', 'hang'])
        real_start(sf, auto=True)
        until(lambda: dest(da)['status'] in ('connecting', 'streaming'), what='the relay\'s own output')
        until(lambda: sf not in app.RELAY_RUN and dest(da)['status'] == 'stopped', timeout=12, what='the outputs stopped')
    finally:
        app.start_relay = real_start
    assert 'ตามไลฟ์ใหม่ไม่ได้' in (dest(da)['text'] or ''), dest(da)
    assert 'ค้นไลฟ์ใหม่ต่อไม่ได้' in app.WARNINGS.get(f'relay:{sf}', ''), 'in the yellow bar'
    app.set_warning(f'relay:{sf}', None)
    # two lives of the same topic and day: nobody picks for the outputs on air - not pulled, said, searched on
    plan(find=[LIVE_NOW, {'rc': 0, 'out': rows((V1, 'was_live', SITTING), (V3, 'is_live', '[Live] สรุปการประชุมสภา | 26 พ.ย. 69'),
                                              (V2, 'is_live', FOLLOWED))}],
         resolve=[resolved(), resolved(live=False), resolved(V2, title=FOLLOWED)], pull=['air1.5', 'air0.01', 'hang'])
    app.start_relay(sf, auto=True)
    until(lambda: view(sf)['by'] == 'follow' and 'ไม่รู้ว่าอันไหน' in (view(sf)['text'] or ''), timeout=12, what='the "which one?"')
    assert len(pulls()) == 1 and 'ไม่รู้ว่าอันไหน' in app.WARNINGS.get(f'relayout:{sf}', ''), 'no second pull, and the yellow bar says why'
    assert (STAGE, da) in app.RESTREAM_RUN, 'the outputs wait for a person, untouched'
    end(sf)
    # a picture that never held (seconds, then drops) is not a live to follow: the run fails, no new round
    plan(find=[LIVE_NOW], resolve=[resolved()], pull=['air0.3', 'air0.3', 'air0.3', 'air0.3'])
    app.start_relay(sf, auto=False)
    until(lambda: sf not in app.RELAY_RUN, timeout=20, what='the give-up of a flapping pull')
    time.sleep(0.3)
    assert view(sf)['last']['status'] == 'failed' and sf not in app.RELAY_RUN, 'it does not follow the same video again'
    assert dest(da)['status'] == 'stopped', 'Stop of the following run stops the output it carried'
    # a run that never had its picture does not follow (no loop of empty searches)
    plan(find=[LIVE_NOW], resolve=[resolved()], pull=['silent'])
    app.start_relay(sf, auto=False)
    until(lambda: sf not in app.RELAY_RUN, timeout=12, what='the give-up')
    assert view(sf)['last']['status'] == 'failed' and sf not in app.RELAY_RUN
    app.delete_relay_source(sf)

    # ffmpeg finished by itself after a picture that held: the playlist said END. Its URLs would play the last seconds
    # again for ever (17 Dec 2026, 76 minutes of it): YouTube is asked, not the same URLs
    plan(pull=['air0.6'], resolve=[resolved(), resolved(live=False)])
    app.start_relay(s1, auto=False)
    until(lambda: s1 not in app.RELAY_RUN, what='the end of a source whose playlist ended')
    assert view(s1)['last']['status'] == 'ended' and len(pulls()) == 1, (view(s1)['last'], len(pulls()))

    # ---- the pasted link (/live): looked up first, then swapped in under the outputs that are on air ----
    W = 'https://www.youtube.com/watch?v='
    sp = source(name='ตามตาราง', out=[da])
    plan(resolve=[resolved(), resolved(live=False), resolved(V2, title='ไลฟ์ใหม่'), resolved(V2, title='ไลฟ์ใหม่')])
    app.start_relay(sp, auto=True)
    until(lambda: view(sp)['status'] == 'pulling' and dest(da)['status'] == 'streaming', what='a pull with its output')
    assert 'ลิงก์' in refused(lambda: app.relay_link({'url': 'https://example.com/x'}), BadRequest)
    assert 'จบแล้ว' in refused(lambda: app.relay_link({'url': W + V3}), ClipError)
    assert view(sp)['status'] == 'pulling' and len(pulls()) == 1, 'a dead link costs nothing: the picture that is on stays'
    got = app.relay_link({'url': W + V2})
    assert got == {'ok': True, 'title': 'ไลฟ์ใหม่', 'same': False}, got
    pasted = lambda: [x for x in app.relay_state(time.time())['sources'] if x['pasted']]     # noqa: E731
    until(lambda: pasted()[0]['status'] == 'pulling', what='the pasted link')
    assert sp not in app.RELAY_RUN and (STAGE, da) in app.RESTREAM_RUN, 'the output stayed on air across the change'
    assert asked('resolve') == 3, 'one question a link: not asked again by the run'
    assert app.get_source(pasted()[0]['id'])['out_started'] == [da], 'and is now the new pull\'s to stop'
    assert app.relay_link({'url': W + V2})['same'] is True and len(pulls()) == 2, 'the link that is on: nothing is cut'
    plan(resolve=[resolved(V1)])
    app.relay_link({'url': W + V1})
    until(lambda: pasted()[0]['status'] == 'pulling' and pasted()[0]['video']['id'] == V1, what='a second change')
    assert len(pasted()) == 1 and (STAGE, da) in app.RESTREAM_RUN, 'one record for pasted links, used again'
    end(pasted()[0]['id'])
    assert dest(da)['status'] == 'stopped', dest(da)
    # a channel with two lives on: asked which, nothing pulled
    plan(find=[{'rc': 0, 'out': rows((V1, 'is_live', SITTING), (V2, 'is_live', 'อีกไลฟ์'))}])
    assert '2 รายการ' in refused(lambda: app.relay_link({'url': TP}), ClipError) and not app.RELAY_RUN
    app.delete_relay_source(sp)
    app.delete_relay_source(pasted()[0]['id'])

    plan(pull=['air0.6', 'air0.01'], resolve=[resolved(), BOT], state=[BOT])
    app.start_relay(s1, auto=False)
    until(lambda: s1 not in app.RELAY_RUN, timeout=10, what='the gap to run out')
    last = view(s1)['last']
    assert last['status'] == 'failed' and 'ถาม YouTube ไม่ได้' in last['text'] and 'จบแล้ว' not in last['text'], \
        f'mid-run, a tool that cannot ask never ends the relay as "the source is over": {last}'
    assert asked('resolve') <= app.RELAY_RESOLVE_MAX + 1, 'and YouTube is asked at a capped rate meanwhile'

    plan(pull=['gone0.5', 'hang'], resolve=[resolved(), resolved(V1)])
    app.start_relay(s1, auto=False)
    until(lambda: len(pulls()) == 2 and view(s1)['status'] == 'pulling', what='the re-pull after a 403')
    assert asked('resolve') == 2, 'URLs that answered 403 are asked for again'
    end(s1)

    # ---- URLs about to expire are replaced first, then swapped: no failure, no gap to explain ----
    app.RELAY_REFRESH = 1.0
    plan(pull=['hang', 'hang'], resolve=[resolved(expire=time.time() + 1.6), resolved()])
    app.start_relay(s1, auto=False)
    until(lambda: len(pulls()) == 2 and view(s1)['status'] == 'pulling', what='the swap to fresh URLs')
    assert asked('resolve') == 2 and not any('สัญญาณที่ดึงหลุด' in e['text'] for e in app.rs_log(STAGE)[-3:]), 'a swap, not a drop'
    end(s1)
    app.RELAY_REFRESH = 300

    # ---- auto-out: the chosen destinations start by themselves, and are reported by what the platform did ----
    HOOK.clear()
    plan()
    s3 = source(name='ออกเอง', out=[da, db], max_hours=0.5)
    app.start_relay(s3, auto=True)
    until(lambda: dest(da)['status'] == 'streaming' and dest(db)['status'] == 'streaming', what='both outputs')
    until(lambda: view(s3)['out_text'], what='the report')
    assert sorted(app.get_source(s3)['out_started']) == sorted([da, db]), 'what the relay armed is on disk'
    assert 'แพลตฟอร์มรับสัญญาณแล้ว' in view(s3)['out_text'] and 'ออกอากาศ' not in view(s3)['out_text']
    assert sum('Relay' in e['text'] and e['text'].startswith('เริ่มส่งเอง') for e in app.rs_log(STAGE)) >= 2, 'started by the relay, not "pressed"'
    until(lambda: sum('กำลังจะส่งเวที' in m for m in HOOK) == 1 and any('Go Live' in m for m in HOOK), what='both alerts')
    assert SITTING in ' '.join(HOOK) and f'watch?v={V1}' in ' '.join(HOOK), 'the alert carries the title and the link to check'
    # the operator stops one destination; a drop and a re-pull must not bring it back
    app.stop_restream(STAGE, [da])
    until(lambda: dest(da)['status'] == 'stopped', what='the operator\'s stop')
    (tmp / 'pull.json').write_text(json.dumps(['hang', 'hang']))
    os.kill(int((tmp / 'relay-on').read_text()), 9)
    until(lambda: len(pulls()) == 2 and view(s3)['status'] == 'pulling' and dest(db)['status'] == 'streaming', what='the re-pull')
    time.sleep(0.4)             # long enough for an auto-out thread to have started it again, if one wrongly ran
    assert dest(da)['status'] == 'stopped' and dest(da)['by'] == 'user', 'stopped by a person stays stopped'
    assert sum('กำลังจะส่งเวที' in m for m in HOOK) == 1, 'a re-pull inside a run announces and arms nothing again'
    # the hours are up: the run ends, its outputs end with the true reason, and no alarm is raised
    until(lambda: s3 not in app.RELAY_RUN, what='the cut at max_hours')
    until(lambda: dest(db)['status'] == 'stopped', what='the output to end')
    assert view(s3)['last']['status'] == 'ended' and 'ครบ 0.5 ชม.' in view(s3)['last']['text']
    assert dest(db)['by'] == 'relay' and 'ครบ 0.5 ชม.' in dest(db)['text'], dest(db)
    app.restream_state([STAGE])
    assert not any(k.startswith('rs:') for k in app.WARNINGS), 'a planned end is not "the system stopped sending"'
    until(lambda: any('ออกเอง' in m and 'จบ' in m and 'ยังเปิดอยู่' in m for m in HOOK), what='the final word, with the reminder')

    # repeat: a new, announced run; a destination a person stopped is not armed again
    HOOK.clear()
    plan()
    app.save_relay_source({'id': s3, 'name': 'ออกเอง', 'url': TP, 'keywords': ['ประชุมสภา'], 'out': [da, db], 'max_hours': 0.5, 'repeat': True})
    app.start_relay(s3, auto=True)
    until(lambda: dest(da)['status'] == 'streaming' and dest(db)['status'] == 'streaming', what='both outputs')
    until(lambda: view(s3)['out_text'], what='the report')
    app.stop_restream(STAGE, [da])
    until(lambda: (app.get_source(s3).get('running') or {}).get('by') == 'repeat' and view(s3)['status'] == 'pulling', timeout=10,
          what='the cut and the new run')
    until(lambda: dest(db)['status'] == 'streaming', what='the output of the new run')
    time.sleep(0.4)
    assert dest(da)['status'] == 'stopped', 'the repeat run arms only what was still going at the cut'
    assert app.get_source(s3)['out_started'] == [db]
    end(s3)
    assert dest(db)['by'] == 'relay'

    # ---- what auto-out must not decide alone ----
    plan(find=[{'rc': 0, 'out': rows((V1, 'is_live', SITTING), (V2, 'is_live', 'การประชุมสภา (ถ่ายทอดซ้ำ)'))}])
    app.start_relay(s3, auto=True)
    until(lambda: view(s3)['status'] == 'pulling', what='the pull')
    time.sleep(0.5)
    assert 'พบไลฟ์ที่ตรงคีย์เวิร์ด 2 รายการ' in view(s3)['held'] and not app.RESTREAM_RUN, 'two candidates: pulled and recorded, not sent out'
    assert any('2 รายการ' in w for w in app.WARNINGS.values())
    end(s3)

    HOOK_OK[0] = False
    plan()
    app.start_relay(s3, by='schedule')
    until(lambda: view(s3)['status'] == 'pulling' and view(s3)['held'], what='the hold')
    assert 'ส่งแจ้งเตือนออกนอกหน้าเว็บไม่ได้' in view(s3)['held'] and not app.RESTREAM_RUN, \
        'nobody pressed anything and nobody could be told: it does not go out alone'
    end(s3)
    plan()
    app.start_relay(s3, auto=True)       # a person pressed Start: they are there, the dead webhook does not hold it
    until(lambda: dest(db)['status'] == 'streaming', what='the output')
    # Stop from the phone: the outputs stop in that request, not when the relay's thread gets round to it
    res = app.stop_relay(s3)
    assert {r['id'] for r in res['outputs']} == {da, db} and all(r['ok'] for r in res['outputs']), res
    end(s3)
    HOOK_OK[0] = True
    app.notify_send('webhook is back')
    assert 'notify' not in app.WARNINGS

    # one output refuses its key: said per destination, not "ok"
    dc = app.save_restream_dest(STAGE, {'name': 'TikTok', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'k-bad'})['id']
    app.save_relay_source({'id': s3, 'name': 'ออกเอง', 'url': TP, 'keywords': ['ประชุมสภา'], 'out': [db, dc]})
    plan()
    app.start_relay(s3, auto=True)
    until(lambda: view(s3)['out_text'], what='the report')
    assert 'รับสัญญาณแล้ว: Facebook' in view(s3)['out_text'] and 'ยังไม่ขึ้น: TikTok' in view(s3)['out_text'], view(s3)['out_text']
    assert any('ส่งออกเองไม่ครบ' in w for w in app.WARNINGS.values())
    end(s3)
    app.delete_restream_dest(STAGE, dc)     # a destination deleted after the source was saved with it
    plan()
    app.start_relay(s3, auto=True)
    until(lambda: view(s3)['out_text'], what='the report')
    assert 'ไม่พบปลายทางนี้แล้ว' in view(s3)['out_text'] and dest(db)['status'] == 'streaming', view(s3)['out_text']
    end(s3)
    app.delete_relay_source(s3)

    # ---- the schedule ----
    assert datetime(2031, 1, 6).weekday() == 0
    sch = {'at': '08:00', 'days': [2, 3], 'wait_minutes': 120, 'last_fired': None}
    assert not app.relay_due(sch, at(2, 7, 59)) and app.relay_due(sch, at(2, 8, 0)) and app.relay_due(sch, at(2, 9, 59))
    assert not app.relay_due(sch, at(2, 10, 0)), 'the window is closed: no catch-up'
    assert not app.relay_due(sch, at(4, 8, 30)) and app.relay_due(sch, at(3, 8, 30)), 'only on its days (0 = Monday)'
    assert not app.relay_due({**sch, 'last_fired': slot(2, 8)}, at(2, 8, 30)), 'each round once'
    assert not app.relay_due({**sch, 'last_fired': slot(2, 8)[:10]}, at(2, 8, 30)), 'a day remembered without a time is a day that is spent'
    assert app.relay_next({**sch, 'last_fired': slot(2, 8)[:10]}, at(2, 8, 30)) == at(3, 8)
    assert app.relay_due(sch, at(2, 8, 30)) == slot(2, 8)
    assert app.relay_next(sch, at(2, 12)) == at(3, 8) and app.relay_next(sch, at(3, 12)) == at(9, 8)
    plan()
    wd = other                 # never the weekday the test runs on: a schedule saved inside today's window is marked done
    s4 = source(name='สภา พุธ', at='08:00', days=[wd])
    s5 = source(name='วุฒิ พุธ', at='08:10', days=[wd], keywords=['วุฒิสภา'])
    app.relay_tick(at(wd, 7, 0))
    assert not app.RELAY_RUN
    app.relay_tick(at(wd, 8, 0))
    until(lambda: view(s4)['status'] == 'pulling', what='the scheduled start')
    assert app.get_source(s4)['last_fired'] == slot(wd, 8) and view(s4)['by'] == 'schedule'
    HOOK.clear()
    app.relay_tick(at(wd, 8, 20))
    app.relay_tick(at(wd, 8, 21))
    until(lambda: any('วุฒิ พุธ' in m for m in HOOK), what='the busy notice')
    time.sleep(0.2)
    assert sum('วุฒิ พุธ' in m for m in HOOK) == 1 and app.get_source(s5)['last_fired'] is None, \
        'the stage is busy: said once, and the round is not spent - it still starts if the stage frees in time'
    end(s4)
    app.relay_tick(at(wd, 8, 30))
    assert s4 not in app.RELAY_RUN, 'the first source has had its round today'
    until(lambda: s5 in app.RELAY_RUN, what='the waiting source to start once the stage is free')
    end(s5)
    app.RESTREAM_PIN = ''
    app.set_source(s4, last_fired=None)
    app.relay_tick(at(wd, 8, 30))
    assert not app.RELAY_RUN, 'the feature is off: nothing fires'
    app.RESTREAM_PIN = 'test-pin-abc123'
    app.delete_relay_source(s5)

    # ---- a restart ----
    alive = app.RESTREAM / '.alive'
    alive.touch()
    plan()
    app.set_source(s4, running={'by': 'schedule', 'origin': 'schedule', 'fired_at': time.time(), 'chain': time.time(), 'picture_at': None,
                                'deadline': None, 'video': None, 'out': []})
    app.resume_relays()
    until(lambda: view(s4)['status'] == 'pulling', what='a search that carries on after a restart')
    end(s4)
    old = time.time() - 3600
    app.save_relay_source({'id': s4, 'name': 'สภา พุธ', 'url': TP, 'keywords': ['ประชุมสภา'], 'out': [da, db]})
    state = {'by': 'user', 'origin': 'user', 'fired_at': old, 'chain': old, 'picture_at': old, 'deadline': time.time() + 60,
             'video': {'id': V1, 'title': SITTING}, 'out': [da, db]}
    app.set_source(s4, running=state, out_started=[da, db])
    os.utime(alive, (old, old))
    HOOK.clear()
    app.resume_relays()
    assert s4 not in app.RELAY_RUN and app.get_source(s4)['running'] is None and 'เกินช่วงต่อกลับ' in view(s4)['last']['text'], \
        'away longer than the reconnect window: yesterday\'s relay does not come back by itself'
    until(lambda: any('เกินช่วงต่อกลับ' in m for m in HOOK), what='that being said outside the page')
    alive.touch()
    plan()
    app.set_source(s4, running=state, out_started=[da])      # db had been stopped by a person before the restart
    app.resume_relays()
    until(lambda: view(s4)['status'] == 'pulling', what='the resumed pull')
    time.sleep(0.6)
    assert not app.RESTREAM_RUN, 'a resumed relay never arms outputs: after a restart that is resume_restreams\' decision alone'
    end(s4)
    app.set_source(s4, running=state)
    app.repair_relays()
    assert app.get_source(s4)['running'] is None and view(s4)['last']['status'] == 'failed', 'a "running" with no thread behind it is cleared, loudly'

    # ---- the end of a run is always said, also after the same run raised its early warning ----
    HOOK.clear()
    app.NOTIFY_SENT.clear()
    plan(find=[BOT])
    s6 = source(name='ถามไม่ได้', wait_minutes=5)
    app.start_relay(s6, auto=False)
    until(lambda: s6 not in app.RELAY_RUN and view(s6)['last'], what='the search to give up')
    assert view(s6)['last']['status'] == 'failed'
    until(lambda: any('3 ครั้งติดกัน' in m for m in HOOK) and any('ล้มเหลว' in m and 'ถามไม่ได้' in m for m in HOOK),
          what='"still trying" and then the failure itself, both outside the page')
    assert f'relayask:{s6}' not in app.WARNINGS and f'relay:{s6}' in app.WARNINGS, 'the early warning ends with the run; the failure stands'
    time.sleep(0.2)
    assert sum('ล้มเหลว' in m for m in HOOK) == 1, 'said once: the bar does not send a second copy'
    app.delete_relay_source(s6)

    # ---- one segment that cannot be fetched is nothing; twenty in a minute is a source that is gone ----
    plan(pull=['onemiss0.1', 'hang'])
    s12 = source(name='ท่อนหาย')
    app.start_relay(s12, auto=False)
    until(lambda: view(s12)['status'] == 'pulling', what='the pull')
    time.sleep(0.7)
    assert len(pulls()) == 1 and view(s12)['status'] == 'pulling', 'ffmpeg skips one missed segment by itself: the pull is left alone'
    end(s12)
    plan(pull=['allmiss0.1', 'hang'])
    app.start_relay(s12, auto=False)
    until(lambda: len(pulls()) == 2, what='the pull to be started again')
    assert any('เปิดไฟล์ภาพของต้นทางไม่ได้ต่อเนื่อง' in e['text'] for e in app.rs_log(STAGE)[-4:])
    end(s12)
    app.delete_relay_source(s12)

    # ---- MediaMTX closes the connection mid-stream: that is our end, and is said as such ----
    plan(pull=['cut0.1'])
    s11 = source(name='ถูกตัด')
    app.start_relay(s11, auto=False)
    until(lambda: s11 not in app.RELAY_RUN and view(s11)['last'], what='the run to give up')
    assert view(s11)['last']['status'] == 'failed' and 'MediaMTX ตัดการรับสัญญาณ' in view(s11)['last']['text'], view(s11)['last']
    assert not any('ต้นทาง' in e['text'] and 'หลุด' in e['text'] for e in app.rs_log(STAGE)[-6:]), 'never blamed on the source'
    assert asked('resolve') == 1, 'and YouTube is not asked again for URLs that were fine'
    app.delete_relay_source(s11)

    # ---- Stop while a question to YouTube is in flight: a stop, not "could not ask" ----
    plan(resolve=[{**resolved(), 'sleep': 0.6}])
    s7 = source(name='หยุดกลางคำถาม')
    app.start_relay(s7, auto=False)
    until(lambda: asked('resolve') == 1 and app.RELAY_RUN[s7]['tool'] is not None, what='the question to be in flight')
    app.stop_relay(s7)
    until(lambda: s7 not in app.RELAY_RUN, what='the stop')
    assert view(s7)['last']['status'] == 'stopped', view(s7)['last']
    assert asked('state') == 0 and not pulls(), 'the killed question is not followed by another one, nor by a pull'
    assert f'relay:{s7}' not in app.WARNINGS and f'relayask:{s7}' not in app.WARNINGS
    app.delete_relay_source(s7)
    odd = json.loads(resolved()['out'])
    odd.update(is_live=None, live_status=None)
    plan(resolve=[{'rc': 0, 'out': json.dumps(odd)}])
    assert app.relay_resolve(V1)[0] == 'unknown', 'yt-dlp did not say whether it is live: never "the source is over"'

    # ---- a restart, again: what a resumed run may and may not do ----
    def calls():
        return (tmp / 'ytcalls').read_text().splitlines() if (tmp / 'ytcalls').exists() else []
    other_live = [{'rc': 0, 'out': rows((V3, 'is_live', 'การประชุมสภา (อีกรายการหนึ่ง)'))}]
    had = {**state, 'out': [], 'deadline': time.time() + 60}
    app.save_relay_source({'id': s4, 'name': 'สภา พุธ', 'url': TP, 'keywords': ['ประชุมสภา'], 'out': [da]})
    alive.touch()
    plan(find=other_live)
    app.set_source(s4, running=had, out_started=[])
    app.resume_relays()
    until(lambda: view(s4)['status'] == 'pulling', what='the resumed pull')
    assert asked('find') == 0 and f'resolve android https://www.youtube.com/watch?v={V1}' in calls() and view(s4)['video']['id'] == V1, \
        'a run that had its picture goes back to THAT video: no new search that could put another live on air'
    assert view(s4)['run_out'] == [], 'and the page is told what this run sends out, not what the saved plan says'
    end(s4)
    alive.touch()
    plan(find=other_live, resolve=[resolved(live=False)])
    app.set_source(s4, running=had, out_started=[])
    app.resume_relays()
    until(lambda: s4 not in app.RELAY_RUN and view(s4)['last'], what='the resumed run to end')
    assert view(s4)['last']['status'] == 'ended' and asked('find') == 0, 'its video is over: the run ends, it does not move on to another live'
    alive.touch()
    plan()
    app.set_source(s4, running={**had, 'out': [da]}, out_started=[])
    app.resume_relays()
    until(lambda: view(s4)['status'] == 'pulling', what='the resumed pull')
    time.sleep(0.4)
    assert not app.RESTREAM_RUN and 'แอปเริ่มใหม่กลางรอบ' in view(s4)['held'] and f'relayout:{s4}' in app.WARNINGS, \
        'the restart fell before the outputs started: they stay off, and that is said'
    end(s4)
    assert f'relayout:{s4}' not in app.WARNINGS, 'a warning about a run does not outlive it'
    alive.touch()
    plan()
    HOOK.clear()
    app.set_source(s4, running={'by': 'schedule', 'origin': 'schedule', 'fired_at': time.time(), 'chain': time.time(), 'picture_at': None,
                                'deadline': None, 'video': None, 'out': [da]}, out_started=[])
    app.resume_relays()
    until(lambda: dest(da)['status'] == 'streaming', what='a round still searching at the restart to send out like any other')
    assert view(s4)['held'] is None and any('กำลังจะส่งเวที' in m for m in HOOK)
    end(s4)

    # ---- the schedule, again ----
    plan()
    s8 = source(name='สภา ศุกร์', at='08:00', days=[wd])
    app.start_relay(s8, auto=False)                      # someone looks at the picture by hand before 08:00
    until(lambda: view(s8)['status'] == 'pulling', what='the pull by hand')
    HOOK.clear()
    app.relay_tick(at(wd, 8, 0))
    app.relay_tick(at(wd, 8, 1))
    until(lambda: any('รอบ 08:00' in m and 'จึงนับรอบที่ดึงอยู่เป็นรอบนี้' in m for m in HOOK), what='the notice that this run is the 08:00 round')
    time.sleep(0.2)
    assert sum('ตามตาราง' in m for m in HOOK) == 1 and app.get_source(s8)['last_fired'] == slot(wd, 8), \
        'the run of this source that is on when its time comes IS today\'s round: said once'
    assert app.RELAY_RUN[s8]['chain'] == at(wd, 8, 0), 'and its 24 hours count from the schedule time'
    end(s8)                                              # a person stops it, inside the window
    app.relay_tick(at(wd, 8, 5))
    time.sleep(0.3)
    assert not app.RELAY_RUN and not pulling(), 'a Stop inside the window is not undone by the schedule 20 seconds later'
    # started by hand INSIDE the window, before any tick has seen it, and stopped: that Stop spends the round too
    app.set_source(s8, last_fired=None)
    app.start_relay(s8, auto=False)
    until(lambda: view(s8)['status'] == 'pulling', what='the pull by hand')
    r = app.stop_relay(s8, now=at(wd, 8, 30))
    assert 'รอบ 08:00' in r['note'] and 'จะไม่เริ่มเอง' in r['note'] and app.get_source(s8)['last_fired'] == slot(wd, 8), r
    until(lambda: s8 not in app.RELAY_RUN and not pulling(), what='the stop')
    app.relay_tick(at(wd, 8, 31))
    time.sleep(0.3)
    assert not app.RELAY_RUN, 'a Stop on a source inside its own window is not undone by the schedule'
    app.RESTREAM_PIN = ''
    app.relay_tick(at(wd, 9, 0))
    assert 'ตารางเวลาที่ตั้งไว้จะไม่เริ่ม' in app.WARNINGS.get('relayoff', ''), 'switched off with a schedule saved: said, not skipped in silence'
    app.RESTREAM_PIN = 'test-pin-abc123'
    app.relay_tick(at(wd, 11, 0))
    assert 'relayoff' not in app.WARNINGS and not app.RELAY_RUN
    app.delete_relay_source(s8)
    # ---- several times a day for one source ----
    body = {'name': 'เช้า-บ่าย', 'url': TP, 'keywords': ['ประชุมสภา'], 'at': '13:00, 08:00', 'days': [2], 'wait_minutes': 30}
    s9 = app.save_relay_source(body, now=at(2, 7, 0))
    assert s9['at'] == ['08:00', '13:00'] and s9['next'] == at(2, 8) and s9['note'] is None, s9
    s9 = s9['id']
    app.set_source(s9, last_fired=slot(2, 8))                    # the 08:00 round has started
    src9 = app.get_source(s9)
    assert not app.relay_due(src9, at(2, 8, 10)) and app.relay_next(src9, at(2, 8, 10)) == at(2, 13), 'each round fires once; the afternoon is next'
    assert app.relay_due(src9, at(2, 13, 5)) == slot(2, 13) and app.relay_next(src9, at(2, 13, 5)) == at(2, 13)
    assert app.relay_next({**src9, 'last_fired': slot(2, 13)}, at(2, 13, 5)) == at(9, 8), 'the next start shown is one that will happen'
    again = app.save_relay_source({**body, 'id': s9}, now=at(2, 8, 10))
    assert again['note'] is None and again['last_fired'] == slot(2, 8), 'saved again inside a window whose round already ran: nothing to say'
    late = app.save_relay_source({**body, 'id': s9, 'at': ['09:00', '13:00']}, now=at(2, 9, 10))
    assert '09:00' in late['note'] and late['last_fired'] == slot(2, 9) and late['next'] == at(2, 13), \
        'saved inside a window: only that round is spent, the afternoon still starts by itself'
    app.delete_relay_source(s9)
    plan()
    s18 = source(name='สองรอบ', at=['08:00', '13:00'], days=[wd], wait_minutes=60)
    app.relay_tick(at(wd, 8, 0))
    until(lambda: view(s18)['status'] == 'pulling', what='the morning round')
    assert app.get_source(s18)['last_fired'] == slot(wd, 8)
    end(s18)
    app.relay_tick(at(wd, 8, 30))
    time.sleep(0.2)
    assert not app.RELAY_RUN, 'the morning round has had its turn'
    app.relay_tick(at(wd, 13, 0))
    until(lambda: view(s18)['status'] == 'pulling' and view(s18)['by'] == 'schedule', what='the afternoon round of the same day')
    assert app.get_source(s18)['last_fired'] == slot(wd, 13) and len(pulls()) == 2
    assert app.stop_relay(s18, now=at(wd, 13, 10))['note'] is None, 'a Stop on a round the schedule started has nothing to add'
    until(lambda: s18 not in app.RELAY_RUN and not pulling(), what='the stop')
    # one at a time: a morning round still pulling when the afternoon's time comes IS the afternoon round
    app.set_source(s18, last_fired=None)
    plan()
    app.relay_tick(at(wd, 8, 0))
    until(lambda: view(s18)['status'] == 'pulling', what='the morning round')
    HOOK.clear()
    app.relay_tick(at(wd, 13, 0))
    until(lambda: any('รอบ 13:00' in m and 'จึงนับรอบที่ดึงอยู่เป็นรอบนี้' in m for m in HOOK), what='the notice at the afternoon time')
    assert app.get_source(s18)['last_fired'] == slot(wd, 13) and len(pulls()) == 1 and s18 in app.RELAY_RUN, 'nothing started over it'
    end(s18)
    app.delete_relay_source(s18)
    # two times exactly one wait apart: the first round's search, in its last seconds when the second time
    # comes, is not the second round - that one must still ask YouTube itself
    plan(find=[QUIET])
    s20 = source(name='ชิดกัน', at=['08:00', '09:00'], days=[wd], wait_minutes=60)
    app.relay_tick(at(wd, 8, 0))
    until(lambda: s20 in app.RELAY_RUN and asked('find') >= 1, what='the first round to be searching')
    HOOK.clear()
    app.relay_tick(at(wd, 9, 0))
    time.sleep(0.2)
    assert app.get_source(s20)['last_fired'] == slot(wd, 8) and not any('รอบ 09:00' in m for m in HOOK), \
        'a search with nothing on the stage is not counted as the next round'
    end(s20)
    plan()
    app.relay_tick(at(wd, 9, 1))
    until(lambda: view(s20)['status'] == 'pulling' and app.get_source(s20)['last_fired'] == slot(wd, 9), what='the second round, by itself')
    end(s20)
    app.delete_relay_source(s20)
    plan()
    s10 = source(name='ยาว', max_hours=0.5, repeat=True)
    t0 = time.time()            # a chain that began almost 24 h ago: this run gets what is left of them, not its own hours
    app.start_relay(s10, auto=False, chain=t0 - app.RELAY_REPEAT_MAX * app.RELAY_HOUR + 0.4)
    until(lambda: s10 not in app.RELAY_RUN and view(s10)['last'], timeout=8, what='the cut at the end of the chain')
    assert time.time() - t0 < 0.95, 'the chain ends 24 h after its first run began, not a whole max_hours later'
    time.sleep(0.3)
    assert s10 not in app.RELAY_RUN and 'ไม่ดึงใหม่เอง' in view(s10)['last']['text'], 'the end of the chain is said, not dressed as a routine cut'
    until(lambda: not pulling(), what='its pull to end')
    app.delete_relay_source(s10)
    fake = {'id': 'f' * 32, 'proc': object(), 'next_info': None, 'refreshing': True, 'stop': threading.Event(), 'tool': None}
    plan()
    app.relay_refresh(fake, V1, object())
    assert fake['next_info'] is None and fake['refreshing'] is True, 'URLs fetched for an ffmpeg that has ended are not swapped into its successor'
    app.relay_refresh(fake, V1, fake['proc'])
    assert fake['next_info']['urls']

    # ---- a relay that fails takes the outputs it started down with it, as the system's doing ----
    HOOK.clear()
    app.NOTIFY_SENT.clear()
    plan(pull=['air1.5', 'refuse'])
    s13 = source(name='ล้มกลางอากาศ', out=[da, db])
    app.start_relay(s13, auto=True)
    until(lambda: len(app.get_source(s13).get('out_started') or []) == 2, what='both outputs to be started by the relay')
    until(lambda: s13 not in app.RELAY_RUN, timeout=10, what='the relay to fail')
    assert view(s13)['last']['status'] == 'failed', view(s13)['last']
    until(lambda: dest(da)['status'] == 'stopped' and dest(db)['status'] == 'stopped', what='its outputs to be taken down')
    assert dest(da)['by'] == 'system' and 'ตัวดึงสัญญาณ (Relay) ล้มเหลว' in dest(da)['text'], dest(da)
    app.restream_state([STAGE])
    assert sum(k.startswith('rs:') and k.endswith(':end') for k in app.WARNINGS) == 2, 'and each stands in the yellow bar: not a planned stop'
    until(lambda: any('ล้มกลางอากาศ' in m and 'ล้มเหลว' in m for m in HOOK), what='the failure outside the page')
    # the same source fails again a moment later: inside the hold-off of its key, and still said
    plan(find=[BOT])
    app.save_relay_source({'id': s13, 'name': 'ล้มกลางอากาศ', 'url': TP, 'keywords': ['ประชุมสภา'], 'wait_minutes': 5})
    app.start_relay(s13, auto=False)
    until(lambda: s13 not in app.RELAY_RUN and view(s13)['last'], what='the second failure')
    until(lambda: sum('ล้มกลางอากาศ' in m and 'ล้มเหลว' in m for m in HOOK) == 2, what='the second failure outside the page too')
    # the webhook is down when a run fails: the alarm is owed, and goes out when the loop next works the bar out
    HOOK.clear()
    HOOK_OK[0] = False
    app.start_relay(s13, auto=False)
    until(lambda: s13 not in app.RELAY_RUN and view(s13)['last'], what='the third failure')
    until(lambda: f'relay:{s13}' not in app.NOTIFY_SENT, what='the undelivered alarm to be forgotten as sent')
    HOOK_OK[0] = True
    app.relay_loop_once(7)
    until(lambda: any('ล้มกลางอากาศ' in m and 'ล้มเหลว' in m for m in HOOK), what='the alarm once the webhook is back')
    app.delete_relay_source(s13)
    app.sync_warnings('rs:', {})

    # ---- the loop: the schedule every 10th turn, the alerts every 15th, with no page open ----
    ticks, real_tick = [], app.relay_tick
    app.relay_tick = lambda: ticks.append(1)
    app.relay_loop_once(0)
    app.relay_loop_once(1)
    assert ticks == [1], 'the schedule runs from the loop, on its own turns'

    def boom():
        raise OSError('sources.json')
    app.relay_tick = boom
    app.relay_loop_once(10)
    app.relay_tick = lambda: None
    app.relay_loop_once(11)
    assert 'ตารางเวลาอาจไม่ทำงาน' in app.WARNINGS.get('relayloop', ''), 'a schedule that could not run stays in the bar until it has run'
    app.relay_loop_once(20)
    assert 'relayloop' not in app.WARNINGS
    app.relay_tick = real_tick
    HOOK.clear()
    app.NOTIFY_SENT.clear()
    app.sync_warnings('rs:', {f'rs:{STAGE}:{da}': f'Restream {STAGE} → YouTube: ส่งไม่นิ่งมาตั้งแต่ 03:00'})
    until(lambda: any('ส่งไม่นิ่ง' in m for m in HOOK), what='the "not holding" alert')
    app.set_dest(STAGE, da, last={'status': 'failed', 'text': 'ปลายทางไม่รับ', 'at': time.time(), 'air': 0, 'by': None})
    app.relay_loop_once(7)          # nobody has the page open: the loop works the bar out
    until(lambda: any('ล้มเหลว' in m and 'ปลายทางไม่รับ' in m for m in HOOK), what='the output\'s end, after "not holding" on the same destination')
    app.set_dest(STAGE, da, last=None)
    app.restream_state([STAGE])
    # a warning that comes back inside the hold-off is sent when the hold-off is over, not never
    HOOK.clear()
    app.NOTIFY_SENT.clear()
    app.set_warning('rec:main', 'main: รับสัญญาณอยู่แต่ไม่ได้บันทึกบัฟเฟอร์')
    def rec():
        return sum('ไม่ได้บันทึกบัฟเฟอร์' in m for m in HOOK)
    until(lambda: rec() == 1, what='the first alert')
    app.set_warning('rec:main', None)
    app.set_warning('rec:main', 'main: รับสัญญาณอยู่แต่ไม่ได้บันทึกบัฟเฟอร์')
    app.warn_owed()
    time.sleep(0.2)
    assert rec() == 1, 'inside the hold-off: not yet'
    app.NOTIFY_SENT['rec:main'] -= app.NOTIFY_AGAIN + 1          # ten minutes later it still stands
    app.warn_owed()
    until(lambda: rec() == 2, what='the alert that was held back')
    app.set_warning('rec:main', None)

    # ---- a Stop that lands in a re-ask between two tries is a stop, not the third failure ----
    plan(pull=['air0.01', 'air0.01'], resolve=[resolved(), resolved(), {**resolved(), 'sleep': 0.6}])
    s19 = source(name='หยุดตอนถามซ้ำ')
    app.start_relay(s19, auto=False)
    until(lambda: asked('resolve') == 3 and app.RELAY_RUN[s19]['tool'] is not None, what='the third question to be in flight')
    app.stop_relay(s19)
    until(lambda: s19 not in app.RELAY_RUN, what='the stop')
    assert view(s19)['last']['status'] == 'stopped' and f'relay:{s19}' not in app.WARNINGS, view(s19)['last']
    app.delete_relay_source(s19)

    # ---- a Stop that lands in the last question of the wait is a stop, not "could not ask until the wait ran out" ----
    plan(find=[{'rc': 1, 'err': 'ERROR: [youtube] x: HTTP Error 429\n', 'sleep': 0.7}])
    s14 = source(name='หยุดตอนท้าย', wait_minutes=5)
    app.start_relay(s14, auto=False)
    time.sleep(1.15)                    # the wait (1 s here) is over and the second question is in flight
    assert asked('find') == 2 and app.RELAY_RUN[s14]['tool'] is not None, asked('find')
    app.stop_relay(s14)
    until(lambda: s14 not in app.RELAY_RUN, what='the stop')
    assert view(s14)['last']['status'] == 'stopped' and f'relay:{s14}' not in app.WARNINGS, view(s14)['last']
    app.delete_relay_source(s14)

    # ---- bounds ----
    plan(find=[QUIET])
    s15 = source(name='เพดาน', wait_minutes=30)
    t0 = time.time()
    app.start_relay(s15, auto=False, chain=t0 - app.RELAY_REPEAT_MAX * app.RELAY_HOUR + 0.4)
    until(lambda: s15 not in app.RELAY_RUN and view(s15)['last'], what='the search to end with the chain')
    assert time.time() - t0 < 2, 'a search does not run past the end of its chain (its own wait is 6 s here)'
    alive.touch()
    app.set_source(s15, running={'by': 'schedule', 'origin': 'schedule', 'fired_at': time.time() - 100, 'chain': time.time() - 100,
                                 'picture_at': None, 'deadline': None, 'video': None, 'out': []})
    app.resume_relays()
    assert s15 not in app.RELAY_RUN and 'หมดช่วงรอ' in view(s15)['last']['text'], 'a search whose wait ran out while the app was away is not taken up again'
    app.delete_relay_source(s15)
    app.RELAY_MISS_WINDOW = 0           # twenty missed segments, but spread over more than the window: not a dead source
    plan(pull=['allmiss0.1', 'hang'])
    s16 = source(name='ท่อนหายห่าง ๆ')
    app.start_relay(s16, auto=False)
    until(lambda: view(s16)['status'] == 'pulling', what='the pull')
    time.sleep(0.6)
    assert len(pulls()) == 1, 'misses outside the window do not kill the pull'
    end(s16)
    app.RELAY_MISS_WINDOW = 60
    app.delete_relay_source(s16)
    # a pull that holds for a moment and drops again, over and over: said, although each time it reads "pulling"
    app.RELAY_FLAP_WINDOW = 30
    plan(pull=['air0.4'])
    s17 = source(name='ติด ๆ ดับ ๆ')
    app.start_relay(s17, auto=False)
    until(lambda: f'relayflap:{s17}' in app.WARNINGS, timeout=10, what='the warning that the pull is not holding')
    assert s17 in app.RELAY_RUN and 'หลุด 4 ครั้ง' in app.WARNINGS[f'relayflap:{s17}']
    end(s17)
    assert f'relayflap:{s17}' not in app.WARNINGS
    app.RELAY_FLAP_WINDOW = 600
    app.delete_relay_source(s17)

    # ---- the yellow bar leaves the page ----
    HOOK.clear()
    app.NOTIFY_SENT.clear()
    HOOK_OK[0] = 'lark'
    assert app.notify_send('x') is False and 'NOTIFY_WEBHOOK' in app.WARNINGS.get('notify', ''), 'HTTP 200 with a refusal in its body is not a delivered message'
    assert HOOK_PATHS and all(x.endswith('?wait=true') for x in HOOK_PATHS), 'Discord is asked to answer with the stored message'
    app.set_warning('disk2', 'ดิสก์ใกล้เต็ม')              # its alert does not get out...
    until(lambda: 'disk2' not in app.NOTIFY_SENT, what='an alert that was not delivered to be forgotten as sent')
    HOOK_OK[0] = True
    app.set_warning('disk2', 'ดิสก์ใกล้เต็ม')              # ...so it goes again the next time the bar is worked out
    until(lambda: HOOK == ['⚠️ ดิสก์ใกล้เต็ม'], what='the alert, once it can be delivered')
    app.set_warning('disk2', None)
    HOOK.clear()
    app.NOTIFY_SENT.clear()
    app.set_warning('disk', 'พื้นที่ดิสก์เหลือ 3.0 GB')
    app.set_warning('disk', 'พื้นที่ดิสก์เหลือ 2.9 GB')     # the text changes every poll: one alert, not one per poll
    app.set_warning('disk', None)
    app.set_warning('disk', 'พื้นที่ดิสก์เหลือ 2.8 GB')     # back within the hold-off: not sent again
    until(lambda: len(HOOK) == 1, what='the alert')
    time.sleep(0.2)
    assert HOOK == ['⚠️ พื้นที่ดิสก์เหลือ 3.0 GB'], HOOK
    app.set_warning('disk', None)

    # ---- over HTTP: every command needs the PIN ----
    app.WEB_USER, app.WEB_PASSWORD = 'editor', 'x' * 16
    srv = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(path, body):
        h = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=10)
        h.request('POST', path, json.dumps(body), {'Content-Type': 'application/json',
                                                   'Authorization': 'Basic ' + base64.b64encode(b'editor:' + b'x' * 16).decode()})
        r = h.getresponse()
        return r.status, json.loads(r.read())

    pin = {'pin': 'test-pin-abc123'}
    assert post('/api/relay/pin', {'pin': 'wrong'})[0] == 403 and post('/api/relay/pin', pin) == (200, {'ok': True})
    assert post(f'/api/relay/{s4}/start', {})[0] == 403 and s4 not in app.RELAY_RUN, 'no PIN, no relay'
    assert post('/api/relay/link', {'url': TP})[0] == 403 and not app.RELAY_RUN, 'no PIN, no pasted link'
    plan()
    code, found = post(f'/api/relay/{s4}/find', pin)
    assert code == 200 and found['found'] and found['title'] == SITTING and found['height'] == 1080 and found['matches'] == 1, found
    assert asked('resolve') == 1 and not pulls(), 'the dry look asks YouTube exactly what a run would, and starts nothing'
    plan(find=[BOT])
    r = post(f'/api/relay/{s4}/find', pin)[1]
    assert r['found'] is False and r['unknown'] is True and 'not a bot' in r['text'], r
    plan()
    assert post(f'/api/relay/{s4}/start', {**pin, 'out': False})[0] == 200
    until(lambda: view(s4)['status'] == 'pulling', what='the pull')
    state = app.build_state()
    assert state['relay']['enabled'] and state['relay']['stage'] == STAGE and state['relay']['notify'] is True
    code, res = post(f'/api/relay/{s4}/stop', pin)
    assert code == 200 and res['ok'] and res['outputs'] == [], res
    end(s4)
    assert post(f'/api/relay/{s4}/stop', pin)[0] == 409 and post(f'/api/relay/{s4}/explode', pin)[0] == 400
    assert post(f'/api/relay/source/{s4}/delete', pin) == (200, {'ok': True}) and post(f'/api/relay/source/{s1}/delete', pin)[0] == 200
    assert app.relay_state(time.time())['sources'] == []
    srv.shutdown()
    hook.shutdown()
    print('test_relay: all checks passed')


if __name__ == '__main__':
    main()
