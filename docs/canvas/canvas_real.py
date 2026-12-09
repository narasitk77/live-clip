# The real thing, offline: app.run_canvas + two real copy pushes on the image's own ffmpeg. The "stage" is a file read in
# real time after a start burst (-readrate_initial_burst BURST: like an instance reading MediaMTX, which gets its first
# ~6 s at once), cycling live A (1080p50 bt709 48 kHz), live B (720p30 untagged 44.1 kHz) and live C (1440x1080 SAR 4:3 -
# anamorphic, 16:9 on screen - with 5 of its AAC frames lost, timestamps kept: a sender's lost packets; the A/V line of
# a push must stay flat through C); each live spell ends at EOF (the instance's last piece has more picture than sound)
# and every other one is followed by a stage drop (hold, slate). Each source's picture area on the canvas is printed
# (canvas_head + cropdetect: all three must fill 1920:1080).
# Push 1 starts at the canvas's birth, push 2 during the second instance; push 3 starts with it and is dropped in the
# middle of the first slate, so that it connects again mid-slate (a push cannot START on a stage without signal:
# start_restream refuses). The pushes write FLV files instead of RTMP (push 3's holds what it sent after reconnecting).
# LOAD=1: a 1080p x264 encode runs alongside (another stage). Run it before any ffmpeg upgrade and after changing a canvas
# rule or command, in the image you are about to ship:
#   docker build -t lccanvas-web:fix .
#   docker run --rm --network none [--cpus 2] -e F=25 [-e LOAD=1] -v "$(mktemp -d)":/w -v "$PWD/docs/canvas":/s:ro \
#     --entrypoint python lccanvas-web:fix /s/canvas_real.py
# Reports per push: 'ไม่เรียบ' (Resumed reading / expired) and retries (target 0), its reader's margin (published beyond
# where it reads, from the segments it opened and when) over time, the audio gap at every switch (target <= 21.3 ms),
# video/audio steps, A/V (flash vs beep); for the canvas: e by state, trims, re-time and hold-render costs.
import json, logging, os, re, statistics, subprocess, sys, threading, time
F = int(os.environ.get('F', '25'))
CYCLES = int(os.environ.get('CYCLES', '5'))
BURST = os.environ.get('BURST', '6')
os.environ.update(DATA_DIR='/w/data', LOGO_TMP='/w/feed', LOGO_CANVAS='1', LOGO_FPS=str(F), MEDIAMTX_API_PASS='x')
# the encode the plan's measurements used (production's .env per the plan); the code's defaults are main's veryfast/6000
os.environ.setdefault('LOGO_PRESET', 'ultrafast')
os.environ.setdefault('LOGO_KBPS', '4500')
os.chdir('/w')
sys.path.insert(0, '/app')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']


def src(name, size, rate, ar, tagged, secs, short, sar='1'):
    tag = ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709'] if tagged else []
    subprocess.run(FF + ['-f', 'lavfi', '-i', rf'color=c=black:s={size}:r={rate},geq=lum=if(lt(mod(T\,1)\,0.08)\,235\,16):cb=128:cr=128,setsar={sar}',
                         '-f', 'lavfi', '-t', str(secs - short), '-i', rf'aevalsrc=if(lt(mod(t\,1)\,0.08)\,0.8*sin(2*PI*1000*t)\,0):s={ar}',
                         '-t', str(secs), '-c:v', 'libx264', '-preset', 'ultrafast', '-g', str(rate), *tag, '-c:a', 'aac', '-f', 'mpegts', name],
                   check=True)


src('A.ts', '1920x1080', 50, 48000, True, 20, 0.15)       # its sound ends 150 ms before its picture (as a sender that stops)
src('B.ts', '1280x720', 30, 44100, False, 16, 0)
src('C0.ts', '1440x1080', 25, 48000, True, 18, 0, sar='4/3')
subprocess.run(FF + ['-i', 'C0.ts', '-map', '0', '-c', 'copy', '-bsf:a', 'noise=drop=' + '+'.join(rf'eq(n\,{n})' for n in (117, 164, 211, 258, 305)),
                     '-f', 'mpegts', 'C.ts'], check=True)
for name in ('A.ts', 'B.ts', 'C.ts'):
    r = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-i', name, '-filter_complex', app.canvas_head(F) + ',cropdetect=limit=0.5:round=2:reset=0[v]',
                        '-map', '[v]', '-f', 'null', '-'], capture_output=True, text=True)
    print(f'picture area of {name} on the canvas: {(re.findall(r"crop=[0-9:]+", r.stderr) or ["?"])[-1]} (want 1920:1080:0:0)', flush=True)
load = None
if os.environ.get('LOAD') == '1':
    load = subprocess.Popen(FF + ['-re', '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=50', '-vf', 'fps=25', '-c:v', 'libx264',
                                  '-preset', 'ultrafast', '-f', 'null', '-'], stderr=subprocess.DEVNULL)
CUR, READY = ['A.ts'], {'main'}
app.restream_input = lambda stage, via='srt': ['-re', '-readrate_initial_burst', BURST, '-i', '/w/' + CUR[0]]
app.mediamtx_paths = lambda: {n: {'ready': True, 'bytesReceived': int(time.time() * 1000), 'tracks': ['H264', 'MPEG-4 Audio']} for n in READY}
app.rtmp_out_args = lambda dest: ['-f', 'flv', '-y', f'/w/out-{dest["key"][-1]}.flv']
app.host_addrs = lambda host: {'142.250.66.108'}
app.RESTREAM_PIN = 'real-test-pin-123'
_input = app.logo_input
app.logo_input = lambda feed: ['-loglevel', 'info', '-nostats'] + _input(feed)    # the push says which segment it opens, when
for d in (app.DVR, app.RESTREAM, app.YOUTUBE):
    d.mkdir(parents=True, exist_ok=True)

LOG, PUB, RET, REN = [], [], [], []      # (t, message) / published pieces / re-time costs / filler renders


class Grab(logging.Handler):
    def emit(self, r):
        LOG.append((r.created, r.getMessage()))


app.log.addHandler(Grab(level=logging.INFO))
app.log.setLevel(logging.INFO)
_publish, _retime, _render = app.canvas_publish, app.canvas_retime, app.canvas_render


def publish(c, s, kind, tail=False):
    seq, frames = c['seq'], c['frames']
    _publish(c, s, kind, tail)
    if c['seq'] > seq:
        k = re.search(r'/enc-(\d+)/', str(s))
        PUB.append({'t': time.time(), 'seq': seq, 'T': app.CANVAS_T0 + frames / F, 'dur': (c['frames'] - frames) / F,
                    'kind': kind, 'who': f'live{k.group(1)}' if k else kind, 'e': c['edge'] - time.time()})


def retime(c, s, kind, tail, T, out):
    t = time.time()
    try:
        return _retime(c, s, kind, tail, T, out)
    finally:
        RET.append((kind, time.time() - t, out.name.endswith('.stage')))


def render(cmd, job=None):
    t = time.time()
    try:
        return _render(cmd, job)
    finally:
        REN.append(('hold' if job is not None else 'slate', time.time() - t))


app.canvas_publish, app.canvas_retime, app.canvas_render = publish, retime, render
threading.Thread(target=app.restream_watch_loop, daemon=True).start()
app.save_logo('main', {'corner': 'tr', 'size': 12, 'builtin': True})
YT = 'rtmps://a.rtmps.youtube.com:443/live2'
d1 = app.save_restream_dest('main', {'name': 'File1', 'server': YT, 'key': 'k-real-test-0001', 'logo': True})['id']
d2 = app.save_restream_dest('main', {'name': 'File2', 'server': YT, 'key': 'k-real-test-0002', 'logo': True})['id']
d3 = app.save_restream_dest('main', {'name': 'File3 (reconnects mid-slate)', 'server': YT, 'key': 'k-real-test-0003', 'logo': True})['id']
t0 = time.time()


def shown():
    return (app.LOGO_RUN.get('main') or {}).get('shown')


def wait_for(pred, what, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            print(f'{time.time() - t0:6.1f}s {what}', flush=True)
            return
        time.sleep(0.1)
    raise SystemExit(f'TIMEOUT: {what} | shown {shown()} | warnings {app.WARNINGS}')


app.start_restream('main', [d1])
wait_for(lambda: (app.RESTREAM_RUN.get(('main', d1)) or {}).get('status') == 'streaming', 'push 1 streaming (canvas birth)', 60)
def inst_k():
    return max((int(p['who'][4:]) for p in PUB if p['who'].startswith('live')), default=0)


for i in range(CYCLES):
    k = inst_k()
    if i == 1:
        app.start_restream('main', [d2, d3])
        wait_for(lambda: all((app.RESTREAM_RUN.get(('main', x)) or {}).get('status') == 'streaming' for x in (d2, d3)),
                 '   pushes 2 and 3 started mid-instance', 60)
    if i % 2:
        READY.clear()                                      # the stage drops when this spell ends: hold, then slate
        wait_for(lambda: shown() == 'slate', f'cycle {i + 1}: {CUR[0]} ended at EOF, stage dropped: slate', 60)
        if i == 1:
            time.sleep(3)
            t_kill = time.time()
            app.RESTREAM_RUN[('main', d3)]['proc'].kill()      # the platform drops push 3: it connects again, mid-slate
            wait_for(lambda: app.RESTREAM_RUN[('main', d3)]['retries'] == 1 and app.RESTREAM_RUN[('main', d3)]['status'] == 'streaming',
                     '   push 3 dropped and back, mid-slate', 30)
        time.sleep(6)
        CUR[0] = {'A.ts': 'B.ts', 'B.ts': 'C.ts', 'C.ts': 'A.ts'}[CUR[0]]
        READY.add('main')
    wait_for(lambda: inst_k() > k, f'cycle {i + 1}: live {CUR[0]} from instance {k + 1}'
             + ('' if i % 2 else ' (the last one ended at EOF while the stage flowed)'), 90)
    between = [p['kind'] for p in PUB if p['kind'] != 'live' and p['t'] > next(q['t'] for q in PUB if q['who'] == f'live{k}')]
    print(f'         fillers between instance {k} and {k + 1}: {len(between)} ({" ".join(sorted(set(between)))})', flush=True)
time.sleep(8)
runs = {k: dict(app.RESTREAM_RUN[('main', d)]) for k, d in (('1', d1), ('2', d2), ('3', d3))}
app.stop_restream('main', [d1, d2, d3])
wait_for(lambda: not any(('main', x) in app.RESTREAM_RUN for x in (d1, d2, d3)) and not app.LOGO_RUN, 'stopped', 30)
if load:
    load.kill()
print('warnings left:', {k: v[:120] for k, v in app.WARNINGS.items()})
faults = [e['text'][:160] for e in app.rs_log('main') if 'ไม่ได้ออกอากาศ' in e['text'] or 'ขัดข้อง' in e['text'] or 'ข้ามไป' in e['text']]
print('canvas faults in the event log:', len(faults), faults[:3])
print('cuts:', [e['text'][:60] for e in app.rs_log('main') if e['text'].startswith('ตัดตัวใส่โลโก้')])
for e in app.rs_log('main'):
    if e['dest'].startswith('File') and not e['text'].startswith('หยุดส่งแล้ว'):
        print(f'   push event {e["at"] - t0:6.1f}s {e["dest"][:5]}: {e["text"][:200]}')
for t, m in LOG:
    if re.search(r'restream main/\w+: (?!.*Opening).*(error|Error|refused|killed|behind|stall)', m):
        print(f'   push log {t - t0:6.1f}s {m[:220]}')

# ---- the canvas: e by state, trims, costs
lead = app.CANVAS_LEAD
for kind in ('live', 'hold', 'slate'):
    es = [p['e'] for p in PUB if p['kind'] == kind and p['t'] > PUB[2]['t'] + 1]
    if es:
        print(f'e after publishing {kind:5s} ({len(es):3d} pieces): {min(es):5.2f} .. {max(es):5.2f} (lead {lead:g})')
trims = [m for _, m in LOG if 'ends with its sound' in m]
print(f'trimmed pieces: {len(trims)}', [m.split(': ', 1)[1] for m in trims][:12])
print('instance last pieces not aired (no sound left):', sum('not aired' in m for _, m in LOG))
for kind in ('live', 'hold', 'slate'):
    for staged in (True, False):
        xs = sorted(x for k, x, st in RET if k == kind and st == staged)
        if xs:
            print(f're-time {kind:5s} {"ahead" if staged else "at the gate"}: {len(xs):3d}x median {statistics.median(xs) * 1000:5.0f} ms  '
                  f'p95 {xs[int(len(xs) * 0.95) - 1] * 1000:5.0f} ms  max {xs[-1] * 1000:5.0f} ms')
for kind in ('slate', 'hold'):
    xs = [x for k, x in REN if k == kind]
    if xs:
        print(f'{kind} render: {len(xs)}x max {max(xs):.2f} s')


def flv(path, stream):
    o = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', stream, '-show_entries', 'packet=dts_time', '-of', 'json', path],
                       capture_output=True, text=True).stdout
    return [float(x['dts_time']) for x in json.loads(o)['packets'] if x.get('dts_time')]


T_of = {f'p{p["seq"]:06d}.ts': p for p in PUB}
for k in ('1', '2', '3'):
    run, path = runs[k], f'out-{k}.flv'
    opens = [(t, T_of[m.group(1)]) for t, msg in LOG if f'/{run["id"][:8]}:' in msg
             for m in [re.search(r"Opening '.*/(p\d{6}\.ts)' for reading", msg)] if m and m.group(1) in T_of]
    if k == '3':      # what it read after it connected again (the FLV is rewritten from there)
        opens = [o for o in opens if o[0] > t_kill]
        print(f'   (connected again {opens[0][0] - t_kill:.1f} s after the drop, on {opens[0][1]["kind"]})')
    print(f'--- push {k} ({run["name"]}): status {run["status"]}, retries {run["retries"]}, joins {run["joins"]}, '
          f"'ไม่เรียบ' (Resumed reading / expired) {run['feed_edge']}, segments opened {len(opens)}")
    if len(opens) < 3:
        continue
    # its reader: at each open it starts piece p; between opens it reads at real time. Margin = published beyond it.
    def pos(t):
        for (ta, pa), (tb, pb) in zip(opens, opens[1:]):
            if ta <= t < tb:
                return pa['T'] + min(t - ta, pa['dur'])
        return None
    marg = []
    for p in PUB:
        r = pos(p['t'] - 1e-3)
        if r is not None:
            marg.append((p['t'] - t0, p['T'] - r))       # just before p landed: published up to p['T']
    for t, p in opens:
        marg.append((t - t0, max(q['T'] + q['dur'] for q in PUB if q['t'] <= t) - p['T']))
    marg.sort()
    stalls = [(round(tb - t0, 1), round((tb - ta) - pa['dur'], 2)) for (ta, pa), (tb, pb) in zip(opens, opens[1:]) if (tb - ta) - pa['dur'] > 0.3]
    print(f'   reader margin: min {min(m for _, m in marg):.2f} s, median {statistics.median(m for _, m in marg):.2f} s; '
          f'per 30 s: {[round(min((m for t, m in marg if w <= t < w + 30), default=float("nan")), 2) for w in range(0, int(marg[-1][0]) + 1, 30)]}')
    print(f'   reader late to open a segment by > 0.3 s: {len(stalls)} {stalls[:6]}')
    v, a = flv(path, 'v:0'), flv(path, 'a:0')
    start = opens[0][1]['T']
    vi = [(round(y - v[0], 2), round((y - x) * 1000)) for x, y in zip(v, v[1:]) if abs((y - x) - 1 / F) > 0.0015]
    ai = [(round(y - a[0], 2), round((y - x) * 1000)) for x, y in zip(a, a[1:]) if abs((y - x) - 1024 / 48000) > 0.0015]
    print(f'   video {len(v)} pkts {v[-1] - v[0]:.1f} s, irregular steps {len(vi)} {vi[:6]}, backward {sum(y < x for x, y in zip(v, v[1:]))}')
    print(f'   audio {len(a)} pkts, irregular steps {len(ai)} {ai[:6]}, backward {sum(y < x for x, y in zip(a, a[1:]))}')
    gaps = []
    seen = [p for p in PUB if p['T'] >= start and p['T'] - start < a[-1]]
    for prev, p in zip(seen, seen[1:]):
        if prev['who'] != p['who']:
            s = p['T'] - start                               # the switch on the FLV's timeline (FLV: whole ms)
            near = [(y - x) for x, y in zip(a, a[1:]) if abs(y - a[0] - s) < 0.05 and abs((y - x) - 1024 / 48000) > 0.0015]
            gaps.append((f'{prev["who"]}->{p["who"]}', round(s, 2), round((max(near, key=abs) - 1024 / 48000) * 1000) if near else 0))
    print(f'   switches {len(gaps)}: audio gap at each (ms, + = hole, - = overlap; FLV has whole ms) max hole '
          f'{max((g for *_, g in gaps), default=0)} ms: {gaps}')
    import av_sync
    av_sync.m5(path)
