# The real thing, offline: app.run_canvas + a real copy push on the image's own ffmpeg, through live A (1080p50 bt709
# 48 kHz) -> the stage drops (hold, slate) -> live B (720p30 untagged 44.1 kHz) -> B ends by itself while the stage
# flows (a new instance at once) -> the stage drops -> live A again. The push writes FLV to a file instead of RTMP.
# Run it before any ffmpeg upgrade (and after changing a canvas command), in the image you are about to ship:
#   docker build -t lccanvas-web:test .
#   docker run --rm --network none -e F=25 -v "$(mktemp -d)":/w -v "$PWD/docs/canvas":/s:ro --entrypoint python lccanvas-web:test /s/canvas_real.py
# Expect (9 Dec 2026, ffmpeg 9.1, arm64 Mac, F=25 and F=30): push joins 0, retries 0; "discontinuity/corrupt" lines 0;
# video irregular 0, backward 0; audio backward 0, off by +3 / -4..-15 ms only at the joins after an instance that ended
# at EOF; then (same mounts) python /s/av_sync.py /w/out.flv (its F is 25): A/V constant (-17..-20 ms), +21/22 ms after a cut.
import json, logging, os, subprocess, sys, threading, time
F = int(os.environ.get('F', '25'))
os.environ.update(DATA_DIR='/w/data', LOGO_TMP='/w/feed', LOGO_CANVAS='1', LOGO_FPS=str(F), MEDIAMTX_API_PASS='x')
os.chdir('/w')
sys.path.insert(0, '/app')
import app  # noqa: E402
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']


def src(name, size, rate, ar, tagged, secs):
    tag = ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709'] if tagged else []
    subprocess.run(FF + ['-f', 'lavfi', '-i', rf'color=c=black:s={size}:r={rate},geq=lum=if(lt(mod(T\,1)\,0.08)\,235\,16):cb=128:cr=128',
                         '-f', 'lavfi', '-i', rf'aevalsrc=if(lt(mod(t\,1)\,0.08)\,0.8*sin(2*PI*1000*t)\,0):s={ar}', '-t', str(secs),
                         '-c:v', 'libx264', '-preset', 'ultrafast', '-g', str(rate), *tag, '-c:a', 'aac', '-f', 'mpegts', name], check=True)


src('A.ts', '1920x1080', 50, 48000, True, 14)
src('B.ts', '1280x720', 30, 44100, False, 10)
CUR, READY = ['A.ts'], {'main'}
app.restream_input = lambda stage, via='srt': ['-re', '-i', '/w/' + CUR[0]]      # the "stage", read in real time
app.mediamtx_paths = lambda: {n: {'ready': True, 'bytesReceived': int(time.time() * 1000), 'tracks': ['H264', 'MPEG-4 Audio']} for n in READY}
app.rtmp_out_args = lambda dest: ['-f', 'flv', '-y', '/w/out.flv']
app.host_addrs = lambda host: {'142.250.66.108'}
app.RESTREAM_PIN = 'real-test-pin-123'
for d in (app.DVR, app.RESTREAM, app.YOUTUBE):
    d.mkdir(parents=True, exist_ok=True)
lines = []
h = logging.StreamHandler(type('Grab', (), {'write': lambda self, s: lines.append(s), 'flush': lambda self: None})())
h.setLevel(logging.INFO)
app.log.addHandler(h)
app.log.setLevel(logging.INFO)
threading.Thread(target=app.restream_watch_loop, daemon=True).start()
app.save_logo('main', {'corner': 'tr', 'size': 12, 'builtin': True})
did = app.save_restream_dest('main', {'name': 'File', 'server': 'rtmps://a.rtmps.youtube.com:443/live2', 'key': 'k-real-test-0001', 'logo': True})['id']
t0 = time.time()
app.start_restream('main', [did])


def shown():
    return (app.LOGO_RUN.get('main') or {}).get('shown')


def wait_for(pred, what, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            print(f'{time.time() - t0:5.1f}s {what}', flush=True)
            return
        time.sleep(0.1)
    raise SystemExit(f'TIMEOUT: {what} | shown {shown()} | warnings {app.WARNINGS}')


wait_for(lambda: (app.RESTREAM_RUN.get(('main', did)) or {}).get('status') == 'streaming', 'push streaming', 40)
wait_for(lambda: shown() not in (None, 'live'), 'A ended (EOF): a new instance reads A again, a hold covers the gap', 30)
wait_for(lambda: shown() == 'live', 'live A again', 30)
READY.clear()
wait_for(lambda: shown() == 'slate', 'stage dropped: slate after the hold', 40)
time.sleep(5)
CUR[0] = 'B.ts'
READY.add('main')
wait_for(lambda: shown() == 'live', 'live B (720p30 44.1 kHz)', 30)
time.sleep(14)
READY.clear()
wait_for(lambda: shown() == 'slate', 'slate again', 40)
time.sleep(3)
CUR[0] = 'A.ts'
READY.add('main')
wait_for(lambda: shown() == 'live', 'live A', 30)
time.sleep(6)
run = app.RESTREAM_RUN[('main', did)]
print('push joins counted:', run['joins'], '| retries', run['retries'], '| status', run['status'], flush=True)
app.stop_restream('main', [did])
wait_for(lambda: ('main', did) not in app.RESTREAM_RUN and not app.LOGO_RUN, 'stopped', 30)
for e in app.rs_log('main'):
    print('   event:', e['text'][:170])
print('warnings left:', app.WARNINGS)
bad = [x.strip() for x in lines if 'discontinuity' in x or 'corrupt' in x or 'Non-monotonic' in x or 'Resumed reading' in x]
print('discontinuity/corrupt/non-monotonic/resumed lines:', len(bad), bad[:5])
for st, step in (('v:0', 1 / F), ('a:0', 1024 / 48000)):
    o = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', st, '-show_entries', 'packet=dts_time', '-of', 'json', 'out.flv'],
                       capture_output=True, text=True).stdout
    ts = [float(x['dts_time']) for x in json.loads(o)['packets'] if x.get('dts_time')]
    irr = [(round(b - ts[0], 2), round(b - a, 4)) for a, b in zip(ts, ts[1:]) if abs((b - a) - step) > 0.0015]
    print(f'{st}: {len(ts)} packets, {ts[-1] - ts[0]:.1f} s, steps off by >1.5 ms: {len(irr)} {irr[:8]}, backward {sum(b < a for a, b in zip(ts, ts[1:]))}')
print(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name,width,height,r_frame_rate,sample_rate', '-of', 'compact',
                      'out.flv'], capture_output=True, text=True).stdout.strip())
