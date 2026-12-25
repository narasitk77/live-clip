"""Self-check for the logo on restream output (one logo per stage, a tick per destination, ONE encoder per stage
shared by every ticked destination). Fake ffmpegs and a fake MediaMTX: no network, no ffmpeg. What only a real
ffmpeg can show (the picture, the pace of the feed, a resolution change) is in the README's measured notes.
Run: python test_logo.py"""
import base64, hashlib, json, os, re, struct, subprocess, sys, tempfile, threading, time, zlib
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ['DATA_DIR'] = str(tmp / 'data')
os.environ['MEDIAMTX_API_PASS'] = 'mtx-secret-pass'
os.environ['LOGO_TMP'] = str(tmp / 'feed')
import app  # noqa: E402  (reads DATA_DIR at import)
from app import BadRequest, ClipError  # noqa: E402

# The push fake, as in test_restream.py: what it does is looked up by the stream key; it records its arguments.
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
with open(d + '/calls-' + key, 'a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
with open(d + '/allcalls-' + key, 'a') as f:     # (plan() never deletes these: the closing sweep sees every push)
    f.write(json.dumps(sys.argv[1:]) + '\n')
signal.signal(signal.SIGTERM, lambda *a: sys.exit(255))
src = sys.argv[sys.argv.index('-i') + 1]
if step == 'noinput' or (src.endswith('.m3u8') and not os.path.exists(src)):   # the feed is gone: ffmpeg cannot open it
    print(f'[in#0 @ 0x3] Error opening input: No such file or directory', file=sys.stderr)
    print(f'Error opening input file {src}.', file=sys.stderr)
    sys.exit(254)
t0 = time.time()
while True:
    t = max(0.05, time.time() - t0)
    print(f'total_size={int(t * 700000)}', file=sys.stderr)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if step == 'edge' and t < 0.5:
        print('[hls @ 0x1] Resumed reading at pts 12.3 with rate 1.050 after a lag of 1.2s', file=sys.stderr, flush=True)
    time.sleep(0.05)
''')
# The logo fake: with -frames:v it is a one-frame render (the preview at upload, or a frame of the feed for the page);
# otherwise it is the ENCODER of a stage and follows that stage's plan, one step per incarnation.
LFAKE = tmp / 'fake_logo.py'
LFAKE.write_text(r'''
import json, os, signal, sys, time
a = sys.argv[1:]
d = os.environ['FAKE_DIR']
if '-frames:v' in a:
    with open(d + '/renders', 'a') as f:
        f.write(json.dumps(a) + '\n')
    png = a[a.index('-i', a.index('-i') + 1) + 1] if a.count('-i') > 1 else None
    if png and b'WARNONLY' in open(png, 'rb').read():     # drawn all right, but the PNG decoder had something to say
        print('[png @ 0x1] 4 undecompressed bytes left in buffer', file=sys.stderr)
    if png and b'COLOURTAG' in open(png, 'rb').read():    # an Adobe RGB cHRM: said, and the same pixels drawn (ffmpeg 8.1.4)
        print('[png @ 0x1] unknown cHRM primaries', file=sys.stderr)
    if png and b'NODRAW' in open(png, 'rb').read():
        print('[png @ 0x1] inflate returned error -3', file=sys.stderr)
        print('Error while decoding stream #1:0', file=sys.stderr)
        sys.exit(1)
    if a[-1] == 'pipe:1':
        sys.stdout.buffer.write(b'\xff\xd8JPEG-of-' + os.path.basename(a[a.index('-i') + 1]).encode())
    else:
        open(a[-1], 'wb').write(b'\x89PNG-preview')
    sys.exit(0)
out = a[-1]
stage = os.path.basename(os.path.dirname(out)).rsplit('-', 1)[0]
plan = json.load(open(d + '/logoplan.json')).get(stage, ['ok'])
cnt = d + '/lcount-' + stage
n = int(open(cnt).read()) if os.path.exists(cnt) else 0
open(cnt, 'w').write(str(n + 1))
step = plan[min(n, len(plan) - 1)]
with open(d + '/lcalls-' + stage, 'a') as f:
    f.write(json.dumps(a) + '\n')
def bye(*_):
    open(d + '/lterm-' + stage, 'a').write('x')
    sys.exit(255)
signal.signal(signal.SIGTERM, bye)
lg = a[a.index('-i', a.index('-i') + 1) + 1]
if os.path.exists(lg) and b'COLOURTAG' in open(lg, 'rb').read():     # real ffmpeg says it each time it opens the logo
    print('[png @ 0x1] unknown cHRM primaries', file=sys.stderr, flush=True)
if step == 'badlogo':                   # a logo that passed the upload checks and still trips ffmpeg's decoder
    print('[png @ 0x1] inflate returned error -3', file=sys.stderr, flush=True)
    time.sleep(5)
    sys.exit(69)
if step == 'boom':                      # cannot even start (no libx264, a bad filter ...)
    print('Unknown encoder libx264', file=sys.stderr)
    sys.exit(1)
t0, seg, calm_from = time.time(), 0, None
while True:
    t = time.time() - t0
    if step != 'nofeed':
        seg += 1
        open(os.path.join(os.path.dirname(out), 'seg_%05d.ts' % seg), 'wb').write(b'ts')
        open(out + '.tmp', 'w').write('#EXTM3U\n' + ''.join('#EXTINF:2.0,\nseg_%05d.ts\n' % i for i in range(max(1, seg - 5), seg + 1)))
        os.replace(out + '.tmp', out)
    pos = t * (0.5 if step == 'slow' else 1.0)
    if not (step == 'freeze' and t > 0.3):
        print(f'out_time_us={int(pos * 1e6)}', file=sys.stderr)
    print('speed=%4.2fx' % (0.5 if step == 'slow' else 1.0), file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if step.startswith('end') and t > float(step[3:]):      # the READ of the stage ends cleanly (MediaMTX dropped the reader)
        sys.exit(0)
    if step == 'decerr' and t > 0.2:
        print('[h264 @ 0x5] concealing 1200 DC, 1200 AC, 1200 MV errors in P frame', file=sys.stderr)
        print('[mpegts @ 0x6] Non-monotonic DTS in output stream 0:1; previous: 100, current: 90; changing to 101', file=sys.stderr)
    if step == 'decgap':          # 8 broken pictures once there is a feed, a calm spell of 1 s, then broken pictures again
        if seg == 12 and calm_from is None:
            calm_from = t
        if 3 <= seg < 12 or (calm_from is not None and t > calm_from + 1.0):
            print('[h264 @ 0x5] concealing 1200 DC, 1200 AC, 1200 MV errors in P frame', file=sys.stderr, flush=True)
    if step == 'dtsdie':                                    # a sender with messy timestamps, then the read is lost
        print('[mpegts @ 0x6] Non-monotonic DTS in output stream 0:1; previous: %d, current: %d; changing to %d'
              % (seg * 10, seg * 10 - 5, seg * 10 + 1), file=sys.stderr, flush=True)
        if t > 0.4:
            print('[srt @ 0x9] Connection to the stage lost', file=sys.stderr, flush=True)
            sys.exit(1)
    if step.startswith('die') and t > float(step[3:]):
        print('[srt @ 0x9] Connection to the stage lost', file=sys.stderr)
        sys.exit(1)
    if os.path.exists(d + '/off-' + stage):     # the stage left: MediaMTX closes the read, ffmpeg ends as on any input end
        sys.exit(0)
    time.sleep(0.05)
''')
app.REPLAY_FFMPEG = [sys.executable, str(FAKE)]
app.LOGO_FFMPEG = [sys.executable, str(LFAKE)]
app.REPLAY_STEADY = 0.4
app.RESTREAM_PIN = 'test-pin-abc123'
app.RESTREAM_TICK = 0.05
app.RESTREAM_SAMPLE_GAP = 0.05
app.RESTREAM_MIN_GAP = 0.01
app.RESTREAM_FRESH = 0.2
app.RESTREAM_STALL = 0.5
app.RESTREAM_CONNECT = 0.6
app.LOGO_CONNECT = 0.6
app.RESTREAM_GIVEUP = 1.5
app.RESTREAM_LAG_WINDOW = 0.9
app.RESTREAM_LAG_MAX = 0.2
app.RESTREAM_WARN_AFTER = 0.3
app.RESTREAM_BACKOFF = (0.05, 0.05)
app.RECONNECT_MIN = 0.03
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


def png(w=40, h=20, ctype=6, broken=None, interlace=0, extra=b''):
    """A real PNG (the app checks it byte by byte); broken: 'crc' / 'pixels' / 'short'."""
    ch = {0: 1, 2: 3, 6: 4}[ctype]
    raw = b''.join(b'\x00' + bytes([200, 30, 30, 255][:ch]) * w for _ in range(h))
    if broken == 'short':
        raw = raw[:-10]
    def chunk(t, body, bad=False):
        return struct.pack('>I', len(body)) + t + body + struct.pack('>I', zlib.crc32(t + body) ^ (1 if bad else 0))
    data = zlib.compress(raw) + (b'\x00\x00\x00\x00' if broken == 'ztail' else b'')
    if broken == 'pixels':
        data = data[:10] + bytes(b ^ 0xFF for b in data[10:14]) + data[14:]
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, ctype, 0, 0, interlace))
            + (chunk(b'tEXt', extra) if extra else b'') + (chunk(b'acTL', struct.pack('>II', 2, 0)) if broken == 'apng' else b'')
            + chunk(b'IDAT', data, bad=broken == 'crc') + chunk(b'IEND', b'') + (b'x' if broken == 'after' else b''))


def b64(raw): return base64.b64encode(raw).decode()
def stage_on(name): READY.add(name); DELIVERING.add(name); (tmp / f'off-{name}').unlink(missing_ok=True)
def stage_off(name): READY.discard(name); DELIVERING.discard(name); (tmp / f'off-{name}').touch()


def plan(push=None, logo=None):
    for pat in ('count-*', 'calls-*', 'lcount-*', 'lcalls-*', 'lterm-*'):
        for f in tmp.glob(pat):
            f.unlink()
    (tmp / 'plan.json').write_text(json.dumps(push or {}))
    (tmp / 'logoplan.json').write_text(json.dumps(logo or {}))


def calls(key): f = tmp / f'calls-{key}'; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
def lcalls(stage): f = tmp / f'lcalls-{stage}'; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
def renders(): f = tmp / 'renders'; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def add(stage, name, key, logo=None):
    return app.save_restream_dest(stage, {'name': name, 'server': YT, 'key': key, **({} if logo is None else {'logo': logo})})['id']


def view(stage, did): return next(d for d in app.restream_state([stage])['stages'][stage]['dests'] if d['id'] == did)
def stage_view(stage): return app.restream_state([stage])['stages'][stage]


def wait(stage, did, status, timeout=8):
    end, seen = time.time() + timeout, []
    while time.time() < end:
        v = view(stage, did)
        if not seen or seen[-1] != v['status']:
            seen.append(v['status'])
        if v['status'] == status:
            return v
        time.sleep(0.01)
    raise AssertionError(f'{did[:6]} never reached {status}: saw {seen}, now {view(stage, did)}')


def until(cond, what, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f'timed out waiting for: {what() if callable(what) else what}')


def gone(stage, did, timeout=8):
    until(lambda: (stage, did) not in app.RESTREAM_RUN, f'the push thread of {did[:6]} to end', timeout)
    return view(stage, did)


def refused(fn, kind=(BadRequest, ClipError)):
    try:
        fn()
    except kind as e:
        return str(e) or 'refused'
    return ''


def start(stage, ids):
    return app.start_restream(stage, ids)


def stop_all():
    for (stage, did) in list(app.RESTREAM_RUN):
        app.stop_restream(stage, [did])
    for (stage, did) in list(app.RESTREAM_RUN):
        gone(stage, did)
    until(lambda: not app.LOGO_RUN, lambda: 'every logo encoder to end: ' + repr({k: {f: (v[f].poll() if f == 'proc' and v[f] else v[f])
                                    for f in ('status', 'killed', 'proc', 'feed', 'text')} for k, v in app.LOGO_RUN.items()})
          + ' | runs ' + repr([(k, r['status'], r['stop'].is_set()) for k, r in app.RESTREAM_RUN.items()])
          + ' | warnings ' + repr({k: v[:80] for k, v in app.WARNINGS.items()}))


def texts(stage): return [e['text'] for e in app.rs_log(stage)]
def texts_since(stage, t0): return [e['text'] for e in app.rs_log(stage) if e['at'] >= t0]


def main():
    stage_on('main')
    stage_on('xstage')
    plan()

    # ---- the logo file: checked byte by byte here, then drawn once by the real ffmpeg (the preview); what cannot
    # be drawn is refused at upload, and nothing is saved ----
    good = png()
    assert 'PNG' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(b'GIF89a' + b'0' * 50)}))
    assert 'checksum' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(broken='crc'))}))
    assert 'ข้อมูลภาพข้างใน' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(broken='pixels'))})), \
        'a good header over broken pixels: ffmpeg would send frames WITHOUT the logo before giving up'
    assert 'ข้อมูลภาพข้างใน' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(broken='short'))}))
    assert 'interlaced' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(interlace=1))}))
    # one still picture and nothing else: ffmpeg reads past where a careless check stops (frames of an APNG, a second
    # picture after the first) and THAT would air; bytes left after the pixel data make its decoder warn, which on air
    # cuts the encoder - all refused here
    assert 'APNG' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(broken='apng'))}))
    assert 'ต่อท้าย' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(broken='after'))}))
    assert 'ต่อท้าย' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png() + png())}))
    assert 'ข้อมูลภาพข้างใน' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(broken='ztail'))}))
    assert '0 ไบต์' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': ''})), 'an empty file is a file, not "none sent"'
    assert 'พิกเซล' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(w=8, h=8))}))
    keep, app.LOGO_MAX_BYTES = app.LOGO_MAX_BYTES, 50
    assert 'ใหญ่เกิน' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(good)}))
    app.LOGO_MAX_BYTES = keep
    assert 'มุม' in refused(lambda: app.save_logo('main', {'corner': 'middle', 'size': 12, 'data': b64(good)}))
    for size in (3, 31, '12', 12.5, True, None):
        assert 'ขนาด' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': size, 'data': b64(good)})), size
    assert 'เลือกไฟล์' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12})), 'no file yet, none sent'
    assert 'ชื่อเวที' in refused(lambda: app.save_logo('../x', {'corner': 'tr', 'size': 12, 'data': b64(good)}))
    assert 'ffmpeg วาดโลโก้นี้ไม่ได้' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(extra=b'NODRAW'))})), \
        'passes the Python check, the real render refuses it: not saved'
    assert 'undecompressed' in refused(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(extra=b'WARNONLY'))})), \
        'drawn, but ffmpeg\'s PNG decoder warned: on air that line cuts the encoder, so the upload obeys the same rule'
    r = renders()[-1]
    assert r[r.index('-loglevel') + 1] == 'warning', 'at "error" the real ffmpeg keeps the PNG warnings to itself and the rule never fires'
    for corner in (['tr'], {}, None, 5):
        assert 'มุม' in refused(lambda: app.save_logo('main', {'corner': corner, 'size': 12, 'data': b64(good)})), corner
    assert not list(app.LOGOS.glob('*')) and stage_view('main')['logo'] == {'has': False, 'error': None, 'enc': None}, list(app.LOGOS.glob('*'))
    # a stage with nothing but a logo (prepared before its first signal) is listed: a saved logo never reads as "none"
    # a colour tag the decoder does not know (Adobe RGB, ProPhoto ...) is said in ffmpeg's log while the very same
    # pixels are drawn (measured on 8.1.4): accepted, and on air it does not cut the encoder either (one rule)
    assert app.save_logo('fresh', {'corner': 'tr', 'size': 12, 'data': b64(png(extra=b'COLOURTAG'))})['has']
    assert not app.logo_dec_line('[png @ 0x5] unknown cHRM primaries') and not app.logo_dec_line('[png @ 0x5] nonzero cICP matrix')
    assert app.logo_dec_line('[png @ 0x5] 4 undecompressed bytes left in buffer') and app.logo_dec_line('[png @ 0x5] Broken tEXt chunk')
    app.save_logo('fresh', {'corner': 'tr', 'size': 12, 'data': b64(png())})
    assert app.restream_state([])['stages']['fresh']['logo']['has']
    # ... and one whose picture is gone, or is not the one uploaded, is said on the page now (not first at Start)
    (app.LOGOS / 'fresh.png').write_bytes(png(w=48))
    assert 'ไม่ตรงกับที่อัปโหลด' in (app.restream_state([])['stages']['fresh']['logo']['error'] or '')
    (app.LOGOS / 'fresh.png').unlink()
    assert 'ยังไม่มีโลโก้' in (app.restream_state([])['stages']['fresh']['logo']['error'] or '')
    assert '0 ไบต์' in refused(lambda: app.save_logo('fresh', {'corner': 'tr', 'size': 12, 'data': ''}))
    app.save_logo('fresh', {'remove': True})
    assert not list(app.LOGOS.glob('*'))
    # THE STANDARD's logo ships with the program: one click saves it through the same checks and the same render
    n = len(renders())
    v = app.save_logo('fresh', {'corner': 'br', 'size': 10, 'builtin': True})
    assert v['has'] and (v['corner'], v['size'], v['w'], v['h'], v['alpha']) == ('br', 10, 1250, 417, True) and v['note'] is None, v
    assert (app.LOGOS / 'fresh.png').read_bytes() == app.LOGO_BUILTIN.read_bytes() and len(renders()) == n + 1
    assert any('บันทึกโลโก้ THE STANDARD' in t for t in texts('fresh')), texts('fresh')
    assert app.logo_conf('fresh')['sha256'] == hashlib.sha256(app.LOGO_BUILTIN.read_bytes()).hexdigest()
    app.save_logo('fresh', {'corner': 'tr', 'size': 12, 'builtin': True, 'data': b64(good)})     # a file sent wins
    assert (app.LOGOS / 'fresh.png').read_bytes() == good
    real, app.LOGO_BUILTIN = app.LOGO_BUILTIN, tmp / 'no-such-logo.png'     # not in the image: said, nothing changed
    assert 'THE STANDARD' in refused(lambda: app.save_logo('fresh', {'corner': 'bl', 'size': 12, 'builtin': True}))
    app.LOGO_BUILTIN = real
    assert (app.LOGOS / 'fresh.png').read_bytes() == good and app.logo_view('fresh')['corner'] == 'tr'
    app.save_logo('fresh', {'remove': True})
    assert not list(app.LOGOS.glob('*'))
    v = app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(good)})
    assert v['has'] and (v['corner'], v['size'], v['w'], v['h'], v['alpha']) == ('tr', 12, 40, 20, True) and v['note'] is None, v
    assert sorted(f.name for f in app.LOGOS.glob('*')) == ['main.json', 'main.png', 'main.preview.png'], list(app.LOGOS.glob('*'))
    assert (app.LOGOS / 'main.png').read_bytes() == good and stage_view('main')['logo']['has']
    # the corner and the size alone (no file sent): the image is kept, the preview drawn again
    n = len(renders())
    v = app.save_logo('main', {'corner': 'bl', 'size': 20})
    assert (v['corner'], v['size']) == ('bl', 20) and len(renders()) == n + 1 and (app.LOGOS / 'main.png').read_bytes() == good
    assert 'ไม่มีพื้นโปร่งใส' in (app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(ctype=2))})['note'] or '')
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(good)})
    # the filter is built in ONE place: the preview at upload and the encoder on air use the same string
    flt = app.logo_filter({'corner': 'tr', 'size': 12})
    assert renders()[-1][renders()[-1].index('-filter_complex') + 1] == flt and 'rw*12/100' in flt and 'W-w-' in flt, flt
    assert 'format=auto' not in flt, 'measured on the VM: format=auto costs almost one more core at 1080p'

    # ---- the tick: per destination, saved only when the page sends it (a tab from before this cannot untick) ----
    a = add('main', 'YouTube', 'k-yt', logo=True)
    b = add('main', 'Facebook', 'k-fb', logo=True)
    c = add('main', 'Partner (clean)', 'k-clean')
    assert view('main', a)['logo'] and view('main', b)['logo'] and not view('main', c)['logo'] and not view('main', a)['logo_on']
    app.save_restream_dest('main', {'id': a, 'name': 'YouTube', 'server': YT, 'key': ''})        # an old tab: no 'logo' key
    assert view('main', a)['logo'], 'kept'
    app.save_restream_dest('main', {'id': a, 'name': 'YouTube', 'server': YT, 'key': '', 'logo': False})
    assert not view('main', a)['logo']
    app.save_restream_dest('main', {'id': a, 'name': 'YouTube', 'server': YT, 'key': '', 'logo': True})
    # ... or by itself (/live): nothing else of the destination is written
    saved = lambda: next(d for d in app.load_dests('main') if d['id'] == a)
    was = saved()
    assert app.tick_logo('main', a, False)['logo'] is False and saved() == {**was, 'logo': False}, saved()
    assert app.tick_logo('main', a, True)['logo'] is True and saved() == was, saved()
    for bad in (None, 1, 'true'):
        assert 'ติ๊กโลโก้' in refused(lambda: app.tick_logo('main', a, bad), BadRequest) and saved() == was
    assert 'ไม่พบปลายทาง' in refused(lambda: app.tick_logo('main', 'f' * 32, True), BadRequest)

    # ---- an unticked destination: exactly the push of before (no encoder, the stage read, "-c copy") ----
    plan()
    assert all(r['ok'] for r in start('main', [c]))
    wait('main', c, 'streaming')
    assert 'กำลังส่งอยู่' in refused(lambda: app.tick_logo('main', c, True), ClipError) and not view('main', c)['logo'], 'fixed while it sends'
    argv = calls('k-clean')[0]
    assert argv[argv.index('-i') + 1].startswith('srt://') and '-readrate' not in argv and not app.LOGO_RUN and not lcalls('main'), argv
    assert argv == ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2', *app.restream_input('main', 'srt'),
                    '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', *app.rtmp_out_args(app.rtmp_dest(YT, 'k-clean'))], argv

    # ---- two ticked destinations: ONE encoder for the stage, both pushes read its feed ----
    assert all(r['ok'] for r in start('main', [a, b]))
    wait('main', a, 'streaming'); wait('main', b, 'streaming')
    enc = lcalls('main')
    assert len(enc) == 1, f'{len(enc)} encoders for one stage'
    e = enc[0]
    assert e[e.index('-filter_complex') + 1] == flt and 'libx264' in e and e[e.index('-c:a') + 1] == 'copy' and str(app.LOGOS / 'main.png') in e, e
    assert e[e.index('-reinit_filter') + 1] == '0' and e.index('-reinit_filter') < e.index('-i'), \
        'without it a resolution change mid-show drops the logo silently (measured on ffmpeg 8.1)'
    assert '-loop' not in e and e[-1].startswith(FEED) and e[-1].endswith('/index.m3u8'), e
    for key in ('k-yt', 'k-fb'):
        argv = calls(key)[0]
        src = argv[argv.index('-i') + 1]
        assert src == e[-1] and argv[argv.index('-live_start_index') + 1] == '-3' and argv[argv.index('-readrate') + 1] == '1', argv
        assert argv[argv.index('-c') + 1] == 'copy' and not any('srt://' in x or 'rtsp://' in x for x in argv), argv
    assert view('main', a)['logo_on'] and view('main', b)['logo_on'] and not view('main', c)['logo_on']
    lg = stage_view('main')['logo']
    assert lg['enc'] and lg['enc']['status'] == 'streaming' and lg['enc']['speed'] == 1.0, lg
    enc_proc = app.LOGO_RUN['main']['proc']
    # the picture going out, for the page: a frame of the feed's newest FINISHED segment
    raw = app.logo_live('main')
    assert raw.startswith(b'\xff\xd8JPEG-of-seg_') and renders()[-1][-1] == 'pipe:1', raw[:40]
    # fixed while it is on air: the logo, and (as before) a destination that is sending
    assert 'ล็อก' in refused(lambda: app.save_logo('main', {'corner': 'tl', 'size': 10}))
    assert 'ล็อก' in refused(lambda: app.save_logo('main', {'remove': True}))
    # stop one of two: the encoder and the other carry on; stop the last: the encoder goes, and its feed with it
    app.stop_restream('main', [a])
    gone('main', a)
    time.sleep(0.3)
    assert 'main' in app.LOGO_RUN and view('main', b)['status'] == 'streaming' and len(lcalls('main')) == 1
    app.stop_restream('main', [b])
    gone('main', b)
    until(lambda: 'main' not in app.LOGO_RUN, 'the encoder to end with its last push')
    until(lambda: not list(Path(FEED).glob('main-*')), 'the feed removed with the encoder')
    assert enc_proc.poll() is not None, 'the encoder process is gone (it holds almost two cores)'
    assert view('main', c)['status'] == 'streaming', 'the clean channel never noticed'
    assert 'ระบบหยุด' not in (view('main', a)['text'] or '') and not any(k.startswith('logo:') for k in app.WARNINGS), app.WARNINGS
    assert 'ยังดึง' in refused(lambda: app.logo_live('main')) or 'ไม่ได้ทำงาน' in refused(lambda: app.logo_live('main'))

    # ---- a reader that runs into the live edge of the feed gets the picture in bursts: counted and said ----
    plan(push={'k-yt': ['edge']})
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: 'ไม่เรียบ' in (view('main', a)['note'] or ''), 'the note about a bursty feed')
    stop_all()

    # ---- one stage encoded at a time (LOGO_MAX_STAGES): a second stage's ticked channel is refused, its clean one starts ----
    app.save_logo('xstage', {'corner': 'tl', 'size': 10, 'data': b64(good)})
    xa = app.save_restream_dest('xstage', {'name': 'X YouTube', 'server': YT, 'key': 'k-xyt', 'logo': True})['id']
    xc = app.save_restream_dest('xstage', {'name': 'X clean', 'server': YT, 'key': 'k-xclean'})['id']
    plan()
    start('main', [a])
    wait('main', a, 'streaming')
    res = {r['id']: r for r in start('xstage', [xa, xc])}
    assert not res[xa]['ok'] and 'ทีละ 1 เวที' in res[xa]['error'] and 'main' in res[xa]['error'] and res[xc]['ok'], res
    wait('xstage', xc, 'streaming')
    assert view('xstage', xa)['status'] == 'failed' and 'โลโก้' in view('xstage', xa)['text'] and not calls('k-xyt') and not lcalls('xstage')
    stop_all()
    assert all(r['ok'] for r in start('xstage', [xa])), 'free again: the other stage may use it'
    wait('xstage', xa, 'streaming')
    stop_all()

    # ---- a ticked channel never starts without a logo: none saved, or the file changed / lost on disk ----
    plan()
    nl = app.save_restream_dest('xstage', {'name': 'no logo', 'server': YT, 'key': 'k-nl', 'logo': True})['id']
    (app.LOGOS / 'xstage.json').rename(tmp / 'x.json')
    r = start('xstage', [nl])[0]
    assert not r['ok'] and 'ยังไม่มีโลโก้' in r['error'] and not calls('k-nl'), r
    (tmp / 'x.json').rename(app.LOGOS / 'xstage.json')
    (app.LOGOS / 'xstage.png').write_bytes(png(w=41))            # another file than the one uploaded
    r = start('xstage', [nl])[0]
    assert not r['ok'] and 'ไม่ตรงกับที่อัปโหลด' in r['error'] and not calls('k-nl') and not lcalls('xstage'), r
    app.save_logo('xstage', {'corner': 'tl', 'size': 10, 'data': b64(good)})

    # ---- the encoder dies and comes back: every ticked channel says "the logo feed", none is blamed for its key,
    # all read the NEW feed, and it is in the yellow bar ----
    plan(logo={'main': ['die0.8', 'ok']})
    start('main', [a, b, c])
    wait('main', a, 'streaming'); wait('main', b, 'streaming'); wait('main', c, 'streaming')
    first = calls('k-yt')[0]
    wait('main', a, 'retrying')
    assert 'ภาพใส่โลโก้' in view('main', a)['text'] and 'Stream key ของช่องนี้' in view('main', a)['text'], view('main', a)
    assert 'ตัวใส่โลโก้ของเวที main หยุด' in (app.WARNINGS.get('logo:main') or ''), app.WARNINGS
    until(lambda: len(calls('k-yt')) >= 2 and view('main', a)['status'] == 'streaming' and view('main', b)['status'] == 'streaming',
          'both ticked channels back on the new feed')
    second = calls('k-yt')[-1]
    assert second[second.index('-i') + 1] != first[first.index('-i') + 1] and second[second.index('-i') + 1].startswith(FEED)
    assert view('main', c)['status'] == 'streaming' and len(calls('k-clean')) == 1, 'the clean channel is not touched by any of it'
    assert not any('ตรวจ Server กับ Stream key' in t or 'ปลายทางรับไม่ทัน' in t for t in texts('main')), texts('main')
    stop_all()
    assert 'logo:main' not in app.WARNINGS, 'the bar goes with the encoder'

    # ---- the logo file is checked again before EVERY encoder start: changed on disk between two incarnations, the
    # ticked channels stop with that reason (they are never carried by a file nobody uploaded) ----
    plan(logo={'main': ['die0.6', 'ok']})
    start('main', [a])
    wait('main', a, 'streaming')
    (app.LOGOS / 'main.png').write_bytes(png(w=44))
    v = gone('main', a)
    assert v['status'] == 'stopped' and 'ไม่ตรงกับที่อัปโหลด' in v['text'] and len(lcalls('main')) == 1, (v, len(lcalls('main')))
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(good)})
    stop_all()

    # ---- a verdict belongs to the process it was reached about: one that arrives late, for an encoder already
    # replaced, never lands on the new one (which would then run on for ever, "already cut") ----
    plan(logo={'main': ['die0.6', 'ok']})
    start('main', [a])
    wait('main', a, 'streaming')
    old = app.LOGO_RUN['main']['proc']
    until(lambda: len(lcalls('main')) == 2 and app.LOGO_RUN['main']['proc'] not in (None, old), 'the second encoder')
    new = app.LOGO_RUN['main']['proc']
    app.logo_cut(old, 'idle')                       # (what a watch pass still holding the first one would do)
    assert new.why is None and new.poll() is None, 'the new encoder is untouched'
    wait('main', a, 'streaming')
    stop_all()                                      # ... and it still ends with its last push

    # ---- the encoder cannot work at all: after two tries every ticked channel is STOPPED with the reason. Not one
    # frame went out without the logo (no push was ever started), and the clean channel carries on ----
    plan(logo={'main': ['boom']})
    start('main', [a, b, c])
    va, vb = gone('main', a), gone('main', b)
    for v in (va, vb):
        assert v['status'] == 'stopped' and v['by'] == 'system' and 'ใส่โลโก้ไม่ได้' in v['text'] and 'ไม่ส่งออกแบบไม่มีโลโก้แทน' in v['text'], v
    assert 'libx264' in va['text'] and not calls('k-yt') and not calls('k-fb') and len(lcalls('main')) == 2, (va['text'], len(lcalls('main')))
    assert view('main', c)['status'] == 'streaming'
    assert any(k.startswith('rs:main:') and k.endswith(':end') for k in (app.restream_state(['main']), app.WARNINGS)[1]), app.WARNINGS
    stop_all()

    # ---- a logo that passed every check and still trips ffmpeg's PNG decoder on air: the encoder is cut at the first
    # such line (frames would be leaving WITHOUT the logo) and the ticked channels stop for good, at once ----
    plan(logo={'main': ['badlogo']})
    start('main', [a])
    v = gone('main', a)
    assert v['status'] == 'stopped' and 'ไฟล์โลโก้ไม่ได้' in v['text'] and len(lcalls('main')) == 1 and not calls('k-yt'), v
    stop_all()

    # ---- an encoder that never produces a feed, one that freezes, one that cannot keep real time: each is cut by the
    # watch and said as the ENCODER's trouble, never as a slow destination ----
    plan(logo={'main': ['nofeed']})
    start('main', [a])
    v = gone('main', a)
    assert 'ภาพใส่โลโก้ไม่ออกภายใน' in v['text'] and not calls('k-yt'), v
    plan(logo={'main': ['freeze', 'ok']})
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: 'ตัวใส่โลโก้ค้าง' in (app.WARNINGS.get('logo:main') or ''), 'the frozen encoder cut and said')
    until(lambda: len(lcalls('main')) == 2 and view('main', a)['status'] == 'streaming', 'a new encoder, the channel back')
    stop_all()
    plan(logo={'main': ['slow', 'ok']})
    start('main', [a])
    wait('main', a, 'streaming')
    until(lambda: 'เข้ารหัสไม่ทันเวลาจริง' in (app.WARNINGS.get('logo:main') or ''), 'the slow encoder cut and said')
    until(lambda: len(lcalls('main')) == 2 and view('main', a)['status'] == 'streaming', 'a new encoder, the channel back')
    assert not any('ปลายทางรับไม่ทันเวลาจริง' in t or 'ไม่มีข้อมูลออก' in t for t in texts('main')[-12:]), texts('main')[-12:]
    stop_all()

    # ---- a feed that reads as fine and still cannot be opened by a push: handed to the encoder, which is bounded ----
    plan(push={'k-yt': ['noinput']}, logo={'main': ['ok']})
    start('main', [a])
    v = gone('main', a, timeout=15)
    assert v['status'] == 'stopped' and 'อ่านภาพจากตัวใส่โลโก้ไม่ได้' in v['text'] and 'Stream key' not in v['text'].split('·')[0], v
    stop_all()

    # ---- the stage goes away and returns: the channels wait as before, the encoder holds no CPU meanwhile, and a new
    # one starts with the picture; nothing is counted against a destination ----
    plan()
    start('main', [a])
    wait('main', a, 'streaming')
    stage_off('main')
    v = wait('main', a, 'waiting')
    assert 'เวทีไม่มีสัญญาณ' in v['text'], v
    until(lambda: app.LOGO_RUN.get('main', {}).get('proc') is None, 'the encoder process gone while the stage is away')
    stage_on('main')
    wait('main', a, 'streaming')
    assert len(lcalls('main')) == 2 and not any('ตรวจ Server กับ Stream key' in t for t in texts('main')), (len(lcalls('main')), texts('main')[-6:])
    assert 'logo:main' not in app.WARNINGS, 'a stage that went away is nobody\'s failure: no bar for the encoder'
    stop_all()

    # ---- after a restart: an armed ticked channel resumes WITH its logo; one whose logo is gone is not resumed (and
    # never resumed clean) ----
    plan()
    app.set_dest('main', a, armed=True, last=None)
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    wait('main', a, 'streaming')
    argv = calls('k-yt')[-1]
    assert argv[argv.index('-i') + 1].startswith(FEED) and len(lcalls('main')) == 1, argv
    stop_all()
    plan()
    (app.LOGOS / 'main.json').rename(tmp / 'm.json')
    app.set_dest('main', a, armed=True, last=None)
    (app.RESTREAM / '.alive').touch()
    app.resume_restreams()
    v = view('main', a)
    assert v['status'] == 'stopped' and 'ยังไม่มีโลโก้' in v['text'] and not calls('k-yt') and ('main', a) not in app.RESTREAM_RUN, v
    (tmp / 'm.json').rename(app.LOGOS / 'main.json')

    # ---- a live set with a ticked member: refused whole when the stage has no room for a logo, before anything starts ----
    plan()
    sid = app.save_show('xstage', {'name': 'ชุดมีโลโก้', 'dests': [xa, xc]})['id']
    start('main', [a])
    wait('main', a, 'streaming')
    why = refused(lambda: app.show_start('xstage', sid))
    assert 'ทีละ 1 เวที' in why and not app.RESTREAM_RUN.get(('xstage', xc)) and not calls('k-xclean'), why
    stop_all()

    # ---- a tick saved while Start is looking the host up: the gate reads the tick as saved NOW, not as read before ----
    plan()
    start('main', [a])
    wait('main', a, 'streaming')
    real_addrs, hooked = app.host_addrs, []

    def addrs(host):
        if not hooked:
            hooked.append(1)        # (another editor ticks the box in this very moment)
            app.save_restream_dest('xstage', {'id': xc, 'name': 'X clean', 'server': YT, 'key': '', 'logo': True})
        return real_addrs(host)
    app.host_addrs = addrs
    try:
        r = start('xstage', [xc])[0]
    finally:
        app.host_addrs = real_addrs
    assert not r['ok'] and 'ทีละ 1 เวที' in r['error'] and 'xstage' not in app.LOGO_RUN and not calls('k-xclean'), r
    app.save_restream_dest('xstage', {'id': xc, 'name': 'X clean', 'server': YT, 'key': '', 'logo': False})
    stop_all()

    # ---- MediaMTX drops the encoder's read from the first seconds (a sender with messy timestamps): the RTSP way
    # round needs three such ends, so two of them must not be read as "never worked" ----
    keep_giveup, app.RESTREAM_GIVEUP = app.RESTREAM_GIVEUP, 6      # (three spawns of the fake must fit in it on a busy VM)
    try:
        plan(logo={'main': ['end0.03', 'end0.03', 'end0.03', 'ok']})   # (each ends before 3 segments: there is never a feed)
        start('main', [a])
        until(lambda: len(lcalls('main')) == 4 and view('main', a)['status'] == 'streaming', 'the fourth encoder, the channel on it')
        ins = [c[c.index('-i') + 1] for c in lcalls('main')]
        assert [x.split(':')[0] for x in ins] == ['srt', 'srt', 'srt', 'rtsp'], ins
        assert any('RTSP' in t for t in texts('main')) and stage_view('main')['logo']['enc']['via'] == 'rtsp'
    finally:
        app.RESTREAM_GIVEUP = keep_giveup
    stop_all()

    # ---- an encoder that NEVER keeps real time: cut, restarted, counted (the bar says 2, 3 ...) and after the give-up
    # window the ticked channels are stopped with that reason. Not a restart every minute for the rest of the show ----
    keep_giveup, app.RESTREAM_GIVEUP = app.RESTREAM_GIVEUP, 4      # (a whole slow cycle is ~1.2 s on a quiet box: room for 2+)
    try:
        plan(logo={'main': ['slow']})
        t0 = time.time()
        start('main', [a])
        v = gone('main', a, timeout=30)
        assert v['status'] == 'stopped' and 'เข้ารหัสไม่ทันเวลาจริง' in v['text'] and len(lcalls('main')) >= 2, (v, len(lcalls('main')))
        assert any('ครั้งที่ 2' in t for t in texts_since('main', t0)), texts_since('main', t0)[-8:]
    finally:
        app.RESTREAM_GIVEUP = keep_giveup
    stop_all()

    # ---- a broken picture coming IN to the encoder (its read of the stage falls behind): the bar stays for as long as
    # it lasts - a calm timer counted from the start of the feed used to wipe it within half a second - and it is in
    # the event log; the timestamp chatter of the same sender is not what the failure is blamed on ----
    keep_calm, app.LOGO_CALM = app.LOGO_CALM, 0.3
    try:
        plan(logo={'main': ['decerr']})
        t0 = time.time()
        start('main', [a])
        wait('main', a, 'streaming')
        until(lambda: 'อ่านภาพจากเวทีได้ไม่ครบ' in (app.WARNINGS.get('logo:main') or ''), 'the broken-picture bar')
        seen = []
        for _ in range(20):
            seen.append('อ่านภาพจากเวทีได้ไม่ครบ' in (app.WARNINGS.get('logo:main') or ''))
            time.sleep(0.05)
        assert all(seen), f'the bar was wiped while the errors went on: {seen}'
        said = [t for t in texts_since('main', t0) if 'อ่านภาพจากเวทีได้ไม่ครบ' in t]
        assert 1 <= len(said) <= 2, f'one line in the event log, not one per error spell: {len(said)}'
        stop_all()
        # ... and once it has been calm for a while the bar goes; when the broken pictures come back it is back at
        # once, with the count so far (not first at the 50th)
        plan(logo={'main': ['decgap']})
        start('main', [a])
        bar = lambda: app.WARNINGS.get('logo:main') or ''
        until(lambda: 'อ่านภาพจากเวทีได้ไม่ครบ' in bar(), 'the broken-picture bar')
        until(lambda: 'อ่านภาพจากเวทีได้ไม่ครบ' not in bar(), 'the bar to go after a calm spell', timeout=4)
        until(lambda: 'อ่านภาพจากเวทีได้ไม่ครบ' in bar(), 'the bar back when the broken pictures return', timeout=6)
        n = int(re.search(r'\((\d+) ครั้ง\)', bar()).group(1))
        assert n < 50, f'back only at the {n}th: the bar must come back as soon as the trouble does'
    finally:
        app.LOGO_CALM = keep_calm
    stop_all()

    # ---- a logo with a colour tag on air: ffmpeg says so at every spawn; it neither cuts the encoder nor becomes
    # the first words of a failure that has another cause ----
    stop_all()
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(png(extra=b'COLOURTAG'))})
    plan(logo={'main': ['die0.6', 'ok']})
    t0 = time.time()
    start('main', [a])
    until(lambda: 'Connection to the stage lost' in (app.WARNINGS.get('logo:main') or ''), 'the reason of the first failure')
    said = [app.WARNINGS.get('logo:main') or ''] + texts_since('main', t0)
    assert not any('cHRM' in t for t in said), [t[:160] for t in said if 'cHRM' in t]
    until(lambda: len(lcalls('main')) == 2 and view('main', a)['status'] == 'streaming', 'back on air with the tagged logo')
    stop_all()
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(good)})

    # ---- the timestamp chatter of a messy sender is counted, not what a failure is blamed on ----
    plan(logo={'main': ['dtsdie', 'ok']})
    t0 = time.time()
    start('main', [a])
    until(lambda: 'Connection to the stage lost' in (app.WARNINGS.get('logo:main') or ''), 'the reason of the first failure')
    said = [app.WARNINGS.get('logo:main') or ''] + texts_since('main', t0)
    assert not any('DTS' in t for t in said), [t[:160] for t in said if 'DTS' in t]
    stop_all()

    # ---- after the stage was away, the encoder starts clean (as a push does): one failure on the way back is one ----
    keep_steady, keep_rec, app.REPLAY_STEADY, app.RECONNECT_MIN = app.REPLAY_STEADY, app.RECONNECT_MIN, 30, 0.2
    try:
        plan(logo={'main': ['die0.5', 'ok', 'die0.5', 'ok']})
        start('main', [a])
        until(lambda: len(lcalls('main')) == 2 and view('main', a)['status'] == 'streaming', 'the second encoder, the channel on it')
        stage_off('main')
        wait('main', a, 'waiting')
        time.sleep(app.RESTREAM_GIVEUP + 0.3)       # longer than the give-up window: what came before must not count
        stage_on('main')
        until(lambda: len(lcalls('main')) == 4 and view('main', a)['status'] == 'streaming', 'one failure after the return, then on air', timeout=15)
    finally:
        app.REPLAY_STEADY, app.RECONNECT_MIN = keep_steady, keep_rec
    stop_all()

    # ---- a frame-accurate cut (x264 too) always runs at the lowest priority: a logo encoder that starts during a long
    # cut still gets the cores first. A fast cut (a copy) is left alone. Checked where the cut really runs ----
    got, real_run = [], subprocess.run
    def rec(cmd, *a, **k):
        if any('list.ffconcat' in str(x) for x in cmd):
            got.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, '', 'stand-in')
        return real_run(cmd, *a, **k)
    for accurate in (True, False):
        clip = {'id': f'nice{int(accurate)}', 'accurate': accurate, 'plan': {'offset': 0.0, 'dur': 1.0, 'gap': 0.0}}
        app.work_dir(clip).mkdir(parents=True, exist_ok=True)
        (app.work_dir(clip) / 'list.ffconcat').write_text('ffconcat version 1.0\n')
        subprocess.run = rec
        try:
            assert 'stand-in' in refused(lambda: app.run_cut(clip))
        finally:
            subprocess.run = real_run
    assert [g[:4] for g in got] == [['nice', '-n', '19', 'ffmpeg'], ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel']], got

    # ---- a verdict that comes after the encoder has ended by itself is not written on it: the reason it reports
    # stays its own (a late "behind"/"idle" would hide the real failure, or pass a crash off as a tidy stop) ----
    gone_proc = subprocess.Popen([sys.executable, '-c', 'pass'])
    gone_proc.wait()
    gone_proc.why = None
    app.logo_cut(gone_proc, 'behind')
    assert gone_proc.why is None, gone_proc.why

    # ---- removing the logo says which channels can no longer start ----
    v = app.save_logo('main', {'remove': True})
    assert not v['has'] and 'YouTube' in v['note'] and not list(app.LOGOS.glob('main.*')), v

    # ---- never without the logo: every push ever made for a ticked channel, in every scene above, read the feed ----
    swept = 0
    for key in ('k-yt', 'k-fb', 'k-xyt', 'k-nl'):
        for f in tmp.glob(f'allcalls-{key}'):
            for argv in map(json.loads, f.read_text().splitlines()):
                swept += 1
                assert argv[argv.index('-i') + 1].startswith(FEED), argv
    assert swept >= 20, f'the sweep saw only {swept} pushes'

    # ---- the graphics over the picture (LOGO_GFX) are off unless the flag is set, and then this server is the one from before
    # the feature: no gfx in the state, no graphic can be saved, and the reader of the stage's picture is not a decoder that
    # cuts the encoder (test_gfx.py runs with the flag on). That a decoder line still stops the pushes at once - one encoder,
    # no second try, which is what the flag-on code of run_logo/run_canvas changes - is the scene "a logo that passed every
    # check" above: it runs with the flag off, so it is the proof that the retry did not leak into the flag-off path ----
    assert app.LOGO_GFX is False
    st = app.restream_state(['main', 'xstage'])
    assert st['gfx'] is False and st['stages'] and not any('gfx' in v for v in st['stages'].values()), st['gfx']
    assert 'LOGO_GFX' in refused(lambda: app.save_gfx('main', {'data': b64(png()), 'name': 'x'}), ClipError) and not app.GFX.exists()
    assert not app.logo_dec_line('[in#1/image2 @ 0x1] Could not open file : x')
    print('test_logo: all checks passed')


if __name__ == '__main__':
    main()
