# Step 0 of the graphics layer (16 Dec 2026): can the picture drawn over the stage be swapped while the encoder runs,
# without restarting it? The overlay input read as a looping image ("-f image2 -loop 1": the file is opened again for
# every frame), the file replaced atomically. Measured on the image's own ffmpeg, before any code relies on it:
#   G1  a replaced file reaches the output, and how late (stream time after the replace), per -framerate
#   G2  the output is the single-frame overlay's, frame for frame (same pts, same pictures) when nothing is replaced
#   G3  CPU: corner logo (today) / full-frame single / full-frame looping
#   G4  the file gone, cut short, garbage, another size, no alpha - what ffmpeg does and says, and whether a good file heals it
#   G5  layers composed into ONE transparent 1920x1080 PNG first == the same layers overlaid one by one
#   G8  memory while the file is replaced every second
# Run in the image you will ship (prints facts, asserts nothing but its own setup):
#   docker run --rm --network none -v "$(mktemp -d)":/w -v "$PWD/app":/app:ro -v "$PWD/docs/gfx":/s:ro \
#     --entrypoint python <image> /s/loop_overlay.py [g1 g2 g3 g4 g5 g8]     (G1="n5 n10": only those rows of G1)
#
# MEASURED 16 Dec 2026, ffmpeg 9.1 (the pinned image, arm64 on a Mac - the CPU figures are NOT the VM's):
#   G1  yes. The change lands 15 reads of the file after the swap (ffmpeg reads that far ahead): 7.5 s at -framerate 2,
#       2.8 s at 5, 1.7 s at 8, 1.4 s at 10, 0.7 s at 25. -thread_queue_size is an output option in 9.1: no way to shorten it.
#       The same through the scale-to-the-stage filter (REF). The encoder's exit code and length are the stage's.
#   G2  the 90 first filtered frames are byte-identical to the single-frame overlay's; packet pts, durations and flags of
#       the whole encode are identical (the encoded pictures differ exactly as two runs of the SAME command do: x264 here
#       is not repeatable, PSNR 24.67 either way). WITHOUT shortest=1 the encoder does not end with the stage: it sends
#       the last picture at the overlay's rate for ever. And a ONE-frame input WITH shortest=1 gives no picture at all -
#       so shortest=1 goes with the looping input and with nothing else (the slate, the previews).
#   G3  cores at real time, 1080p30 ultrafast: no overlay 0.25 / corner logo 0.26 / full-frame looping at 1: 0.38, 2: 0.39,
#       5: 0.46, 25: 0.89. So the full frame costs ~0.12 more than the corner, and each read per second ~0.02.
#   G4  the file DELETED: "[in#1/image2 @ ..] Could not open file" + "Error during demuxing", and that input is dead for
#       good - with shortest=1 the VIDEO ends 15 reads later, and the process goes on to the stage's end with the sound
#       (rc 0; checked again with the app's own command, 16 Dec: the playlist freezes, the encoder does not end). Without
#       it the old picture stays on air and a good file put back is never read. EMPTY (0 bytes): the same, and not a
#       word on stderr - the one failure nothing in the program can see, which is why the picture is only ever swapped
#       in whole by one rename (what ends the encoder is the stderr rule, logo_dec_line, not shortest=1). CUT SHORT or
#       GARBAGE: "[png @ ..] chunk too big" / "Invalid PNG signature" on every read, the last good picture stays, a good
#       file put back is NOT picked up (re-measured 16 Dec: still the old picture at the end, at -framerate 2 and 5), exit code 69. ANOTHER SIZE or NO ALPHA: drawn (scaled / opaque over
#       everything), with 0.4 s of no overlay at each change and the output running on past the stage's end.
#       So: the file is only ever replaced whole by one rename, always 1920x1080 RGBA, and either complaint cuts the encoder.
#   G5  alpha survives format=rgb (empty 0,0,0,0; a 50 % band 127); drawn over a picture the composed PNG equals the
#       layers overlaid one by one but for 0.2 % of the values (max 36, at edges, where chroma is subsampled).
#   G8  36 swaps in 40 s: 30 seen (a swap between two reads is skipped), no word on stderr, RSS 438 -> 452 MB (the ~15
#       pictures read ahead are in it).
import json, os, resource, shutil, subprocess, sys, threading, time
os.environ.update(DATA_DIR='/w/data', LOGO_TMP='/w/feed', MEDIAMTX_API_PASS='x')
sys.path.insert(0, '/app')
import app  # noqa: E402
W = '/w'
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning', '-y']
ENC = ['-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-b:v', '4500k', '-maxrate', '4500k', '-bufsize', '9000k',
       '-g', '60', '-c:a', 'copy', '-f', 'mpegts']
# shortest=1 is not decoration: a looping overlay input never ends, and without it the encoder outlives the stage's
# read - the last picture frozen, at the overlay's frame rate, for ever (G2's "endless" row).
PLAIN = '[0:v:0][1:v]overlay=shortest=1[v]'
REF = '[0:v:0]split[base][ref];[1:v][ref]scale=w=rw:h=rh:force_original_aspect_ratio=decrease[lg];[base][lg]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1[v]'
ENDLESS = REF.replace(':shortest=1', '')
WANT = set(sys.argv[1:]) or {'g1', 'g2', 'g3', 'g4', 'g5', 'g8'}


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, errors='replace', **kw)


def png(name, vf, size='1920x1080', fmt='rgba'):
    r = sh(FF + ['-f', 'lavfi', '-i', f'color=c=black@0.0:s={size},format=rgba' + (',' + vf if vf else ''), '-frames:v', '1',
                 '-update', '1', '-pix_fmt', fmt, f'{W}/{name}.png'])
    assert r.returncode == 0 and os.path.getsize(f'{W}/{name}.png'), r.stderr
    return f'{W}/{name}.png'


def put(src, dst=f'{W}/cur.png'):
    shutil.copyfile(src, dst + '.tmp')
    os.replace(dst + '.tmp', dst)


def loop(n):
    return ['-f', 'image2', '-pattern_type', 'none', '-loop', '1', '-framerate', str(n)]


def look(out):
    """[(pts, 'red'|'blue'|'full'|'none')] of every output frame: the bar at the bottom, the box top right, or a picture
    covered whole (an opaque overlay)."""
    pts = [float(x['pts_time']) for x in json.loads(sh(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
           'frame=pts_time', '-of', 'json', out]).stdout or '{}').get('frames') or []]
    raw = subprocess.run(FF + ['-i', out, '-filter_complex',
                               '[0:v:0]split=3[a][b][c];[a]crop=64:64:928:918,scale=1:1[a1];[b]crop=64:64:1700:60,scale=1:1[b1];'
                               '[c]crop=64:64:300:500,scale=1:1[c1];[a1][b1][c1]hstack=inputs=3,format=rgb24',
                               '-fps_mode', 'passthrough', '-f', 'rawvideo', '-'], capture_output=True).stdout
    res = []
    for i in range(min(len(pts), len(raw) // 9)):
        r1, g1, b1, r2, g2, b2, r3, g3, b3 = raw[i * 9:i * 9 + 9]
        red, blue, mid_black = r1 > 150 and g1 < 90 and b1 < 90, b2 > 150 and r2 < 90 and g2 < 90, r3 + g3 + b3 < 40
        res.append((pts[i], 'full' if mid_black and not red and not blue else 'red' if red else 'blue' if blue else 'none'))
    return res


def spans(fr):
    out = []
    for t, s in fr:
        if not out or out[-1][0] != s:
            out.append([s, t, t])
        out[-1][2] = t
    return ' '.join(f'{s}[{a:.2f}-{b:.2f}]' for s, a, b in out)


def live(tag, pre, fc, plan, secs, first):
    """One encoder reading main.ts at real time, cur.png as its overlay input; plan: [(wall s after start, action)].
    -> (rc, seconds it ran, stderr lines, frames looked at)"""
    put(first)
    out = f'{W}/out-{tag}.ts'
    t0 = time.time()
    p = subprocess.Popen(FF + ['-re', '-t', str(secs), '-i', f'{W}/main.ts', *pre, '-i', f'{W}/cur.png', '-filter_complex', fc,
                               '-map', '[v]', '-map', '0:a:0', *ENC, out], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, text=True, errors='replace')
    err = []
    threading.Thread(target=lambda: err.extend(x.rstrip() for x in p.stderr), daemon=True).start()
    for at, act in plan:
        while time.time() - t0 < at and p.poll() is None:
            time.sleep(0.02)
        act()
    try:
        rc = p.wait(timeout=secs + 25)
    except subprocess.TimeoutExpired:
        p.kill()
        rc = 'HUNG (killed)'
    return rc, time.time() - t0, err, look(out)


def first_at(fr, state, after):
    return next((t for t, s in fr if s == state and t >= after), None)


# ---- the material ----
if not os.path.exists(f'{W}/main.ts'):
    r = sh(FF + ['-f', 'lavfi', '-i', 'testsrc2=s=1920x1080:r=30', '-f', 'lavfi', '-i', 'sine=f=440:r=48000', '-t', '45',
                 '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', '-b:v', '8M', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ac', '2',
                 '-f', 'mpegts', f'{W}/main.ts'])
    assert r.returncode == 0, r.stderr
NONE = png('none', '')
RED = png('red', 'drawbox=x=0:y=900:w=1920:h=100:color=red@1.0:t=fill:replace=1')
BLUE = png('blue', 'drawbox=x=1600:y=40:w=280:h=120:color=blue@1.0:t=fill:replace=1')
SEMI = png('semi', 'drawbox=x=0:y=400:w=1920:h=200:color=green@0.5:t=fill:replace=1')
SMALL = png('small', 'drawbox=x=0:y=600:w=1280:h=66:color=red@1.0:t=fill:replace=1', size='1280x720')
OPAQUE = png('opaque', '', fmt='rgb24')        # no alpha: black over everything
print('ffmpeg:', sh(['ffmpeg', '-version']).stdout.splitlines()[0], '|', os.uname().machine, flush=True)

if 'g1' in WANT:
    print('\n== G1: a replaced file reaches the output; how late (stream s after the replace; start-up not subtracted, ~0.2 s)')
    only = os.environ.get('G1', '').split()
    for tag, pre, fc in ([(f'n{n}', loop(n), PLAIN) for n in (2, 5, 8, 10, 25)] + [('n5-ref', loop(5), REF),
                         ('n5-tq1', ['-thread_queue_size', '1'] + loop(5), REF), ('single', [], PLAIN.replace('=shortest=1', ''))]):
        if only and tag not in only:
            continue
        rc, ran, err, fr = live(tag, pre, fc, [(8, lambda: put(RED)), (16, lambda: put(BLUE)), (24, lambda: put(NONE))], 32, NONE)
        a, b = first_at(fr, 'red', 0), first_at(fr, 'blue', 0)
        c = first_at(fr, 'none', b) if b is not None else None
        lat = [None if x is None else round(x - t, 2) for x, t in ((a, 8), (b, 16), (c, 24))]
        print(f'{tag:8} rc={rc} ran={ran:.1f}s frames={len(fr)} late={lat} | {spans(fr)} | stderr: {err[:3]}', flush=True)

if 'g2' in WANT:
    print('\n== G2: nothing replaced: looping overlay vs the single frame (no -re)')
    res = {}
    for tag, pre, fc in (('single', [], ENDLESS), ('loop2', loop(2), REF), ('loop5', loop(5), REF), ('endless', loop(2), ENDLESS)):
        put(RED)
        out = f'{W}/g2-{tag}.ts'
        r = sh(FF + ['-i', f'{W}/main.ts', *pre, '-i', f'{W}/cur.png', '-filter_complex', fc, '-map', '[v]', '-map', '0:a:0',
                     *ENC[:-2], '-t', '55', '-f', 'mpegts', out])      # (-t: 45 s of content; a run that reaches 55 never ends by itself)
        v = json.loads(sh(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type,pts_time', '-of', 'json', out]).stdout)['packets']
        md5 = [x.rsplit(',', 1)[-1].strip() for x in sh(FF + ['-i', out, '-map', '0:v:0', '-f', 'framemd5', '-']).stdout.splitlines()
               if x and not x.startswith('#')]
        res[tag] = ([p['pts_time'] for p in v if p['codec_type'] == 'video'], sum(p['codec_type'] == 'audio' for p in v), md5)
        print(f'{tag:7} rc={r.returncode} video={len(res[tag][0])} first={res[tag][0][:1]} last={res[tag][0][-1:]} audio={res[tag][1]} '
              f'decoded={len(md5)} stderr: {r.stderr.strip().splitlines()[:2]}', flush=True)
    for tag in ('loop2', 'loop5'):
        a, b = res['single'][2], res[tag][2]
        off = [i for i in range(min(len(a), len(b))) if a[i] != b[i]]
        psnr = sh(FF[:-1] + ['-i', f'{W}/g2-single.ts', '-i', f'{W}/g2-{tag}.ts', '-lavfi', '[0:v][1:v]psnr', '-f', 'null', '-']).stderr
        print(f'{tag} == single: pts {res[tag][0] == res["single"][0]}, audio {res[tag][1] == res["single"][1]}, frames that differ '
              f'{len(off)}/{len(a)} (first {off[:1]}, last {off[-1:]}) | {[x for x in psnr.splitlines() if "PSNR" in x][-1:]}', flush=True)
    a, b = sh(FF + ['-i', f'{W}/main.ts', '-i', RED, '-filter_complex', ENDLESS, '-map', '[v]', '-frames:v', '90', '-f', 'framemd5', '-']).stdout, \
        sh(FF + ['-i', f'{W}/main.ts', *loop(2), '-i', RED, '-filter_complex', REF, '-map', '[v]', '-frames:v', '90', '-f', 'framemd5', '-']).stdout
    a, b = ([x.rsplit(',', 1)[-1] for x in t.splitlines() if x and not x.startswith('#')] for t in (a, b))
    print(f'before the encoder (90 filtered frames, raw): single vs loop2 differ in {sum(x != y for x, y in zip(a, b))}/{len(a)} ({len(b)})', flush=True)

if 'g3' in WANT:
    print('\n== G3: CPU seconds per second of 1080p30 (no -re, 45 s of content; this machine, not the VM)')
    logo = '/app/logo-thestandard.png'
    corner = app.logo_filter({'corner': 'tl', 'size': 12})
    for tag, pre, src, fc in (('no overlay', None, None, None), ('corner logo single (today)', [], logo, corner),
                              ('full single', [], RED, ENDLESS), ('full loop 1', loop(1), RED, REF), ('full loop 2', loop(2), RED, REF),
                              ('full loop 5', loop(5), RED, REF), ('full loop 25', loop(25), RED, REF),
                              ('full loop 2, empty picture', loop(2), NONE, REF)):
        before, t = resource.getrusage(resource.RUSAGE_CHILDREN), time.time()
        if fc:
            r = sh(FF + ['-i', f'{W}/main.ts', *pre, '-i', src, '-filter_complex', fc, '-map', '[v]', '-map', '0:a:0', *ENC[:-2],
                         '-t', '55', '-f', 'mpegts', f'{W}/g3.ts'])
        else:
            r = sh(FF + ['-i', f'{W}/main.ts', '-map', '0:v:0', '-map', '0:a:0', *ENC, f'{W}/g3.ts'])
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
        print(f'{tag:30} rc={r.returncode} cpu={cpu:6.1f}s = {cpu / 45:.2f} cores at real time, wall {time.time() - t:.1f}s', flush=True)

if 'g4' in WANT:
    print('\n== G4: the file goes bad at 6 s, a good one (blue) is back at 14 s; 22 s of -re, -framerate 2')

    def cut_short():
        raw = open(RED, 'rb').read()
        open(f'{W}/cur.png.tmp', 'wb').write(raw[:len(raw) // 2])
        os.replace(f'{W}/cur.png.tmp', f'{W}/cur.png')

    def garbage():
        open(f'{W}/cur.png.tmp', 'wb').write(os.urandom(5000))
        os.replace(f'{W}/cur.png.tmp', f'{W}/cur.png')

    def empty():
        open(f'{W}/cur.png.tmp', 'wb').close()
        os.replace(f'{W}/cur.png.tmp', f'{W}/cur.png')
    for tag, bad in (('deleted', lambda: os.unlink(f'{W}/cur.png')), ('cut short', cut_short), ('garbage', garbage), ('empty', empty),
                     ('1280x720', lambda: put(SMALL)), ('no alpha', lambda: put(OPAQUE))):
        for fc_tag, fc in (('shortest', REF),) + ((('endless', ENDLESS),) if tag in ('deleted', 'cut short') else ()):
            rc, ran, err, fr = live('g4', loop(2), fc, [(6, bad), (14, lambda: put(BLUE))], 22, RED)
            uniq = list(dict.fromkeys(e[:150] for e in err))
            print(f'{tag:10} {fc_tag:8} rc={rc} ran={ran:.1f}s frames={len(fr)} | {spans(fr)}\n           stderr ({len(err)} lines): {uniq[:5]}', flush=True)

if 'g5' in WANT:
    print('\n== G5: layers composed into one PNG first vs overlaid one by one (a frame of main.ts at 5 s)')
    logo = '/app/logo-thestandard.png'
    m = 'W*2/100'
    fit = 'scale=1920:1080:force_original_aspect_ratio=decrease'
    for fmt in ('rgb', 'auto', 'yuv420'):
        r = sh(FF + ['-f', 'lavfi', '-i', 'color=c=black@0.0:s=1920x1080,format=rgba', '-i', SEMI, '-i', RED, '-i', SMALL, '-i', logo,
                     '-filter_complex',
                     f'[1:v]{fit}[l1];[0:v][l1]overlay=x=(W-w)/2:y=(H-h)/2:format={fmt}[a];'
                     f'[2:v]{fit}[l2];[a][l2]overlay=x=(W-w)/2:y=(H-h)/2:format={fmt}[b];'
                     f'[3:v]{fit}[l3];[b][l3]overlay=x=(W-w)/2:y=(H-h)/2:format={fmt}[c];'
                     f'[4:v]scale=w=1920*12/100:h=-1[lg];[c][lg]overlay=x={m}:y={m}:format={fmt}[v]',
                     '-map', '[v]', '-frames:v', '1', '-update', '1', '-pix_fmt', 'rgba', f'{W}/composed-{fmt}.png'])
        px = subprocess.run(FF + ['-i', f'{W}/composed-{fmt}.png', '-vf', 'format=rgba', '-f', 'rawvideo', '-'], capture_output=True).stdout
        at = lambda x, y: tuple(px[(y * 1920 + x) * 4:(y * 1920 + x) * 4 + 4])     # noqa: E731
        print(f'compose format={fmt}: rc={r.returncode} {os.path.getsize(f"{W}/composed-{fmt}.png")} bytes; empty {at(960, 200)} semi {at(960, 500)} '
              f'red bar {at(960, 950)} small-on-semi? {at(960, 1040)} stderr {r.stderr.strip().splitlines()[:2]}', flush=True)
        one = subprocess.run(FF + ['-ss', '5', '-i', f'{W}/main.ts', '-i', f'{W}/composed-{fmt}.png', '-filter_complex',
                                   '[0:v:0][1:v]overlay,format=rgb24', '-frames:v', '1', '-f', 'rawvideo', '-'], capture_output=True).stdout
        many = subprocess.run(FF + ['-ss', '5', '-i', f'{W}/main.ts', '-i', SEMI, '-i', RED, '-i', SMALL, '-i', logo, '-filter_complex',
                                    f'[1:v]{fit}[l1];[0:v:0][l1]overlay=x=(W-w)/2:y=(H-h)/2[a];[2:v]{fit}[l2];[a][l2]overlay=x=(W-w)/2:y=(H-h)/2[b];'
                                    f'[3:v]{fit}[l3];[b][l3]overlay=x=(W-w)/2:y=(H-h)/2[c];[4:v]scale=w=1920*12/100:h=-1[lg];'
                                    f'[c][lg]overlay=x={m}:y={m},format=rgb24', '-frames:v', '1', '-f', 'rawvideo', '-'], capture_output=True).stdout
        diff = [abs(a - b) for a, b in zip(one, many)]
        print(f'   on the picture: {len(one)} vs {len(many)} bytes, max diff {max(diff) if diff else None}, mean {sum(diff) / max(1, len(diff)):.3f}, '
              f'pixels off by >8: {sum(d > 8 for d in diff) // 1}', flush=True)

if 'g8' in WANT:
    print('\n== G8: memory, the file replaced every second for 40 s (-framerate 2)')
    rss, stop = [], threading.Event()

    def watch():
        while not stop.is_set():
            for line in sh(['sh', '-c', 'for p in $(pgrep -x ffmpeg); do grep VmRSS /proc/$p/status; done']).stdout.splitlines():
                rss.append(int(line.split()[1]) // 1024)
            time.sleep(2)
    th = threading.Thread(target=watch, daemon=True)
    th.start()
    plan = [(2 + i, (lambda i=i: put(RED if i % 2 else BLUE))) for i in range(36)]
    rc, ran, err, fr = live('g8', loop(2), REF, plan, 40, NONE)
    stop.set()
    flips = sum(1 for i in range(1, len(fr)) if fr[i][1] != fr[i - 1][1])
    print(f'rc={rc} ran={ran:.1f}s frames={len(fr)} changes seen={flips} (36 made) RSS MB: {rss} stderr: {err[:3]}')
