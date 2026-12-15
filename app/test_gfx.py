"""Self-check for the graphics over the picture (LOGO_GFX=1): beside its logo a stage keeps full-frame PNGs with a tick
each; every save draws what is ticked, and the logo, into ONE picture that the logo encoder reads again while it runs -
so the logo and the graphics change on air and neither the encoder nor a push restarts. Fake ffmpegs and a fake
MediaMTX: no network, no ffmpeg. What only a real ffmpeg can show (a swapped file reaching the output, the alpha, the
CPU, what it says about a file it cannot read) was measured on 9.1 and is in docs/gfx/loop_overlay.py.
Run: python test_gfx.py"""
import base64, hashlib, http.client, json, logging, os, re, socket, struct, sys, tempfile, threading, time, zlib
from http.server import ThreadingHTTPServer
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ['DATA_DIR'] = str(tmp / 'data')
os.environ['MEDIAMTX_API_PASS'] = 'mtx-secret-pass'
os.environ['LOGO_TMP'] = str(tmp / 'feed')
os.environ['LOGO_GFX'] = '1'
os.environ['LOGO_CANVAS'] = '0'     # (the scene on air here is run_logo's; the canvas has test_canvas.py)
import app  # noqa: E402  (reads the environment at import)
from app import BadRequest, ClipError  # noqa: E402

# The push fake, as in test_logo.py: it records its arguments under its stream key and "sends" until it is ended.
FAKE = tmp / 'fake_ffmpeg.py'
FAKE.write_text(r'''
import json, os, signal, sys, time
key = sys.argv[sys.argv.index('-rtmp_playpath') + 1]
d = os.environ['FAKE_DIR']
with open(d + '/calls-' + key, 'a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\n')
signal.signal(signal.SIGTERM, lambda *a: sys.exit(255))
src = sys.argv[sys.argv.index('-i') + 1]
if src.endswith('.m3u8') and not os.path.exists(src):       # the feed is gone: ffmpeg cannot open it
    print('[in#0 @ 0x3] Error opening input: No such file or directory', file=sys.stderr)
    sys.exit(254)
t0 = time.time()
while True:
    t = max(0.05, time.time() - t0)
    print(f'total_size={int(t * 700000)}', file=sys.stderr)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    time.sleep(0.05)
''')
# The logo fake. With -frames:v it draws one still, told apart by its first input: a graphic's thumbnail (the file
# itself), the logo's preview (a grey frame) or the stage's picture ("compose": the transparent base). gfx_build runs
# png_check on that picture and wants 1920x1080 with alpha, so the compose writes a REAL PNG of that size - all
# transparent but 8 pixels that carry a digest of what it was drawn from (the input files' bytes and the filter): two
# compositions never share a sha256, the same one drawn twice is the same bytes. A marker in an input file makes it the
# file ffmpeg cannot draw (NODRAW, exit 1 and not a word from the PNG decoder), the one it draws while its PNG decoder
# complains (WARNONLY, exit 0), one that draws alone and fails in the overlay chain (NOCOMPOSE), or one with which the
# picture comes out at another size (SMALLPIC).
# Otherwise it is the ENCODER of a stage: it records its pid and its arguments, makes a feed, and on a file dropped next
# to it says what ffmpeg 9.1 says when it cannot read the looping picture ("badpic-<stage>": said once, and it carries
# on - the app must cut it) or loses its read of the stage ("die-<stage>", once).
LFAKE = tmp / 'fake_logo.py'
LFAKE.write_text(r'''
import hashlib, json, os, signal, struct, sys, time, zlib
a = sys.argv[1:]
d = os.environ['FAKE_DIR']
if '-frames:v' in a:
    ins = [(a[i + 1], a[i - 2:i] == ['-f', 'lavfi']) for i, x in enumerate(a) if x == '-i']
    files = [f for f, lavfi in ins if not lavfi]
    kind = 'thumb' if not ins[0][1] else 'compose' if ins[0][0].startswith('color=c=black@0.0') else 'preview'
    with open(d + '/renders', 'a') as f:
        f.write(json.dumps({'kind': kind, 'argv': a}) + '\n')
    seed, w, h = hashlib.sha256((a[a.index('-filter_complex') + 1] if '-filter_complex' in a else '').encode()), 1920, 1080
    for f in files:
        if not os.path.exists(f):
            print(f'[in#1 @ 0x3] Error opening input: No such file or directory', file=sys.stderr)
            sys.exit(254)
        raw = open(f, 'rb').read()
        seed.update(hashlib.sha256(raw).digest())
        if b'WARNONLY' in raw:
            print('[png @ 0x1] 4 undecompressed bytes left in buffer', file=sys.stderr)
        if b'SMALLPIC' in raw:
            w, h = 1280, 720
        if b'NODRAW' in raw or (kind == 'compose' and b'NOCOMPOSE' in raw):
            print('Error while decoding stream #0:0: Invalid data found when processing input', file=sys.stderr)
            sys.exit(1)
    if kind != 'compose':
        open(a[-1], 'wb').write(b'\x89PNG-' + kind.encode() + b'-of-' + os.path.basename(files[-1]).encode())
        sys.exit(0)
    def chunk(t, body):
        return struct.pack('>I', len(body)) + t + body + struct.pack('>I', zlib.crc32(t + body))
    row = bytes(1 + w * 4)
    pixels = b'\x00' + seed.digest() + row[33:] + row * (h - 1)
    open(a[-1], 'wb').write(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
                            + chunk(b'IDAT', zlib.compress(pixels, 1)) + chunk(b'IEND', b''))
    sys.exit(0)
out = a[-1]
stage = os.path.basename(os.path.dirname(out)).rsplit('-', 1)[0]
with open(d + '/lcalls-' + stage, 'a') as f:
    f.write(json.dumps({'pid': os.getpid(), 'argv': a}) + '\n')
signal.signal(signal.SIGTERM, lambda *_: sys.exit(255))
pic = a[a.index('-i', a.index('image2')) + 1] if 'image2' in a else '?'
t0, seg, said = time.time(), 0, False
while True:
    t = time.time() - t0
    seg += 1
    open(os.path.join(os.path.dirname(out), 'seg_%05d.ts' % seg), 'wb').write(b'ts')
    open(out + '.tmp', 'w').write('#EXTM3U\n' + ''.join('#EXTINF:2.0,\nseg_%05d.ts\n' % i for i in range(max(1, seg - 5), seg + 1)))
    os.replace(out + '.tmp', out)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('speed=1.00x', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if os.path.exists(d + '/badpic-' + stage) and not said:
        said = True
        print('[in#1/image2 @ 0x55] Could not open file : ' + pic, file=sys.stderr, flush=True)
    if os.path.exists(d + '/die-' + stage):
        os.unlink(d + '/die-' + stage)
        print('[srt @ 0x9] Connection to the stage lost', file=sys.stderr)
        sys.exit(1)
    time.sleep(0.05)
''')
app.REPLAY_FFMPEG = [sys.executable, str(FAKE)]
app.LOGO_FFMPEG = [sys.executable, str(LFAKE)]
app.RESTREAM_PIN = 'test-pin-abc123'
# Quick only where a scene waits (a watch pass, a retry, the look at a stage). The limits that cut a slow, frozen or
# silent encoder are test_logo.py's subject and keep their real values: a busy box never cuts one in this file.
app.REPLAY_STEADY = 0.4
app.RESTREAM_TICK = 0.05
app.RESTREAM_SAMPLE_GAP = 0.05
app.RESTREAM_MIN_GAP = 0.01
app.RESTREAM_BACKOFF = (0.05, 0.05)
app.host_addrs = lambda host: {'142.250.66.108'}
for d in (app.DVR, app.CLIPS, app.SETTINGS, app.REPLAYS, app.RESTREAM, app.YOUTUBE):
    d.mkdir(parents=True, exist_ok=True)
os.environ['FAKE_DIR'] = str(tmp)
READY, BYTES = set(), [0]


def fake_paths():
    BYTES[0] += 1000
    return {name: {'ready': True, 'bytesReceived': BYTES[0], 'tracks': ['H264', 'MPEG-4 Audio']} for name in READY}


app.mediamtx_paths = fake_paths
threading.Thread(target=app.restream_watch_loop, daemon=True).start()
YT = 'rtmps://a.rtmps.youtube.com:443/live2'
FEED = str(tmp / 'feed')


def png(w=64, h=36, ctype=6, extra=b''):
    """A real PNG (the app checks it byte by byte), 16:9 and transparent unless asked. extra: a text chunk - what
    tells two files apart, and where the fake ffmpeg looks for its markers."""
    ch = {2: 3, 6: 4}[ctype]
    raw = b''.join(b'\x00' + bytes([200, 30, 30, 120][:ch]) * w for _ in range(h))
    def chunk(t, body):
        return struct.pack('>I', len(body)) + t + body + struct.pack('>I', zlib.crc32(t + body))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, ctype, 0, 0, 0))
            + (chunk(b'tEXt', extra) if extra else b'') + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def b64(raw): return base64.b64encode(raw).decode()
def sha(x): return hashlib.sha256(x if isinstance(x, bytes) else Path(x).read_bytes()).hexdigest()
def pic(stage): return app.GFX / f'{stage}.png'                       # the stage's drawn picture: what the encoder reads
def rec(stage): return json.loads((app.GFX / f'{stage}.json').read_text())
def ids(stage): return [x['id'] for x in rec(stage)['layers']]
def lfile(stage, lid): return app.GFX / f'{stage}.{lid}.png'
def calls(key): f = tmp / f'calls-{key}'; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
def lcalls(stage): f = tmp / f'lcalls-{stage}'; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
def renders(): f = tmp / 'renders'; return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
def composed(): return [r['argv'] for r in renders() if r['kind'] == 'compose']
def inputs(argv): return [argv[i + 1] for i, x in enumerate(argv) if x == '-i']
def view(stage, did): return next(d for d in app.restream_state([stage])['stages'][stage]['dests'] if d['id'] == did)
def stage_view(stage): return app.restream_state([stage])['stages'][stage]
def texts_since(stage, t0): return [e['text'] for e in app.rs_log(stage) if e['at'] >= t0]
def start(stage, dids): return app.start_restream(stage, dids)


def up(stage, name, raw=None):
    """One more graphic on the stage -> its id."""
    return app.save_gfx(stage, {'data': b64(raw or png(extra=name.encode())), 'name': name})['layers'][-1]['id']


def tick(stage, lid, on=True): return app.save_gfx(stage, {'id': lid, 'on': on})


def add(stage, name, key, logo=None):
    return app.save_restream_dest(stage, {'name': name, 'server': YT, 'key': key, **({} if logo is None else {'logo': logo})})['id']


def disk():
    """Every file under the logo directory (the graphics' own included, and any temporary one) with its content."""
    return {str(f.relative_to(app.LOGOS)): sha(f) for f in sorted(app.LOGOS.rglob('*')) if f.is_file()}


def refused(fn, kind=(BadRequest, ClipError)):
    try:
        fn()
    except kind as e:
        return str(e) or 'refused'
    return ''


def clean(fn, want='', kind=(BadRequest, ClipError)):
    """fn is refused, saying `want`, and NOTHING on disk was changed by it -> what it said."""
    before = disk()
    why = refused(fn, kind)
    after = disk()
    assert why and want in why, f'wanted a refusal saying {want!r}, got {why!r}'
    assert after == before, f'refused ({why}) and yet changed: {sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))}'
    return why


def admit(stage):
    with app.RESTREAM_LOCK:
        return refused(lambda: app.logo_admit(stage), ClipError)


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


def gone(stage, did, timeout=10):
    until(lambda: (stage, did) not in app.RESTREAM_RUN, f'the push thread of {did[:6]} to end', timeout)
    return view(stage, did)


def stop_all():
    for (stage, did) in list(app.RESTREAM_RUN):
        app.stop_restream(stage, [did])
    for (stage, did) in list(app.RESTREAM_RUN):
        gone(stage, did)
    until(lambda: not app.LOGO_RUN, lambda: f'every logo encoder to end: {list(app.LOGO_RUN)}')


def main():
    logo = png(w=40, h=20, extra=b'the logo')

    # ---- the commands, as measured (docs/gfx/loop_overlay.py's REF is the filter below). The picture is read again
    # and again, so it never ends: shortest=1 is what ends the encoder with the stage's read - and it is exactly what a
    # ONE-frame input must not get (the slate would be one frame long) ----
    P = '/x/gfx/main.png'
    full, plain = {'path': P, 'full': True, 'any': True, 'sha256': 'x'}, {'path': P, 'corner': 'tr', 'size': 12}
    fit = ('[0:v:0]split[base][ref];[1:v][ref]scale=w=rw:h=rh:force_original_aspect_ratio=decrease[lg];'
           '[base][lg]overlay=x=(W-w)/2:y=(H-h)/2')
    assert app.logo_filter(full) == fit + '[v]' and app.logo_filter(full, live=True) == fit + ':shortest=1[v]', app.logo_filter(full, live=True)
    assert app.logo_filter(full, 'HEAD') == 'HEAD[base];[base][1:v]overlay=x=0:y=0[v]', app.logo_filter(full, 'HEAD')
    assert app.logo_filter(full, 'HEAD', live=True) == 'HEAD[base];[base][1:v]overlay=x=0:y=0:shortest=1[v]'
    loop = ['-f', 'image2', '-pattern_type', 'none', '-loop', '1', '-framerate', str(app.GFX_RATE), '-i', P]
    assert app.logo_png_input(full) == loop and app.logo_png_input(plain) == ['-i', P], app.logo_png_input(full)

    def swapped(cmd, flt, looping=True):
        """cmd (built for one logo file) with the looping picture as its second input and this filter: the ONLY two
        things LOGO_GFX changes in an encoder's command."""
        i = next(i for i in range(len(cmd)) if cmd[i:i + 2] == ['-i', P])
        cmd = cmd[:i] + (loop if looping else ['-i', P]) + cmd[i + 2:]
        cmd[cmd.index('-filter_complex') + 1] = flt
        return cmd
    got = app.logo_cmd('main', full, Path('/x/feed'), 'srt')
    assert got == swapped(app.logo_cmd('main', plain, Path('/x/feed'), 'srt'), fit + ':shortest=1[v]'), got
    head, was = app.canvas_head(30), app.canvas_cmd('main', plain, Path('/x/enc-1'), 'srt', 30)
    sound = was[was.index('-filter_complex') + 1].split('[v]', 1)[1]
    got = app.canvas_cmd('main', full, Path('/x/enc-1'), 'srt', 30)
    assert got == swapped(was, f'{head}[base];[base][1:v]overlay=x=0:y=0:shortest=1[v]{sound}'), got
    was = app.canvas_slate_cmd(plain, 30, Path('/x/slate.ts'))
    sound = was[was.index('-filter_complex') + 1].split('[v]', 1)[1]
    got = app.canvas_slate_cmd(full, 30, Path('/x/slate.ts'))
    assert got == swapped(was, f'{head}[base];[base][1:v]overlay=x=0:y=0[v]{sound}', looping=False), got
    assert 'image2' not in got and '-pattern_type' not in got and got.count('-loop') == 1 and 'shortest' not in ' '.join(got), got
    assert got[got.index(str(app.LOGO_SLATE)) + 1:][:2] == ['-i', P], 'the one -loop is our own slate\'s; the stage\'s picture is one frame'
    # the stage's picture: the transparent base, the ticked graphics in the list's order (first = bottom), the logo last
    # (on top) and where logo_filter puts it on a 1920-wide picture; every overlay keeps the alpha it is handed
    out = Path('/x/gfx/.main.tmp.png')
    c = app.gfx_compose_cmd({'path': '/x/logo.png', 'corner': 'br', 'size': 10}, ['/x/a.png', '/x/b.png'], out)
    base = f'color=c=black@0.0:s={app.CANVAS_W}x{app.CANVAS_H},format=rgba'
    assert inputs(c) == [base, '/x/a.png', '/x/b.png', '/x/logo.png'] and (app.CANVAS_W, app.CANVAS_H) == (1920, 1080), inputs(c)
    flt = c[c.index('-filter_complex') + 1]
    assert flt.count('overlay=') == 3 == flt.count(':format=rgb['), flt
    assert flt.index('[0:v][g1]overlay') < flt.index('[o1][g2]overlay') < flt.index('[o2][lg]overlay') and c[c.index('-map') + 1] == '[o3]', flt
    on_canvas = app.logo_filter({'corner': 'br', 'size': 10}, 'HEAD')
    scale, place = re.search(r'scale=[^\[]+', on_canvas).group(), re.search(r'overlay=[^\[]+', on_canvas).group()
    assert f'[3:v]{scale}[lg]' in flt and f'[o2][lg]{place}:format=rgb[o3]' in flt and scale == 'scale=w=192:h=-1', (scale, place, flt)
    assert c[-7:] == ['-frames:v', '1', '-update', '1', '-pix_fmt', 'rgba', str(out)], c[-7:]
    assert c[c.index('-loglevel') + 1] == 'warning', 'at "error" ffmpeg keeps the PNG warnings to itself and the upload rule never fires'
    e = app.gfx_compose_cmd(None, [], out)
    assert inputs(e) == [base] and '-filter_complex' not in e and e[e.index('-map') + 1] == '0:v' and e[-7:] == c[-7:], e
    # what cuts the encoder on air: as before, and now also the reader of the picture saying it cannot open the file
    # (after that line it never reads the file again: what is on air would stay, every later save ignored)
    assert app.logo_dec_line('[in#1/image2 @ 0x55] Could not open file : /x.png')
    assert not app.logo_dec_line('[png @ 0x5] unknown cHRM primaries') and not app.logo_dec_line('[png @ 0x5] nonzero cICP matrix')
    assert app.logo_dec_line('[png @ 0x5] 4 undecompressed bytes left in buffer')
    assert not app.logo_dec_line('[srt @ 0x9] Connection to the stage lost') and not app.logo_dec_line('[h264 @ 0x5] concealing 1200 DC errors')

    # ---- a stage's graphics: an upload arrives UNTICKED (an upload alone never reaches the air) ----
    assert app.restream_state([])['gfx'] is True and (app.GFX_MAX_LAYERS, app.GFX_MAX_BYTES) == (8, 8 << 20)
    assert stage_view('main')['gfx'] == {'layers': [], 'max': 8, 'max_mb': 8, 'rev': None, 'error': None}, stage_view('main')['gfx']
    assert 'ยังไม่มีโลโก้หรือกราฟิก' in refused(lambda: app.logo_conf('main'), ClipError), 'nothing saved: said, as "no logo" was'
    raw_a, n = png(extra=b'name bar'), len(renders())
    v = app.save_gfx('main', {'data': b64(raw_a), 'name': ' แถบชื่อ\n'})
    A = v['layers'][0]['id']
    assert v['layers'] == [{'id': A, 'name': 'แถบชื่อ', 'on': False, 'w': 64, 'h': 36, 'alpha': True, 'at': v['layers'][0]['at']}], v
    assert re.fullmatch('[0-9a-f]{32}', A) and (v['note'], v['on_air'], v['error'], v['max'], v['max_mb']) == (None, False, None, 8, 8), v
    assert sorted(f.name for f in app.GFX.iterdir()) == sorted([f'main.{A}.png', f'main.{A}.thumb.png', 'main.json', 'main.png']), list(app.GFX.iterdir())
    assert lfile('main', A).read_bytes() == raw_a and [r['kind'] for r in renders()[n:]] == ['thumb', 'compose'], renders()[n:]
    assert composed()[-1][:-1] == app.gfx_compose_cmd(None, [], 'x')[len(app.LOGO_FFMPEG):-1], 'the save draws with the ONE command'
    empty = sha(pic('main'))        # (a picture is there from the first save on: nothing on it yet)
    assert rec('main')['of'] == [None, []] and v['rev'] == empty[:12], (rec('main'), v)
    cfg = app.gfx_conf('main')      # what the encoder is handed: that picture, laid over the whole frame, nothing on it yet
    assert (cfg['path'], cfg['full'], cfg['any'], cfg['sha256']) == (str(pic('main')), True, False, empty), cfg

    # ---- ticked on: the picture is another one, and its record says what it was drawn from ----
    rev = app.GFX_REV.get('main', 0)
    v = tick('main', A)
    one = sha(pic('main'))
    assert one != empty and v['rev'] == one[:12] and v['layers'][0]['on'] is True and v['on_air'] is False, v
    assert rec('main')['of'] == [None, [[A, sha(raw_a)]]] and rec('main')['sha256'] == one, rec('main')
    cfg = app.logo_conf('main')
    assert (cfg['path'], cfg['full'], cfg['any'], cfg['sha256']) == (str(pic('main')), True, True, one) and cfg == app.gfx_conf('main'), cfg
    assert inputs(composed()[-1])[1:] == [str(lfile('main', A))], inputs(composed()[-1])
    assert app.GFX_REV.get('main') == rev + 1, 'every swap moves it: a running canvas draws its slate again from that'
    # more of them: unticked, so the picture stays byte for byte; the list keeps the order they came in, and the picture
    # is drawn in THAT order whatever the order of the ticks
    B, C = up('main', 'สปอนเซอร์'), up('main', 'ตัววิ่ง')
    assert sha(pic('main')) == one and ids('main') == [A, B, C] and lfile('main', C).exists(), ids('main')
    tick('main', C)
    tick('main', B)
    three = sha(pic('main'))
    assert [x[0] for x in rec('main')['of'][1]] == [A, B, C] and inputs(composed()[-1])[1:] == [str(lfile('main', x)) for x in (A, B, C)]
    v = tick('main', B, False)
    assert [x['on'] for x in v['layers']] == [True, False, True] and [x[0] for x in rec('main')['of'][1]] == [A, C], v
    assert sha(pic('main')) not in (empty, one, three)
    tick('main', C, False)
    assert sha(pic('main')) == one and ids('main') == [A, B, C], 'the list as it was, drawn again: the picture as it was'
    # a file that is opaque or not 16:9 is taken, with a word about what it will do on air
    v = app.save_gfx('main', {'data': b64(png(w=40, h=20, ctype=2)), 'name': 'ทึบ'})
    assert 'ไม่มีพื้นโปร่งใส' in v['note'] and '16:9' in v['note'] and v['layers'][-1]['alpha'] is False, v
    app.save_gfx('main', {'id': v['layers'][-1]['id'], 'remove': True})

    # ---- what is refused, and that a refusal leaves NOTHING changed: not a file, not the list, not the picture ----
    good = png(extra=b'good')
    for body, want in (({'data': b64(b'GIF89a' + b'0' * 50), 'name': 'x'}, 'PNG'),
                       ({'data': b64(png(w=3856, h=16)), 'name': 'x'}, 'พิกเซล'),
                       ({'data': '', 'name': 'x'}, '0 ไบต์'),                           # an empty file is a file, not "none sent"
                       ({'data': '@@ not base64 @@', 'name': 'x'}, 'อ่านไม่ได้'),
                       ({'data': 5, 'name': 'x'}, 'อ่านไม่ได้'),
                       ({'data': b64(png(extra=b'NODRAW')), 'name': 'x'}, 'Invalid data'),      # ffmpeg cannot draw it
                       ({'data': b64(png(extra=b'WARNONLY')), 'name': 'x'}, 'undecompressed'),  # drawn, and its decoder warned
                       ({'data': b64(good)}, 'ตั้งชื่อ'),
                       ({'data': b64(good), 'name': ' \n\t'}, 'ตั้งชื่อ'),
                       ({'id': 'f' * 32, 'on': True}, 'ไม่พบกราฟิก'),
                       ({'id': 'f' * 32, 'remove': True}, 'ไม่พบกราฟิก'),
                       ({}, ''), ({'name': 'x'}, ''), ({'on': True}, ''), ({'remove': True}, ''),
                       ({'id': A}, 'คำสั่งกราฟิก'), ({'id': A, 'on': 'yes'}, 'คำสั่งกราฟิก'), ({'id': A, 'on': 1}, 'คำสั่งกราฟิก'),
                       ({'id': B, 'remove': 1}, 'คำสั่งกราฟิก'), ({'id': B, 'remove': 'true'}, 'คำสั่งกราฟิก')):
        clean(lambda: app.save_gfx('main', body), want)
    assert 'ffmpeg วาดกราฟิกนี้ไม่ได้' in refused(lambda: app.save_gfx('main', {'data': b64(png(extra=b'NODRAW')), 'name': 'x'}))
    keep, app.GFX_MAX_BYTES = app.GFX_MAX_BYTES, 50
    clean(lambda: app.save_gfx('main', {'data': b64(good), 'name': 'x'}), 'ใหญ่เกิน')
    app.GFX_MAX_BYTES = keep
    for odd in ('../x', 'Main', 'a.b', ''):
        clean(lambda: app.save_gfx(odd, {'data': b64(good), 'name': 'x'}), 'ชื่อเวที')
        clean(lambda: app.save_gfx(odd, {'id': A, 'on': True}), 'ชื่อเวที')
    # one that draws alone (so it uploads) and fails when it is laid over the others: refused at the tick, still unticked
    N = up('main', 'เสียตอนประกอบ', png(extra=b'NOCOMPOSE'))
    assert 'ประกอบภาพกราฟิกไม่ได้' in clean(lambda: tick('main', N), 'Invalid data') and rec('main')['layers'][-1]['on'] is False
    app.save_gfx('main', {'id': N, 'remove': True})
    # ... and a picture that comes out of the drawing as anything but 1920x1080 with alpha (what the encoder's filter
    # was measured with) is not swapped in
    N = up('main', 'ออกมาผิดขนาด', png(extra=b'SMALLPIC'))
    clean(lambda: tick('main', N), '1280x720')
    app.save_gfx('main', {'id': N, 'remove': True})
    assert ids('main') == [A, B, C] and sha(pic('main')) == one

    # ---- taken away: its two files go, the list closes up; a ticked one leaves the picture too ----
    v = app.save_gfx('main', {'id': B, 'remove': True})
    assert ids('main') == [A, C] == [x['id'] for x in v['layers']] and not list(app.GFX.glob(f'main.{B}*')) and sha(pic('main')) == one, v
    tick('main', C)
    v = app.save_gfx('main', {'id': C, 'remove': True})
    assert ids('main') == [A] and not list(app.GFX.glob(f'main.{C}*')) and sha(pic('main')) == one and rec('main')['of'][1] == [[A, sha(raw_a)]], v
    clean(lambda: app.save_gfx('main', {'id': C, 'remove': True}), 'ไม่พบกราฟิก')

    # ---- no more than GFX_MAX_LAYERS on a stage ----
    for i in range(app.GFX_MAX_LAYERS):
        up('lim', f'ชิ้นที่ {i + 1}')
    assert len(ids('lim')) == 8 == len(set(ids('lim')))
    clean(lambda: up('lim', 'ชิ้นที่ 9'), 'ไม่เกิน 8 ชิ้น')

    # ---- what the encoder is handed is checked against its record, before every start and every spawn: the picture
    # changed on disk, or a record that cannot be read, is said - never drawn, never read as "no graphics" ----
    good_pic, good_rec = pic('main').read_bytes(), (app.GFX / 'main.json').read_bytes()
    def said(stage):        # on the stage's card, now - not first at Start (the graphics' word or the logo's: the page shows both)
        v = stage_view(stage)
        return ' / '.join(filter(None, (v['gfx']['error'], v['logo']['error'])))
    assert said('main') == '' and [x['id'] for x in stage_view('main')['gfx']['layers']] == [A]
    pic('main').write_bytes(good_pic[:-20] + bytes([good_pic[-20] ^ 1]) + good_pic[-19:])
    assert 'ไม่ตรงกับที่บันทึกไว้' in refused(lambda: app.logo_conf('main'), ClipError) and 'ไม่ตรงกับที่บันทึกไว้' in admit('main')
    assert 'ไม่ตรงกับที่บันทึกไว้' in said('main') and [x['id'] for x in stage_view('main')['gfx']['layers']] == [A], stage_view('main')
    pic('main').unlink()
    assert 'ยังไม่มีโลโก้หรือกราฟิก' in refused(lambda: app.logo_conf('main'), ClipError) and said('main'), stage_view('main')
    pic('main').write_bytes(good_pic)
    for bad in (b'{not json', b'[]', b'{}', b'\xff\xfe\x00'):
        (app.GFX / 'main.json').write_bytes(bad)
        assert refused(lambda: app.logo_conf('main'), ClipError) and admit('main'), bad
        # ... and no save writes a list back over a record it could not read (it would come back empty)
        clean(lambda: up('main', 'ทับรายการ'))
        clean(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(logo)}), kind=ClipError)
        assert said('main'), bad
    (app.GFX / 'main.json').write_bytes(good_rec)
    assert app.logo_conf('main')['sha256'] == one and said('main') == '' and stage_view('main')['gfx']['rev'] == one[:12]

    # ---- a ticked graphic's OWN file changed or lost on disk: the next save names it and changes nothing (it never
    # draws a file nobody uploaded, and never draws the picture without it) ----
    B = up('main', 'สปอนเซอร์')
    lfile('main', A).write_bytes(png(extra=b'not the one uploaded'))
    assert 'ไม่ตรงกับที่อัปโหลด' in clean(lambda: tick('main', B), '"แถบชื่อ"', ClipError)
    clean(lambda: up('main', 'อีกชิ้น'), '"แถบชื่อ"', ClipError)
    clean(lambda: app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(logo)}), '"แถบชื่อ"', ClipError)
    lfile('main', A).unlink()
    clean(lambda: tick('main', B), '"แถบชื่อ"', ClipError)
    assert app.logo_conf('main')['sha256'] == one, 'the picture already drawn is intact: what is on air stays'
    app.save_gfx('main', {'id': A, 'remove': True})         # the way out the message names
    assert ids('main') == [B] and sha(pic('main')) == empty and tick('main', B)['layers'][0]['on'] is True
    # ... and the logo's own file likewise (a stage's logo is drawn into every picture)
    app.save_logo('main', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    (app.LOGOS / 'main.png').write_bytes(png(w=48, h=24))
    clean(lambda: tick('main', B, False), 'ไฟล์โลโก้', ClipError)
    (app.LOGOS / 'main.png').write_bytes(logo)
    app.save_logo('main', {'remove': True})

    # ---- may a logo channel start? Not on a stage with nothing to draw: no logo and nothing ticked. A graphic ticked
    # OR a logo is enough. A stage unticked to nothing is still what logo_conf returns: that is asked at every spawn,
    # and an encoder on air must come back on the picture it had (below, on air) ----
    READY.add('adm')
    assert 'ยังไม่มีโลโก้หรือกราฟิก' in admit('adm')
    L = up('adm', 'ชิ้นเดียว')
    assert 'ไม่มีกราฟิกที่เปิดอยู่' in admit('adm'), 'uploaded is not ticked'
    xa = add('adm', 'YouTube', 'k-adm', logo=True)
    r = start('adm', [xa])[0]
    assert not r['ok'] and 'ไม่มีกราฟิกที่เปิดอยู่' in r['error'] and not calls('k-adm') and not lcalls('adm') and 'adm' not in app.LOGO_RUN, r
    tick('adm', L)
    assert admit('adm') == ''
    tick('adm', L, False)
    assert 'ไม่มีกราฟิกที่เปิดอยู่' in admit('adm') and app.logo_conf('adm')['any'] is False
    app.save_logo('adm', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert admit('adm') == '' and app.logo_conf('adm')['any'] is True

    # ---- the logo under the flag: saved, it is drawn into the stage's picture and swapped in with it ----
    n = len(renders())
    v = app.save_logo('lg', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert v['has'] and v['error'] is None and (v['corner'], v['size'], v['w'], v['h'], v['note']) == ('tr', 12, 40, 20, None), v
    assert [r['kind'] for r in renders()[n:]] == ['preview', 'compose'] and (app.LOGOS / 'lg.png').read_bytes() == logo, renders()[n:]
    p1 = sha(pic('lg'))
    assert rec('lg')['of'] == [[sha(logo), 'tr', 12], []] and rec('lg')['layers'] == [] and app.logo_conf('lg')['any'], rec('lg')
    v = app.save_logo('lg', {'corner': 'bl', 'size': 20})       # the corner and the size alone: drawn again
    assert rec('lg')['of'][0] == [sha(logo), 'bl', 20] and sha(pic('lg')) != p1 and stage_view('lg')['gfx']['rev'] == sha(pic('lg'))[:12]
    clean(lambda: app.save_logo('lg', {'corner': 'tr', 'size': 12, 'data': b64(png(extra=b'NODRAW'))}), 'วาดโลโก้นี้ไม่ได้')
    clean(lambda: app.save_logo('lg', {'corner': 'middle', 'size': 12}), 'มุม')
    G = up('lg', 'แถบล่าง')
    tick('lg', G)
    assert inputs(composed()[-1])[1:] == [str(lfile('lg', G)), str(app.LOGOS / 'lg.png')], 'the logo last: on top of every graphic'
    assert rec('lg')['of'] == [[sha(logo), 'bl', 20], [[G, rec('lg')['layers'][0]['sha256']]]], rec('lg')
    # removed: the picture is drawn again without it, the ticked graphics stay - and so a ticked channel still starts.
    # The word about channels that can no longer start comes only when nothing at all is left to draw
    add('lg', 'YouTube', 'k-lg', logo=True)
    p2 = sha(pic('lg'))
    v = app.save_logo('lg', {'remove': True})
    assert not v['has'] and v['note'] is None and v['error'] is None and not list(app.LOGOS.glob('lg.*')), v
    assert rec('lg')['of'] == [None, [[G, rec('lg')['layers'][0]['sha256']]]] and sha(pic('lg')) != p2 and admit('lg') == '', rec('lg')
    assert inputs(composed()[-1])[1:] == [str(lfile('lg', G))]
    app.save_logo('lg', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    tick('lg', G, False)
    v = app.save_logo('lg', {'remove': True})
    assert not v['has'] and 'YouTube' in (v['note'] or '') and rec('lg')['of'] == [None, []] and 'ไม่มีกราฟิกที่เปิดอยู่' in admit('lg'), v
    assert [x['id'] for x in stage_view('lg')['gfx']['layers']] == [G], 'the graphics themselves are kept'

    # ---- start-up (gfx_boot): a logo saved before the flag was switched on gets its picture; one that cannot be
    # drawn is said in the log and does not stop the stages after it; a picture in line is not drawn again ----
    def old_logo(stage, raw):       # as save_logo wrote it with the flag off: its three files, and no picture
        (app.LOGOS / f'{stage}.png').write_bytes(raw)
        (app.LOGOS / f'{stage}.preview.png').write_bytes(b'\x89PNG-preview')
        (app.LOGOS / f'{stage}.json').write_text(json.dumps({'corner': 'tl', 'size': 10, 'sha256': sha(raw), 'at': time.time(),
                                                             'alpha': True, 'w': 40, 'h': 20}))
    old_logo('zold', logo)
    old_logo('abad', logo)                                      # (sorts first: it is tried before every other stage)
    (app.LOGOS / 'abad.png').write_bytes(png(w=48, h=24))       # not the file its record names
    assert 'ยังไม่มีโลโก้หรือกราฟิก' in admit('zold')
    lines, tap = [], logging.Handler()
    tap.emit = lambda r: lines.append((r.levelname, r.getMessage()))
    app.log.addHandler(tap)
    before, n = disk(), len(renders())
    app.gfx_boot()
    app.log.removeHandler(tap)
    assert rec('zold')['of'] == [[sha(logo), 'tl', 10], []] and admit('zold') == '' and stage_view('zold')['logo']['error'] is None, rec('zold')
    assert any(lv == 'ERROR' and 'abad' in m for lv, m in lines), lines
    assert not list(app.GFX.glob('abad.*')) and 'ยังไม่มีโลโก้หรือกราฟิก' in admit('abad'), 'no picture drawn from a logo nobody uploaded'
    after = disk()
    assert {k: x for k, x in after.items() if not k.startswith('gfx/zold.')} == before, 'every other stage was in line: untouched'
    assert [r['kind'] for r in renders()[n:]] == ['compose'], f'one stage needed its picture, {len(renders()) - n} were drawn'
    n = len(renders())
    assert app.gfx_sync('zold') is False and app.gfx_sync('main') is False and len(renders()) == n, 'in line: no work'
    assert app.gfx_sync('void') is False and len(renders()) == n and not list(app.GFX.glob('void.*')), 'nothing saved: nothing made'
    # files left half-swapped by a crash (the picture is new, its record is not): brought back in line
    zold = pic('zold').read_bytes()
    pic('zold').write_bytes(png(1920, 1080, extra=b'half a swap'))
    assert refused(lambda: app.logo_conf('zold'), ClipError)
    assert app.gfx_sync('zold') is True and pic('zold').read_bytes() == zold and admit('zold') == ''
    for f in app.LOGOS.glob('abad.*'):
        f.unlink()

    # ---- on air: a logo channel starts on a stage with one graphic ticked and NO logo; then the graphics and the logo
    # are changed while it sends - every save goes through, and the encoder is the very process that was started ----
    READY.add('air')
    A, B = up('air', 'แถบชื่อ'), up('air', 'สปอนเซอร์')
    tick('air', A)
    a, b, c = add('air', 'YouTube', 'k-yt', logo=True), add('air', 'Facebook', 'k-fb', logo=True), add('air', 'Partner (clean)', 'k-clean')
    res = start('air', [a, b, c])
    assert all(r['ok'] for r in res), res
    for did in (a, b, c):
        wait('air', did, 'streaming')
    assert len(lcalls('air')) == 1, f'{len(lcalls("air"))} encoders for one stage'
    e = lcalls('air')[0]['argv']
    given = e[e.index('-i', e.index('image2')) + 1]
    assert given == str(pic('air')) and e == app.logo_cmd('air', app.gfx_conf('air'), Path(e[-1]).parent, 'srt')[len(app.LOGO_FFMPEG):], e
    for key in ('k-yt', 'k-fb'):
        assert calls(key)[0][calls(key)[0].index('-i') + 1] == e[-1], calls(key)[0]
    proc = app.LOGO_RUN['air']['proc']
    assert proc.pid == lcalls('air')[0]['pid']

    def same(p, spawns):
        """Still that encoder process, and no push was reconnected: (why not) or ''."""
        time.sleep(0.3)         # (several passes of the watch: nothing is cut a moment after the save either)
        bad = [w for w, ok in (('another encoder process', app.LOGO_RUN.get('air', {}).get('proc') is p),
                               ('the encoder ended', p.poll() is None),
                               (f'{len(lcalls("air"))} encoder starts', len(lcalls('air')) == spawns),
                               ('a push was reconnected', (len(calls('k-yt')), len(calls('k-fb')), len(calls('k-clean'))) == (spawns, spawns, 1)),
                               ('a channel is not sending', all(view('air', x)['status'] == 'streaming' for x in (a, b, c)))) if not ok]
        return ', '.join(bad)

    was, t0 = sha(given), time.time()
    v = tick('air', B)
    now = sha(given)
    assert v['on_air'] is True and now != was and now == app.gfx_conf('air')['sha256'] and v['rev'] == now[:12], (v, was, now)
    assert rec('air')['of'] == [None, [[A, rec('air')['layers'][0]['sha256']], [B, rec('air')['layers'][1]['sha256']]]]
    assert any('กำลังส่งอยู่' in t for t in texts_since('air', t0)), texts_since('air', t0)
    assert same(proc, 1) == '', same(proc, 1)
    # an upload on air changes nothing that is sent, and says so (on_air false: the page does not announce a change)
    v = app.save_gfx('air', {'data': b64(good), 'name': 'ยังไม่เปิด'})
    assert v['on_air'] is False and sha(given) == now and same(proc, 1) == '', v
    v = app.save_gfx('air', {'id': v['layers'][-1]['id'], 'remove': True})
    assert v['on_air'] is False and sha(given) == now
    # the logo too (with the flag off it is locked from Start to Stop - test_logo.py): saved and removed on air
    assert 'air' in app.LOGO_RUN and sum(st == 'air' and r['logo'] for (st, _), r in app.RESTREAM_RUN.items()) == 2
    v = app.save_logo('air', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert v['has'] and v['error'] is None and v['enc']['status'] == 'streaming' and rec('air')['of'][0] == [sha(logo), 'tr', 12], v
    assert sha(given) not in (was, now) and sha(given) == app.gfx_conf('air')['sha256'] and same(proc, 1) == '', same(proc, 1)
    v = app.save_logo('air', {'remove': True})
    assert not v['has'] and v['note'] is None and sha(given) == now and same(proc, 1) == '', (v, same(proc, 1))
    # everything unticked on air: the channels go on with an empty picture (their encoder is asked nothing), nothing
    # new starts on it - and when that encoder dies its successor is started on the same empty picture, not refused
    tick('air', A, False)
    v = tick('air', B, False)
    assert v['on_air'] is True and app.logo_conf('air')['any'] is False and 'ไม่มีกราฟิกที่เปิดอยู่' in admit('air'), v
    assert same(proc, 1) == '', same(proc, 1)
    (tmp / 'die-air').touch()
    until(lambda: len(lcalls('air')) == 2 and len(calls('k-yt')) == 2 and len(calls('k-fb')) == 2
          and all(view('air', x)['status'] == 'streaming' for x in (a, b)), lambda: f'a second encoder on the empty picture, both channels '
          f'back on it: {len(lcalls("air"))} encoders, {view("air", a)["status"]} {view("air", a)["text"]}')
    proc2 = app.LOGO_RUN['air']['proc']
    e2 = lcalls('air')[1]['argv']
    assert proc2 is not proc and proc.poll() is not None and proc2.pid == lcalls('air')[1]['pid'] and e2[-1] != e[-1]
    assert e2[e2.index('-i', e2.index('image2')) + 1] == given and calls('k-yt')[1][calls('k-yt')[1].index('-i') + 1] == e2[-1], e2
    v = tick('air', A)
    assert v['on_air'] is True and sha(given) == app.gfx_conf('air')['sha256'] and same(proc2, 2) == '', (v, same(proc2, 2))

    # ---- the encoder says it cannot open the picture: from that line on it would send what it last read for ever,
    # every later save ignored. It is cut, and every ticked channel of the stage STOPPED with that reason - not one is
    # left sending, none is retried on a picture nobody can change. The clean channel never notices ----
    (tmp / 'badpic-air').touch()
    va, vb = gone('air', a), gone('air', b)
    for v in (va, vb):
        assert v['status'] == 'stopped' and v['by'] == 'system' and app.LOGO_BAD in v['text'] and 'กราฟิก' in app.LOGO_BAD, v
        assert 'ไม่ส่งออกแบบไม่มีโลโก้แทน' in v['text'] and not v['armed'], v
    until(lambda: 'air' not in app.LOGO_RUN and proc2.poll() is not None, 'the encoder cut and gone')
    time.sleep(0.5)
    assert (len(lcalls('air')), len(calls('k-yt')), len(calls('k-fb'))) == (2, 2, 2), 'stopped is stopped: nothing was started again'
    assert view('air', c)['status'] == 'streaming' and len(calls('k-clean')) == 1
    (tmp / 'badpic-air').unlink()
    stop_all()
    for key in ('k-yt', 'k-fb'):        # never without the graphics: every push of a ticked channel read the encoder's feed
        for argv in calls(key):
            assert argv[argv.index('-i') + 1].startswith(FEED), argv
    assert calls('k-clean')[0][calls('k-clean')[0].index('-i') + 1].startswith('srt://')

    # ---- over HTTP: the PIN like every Restream action; the pictures for the page; the size of a body ----
    app.WEB_USER, app.WEB_PASSWORD = 'editor', 'x' * 16
    srv = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    login = 'Basic ' + base64.b64encode(b'editor:' + b'x' * 16).decode()

    def ask(method, path, body=None, auth=login):
        h = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=30)
        h.request(method, path, body, {**({'Authorization': auth} if auth else {}), **({'Content-Type': 'application/json'} if body else {})})
        r = h.getresponse()
        got = r.status, r.getheader('Content-Type'), r.read()
        h.close()
        return got

    def post(path, body):
        code, _, raw = ask('POST', path, json.dumps(body))
        return code, json.loads(raw)

    def declared(path, n):
        """A POST that only DECLARES a body of n bytes: its size is judged before a byte of it is read."""
        with socket.create_connection(('127.0.0.1', srv.server_port), timeout=5) as sk:
            sk.sendall(f'POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: {login}\r\nContent-Type: application/json\r\n'
                       f'Content-Length: {n}\r\n\r\n'.encode())
            got = b''
            try:
                while chunk := sk.recv(65536):
                    got += chunk
            except socket.timeout:
                got += b'(no answer: the server is waiting for that body)'
        return got

    pin, url = {'pin': app.RESTREAM_PIN}, '/api/restream/web/gfx'
    before = disk()
    code, got = post(url, {'data': b64(good), 'name': 'x'})
    assert code == 403 and got.get('pin') is True and post(url, {'data': b64(good), 'name': 'x', 'pin': 'not-the-pin-000'})[0] == 403, (code, got)
    assert disk() == before and 'web' not in app.restream_state([])['stages'], 'no PIN, no graphic'
    # a full-frame PNG is megabytes: /gfx takes a body far over the 10 kB of the other commands, up to its own limit
    big = json.dumps({**pin, 'data': b64(png(extra=bytes(1_500_000))), 'name': 'ไฟล์ใหญ่'})
    code, _, raw = ask('POST', url, big)
    v = json.loads(raw)
    assert len(big) > 2_000_000 and code == 200 and v['layers'][0]['name'] == 'ไฟล์ใหญ่' and (v['on_air'], v['note']) == (False, None), (code, raw[:300])
    limit = app.GFX_MAX_BYTES * 4 // 3 + 4096       # (an 8 MB file as base64, and room for its name and the PIN)
    got = declared(url, limit + 1)
    assert got.startswith(b'HTTP/1.1 400') and b'request too large' in got, got[:200]
    got = declared('/api/restream/web/dest', len(big))
    assert got.startswith(b'HTTP/1.1 400') and b'request too large' in got, 'the room is /gfx\'s alone'
    W = v['layers'][0]['id']
    code, v = post(url, {**pin, 'id': W, 'on': True})
    assert code == 200 and v['layers'][0]['on'] is True and v['rev'] == sha(pic('web'))[:12] and set(v) == {
        'layers', 'max', 'max_mb', 'rev', 'error', 'note', 'on_air'}, (code, v)
    code, got = post(url, {**pin, 'id': 'f' * 32, 'on': True})
    assert code == 400 and 'ไม่พบกราฟิก' in got['error'], (code, got)
    keep = lfile('web', W).read_bytes()
    lfile('web', W).write_bytes(good)
    code, got = post(url, {**pin, 'data': b64(good), 'name': 'อีกชิ้น'})
    assert code == 409 and '"ไฟล์ใหญ่"' in got['error'], (code, got)
    lfile('web', W).write_bytes(keep)
    # what the page shows: the stage's drawn picture, and each graphic small
    code, ctype, raw = ask('GET', '/logo/web/gfx.png')
    assert (code, ctype) == (200, 'image/png') and raw == pic('web').read_bytes() and app.png_check(raw, app.GFX_MAX_PX) == (1920, 1080, True)
    assert ask('GET', f'/logo/web/gfx.png?v={v["rev"]}')[2] == raw, 'the page asks with ?v=<rev>'
    code, ctype, raw = ask('GET', f'/logo/web/g-{W}.png')
    assert (code, ctype) == (200, 'image/png') and raw == (app.GFX / f'web.{W}.thumb.png').read_bytes() and raw.startswith(b'\x89PNG'), (code, ctype)
    for odd in ('g-xyz.png', f'g-{W[:-1]}.png', f'g-{W}0.png', f'g-{"A" * 32}.png', f'g-{W}.thumb.png', f'g-{W}', f'{W}.png', f'web.{W}.png',
                f'g-{W[:-2]}%2e.png', 'gfx.json', 'web.json'):
        code, ctype, raw = ask('GET', '/logo/web/' + odd)
        assert code == 404 and b'PNG' not in raw and b'layers' not in raw, (odd, code, raw[:60])
    assert ask('GET', f'/logo/web/g-{"0" * 32}.png')[0] == 404 and ask('GET', '/logo/nothing/gfx.png')[0] == 404
    assert ask('GET', '/logo/web/gfx.png', auth=None)[0] == 401 and ask('GET', f'/logo/web/g-{W}.png', auth=None)[0] == 401
    # ... and the state it polls
    code, _, raw = ask('GET', '/api/state')
    st = json.loads(raw)['restream']
    g = st['stages']['web']['gfx']
    assert code == 200 and st['gfx'] is True and set(g) == {'layers', 'max', 'max_mb', 'rev', 'error'}, (code, g)
    assert (g['max'], g['max_mb'], g['error'], g['rev']) == (8, 8, None, v['rev']) and re.fullmatch('[0-9a-f]{12}', g['rev']), g
    assert set(g['layers'][0]) == {'id', 'name', 'on', 'w', 'h', 'alpha', 'at'} and g['layers'][0]['id'] == W, g['layers']
    assert st['stages']['web']['logo'] == {'has': False, 'error': None, 'enc': None}, st['stages']['web']['logo']
    code, v = post(url, {**pin, 'id': W, 'remove': True})
    assert code == 200 and v['layers'] == [] and ask('GET', f'/logo/web/g-{W}.png')[0] == 404, (code, v)
    srv.shutdown()

    assert not list(app.LOGOS.rglob('.*')), f'a temporary file was left behind: {list(app.LOGOS.rglob(".*"))}'

    # ---- the flag reaches the container: every compose file passes it to web (run with the compose files mounted next
    # to app/, as /docker-compose*.yml or ../docker-compose*.yml - otherwise said, not passed silently) ----
    composes = sorted(Path(app.__file__).resolve().parent.parent.glob('docker-compose*.yml'))
    composes = [x for x in composes if x.name != 'docker-compose.rtmp.yml']
    if not composes:
        print('test_gfx: NOT CHECKED - the compose files are not mounted next to app/ (the env they pass to web)')
    for f in composes:
        web = re.search(r'\n  web:\n(.*?)(?=\n  \w[\w-]*:\n|\Z)', f.read_text(), re.S).group(1)
        line = 'LOGO_GFX: ${LOGO_GFX:-0}'
        assert re.search(r'^\s+' + re.escape(line) + r'(\s|$)', web, re.M), f'{f.name}: web has no "{line}"'
    if composes:
        assert len(composes) == 3, [x.name for x in composes]
    print('test_gfx: all checks passed')


if __name__ == '__main__':
    main()
