"""Self-check for the continuous canvas of the logo channels (LOGO_CANVAS=1): the stage drops, the encoder dies or
stalls, and the ticked pushes keep one unbroken stream (hold, then a slate with the logo). Fake ffmpeg/ffprobe and a
fake MediaMTX: no network, no ffmpeg. What only a real ffmpeg can show (the joins, A/V sync, SPS identity) was measured
on 9.1 and is in docs/canvas/ and the README. Run: python test_canvas.py"""
import base64, json, os, re, struct, sys, tempfile, threading, time, zlib
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ['DATA_DIR'] = str(tmp / 'data')
os.environ['MEDIAMTX_API_PASS'] = 'mtx-secret-pass'
os.environ['LOGO_TMP'] = str(tmp / 'feed')
os.environ['LOGO_CANVAS'] = '1'
os.environ['LOGO_FPS'] = '30'
import app  # noqa: E402  (reads the environment at import)
from app import BadRequest, ClipError  # noqa: E402

# The push fake, as in test_logo.py (looked up by the stream key, records its arguments), plus 'joins': it prints the
# lines a push says when ffmpeg had to correct a join - with the canvas there must be none.
FAKE = tmp / 'fake_ffmpeg.py'
FAKE.write_text(r'''
import json, os, signal, sys, time
key = sys.argv[sys.argv.index('-rtmp_playpath') + 1]
d = os.environ['FAKE_DIR']
plan = json.load(open(d + '/plan.json')).get(key, ['hang'])
cnt = d + '/count-' + key
n = int(open(cnt).read()) if os.path.exists(cnt) else 0
open(cnt, 'w').write(str(n + 1))
step = plan[min(n, len(plan) - 1)]
for name in ('calls-', 'allcalls-'):
    with open(d + '/' + name + key, 'a') as f:
        f.write(json.dumps(sys.argv[1:]) + '\n')
signal.signal(signal.SIGTERM, lambda *a: sys.exit(255))
src = sys.argv[sys.argv.index('-i') + 1]
if src.endswith('.m3u8') and not os.path.exists(src):
    print(f'[in#0 @ 0x3] Error opening input: No such file or directory', file=sys.stderr)
    sys.exit(254)
stage = src.split('read:')[1].split(':')[0] if 'read:' in src else None
t0, said = time.time(), False
while True:
    if stage and os.path.exists(d + '/off-' + stage):    # MediaMTX closes the read of a stage that left: ffmpeg ends, 0
        sys.exit(0)
    if os.path.exists(d + '/pushdrop-' + key):            # the platform drops this connection
        os.unlink(d + '/pushdrop-' + key)
        print('[flv @ 0x4] Error writing trailer: Broken pipe', file=sys.stderr, flush=True)
        sys.exit(1)
    t = max(0.05, time.time() - t0)
    print(f'total_size={int(t * 700000)}', file=sys.stderr)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if step == 'joins' and t > 0.3 and not said:
        said = True
        print('[in#0/hls @ 0x2] timestamp discontinuity (stream id=257): -2133333, new offset= 9876543', file=sys.stderr, flush=True)
        print('[in#0/hls @ 0x2] corrupt input packet in stream 0', file=sys.stderr, flush=True)
    time.sleep(0.05)
''')
# One fake for every other ffmpeg the canvas runs, told apart by its arguments: the re-time remux (-copyts), a frame for
# the page (pipe:1), the slate (-loop), the hold (anullsrc), the upload preview (-frames:v), else an INSTANCE writing
# 0.5 s segments ("live <k> <seg> <frames> <first video pts>") into its enc-k/ playlist, following the stage's plan.
LFAKE = tmp / 'fake_logo.py'
LFAKE.write_text(r'''
import json, os, signal, sys, time
a = sys.argv[1:]
d = os.environ['FAKE_DIR']
out = a[-1]
def rec(name, entry):
    with open(d + '/' + name, 'a') as f:
        f.write(json.dumps(entry) + '\n')
if '-copyts' in a:
    src = a[a.index('-i') + 1]
    rec('remux', {'t': time.time(), 'src': src, 'out': out, 'off': a[a.index('-output_ts_offset') + 1],
                  'drop': '-bsf:a' in a, 'body': open(src).read(), 'argv': a})
    if os.path.exists(d + '/remuxfail'):
        print('[mpegts @ 0x7] remux refused on purpose', file=sys.stderr)
        sys.exit(1)
    open(out, 'w').write(open(src).read())
    sys.exit(0)
if out == 'pipe:1':
    sys.stdout.buffer.write(b'\xff\xd8JPEG-of-' + os.path.basename(a[a.index('-i') + 1]).encode())
    sys.exit(0)
if '-loop' in a:
    rec('slates', a)
    if os.path.exists(d + '/slatefail'):
        print('[Parsed_overlay_3 @ 0x8] slate refused on purpose', file=sys.stderr)
        sys.exit(1)
    open(out, 'w').write('slate 32 1.400000')
    sys.exit(0)
if 'anullsrc=r=48000:cl=stereo' in a:
    rec('holds', a)
    if os.path.exists(d + '/holdslow'):
        time.sleep(30)
    open(out, 'w').write('hold 32 1.400000')
    sys.exit(0)
if '-frames:v' in a:
    open(out, 'wb').write(b'\x89PNG-preview')
    sys.exit(0)
encdir = os.path.dirname(out)
canvas = os.path.basename(encdir).startswith('enc-')
stage = os.path.basename(os.path.dirname(encdir) if canvas else encdir).rsplit('-', 1)[0]
k = int(os.path.basename(encdir)[4:]) if canvas else 0
plan = json.load(open(d + '/logoplan.json')).get(stage, ['ok'])
cnt = d + '/lcount-' + stage
n = int(open(cnt).read()) if os.path.exists(cnt) else 0
open(cnt, 'w').write(str(n + 1))
step = plan[min(n, len(plan) - 1)]
rec('lcalls-' + stage, a)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(255))
if step == 'badlogo':
    print('[png @ 0x1] inflate returned error -3', file=sys.stderr, flush=True)
    time.sleep(5)
    sys.exit(69)
rate = {'slow': 0.5, 'burst': 4.0}.get(step, 1.0)
t0, seg = time.time(), 0
while True:
    t = time.time() - t0
    frozen = step == 'freeze' and t > 1.6
    if step != 'nofeed' and not frozen and t >= (seg + 1) * 0.5 / rate:
        open(os.path.join(encdir, 'seg_%05d.ts' % seg), 'w').write('live %d %d 15 %.6f' % (k, seg, 1.4 + seg * 0.5))
        first = max(0, seg - 5)
        open(out + '.tmp', 'w').write('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:%d\n'
                                      '#EXT-X-PROGRAM-DATE-TIME:2026-12-09T10:00:00.000+0700\n' % first
                                      + ''.join('#EXTINF:0.500,\nseg_%05d.ts\n' % i for i in range(first, seg + 1)))
        os.replace(out + '.tmp', out)
        seg += 1
    if not frozen:
        print('out_time_us=%d' % int(t * rate * 1e6), file=sys.stderr)
    print('speed=%4.2fx' % rate, file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if step.startswith('end') and t > float(step[3:]):
        sys.exit(0)
    if os.path.exists(d + '/off-' + stage):
        sys.exit(0)
    time.sleep(0.02)
''')
# ffprobe: the packets of a piece from what the fakes wrote into it (a fresh encode - an instance's first segment, every
# filler - starts with an AAC priming packet 1024 samples before its video, as a real one does), or a stage's frame rate
PFAKE = tmp / 'fake_probe.py'
PFAKE.write_text(r'''
import json, os, sys
a = sys.argv[1:]
d = os.environ['FAKE_DIR']
if 'stream=r_frame_rate' in a:
    if not os.path.exists(d + '/rate'):
        sys.exit(1)
    print(open(d + '/rate').read())
    sys.exit(0)
if os.path.exists(d + '/probefail'):
    print('[mpegts @ 0x9] probe refused on purpose', file=sys.stderr)
    sys.exit(1)
w = open(a[-1]).read().split()
frames, v0 = int(w[-2]), float(w[-1])
a0 = v0 - 1024 / 48000 if w[0] != 'live' or w[2] == '0' else v0
pk = [{'codec_type': 'video', 'pts_time': '%.6f' % (v0 + i / 30)} for i in range(frames)]
pk += [{'codec_type': 'audio', 'pts_time': '%.6f' % (a0 + i * 1024 / 48000)} for i in range(int(frames / 30 * 48000 / 1024) + 1)]
print(json.dumps({'packets': pk}))
''')
app.REPLAY_FFMPEG = [sys.executable, str(FAKE)]
app.LOGO_FFMPEG = [sys.executable, str(LFAKE)]
app.LOGO_FFPROBE = [sys.executable, str(PFAKE)]
app.REPLAY_STEADY = 0.4
app.RESTREAM_PIN = 'test-pin-abc123'
app.RESTREAM_TICK = 0.05
app.RESTREAM_SAMPLE_GAP = 0.05
app.RESTREAM_MIN_GAP = 0.01
app.RESTREAM_FRESH = 0.2
app.RESTREAM_STALL = 0.5
app.RESTREAM_CONNECT = 0.6
app.RESTREAM_GIVEUP = 1.5
app.RESTREAM_LAG_WINDOW = 0.9
app.RESTREAM_LAG_MAX = 0.2
app.RESTREAM_WARN_AFTER = 0.3
app.RESTREAM_BACKOFF = (0.05, 0.05)
app.RECONNECT_MIN = 0.03
app.LOGO_CONNECT = 4.0          # (a feed is 3 published pieces of 0.5 s here, 1 s each when slow)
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
YT = 'rtmps://a.rtmps.youtube.com:443/live2'
FEED = str(tmp / 'feed')


def png(w=40, h=20):
    raw = b''.join(b'\x00' + bytes([200, 30, 30, 255]) * w for _ in range(h))
    def chunk(t, body):
        return struct.pack('>I', len(body)) + t + body + struct.pack('>I', zlib.crc32(t + body))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def b64(raw): return base64.b64encode(raw).decode()
def stage_on(name): READY.add(name); DELIVERING.add(name); (tmp / f'off-{name}').unlink(missing_ok=True)
def stage_off(name): READY.discard(name); DELIVERING.discard(name); (tmp / f'off-{name}').touch()


def plan(push=None, logo=None):
    for pat in ('count-*', 'calls-*', 'lcount-*', 'lcalls-*', 'remux', 'slates', 'holds'):
        for f in tmp.glob(pat):
            f.unlink()
    (tmp / 'plan.json').write_text(json.dumps(push or {}))
    (tmp / 'logoplan.json').write_text(json.dumps(logo or {}))


def jlines(name): f = tmp / name; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
def calls(key): return jlines(f'calls-{key}')
def count(key): f = tmp / f'count-{key}'; return int(f.read_text()) if f.exists() else 0
def lcalls(stage): return jlines(f'lcalls-{stage}')
def remux(): return jlines('remux')


def kinds():
    """What went out, in order: ('live', instance) / 'hold' / 'slate'."""
    out = []
    for r in remux():
        w = r['body'].split()
        out.append(('live', int(w[1])) if w[0] == 'live' else w[0])
    return out


def add(stage, name, key, logo=None):
    return app.save_restream_dest(stage, {'name': name, 'server': YT, 'key': key, **({} if logo is None else {'logo': logo})})['id']


def view(stage, did): return next(d for d in app.restream_state([stage])['stages'][stage]['dests'] if d['id'] == did)
def shown(stage, did): return (view(stage, did).get('canvas') or {}).get('shown')
def canvas(stage='main'): return app.LOGO_RUN.get(stage) or {}


def wait(stage, did, status, timeout=10):
    end, seen = time.time() + timeout, []
    while time.time() < end:
        v = view(stage, did)
        if not seen or seen[-1] != v['status']:
            seen.append(v['status'])
        if v['status'] == status:
            return v
        time.sleep(0.01)
    raise AssertionError(f'{did[:6]} never reached {status}: saw {seen}, now {view(stage, did)}')


def until(cond, what, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f'timed out waiting for: {what() if callable(what) else what}')


def gone(stage, did, timeout=12):
    until(lambda: (stage, did) not in app.RESTREAM_RUN, f'the push thread of {did[:6]} to end', timeout)
    return view(stage, did)


def refused(fn, kind=(BadRequest, ClipError)):
    try:
        fn()
    except kind as e:
        return str(e) or 'refused'
    return ''


def start(stage, ids): return app.start_restream(stage, ids)
def texts_since(stage, t0): return [e['text'] for e in app.rs_log(stage) if e['at'] >= t0]
def events_since(stage, t0): return [e for e in app.rs_log(stage) if e['at'] >= t0]


def stop_all():
    for (stage, did) in list(app.RESTREAM_RUN):
        app.stop_restream(stage, [did])
    for (stage, did) in list(app.RESTREAM_RUN):
        gone(stage, did)
    until(lambda: not app.LOGO_RUN, lambda: 'every canvas to end: ' + repr({k: (v.get('status'), v.get('ever')) for k, v in app.LOGO_RUN.items()}))
    for f in ('remuxfail', 'slatefail', 'holdslow', 'probefail'):
        (tmp / f).unlink(missing_ok=True)


def sim(script, T=90, hold_secs=1.0):
    """docs/canvas/tick_sim.py's loop, driving app.canvas_tick (2 s instance segments, 1 s fillers here, as in the sim)."""
    now, e, inst, hold, hold_at, out, k, log, emin, emax, nxt = 0.0, None, None, None, 0, None, 0, [], 9, -9, None
    while now < T:
        st = script(now)
        if inst is None and st != 'down':
            k += 1
            inst, nxt = {'alive': True, 'produced': False, 'ready': [], 'k': k}, now + 4.0
        if inst and st == 'down' and inst['alive']:
            inst['alive'] = False
        if inst and st == 'freeze':
            nxt = max(nxt, now + 2.0)
        if inst and inst['alive'] and now >= nxt and st != 'freeze':
            inst['ready'].append(2.0)
            nxt += 2.0 / {'slow': 0.9, 'burst': 2.0}.get(st, 1.0)
        if hold == 'rendering' and now >= hold_at:
            hold = 'ready'
        for a in app.canvas_tick(e, inst, hold, out):
            if a[0] == 'live':
                for x in a[1]:
                    e = (e or 0) + x
                    log.append((now, 'live', inst['k']))
                inst['ready'], inst['produced'], out, hold = [], True, None, None
            elif a[0] == 'cut':
                log.append((now, 'cut-' + a[1], inst['k']))
                inst = None
            elif a[0] == 'hold' and hold is None:
                hold, hold_at = 'rendering', now + hold_secs
            elif a[0] == 'fill':
                out = out or {'hold_s': 0, 'slate': False}
                out['hold_s' if a[1] == 'hold' else 'slate'] = (out['hold_s'] + 1.0) if a[1] == 'hold' else True
                e += 1.0
                log.append((now, a[1], None))
        if inst and not inst['alive'] and not inst['ready']:
            inst = None
            if hold is None:
                hold, hold_at = 'rendering', now + hold_secs
        if e is not None:
            emin, emax = min(emin, e), max(emax, e)
        now += 0.25
        if e is not None:
            e -= 0.25
    return log, emin, emax


def sim_check(name, script, emax_ok=4.0, **kw):
    log, emin, emax = sim(script, **kw)
    cut, seen_slate = set(), False
    for t, kind, k in log:
        if kind.startswith('cut'):
            cut.add(k)
        if kind == 'live':
            assert k not in cut, f'{name}: instance {k} went out after it was cut'
            seen_slate = False
        seen_slate = seen_slate or kind == 'slate'
        assert not (kind == 'hold' and seen_slate), f'{name}: a hold after the slate in one outage'
    assert -2.6 < emin and emax < emax_ok, f'{name}: e in [{emin:.2f}, {emax:.2f}]'
    return [x[1] for x in log]


def main():
    # ---- the rule (canvas_tick): the sim's scenarios, and the two bugs and the burst case it found ----
    T = app.canvas_tick
    assert app.CANVAS_HOLD == 8 and app.CANVAS_LATE == 2 and app.CANVAS_AHEAD == 8, 'the sim was run with these'
    sim_check('steady', lambda t: 'up')
    k = sim_check('drop 20-40 s', lambda t: 'down' if 20 <= t < 40 else 'up')
    assert 'hold' in k and 'slate' in k, k
    k = sim_check('short drop (repull)', lambda t: 'down' if 20 <= t < 23 else 'up')
    assert 'hold' in k and 'slate' not in k, f'a re-pull of ~3 s is covered by the hold alone (8 s): {k}'
    sim_check('drop, slow hold render 3 s', lambda t: 'down' if 20 <= t < 40 else 'up', hold_secs=3.0)
    assert 'cut-late' in sim_check('freeze 30-50 s', lambda t: 'freeze' if 30 <= t < 50 else 'up')
    sim_check('slow 0.9x', lambda t: 'slow')
    sim_check('flapping every 7 s', lambda t: 'down' if int(t) % 7 < 2 else 'up')
    assert 'cut-ahead' in sim_check('burst 2x 30-60 s', lambda t: 'burst' if 30 <= t < 60 else 'up', emax_ok=10.5)
    live = {'alive': True, 'produced': True, 'ready': []}
    # bug B: "ahead" is decided BEFORE what is ready is published (a burst would otherwise grow e to 15 s)
    assert T(8.5, {**live, 'ready': ['s1', 's2']}, None, None) == [('cut', 'ahead')]
    assert T(7.5, {**live, 'ready': ['s1']}, None, None) == [('live', ['s1'])]
    # bug A: the instance ended at EOF with nothing left: the hold is started now, and the slate waits for it
    ended = {'alive': False, 'produced': True, 'ready': []}
    assert T(0.2, ended, None, None) == [('hold',), ('wait',)], T(0.2, ended, None, None)
    assert T(0.2, ended, 'ready', None) == [('fill', 'hold')]
    assert T(-1.6, ended, 'rendering', None) == [('fill', 'slate')], 'not rendered by -1.5: the slate, never a gap'
    assert T(0.2, None, 'ready', {'hold_s': 0, 'slate': True}) == [('fill', 'slate')], 'no hold after the slate'
    assert T(0.2, None, 'ready', {'hold_s': 8.5, 'slate': False}) == [('fill', 'slate')], 'the hold is 8 s at most'
    assert T(0.6, None, 'ready', None) == [], 'enough published ahead: nothing'
    assert T(-2.1, live, None, None) == [('cut', 'late'), ('hold',)] and T(-2.1, live, 'ready', None) == [('cut', 'late')]
    assert T(-1.2, live, None, None) == [('hold',)], 'speculative hold: the instance may be about to fall over'
    assert T(None, {'alive': True, 'produced': False, 'ready': []}, None, None) == [], 'nothing before the first picture'
    app.CANVAS_HOLD = 2.0       # (the scenes below: 2 hold pieces of 1.07 s, then the slate)

    # ---- the filler length and the one encode (measured: audio exactly as long as video, in whole AAC frames) ----
    assert app.canvas_fill(25) == (24, 46080) and app.canvas_fill(30) == (32, 51200) and app.canvas_fill(50) == (48, 46080)
    assert 'LOGO_FPS' in refused(lambda: app.canvas_fill(29))
    assert app.png_check(app.LOGO_SLATE.read_bytes()) == (1920, 1080, False), 'the committed slate is a plain 1920x1080 PNG'

    # ---- canvas_fps: LOGO_FPS, else the stage's newest DVR segment: 25/50 -> 25, anything else -> 30, unknown -> 30, said ----
    sd = app.DVR / 'fps' / '20261209-100000'
    sd.mkdir(parents=True)
    (sd / 'seg_00001.ts').write_text('x')
    (sd / 'index.m3u8').write_text('#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:2026-12-09T10:00:00.000+0700\n#EXTINF:2.0,\nseg_00001.ts\n')
    keep, app.LOGO_FPS = app.LOGO_FPS, ''
    try:
        for rate, want in (('50/1', 25), ('25/1', 25), ('30000/1001', 30), ('60/1', 30), ('24/1', 30)):
            (tmp / 'rate').write_text(rate)
            assert app.canvas_fps('fps') == want, (rate, app.canvas_fps('fps'))
        (tmp / 'rate').unlink()
        assert app.canvas_fps('fps') == 30 and any('30 fps' in e['text'] for e in app.rs_log('fps'))
        assert app.canvas_fps('nostage') == 30
    finally:
        app.LOGO_FPS = keep

    # ---- canvas_publish: every piece re-timed onto one timeline (T advances by frames / fps), the playlist lists 12,
    # 16 kept on disk, no DISCONTINUITY anywhere, no .tmp left; a piece that cannot be re-timed is NOT published ----
    plan()
    c = {'stage': 'unit', 'fps': 30, 'dir': tmp / 'unit', 'seq': 0, 'frames': 0, 'items': [], 'edge': None, 'published_at': None,
         'out': None, 'out_at': None, 'shown': None, 'shown_since': None, 'last_live': None, 'hold': None,
         'fills': app.deque(maxlen=200)}
    (c['dir'] / 'pub').mkdir(parents=True)
    src = tmp / 'src'
    src.mkdir()
    for i in range(20):
        p = src / f'seg_{i:05d}.ts'
        p.write_text(f'live 1 {i} 15 {1.4 + i * 0.5:.6f}' if i % 5 else 'slate 32 1.400000')
        app.canvas_publish(c, p, 'live' if i % 5 else 'slate')
    rx = remux()
    assert len(rx) == 20 and float(rx[0]['off']) + 1.4 == app.CANVAS_T0, rx[0]
    t = app.CANVAS_T0
    for r in rx:
        w = r['body'].split()
        assert abs(float(r['off']) + float(w[-1]) - t) < 2e-6, ('first frame not where the last piece ended', r['off'], w, t)
        assert r['drop'] == (w[0] != 'live' or w[2] == '0'), 'the priming packet is dropped exactly when audio starts first'
        assert r['argv'][r['argv'].index('-muxdelay') + 1] == '0' and '+initial_discontinuity' in r['argv'] and '-mpegts_copyts' in r['argv']
        t += int(w[-2]) / 30
    assert abs(app.CANVAS_T0 + c['frames'] / 30 - t) < 1e-9 and c['seq'] == 20
    pl = (c['dir'] / 'pub' / 'out.m3u8').read_text()
    names = [x for x in pl.splitlines() if x and not x.startswith('#')]
    assert names == [f'p{i:06d}.ts' for i in range(8, 20)] and '#EXT-X-MEDIA-SEQUENCE:8\n' in pl and 'DISCONTINUITY' not in pl, pl
    assert pl.startswith('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n') and '#EXTINF:1.067,' in pl and '#EXTINF:0.500,' in pl, pl
    assert sorted(x.name for x in (c['dir'] / 'pub').iterdir()) == ['out.m3u8'] + [f'p{i:06d}.ts' for i in range(4, 20)]
    assert c['shown'] == 'live' and c['out'] is None and len(c['fills']) == 4 and c['last_live'].name == 'p000019.ts'
    before = (c['seq'], c['frames'], list(c['items']), pl, c['edge'])
    (tmp / 'remuxfail').touch()
    why = refused(lambda: app.canvas_publish(c, src / 'seg_00001.ts', 'live'))
    assert 'ไม่ได้ออกอากาศ' in why and 'remux refused' in why, why
    (tmp / 'remuxfail').unlink()
    (tmp / 'probefail').touch()
    assert 'ไม่มีภาพ' in refused(lambda: app.canvas_publish(c, src / 'seg_00001.ts', 'live'))
    (tmp / 'probefail').unlink()
    assert (c['seq'], c['frames'], c['items'], (c['dir'] / 'pub' / 'out.m3u8').read_text(), c['edge']) == before, \
        'a failed piece moves nothing: T, the playlist and the edge are as before (no silent desync)'
    assert not list((c['dir'] / 'pub').glob('*.tmp'))

    # ---- "stuck" is the edge fallen behind real time, not a pause in publishing: at a stage drop the canvas publishes
    # nothing for 4-7 s while its edge is still ahead (measured end to end), and that is no reason to call the admin ----
    now = time.time()
    su = {'stage': 'stuckunit', 'canvas': True, 'ever': True, 'feed': 'x', 'published_at': now - 6, 'edge': now + 1}
    app.LOGO_RUN['stuckunit'] = su
    try:
        app.restream_watch_once(now)
        assert 'canvas-stuck:stuckunit' not in app.WARNINGS and app.logo_ok('stuckunit'), 'a pause with the edge ahead'
        su['edge'] = now - app.CANVAS_STUCK - 1
        app.restream_watch_once(now)
        assert 'ค้าง' in app.WARNINGS.get('canvas-stuck:stuckunit', '') and not app.logo_ok('stuckunit')
    finally:
        app.LOGO_RUN.pop('stuckunit', None)
    app.restream_watch_once()
    assert 'canvas-stuck:stuckunit' not in app.WARNINGS

    # ---- the stage's logo, three destinations: two ticked, one clean ----
    stage_on('main')
    plan()
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png())})
    cfg = app.logo_conf('main')
    a = add('main', 'YouTube', 'k-yt', logo=True)
    b = add('main', 'Facebook', 'k-fb', logo=True)
    cl = add('main', 'Partner (clean)', 'k-clean')
    assert app.restream_state(['main'])['canvas'] is True

    # ---- the stage drops while two ticked pushes run: neither push is restarted, the rows go live -> hold -> slate ->
    # live, the playlist grows hold then slate pieces, a new instance starts when the stage returns; the clean row waits ----
    plan()
    t0 = time.time()
    assert all(r['ok'] for r in start('main', [a, b, cl]))
    wait('main', a, 'streaming'); wait('main', b, 'streaming'); wait('main', cl, 'streaming')
    assert shown('main', a) == 'live' and shown('main', b) == 'live' and 'canvas' not in view('main', cl)
    for key in ('k-yt', 'k-fb'):
        argv = calls(key)[0]
        assert argv[argv.index('-i') + 1] == canvas()['feed'] and canvas()['feed'].endswith('/pub/out.m3u8'), argv
    assert len([x for x in kinds() if x[0] == 'live']) >= 3, 'the first feed waits for 3 live pieces, as today'
    raw = app.logo_live('main')
    assert raw.startswith(b'\xff\xd8JPEG-of-p0') and raw.endswith(b'.ts'), 'the page sees the newest published piece'
    stage_off('main')
    rows, end = set(), time.time() + 10
    while time.time() < end and 'slate' not in rows:
        rows.add(shown('main', a))
        assert view('main', a)['status'] == 'streaming' and view('main', b)['status'] == 'streaming', view('main', a)
        time.sleep(0.02)
    assert rows >= {'live', 'hold', 'slate'}, rows
    raw = app.logo_live('main')
    wait('main', cl, 'waiting')
    assert 'เวทีไม่มีสัญญาณ' in view('main', cl)['text'], 'the clean row waits for the stage, exactly as before'
    stage_on('main')
    until(lambda: shown('main', a) == 'live', 'live again')
    until(lambda: len(lcalls('main')) == 2, 'a second instance')
    wait('main', cl, 'streaming')
    assert count('k-yt') == 1 and count('k-fb') == 1, 'the platform connection was never touched'
    ks = kinds()
    i_hold, i_slate = ks.index('hold'), ks.index('slate')
    assert ks[i_hold - 1] == ('live', 1) and i_hold < i_slate and ('live', 2) in ks[i_slate:], ks
    assert 'hold' not in ks[i_slate:ks.index(('live', 2))], f'no hold after the slate in one outage: {ks}'
    assert lcalls('main')[1][-1].endswith('/enc-2/index.m3u8')
    said = texts_since('main', t0)
    assert any('สัญญาณเวทีขาด' in x and 'ภาพค้าง' in x for x in said) and any('ออกภาพพัก' in x for x in said), said
    back = [x for x in said if x.startswith('ภาพสดกลับมา')]
    assert back and re.search(r'ภาพค้าง \d+ วิ · ภาพพัก \d+ วิ', back[0]), said
    assert 'DISCONTINUITY' not in (Path(canvas()['feed'])).read_text()

    # ---- the same encode everywhere, the measured flags, and the logo on every piece ----
    enc = app.canvas_enc(30)
    inst, sl, ho = lcalls('main')[0], jlines('slates')[0], jlines('holds')[0] if jlines('holds') else None
    assert ho, 'the scene above aired a hold'
    for cmd in (inst, sl, ho):
        assert any(cmd[i:i + len(enc)] == enc for i in range(len(cmd))), cmd
        assert '-sseof' not in cmd and '-output_ts_offset' not in cmd, 'no -sseof (no frame on 9.1), no 80000 offset on a piece'
    assert enc[enc.index('-g') + 1] == '64' and enc[enc.index('-force_key_frames') + 1] == 'expr:gte(t,n_forced*64/30)'
    assert 'h264_metadata=video_full_range_flag=0:colour_primaries=1' in enc[enc.index('-bsf:v') + 1]
    for cmd in (sl, ho):
        assert cmd[cmd.index('-frames:v') + 1] == '32' and 'atrim=end_sample=51200' in cmd[cmd.index('-filter_complex') + 1], cmd
        assert cmd[cmd.index('-mpegts_flags') + 1] == '+initial_discontinuity'
    assert sl[sl.index('-loop') + 3] == '30' and str(app.LOGO_SLATE) in sl and cfg['path'] in sl, 'the slate: our PNG + the stage logo'
    assert app.logo_filter(cfg, app.canvas_head(30)) in sl[sl.index('-filter_complex') + 1], 'its logo drawn by logo_filter'
    hsrc = ho[ho.index('-i') + 1]
    assert '/pub/p' in hsrc and cfg['path'] not in ho, 'the hold reads only a published piece (the logo is in it already)'
    assert 'reverse,trim=end_frame=1' in ho[ho.index('-filter_complex') + 1]
    assert inst[inst.index('-reinit_filter') + 1] == '0' and inst.index('-reinit_filter') < inst.index('-i'), inst
    assert inst[inst.index('-hls_segment_options') + 1] == 'mpegts_flags=+initial_discontinuity' and '-hls_ts_options' not in inst
    assert inst[inst.index('-map') + 3] == '[a]' and '0:a:0?' not in inst, 'the audio is mandatory in an instance'
    assert 'program_date_time' in inst[inst.index('-hls_flags') + 1] and inst[inst.index('-hls_time') + 1] == '2.13333'
    assert app.logo_filter(cfg, app.canvas_head(30)) + ';[0:a:0]aresample=48000:async=1:first_pts=0[a]' == inst[inst.index('-filter_complex') + 1]
    assert inst[inst.index('-loglevel') + 1] == 'warning' and sl[sl.index('-loglevel') + 1] == 'warning', 'the PNG decoder must be heard'
    assert 'scale=w=230:h=-1' in app.logo_filter(cfg, app.canvas_head(30)) and 'rw*12/100' in app.logo_filter(cfg), \
        'the canvas sizes the logo against 1920; the old path keeps its own string'

    stop_all()

    # ---- the instance ends while the stage still delivers: a new one at once, a filler between, push untouched ----
    plan(logo={'main': ['end3.0', 'ok']})
    t0 = time.time()
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: len(lcalls('main')) == 2 and ('live', 2) in kinds(), 'the second instance on air')
    ks = kinds()
    between = ks[max(i for i, x in enumerate(ks) if x == ('live', 1)) + 1:ks.index(('live', 2))]
    assert between and all(x in ('hold', 'slate') for x in between), ks
    assert count('k-yt') == 1 and any('เริ่มตัวใหม่ทันที' in x for x in texts_since('main', t0)), texts_since('main', t0)
    stop_all()

    # ---- an instance whose source stops (picture or sound: M8) is cut "late" ~LATE after its last piece, and nothing it
    # writes afterwards goes out; the push is not restarted ----
    plan(logo={'main': ['freeze', 'ok']})
    t0 = time.time()
    start('main', [a])
    until(lambda: any('ภาพมาช้ากว่าเวลาจริง' in x for x in texts_since('main', t0)), 'the late cut', timeout=15)
    cut_at = next(e['at'] for e in events_since('main', t0) if 'ภาพมาช้ากว่าเวลาจริง' in e['text'])
    assert 'ภาพหรือเสียง' in next(e['text'] for e in events_since('main', t0) if 'ภาพมาช้า' in e['text']) and 'CPU' not in ''.join(texts_since('main', t0))
    last1 = max(r['t'] for r in remux() if r['body'].startswith('live 1 '))
    assert 1.9 <= cut_at - last1 <= 3.6, f'cut {cut_at - last1:.2f} s after its last piece (LATE {app.CANVAS_LATE} + up to 0.5 published ahead)'
    until(lambda: ('live', 2) in kinds(), 'the next instance on air')
    assert not [r for r in remux() if r['body'].startswith('live 1 ') and r['t'] > cut_at], 'a cut instance never goes out again'
    assert count('k-yt') == 1 and view('main', a)['status'] == 'streaming'
    stop_all()

    # ---- a source that keeps stalling: every cut counted, the yellow bar says so (not "CPU"), the push untouched ----
    plan(logo={'main': ['freeze']})
    start('main', [a])
    until(lambda: 'canvas:main:late' in app.WARNINGS, 'the late bar', timeout=30)
    assert 'ภาพหรือเสียงจากเครื่องส่งขาด' in app.WARNINGS['canvas:main:late'] and '3 ครั้ง' in app.WARNINGS['canvas:main:late']
    assert count('k-yt') == 1 and view('main', a)['status'] == 'streaming' and app.logo_view('main')['canvas']['late_10m'] >= 3
    stop_all()
    until(lambda: not any(k.startswith('canvas:main:') for k in app.WARNINGS), 'the bars to go with the canvas')

    # ---- slower than real time for CANVAS_SLOW: its own bar, worded for a stalled source as much as for the CPU ----
    keep_slow, app.CANVAS_SLOW = app.CANVAS_SLOW, 1.0
    plan(logo={'main': ['slow']})
    start('main', [a])
    until(lambda: 'canvas:main:slow' in app.WARNINGS, 'the slow bar', timeout=15)
    assert '0.5x' in app.WARNINGS['canvas:main:slow'] and 'ภาพหรือเสียง' in app.WARNINGS['canvas:main:slow']
    app.CANVAS_SLOW = keep_slow
    stop_all()

    # ---- a burst (the sender lets out what it held): cut "ahead" before it runs the reader out of the window ----
    plan(logo={'main': ['burst', 'ok']})
    t0, emax = time.time(), -9
    start('main', [a])
    end = time.time() + 15
    while time.time() < end and not any('ภาพมาเร็วกว่าเวลาจริง' in x for x in texts_since('main', t0)):
        if canvas().get('edge'):
            emax = max(emax, canvas()['edge'] - time.time())
        time.sleep(0.01)
    assert any('ภาพมาเร็วกว่าเวลาจริง' in x for x in texts_since('main', t0)) and emax < app.CANVAS_AHEAD + 1.5, emax
    until(lambda: ('live', 2) in kinds(), 'a fresh instance at the live edge')
    stop_all()

    # ---- push join lines (expected 0 with the canvas): counted, said in the event log and the bar, kept out of the
    # lines that explain a failure, and the push stays "streaming" ----
    plan(push={'k-yt': ['joins']})
    t0 = time.time()
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: f'canvas-joins:main:{a}' in app.WARNINGS, 'the join bar')
    run = app.RESTREAM_RUN[('main', a)]
    assert run['joins'] == 2 and view('main', a)['status'] == 'streaming' and 'discontinuity' not in (view('main', a)['text'] or '')
    assert any('ควรเป็น 0' in x for x in texts_since('main', t0)) and 'ควรเป็น 0' in app.WARNINGS[f'canvas-joins:main:{a}']
    stop_all()
    assert f'canvas-joins:main:{a}' not in app.WARNINGS, 'the bar goes with the push'

    # ---- canvas_publish raises once: in the bar, and the canvas carries on; raising every time: the watch calls the
    # canvas stuck (the pushes' own checks then leave them alone) ----
    keep_stuck, app.CANVAS_STUCK = app.CANVAS_STUCK, 2.5
    real_pub, boom = app.canvas_publish, []

    def flaky(c, src, kind):
        if c['ever'] and not boom:
            boom.append(1)
            raise ClipError('ทดสอบ: ต่อชิ้นภาพไม่ได้หนึ่งครั้ง')
        return real_pub(c, src, kind)
    plan()
    app.canvas_publish = flaky
    try:
        start('main', [a])
        wait('main', a, 'streaming')
        until(lambda: 'ทดสอบ: ต่อชิ้นภาพไม่ได้หนึ่งครั้ง' in app.WARNINGS.get('canvas:main:fault', ''), 'the fault in the bar')
        n = len(remux())
        until(lambda: len(remux()) > n + 2, 'the canvas carrying on')

        def dead(c, src, kind):
            raise ClipError('ทดสอบ: ต่อไม่ได้เลย')
        app.canvas_publish = dead
        until(lambda: 'canvas-stuck:main' in app.WARNINGS, 'the stuck bar', timeout=8)
        assert 'ค้าง' in app.WARNINGS['canvas-stuck:main'] and not app.logo_ok('main')
        app.canvas_publish = real_pub
        until(lambda: 'canvas-stuck:main' not in app.WARNINGS, 'the stuck bar gone when it moves again', timeout=8)
        assert count('k-yt') == 1
    finally:
        app.canvas_publish, app.CANVAS_STUCK = real_pub, keep_stuck
    stop_all()

    # ---- a long outage (RECONNECT_MIN shortened): the ticked rows are NOT stopped - the slate stays on, and the alert
    # escalates with a new key - while the clean row of the same stage stops exactly as before ----
    keep_bar, app.CANVAS_SLATE_BAR = app.CANVAS_SLATE_BAR, 1.0
    plan()
    start('main', [a, cl])
    wait('main', a, 'streaming'); wait('main', cl, 'streaming')
    stage_off('main')
    until(lambda: 'canvas:main:slate0' in app.WARNINGS, 'the slate bar', timeout=12)
    assert 'ภาพพัก' in app.WARNINGS['canvas:main:slate0']
    v = gone('main', cl)
    assert v['status'] == 'stopped' and v['by'] == 'system' and 'เกิน' in v['text'], v
    until(lambda: any(k.startswith('canvas:main:slate') and k != 'canvas:main:slate0' for k in app.WARNINGS), 'the escalation', timeout=12)
    assert 'canvas:main:slate0' not in app.WARNINGS and any('กดหยุดถ้าจบรายการแล้ว' in w for k, w in app.WARNINGS.items() if k.startswith('canvas:main:'))
    assert view('main', a)['status'] == 'streaming' and shown('main', a) == 'slate' and count('k-yt') == 1
    # the platform drops the ticked push meanwhile: it reconnects to the canvas at once, it does not wait for the stage
    (tmp / 'pushdrop-k-yt').touch()
    until(lambda: count('k-yt') == 2 and view('main', a)['status'] == 'streaming', 'the ticked push back on the canvas', timeout=8)
    time.sleep(app.RECONNECT_MIN * 60 + 0.5)
    argv = calls('k-yt')[-1]
    assert 'main' not in READY and view('main', a)['status'] == 'streaming' and argv[argv.index('-i') + 1] == canvas()['feed'], view('main', a)
    app.CANVAS_SLATE_BAR = keep_bar

    # ---- a live set: a member on the slate is not ready, and the set's auto Go Live waits and says why ----
    stop_all()
    sid = app.save_show('main', {'name': 'ชุดภาพต่อเนื่อง', 'dests': [a], 'golive': 'auto'})['id']
    stage_on('main')
    plan()
    app.show_start('main', sid)
    wait('main', a, 'streaming')
    stage_off('main')
    until(lambda: shown('main', a) in ('hold', 'slate'), 'the member off live picture')
    why = refused(lambda: app.show_golive('main', sid))
    assert 'เวทียังไม่มีภาพสด' in why, why
    x = next(y for y in app.load_shows() if y['id'] == sid)
    app.show_tick_backstage(x, time.time())
    assert app.SHOW_READY[sid][a] == {'ok': False, 'why': 'เวทียังไม่มีภาพสด (ช่องนี้ออกภาพพักอยู่)', 'at': app.SHOW_READY[sid][a]['at']}
    assert 'เวทียังไม่มีภาพสด' in app.WARNINGS.get(f'show:{sid}', '') and not next(y for y in app.load_shows() if y['id'] == sid).get('went')
    stage_on('main')
    until(lambda: shown('main', a) == 'live', 'live again')
    assert app.show_golive('main', sid)['ok']
    app.show_stop('main', sid)
    gone('main', a)
    stop_all()

    # ---- session end: stopping the last ticked row ends the instance and a hold still rendering, and the directory goes ----
    plan()
    start('main', [a])
    wait('main', a, 'streaming')
    (tmp / 'holdslow').touch()
    d, inst_proc = canvas()['dir'], canvas()['inst']['proc']
    stage_off('main')
    until(lambda: (canvas().get('hold') or {}).get('proc') is not None, 'a hold rendering')
    hold_proc = canvas()['hold']['proc']
    app.stop_restream('main', [a])
    stop_all()
    until(lambda: hold_proc.poll() is not None and inst_proc.poll() is not None and not d.exists(), 'everything of the canvas gone')
    stage_on('main')

    # ---- a slate that cannot be made: the ticked row is refused with the reason (nothing aired), and an unticked row of
    # the same stage starts with exactly the command of before ----
    plan()
    (tmp / 'slatefail').touch()
    start('main', [a])
    v = gone('main', a)
    assert v['status'] == 'stopped' and 'ใส่โลโก้ไม่ได้' in v['text'] and 'ภาพพัก' in v['text'] and 'refused on purpose' in v['text'], v
    assert not calls('k-yt') and not lcalls('main'), 'no instance, no push: nothing went out'
    start('main', [cl])
    wait('main', cl, 'streaming')
    assert calls('k-clean')[0] == ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2', *app.restream_input('main', 'srt'),
                                   '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', *app.rtmp_out_args(app.rtmp_dest(YT, 'k-clean'))]
    stop_all()

    # ---- the logo is checked again at every respawn: changed on disk, the ticked rows stop with that reason ----
    plan(logo={'main': ['end4.0', 'ok']})
    start('main', [a])
    wait('main', a, 'streaming')
    (app.LOGOS / 'main.png').write_bytes(png(w=44))
    v = gone('main', a)
    assert v['status'] == 'stopped' and 'ใส่โลโก้ไม่ได้' in v['text'] and 'ไม่ตรงกับที่อัปโหลด' in v['text'] and len(lcalls('main')) == 1, v
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png())})
    stop_all()

    # ---- the logo's own decoder complains on air: stopped at once, for good ----
    plan(logo={'main': ['badlogo']})
    start('main', [a])
    v = gone('main', a)
    assert v['status'] == 'stopped' and 'ไฟล์โลโก้ไม่ได้' in v['text'] and len(lcalls('main')) == 1 and not calls('k-yt'), v
    stop_all()

    # ---- never live picture: today's rule (two starts / LOGO_CONNECT), and no slate is ever published ----
    plan(logo={'main': ['nofeed']})
    start('main', [a])
    until(lambda: (app.logo_view('main')['enc'] or {}).get('status') == 'starting', 'the page saying the encoder is starting')
    v = gone('main', a, timeout=20)
    assert v['status'] == 'stopped' and 'ภาพใส่โลโก้ไม่ออกภายใน' in v['text'] and len(lcalls('main')) == 2, v
    assert not remux() and not calls('k-yt'), 'nothing published, nothing pushed: no slate before the first live picture'
    stop_all()

    # ---- the stage drops before the first live picture: the row waits as today (no slate), RECONNECT_MIN applies;
    # and after a restart with the stage down, the same ----
    plan(logo={'main': ['end0.8']})       # (ends before 3 pieces: there is never a feed)
    start('main', [a])
    stage_off('main')
    v = gone('main', a, timeout=15)
    assert v['status'] == 'stopped' and v['by'] == 'system' and 'เกิน' in v['text'], v
    assert not any(x in ('hold', 'slate') for x in kinds()) and not calls('k-yt')
    plan()
    app.set_dest('main', a, armed=True, last=None)
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    wait('main', a, 'waiting')
    v = gone('main', a, timeout=15)
    assert v['status'] == 'stopped' and v['by'] == 'system' and 'เกิน' in v['text'] and not calls('k-yt') and not remux(), v
    stop_all()
    stage_on('main')

    # ---- LOGO_CANVAS=0: the encoder of before, its own feed, nothing of the canvas ----
    app.LOGO_CANVAS = False
    try:
        plan()
        start('main', [a])
        wait('main', a, 'streaming')
        e = lcalls('main')[0]
        assert e[e.index('-c:a') + 1] == 'copy' and '/enc-' not in e[-1] and e[-1].endswith('/index.m3u8') and not remux(), e
        argv = calls('k-yt')[0]
        assert argv[argv.index('-i') + 1] == e[-1] and 'canvas' not in app.logo_view('main') and 'canvas' not in view('main', a)
        stop_all()
    finally:
        app.LOGO_CANVAS = True

    # ---- never without the logo: every push ever made for a ticked row read a canvas playlist or the encoder's feed ----
    swept = 0
    for key in ('k-yt', 'k-fb'):
        for argv in jlines(f'allcalls-{key}'):
            swept += 1
            assert argv[argv.index('-i') + 1].startswith(FEED), argv
    assert swept >= 10, f'the sweep saw only {swept} pushes'
    print('test_canvas: all checks passed')


if __name__ == '__main__':
    main()
