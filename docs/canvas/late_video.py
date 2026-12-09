# The first seconds after live returns (plan 2b, continued 9 Dec evening), offline: an instance's read of MediaMTX gets the
# sound L s before the picture (MediaMTX starts the picture at the sender's next keyframe). The image's own canvas_cmd -
# its input swapped for a file shaped like such a read - and canvas_retime. Fails (exit 1) unless, for every L:
#   - no picture is made up before the first real one (fps start_time / ffmpeg's CFR sync froze the first frame over L)
#   - the first segment carries picture (the HLS muxer does not cut an audio-only piece ahead of it)
#   - every inner segment's sound and picture start and end together, < 1 ms (-force_key_frames counts t from the first
#     frame: canvas_head's select keeps that frame on the AAC grid)
#   - every published piece starts and ends together within half an AAC frame, and every flash has its beep within one
#     output frame (and every beep its flash: no sound aired over a frozen picture)
# Run before any ffmpeg upgrade and after changing canvas_head / canvas_cmd / canvas_retime, in the image you will ship:
#   docker run --rm --network none -v "$(mktemp -d)":/w -v "$PWD/docs/canvas":/s:ro --entrypoint python <image> /s/late_video.py
import json, os, struct, subprocess, sys
os.environ.update(DATA_DIR='/w/data', LOGO_TMP='/w/feed', LOGO_CANVAS='1', MEDIAMTX_API_PASS='x', LOGO_PRESET='ultrafast', LOGO_KBPS='4500')
sys.path.insert(0, '/app')
import app  # noqa: E402
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
S, HALF, BAD = 10.3, 512 / 48000, []


def packets(f):
    pk = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type,pts_time', '-of', 'json', f],
                                   capture_output=True, text=True).stdout).get('packets') or []
    return ([float(p['pts_time']) for p in pk if p['codec_type'] == 'video'], [float(p['pts_time']) for p in pk if p['codec_type'] == 'audio'])


def events(f, F):
    """flash onsets (picture) and beep onsets (sound), exact frame/sample times (av_sync.py's method)"""
    vt = [float(x['pts_time']) for x in json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
          'frame=pts_time', '-of', 'json', f], capture_output=True, text=True).stdout)['frames']]
    raw = subprocess.run(FF + ['-i', f, '-map', '0:v:0', '-vf', 'crop=960:540:480:270,scale=8:8,format=gray', '-fps_mode', 'passthrough',
                               '-f', 'rawvideo', '-'], capture_output=True).stdout
    lum = [sum(raw[i:i + 64]) / 64 for i in range(0, len(raw), 64)]
    flashes = [vt[i] for i in range(1, len(lum)) if lum[i] > 120 >= lum[i - 1]]
    t_of = []
    for x in json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'frame=pts_time,nb_samples',
                                        '-of', 'json', f], capture_output=True, text=True).stdout)['frames']:
        t_of += [float(x['pts_time']) + k / 48000 for k in range(int(x['nb_samples']))]
    pcm = subprocess.run(FF + ['-i', f, '-map', '0:a:0', '-ac', '1', '-f', 's16le', '-'], capture_output=True).stdout
    smp = struct.unpack('<%dh' % (len(pcm) // 2), pcm)
    env = [max(abs(v) for v in smp[i:i + 48]) for i in range(0, min(len(t_of), len(smp)) - 48, 48)]
    beeps = [t_of[i * 48] for i in range(1, len(env)) if env[i] > 8000 >= env[i - 1]]
    return flashes, beeps, vt[-1] + 1 / F


def check(ok, what):
    print(('   ok   ' if ok else '   FAIL ') + what, flush=True)
    if not ok:
        BAD.append(what)


def run(F, ar, L):
    # the sender: a flash + 1 kHz beep at every whole second, 30 fps, a keyframe every 5 s (a YouTube live) at x.3 s - so
    # that no flash or beep falls on the read's first picture or inside the first select wait (<= 0.5 s)
    src = f'/w/src_{ar}.ts'
    if not os.path.exists(src):
        subprocess.run(FF + ['-f', 'lavfi', '-i', r'color=c=black:s=1280x720:r=30,geq=lum=if(lt(mod(T\,1)\,0.08)\,235\,16):cb=128:cr=128',
                             '-f', 'lavfi', '-i', rf'aevalsrc=if(lt(mod(t\,1)\,0.08)\,0.8*sin(2*PI*1000*t)\,0):s={ar}', '-t', '26',
                             '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '900', '-keyint_min', '900', '-sc_threshold', '0',
                             '-force_key_frames', '0.3,5.3,10.3,15.3,20.3', '-c:a', 'aac',
                             '-f', 'mpegts', src], check=True)
    off = packets(src)[0][0]
    rd, out = f'/w/read_{F}_{L}.ts', app.Path(f'/w/enc_{F}_{L}')
    subprocess.run(FF + ['-copyts', '-i', src, '-map', '0', '-c', 'copy', '-muxdelay', '0', '-muxpreload', '0',
                         '-bsf:v', rf'noise=drop=lt(pts*tb\,{off + S - 0.001})+gt(pts*tb\,{off + S + 10})',
                         '-bsf:a', rf'noise=drop=lt(pts*tb\,{off + S - L - 0.001})+gt(pts*tb\,{off + S + 10})', '-f', 'mpegts', rd], check=True)
    first = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=flags', '-read_intervals', '%+#1',
                            '-of', 'csv=p=0', rd], capture_output=True, text=True).stdout.strip()
    out.mkdir(parents=True, exist_ok=True)
    app.restream_input = lambda stage, via='srt': ['-i', rd]
    r = subprocess.run(app.canvas_cmd('main', {'path': '/app/logo-thestandard.png', 'corner': 'tr', 'size': 12}, out, 'srt', F),
                       capture_output=True, text=True)
    segs = sorted(x for x in os.listdir(out) if x.endswith('.ts'))
    print(f'== {F} fps, {ar} Hz source, sound {L} s before the picture: instance rc {r.returncode}, {len(segs)} segments', flush=True)
    check(first.startswith('K'), f'the read\'s first picture is a keyframe, as MediaMTX gives it ({first})')
    check(r.returncode == 0 and len(segs) >= 4, f'the instance ran ({" / ".join(r.stderr.strip().splitlines()[-2:])[:200]})')
    if len(segs) < 4:
        return
    step = next(n for n in range(1, 3 * F) if n * 48000 % (F * 1024) == 0)
    v, a = packets(f'{out}/{segs[0]}')
    check(bool(v), 'the first segment has picture')
    if v and a:
        start = a[0] + 1024 / 48000           # the read's first sound (after the encoder's priming packet)
        check(L - 1 / F - 1e-3 <= v[0] - start <= L + step / F + 1e-3,
              f'the picture starts {v[0] - start:.3f} s after the sound: where it really is (L), not made up before it')
    T, cat = 10.0, f'/w/cat_{F}_{L}.ts'
    with open(cat, 'wb') as o:
        for i, s in enumerate(segs):
            v, a = packets(f'{out}/{s}')
            if 0 < i < len(segs) - 1:
                check(abs(a[0] - v[0]) < 1e-3 and abs(a[-1] + 1024 / 48000 - v[-1] - 1 / F) < 1e-3,
                      f'{s}: sound and picture start ({(a[0] - v[0]) * 1000:+.1f} ms) and end together')
            pub = app.Path(f'/w/pub_{F}_{L}_{i:03d}.ts')
            try:
                T += app.canvas_retime({'fps': F, 'stage': 'main'}, app.Path(f'{out}/{s}'), 'live', i == len(segs) - 1, T, pub) / F
            except app.ClipError as e:
                check(False, f'{s}: re-timed ({e})')
                continue
            v, a = packets(str(pub))
            check(abs(a[0] - v[0]) <= HALF + 1e-4 and abs(a[-1] + 1024 / 48000 - v[-1] - 1 / F) <= HALF + 1e-4,
                  f'published {s}: starts {(a[0] - v[0]) * 1000:+.1f} ms, ends {(a[-1] + 1024 / 48000 - v[-1] - 1 / F) * 1000:+.1f} ms')
            o.write(pub.read_bytes())
    flashes, beeps, end = events(cat, F)
    tol = 1 / F + 0.003
    flashes, beeps = [x for x in flashes if x < end - 0.2], [x for x in beeps if x < end - 0.2]
    lone_f = [round(x - 10, 3) for x in flashes if not any(abs(b - x) <= tol for b in beeps)]
    lone_b = [round(x - 10, 3) for x in beeps if not any(abs(f - x) <= tol for f in flashes)]
    offs = sorted({round((min(beeps, key=lambda b: abs(b - x)) - x) * 1000) for x in flashes}) if beeps else []
    check(len(flashes) >= 8 and not lone_f and not lone_b,
          f'{len(flashes)} flashes, {len(beeps)} beeps on air, beep minus flash {offs} ms; flash without beep at {lone_f}, beep without flash at {lone_b}')


for F, ar, L in [(30, 48000, 0.3), (30, 48000, 1.0), (30, 48000, 2.6), (30, 48000, 4.9), (25, 44100, 0.6), (25, 44100, 3.6)]:
    run(F, ar, L)
print(f'late_video: {"FAILED " + str(len(BAD)) if BAD else "all passed"}', flush=True)
sys.exit(1 if BAD else 0)
