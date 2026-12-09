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
if step == 'fail':                                       # the platform refuses every connection
    print('[flv @ 0x4] Error writing trailer: Broken pipe', file=sys.stderr, flush=True)
    sys.exit(1)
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
    fail = d + '/remuxfail'
    if os.path.exists(fail) or (os.path.basename(src).startswith('hold-') and os.path.exists(d + '/holdremuxfail')):
        why = open(fail).read().strip() if os.path.exists(fail) else ''
        print('[mpegts @ 0x7] ' + (why or 'remux refused on purpose'), file=sys.stderr)
        sys.exit(1)
    with open(out, 'w') as f:      # opened first, written as it goes (as a real ffmpeg): a slow one holds it open meanwhile
        if os.path.exists(d + '/remuxslow') and open(d + '/remuxslow').read() == src:
            time.sleep(1.5)
        f.write(open(src).read())
    sys.exit(0)
if out == 'pipe:1':
    sys.stdout.buffer.write(b'\xff\xd8JPEG-of-' + os.path.basename(a[a.index('-i') + 1]).encode())
    sys.exit(0)
if '-loop' in a:
    rec('slates', a)
    if os.path.exists(d + '/slatefail'):
        print('[Parsed_overlay_3 @ 0x8] slate refused on purpose', file=sys.stderr)
        sys.exit(1)
    if os.path.exists(d + '/slatepng'):
        print('[png @ 0x5] IHDR: invalid image size', file=sys.stderr)
    open(out, 'w').write('slate %s 1.400000' % a[a.index('-frames:v') + 1])
    sys.exit(0)
if 'anullsrc=r=48000:cl=stereo' in a:
    rec('holds', a)
    if os.path.exists(d + '/holdslow'):
        time.sleep(30)
    open(out, 'w').write('hold %s 1.400000' % a[a.index('-frames:v') + 1])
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
def playlist(last, end=False):
    first = max(0, last - 5)
    open(out + '.tmp', 'w').write('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:%d\n'
                                  '#EXT-X-PROGRAM-DATE-TIME:2026-12-09T10:00:00.000+0700\n' % first
                                  + ''.join('#EXTINF:0.500,\nseg_%05d.ts\n' % i for i in range(first, last + 1))
                                  + ('#EXT-X-ENDLIST\n' if end else ''))
    os.replace(out + '.tmp', out)
def ends():         # ended by itself: the trailer ends its playlist with #EXT-X-ENDLIST (not with omit_endlist: run_logo's)
    if seg and 'omit_endlist' not in a[a.index('-hls_flags') + 1]:
        playlist(seg - 1, True)
    sys.exit(0)
while True:
    t = time.time() - t0
    frozen = step == 'freeze' and t > 1.6
    if step.startswith('last') and t > float(step[4:].split(':')[0]):
        # "last<s>:<audio packets>:<linger s>": its last segment, its playlist final, then ffmpeg still tearing down
        na, linger = step[4:].split(':')[1:]
        open(os.path.join(encdir, 'seg_%05d.ts' % seg), 'w').write('live %d %d 15 %.6f a=%s' % (k, seg, 1.4 + seg * 0.5, na))
        playlist(seg, True)
        time.sleep(float(linger))
        sys.exit(0)
    if step != 'nofeed' and not frozen and t >= (seg + 1) * 0.5 / rate:
        open(os.path.join(encdir, 'seg_%05d.ts' % seg), 'w').write('live %d %d 15 %.6f' % (k, seg, 1.4 + seg * 0.5))
        playlist(seg)
        seg += 1
    if not frozen:
        print('out_time_us=%d' % int(t * rate * 1e6), file=sys.stderr)
    print('speed=%4.2fx' % rate, file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if step.startswith('end') and t > float(step[3:]):
        ends()
    if os.path.exists(d + '/off-' + stage):
        ends()
    time.sleep(0.02)
''')
# ffprobe: the packets of a piece from what the fakes wrote into it (a fresh encode - an instance's first segment, every
# filler - starts with an AAC priming packet 1024 samples before its video, as a real one does; "a=N": N audio packets
# after it, to make a piece whose sound ends early or late; "lead=S": its sound starts S seconds before that - an
# instance's first piece, whose read got the sound before the sender's first keyframe), or a stage's frame rate. Every
# packet probe is recorded.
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
with open(d + '/probes', 'a') as f:
    f.write(a[-1] + '\n')
w = open(a[-1]).read().split()
na = next((int(x[2:]) for x in w if x.startswith('a=')), None)
lead = next((float(x[5:]) for x in w if x.startswith('lead=')), 0.0)
w = [x for x in w if not x.startswith(('a=', 'lead='))]
frames, v0 = int(w[-2]), float(w[-1])
prime = w[0] != 'live' or w[2] == '0'
a0 = (v0 - 1024 / 48000 if prime else v0) - lead
pk = [{'codec_type': 'video', 'pts_time': '%.6f' % (v0 + i / 30)} for i in range(frames)]
pk += [{'codec_type': 'audio', 'pts_time': '%.6f' % (a0 + i * 1024 / 48000)}
       for i in range((int(frames / 30 * 48000 / 1024) + 1 if na is None else na + prime) + round(lead * 48000 / 1024))]
print(json.dumps({'packets': pk}))
''')
app.REPLAY_FFMPEG = [sys.executable, str(FAKE)]
AIRED, _publish = [], app.canvas_publish


def aired_publish(c, src, kind, tail=False):
    """Every piece that went out (its seq moved), in order: (when, what the fakes wrote into it, kind, its seq)."""
    body, seq = Path(src).read_text() if Path(src).exists() else '', c['seq']
    _publish(c, src, kind, tail)
    if c['seq'] > seq:
        AIRED.append({'t': time.time(), 'body': body, 'kind': kind, 'tail': tail, 'seq': seq})


app.canvas_publish = aired_publish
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


def stage_up(name):
    """stage_on, then until MediaMTX's byte count has been seen moving: a start right after stage_on() could find the stage
    not sampled twice yet (flowing None) and be refused 'ติดต่อ MediaMTX ไม่ได้' - seen under CPU load."""
    stage_on(name)
    until(lambda: (app.sample_stages(), app.stage_flow(name)['flowing'])[1] is True, f'stage {name} seen delivering')


def plan(push=None, logo=None):
    for pat in ('count-*', 'calls-*', 'lcount-*', 'lcalls-*', 'remux', 'slates', 'holds', 'probes'):
        for f in tmp.glob(pat):
            f.unlink()
    AIRED.clear()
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
    for r in list(AIRED):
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
    for f in ('remuxfail', 'slatefail', 'holdslow', 'probefail', 'holdremuxfail', 'slatepng', 'remuxslow'):
        (tmp / f).unlink(missing_ok=True)


def sim(script, T=100, seg=2.0, hold_secs=0.5, fill_cost=lambda t: 0.07):
    """docs/canvas/tick_sim.py's loop, driving app.canvas_tick (pieces of 2 s, fillers as long as a segment): instances
    with their start burst (3 segments within 0.9 s), the gate, the anchor at the first feed, the next piece re-timed
    ahead. -> (log, samples): samples are (wall time, content published so far, the last 3 pieces, pieces, e)"""
    now, edge, inst, hold, hold_at, out, k, ever, staged, pieces, samples, log = 0.0, None, None, None, 0.0, None, 0, False, None, [], [], []

    def sample():
        samples.append((now, sum(d for _, d, _ in pieces), sum(d for _, d, _ in pieces[-3:]), len(pieces), edge - now))

    def publish(dur, kind, ident, cost):
        nonlocal now, edge, staged
        if staged and staged[:3] == (len(pieces), kind, ident):
            cost = max(0.0, staged[3] - now) + 0.01
        staged = None
        now += cost
        if edge is not None:
            sample()
        edge = (now if edge is None else edge) + dur
        pieces.append((now, dur, kind))
        sample()
        log.append((now, kind, ident))
    while now < T:
        st = script(now)
        if inst is None and st != 'down':
            k += 1
            inst = {'alive': True, 'produced': False, 'ready': [], 'k': k, 'seg': seg, 'nxt': now + 3.0, 'boost': 2, 'last': None}
        if inst and inst['alive']:
            if st == 'down':
                inst['alive'] = False
                if inst['last'] is not None and min(seg, now - inst['last']) - 0.2 > 0:
                    inst['ready'].append(min(seg, now - inst['last']) - 0.2)
            elif st == 'freeze':
                inst['nxt'] = max(inst['nxt'], now + seg)
            elif now >= inst['nxt']:
                inst['ready'].append(seg)
                inst['last'] = now
                if inst['boost'] > 0:
                    inst['boost'] -= 1
                    inst['nxt'] += 0.45
                else:
                    inst['nxt'] += seg / {'slow': 0.9, 'burst': 2.0}.get(st, 1.0)
        if hold == 'rendering' and now >= hold_at:
            hold = 'ready'
        if edge is not None:
            sample()
        acts = (app.canvas_tick(edge - now - app.CANVAS_LEAD, inst, hold, out) if ever
                else [('live', len(inst['ready']))] if inst and inst['ready'] else [])
        for a in acts:
            if a[0] == 'live':
                for _ in range(a[1]):
                    publish(inst['ready'].pop(0), 'live', inst['k'], 0.14)
                inst['produced'], out, hold = True, None, None
                if not ever and len(pieces) >= 3:
                    ever, edge = True, now + app.CANVAS_LEAD + pieces[-1][1]
            elif a[0] == 'cut':
                log.append((now, 'cut-' + a[1], inst['k']))
                inst = None
            elif a[0] == 'hold' and hold is None:
                hold, hold_at = 'rendering', now + hold_secs
            elif a[0] == 'fill':
                out = out or {'hold_s': 0, 'slate': False}
                out['hold_s' if a[1] == 'hold' else 'slate'] = (out['hold_s'] + seg) if a[1] == 'hold' else True
                publish(seg, a[1], None, fill_cost(now))
        if inst and not inst['alive'] and not inst['ready']:
            inst = None
            if ever and hold is None:
                hold, hold_at = 'rendering', now + hold_secs
        if ever:
            if inst and inst['ready']:
                want = (len(pieces), 'live', inst['k'])
            elif inst and inst['alive'] and inst['produced'] and edge - now - app.CANVAS_LEAD >= -1:
                want = None
            else:
                want = next(((len(pieces), a[1], None) for a in app.canvas_tick(-1e-3, None, hold, out) if a[0] == 'fill'), None)
            if want and (not staged or staged[:3] != want):
                staged = want + (now + (0.14 if want[1] == 'live' else fill_cost(now)),)
        now += 0.25
    return log, samples


def sim_check(name, script, floor=1.0, **kw):
    """The sim's rules hold, and a push connecting at ANY moment after the first feed (3 pieces back, then real time,
    ffmpeg's 0.5 s initial burst; not while those 3 are not whole: logo_feed) never has less than floor seconds published
    ahead of where it reads."""
    log, samples = sim(script, **kw)
    cut, seen_slate = set(), False
    for t, kind, k in log:
        if kind.startswith('cut'):
            cut.add(k)
        if kind == 'live':
            assert k not in cut, f'{name}: instance {k} went out after it was cut'
            seen_slate = False
        seen_slate = seen_slate or kind == 'slate'
        assert not (kind == 'hold' and seen_slate), f'{name}: a hold after the slate in one outage'
    feed = next(i for i, x in enumerate(samples) if x[3] >= 3)
    worst = (99, 0, 0)
    for i in range(feed, len(samples)):
        tc, pos_c, last3 = samples[i][:3]
        if last3 < 3 * kw.get('seg', 2.0) - 0.5:
            continue
        low = min((pos - (pos_c - last3 + 0.5 + t - tc), t) for t, pos, _, _, _ in samples[i:] if t - tc <= 60)
        worst = min(worst, (low[0], tc, low[1]))
    assert worst[0] >= floor, f'{name}: a push that joined at {worst[1]:.1f}s has {worst[0]:.2f}s ahead of it at {worst[2]:.1f}s'
    es = [x[4] for x in samples[feed + 1:]]
    return [x[1] for x in log], min(es), max(es)


def main():
    # ---- the rule (canvas_tick): the sim's scenarios with a push joining at every moment (the margin it reads with),
    # the two bugs and the burst case the first sim found, and the gate ----
    T = app.canvas_tick
    assert (app.CANVAS_LEAD, app.CANVAS_HOLD, app.CANVAS_LATE, app.CANVAS_AHEAD, app.CANVAS_HOLD_WAIT) == (3, 8, 1.5, 10, -1.5), \
        'the sim was run with these'
    LEAD, drop = app.CANVAS_LEAD, (lambda t: 'down' if 20 <= t < 60 else 'up')
    for name, script, kw in (('steady', lambda t: 'up', {}), ('drop 20-40 s', lambda t: 'down' if 20 <= t < 40 else 'up', {}),
                             ('drop, slow hold render 3 s', lambda t: 'down' if 20 <= t < 40 else 'up', {'hold_secs': 3.0}),
                             ('slow 0.9x', lambda t: 'slow', {}), ('flapping every 7 s', lambda t: 'down' if int(t) % 7 < 2 else 'up', {}),
                             ('10 drops', lambda t: 'down' if t > 15 and t % 15 < 6 else 'up', {}),
                             ('fillers at 0.7x for 3 s at the slate', drop, {'fill_cost': lambda t: 2.0 / 0.7 if 30 <= t < 33 else 0.07}),
                             ('fillers at 0.7x for 3 s mid-slate', drop, {'fill_cost': lambda t: 2.0 / 0.7 if 36 <= t < 39 else 0.07}),
                             ('fillers at 0.7x for 3 s on the hold', drop, {'fill_cost': lambda t: 2.0 / 0.7 if 24 <= t < 27 else 0.07})):
        k, emin, emax = sim_check(name, script, **kw)
        assert LEAD - 2 <= emin and emax <= LEAD + 2.0 + 0.05, f'{name}: the edge left its lead: e in [{emin:.2f}, {emax:.2f}]'
    k = sim_check('drop 20-40 s', lambda t: 'down' if 20 <= t < 40 else 'up')[0]
    assert 'hold' in k and 'slate' in k, k
    k = sim_check('short drop (repull)', lambda t: 'down' if 20 <= t < 23 else 'up')[0]
    assert 'hold' in k and 'slate' not in k, f'a re-pull of ~3 s is covered by the hold alone (8 s): {k}'
    assert 'cut-late' in sim_check('freeze 30-50 s', lambda t: 'freeze' if 30 <= t < 50 else 'up')[0]
    assert 'cut-ahead' in sim_check('burst 2x 30-60 s', lambda t: 'burst' if 30 <= t < 60 else 'up')[0]
    live = {'alive': True, 'produced': True, 'ready': [], 'seg': 2.0}
    # the gate: a piece goes out only while the edge is under the lead (e here is edge - now - LEAD)
    assert T(-0.1, {**live, 'ready': ['s1']}, None, None) == [('live', 1)]
    assert T(0.1, {**live, 'ready': ['s1', 's2']}, None, None) == [], 'at the lead: it waits in the queue'
    # bug B: "ahead" is decided BEFORE what is ready is published - and it is the queue, not the edge
    assert T(-0.1, {**live, 'ready': ['s'] * 6}, None, None) == [('cut', 'ahead')], '12 s waiting: a burst'
    assert T(-0.1, {**live, 'ready': ['s'] * 4, 'seg': 2.1333}, None, None) == [('live', 1)], 'a start burst (8.5 s) only waits'
    assert T(-0.1, {**live, 'produced': False, 'ready': ['s'] * 6}, None, None) == [('live', 1)], 'nothing out yet: never cut'
    # bug A: the instance ended at EOF with nothing left: the hold is started now, and the slate waits for it
    ended = {'alive': False, 'produced': True, 'ready': [], 'seg': 2.0}
    assert T(-0.2, ended, None, None) == [('hold',), ('wait',)], T(-0.2, ended, None, None)
    assert T(-0.2, ended, 'ready', None) == [('fill', 'hold')]
    assert T(0.1, ended, 'ready', None) == [], 'a filler waits for the lead too'
    assert T(-1.6, ended, 'rendering', None) == [('fill', 'slate')], 'not rendered by -1.5: the slate, never a gap'
    assert T(-0.2, None, 'ready', {'hold_s': 0, 'slate': True}) == [('fill', 'slate')], 'no hold after the slate'
    assert T(-0.2, None, 'ready', {'hold_s': 8.5, 'slate': False}) == [('fill', 'slate')], 'the hold is 8 s at most'
    # late: cut, and what replaces it in the same tick
    assert T(-1.6, live, None, None) == [('cut', 'late'), ('hold',), ('fill', 'slate')]
    assert T(-1.6, live, 'ready', None) == [('cut', 'late'), ('fill', 'hold')]
    assert T(-1.4, live, 'ready', None) == [], 'within LATE: the push\'s margin carries it'
    assert T(-0.6, live, None, None) == [('hold',)], 'speculative hold: the instance may be about to fall over'
    assert T(None, {'alive': True, 'produced': False, 'ready': [], 'seg': 2.0}, None, None) == [], 'nothing before the first picture'
    app.CANVAS_HOLD = 2.0       # (the scenes below: 1 hold piece of 2.13 s, then the slate)

    # ---- the filler length and the one encode (measured: audio exactly as long as video, in whole AAC frames) ----
    assert app.canvas_fill(25) == (24, 46080) and app.canvas_fill(30) == (32, 51200) and app.canvas_fill(50) == (48, 46080)
    assert 'LOGO_FPS' in refused(lambda: app.canvas_fill(29))
    # ... and refused at boot (check_config): 24/48 fps fit a filler only as 5.3 s pieces, 29.97 is no int at all
    keep = app.LOGO_FPS
    try:
        for bad in ('24', '48', '20', '29.97', 'abc'):
            app.LOGO_FPS = bad
            assert f'LOGO_FPS must be empty, 25, 30, 50 or 60 (got {bad!r})' in refused(app.check_config, SystemExit), bad
        for good in ('', '25', '30', '50', '60'):
            app.LOGO_FPS = good
            assert 'LOGO_FPS' not in refused(app.check_config, SystemExit), good
    finally:
        app.LOGO_FPS = keep
    # LOGO_CANVAS=0 must stay main exactly: the logo encoder's defaults are main's (a change of them is its own decision)
    if not os.environ.get('LOGO_PRESET') and not os.environ.get('LOGO_KBPS'):
        assert (app.LOGO_PRESET, app.LOGO_KBPS) == ('veryfast', 6000), (app.LOGO_PRESET, app.LOGO_KBPS)
    # the flag and its knobs reach the container: every compose file passes them to web (run with the compose files
    # mounted next to app/, as /docker-compose*.yml or ../docker-compose*.yml - otherwise said, not passed silently)
    composes = sorted(Path(app.__file__).resolve().parent.parent.glob('docker-compose*.yml'))
    composes = [x for x in composes if x.name != 'docker-compose.rtmp.yml']
    if not composes:
        print('test_canvas: NOT CHECKED - the compose files are not mounted next to app/ (the env they pass to web)')
    for f in composes:
        web = re.search(r'\n  web:\n(.*?)(?=\n  \w[\w-]*:\n|\Z)', f.read_text(), re.S).group(1)
        for line in ('LOGO_CANVAS: ${LOGO_CANVAS:-0}', 'LOGO_FPS: ${LOGO_FPS:-}', 'CANVAS_HOLD_S: ${CANVAS_HOLD_S:-}',
                     'CANVAS_LEAD: ${CANVAS_LEAD:-}', 'LOGO_PRESET: ${LOGO_PRESET:-veryfast}', 'LOGO_KBPS: ${LOGO_KBPS:-6000}'):
            assert re.search(r'^\s+' + re.escape(line) + r'(\s|$)', web, re.M), f'{f.name}: web has no "{line}"'
    if composes:
        assert len(composes) == 3, [x.name for x in composes]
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

    # ---- a piece's sound and picture END together (within half an AAC frame): an instance that ends at EOF writes more
    # picture than sound (measured 50-200 ms: a hole in the sound at every live->hold switch). The longer stream's last
    # packets go - the picture's always, the sound's only on a filler or an instance's last piece; T moves by the frames kept
    def published(fn):
        n = len(remux())
        fn()
        return remux()[n:]
    p = src / 'tail_short_audio.ts'
    p.write_text('live 1 7 15 4.900000 a=18')             # 0.500 s of picture, 0.384 s of sound
    f0 = c['frames']
    r, = published(lambda: app.canvas_publish(c, p, 'live', tail=True))
    av = r['argv']
    assert av[av.index('-bsf:v') + 1] == 'noise=drop=gte(n\\,11)' and av[av.index('-bsf:a') + 1] == 'noise=drop=gte(n\\,17)', av
    assert c['frames'] == f0 + 11 and abs(c['items'][-1][1] - 11 / 30) < 1e-9, (c['frames'] - f0, c['items'][-1])
    v_end, a_end = 4.9 + 11 / 30, 4.9 + 17 * 1024 / 48000
    assert abs(v_end - a_end) <= 512 / 48000, 'the ends meet within half an AAC frame'
    r, = published(lambda: app.canvas_publish(c, src / 'seg_00002.ts', 'live'))
    assert abs(float(r['off']) + 2.4 - (app.CANVAS_T0 + (f0 + 11) / 30)) < 2e-6, 'the next piece starts where the kept frames end'
    p.write_text('live 1 8 15 5.400000 a=26')             # 0.555 s of sound for 0.5 s of picture
    r, = published(lambda: app.canvas_publish(c, p, 'live'))
    assert '-bsf:a' not in r['argv'] and '-bsf:v' not in r['argv'], 'inside an instance the next piece carries that sound on'
    p.write_text('live 1 9 15 5.900000 a=26')
    r, = published(lambda: app.canvas_publish(c, p, 'live', tail=True))
    assert r['argv'][r['argv'].index('-bsf:a') + 1] == 'noise=drop=gte(n\\,23)' and '-bsf:v' not in r['argv'], r['argv']  # 23 x 21.3 ms = 0.491 s
    p.write_text('live 1 11 20 7.000000 a=29')            # NOT the last piece: 0.667 s of picture, its sound stops at 0.619 s
    r, = published(lambda: app.canvas_publish(c, p, 'live'))
    av = r['argv']   # picture to 18 frames (0.600 s); the 18.7 ms of sound past it would run on into the next piece or the hold
    assert av[av.index('-bsf:v') + 1] == 'noise=drop=gte(n\\,18)' and av[av.index('-bsf:a') + 1] == 'noise=drop=gte(n\\,28)', av
    assert abs(28 * 1024 / 48000 - 18 / 30) <= 512 / 48000, 'the ends meet within half an AAC frame'
    p.write_text('slate 32 1.400000 a=52')               # a filler whose sound runs 43 ms long, after its priming packet
    r, = published(lambda: app.canvas_publish(c, p, 'slate'))
    assert r['argv'][r['argv'].index('-bsf:a') + 1] == 'noise=drop=not(n)+gte(n\\,51)', r['argv']
    p.write_text('live 1 10 3 6.400000 a=0')              # an instance's last 0.1 s, with no sound left to go with it
    before = (c['seq'], c['frames'], list(c['items']))
    assert not published(lambda: app.canvas_publish(c, p, 'live', tail=True)) and (c['seq'], c['frames'], c['items']) == before, \
        'not aired, and nothing moves'
    why = refused(lambda: app.canvas_publish(c, p, 'live'))
    assert 'ไม่มีเสียง' in why and (c['seq'], c['frames'], c['items']) == before, 'anywhere else that is a fault, said'

    # ---- a return of live picture starts where the picture really is: an instance's read of MediaMTX gets the sound at
    # once and the picture only from the sender's next keyframe (measured 0.1-3.6 s later, end to end; YouTube: a
    # keyframe every 5 s). No picture is made up for that stretch (fps start_time=0 back-filled it with copies of the
    # first frame: the picture frozen on a frame up to a GOP early, a flash 32-437 ms before its beep) and the sound
    # before the first picture is dropped with it (more than half an AAC frame before it), not aired over nothing ----
    assert 'start_time' not in app.canvas_head(30) and 'start_time' not in app.canvas_head(25), app.canvas_head(30)
    cmd = app.canvas_cmd('main', {'path': str(tmp / 'logo.png'), 'corner': 'tr', 'size': 12}, tmp / 'enc-x', 'srt', 30)
    assert cmd[cmd.index('-fps_mode') + 1] == 'passthrough' and cmd.index('-fps_mode') < cmd.index('-f', cmd.index('-fps_mode')), \
        "ffmpeg's own CFR sync (the default for HLS) back-fills the first picture just the same"
    # (the check above holds wherever -fps_mode sits; before an -i it is an input option and 9.1 refuses to start: rc 234,
    # "cannot be applied to input url" - no instance would ever start)
    assert cmd.index('-fps_mode') > max(i for i, x in enumerate(cmd) if x == '-i'), ('an output option of the HLS output', cmd.index('-fps_mode'))
    # it starts at the first frame that also starts an AAC frame: the instance's keyframes (every 64 frames from it) and its
    # sound then split into pieces that end together (measured: 0.0 ms at every join; without it 14.7 ms of sound ran on)
    assert app.canvas_head(30).endswith(',fps=30,select=gt(selected_n\\,0)+not(mod(round(t*30)\\,16))'), app.canvas_head(30)
    assert app.canvas_head(25).endswith(',fps=25,select=gt(selected_n\\,0)+not(mod(round(t*25)\\,8))'), app.canvas_head(25)
    for F in (25, 30, 50, 60):
        step = int(app.canvas_head(F).rsplit(',', 1)[1].rstrip(')'))
        assert step * 48000 % (F * 1024) == 0 and 2 * app.canvas_fill(F)[0] % step == 0, (F, step)
    p.write_text('live 1 0 40 2.766667 lead=1.3')         # instance 1's first piece: picture from 2.767 s, sound from 1.445 s
    f0 = c['frames']
    r, = published(lambda: app.canvas_publish(c, p, 'live'))
    av = r['argv']   # 62 packets start more than half an AAC frame before the picture: 61 x 21.3 ms of sound + the priming one
    assert av[av.index('-bsf:a') + 1] == 'noise=drop=lt(n\\,62)' and '-bsf:v' not in av, av
    assert c['frames'] == f0 + 40, 'every frame of it airs, its first one at T'
    kept_a0 = 2.766667 - 1024 / 48000 - 1.3 + 62 * 1024 / 48000
    assert abs(kept_a0 - 2.766667) <= 512 / 48000, ('the first sound kept starts with the first picture', kept_a0)
    p.write_text('live 1 1 64 4.233333')                  # its next piece: nothing of its sound is dropped
    r, = published(lambda: app.canvas_publish(c, p, 'live'))
    assert '-bsf:a' not in r['argv'], r['argv']

    # ---- each filler file is probed once (path, size, mtime_ns): the slate is the same file all outage long ----
    sl = src / 'slate.ts'
    sl.write_text('slate 64 1.400000')
    (tmp / 'probes').unlink(missing_ok=True)
    for _ in range(3):
        app.canvas_publish(c, sl, 'slate')
    app.canvas_publish(c, src / 'seg_00003.ts', 'live')
    app.canvas_publish(c, src / 'seg_00003.ts', 'live')
    probes = (tmp / 'probes').read_text().split()
    assert probes.count(str(sl)) == 1 and probes.count(str(src / 'seg_00003.ts')) == 2, probes
    time.sleep(0.01)
    sl.write_text('slate 64 1.400000 ')                    # re-rendered: another file
    app.canvas_publish(c, sl, 'slate')
    assert (tmp / 'probes').read_text().split().count(str(sl)) == 2

    # ---- the next piece is re-timed ahead, off the tick (canvas_stage), and landed by a rename at the gate; one that
    # another piece took the place of is thrown away, never aired; one that could not be re-timed is said at the gate ----
    def staged_done():
        until(lambda: c['staged'] is None or c['staged']['done'], 'the stage thread')
    c['staged'] = None
    n, seq = len(remux()), c['seq']
    app.canvas_stage(c, sl, 'slate', False)
    staged_done()
    assert len(remux()) == n + 1 and re.search(rf'/p{seq:06d}\.[0-9a-f]{{8}}\.ts\.stage\.tmp$', remux()[-1]['out']), remux()[-1]['out']
    app.canvas_publish(c, sl, 'slate')
    assert len(remux()) == n + 1 and c['seq'] == seq + 1 and (c['dir'] / 'pub' / f'p{seq:06d}.ts').is_file(), 'landed, not re-timed again'
    assert not list((c['dir'] / 'pub').glob('*.stage*'))
    app.canvas_stage(c, sl, 'slate', False)
    staged_done()
    stale = c['staged']['path']
    assert stale.is_file()
    app.canvas_publish(c, src / 'seg_00004.ts', 'live')      # live came back: it takes that place
    assert not stale.exists() and c['staged'] is None and 'live 1 4 ' in (c['dir'] / 'pub' / c['items'][-1][0]).read_text()
    app.canvas_stage(c, sl, 'slate', False)
    app.canvas_publish(c, src / 'seg_00005.ts', 'live')      # ... also while it is still being written
    until(lambda: not list((c['dir'] / 'pub').glob('*.stage*')), 'the stale stage to remove its own file')
    (tmp / 'remuxfail').touch()
    app.canvas_stage(c, sl, 'slate', False)
    staged_done()
    before = (c['seq'], c['frames'], list(c['items']))
    why = refused(lambda: app.canvas_publish(c, sl, 'slate'))
    assert 'remux refused' in why and (c['seq'], c['frames'], c['items']) == before and c['staged'] is None, why
    (tmp / 'remuxfail').unlink()
    # the same seq staged again while the first remux still runs (the next piece changed: the slate, then live is back):
    # each job writes its own file - the old one never writes into the piece the gate airs, nor deletes the new one's file
    (tmp / 'remuxslow').write_text(str(sl))
    seq, live6 = c['seq'], src / 'seg_00006.ts'
    t_slow = time.time()
    app.canvas_stage(c, sl, 'slate', False)
    old = c['staged']
    until(lambda: any(r['src'] == str(sl) and r['t'] >= t_slow for r in remux()), 'the slow remux to start')
    time.sleep(0.2)                                          # (it has its file open now, and sleeps)
    app.canvas_stage(c, live6, 'live', False)
    new = c['staged']
    staged_done()
    app.canvas_publish(c, live6, 'live')
    aired = c['dir'] / 'pub' / f'p{seq:06d}.ts'
    body = aired.read_text()
    assert body.startswith('live 1 6 ') and c['seq'] == seq + 1, body
    until(lambda: old['done'], 'the old remux to end', timeout=5)
    time.sleep(0.05)
    assert aired.read_text() == body, f'the aired piece was written into after it went out: {aired.read_text()!r}'
    assert not list((c['dir'] / 'pub').glob('*.stage*')), list((c['dir'] / 'pub').glob('*.stage*'))
    assert new is not old and new['path'] != old['path'] and old['err'] is None and old['kept'], (old, new)
    (tmp / 'remuxslow').unlink()

    # ---- canvas_fault: in the event log (once a minute per reason: a fault repeating every tick must not bury it) ----
    fu = {'stage': 'faultunit', 'fault': None}
    app.canvas_fault(fu, 'ทดสอบ: ข้อขัดข้องของภาพต่อเนื่อง')
    app.canvas_fault(fu, 'ทดสอบ: ข้อขัดข้องของภาพต่อเนื่อง')
    assert [e['text'] for e in app.rs_log('faultunit')].count('ทดสอบ: ข้อขัดข้องของภาพต่อเนื่อง') == 1, app.rs_log('faultunit')
    assert fu['fault'][1] == 'ทดสอบ: ข้อขัดข้องของภาพต่อเนื่อง'

    # ---- a push never starts 3 pieces back from an instance's short last piece (it would have ~2 s less to go on for
    # as long as it runs): logo_feed waits for 3 whole pieces ----
    g = {'stage': 'guard', 'canvas': True, 'feed': '/x/pub/out.m3u8', 'items': [('a', 2.133), ('b', 2.133), ('c', 0.3)]}
    app.LOGO_RUN['guard'] = g
    try:
        assert app.logo_feed('guard') is None
        g['items'] += [('d', 2.133)]
        assert app.logo_feed('guard') is None
        g['items'] += [('e', 2.133), ('f', 2.133)]
        assert app.logo_feed('guard') == '/x/pub/out.m3u8'
        g['items'] = [('a', 0.5), ('b', 0.5), ('c', 0.5)]
        assert app.logo_feed('guard') == '/x/pub/out.m3u8', 'whole pieces of any length'
    finally:
        app.LOGO_RUN.pop('guard', None)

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
    stage_up('main')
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
    keep_min, app.RECONNECT_MIN = app.RECONNECT_MIN, 0.2   # (the slate now comes ~2 pieces after the drop, past 1.8 s: the
    stage_off('main')                                       # clean row must still be waiting when the stage returns)
    rows, end = set(), time.time() + 10
    es = []
    while time.time() < end and 'slate' not in rows:
        rows.add(shown('main', a))
        es.append(canvas()['edge'] - time.time())
        assert view('main', a)['status'] == 'streaming' and view('main', b)['status'] == 'streaming', view('main', a)
        time.sleep(0.02)
    assert rows >= {'live', 'hold', 'slate'}, rows
    for _ in range(150):                    # and a few slate pieces
        es.append(canvas()['edge'] - time.time())
        time.sleep(0.02)
    LEAD = app.CANVAS_LEAD
    assert LEAD - 1.0 <= min(es) and max(es) <= LEAD + 64 / 30 + 0.3, \
        f'the edge held at the lead through live, hold and slate: e in [{min(es):.2f}, {max(es):.2f}], lead {LEAD}'
    assert any(r['out'].endswith('.stage.tmp') for r in remux()), 'fillers re-timed ahead, off the tick'
    raw = app.logo_live('main')
    wait('main', cl, 'waiting')
    assert 'เวทีไม่มีสัญญาณ' in view('main', cl)['text'], 'the clean row waits for the stage, exactly as before'
    stage_on('main')
    until(lambda: shown('main', a) == 'live', 'live again')
    until(lambda: len(lcalls('main')) == 2, 'a second instance')
    wait('main', cl, 'streaming')
    app.RECONNECT_MIN = keep_min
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
    assert enc[enc.index('-bf') + 1] == '0', 'no B-frames: a piece is trimmed by its last frames in file order'
    assert 'h264_metadata=video_full_range_flag=0:colour_primaries=1' in enc[enc.index('-bsf:v') + 1]
    for cmd in (sl, ho):     # a filler is one instance segment (one GOP): 64 frames, 100 AAC frames at 30 fps
        assert cmd[cmd.index('-frames:v') + 1] == '64' and 'atrim=end_sample=102400' in cmd[cmd.index('-filter_complex') + 1], cmd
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
    # min_hard_comp=0.02: each lost source AAC frame filled with silence (at the default 0.1 the sound crept 21 ms earlier
    # per lost frame, up to -100 ms: measured on 9.1)
    assert app.logo_filter(cfg, app.canvas_head(30)) + ';[0:a:0]aresample=48000:async=1:min_hard_comp=0.02:first_pts=0[a]' \
        == inst[inst.index('-filter_complex') + 1]
    assert 'scale=1920:1080:force_original_aspect_ratio=decrease:reset_sar=1,pad=' in app.canvas_head(30), \
        'fit by the display aspect: an anamorphic source (1440x1080 SAR 4:3) must not air squeezed'
    assert 'omit_endlist' not in inst[inst.index('-hls_flags') + 1], 'its ENDLIST tells its last piece'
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

    # ---- an instance's last piece is known by its playlist's ENDLIST, not by its process being gone: ffmpeg tears down
    # after its trailer, and a last piece seen meanwhile went out as one more inside the instance, its long sound untrimmed ----
    plan(logo={'main': ['last2.6:26:1.5', 'ok']})       # its last segment: 0.5 s of picture, 0.555 s of sound
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: any(r['body'].startswith('live 1 ') and 'a=26' in r['body'] for r in remux()), 'its last piece re-timed')
    r = next(r for r in remux() if r['body'].startswith('live 1 ') and 'a=26' in r['body'])
    assert '-bsf:a' in r['argv'] and r['argv'][r['argv'].index('-bsf:a') + 1] == 'noise=drop=gte(n\\,23)', r['argv']
    stop_all()
    # ... and a last piece with no sound at all (1 frame of an EOF): not aired, logged - not a fault in the bar
    plan(logo={'main': ['last2.6:0:0', 'ok']})
    t0 = time.time()
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: ('live', 2) in kinds(), 'the next instance on air')
    assert not any('a=0' in x['body'] for x in AIRED), 'the soundless last piece never went out'
    assert not any('ไม่มีเสียง' in x for x in texts_since('main', t0)) and 'canvas:main:fault' not in app.WARNINGS, texts_since('main', t0)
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
    assert not [r for r in AIRED if r['body'].startswith('live 1 ') and r['t'] > cut_at], 'a cut instance never goes out again'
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
    assert any('ภาพมาเร็วกว่าเวลาจริง' in x for x in texts_since('main', t0)) and emax < app.CANVAS_LEAD + 0.5 + 0.3, \
        f'the burst waited in the queue, the edge stayed at the lead: e max {emax:.2f}'
    until(lambda: ('live', 2) in kinds(), 'a fresh instance at the live edge')
    stop_all()

    # ---- push join lines (expected 0 with the canvas): counted, said in the event log and the bar, kept out of the
    # lines that explain a failure, and the push stays "streaming" ----
    plan(push={'k-yt': ['joins', 'hang']})
    t0 = time.time()
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: f'canvas-joins:main:{a}' in app.WARNINGS, 'the join bar')
    run = app.RESTREAM_RUN[('main', a)]
    assert run['joins'] == 2 and view('main', a)['status'] == 'streaming' and 'discontinuity' not in (view('main', a)['text'] or '')
    assert any('ควรเป็น 0' in x for x in texts_since('main', t0)) and 'ควรเป็น 0' in app.WARNINGS[f'canvas-joins:main:{a}']
    # its text counts "in this connection": a new connection without join faults clears it
    (tmp / 'pushdrop-k-yt').touch()
    until(lambda: count('k-yt') == 2 and view('main', a)['status'] == 'streaming', 'the push connected again')
    time.sleep(0.5)
    assert f'canvas-joins:main:{a}' not in app.WARNINGS and app.RESTREAM_RUN[('main', a)]['joins'] == 0, app.WARNINGS
    stop_all()
    assert f'canvas-joins:main:{a}' not in app.WARNINGS, 'the bar goes with the push'

    # ---- canvas_publish raises once: in the bar, and the canvas carries on; raising every time: the watch calls the
    # canvas stuck (the pushes' own checks then leave them alone) ----
    keep_stuck, app.CANVAS_STUCK = app.CANVAS_STUCK, 2.5
    real_pub, boom = app.canvas_publish, []

    def flaky(c, src, kind, tail=False):
        if c['ever'] and not boom:
            boom.append(1)
            raise ClipError('ทดสอบ: ต่อชิ้นภาพไม่ได้หนึ่งครั้ง')
        return real_pub(c, src, kind, tail)
    plan()
    app.canvas_publish = flaky
    try:
        start('main', [a])
        wait('main', a, 'streaming')
        until(lambda: 'ทดสอบ: ต่อชิ้นภาพไม่ได้หนึ่งครั้ง' in app.WARNINGS.get('canvas:main:fault', ''), 'the fault in the bar')
        n = len(remux())
        until(lambda: len(remux()) > n + 2, 'the canvas carrying on')

        def dead(c, src, kind, tail=False):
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

    # ---- a fault that repeats every tick reaches the bar with its CURRENT reason: on the slate every tick publishes, so
    # once nothing can be re-timed every tick raises - the bar is built after the tick's work, not inside it ----
    plan()
    start('main', [a])
    wait('main', a, 'streaming')
    stage_off('main')
    until(lambda: shown('main', a) == 'slate', 'on the slate')
    (tmp / 'remuxfail').write_text('ทดสอบ เหตุผลที่หนึ่ง')
    until(lambda: 'ทดสอบ เหตุผลที่หนึ่ง' in app.WARNINGS.get('canvas:main:fault', ''), 'the fault in the bar', timeout=8)
    (tmp / 'remuxfail').write_text('ทดสอบ เหตุผลที่สอง')
    until(lambda: 'ทดสอบ เหตุผลที่สอง' in app.WARNINGS.get('canvas:main:fault', ''), 'the bar following the current reason', timeout=8)
    (tmp / 'remuxfail').unlink()
    stage_on('main')
    stop_all()

    # ---- a hold that cannot be published is not tried again every tick for ever: failed and said, the slate goes out ----
    plan()
    t0 = time.time()
    start('main', [a])
    wait('main', a, 'streaming')
    (tmp / 'holdremuxfail').touch()
    stage_off('main')
    until(lambda: 'slate' in kinds(), 'the slate after a hold that cannot go out', timeout=10)
    assert 'hold' not in kinds() and any('ทำภาพค้างไม่ได้' in x for x in texts_since('main', t0)), (kinds(), texts_since('main', t0))
    assert count('k-yt') == 1 and view('main', a)['status'] == 'streaming'
    (tmp / 'holdremuxfail').unlink()
    stage_on('main')
    stop_all()

    # ---- an instance that cannot even be started (ffmpeg missing, out of memory). Before the first picture: run_logo's
    # rule, tried twice and the ticked rows stop with the reason - never "connecting" for ever ----
    real_cmd = app.canvas_cmd
    try:
        app.canvas_cmd = lambda *x: ['/nonexistent/lccanvas-ffmpeg']
        plan()
        start('main', [a])
        v = gone('main', a, timeout=15)
        assert v['status'] == 'stopped' and 'ใส่โลโก้ไม่ได้' in v['text'] and 'เริ่ม ffmpeg ไม่ได้' in v['text'] and not calls('k-yt'), v
        stop_all()
        # after it: said in the bar, its directory gone, and the hold and the slate keep going out in the same ticks
        app.canvas_cmd = real_cmd
        plan()
        start('main', [a])
        wait('main', a, 'streaming')
        app.canvas_cmd = lambda *x: ['/nonexistent/lccanvas-ffmpeg']
        stage_off('main')
        until(lambda: canvas().get('inst') is None and shown('main', a) in ('hold', 'slate'), 'off live picture')
        stage_on('main')
        until(lambda: 'เริ่ม ffmpeg ไม่ได้' in app.WARNINGS.get('canvas:main:fault', ''), 'the failed start in the bar', timeout=8)
        n = len(AIRED)
        until(lambda: len(AIRED) >= n + 3, 'fillers still going out while every start fails', timeout=10)
        assert all(x['kind'] in ('hold', 'slate') for x in AIRED[n:]), kinds()
        assert not list(canvas()['dir'].glob('enc-*')), list(canvas()['dir'].glob('enc-*'))
        assert count('k-yt') == 1 and view('main', a)['status'] == 'streaming'
        app.canvas_cmd = real_cmd
        until(lambda: shown('main', a) == 'live', 'live again once an instance starts')
    finally:
        app.canvas_cmd = real_cmd
    stop_all()

    # ---- an instance that keeps ending by itself while the stage delivers (after the first picture): counted, and at
    # CANVAS_LATE_BAR in 10 minutes the yellow bar says so with ffmpeg's last reason (run_logo bars every one) ----
    plan(logo={'main': ['end2.2']})
    start('main', [a])
    until(lambda: 'canvas:main:ends' in app.WARNINGS, 'the bar of an instance that keeps ending', timeout=25)
    w = app.WARNINGS['canvas:main:ends']
    assert '3 ครั้ง' in w and 'ทั้งที่เวทียังส่งอยู่' in w and 'ล่าสุด: การอ่านสัญญาณเวที' in w, w
    assert count('k-yt') == 1 and view('main', a)['status'] == 'streaming'
    stop_all()

    # ---- the hold is rendered anew for every outage, from live that went out AFTER the last outage ended (a hold left
    # from an earlier outage would air a stale frame) ----
    plan()
    start('main', [a])
    wait('main', a, 'streaming')
    stage_off('main')
    until(lambda: 'hold' in kinds(), 'the first outage on hold')
    stage_on('main')
    until(lambda: ('live', 2) in kinds(), 'live after the first outage')
    first_end = max(x['seq'] for x in AIRED if x['kind'] != 'live')
    until(lambda: len([x for x in AIRED if x['kind'] == 'live' and x['seq'] > first_end]) >= 2, 'live pieces after it')
    t_off = time.time()
    stage_off('main')
    until(lambda: any(x['kind'] == 'hold' and x['t'] > t_off for x in AIRED), 'the second outage on hold')
    h = jlines('holds')[-1]
    seq2 = int(Path(h[h.index('-i') + 1]).name[1:7])
    assert seq2 > first_end and next(x for x in AIRED if x['seq'] == seq2)['body'].startswith('live 2 '), (h, first_end)
    stage_on('main')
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
    r0, t_drop = app.RESTREAM_RUN[('main', a)]['retries'], time.time()
    (tmp / 'pushdrop-k-yt').touch()
    until(lambda: count('k-yt') == 2 and view('main', a)['status'] == 'streaming', 'the ticked push back on the canvas', timeout=8)
    assert app.RESTREAM_RUN[('main', a)]['retries'] == r0 + 1 and any(
        e['text'].startswith('ช่องนี้หลุด: ') and 'Broken pipe' in e['text'] for e in events_since('main', t_drop)), \
        ('the platform dropping it is the destination\'s failure, counted and said with its reason', events_since('main', t_drop))
    time.sleep(app.RECONNECT_MIN * 60 + 0.5)
    argv = calls('k-yt')[-1]
    assert 'main' not in READY and view('main', a)['status'] == 'streaming' and argv[argv.index('-i') + 1] == canvas()['feed'], view('main', a)
    # ... and a platform that keeps refusing it on the slate fails it after RESTREAM_GIVEUP, exactly as without a canvas
    (tmp / 'plan.json').write_text(json.dumps({'k-yt': ['fail']}))
    (tmp / 'pushdrop-k-yt').touch()
    v = gone('main', a, timeout=10)
    assert v['status'] == 'failed' and 'Broken pipe' in v['text'] and 'main' not in READY, v
    app.CANVAS_SLATE_BAR = keep_bar

    # ---- a live set: a member on the slate is not ready, and the set's auto Go Live waits and says why ----
    stop_all()
    sid = app.save_show('main', {'name': 'ชุดภาพต่อเนื่อง', 'dests': [a], 'golive': 'auto'})['id']
    stage_up('main')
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
    # ... nor in its first moments: a push plays what is published ~3 pieces late, a Go Live now would air more slate
    assert 'ภาพสดเพิ่งกลับมา' in (app.canvas_not_live('main', a) or ''), app.canvas_not_live('main', a)
    until(lambda: app.canvas_not_live('main', a) is None, 'live published for as long as the last 3 pieces', timeout=8)
    assert app.show_golive('main', sid)['ok']
    app.show_stop('main', sid)
    gone('main', a)
    stop_all()

    # ---- session end: stopping the last ticked row ends the instance and a hold still rendering, and the directory goes ----
    plan()
    t0 = time.time()
    start('main', [a])
    wait('main', a, 'streaming')
    (tmp / 'holdslow').touch()
    d, inst_proc = canvas()['dir'], canvas()['inst']['proc']
    stage_off('main')
    until(lambda: (canvas().get('hold') or {}).get('proc') is not None, 'a hold rendering')
    hold_proc = canvas()['hold']['proc']
    # (a hold not rendered in time - a slow machine: the slate at once, never a gap, and the event log says why)
    until(lambda: any('ข้ามภาพค้าง' in x for x in texts_since('main', t0)), 'the slate saying it skipped the hold', timeout=10)
    assert any('ออกภาพพัก "รอสัญญาณ" แทน ช่องที่ใส่โลโก้ยังต่ออยู่' in x for x in texts_since('main', t0)), texts_since('main', t0)
    app.stop_restream('main', [a])
    stop_all()
    until(lambda: hold_proc.poll() is not None and inst_proc.poll() is not None and not d.exists(), 'everything of the canvas gone')
    stage_up('main')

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
    # ... and a slate the logo's PNG decoder said anything about, ffmpeg ending 0 all the same: refused just the same
    plan()
    (tmp / 'slatepng').touch()
    start('main', [a])
    v = gone('main', a)
    assert v['status'] == 'stopped' and 'ใส่โลโก้ไม่ได้' in v['text'] and '[png] IHDR' in v['text'] and not calls('k-yt'), v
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

    # ---- an instance that ends before the first feed takes what it published with it (canvas_reset): the first push
    # reads the next instance's pieces only ----
    plan(logo={'main': ['end0.8', 'ok']})
    start('main', [a])
    wait('main', a, 'streaming')
    assert ('live', 1) in kinds(), 'the first instance did publish before it ended'
    pl = Path(calls('k-yt')[0][calls('k-yt')[0].index('-i') + 1])
    listed = [x for x in pl.read_text().splitlines() if x and not x.startswith('#')]
    assert listed and all((pl.parent / x).read_text().startswith('live 2 ') for x in listed), [(pl.parent / x).read_text() for x in listed]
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
    stage_up('main')

    # ---- LOGO_CANVAS=0: the encoder of before, its own feed, nothing of the canvas ----
    app.LOGO_CANVAS = False
    try:
        plan()
        start('main', [a])
        wait('main', a, 'streaming')
        e = lcalls('main')[0]
        assert e[e.index('-c:a') + 1] == 'copy' and '/enc-' not in e[-1] and e[-1].endswith('/index.m3u8') and not remux(), e
        assert e[e.index('-preset') + 1] == app.LOGO_PRESET and e[e.index('-b:v') + 1] == f'{app.LOGO_KBPS}k' and \
            'omit_endlist' in e[e.index('-hls_flags') + 1], 'run_logo exactly as main (its defaults are checked above)'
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
