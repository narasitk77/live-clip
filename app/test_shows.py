"""Self-check for live sets ("ชุดไลฟ์"): several destinations of a stage started, captioned and stopped as one, by hand
or at times set ahead. Runs a fake ffmpeg and a fake MediaMTX: no network. Run: python test_shows.py"""
import base64, http.client, json, os, sys, tempfile, threading, time
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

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
app.SHOW_RETRY = 0
app.SHOW_LEAD = 0           # (backstage opening ahead of the start is checked on its own below)
READY, DELIVERING, BYTES = set(), set(), {}


def fake_paths():
    for name in DELIVERING:
        BYTES[name] = BYTES.get(name, 0) + 1000
    return {name: {'ready': True, 'bytesReceived': BYTES.get(name, 0), 'tracks': ['H264', 'MPEG-4 Audio']} for name in READY}


app.mediamtx_paths = fake_paths
threading.Thread(target=app.restream_watch_loop, daemon=True).start()
STAGE = 'main'
PLAN = {}


def plan(key, *steps):
    PLAN[key] = list(steps)
    (tmp / 'plan.json').write_text(json.dumps(PLAN))
    for f in list(tmp.glob(f'count-{key}')):
        f.unlink()


def until(cond, timeout=6, what=''):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.03)
    raise AssertionError(f'timed out waiting for: {what} (rows: {[(d["name"], d["status"], d.get("text")) for d in rows()]})')


def rows():
    return app.restream_state([STAGE])['stages'][STAGE]['dests']


def view(did):
    return next(d for d in rows() if d['id'] == did)


def show(sid):
    return next(x for x in app.restream_state([STAGE])['stages'][STAGE]['shows'] if x['id'] == sid)


def running(did):
    return (STAGE, did) in app.RESTREAM_RUN


def refused(fn, kind):
    try:
        fn()
    except kind as e:
        return str(e) or True
    return False


def bkk(t):
    return datetime.fromtimestamp(t, app.BKK).strftime('%Y-%m-%dT%H:%M')


def events():
    p = app.RESTREAM / f'{STAGE}.log'
    return p.read_text() if p.exists() else ''


def ticking(now, cond, what):
    """What the show loop does: a turn every SHOW_TICK (0 here), until the condition holds. A due start that hits a
    moment the stage cannot be asked is tried again on the next turn, as in production."""
    until(lambda: (app.show_tick(now), cond())[1], what=what)


def go(sid, known=None):
    """show_start by hand, as a person retries: the fake MediaMTX can answer "cannot tell" for a moment after the stage
    comes back (as the real one can); that refusal starts nothing and is said - a person presses again."""
    t0 = time.time()
    while True:
        try:
            return app.show_start(STAGE, sid, known)
        except ClipError as e:
            if 'MediaMTX' not in str(e) or time.time() - t0 > 4:
                raise
            time.sleep(0.05)


def settle(*ids):
    until(lambda: not any(running(i) for i in ids), what='every push to end')


def main():
    yt = app.save_restream_dest(STAGE, {'name': 'YouTube', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'key-yt'})['id']
    fb = app.save_restream_dest(STAGE, {'name': 'Facebook', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'key-fb'})['id']
    tk = app.save_restream_dest(STAGE, {'name': 'TikTok', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'key-tk'})['id']
    other = app.save_restream_dest('xstage', {'name': 'อีกเวที', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'key-x'})['id']
    now = time.time()

    # ---- saving: what a set must have, and what it may not ----
    assert 'ชื่อ' in refused(lambda: app.save_show(STAGE, {'dests': [yt]}), BadRequest)
    assert 'เลือกปลายทาง' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': []}), BadRequest)
    assert 'เลือกปลายทาง' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [other]}), BadRequest), 'another stage\'s destination'
    assert 'ผ่านไปแล้ว' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'start': bkk(now - 600)}), BadRequest)
    assert 'ผ่านไปแล้ว' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'end': bkk(now - 600)}), BadRequest)
    assert 'หลังเวลาเริ่ม' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'start': bkk(now + 7200), 'end': bkk(now + 3600)}), BadRequest)
    assert 'อ่านไม่ออก' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'start': 'พรุ่งนี้'}), BadRequest)
    assert 'ไบต์' in refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'caption': 'ก' * 2000}), BadRequest), '6000 bytes of Thai'
    v = app.save_show(STAGE, {'name': 'ข่าวเช้า', 'dests': [yt, fb, yt], 'title': 'ไลฟ์ <ข่าว> เช้า', 'caption': 'บรรทัดแรก\r\nบรรทัด <สอง>\x07'})
    sid = v['id']
    assert v['dests'] == [yt, fb] and v['title'] == 'ไลฟ์ ข่าว เช้า' and v['caption'] == 'บรรทัดแรก\nบรรทัด สอง' and v['state'] == 'idle', v
    assert app.SHOWS.exists() and show(sid)['name'] == 'ข่าวเช้า'
    assert 'ไม่พบชุดไลฟ์' in refused(lambda: app.save_show('xstage', {'id': sid, 'name': 'x', 'dests': [other]}), BadRequest), 'a set belongs to its stage'

    # ---- start by hand: every member at once; refused whole when the stage has no signal ----
    plan('key-yt', 'hang'); plan('key-fb', 'hang'); plan('key-tk', 'hang')
    assert 'ไม่มีสัญญาณ' in refused(lambda: app.show_start(STAGE, sid), ClipError)
    assert not running(yt) and not running(fb) and show(sid)['state'] == 'idle'
    READY.add(STAGE); DELIVERING.add(STAGE)
    got = go(sid, ['ytapi', 'fbapi'])
    assert got['ok'] and [r['ok'] for r in got['results']] == [True, True], got
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both members')
    assert show(sid)['state'] == 'backstage' and 'เข้า Backstage ทั้งชุด 2 ช่อง' in show(sid)['text'], show(sid)
    assert sum('ชุดไลฟ์ "ข่าวเช้า" กดเข้า Backstage' in e['text'] for e in app.rs_log(STAGE)) == 2, [e['text'] for e in app.rs_log(STAGE)][-4:]
    # backstage: every member pushed as held, under the set's caption (a key destination takes none)
    assert all(app.RESTREAM_RUN[(STAGE, i)]['meta'].get('hold') and app.RESTREAM_RUN[(STAGE, i)]['meta'].get('set') == sid for i in (yt, fb))
    assert 'caption' not in next(d for d in app.load_dests(STAGE) if d['id'] == yt), 'a key destination takes no caption from here'
    assert 'กำลังส่งอยู่แล้ว' in refused(lambda: app.show_start(STAGE, sid), ClipError)
    # while on air: only its name and end can change, and it cannot be deleted
    assert 'แก้ได้แค่' in refused(lambda: app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt]}), BadRequest)
    assert app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า 2', 'dests': [yt, fb], 'title': 'ไลฟ์ ข่าว เช้า',
                                 'caption': 'บรรทัดแรก\nบรรทัด สอง', 'end': bkk(time.time() + 3600)})['end_at']
    assert 'หยุดทั้งชุดก่อน' in refused(lambda: app.delete_show(STAGE, sid), ClipError)
    # in backstage the start time decides "Go Live by itself": a new one is refused, never dropped quietly
    assert 'แก้ได้แค่' in (refused(lambda: app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า 2', 'dests': [yt, fb], 'title': 'ไลฟ์ ข่าว เช้า',
                                                                'caption': 'บรรทัดแรก\nบรรทัด สอง', 'start': bkk(time.time() + 3600), 'golive': 'auto'}), BadRequest) or '')
    assert show(sid)['golive'] == 'manual' and show(sid)['start_at'] is None
    # a destination of a set on air cannot be taken into another set's start
    s2 = app.save_show(STAGE, {'name': 'อีกชุด', 'dests': [fb, tk]})['id']
    assert 'กำลังส่งอยู่นอกชุด' in refused(lambda: app.show_start(STAGE, s2), ClipError) and not running(tk)
    app.show_tick()
    assert show(sid)['state'] == 'backstage', 'nothing ended: nothing stops (and a set that goes live by hand stays in backstage)'
    # ---- Go Live: every member at once (key destinations are out already: their platform decides) ----
    assert 'ไม่ได้ส่งอยู่' in (refused(lambda: app.show_golive(STAGE, s2), ClipError) or '') or 'Backstage' in (refused(lambda: app.show_golive(STAGE, s2), ClipError) or '')
    got = app.show_golive(STAGE, sid)
    assert got['ok'] and show(sid)['state'] == 'live' and sorted(show(sid)['went']) == sorted([yt, fb]) and 'ออกอากาศทั้งชุดแล้ว' in got['text'], got
    assert app.show_golive(STAGE, sid)['text'] == 'ออกอากาศครบทุกช่องแล้ว'

    # ---- stop together: Stop on ONE member's row stops the other ----
    app.stop_restream(STAGE, [yt])
    app.show_tick()
    settle(yt, fb)
    v = view(fb)
    assert v['status'] == 'stopped' and v['by'] == 'show' and 'หยุดพร้อมกันทั้งชุด' in v['text'] and '"YouTube"' in v['text'], v
    x = show(sid)
    assert x['state'] == 'idle' and 'เพราะ "YouTube"' in x['text'], x
    assert not [k for k in app.WARNINGS if k.startswith(f'rs:{STAGE}:{fb}')], 'a planned stop raises no yellow bar'

    # ---- stop together: a member that FAILS for good stops the rest (a reconnect does not) ----
    plan('key-yt', 'air0.3', 'hang')
    go(sid)
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both members')
    until(lambda: view(yt).get('retries'), what='a drop on YouTube')
    app.show_tick()
    assert show(sid)['state'] == 'backstage' and running(fb), 'a drop that reconnects is not an end'
    plan('key-fb', 'refuse')
    [r['proc'] for k, r in app.RESTREAM_RUN.items() if k == (STAGE, fb)][0].kill()
    until(lambda: not running(fb), timeout=8, what='Facebook to give up')
    app.show_tick()
    settle(yt, fb)
    assert view(fb)['status'] == 'failed' and view(yt)['by'] == 'show' and 'ล้มเหลว' in show(sid)['text'], (view(yt), show(sid))

    # ---- the set's own Stop: all at once, said as a person's stop ----
    plan('key-yt', 'hang'); plan('key-fb', 'hang')
    go(sid)
    until(lambda: running(yt) and running(fb), what='both members')
    assert 'ไม่ได้ส่งอยู่' in refused(lambda: app.show_stop(STAGE, s2), ClipError)
    app.show_stop(STAGE, sid)
    app.show_tick()
    settle(yt, fb)
    assert view(yt)['by'] == 'user' and view(fb)['by'] == 'user' and 'กดหยุดทั้งชุด' in view(fb)['text'], (view(yt), view(fb))
    assert 'กดหยุดทั้งชุด' in show(sid)['text'] and 'หยุดพร้อมกัน' not in show(sid)['text'], 'its own stop is not read as "one of them ended"'
    # a set mid-start holds its destinations before any of them sends: another set sharing one is refused, not merged;
    # and it cannot be edited meanwhile (a member taken out would go on outside any set)
    app.SHOW_STARTING.add(sid)
    try:
        assert 'อีกชุด' in (refused(lambda: app.show_start(STAGE, s2), ClipError) or '') and not running(fb) and not running(tk)
        assert 'กำลังเริ่ม' in (refused(lambda: app.save_show(STAGE, {'id': sid, 'name': 'x', 'dests': [yt]}), ClipError) or '')
    finally:
        app.SHOW_STARTING.discard(sid)
    # ... and when shows.json cannot be written (disk full): every member still stops (the set is written on a later turn)
    go(sid)
    until(lambda: running(yt) and running(fb), what='both members')
    real_save = app.save_shows

    def full(items):
        raise OSError(28, 'No space left on device')
    app.save_shows = full
    try:
        refused(lambda: app.show_stop(STAGE, sid), OSError)
        settle(yt, fb)
    finally:
        app.save_shows = real_save
    app.show_tick()
    assert show(sid)['state'] == 'idle', show(sid)
    # Restream switched off (no RESTREAM_PIN): a set starts nothing - nothing on the page could stop it
    real_pin, app.RESTREAM_PIN = app.RESTREAM_PIN, ''
    try:
        assert 'RESTREAM_PIN' in (refused(lambda: app.show_start(STAGE, sid), ClipError) or '') and not running(yt)
    finally:
        app.RESTREAM_PIN = real_pin
    # the uplink cannot take the whole set: refused whole, before anything goes up
    keep_max, app.RESTREAM_MAX = app.RESTREAM_MAX, 1
    try:
        assert 'ว่างอีก 1 ช่อง' in (refused(lambda: app.show_start(STAGE, sid), ClipError) or '') and not running(yt)
    finally:
        app.RESTREAM_MAX = keep_max

    # ---- a start that cannot take every member: the ones that started are stopped again ----
    rogue = app.save_restream_dest(STAGE, {'name': 'อีกตัวบนคีย์เดียวกัน', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'key-fb'})['id']
    app.start_restream(STAGE, [rogue])
    until(lambda: running(rogue), what='the other push on the same key')
    got = go(sid)
    assert not got['ok'] and 'ไม่ได้เริ่มทั้งชุด' in got['text'] and 'Facebook' in got['text'], got
    settle(yt)
    assert view(yt)['by'] == 'show' and show(sid)['state'] == 'idle' and running(rogue), (view(yt), show(sid))
    app.stop_restream(STAGE, [rogue])
    settle(rogue)
    app.delete_restream_dest(STAGE, rogue)

    # ---- the title and caption go onto the API members before they start (a key destination keeps its own); a member
    # that cannot start at all (here: YouTube not connected) fails, and the rest stop with it ----
    dests = app.load_dests(STAGE)
    api = {'id': 'a' * 32, 'name': 'YouTube API', 'kind': 'ytapi', 'privacy': 'private', 'channel': 'UCx', 'title': 'เดิม'}
    app.save_dests(STAGE, dests + [api])
    s3 = app.save_show(STAGE, {'name': 'สองช่อง', 'dests': [api['id'], yt], 'title': 'ไลฟ์ทดสอบ', 'caption': 'แคปชั่น\nสองบรรทัด'})['id']
    seen, real_yt = [], app.yt_dest
    app.yt_dest = lambda stage, d, run: (seen.append((d.get('title'), d.get('caption'))), real_yt(stage, d, run))[1]
    app.show_start(STAGE, s3, ['ytapi', 'fbapi'])
    until(lambda: seen, what='the API member to make its live')
    app.yt_dest = real_yt
    assert seen[0] == ('ไลฟ์ทดสอบ', 'แคปชั่น\nสองบรรทัด'), seen
    d = next(x for x in app.load_dests(STAGE) if x['id'] == api['id'])
    assert d['title'] == 'เดิม' and 'caption' not in d, ('the destination keeps its own title, and takes no caption', d)
    until(lambda: not running(api['id']), what='the API member to fail')
    app.show_tick()
    settle(yt)
    assert view(api['id'])['status'] == 'failed' and view(yt)['by'] == 'show' and 'YouTube API' in show(s3)['text'], (view(yt), show(s3))
    app.delete_show(STAGE, s3)
    app.save_dests(STAGE, [x for x in app.load_dests(STAGE) if x['id'] != api['id']])

    # ---- something unforeseen after the members started (here: the set's own write fails): none of them goes on
    # outside the set, with no end time and no "stop together" ----
    real_set = app.set_show

    def broken(sid_, **f):
        if f.get('live'):
            raise OSError(5, 'Input/output error')
        return real_set(sid_, **f)
    app.set_show = broken
    try:
        assert refused(lambda: go(sid), OSError)
    finally:
        app.set_show = real_set
    settle(yt, fb)
    assert view(yt)['by'] == 'show' and 'เริ่มชุด' in view(yt)['text'] and show(sid)['state'] == 'idle', (view(yt), show(sid))

    # ---- the clock: start and end at the times set, with nobody pressing anything ----
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 120), 'end': bkk(t0 + 600)})
    assert x['state'] == 'scheduled', x
    start, end = x['start_at'], x['end_at']
    app.show_tick(start - 1)
    assert not running(yt) and show(sid)['state'] == 'scheduled'
    t_tick = time.time()
    ticking(start + 1, lambda: running(yt) and running(fb), 'the scheduled start')
    x = show(sid)
    assert x['state'] == 'backstage' and 'ตามเวลาที่ตั้งไว้' in x['text'], x
    # nobody pressed anything: the event log says the set's start time started it, not "pressed"
    started = [e['text'] for e in app.rs_log(STAGE) if e['at'] >= t_tick and 'เริ่มส่ง' in e['text']]
    assert started and all('ตามเวลาที่ตั้งไว้' in t and 'กด' not in t for t in started), started
    app.show_tick(start + 5)
    assert running(yt), 'started once: a later tick does not start or stop it'
    app.show_tick(end + 1)
    settle(yt, fb)
    assert view(yt)['by'] == 'show' and 'ถึงเวลาจบ' in view(yt)['text'] and show(sid)['state'] == 'idle', view(yt)
    app.show_tick(end + 30)
    assert not running(yt), 'fired once: it does not start again'
    app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า (แก้ชื่อ)', 'dests': [yt, fb], 'start': bkk(start), 'end': bkk(end)})
    app.show_tick(end - 10)
    assert not running(yt) and show(sid)['state'] == 'idle', 'saved again with the same start: not a new round'

    # ---- started by hand before its start time: when the time comes it counts as that round. A Stop after it is not
    # undone by the schedule, and an end at the end time is not reported as "did not start" ----
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 180), 'end': bkk(t0 + 1200)})
    go(sid)
    until(lambda: running(yt) and running(fb), what='the hand start')
    app.show_tick(x['start_at'] + 1)
    assert running(yt) and next(y for y in app.load_shows() if y['id'] == sid)['fired'], 'its time came while on air: this run is that round'
    app.show_stop(STAGE, sid)
    settle(yt, fb)
    app.show_tick(x['start_at'] + 20)
    assert not running(yt) and not running(fb), 'a Stop after its time is not undone by the schedule'
    app.show_tick(x['end_at'] + 5)
    assert 'ไม่ได้เริ่ม' not in show(sid)['text'] and f'show:{sid}' not in app.WARNINGS, show(sid)
    # a set whose end time has passed does not start (it would be cut on the next turn, lives made for nothing)
    app.set_show(sid, end_at=time.time() - 5)
    assert 'ผ่านไปแล้ว' in (refused(lambda: app.show_start(STAGE, sid), BadRequest) or '') and not running(yt)

    # ---- a start time that comes while the stage has no signal: waits, said once; starts when the signal comes ----
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 240), 'end': bkk(t0 + 900)})
    start = x['start_at']
    READY.discard(STAGE); DELIVERING.discard(STAGE)
    n = events().count('ยังเข้าไม่ได้')
    app.show_tick(start + 1)
    app.show_tick(start + 2)
    x = show(sid)
    raw = next(y for y in app.load_shows() if y['id'] == sid)
    assert app.show_state(raw, start + 2) == 'waiting' and 'ไม่มีสัญญาณ' in x['text'], x       # (the page's state uses the real clock)
    assert events().count('ยังเข้าไม่ได้') == n + 1, ('said once, not on every try', events()[-300:])
    assert f'show:{sid}' in app.WARNINGS, 'said in the yellow bar too: nobody may be watching'
    for i in range(6):      # the sender reconnecting: "no signal" and "no picture" by turns - the log says it once a round
        (READY.add if i % 2 == 0 else READY.discard)(STAGE)
        app.show_tick(start + 3 + i)
    READY.discard(STAGE)
    assert events().count('ยังเข้าไม่ได้') == n + 1, events()[-400:]
    # an edit while it waits clears the bar - and a reason that still holds puts it back on the next try
    app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า (แก้)', 'dests': [yt, fb], 'start': bkk(start), 'end': bkk(x['end_at'])})
    assert f'show:{sid}' not in app.WARNINGS
    app.show_tick(start + 12)
    assert f'show:{sid}' in app.WARNINGS, 'still cannot start: said again'
    READY.add(STAGE); DELIVERING.add(STAGE)
    ticking(start + 30, lambda: running(yt) and running(fb), 'the start once the signal came')
    assert show(sid)['state'] == 'backstage' and f'show:{sid}' not in app.WARNINGS
    app.show_stop(STAGE, sid)
    settle(yt, fb)
    # a hand start while it waits takes the "still cannot start" bar away and counts as the round
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 300), 'end': bkk(t0 + 1500)})
    READY.discard(STAGE); DELIVERING.discard(STAGE)
    app.show_tick(x['start_at'] + 1)
    assert f'show:{sid}' in app.WARNINGS
    READY.add(STAGE); DELIVERING.add(STAGE)
    app.set_show(sid, start_at=time.time() - 30)        # (its time has come for real: the hand start sees it)
    go(sid)
    until(lambda: running(yt) and running(fb), what='the hand start')
    raw = next(y for y in app.load_shows() if y['id'] == sid)
    assert f'show:{sid}' not in app.WARNINGS and raw['fired'] and not raw['waited'], raw
    app.show_stop(STAGE, sid)
    settle(yt, fb)
    # ... and one whose stage never comes before its end: not started, said - as a new alert, not held back by the
    # "still waiting" one sent moments before
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 360), 'end': bkk(t0 + 600)})
    READY.discard(STAGE); DELIVERING.discard(STAGE)
    app.show_tick(x['start_at'] + 1)
    app.NOTIFY_SENT[f'show:{sid}'] = 'marker'      # the "still waiting" bar went out a moment ago
    app.show_tick(x['end_at'] + 1)
    x = show(sid)
    assert x['state'] == 'idle' and 'ไม่ได้เริ่มตามเวลา' in x['text'] and 'ไม่มีสัญญาณ' in x['text'] and not running(yt), x
    assert 'ไม่ได้เริ่มตามเวลา' in app.WARNINGS.get(f'show:{sid}', '')
    assert app.NOTIFY_SENT.get(f'show:{sid}') != 'marker', 'its own alert: the waiting one does not hold it back'
    # ... and one that comes while the uplink is full: nothing goes up and down again; it waits, and starts when a slot frees
    READY.add(STAGE); DELIVERING.add(STAGE)
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 420), 'end': bkk(t0 + 1800)})
    keep_max, app.RESTREAM_MAX = app.RESTREAM_MAX, 1
    app.show_tick(x['start_at'] + 1)
    assert not running(yt) and not running(fb) and 'ว่างอีก' in show(sid)['text'] and not next(y for y in app.load_shows() if y['id'] == sid)['fired']
    app.RESTREAM_MAX = keep_max
    ticking(x['start_at'] + 20, lambda: running(yt) and running(fb), 'the start once the uplink has room')
    app.show_stop(STAGE, sid)
    settle(yt, fb)
    READY.discard(STAGE); DELIVERING.discard(STAGE)
    # ... and a start time with no end time gives up after SHOW_WAIT
    t0 = time.time()
    x = app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, fb], 'start': bkk(t0 + 480)})
    app.show_tick(x['start_at'] + app.SHOW_WAIT + 1)
    assert show(sid)['state'] == 'idle' and 'ช่วงรอ' in show(sid)['text'], show(sid)
    READY.add(STAGE); DELIVERING.add(STAGE)

    # ---- a set on air whose members are not sending (an app restart they did not come back from): ended, said ----
    app.set_show(sid, live=True, started_at=time.time())
    app.show_tick()
    x = show(sid)
    assert x['state'] == 'idle' and 'ไม่ได้ส่งอยู่' in x['text'], x
    # ... and one whose member was deleted
    app.save_show(STAGE, {'id': sid, 'name': 'ข่าวเช้า', 'dests': [yt, tk]})
    app.delete_restream_dest(STAGE, tk)
    x = show(sid)
    assert x['missing'] == [tk] and 'ถูกลบไปแล้ว' in refused(lambda: app.show_start(STAGE, sid), BadRequest), x

    # ---- the clock reads each set as it is when it gets to it: another set's start takes a moment, and a set postponed
    # meanwhile must not start at its old time ----
    t0 = time.time()
    a = app.save_show('xstage', {'name': 'อีกเวที', 'dests': [other], 'start': bkk(t0 + 540)})
    b = app.save_show(STAGE, {'name': 'เลื่อน', 'dests': [yt, fb], 'start': bkk(t0 + 540)})
    real_start = app.show_start

    def meanwhile(stage, s, known=None, by='user'):
        if s == a['id']:
            app.save_show(STAGE, {'id': b['id'], 'name': 'เลื่อน', 'dests': [yt, fb], 'start': bkk(t0 + 3600)})
        return real_start(stage, s, known, by)
    app.show_start = meanwhile
    try:
        app.show_tick(a['start_at'] + 1)
    finally:
        app.show_start = real_start
    assert not running(yt) and not running(fb) and show(b['id'])['state'] == 'scheduled', show(b['id'])
    app.delete_show('xstage', a['id'])
    app.delete_show(STAGE, b['id'])
    app.set_warning(f'show:{a["id"]}', None)

    # ---- backstage, then Go Live: refused whole while a member is not through to its platform ----
    READY.add(STAGE); DELIVERING.add(STAGE)
    plan('key-yt', 'hang'); plan('key-fb', 'slow')
    gx = app.save_show(STAGE, {'name': 'Go Live', 'dests': [yt, fb]})['id']
    go(gx)
    until(lambda: view(yt)['status'] == 'streaming', what='YouTube in backstage')
    assert 'ยังไม่พร้อม Go Live' in (refused(lambda: app.show_golive(STAGE, gx), ClipError) or '') and show(gx)['state'] == 'backstage'
    assert not show(gx)['went'], 'nothing went on air: refused whole'
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    plan('key-fb', 'hang')
    # one that fails on the way is said, the others stay on air, and Go Live again tries only what is left
    go(gx)
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
    # the page sees each member's readiness, asked again every few seconds while one is not in yet
    until(lambda: (app.show_tick(), set(show(gx)['ready']) == {yt, fb} and all(v['ok'] for v in show(gx)['ready'].values()))[1],
          timeout=12, what='every member shown ready')
    assert show(gx)['state'] == 'backstage', 'it goes live by hand: readiness alone does not put it on air'
    real_member, real_ready, real_go = app.show_member, app.yt_ready, app.yt_golive
    calls = []
    app.show_member = lambda stage, i: ({**real_member(stage, i), 'kind': 'ytapi'} if i == fb else real_member(stage, i))
    app.yt_ready = lambda d: (True, 'ok')

    def flaky(stage, d, sent=lambda: None):
        calls.append(d['id'])
        if len(calls) <= 2:
            raise app.YTError('YouTube ตอบ 503 (backendError)')
        return 'ออกอากาศบน YouTube แล้ว'
    app.yt_golive = flaky
    try:
        got = app.show_golive(STAGE, gx)
        assert not got['ok'] and show(gx)['state'] == 'live' and show(gx)['went'] == [yt] and 'กด Go Live อีกครั้ง' in got['text'], got
        assert f'show:{gx}' in app.WARNINGS, 'a member that did not go on air is said in the yellow bar'
        got = app.show_golive(STAGE, gx)        # the one left fails again: the line is the set's, and one IS on air
        assert not got['ok'] and 'ยังไม่มีช่องไหน' not in got['text'] and 'ออกอากาศ 1 จาก 2 ช่อง' in got['text'], got['text']
        got = app.show_golive(STAGE, gx)
        assert got['ok'] and calls == [fb, fb, fb] and sorted(show(gx)['went']) == sorted([yt, fb]), (got, calls)
    finally:
        app.show_member, app.yt_ready, app.yt_golive = real_member, real_ready, real_go
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    go(gx)
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
    calls = []
    app.show_member = lambda stage, i: ({**real_member(stage, i), 'kind': 'ytapi'} if i == yt else
                                        {**real_member(stage, i), 'kind': 'fbapi', 'privacy': 'unpublished'} if i == fb else real_member(stage, i))
    real_fbr, real_fbg = app.fb_ready, app.fb_golive
    app.yt_ready = app.fb_ready = lambda d: (True, 'ok')
    app.fb_golive = lambda stage, d, sent=lambda: None: app.FB_REHEARSAL

    def flaky3(stage, d, sent=lambda: None):
        calls.append(d['id'])
        if len(calls) == 1:
            raise app.YTError('YouTube ตอบ 403 (quotaExceeded)')
        return 'ออกอากาศบน YouTube แล้ว'
    app.yt_golive = flaky3
    try:
        got = app.show_golive(STAGE, gx)
        assert not got['ok'] and show(gx)['went'] == [fb] and show(gx)['rehearsed'] == [fb], (got, show(gx))
        app.SHOW_READY.pop(gx, None)        # the readiness the page reads calls the rehearsal a rehearsal, not "on air"
        app.show_tick_backstage(next(y for y in app.load_shows() if y['id'] == gx), time.time())
        assert app.SHOW_READY[gx][fb]['why'].startswith('ซ้อม'), app.SHOW_READY[gx]
        assert 'ยังไม่มีช่องไหนออกอากาศจริง' in got['text'] and 'ซ้อม' in got['text'], got['text']
        got = app.show_golive(STAGE, gx)
        assert got['ok'] and 'ทั้งชุด' not in got['text'] and 'ออกอากาศ 1 จาก 2 ช่อง' in got['text'] and 'ซ้อม' in got['text'], got['text']
        assert 'ซ้อม' in app.show_golive(STAGE, gx)['text'], 'all through, one a rehearsal: not "every member on air"'
    finally:
        app.show_member, app.yt_ready, app.yt_golive, app.fb_ready, app.fb_golive = real_member, real_ready, real_go, real_fbr, real_fbg
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    # a member YouTube took but has not shown live stays "waiting" in a later press's line - never "the whole set"
    go(gx)
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
    calls = []
    app.show_member = lambda stage, i: ({**real_member(stage, i), 'kind': 'ytapi'} if i in (yt, fb) else real_member(stage, i))
    app.yt_ready = lambda d: (True, 'ok')

    def flaky4(stage, d, sent=lambda: None):
        calls.append(d['id'])
        if d['id'] == yt:
            return app.YT_UNCONFIRMED + ' ภายใน 20 วินาที (สถานะ liveStarting)'
        if calls.count(fb) == 1:
            raise app.YTError('YouTube ตอบ 403 (errorStreamInactive)')
        return 'ออกอากาศบน YouTube แล้ว'
    app.yt_golive = flaky4
    try:
        got = app.show_golive(STAGE, gx)
        assert not got['ok'] and show(gx)['went'] == [yt] and 'รอ YouTube ยืนยัน' in got['text'], (got, show(gx))
        got = app.show_golive(STAGE, gx)
        assert got['ok'] and 'ทั้งชุด' not in got['text'] and 'รอ YouTube ยืนยัน' in got['text'], got['text']
    finally:
        app.show_member, app.yt_ready, app.yt_golive = real_member, real_ready, real_go
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    assert not (app.WARNINGS.get(f'show:{gx}') or '').count('รอ YouTube ยืนยัน'), 'over with the round'
    assert go(gx) and not show(gx)['rehearsed'], 'a new round forgets the last one\'s rehearsals'
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
    # the set is left while a transition went out and no answer came: it may be on air with no push behind it - the
    # round counts as used (its sync hands what aired to the repair), not "nothing aired"
    app.show_member = lambda stage, i: ({**real_member(stage, i), 'kind': 'ytapi'} if i in (yt, fb) else real_member(stage, i))
    app.yt_ready = lambda d: (True, 'ok')

    def hang(stage, d, sent=lambda: None):
        if d['id'] == yt:
            raise app.YTError('YouTube ตอบ 403 (quotaExceeded)')
        sent()
        app.show_stop(STAGE, gx)
        raise app.YTNoAnswer('YouTube ไม่ตอบภายในเวลา')
    app.yt_golive = hang
    try:
        got = app.show_golive(STAGE, gx)
    finally:
        app.show_member, app.yt_ready, app.yt_golive = real_member, real_ready, real_go
    raw = next(y for y in app.load_shows() if y['id'] == gx)
    assert 'ชุดถูกหยุดระหว่าง Go Live' in got['text'] and raw.get('consumed'), (got['text'], raw)
    app.set_show(gx, consumed=False)
    settle(yt, fb)
    # one Go Live at a time (a second click, or the schedule with a click)
    app.SHOW_GOING.add(gx)
    try:
        assert 'กำลัง Go Live' in (refused(lambda: app.show_golive(STAGE, gx), ClipError) or '')
    finally:
        app.SHOW_GOING.discard(gx)
    # backstage never opens while what is made ahead is being written (it would make a second broadcast, another link)
    app.SHOW_SYNCING.add(gx)
    try:
        assert 'รอสักครู่' in (refused(lambda: app.show_start(STAGE, gx), ClipError) or '')
    finally:
        app.SHOW_SYNCING.discard(gx)
    # the platforms are asked off the loop: a slow answer never holds back stop-together and end times
    go(gx)
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
    real_member2, real_ready2 = app.show_member, app.yt_ready
    app.show_member = lambda stage, i: ({**real_member2(stage, i), 'kind': 'ytapi'} if i == fb else real_member2(stage, i))
    app.yt_ready = lambda d: (time.sleep(3), (True, 'ok'))[1]
    app.SHOW_READY.pop(gx, None)
    try:
        t1 = time.time()
        app.show_tick()
        assert time.time() - t1 < 1.5, f'the loop waited {time.time() - t1:.1f} s on a platform'
        time.sleep(3.5)
    finally:
        app.show_member, app.yt_ready = real_member2, real_ready2
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    # ---- goes live by itself: once every member is through, and its start time (if any) has come ----
    app.save_show(STAGE, {'id': gx, 'name': 'Go Live', 'dests': [yt, fb], 'golive': 'auto'})
    go(gx)
    ticking(time.time(), lambda: show(gx)['state'] == 'live', 'Go Live by itself once ready')
    assert sorted(show(gx)['went']) == sorted([yt, fb])
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    # a set that goes live by itself tries again, by itself, a member that failed on the way - said once, not every try
    calls = []
    app.show_member = lambda stage, i: ({**real_member(stage, i), 'kind': 'ytapi'} if i == fb else real_member(stage, i))
    app.yt_ready = lambda d: (True, 'ok')

    def flaky2(stage, d, sent=lambda: None):
        calls.append(d['id'])
        if len(calls) <= 2:
            raise app.YTError('YouTube ตอบ 503 (backendError)')
        return 'ออกอากาศบน YouTube แล้ว'
    app.yt_golive = flaky2
    try:
        go(gx)
        until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
        n_ev = events().count('Go Live ไม่สำเร็จ')
        ticking(time.time(), lambda: sorted(show(gx)['went']) == sorted([yt, fb]), 'the failed member tried again by itself')
        assert len(calls) == 3 and events().count('Go Live ไม่สำเร็จ') == n_ev + 1, (calls, events().count('Go Live ไม่สำเร็จ') - n_ev)
    finally:
        app.show_member, app.yt_ready, app.yt_golive = real_member, real_ready, real_go
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    t0 = time.time()
    x = app.save_show(STAGE, {'id': gx, 'name': 'Go Live', 'dests': [yt, fb], 'golive': 'auto', 'start': bkk(t0 + 660)})
    go(gx)                                      # backstage opened by hand, well before the start
    until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
    app.show_tick(x['start_at'] - 30)
    assert show(gx)['state'] == 'backstage', 'not before its start time'
    ticking(x['start_at'] + 1, lambda: show(gx)['state'] == 'live', 'Go Live at the start time')
    app.show_stop(STAGE, gx)
    settle(yt, fb)
    # ---- a start time opens backstage SHOW_LEAD before it, so the show can go live on the minute ----
    app.SHOW_LEAD = 300
    try:
        t0 = time.time()
        x = app.save_show(STAGE, {'id': gx, 'name': 'Go Live', 'dests': [yt, fb], 'golive': 'auto', 'start': bkk(t0 + 1500)})
        st_ = x['start_at']
        app.show_tick(st_ - 301)
        assert not running(yt) and app.show_state(next(y for y in app.load_shows() if y['id'] == gx), st_ - 301) == 'scheduled'
        assert app.show_state(next(y for y in app.load_shows() if y['id'] == gx), st_ - 299) == 'waiting'
        ticking(st_ - 299, lambda: running(yt) and running(fb), 'backstage opened ahead of the start')
        until(lambda: view(yt)['status'] == 'streaming' and view(fb)['status'] == 'streaming', what='both in backstage')
        app.show_tick(st_ - 10)
        assert show(gx)['state'] == 'backstage', 'in backstage until the start'
        ticking(st_ + 1, lambda: show(gx)['state'] == 'live', 'on air at the start')
        app.show_stop(STAGE, gx)
        settle(yt, fb)
    finally:
        app.SHOW_LEAD = 0
    # ---- a member's own title and caption, where the set gives one ----
    dests = app.load_dests(STAGE)
    api = {'id': 'b' * 32, 'name': 'YouTube API 2', 'kind': 'ytapi', 'privacy': 'private', 'channel': 'UCx', 'title': 'เดิม'}
    app.save_dests(STAGE, dests + [api])
    v = app.save_show(STAGE, {'id': gx, 'name': 'แยกช่อง', 'dests': [api['id'], yt], 'title': 'ชื่อกลาง', 'caption': 'แคปชั่นกลาง',
                              'per': {api['id']: {'title': 'ชื่อของ YouTube', 'caption': 'แคปชั่นของ YouTube'}, 'f' * 32: {'title': 'ไม่ใช่สมาชิก'}}})
    assert v['per'] == {api['id']: {'title': 'ชื่อของ YouTube', 'caption': 'แคปชั่นของ YouTube'}}, v['per']
    seen, real_yt = [], app.yt_dest
    app.yt_dest = lambda stage, d, run: (seen.append((d.get('title'), d.get('caption'), d.get('hold'), d.get('set'))), real_yt(stage, d, run))[1]
    try:
        go(gx)
        until(lambda: seen, what='the API member to make its live')
    finally:
        app.yt_dest = real_yt
    assert seen[0] == ('ชื่อของ YouTube', 'แคปชั่นของ YouTube', True, gx), seen
    assert app.RESTREAM_RUN.get((STAGE, yt)) is None or app.RESTREAM_RUN[(STAGE, yt)]['meta']['caption'] == 'แคปชั่นกลาง'
    until(lambda: not running(api['id']), what='the API member to fail (not connected here)')
    app.show_tick()
    settle(yt)
    app.delete_show(STAGE, gx)
    app.save_dests(STAGE, [y for y in app.load_dests(STAGE) if y['id'] != api['id']])
    # saving: what is checked about the new settings
    assert 'manual หรือ auto' in (refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'golive': 'soon'}), BadRequest) or '')
    assert 'ต้องตั้งเวลาเริ่ม' in (refused(lambda: app.save_show(STAGE, {'name': 'x', 'dests': [yt], 'ahead': True}), BadRequest) or '')

    # ---- the file cannot be read: said, never "no sets" ----
    good = app.SHOWS.read_text()
    app.SHOWS.write_text('{broken')
    app.show_tick()
    st = app.restream_state([STAGE])
    assert 'shows' in app.WARNINGS and st['show_error'] and st['stages'][STAGE]['dests'], st['show_error']
    app.SHOWS.write_text(good)
    app.show_tick()
    assert 'shows' not in app.WARNINGS and app.restream_state([STAGE])['show_error'] is None

    # ---- over HTTP: the PIN, like every Restream action ----
    app.WEB_USER, app.WEB_PASSWORD = 'editor', 'x' * 16
    srv = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(path, body):
        h = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=15)
        h.request('POST', path, json.dumps(body), {'Content-Type': 'application/json',
                  'Authorization': 'Basic ' + base64.b64encode(b'editor:' + b'x' * 16).decode()})
        r = h.getresponse()
        got = r.status, json.loads(r.read() or b'{}')
        h.close()
        return got

    assert post(f'/api/restream/{STAGE}/show', {'name': 'x', 'dests': [yt]})[0] == 403, 'no PIN, no set'
    code, v = post(f'/api/restream/{STAGE}/show', {'name': 'ทาง HTTP', 'dests': [yt, fb], 'pin': app.RESTREAM_PIN})
    assert code == 200 and v['dests'] == [yt, fb], (code, v)
    code, got = post(f'/api/restream/{STAGE}/show/{v["id"]}/start', {'kinds': ['ytapi', 'fbapi'], 'pin': app.RESTREAM_PIN})
    assert code == 200 and got['ok'], (code, got)
    until(lambda: running(yt) and running(fb), what='the start over HTTP')
    assert post(f'/api/restream/{STAGE}/show/{v["id"]}/delete', {'pin': app.RESTREAM_PIN})[0] == 409, 'not while on air'
    assert post(f'/api/restream/{STAGE}/show/{v["id"]}/stop', {'pin': app.RESTREAM_PIN})[0] == 200
    settle(yt, fb)
    assert post(f'/api/restream/{STAGE}/show/{v["id"]}/delete', {'pin': app.RESTREAM_PIN})[0] == 200
    assert v['id'] not in [x['id'] for x in app.restream_state([STAGE])['stages'][STAGE]['shows']]
    srv.shutdown()
    print('test_shows: all checks passed')


if __name__ == '__main__':
    main()
