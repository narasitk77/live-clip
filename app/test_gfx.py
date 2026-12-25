"""Self-check for the graphics over the picture (LOGO_GFX=1): beside its logo a stage keeps full-frame PNGs with a tick
each; every save draws what is ticked, and the logo, into ONE picture that the logo encoder reads again while it runs -
so the logo and the graphics change on air and neither the encoder nor a push restarts. Fake ffmpegs and a fake
MediaMTX: no network, no ffmpeg. What only a real ffmpeg can show (a swapped file reaching the output, the alpha, the
CPU, what it says about a file it cannot read) was measured on 9.1 and is in docs/gfx/loop_overlay.py. The fakes that
stand in for it read what they are asked about: the logo fake decodes a PNG's pixels to answer "is every pixel solid"
(gfx_opaque), the probe fake answers a stage's width,height,sar (stage_shape), and the encoder fake says "cannot open the
picture" on request - also as an instance of the canvas (the canvas's own suite, with its pieces, is test_canvas.py).
Run: python test_gfx.py"""
import base64, hashlib, http.client, json, logging, os, re, shutil, socket, struct, subprocess, sys, tempfile, threading, time, uuid, zlib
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
# to it says what ffmpeg 9.1 says when it cannot read the looping picture ("badpic-<stage>": each encoder process says it
# once and carries on - the app must cut it; the file's text is how many more processes say it, empty = all) or loses its
# read of the stage ("die-<stage>", once).
# gfx_opaque asks "-vf format=rgba,alphaextract,signalstats,metadata=...:file=-": ffmpeg answers with the LOWEST alpha of
# the file as "lavfi.signalstats.YMIN=<n>" on stdout (255 = every pixel solid). The fake does not guess it: it decodes the
# PNG's pixels (zlib, filter type 0 - the only one the test's png() writes; another is said, not guessed) and prints the
# real minimum. Markers: YMINFAIL = ffmpeg exits 1 (cannot read it), YMINSILENT = exits 0 and prints no YMIN line,
# YMINTHENFAIL = prints the line and still exits 1 (a command that did not run to its end says nothing certain).
LFAKE = tmp / 'fake_logo.py'
LFAKE.write_text(r'''
import hashlib, json, os, signal, struct, sys, time, zlib
a = sys.argv[1:]
d = os.environ['FAKE_DIR']
if '-vf' in a and 'alphaextract' in a[a.index('-vf') + 1]:
    src = a[a.index('-i') + 1]
    with open(d + '/alphachecks', 'a') as f:
        f.write(src + '\n')
    raw = open(src, 'rb').read()
    if b'YMINFAIL' in raw:
        print('Error while decoding stream #0:0: Invalid data found when processing input', file=sys.stderr)
        sys.exit(1)
    if b'YMINSILENT' in raw:
        sys.exit(0)
    pos, idat, w, h, ct = 8, b'', 0, 0, 0
    while pos < len(raw):
        n, t = struct.unpack('>I4s', raw[pos:pos + 8])
        if t == b'IHDR':
            w, h, depth, ct = struct.unpack('>IIBB', raw[pos + 8:pos + 18])
        elif t == b'IDAT':
            idat += raw[pos + 8:pos + 8 + n]
        pos += 12 + n
    fails_after = b'YMINTHENFAIL' in raw
    px, stride, low = zlib.decompress(idat), 1 + w * 4, 255
    assert ct == 6, 'the fake reads colour type 6 only (it is asked for files that have an alpha channel)'
    for y in range(h):
        row = px[y * stride:(y + 1) * stride]
        if row[0] != 0:
            print('the fake decodes filter type 0 only', file=sys.stderr)
            sys.exit(1)
        low = min(low, min(row[4::4]))      # (alpha is the 4th byte of each pixel; row[0] is the filter byte)
    print('frame:0    pts:0       pts_time:0')
    print('lavfi.signalstats.YMIN=%d' % low)
    sys.exit(1 if fails_after else 0)
if '-frames:v' in a and a[-3:-1] == ['-f', 'rawvideo']:
    src = a[a.index('-i') + 1]
    with open(d + '/renders', 'a') as f:
        f.write(json.dumps({'kind': 'raw', 'argv': a}) + '\n')
    if os.path.exists(d + '/rawfail'):
        print('Error while filtering: Cannot allocate memory', file=sys.stderr)
        sys.exit(1)
    body = hashlib.sha256(open(src, 'rb').read()).digest()
    open(a[-1], 'wb').write(body + bytes((1000 if os.path.exists(d + '/rawshort') else 1920 * 1080 * 5 // 2) - len(body)))
    sys.exit(0)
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
encdir = os.path.dirname(out)
canvas = os.path.basename(encdir).startswith('enc-')    # an INSTANCE of the canvas (<stage>-<id>/enc-<k>/): it never delivers a piece here
stage = os.path.basename(os.path.dirname(encdir) if canvas else encdir).rsplit('-', 1)[0]
with open(d + '/lcalls-' + stage, 'a') as f:
    f.write(json.dumps({'pid': os.getpid(), 'argv': a}) + '\n')
signal.signal(signal.SIGTERM, lambda *_: sys.exit(255))
pic = a[a.index('-i', a.index('image2')) + 1] if 'image2' in a else '?'
t0, seg, said = time.time(), 0, False
while True:
    t = time.time() - t0
    seg += 1
    if not canvas:
        open(os.path.join(os.path.dirname(out), 'seg_%05d.ts' % seg), 'wb').write(b'ts')
        open(out + '.tmp', 'w').write('#EXTM3U\n' + ''.join('#EXTINF:2.0,\nseg_%05d.ts\n' % i for i in range(max(1, seg - 5), seg + 1)))
        os.replace(out + '.tmp', out)
    print(f'out_time_us={int(t * 1e6)}', file=sys.stderr)
    print('speed=1.00x', file=sys.stderr)
    print('progress=continue', file=sys.stderr, flush=True)
    if os.path.exists(d + '/badpic-' + stage) and not said:
        left = int(open(d + '/badpic-' + stage).read().strip() or 999)
        if left > 0:
            said = True
            open(d + '/badpic-' + stage, 'w').write(str(left - 1))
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


def png(w=64, h=36, ctype=6, extra=b'', a=120, hole=False):
    """A real PNG (the app checks it byte by byte), 16:9 and transparent unless asked. extra: a text chunk - what
    tells two files apart, and where the fake ffmpeg looks for its markers. a: the alpha of every pixel (255 = solid);
    hole: ... but the last pixel, which is fully clear."""
    ch = {2: 3, 6: 4}[ctype]
    rows = [b'\x00' + bytes([200, 30, 30, a][:ch]) * w for _ in range(h)]
    if hole and ch == 4:
        rows[-1] = rows[-1][:-1] + b'\x00'
    raw = b''.join(rows)
    def chunk(t, body):
        return struct.pack('>I', len(body)) + t + body + struct.pack('>I', zlib.crc32(t + body))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, ctype, 0, 0, 0))
            + (chunk(b'tEXt', extra) if extra else b'') + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def b64(raw): return base64.b64encode(raw).decode()
def sha(x): return hashlib.sha256(x if isinstance(x, bytes) else Path(x).read_bytes()).hexdigest()
def pic(stage): return app.GFX / f'{stage}.png'                       # the stage's drawn picture
def twin(stage): return app.GFX / f'{stage}.yuva'                     # its raw twin: what the encoder reads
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
    # On air the encoder reads the picture's raw twin (already yuva420p, BT.709 limited: nothing to decode or convert, which
    # was two thirds of what the graphics cost on the VM), tagged as what it is; the slate, one frame, still reads the PNG.
    P, R = '/x/gfx/main.png', '/x/gfx/main.yuva'
    full, plain = {'path': P, 'raw': R, 'full': True, 'any': True, 'sha256': 'x'}, {'path': P, 'corner': 'tr', 'size': 12}
    fit = ('[0:v:0]split[base][ref];[1:v][ref]scale=w=rw:h=rh:force_original_aspect_ratio=decrease[lg];'
           '[base][lg]overlay=x=(W-w)/2:y=(H-h)/2')
    tag = '[1:v]setparams=colorspace=bt709:range=tv[pic];'
    live_fit = tag + fit.replace('[1:v][ref]', '[pic][ref]') + ':shortest=1[v]'
    assert app.logo_filter(full) == fit + '[v]' and app.logo_filter(full, live=True) == live_fit, app.logo_filter(full, live=True)
    assert app.logo_filter(full, 'HEAD') == 'HEAD[base];[base][1:v]overlay=x=0:y=0[v]', app.logo_filter(full, 'HEAD')
    # (the canvas tags the stage's picture too: with the twin alone tagged, ffmpeg converts the STAGE to match - measured)
    assert app.logo_filter(full, 'HEAD', live=True) == f'HEAD,setparams=colorspace=bt709:range=tv[base];{tag}[base][pic]overlay=x=0:y=0:shortest=1[v]', app.logo_filter(full, 'HEAD', live=True)
    loop = ['-f', 'image2', '-c:v', 'rawvideo', '-pixel_format', 'yuva420p', '-video_size', '1920x1080', '-chroma_sample_location', 'left',
            '-pattern_type', 'none', '-loop', '1', '-framerate', str(app.GFX_RATE), '-i', R]
    assert app.logo_png_input(full) == loop and app.logo_png_input(plain) == ['-i', P], app.logo_png_input(full)
    assert app.GFX_RAW_BYTES == 5184000 == 1920 * 1080 * 5 // 2 and app.gfx_raw(Path(P)) == Path(R) and app.gfx_raw(Path('/x/gfx/.main.ab12.png')) == Path('/x/gfx/.main.ab12.yuva')

    def swapped(cmd, flt, looping=True):
        """cmd (built for one logo file) with the looping picture as its second input and this filter: the ONLY two
        things LOGO_GFX changes in an encoder's command."""
        i = next(i for i in range(len(cmd)) if cmd[i:i + 2] == ['-i', P])
        cmd = cmd[:i] + (loop if looping else ['-i', P]) + cmd[i + 2:]
        cmd[cmd.index('-filter_complex') + 1] = flt
        return cmd
    got = app.logo_cmd('main', full, Path('/x/feed'), 'srt')
    assert got == swapped(app.logo_cmd('main', plain, Path('/x/feed'), 'srt'), live_fit), got
    head, was = app.canvas_head(30), app.canvas_cmd('main', plain, Path('/x/enc-1'), 'srt', 30)
    sound = was[was.index('-filter_complex') + 1].split('[v]', 1)[1]
    got = app.canvas_cmd('main', full, Path('/x/enc-1'), 'srt', 30)
    assert got == swapped(was, f'{head},setparams=colorspace=bt709:range=tv[base];{tag}[base][pic]overlay=x=0:y=0:shortest=1[v]{sound}'), got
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
    # ... and the raw twin's decoder: a file cut short is "too small" at every read and no frame ever comes again (measured)
    assert app.logo_dec_line('[rawvideo @ 0xffffa53d1a30] Packet too small (1000)')
    assert app.logo_dec_line('[rawvideo @ 0x7f] Invalid buffer size, packet size 2592000 < expected frame_size 5184000')
    # what an x86 swscale says once when the twin is converted for a stage that names no colour standard: no fault, so it
    # neither cuts the encoder nor becomes the first words of a later failure (and nothing else of swscale's is hidden)
    said = '[swscaler @ 0x7efd693f9580] [swscaler @ 0x7efd67856880] No accelerated colorspace conversion found from yuva420p to bgra.'
    assert app.logo_chatter(said) and not app.logo_dec_line(said) and not app.logo_chatter('[swscaler @ 0x1] deprecated pixel format used')
    assert not app.logo_chatter('[srt @ 0x9] Connection to the stage lost') and not app.logo_chatter('[rawvideo @ 0x1] Packet too small (1000)')
    assert app.logo_dec_line('[vist#1:0/rawvideo @ 0x1] [dec:rawvideo @ 0x2] Error submitting packet to decoder: Invalid data found when processing input')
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
    assert sorted(f.name for f in app.GFX.iterdir()) == sorted([f'main.{A}.png', f'main.{A}.thumb.png', 'main.json', 'main.png', 'main.yuva']), list(app.GFX.iterdir())
    assert lfile('main', A).read_bytes() == raw_a and [r['kind'] for r in renders()[n:]] == ['thumb', 'compose', 'raw'], renders()[n:]
    # the picture's raw twin: made from the picture just drawn and checked, the size the encoder is told, named by the record
    made = renders()[-1]['argv']
    assert made[made.index('-i') + 1].endswith('.png') and made[made.index('-vf') + 1] == 'scale=out_color_matrix=bt709:out_range=tv,format=yuva420p' \
        and made[-3:-1] == ['-f', 'rawvideo'] and made[made.index('-loglevel') + 1] == 'warning', made
    assert twin('main').stat().st_size == 5184000 and twin('main').read_bytes()[:32] == hashlib.sha256(pic('main').read_bytes()).digest()
    assert rec('main')['raw'] == sha(twin('main')), rec('main')
    assert composed()[-1][:-1] == app.gfx_compose_cmd(None, [], 'x')[len(app.LOGO_FFMPEG):-1], 'the save draws with the ONE command'
    empty = sha(pic('main'))        # (a picture is there from the first save on: nothing on it yet)
    assert rec('main')['of'] == [None, []] and v['rev'] == empty[:12], (rec('main'), v)
    cfg = app.gfx_conf('main')      # what the encoder is handed: that picture, laid over the whole frame, nothing on it yet
    assert (cfg['path'], cfg['raw'], cfg['full'], cfg['any'], cfg['sha256']) == (str(pic('main')), str(twin('main')), True, False, empty), cfg

    # ---- ticked on: the picture is another one, and its record says what it was drawn from ----
    rev = app.GFX_REV.get('main', 0)
    v = tick('main', A)
    one = sha(pic('main'))
    assert one != empty and v['rev'] == one[:12] and v['layers'][0]['on'] is True and v['on_air'] is False, v
    assert rec('main')['raw'] == sha(twin('main')) and twin('main').read_bytes()[:32] == hashlib.sha256(pic('main').read_bytes()).digest(), 'the twin moves with the picture'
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

    # an upload WITH an alpha channel whose every pixel is solid covers the stage as much as one without: ffmpeg's own reading
    # of the alpha says so (gfx_opaque; the fake decodes the file's pixels), so the layer is recorded alpha False and the upload
    # says it. One pixel that is not solid is a real overlay. A file ffmpeg cannot tell about is refused - never guessed at
    asked = lambda: len((tmp / 'alphachecks').read_text().splitlines()) if (tmp / 'alphachecks').exists() else 0
    n = asked()
    v = app.save_gfx('opq', {'data': b64(png(a=255, extra=b'solid')), 'name': 'ทึบทุกพิกเซล'})
    assert v['layers'][-1]['alpha'] is False and 'ทุกพิกเซลทึบ' in v['note'] and 'ไม่มีพื้นโปร่งใส' not in v['note'] and asked() == n + 1, v
    assert rec('opq')['layers'][-1]['alpha'] is False, 'the record keeps what ffmpeg said, not what the header says'
    for alpha, hole in ((120, False), (254, False), (255, True)):   # partly clear / not quite solid / solid but for one clear pixel
        v = app.save_gfx('opq', {'data': b64(png(a=alpha, hole=hole, extra=b'a%d' % alpha)), 'name': f'โปร่ง {alpha}{"+" if hole else ""}'})
        assert v['layers'][-1]['alpha'] is True and v['note'] is None, (alpha, hole, v)
    n = asked()
    v = app.save_gfx('opq', {'data': b64(png(w=40, h=20, ctype=2)), 'name': 'ไม่มีช่อง'})      # no alpha channel: the old word, and no question to ffmpeg
    assert v['layers'][-1]['alpha'] is False and 'ไม่มีพื้นโปร่งใส' in v['note'] and 'ทุกพิกเซลทึบ' not in v['note'] and asked() == n, v
    cant = 'ตรวจว่ากราฟิกมีส่วนโปร่งใสไหมไม่ได้'
    assert 'Invalid data' in clean(lambda: up('opq', 'ffmpeg อ่านไม่ได้', png(extra=b'YMINFAIL')), cant, BadRequest)    # exit 1
    clean(lambda: up('opq', 'ไม่มีคำตอบ', png(extra=b'YMINSILENT')), cant, BadRequest)                                  # exit 0, no YMIN line
    clean(lambda: up('opq', 'ตอบแล้วล้ม', png(a=255, extra=b'YMINTHENFAIL')), cant, BadRequest)                         # a YMIN line, but exit 1
    # ... and one that never answers: the question is asked with a timeout, and running out of it is "cannot tell" too (subprocess.run
    # is made to time out for that one command; every other call passes through)
    real_run, timeouts = subprocess.run, []

    def hang(cmd, *a_, **k_):
        if any('alphaextract' in str(x) for x in cmd):
            timeouts.append(k_.get('timeout'))
            raise subprocess.TimeoutExpired(cmd, k_.get('timeout') or 0)
        return real_run(cmd, *a_, **k_)
    subprocess.run = hang
    try:
        assert 'ไม่ตอบ' in clean(lambda: up('opq', 'ffmpeg ค้าง', png(a=255, extra=b'HANG')), cant, BadRequest)
    finally:
        subprocess.run = real_run
    assert len(timeouts) == 1 and timeouts[0] and timeouts[0] > 0, f'the question to ffmpeg must carry a timeout: {timeouts}'
    assert len(ids('opq')) == 5 and [x['alpha'] for x in rec('opq')['layers']] == [False, True, True, True, False], rec('opq')['layers']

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

    # ---- placed (/live's editor): smaller than the frame and where a person put it. Its words come back to be edited ----
    raw_p = png(w=100, h=20, extra=b'bar one')
    v = app.save_gfx('placed', {'data': b64(raw_p), 'name': 'แถบ', 'text': 'ข่าวด่วน\nบรรทัดสอง\x07', 'look': 'red"<', 'place': {'x': 0, 'y': 88.888, 'size': 40}})
    x = v['layers'][0]
    P, at_p = x['id'], {'x': 0.0, 'y': 88.9, 'size': 40.0}
    assert (x['place'], x['text'], x['look'], x['on']) == (at_p, 'ข่าวด่วน\nบรรทัดสอง', 'red', False) and v['on_air'] is False, v
    assert v['note'] is None, 'placed by eye: no word about "not 16:9, fitted to the frame", which is not what happens to it'
    F = up('placed', 'เต็มจอ')
    tick('placed', P)
    tick('placed', F)
    flt = composed()[-1][composed()[-1].index('-filter_complex') + 1]
    assert flt == ('[1:v]scale=w=768:h=-1[g1];[0:v][g1]overlay=x=(W-w)*0.0/100:y=(H-h)*88.9/100:format=rgb[o1];'
                   '[2:v]scale=1920:1080:force_original_aspect_ratio=decrease[g2];[o1][g2]overlay=x=(W-w)/2:y=(H-h)/2:format=rgb[o2]'), flt
    assert rec('placed')['of'][1] == [[P, sha(raw_p), at_p], [F, sha(lfile('placed', F))]], 'one without a place is recorded as it always was'
    was, moved = sha(pic('placed')), {'x': 100.0, 'y': 0.0, 'size': 25.0}
    v = app.save_gfx('placed', {'id': P, 'place': {'x': 100, 'y': 0, 'size': 25}})
    x = v['layers'][0]
    assert (x['id'], x['place'], x['text'], x['on']) == (P, moved, 'ข่าวด่วน\nบรรทัดสอง', True) and sha(pic('placed')) != was, 'moved: the same file, another picture'
    with app.RESTREAM_LOCK:
        assert app.gfx_stale('placed') is None
    assert app.gfx_sync('placed') is False, 'a restart finds the picture in line with its record'
    # another picture for it: a file (and an id) of its own, but its tick, its place and its turn in the list stay
    v = app.save_gfx('placed', {'id': P, 'data': b64(png(w=120, h=20, extra=b'bar two')), 'name': 'แถบใหม่', 'text': 'ใหม่', 'look': 'black'})
    x = v['layers'][0]
    P2 = x['id']
    assert P2 != P and ids('placed') == [P2, F] and (x['name'], x['text'], x['look'], x['place'], x['on']) == ('แถบใหม่', 'ใหม่', 'black', moved, True), v
    assert not list(app.GFX.glob(f'placed.{P}*')) and inputs(composed()[-1])[1:] == [str(lfile('placed', P2)), str(lfile('placed', F))]
    clean(lambda: app.save_gfx('placed', {'id': P2, 'data': b64(png(extra=b'NOCOMPOSE'))}), 'Invalid data')       # cannot be drawn: the old one stays
    clean(lambda: app.save_gfx('placed', {'id': P, 'data': b64(good), 'name': 'x'}), 'ไม่พบกราฟิก')                # taken away meanwhile: never one more
    for bad in ('x', [], {}, 5, {'x': 1, 'y': 1}, {'x': -1, 'y': 0, 'size': 10}, {'x': 0, 'y': 101, 'size': 10}, {'x': 0, 'y': 0, 'size': 2},
                {'x': 0, 'y': 0, 'size': 101}, {'x': float('nan'), 'y': 0, 'size': 10}, {'x': 10 ** 400, 'y': 0, 'size': 10}, {'x': '1;', 'y': 0, 'size': 10}):
        clean(lambda: app.save_gfx('placed', {'id': P2, 'place': bad}), 'ตำแหน่ง')
        clean(lambda: app.save_gfx('placed', {'data': b64(good), 'name': 'x', 'place': bad}), 'ตำแหน่ง')
    # added and shown in one go, when the person asked for exactly that ("on" is the word true, nothing else)
    for on, want in ((True, True), ('yes', False), (1, False)):
        v = app.save_gfx('placed', {'data': b64(good), 'name': 'โชว์เลย', 'on': on})
        assert v['layers'][-1]['on'] is want and len(rec('placed')['of'][1]) == 2 + want, (on, v)
        app.save_gfx('placed', {'id': v['layers'][-1]['id'], 'remove': True})
    # a name cut through an emoji (a page's slice) is saved without the half, not refused for ever
    v = app.save_gfx('placed', {'data': b64(good), 'name': 'news\ud83d', 'text': 'news \ud83d', 'look': 'red'})
    assert v['layers'][-1]['name'] == 'news' and v['layers'][-1]['text'] == 'news ', v['layers'][-1]
    app.save_gfx('placed', {'id': v['layers'][-1]['id'], 'remove': True})
    # a full list takes no more, but one of them can still be given another picture
    keep, app.GFX_MAX_LAYERS = app.GFX_MAX_LAYERS, 2
    clean(lambda: app.save_gfx('placed', {'data': b64(good), 'name': 'x'}), 'ไม่เกิน 2')
    assert len(app.save_gfx('placed', {'id': P2, 'data': b64(raw_p)})['layers']) == 2
    app.GFX_MAX_LAYERS = keep
    # a place nobody can read (a record edited by hand): said, never drawn somewhere else
    (app.GFX / 'odd.json').write_text(json.dumps({'layers': [{'id': 'a' * 32, 'on': True, 'sha256': 'b' * 64, 'place': {'x': 'W'}}]}))
    assert 'ผิดรูป' in stage_view('odd')['gfx']['error']
    (app.GFX / 'odd.json').unlink()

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
    # (a record that names a picture which is gone is a LOST picture - not "nothing was ever set up", which is what a stage
    # with no record at all says)
    assert 'หายจากดิสก์' in refused(lambda: app.logo_conf('main'), ClipError) and 'ยังไม่มีโลโก้' not in said('main') and 'หายจากดิสก์' in said('main'), stage_view('main')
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
    # a channel that was on air when the app restarted is another matter: its graphics were unticked on air, which is
    # the operator's choice, so the restart resumes it on the empty picture (a new start is still refused, above)
    with app.RESTREAM_LOCK:
        app.logo_admit('adm', resumed=True)
    # and the page's list: a stage is listed for its graphics, not for an empty record (a logo removed on air leaves one)
    assert 'adm' in app.gfx_stages() and 'adm' in app.restream_state([])['stages']
    app.save_logo('bare', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    app.save_logo('bare', {'remove': True})
    assert pic('bare').exists() and app.logo_conf('bare')['any'] is False, 'an encoder on air would go on reading this empty picture'
    assert 'bare' not in app.gfx_stages() and 'bare' not in app.restream_state([])['stages'], 'nothing left to manage: not listed'
    before = disk()
    app.save_logo('never', {'remove': True})
    assert disk() == before, 'removing the logo of a stage that has nothing makes no picture'
    app.save_logo('adm', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert admit('adm') == '' and app.logo_conf('adm')['any'] is True

    # ---- the logo under the flag: saved, it is drawn into the stage's picture and swapped in with it ----
    n = len(renders())
    v = app.save_logo('lg', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert v['has'] and v['error'] is None and (v['corner'], v['size'], v['w'], v['h'], v['note']) == ('tr', 12, 40, 20, None), v
    assert [r['kind'] for r in renders()[n:]] == ['preview', 'compose', 'raw'] and (app.LOGOS / 'lg.png').read_bytes() == logo, renders()[n:]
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
    assert 'ยังไม่ถูกวาด' in admit('zold') and 'ยังไม่มีโลโก้' not in admit('zold'), 'a logo IS saved: its picture is what is missing'
    lines, tap = [], logging.Handler()
    tap.emit = lambda r: lines.append((r.levelname, r.getMessage()))
    app.log.addHandler(tap)
    before, n = disk(), len(renders())
    app.gfx_boot()
    app.log.removeHandler(tap)
    assert rec('zold')['of'] == [[sha(logo), 'tl', 10], []] and admit('zold') == '' and stage_view('zold')['logo']['error'] is None, rec('zold')
    assert any(lv == 'ERROR' and 'abad' in m for lv, m in lines), lines
    assert not list(app.GFX.glob('abad.*')) and 'ยังไม่ถูกวาด' in admit('abad'), 'no picture drawn from a logo nobody uploaded'
    after = disk()
    assert {k: x for k, x in after.items() if not k.startswith('gfx/zold.')} == before, 'every other stage was in line: untouched'
    assert [r['kind'] for r in renders()[n:]] == ['compose', 'raw'], f'one stage needed its picture, {len(renders()) - n} were drawn'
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

    # ---- a record cut short or edited by hand: every layer must carry a 32-hex id, an "on" that is a bool and a 64-hex
    # sha256. Every reader says so as ONE ClipError naming the stage; none of them lets a KeyError out (gfx_of's, in the
    # page's own state poll, would be a 500 for everyone) ----
    def wipe(*stages):
        for s in stages:
            for d_ in (app.LOGOS, app.GFX):
                for f in [*d_.glob(f'{s}.*'), *d_.glob(f'.{s}.*')]:
                    f.unlink()

    def boot_lines():
        """gfx_boot, and what it logged (level, text)."""
        got, tap = [], logging.Handler()
        tap.emit = lambda r: got.append((r.levelname, r.getMessage()))
        app.log.addHandler(tap)
        try:
            app.gfx_boot()
        finally:
            app.log.removeHandler(tap)
        return got

    R1 = up('rec', 'ชิ้นที่เปิด')
    tick('rec', R1)
    ok_rec = (app.GFX / 'rec.json').read_bytes()

    def edit(fn):
        r = json.loads(ok_rec)
        fn(r['layers'][0])
        (app.GFX / 'rec.json').write_text(json.dumps(r))
    for what, fn in {'no sha256': lambda x: x.pop('sha256'), 'sha256 too short': lambda x: x.update(sha256='ab' * 8),
                     'sha256 in capitals': lambda x: x.update(sha256=x['sha256'].upper()), 'sha256 null': lambda x: x.update(sha256=None),
                     'on is text': lambda x: x.update(on='yes'), 'on is a number': lambda x: x.update(on=1), 'no on': lambda x: x.pop('on'),
                     'id too short': lambda x: x.update(id='zz'), 'id is a number': lambda x: x.update(id=5), 'no id': lambda x: x.pop('id')}.items():
        edit(fn)
        why = refused(lambda: app.gfx_load('rec'), ClipError)
        assert 'rec' in why and 'ผิดรูป' in why, (what, why)
        with app.RESTREAM_LOCK:
            assert 'ผิดรูป' in refused(lambda: app.gfx_stale('rec'), ClipError), what
        v = stage_view('rec')       # (a KeyError anywhere in it ends this call: it is the page's own poll)
        assert 'ผิดรูป' in v['gfx']['error'] and v['gfx']['layers'] == [] and 'ผิดรูป' in v['logo']['error'], (what, v['gfx'], v['logo'])
        g_ = app.gfx_view('rec')
        assert 'ผิดรูป' in g_['error'] and g_['layers'] == [] and g_['rev'] is None, (what, g_)
        assert 'ผิดรูป' in admit('rec'), what
        clean(lambda: tick('rec', R1, False), 'ผิดรูป')                 # no save writes a list back over a record it cannot trust
        clean(lambda: up('rec', 'ชิ้นใหม่'), 'ผิดรูป')
        clean(lambda: app.save_gfx('rec', {'id': R1, 'remove': True}), 'ผิดรูป')
        clean(lambda: app.save_logo('rec', {'corner': 'tr', 'size': 12, 'data': b64(logo)}), 'ผิดรูป')
    # ... and at start-up (gfx_boot): said in the log, and the stages after it still get their pictures - whatever one of
    # them raises, listed or not (a record's own fault is a ClipError; the stand-in below raises what nobody listed)
    old_logo('a-boom', logo)        # (sorts before the broken record, and the other after it)
    old_logo('zz-after', logo)
    real_sync = app.gfx_sync

    def sync(stage):
        if stage == 'a-boom':
            raise KeyError('sha256')
        return real_sync(stage)
    app.gfx_sync = sync
    try:
        lines = boot_lines()
    finally:
        app.gfx_sync = real_sync
    assert any(lv == 'ERROR' and m.startswith('gfx rec:') and 'ผิดรูป' in m for lv, m in lines), lines
    assert any(lv == 'ERROR' and m.startswith('gfx a-boom:') for lv, m in lines), lines
    assert rec('zz-after')['of'] == [[sha(logo), 'tl', 10], []] and admit('zz-after') == '', 'the stage after both was still drawn'
    assert not list(app.GFX.glob('a-boom.*')), 'nothing drawn for the stage that raised'
    assert lfile('rec', R1).exists() and (app.GFX / f'rec.{R1}.thumb.png').exists(), 'the broken record\'s own files are kept'
    (app.GFX / 'rec.json').write_bytes(ok_rec)
    wipe('a-boom', 'zz-after', 'rec')

    # ---- gfx_sweep (gfx_boot runs it): what a crash in the middle of a save leaves is tidied at start-up - its temporary files
    # and the layer files no record lists - and nothing else: not a layer the record lists, nothing of a stage whose record
    # cannot be read (kept for whoever repairs it) ----
    K = up('swp', 'ชิ้นที่เก็บไว้')
    tick('swp', K)
    oid, oid2 = 'a' * 32, 'b' * 32
    leftovers = [app.GFX / f'swp.{oid}.png', app.GFX / f'swp.{oid}.thumb.png',                  # an upload written before its commit
                 app.GFX / '.swp.deadbeef.png', app.GFX / '.swp.deadbeef.json']                 # a picture and a record being swapped in
    kept = [lfile('swp', K), app.GFX / f'swp.{K}.thumb.png', app.GFX / 'swp.json', pic('swp')]
    # held: a stage whose record cannot be read, and a stage with layer files and NO record at all (a volume restored without
    # it: the record is the only thing that names them, so its uploads must survive the next start)
    held = [app.GFX / f'swpbad.{oid}.png', app.GFX / f'swpbad.{oid2}.thumb.png', app.GFX / 'swpbad.json',
            app.GFX / f'swpnone.{oid2}.png', app.GFX / f'swpnone.{oid2}.thumb.png']
    (app.GFX / 'swpbad.json').write_bytes(b'{not json')
    for f in leftovers + [h for h in held if h.suffix == '.png']:
        f.write_bytes(b'\x89PNG-left')
    assert all(f.exists() for f in leftovers + kept + held)
    lines = boot_lines()
    assert not any(f.exists() for f in leftovers), [f.name for f in leftovers if f.exists()]
    assert all(f.exists() for f in kept + held), [f.name for f in kept + held if not f.exists()]
    gone_names = sorted(re.search(r'removed (\S+)', m)[1] for lv, m in lines if lv == 'WARNING' and 'removed' in m)
    assert gone_names == sorted(f.name for f in leftovers), (gone_names, lines)
    assert not list(app.GFX.glob('.*')) and rec('swp')['layers'][0]['on'] is True and admit('swp') == ''
    wipe('swpbad', 'swpnone')
    # a sweep that fails itself - whatever it raises - is said in the log and never keeps the app from starting
    real_sweep = app.gfx_sweep

    def broken_sweep():
        raise RuntimeError('stand-in: the directory cannot be read')
    app.gfx_sweep = broken_sweep
    try:
        lines = boot_lines()
    finally:
        app.gfx_sweep = real_sweep
    assert any(lv == 'ERROR' and 'sweeping' in m for lv, m in lines), lines

    # ---- gfx_stale: the drawn picture against what the logo's files and the ticks say NOW. save_logo swaps the logo's three
    # files one step before the commit that redraws the picture; a failure between the two (a full disk) leaves the page on
    # the new logo and the air on the old one. After every ordinary save it is None - a false word would refuse a Start for
    # nothing ----
    def stale(stage):
        with app.RESTREAM_LOCK:
            return app.gfx_stale(stage)

    def in_line(stage, what):
        assert stale(stage) is None and app.logo_view(stage)['error'] is None, (what, stale(stage), app.logo_view(stage)['error'])
    assert stale('stl') is None, 'nothing saved'
    S1 = up('stl', 'แถบ')
    in_line('stl', 'upload')
    tick('stl', S1)
    in_line('stl', 'tick')
    app.save_logo('stl', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    in_line('stl', 'logo new')
    app.save_logo('stl', {'corner': 'bl', 'size': 20})
    in_line('stl', 'logo moved')
    tick('stl', S1, False)
    in_line('stl', 'untick')
    app.save_logo('stl', {'remove': True})
    in_line('stl', 'logo removed')
    app.save_logo('stl', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert app.gfx_sync('stl') is False
    in_line('stl', 'gfx_sync')
    tick('stl', S1)
    in_line('stl', 'ticked again')
    # the ticks too: a layer's "on" that is not what the picture was drawn from (a record edited by hand, half written) is as stale
    # as a logo that was swapped under it - the picture on air has a graphic the page says is off
    ok_stl = (app.GFX / 'stl.json').read_bytes()
    r_ = json.loads(ok_stl)
    r_['layers'][0]['on'] = False
    (app.GFX / 'stl.json').write_text(json.dumps(r_))
    why = stale('stl')
    assert why and 'stl' in why and app.logo_view('stl')['error'] == why, why
    (app.GFX / 'stl.json').write_bytes(ok_stl)
    in_line('stl', 'record restored')
    # the half-done save: the logo's three files as save_logo swaps them, the commit that redraws the picture never came
    READY.add('stl')
    xs = add('stl', 'YouTube', 'k-stl', logo=True)
    old_logo('stl', png(w=48, h=24, extra=b'a newer logo'))
    why = stale('stl')
    assert why and 'stl' in why and 'ไม่ตรงกับโลโก้' in why, why
    assert app.logo_view('stl')['error'] == why and stage_view('stl')['logo']['error'] == why, 'the page says so now'
    assert admit('stl') == why, 'a new start is refused with that word'
    with app.RESTREAM_LOCK:
        app.logo_admit('stl', resumed=True)         # (a restart carries on what was on air: it is never asked)
    r = start('stl', [xs])[0]
    assert not r['ok'] and 'ไม่ตรงกับโลโก้' in r['error'] and not calls('k-stl') and not lcalls('stl') and 'stl' not in app.LOGO_RUN, r
    tick('stl', S1, False)                          # any save draws the picture from the files as they are now: healed
    in_line('stl', 'healed by a save')
    assert admit('stl') == ''
    assert start('stl', [xs])[0]['ok']
    wait('stl', xs, 'streaming')
    stop_all()


    # ---- after a restart (resume_restreams): a logo channel whose graphics were all unticked on air carries on - that was the
    # operator's own choice, and an encoder respawn goes on with that empty picture too - while a NEW start on the stage is still
    # refused. And main() draws every stage's picture (gfx_boot) before it resumes anything: the resumed channel needs it ----
    READY.add('rsm')
    Z = up('rsm', 'ชิ้นเดียว')
    tick('rsm', Z)
    tick('rsm', Z, False)           # (ticked, then taken off on air: nothing on the picture)
    xr = add('rsm', 'YouTube', 'k-rsm', logo=True)
    assert 'ไม่มีกราฟิกที่เปิดอยู่' in admit('rsm') and app.logo_conf('rsm')['any'] is False
    app.set_dest('rsm', xr, armed=True, last=None)
    (app.RESTREAM / '.alive').touch()
    t0 = time.time()
    app.resume_restreams()
    assert set(app.RESTREAM_RUN) == {('rsm', xr)}, list(app.RESTREAM_RUN)
    wait('rsm', xr, 'streaming')
    assert not any('ส่งต่อหลังแอปเริ่มใหม่ไม่ได้' in t for t in texts_since('rsm', t0)) and any('ส่งต่อให้เอง' in t for t in texts_since('rsm', t0))
    assert len(lcalls('rsm')) == 1 and calls('k-rsm')[-1][calls('k-rsm')[-1].index('-i') + 1].startswith(FEED), 'on the encoder\'s empty picture'
    assert 'ไม่มีกราฟิกที่เปิดอยู่' in admit('rsm'), 'a new start on that stage is still refused'
    stop_all()

    def drive_main(gfx):
        """app.main() with everything it would start stubbed out (it ends in serve_forever, which is the stub's too) ->
        the order in which it called them. Driven, not read: a source check would pass a call that sits in dead code."""
        order = []
        names = ('check_config', 'recover_interrupted', 'recover_replays', 'gfx_boot', 'resume_restreams', 'resume_relays', 'janitor_loop',
                 'replay_watch_loop', 'restream_watch_loop', 'relay_loop', 'show_loop', 'relay_tools', 'yt_startup', 'fb_startup')
        real = {n: getattr(app, n) for n in names + ('ThreadingHTTPServer', 'LOGO_GFX')}
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level          # (main() sets the root logger up)

        class Srv:
            def __init__(self, addr, handler): order.append('listen')
            def serve_forever(self): order.append('serve')
        for n in names:
            setattr(app, n, lambda n=n: order.append(n))
        app.ThreadingHTTPServer, app.LOGO_GFX = Srv, gfx
        try:
            app.main()
            until(lambda: set(names) - {'gfx_boot'} <= set(order), lambda: f'main() to have started everything: {order}')
        finally:
            for n, f in real.items():
                setattr(app, n, f)
            root.handlers[:] = handlers
            root.setLevel(level)
        return order
    order = drive_main(True)
    assert order.index('check_config') < order.index('gfx_boot') < order.index('resume_restreams') < order.index('resume_relays') < order.index('serve'), order
    assert 'gfx_boot' not in drive_main(False), 'the flag off: no pictures to draw'

    # ---- the word about channels that cannot get a graphic (save_gfx): a push that is sending and carries no logo/graphics tick is
    # named when the picture changes; one that carries the tick is not, and neither is one already on its way out (its stop is set,
    # its thread not yet gone). Stand-in runs: the note reads only the run's own record, so no thread is needed ----
    PL = up('pln', 'ชิ้น')

    def run_of(did, name, logo_, leaving=False):
        with app.RESTREAM_LOCK:
            r_ = app.RESTREAM_RUN[('pln', did)] = app.new_run('pln', {'id': did, 'name': name, 'logo': logo_}, {'ident': f'{did}:pln'})
            if leaving:
                r_['stop'].set()
    try:
        assert tick('pln', PL)['note'] is None, 'nothing is sending: no word'
        tick('pln', PL, False)
        run_of('p1', 'ช่องธรรมดา', False)
        run_of('p2', 'ช่องที่ติ๊กไว้', True)
        run_of('p3', 'ช่องที่กำลังหยุด', False, leaving=True)
        v = tick('pln', PL)
        assert 'ช่องธรรมดา' in v['note'] and 'ช่องที่ติ๊กไว้' not in v['note'] and 'ช่องที่กำลังหยุด' not in v['note'], v['note']
        v = app.save_gfx('pln', {'data': b64(good), 'name': 'ยังไม่เปิด'})        # an upload changes nothing that is sent: no word
        assert v['note'] is None, v['note']
    finally:
        with app.RESTREAM_LOCK:
            for did in ('p1', 'p2', 'p3'):
                app.RESTREAM_RUN.pop(('pln', did), None)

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
    assert given == str(twin('air')) and e == app.logo_cmd('air', app.gfx_conf('air'), Path(e[-1]).parent, 'srt')[len(app.LOGO_FFMPEG):], e
    for key in ('k-yt', 'k-fb'):
        assert calls(key)[0][calls(key)[0].index('-i') + 1] == e[-1], calls(key)[0]
    proc = app.LOGO_RUN['air']['proc']
    assert proc.pid == lcalls('air')[0]['pid']

    def onair():
        """The picture on air, by the file the encoder was given: the raw twin of the drawn picture, as the record names it."""
        raw = Path(given).read_bytes()
        assert len(raw) == 5184000 and raw[:32] == hashlib.sha256(pic('air').read_bytes()).digest() and sha(raw) == rec('air')['raw'], \
            'the file the encoder reads is not the twin of the picture the record names'
        return sha(pic('air'))

    def same(p, spawns):
        """Still that encoder process, and no push was reconnected: (why not) or ''."""
        time.sleep(0.3)         # (several passes of the watch: nothing is cut a moment after the save either)
        bad = [w for w, ok in (('another encoder process', app.LOGO_RUN.get('air', {}).get('proc') is p),
                               ('the encoder ended', p.poll() is None),
                               (f'{len(lcalls("air"))} encoder starts', len(lcalls('air')) == spawns),
                               ('a push was reconnected', (len(calls('k-yt')), len(calls('k-fb')), len(calls('k-clean'))) == (spawns, spawns, 1)),
                               ('a channel is not sending', all(view('air', x)['status'] == 'streaming' for x in (a, b, c)))) if not ok]
        return ', '.join(bad)

    was, t0 = onair(), time.time()
    v = tick('air', B)
    now = onair()
    assert v['on_air'] is True and now != was and now == app.gfx_conf('air')['sha256'] and v['rev'] == now[:12], (v, was, now)
    # the channel that does not carry the tick never gets the picture: said, by name - and only it, not the two that do
    assert 'Partner (clean)' in (v['note'] or '') and 'YouTube' not in v['note'] and 'Facebook' not in v['note'], v
    assert rec('air')['of'] == [None, [[A, rec('air')['layers'][0]['sha256']], [B, rec('air')['layers'][1]['sha256']]]]
    assert any('กำลังส่งอยู่' in t for t in texts_since('air', t0)), texts_since('air', t0)
    assert same(proc, 1) == '', same(proc, 1)
    # an upload on air changes nothing that is sent, and says so (on_air false: the page does not announce a change)
    v = app.save_gfx('air', {'data': b64(good), 'name': 'ยังไม่เปิด'})
    assert v['on_air'] is False and onair() == now and same(proc, 1) == '', v
    assert v['note'] is None, 'nothing that is sent changed: no word about the channel that is not ticked either'
    v = app.save_gfx('air', {'id': v['layers'][-1]['id'], 'remove': True})
    assert v['on_air'] is False and onair() == now
    # the logo too (with the flag off it is locked from Start to Stop - test_logo.py): saved and removed on air
    assert 'air' in app.LOGO_RUN and sum(st == 'air' and r['logo'] for (st, _), r in app.RESTREAM_RUN.items()) == 2
    v = app.save_logo('air', {'corner': 'tr', 'size': 12, 'data': b64(logo)})
    assert v['has'] and v['error'] is None and v['enc']['status'] == 'streaming' and rec('air')['of'][0] == [sha(logo), 'tr', 12], v
    assert onair() not in (was, now) and onair() == app.gfx_conf('air')['sha256'] and same(proc, 1) == '', same(proc, 1)
    v = app.save_logo('air', {'remove': True})
    assert not v['has'] and v['note'] is None and onair() == now and same(proc, 1) == '', (v, same(proc, 1))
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
    assert v['on_air'] is True and onair() == app.gfx_conf('air')['sha256'] and same(proc2, 2) == '', (v, same(proc2, 2))
    # a save that stopped half way (the logo's files swapped, the picture not redrawn) while channels are sending: the page says
    # so, a new start is refused and a restart's resume is not - and nothing that is sending is touched. The next save heals it
    old_logo('air', png(w=48, h=24, extra=b'half a save'))
    why = stale('air')
    assert why and 'air' in why and app.logo_view('air')['error'] == why and admit('air') == why, why
    with app.RESTREAM_LOCK:
        app.logo_admit('air', resumed=True)
    assert same(proc2, 2) == '', same(proc2, 2)
    v = tick('air', B)
    assert v['on_air'] is True and stale('air') is None and app.logo_view('air')['error'] is None and admit('air') == '', (v, stale('air'))
    assert 'tl' == rec('air')['of'][0][1] and same(proc2, 2) == '', 'the new logo is on the picture now'

    # ---- the encoder says it cannot open the picture: from that line on ffmpeg never reads that file again (measured), so the
    # encoder is cut. That is not the end of the show: its successor reads the picture's sha256 again under the lock.
    # INTACT (one open that failed): a new encoder within seconds, the channels back on it, the yellow bar saying why.
    # GONE or CHANGED: every ticked channel STOPPED with that true reason - not "ffmpeg cannot read it" - and none retried
    # on a picture nobody can read. The clean channel never notices ----
    t0, n_enc = time.time(), len(lcalls('air'))
    (tmp / 'badpic-air').write_text('1')            # one process says it: the one on air
    until(lambda: len(lcalls('air')) == n_enc + 1 and all(view('air', x)['status'] == 'streaming' for x in (a, b))
          and len(calls('k-yt')) == 3 and len(calls('k-fb')) == 3,
          lambda: f'a new encoder and both channels back on it: {len(lcalls("air"))} encoders, {view("air", a)["status"]} {view("air", a)["text"]}')
    proc3 = app.LOGO_RUN['air']['proc']
    assert proc3 is not proc2 and proc2.poll() is not None and proc3.pid == lcalls('air')[-1]['pid'] and proc3.poll() is None
    assert ('air', a) in app.RESTREAM_RUN and ('air', b) in app.RESTREAM_RUN, 'not stopped: never left the list'
    # (while it is retried the words are neutral - the file has not been checked yet; "broken or lost, save again" is for
    # the stop, where the sha256 check or the retries have said so)
    assert any(app.LOGO_RETRY in t and app.LOGO_BAD not in t and 'กำลังเริ่มใหม่' in t for t in texts_since('air', t0)), texts_since('air', t0)
    assert app.LOGO_RETRY in (app.WARNINGS.get('logo:air') or '') and app.LOGO_BAD not in (app.WARNINGS.get('logo:air') or ''), app.WARNINGS.get('logo:air')
    assert view('air', c)['status'] == 'streaming' and len(calls('k-clean')) == 1
    # a byte of the picture changed on disk, then the line again: the next spawn finds out, and says THAT
    good_pic = pic('air').read_bytes()
    pic('air').write_bytes(good_pic[:-20] + bytes([good_pic[-20] ^ 1]) + good_pic[-19:])
    (tmp / 'badpic-air').write_text('1')
    va, vb = gone('air', a), gone('air', b)
    for v in (va, vb):
        assert v['status'] == 'stopped' and v['by'] == 'system' and not v['armed'], v
        assert 'ไม่ตรงกับที่บันทึกไว้' in v['text'] and app.LOGO_BAD not in v['text'], v
        assert 'ไม่ส่งออกแบบไม่มีโลโก้แทน' in v['text'], v
    until(lambda: 'air' not in app.LOGO_RUN and proc3.poll() is not None, 'the encoder cut and gone')
    time.sleep(0.5)
    assert (len(lcalls('air')), len(calls('k-yt')), len(calls('k-fb'))) == (n_enc + 1, 3, 3), 'stopped is stopped: nothing was started again'
    assert view('air', c)['status'] == 'streaming' and len(calls('k-clean')) == 1
    pic('air').write_bytes(good_pic)
    stop_all()
    for key in ('k-yt', 'k-fb'):        # never without the graphics: every push of a ticked channel read the encoder's feed
        for argv in calls(key):
            assert argv[argv.index('-i') + 1].startswith(FEED), argv
    assert calls('k-clean')[0][calls('k-clean')[0].index('-i') + 1].startswith('srt://')

    # ---- the same with the picture GONE (not changed): that is what is said ----
    READY.add('air2')
    G2 = up('air2', 'ชิ้น')
    tick('air2', G2)
    x2 = add('air2', 'YouTube', 'k-air2', logo=True)
    assert start('air2', [x2])[0]['ok']
    wait('air2', x2, 'streaming')
    keep_pic = pic('air2').read_bytes()
    pic('air2').unlink()
    (tmp / 'badpic-air2').write_text('1')
    v = gone('air2', x2)
    assert v['status'] == 'stopped' and 'หายจากดิสก์' in v['text'] and 'ยังไม่มีโลโก้' not in v['text'] and app.LOGO_BAD not in v['text'], v
    pic('air2').write_bytes(keep_pic)
    stop_all()
    # ... an encoder that says it from its first moment, twice, before it ever worked: stopped, with ffmpeg's word for it
    READY.add('tw')
    G3 = up('tw', 'ชิ้น')
    tick('tw', G3)
    x3 = add('tw', 'YouTube', 'k-tw', logo=True)
    (tmp / 'badpic-tw').write_text('999')
    assert start('tw', [x3])[0]['ok']
    v = gone('tw', x3)
    assert v['status'] == 'stopped' and app.LOGO_BAD in v['text'] and len(lcalls('tw')) == 2, (v, len(lcalls('tw')))
    assert 'กราฟิก' in app.LOGO_BAD, 'with the flag on, ffmpeg\'s word is about the graphics picture, not the logo file'
    (tmp / 'badpic-tw').unlink()
    stop_all()
    # ... and one that worked and then says it every time: tried again and again - it did work - but not for ever (RESTREAM_GIVEUP)
    READY.add('gv')
    G4 = up('gv', 'ชิ้น')
    tick('gv', G4)
    x4 = add('gv', 'YouTube', 'k-gv', logo=True)
    keep, app.RESTREAM_GIVEUP = app.RESTREAM_GIVEUP, 1.5
    try:
        assert start('gv', [x4])[0]['ok']
        wait('gv', x4, 'streaming')
        time.sleep(0.6)             # (a good spell: REPLAY_STEADY of feed)
        (tmp / 'badpic-gv').write_text('99999')
        v = gone('gv', x4, timeout=30)
    finally:
        app.RESTREAM_GIVEUP = keep
    assert v['status'] == 'stopped' and app.LOGO_BAD in v['text'] and len(lcalls('gv')) >= 3, (v, len(lcalls('gv')))
    (tmp / 'badpic-gv').unlink()
    stop_all()

    # ---- the stage's shape (no canvas): the one drawn picture is 16:9 and goes over the stage's frame fitted and centred, so on
    # a stage that is not 16:9 the corner logo lands elsewhere than the page's preview shows. The encoder says so when it first
    # starts - the yellow bar and the log - and goes on: most stages are 16:9, nothing is refused ----
    PFAKE = tmp / 'fake_probe.py'
    PFAKE.write_text(r'''
import os, sys
d = os.environ['FAKE_DIR']
open(d + '/probe-calls', 'a').write(' '.join(sys.argv[1:]) + '\n')
if os.path.exists(d + '/probe-answer'):
    sys.stdout.write(open(d + '/probe-answer').read())
sys.exit(1 if os.path.exists(d + '/probe-fails') else 0)
''')
    app.LOGO_FFPROBE = [sys.executable, str(PFAKE)]
    for st_ in ('shp', 'cvs'):
        sd = app.DVR / st_ / '20261209-100000'
        sd.mkdir(parents=True)
        (sd / 'seg_00001.ts').write_text('x')
        (sd / 'index.m3u8').write_text('#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:2026-12-09T10:00:00.000+0700\n#EXTINF:2.0,\nseg_00001.ts\n')

    def probed():
        f = tmp / 'probe-calls'
        return [x for x in f.read_text().splitlines() if 'sample_aspect_ratio' in x] if f.exists() else []

    def answer(text): (tmp / 'probe-answer').write_text(text)
    for text, want in (('1920,1080,1:1\n', (1920, 1080, 16 / 9)), ('1440,1080,1:1\n', (1440, 1080, 4 / 3)),
                       ('1440,1080,4:3\n', (1440, 1080, 16 / 9)),      # anamorphic: 16:9 on the screen, but the overlay is placed by stored pixels
                       ('1920,1080,0:1\n', (1920, 1080, 16 / 9)), ('1920,1080,N/A\n', (1920, 1080, 16 / 9))):     # (a sample ratio nobody knows is 1:1)
        answer(text)
        got = app.stage_shape('shp')
        assert got and got[:2] == want[:2] and abs(got[2] - want[2]) < 1e-9, (text, got)
    for text in ('N/A\n', 'N/A,N/A,N/A\n', 'garbage', '', '1920\n', '1920,0,1:1\n'):
        answer(text)
        assert app.stage_shape('shp') is None, text
    (tmp / 'probe-answer').unlink()
    (tmp / 'probe-fails').touch()
    assert app.stage_shape('shp') is None, 'ffprobe exits 1 and says nothing'
    (tmp / 'probe-fails').unlink()
    n = len(probed())
    assert app.stage_shape('nothing-recorded') is None and len(probed()) == n, 'no recording of that stage: nothing to ask'
    READY.add('shp')
    SH = up('shp', 'ชิ้น')
    tick('shp', SH)
    xp = add('shp', 'YouTube', 'k-shp', logo=True)
    app.SHAPE_WAIT, app.SHAPE_TRIES = 0.05, 4         # (the probe runs beside the encoder and tries again: a stage that has just come live has no segment yet)
    for text, warns in (('1920,1080,1:1\n', False), ('1440,1080,1:1\n', True), ('1440,1080,4:3\n', True), ('N/A\n', None), ('garbage', None)):
        answer(text)
        n, t0 = len(probed()), time.time()
        assert start('shp', [xp])[0]['ok'], text
        wait('shp', xp, 'streaming')
        shaped = lambda: [t for t in texts_since('shp', t0) if 'ไม่ใช่ 16:9' in t]      # noqa: E731
        unread = lambda: [t for t in texts_since('shp', t0) if 'อ่านรูปทรงภาพของเวทีไม่ได้' in t]      # noqa: E731
        if warns:
            until(lambda: app.WARNINGS.get('logo:shp:shape'), f'the shape said for {text!r}')
            key = app.WARNINGS['logo:shp:shape']
            assert '1440x1080' in key and shaped() == [key] and not unread() and len(probed()) == n + 1, (text, key, shaped(), len(probed()) - n)
            m = len(lcalls('shp'))
            (tmp / 'die-shp').touch()               # the stage's read lost: a new encoder on the same thread
            until(lambda: len(lcalls('shp')) == m + 1 and view('shp', xp)['status'] == 'streaming', 'a second encoder, the channel back on it')
            time.sleep(0.5)
            assert len(probed()) == n + 1 and app.WARNINGS.get('logo:shp:shape') == key, 'said once per encoder thread, not at every spawn'
            assert shaped() == [key]
        elif warns is None:                          # unreadable: tried SHAPE_TRIES times, then said (not silently skipped)
            until(unread, f'"could not read the stage\'s shape" for {text!r}')
            assert len(probed()) == n + app.SHAPE_TRIES and 'logo:shp:shape' not in app.WARNINGS and not shaped(), (text, len(probed()) - n)
        else:
            until(lambda: len(probed()) == n + 1, f'one probe for {text!r}')
            time.sleep(0.3)
            assert 'logo:shp:shape' not in app.WARNINGS and not shaped() and not unread() and len(probed()) == n + 1, (text, shaped(), unread())
        stop_all()
        assert 'logo:shp:shape' not in app.WARNINGS, 'the bar goes with the encoder'

    # ---- canvas_reslate (the canvas has its own suite, test_canvas.py: here only what LOGO_GFX adds to it) ----
    CV = up('cvr', 'ชิ้น')
    tick('cvr', CV)
    faults, real_fault, real_render = [], app.canvas_fault, app.canvas_render
    app.canvas_fault = lambda c, t: (faults.append(t), real_fault(c, t))
    outcome = {}

    def render(cmd, job=None):
        """canvas_render's stand-in: draws the slate as text, or says why not; `rmdir`: the canvas ends while it renders."""
        out = Path(cmd[-1])
        if outcome.get('write', True):
            out.write_text('new slate')
        if outcome.get('rmdir'):
            shutil.rmtree(out.parent)
        return outcome.get('why')

    def reslate(**what):
        outcome.clear()
        outcome.update(what)
        del faults[:]
        d_ = tmp / f'cv-{uuid.uuid4().hex[:6]}'
        d_.mkdir()
        (d_ / 'slate.ts').write_text('old slate')
        c_ = {'stage': 'cvr', 'dir': d_, 'fps': 30, 'fault': None, 'gfx_rev': 5}
        t0 = time.time()
        app.canvas_render = render
        try:
            app.canvas_reslate(c_, 'cvr')
        finally:
            app.canvas_render = real_render
        return c_, [t for t in texts_since('cvr', t0) if 'วาดภาพพัก' in t]
    try:
        c_, said = reslate()                                    # drawn: the slate is replaced, nothing else moves
        assert (c_['dir'] / 'slate.ts').read_text() == 'new slate' and c_['gfx_rev'] == 5 and 'reslate_at' not in c_ and not faults and not said, c_
        for what in ({'why': 'stand-in: ffmpeg refuses'}, {'write': False}):      # said why / "fine" and nothing written
            c_, said = reslate(**what)
            assert (c_['dir'] / 'slate.ts').read_text() == 'old slate', 'the slate on the canvas is still the old one'
            assert c_['gfx_rev'] == -1 and abs(c_['reslate_at'] - (time.time() + app.CANVAS_RESLATE_RETRY)) < 3, c_
            assert len(faults) == 1 and 'ภาพพักยังเป็นกราฟิกชุดเดิม' in faults[0] and c_['fault'][1] == faults[0] and len(said) == 1, (faults, said)
        for what in ({'why': 'stand-in: ffmpeg refuses', 'rmdir': True}, {'rmdir': True}):       # the canvas ended while it rendered
            c_, said = reslate(**what)
            assert c_['gfx_rev'] == 5 and 'reslate_at' not in c_ and not faults and c_['fault'] is None and not said, (what, c_, faults, said)
    finally:
        app.canvas_fault, app.canvas_render = real_fault, real_render
    # the canvas's tick (run_canvas), driven: a save moves GFX_REV and the slate is drawn again; one that failed is tried again
    # after CANVAS_RESLATE_RETRY - NOT before (a fault every tick would bury the log and hold a core). The stage does not
    # deliver here, so no instance is started: only the tick, the reslate and the slate. A start would be refused (no signal),
    # so the logo push the canvas lives for is a stand-in record in RESTREAM_RUN - it is all logo_users looks at
    CA, CB = up('cvs', 'ชิ้นแรก'), up('cvs', 'ชิ้นที่สอง')
    tick('cvs', CA)
    renders_of = []
    outcome.clear()

    def render2(cmd, job=None):
        out = Path(cmd[-1])
        renders_of.append((out.name, time.time()))
        if outcome.get('why'):
            return outcome['why']
        out.write_text(f'slate {len(renders_of)}')
        return None
    keep = {k: getattr(app, k) for k in ('LOGO_CANVAS', 'LOGO_FPS', 'CANVAS_TICK', 'CANVAS_RESLATE_RETRY', 'canvas_render')}
    app.LOGO_CANVAS, app.LOGO_FPS, app.CANVAS_TICK, app.CANVAS_RESLATE_RETRY, app.canvas_render = True, '30', 0.05, 1.0, render2
    answer('1440,1080,1:1\n')       # (a 4:3 stage: were it asked, the shape warning would follow)
    n_probe = len(probed())
    try:
        with app.RESTREAM_LOCK:
            app.RESTREAM_RUN[('cvs', 'stand-in')] = app.new_run('cvs', {'id': 'stand-in', 'name': 'stand-in', 'logo': True},
                                                                  {'ident': 'stand-in:cvs'})
        assert app.logo_feed('cvs') is None
        cv = app.LOGO_RUN['cvs']
        until(lambda: [x for x, _ in renders_of] == ['slate.ts'], lambda: f'the first slate: {renders_of}')
        slate = lambda: [t for x, t in renders_of if x == 'slate-new.ts']
        outcome['why'] = 'stand-in: ffmpeg refuses'
        t0 = time.time()
        tick('cvs', CB)
        until(lambda: len(slate()) == 1, 'the slate drawn again with the save')
        until(lambda: cv['gfx_rev'] == -1 and cv.get('reslate_at', 0) > time.time(), lambda: f'the failure noted for a retry: {cv["gfx_rev"]}')
        time.sleep(0.6)
        assert len(slate()) == 1, 'not tried again before CANVAS_RESLATE_RETRY'
        until(lambda: len(slate()) == 2, 'tried again after it', timeout=6)
        assert app.CANVAS_RESLATE_RETRY - 0.1 <= slate()[1] - slate()[0] < app.CANVAS_RESLATE_RETRY + 2, slate()
        assert len([t for t in texts_since('cvs', t0) if 'stand-in' in t]) == 1, 'the same fault is said once, not at every try'
        del outcome['why']
        until(lambda: len(slate()) == 3 and cv['gfx_rev'] == app.GFX_REV['cvs'] and (cv['dir'] / 'slate.ts').read_text() == f'slate {len(renders_of)}',
              lambda: f'the slate drawn again at last: {len(slate())} tries, {cv["gfx_rev"]} vs {app.GFX_REV["cvs"]}', timeout=6)
        k_ = len(slate())
        time.sleep(0.5)
        assert len(slate()) == k_, 'drawn once it worked: not again'
        assert not [x for x in probed()[n_probe:] if '/cvs/' in x] and 'logo:cvs:shape' not in app.WARNINGS, 'the canvas squares the picture itself: never asked'
    finally:
        with app.RESTREAM_LOCK:
            app.RESTREAM_RUN.pop(('cvs', 'stand-in'), None)
        until(lambda: not app.LOGO_RUN, lambda: f'the canvas to end with its last push: {list(app.LOGO_RUN)}')
        for k, f in keep.items():
            setattr(app, k, f)

    # ... and the same on the canvas's path (run_canvas): a first "cannot open" with the picture intact is an instance that is
    # started again; with the picture gone or changed, the next start finds out and the push stops with THAT. The canvas's
    # pieces are test_canvas.py's: its instances here never deliver one, so it stays before its first live picture (where a
    # second cut in a row would stop it whatever the picture - so the changed picture is put there BEFORE the first cut)
    READY.add('cvx')
    CX = up('cvx', 'ชิ้น')
    tick('cvx', CX)
    xx = add('cvx', 'YouTube', 'k-cvx', logo=True)
    keep = {k: getattr(app, k) for k in ('LOGO_CANVAS', 'LOGO_FPS', 'CANVAS_TICK')}
    app.LOGO_CANVAS, app.LOGO_FPS, app.CANVAS_TICK = True, '30', 0.05
    try:
        (tmp / 'badpic-cvx').write_text('1')            # the first instance says it
        t0 = time.time()
        assert start('cvx', [xx])[0]['ok']
        until(lambda: len(lcalls('cvx')) == 2, lambda: f'a second instance after the cut: {len(lcalls("cvx"))}')
        time.sleep(0.5)
        assert 'cvx' in app.LOGO_RUN and ('cvx', xx) in app.RESTREAM_RUN and view('cvx', xx)['status'] != 'stopped' and len(lcalls('cvx')) == 2
        assert any(app.LOGO_RETRY in t and 'กำลังเริ่มใหม่' in t and '/' not in t.split('(')[0].replace('ช่องที่ใส่โลโก้', '') for t in texts_since('cvx', t0)), texts_since('cvx', t0)   # (said in words, not the encoder's own line with a server path in it)
        stop_all()
        n = len(lcalls('cvx'))
        assert start('cvx', [xx])[0]['ok']
        until(lambda: len(lcalls('cvx')) == n + 1, 'an instance on air')
        good_pic = pic('cvx').read_bytes()
        pic('cvx').write_bytes(good_pic[:-20] + bytes([good_pic[-20] ^ 1]) + good_pic[-19:])
        (tmp / 'badpic-cvx').write_text('1')            # ... and it says it
        v = gone('cvx', xx)
        assert v['status'] == 'stopped' and v['by'] == 'system' and 'ไม่ตรงกับที่บันทึกไว้' in v['text'] and 'Could not open' not in v['text'], v
        assert len(lcalls('cvx')) == n + 1, 'stopped is stopped: no further instance'
        pic('cvx').write_bytes(good_pic)
    finally:
        stop_all()
        for k, f in keep.items():
            setattr(app, k, f)

    # ---- two saves at once: each reads the list, draws, then writes it back - one at a time (GFX_SAVE), or the second writes
    # over the first's tick. gfx_build is slowed so the second save starts while the first is still drawing ----
    P1, P2 = up('cc', 'ชิ้น 1'), up('cc', 'ชิ้น 2')
    real_build, real_lock = app.gfx_build, app.GFX_SAVE

    class NoLock:
        def __enter__(self): return self
        def __exit__(self, *e): return False

    SLOW = [0.4]

    def slow_build(*a_, **k_):
        got = real_build(*a_, **k_)
        time.sleep(SLOW[0])
        return got

    def race(lock):
        for lid in (P1, P2):
            tick('cc', lid, False)
        errs = []

        def go(lid, delay):
            time.sleep(delay)
            try:
                tick('cc', lid)
            except Exception as e:  # noqa: BLE001 - reported below
                errs.append(e)
        app.gfx_build, app.GFX_SAVE = slow_build, lock
        try:
            ts = [threading.Thread(target=go, args=(P1, 0)), threading.Thread(target=go, args=(P2, 0.05))]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
        finally:
            app.gfx_build, app.GFX_SAVE = real_build, real_lock
        assert not errs, errs
        return [x['on'] for x in rec('cc')['layers']]
    assert race(real_lock) == [True, True], 'two ticks 50 ms apart: both are in'
    assert rec('cc')['of'][1] == [[x['id'], x['sha256']] for x in rec('cc')['layers']] and app.gfx_conf('cc')['sha256'] == rec('cc')['sha256']
    assert race(NoLock()) != [True, True], 'the check can fail: without the lock the second save writes over the first one\'s tick'
    tick('cc', P1)
    tick('cc', P2)

    # ... and a logo saved while a tick is being drawn: the logo's save takes the same lock, or it draws from the list as it was
    # before the tick and writes the picture back without it (or the tick is refused: "the logo was changed meanwhile")
    def race_logo(lock):
        for lid in (P1, P2):
            tick('cc', lid, False)
        errs = []

        def go(fn, delay):
            time.sleep(delay)
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - reported below
                errs.append(e)
        app.gfx_build, app.GFX_SAVE, SLOW[0] = slow_build, lock, 1.0     # (the logo's save draws a preview first: the margin must outlast a loaded box)
        try:
            ts = [threading.Thread(target=go, args=(lambda: tick('cc', P1), 0)),
                  threading.Thread(target=go, args=(lambda: app.save_logo('cc', {'corner': 'bl', 'size': 20, 'data': b64(logo)}), 0.05))]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
        finally:
            app.gfx_build, app.GFX_SAVE, SLOW[0] = real_build, real_lock, 0.4
        return errs, rec('cc')
    errs, r_ = race_logo(real_lock)
    assert not errs and r_['layers'][0]['on'] is True and r_['of'][0] == [sha(logo), 'bl', 20] and r_['of'][1] == [[P1, r_['layers'][0]['sha256']]], (errs, r_)
    errs, r_ = race_logo(NoLock())
    assert errs or r_['layers'][0]['on'] is False, 'the check can fail: without the lock the tick or the logo is lost'
    app.save_logo('cc', {'remove': True})
    tick('cc', P1)
    tick('cc', P2)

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
    # the flag off (test_logo.py runs that way for real): the two pictures are not served at all - as before the feature existed
    keep_flag, app.LOGO_GFX = app.LOGO_GFX, False
    try:
        for odd in ('gfx.png', f'g-{W}.png'):
            code, ctype, raw = ask('GET', f'/logo/web/{odd}')
            assert code == 404 and raw == b'not found', (odd, code, ctype, raw[:60])
    finally:
        app.LOGO_GFX = keep_flag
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
    # /live lays the logo file itself over its player, and ticks a destination by itself
    assert ask('GET', '/logo/web/logo.png')[0] == 404
    code, got = post('/api/restream/web/logo', {**pin, 'corner': 'tl', 'size': 12, 'data': b64(good)})
    assert code == 200 and ask('GET', '/logo/web/logo.png?v=' + got['sig'])[::2] == (200, good) and ask('GET', '/logo/web/logo.png', auth=None)[0] == 401, got
    did = app.save_restream_dest('web', {'name': 'ช่อง', 'server': 'rtmp://127.0.0.1/live', 'key': 'k-web'})['id']
    tick_url = f'/api/restream/web/dest/{did}/logo'
    assert post(tick_url, {'on': True})[0] == 403 and view('web', did)['logo'] is False, 'no PIN, no tick'
    code, got = post(tick_url, {**pin, 'on': True})
    assert code == 200 and got['logo'] is True and view('web', did)['logo'] is True, (code, got)
    srv.shutdown()

    # ---- the raw twin (the file the encoder reads) is part of the picture: lost, cut short or changed is said, never read ----
    T = app.save_gfx('tw', {'data': b64(png(extra=b'twin')), 'name': 'twin', 'on': True})['layers'][0]['id']
    WORD = 'ฉบับที่ตัวใส่โลโก้อ่าน'
    assert admit('tw') == '' and stage_view('tw')['logo']['error'] is None and rec('tw')['raw'] == sha(twin('tw'))
    good_twin = twin('tw').read_bytes()
    # changed on disk at the same size: the page's quick look hashes nothing and passes; a start reads it all and does not
    twin('tw').write_bytes(bytes(5184000))
    assert app.gfx_conf('tw', quick=True)['raw'] == str(twin('tw')) and WORD in refused(lambda: app.logo_conf('tw'), ClipError) and WORD in admit('tw')
    # cut short, or gone: the page says so too
    for spoil in (lambda: twin('tw').write_bytes(good_twin[:1000]), lambda: twin('tw').unlink()):
        spoil()
        assert WORD in (stage_view('tw')['logo']['error'] or '') and WORD in admit('tw'), stage_view('tw')['logo']
    # a record from before the twin existed (no file, no "raw" in it): the start-up pass draws it, once
    old = rec('tw')
    del old['raw']
    (app.GFX / 'tw.json').write_text(json.dumps(old))
    # ... and a file of the right size beside a record that names none (a save on an older build leaves the old twin
    # there) is not a twin: the page says so as a start does, it does not pass on its size
    twin('tw').write_bytes(good_twin)
    assert WORD in (stage_view('tw')['logo']['error'] or '') and WORD in admit('tw') and WORD in refused(lambda: app.gfx_conf('tw', quick=True), ClipError)
    twin('tw').unlink()
    n = len(renders())
    assert app.gfx_sync('tw') is True and [x['kind'] for x in renders()[n:]] == ['compose', 'raw'] and twin('tw').read_bytes() == good_twin
    assert rec('tw')['raw'] == sha(good_twin) and admit('tw') == '' and stage_view('tw')['logo']['error'] is None and app.gfx_sync('tw') is False
    # the twin cannot be made, or comes out short (the encoder stalls on a short one): the save is refused whole -
    # picture, twin and record as they were, nothing temporary left
    before = disk()
    for flag, word in (('rawfail', 'แปลงภาพกราฟิกให้ตัวใส่โลโก้'), ('rawshort', 'ผิดขนาด (1000 ไบต์)')):
        (tmp / flag).touch()
        try:
            assert word in refused(lambda: tick('tw', T, False), BadRequest), flag
        finally:
            (tmp / flag).unlink()
        assert disk() == before and not list(app.GFX.glob('.*')), f'{flag}: something changed or was left behind'
    assert tick('tw', T, False)['layers'][0]['on'] is False and rec('tw')['raw'] == sha(twin('tw')) != sha(good_twin)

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
