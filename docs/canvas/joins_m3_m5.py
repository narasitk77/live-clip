# M2/M3/M5/M7 (9 Dec, final: pieces re-timed onto one timeline). M3: does a copy push survive live -> hold -> slate -> new live joins in one playlist? (ffmpeg of the image, offline)
import json, os, subprocess, sys, threading, time, shutil, re
W = '/w'; os.chdir(W)
F = 25
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
ENC = ['-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-b:v', '4500k', '-maxrate', '4500k', '-bufsize', '9000k',
       '-g', str(48), '-keyint_min', str(48), '-force_key_frames', 'expr:gte(t,n_forced*1.92)', '-sc_threshold', '0',
       '-bsf:v', 'h264_metadata=video_full_range_flag=0:colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:chroma_sample_loc_type=0',
       '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2']
LOGO = '[1:v]scale=w=115:h=-1[lg];[base][lg]overlay=24:24[v]'
HEAD = '[0:v:0]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:-1:-1,setsar=1,fps={F}:start_time=0[base]'.format(F=F)
def src(name, size, rate, ar, tagged):
    tag = ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709'] if tagged else []
    subprocess.run(FF + ['-f', 'lavfi', '-i', rf'color=c=black:s={size}:r={rate},geq=lum=if(lt(mod(T\,1)\,0.08)\,235\,16):cb=128:cr=128', '-f', 'lavfi', '-i', rf'aevalsrc=if(lt(mod(t\,1)\,0.08)\,0.8*sin(2*PI*1000*t)\,0):s={ar}',
                         '-t', '20', '-c:v', 'libx264', '-preset', 'ultrafast', '-g', str(rate), *tag, '-c:a', 'aac', '-f', 'mpegts', name], check=True)
def instance(source, d):
    os.makedirs(d, exist_ok=True)
    subprocess.run(FF + ['-i', source, '-i', 'logo.png', '-filter_complex', HEAD + ';' + LOGO + ';[0:a:0]aresample=48000:async=1:first_pts=0[a]',
                         '-map', '[v]', '-map', '[a]', *ENC, '-f', 'hls', '-hls_time', '1.92', '-hls_list_size', '0',
                         '-hls_segment_options', 'mpegts_flags=+initial_discontinuity', '-hls_segment_filename', f'{d}/seg_%05d.ts', f'{d}/index.m3u8'], check=True)
    return sorted(f'{d}/{x}' for x in os.listdir(d) if x.endswith('.ts'))
def filler(out, inputs, filt):
    subprocess.run(FF + inputs + ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-filter_complex', filt + ';[2:a]atrim=end_sample=45056,adelay=1024S:all=1[a]', '-map', '[v]', '-map', '[a]',
                                  *ENC, '-frames:v', '24', '-output_ts_offset', '80000', '-mpegts_flags', '+initial_discontinuity', '-f', 'mpegts', out], check=True)
t0 = time.time()
src('s1.ts', '1920x1080', 50, 48000, True); src('s2.ts', '1280x720', 30, 44100, False)
A = instance('s1.ts', 'encA'); B = instance('s2.ts', 'encB'); C = instance('s1.ts', 'encC')
subprocess.run(FF + ['-f', 'lavfi', '-i', 'color=c=0x20242c:s=1920x1080:d=1', '-frames:v', '1', 'slate.png'], check=True)
# a filler piece is 0.96 s: 24 frames at 25 fps = 45 AAC frames of 1024 at 48 kHz EXACTLY - equal audio and video lengths,
# so the push's discontinuity correction leaves nothing over at a join (with 1.00 s pieces the A/V offset walked ~4 ms a join)
filler('slate.ts', ['-loop', '1', '-framerate', str(F), '-t', '0.96', '-i', 'slate.png', '-i', 'logo.png'],
       '[0:v]fps=%d[base];' % F + LOGO)
# the last frame of the last live piece: -sseof on a 2 s TS gives NO frame on ffmpeg 9.1 (measured); seek 0.4 s before
# its end instead and keep the last decoded frame (reverse buffers only those ~10 frames)
_d = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', A[4]], capture_output=True, text=True).stdout.strip())
t_h = time.time()
filler('hold.ts', ['-i', A[4], '-i', 'logo.png'],   # (no -ss: an input seek into a 2 s TS gives NO frame with reverse, measured)
       '[0:v]reverse,trim=end_frame=1,loop=loop=-1:size=1,fps=%d,trim=end_frame=24,setpts=PTS-STARTPTS[v];[1:v]nullsink' % F)
print(f'M6 hold render {time.time() - t_h:.2f}s (this Mac, not the VM)', flush=True)
print(f'pieces ready in {time.time() - t0:.0f}s: A {len(A)} B {len(B)} C {len(C)}', flush=True)
def dur(p):
    return float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', p], capture_output=True, text=True).stdout.strip())
def sps(p):
    r = subprocess.run(['ffmpeg', '-hide_banner', '-i', p, '-c:v', 'copy', '-bsf:v', 'trace_headers', '-frames:v', '1', '-an', '-f', 'null', '-'], capture_output=True, text=True)
    return [re.sub(r'^\[trace_headers @ 0x[0-9a-f]+\]\s*', '', l) for l in r.stderr.splitlines() if 'trace_headers' in l and ('seq_parameter_set' in l or re.search(r'\b(profile_idc|level_idc|pic_width|pic_height|frame_mbs|vui|colour|matrix|transfer|chroma|bit_depth|log2|max_num_ref|num_ref_frames|timing|time_scale|num_units)', l))]
base = sps(A[1])
for name, p in (('B', B[1]), ('C', C[1]), ('slate', 'slate.ts'), ('hold', 'hold.ts')):
    other = sps(p); diff = [(x, y) for x, y in zip(base, other) if x != y]
    print(f'M2 SPS {name} vs A: lines {len(base)}/{len(other)} differing {len(diff)}', diff[:3], flush=True)
for p in ('slate.ts', 'hold.ts', A[0], B[0]):
    r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=pts_time', '-read_intervals', '%+#1', '-of', 'csv=p=0', p], capture_output=True, text=True)
    print(f'M7 first video pts {os.path.basename(p)}: {r.stdout.split()[0] if r.stdout.split() else None} | dur {dur(p):.2f}', flush=True)
PLAN = [('A', p) for p in A[:5]] + [('hold', 'hold.ts')] * 8 + [('slate', 'slate.ts')] * 10 + [('B', p) for p in B[:5]] + [('slate', 'slate.ts')] * 3 + [('C', p) for p in C[:5]]
def run(start_at):
    pub = f'pub{start_at}'; shutil.rmtree(pub, ignore_errors=True); os.makedirs(pub)
    items, out = [], f'{pub}/out.m3u8'
    def write():
        lines = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-TARGETDURATION:3', f'#EXT-X-MEDIA-SEQUENCE:{max(0, len(items) - 12)}']
        for kind, name, d in items[-12:]:      # one continuous timeline: no DISCONTINUITY, nothing for the push to correct
            lines += [f'#EXTINF:{d:.3f},', name]
        open(out + '.tmp', 'w').write('\n'.join(lines) + '\n'); os.replace(out + '.tmp', out)
    T = [10.0]
    def add(kind, p):
        # re-time the piece onto the output timeline: its first video frame lands exactly where the last piece's video ended;
        # its audio keeps its own relation to its own video (so A/V cannot drift join to join), minus the AAC priming
        # packet a fresh encode starts with (it sits 1024 samples before the video and would overlap the previous piece)
        pk = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type,pts_time', '-of', 'json', p], capture_output=True, text=True).stdout)['packets']
        v = [float(x['pts_time']) for x in pk if x['codec_type'] == 'video']; a = [float(x['pts_time']) for x in pk if x['codec_type'] == 'audio']
        drop = ['-bsf:a', 'noise=drop=not(n)'] if min(a) < min(v) - 0.001 else []
        n = f'p{len(items):06d}.ts'
        subprocess.run(FF + ['-copyts', '-i', p, '-map', '0', '-c', 'copy', *drop, '-output_ts_offset', f'{T[0] - min(v):.6f}',
                             '-muxdelay', '0', '-muxpreload', '0', '-mpegts_copyts', '1', '-mpegts_flags', '+initial_discontinuity', '-f', 'mpegts', f'{pub}/{n}'], check=True)
        if len(items) < 3 or kind != items[-1][0]:
            q = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type,pts_time', '-of', 'json', f'{pub}/{n}'], capture_output=True, text=True).stdout)['packets']
            qv = min(float(x['pts_time']) for x in q if x['codec_type'] == 'video'); qa = min(float(x['pts_time']) for x in q if x['codec_type'] == 'audio')
            print(f'     retime {kind:5s} {n}: want v {T[0]:.4f} got v {qv:.4f} a {qa:.4f} (dropped priming: {bool(drop)})', flush=True)
        items.append((kind, n, len(v) / F)); T[0] += len(v) / F; write()
    k = 0
    while k < start_at + 3: add(*PLAN[k]); k += 1      # the reader starts 3 pieces back: on a live piece, a join, or a filler
    log = open(f'{pub}/push.log', 'w')
    push = subprocess.Popen(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning', '-readrate', '1', '-readrate_catchup', '10', '-live_start_index', '-3',
                             '-max_reload', '1000', '-m3u8_hold_counters', '1000', '-i', out, '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy',
                             '-f', 'flv', '-y', f'{pub}/out.flv'], stderr=log)
    w0, ahead = time.time(), sum(d for _, _, d in items)
    r0 = sum(d for _, _, d in items[:-3])            # where the reader starts (3 pieces back)
    for kind, p in PLAN[k:]:
        while sum(d for _, _, d in items) - (r0 + time.time() - w0) > 9: time.sleep(0.1)   # keep the edge ~9 s ahead of the READER
        add(kind, p)
    total = sum(d for _, _, d in items)
    while time.time() - w0 < total - ahead + 12 and push.poll() is None: time.sleep(0.5)
    push.terminate()
    try:
        push.wait(timeout=8)
    except subprocess.TimeoutExpired:
        push.kill(); push.wait()
    wall = time.time() - w0
    txt = open(f'{pub}/push.log').read()
    res = []
    for st in ('v:0', 'a:0'):
        o = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', st, '-show_entries', 'packet=dts_time', '-of', 'json', f'{pub}/out.flv'], capture_output=True, text=True).stdout
        ts = [float(x['dts_time']) for x in json.loads(o)['packets'] if x.get('dts_time')]
        ds = sorted(b - a for a, b in zip(ts, ts[1:])); n = ds[len(ds) // 2]
        irr = [(round(ts[i] - ts[0], 1), round(b - a, 3)) for i, (a, b) in enumerate(zip(ts, ts[1:])) if abs((b - a) - n) > max(0.0015, n * 0.6)]
        back = sum(1 for a, b in zip(ts, ts[1:]) if b < a)
        res.append(f'{st}: {len(ts)} pkts media {ts[-1] - ts[0]:.1f}s step {n:.4f} irregular {len(irr)} {irr[:6]} backward {back}')
    print(f'M3 start@{start_at} ({PLAN[start_at][0]}): published {total:.0f}s, wall {wall:.0f}s | push rc {push.returncode} | discont lines {txt.count("discontinuity")} corrupt {txt.count("corrupt")}', flush=True)
    for r in res: print('    ', r, flush=True)
    print('     push log tail:', ' / '.join(txt.strip().splitlines()[-3:])[:300], flush=True)
import struct
def m5(f):
  def first(st):
      return float(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', st, '-show_entries', 'packet=pts_time', '-read_intervals', '%+#1', '-of', 'csv=p=0', f], capture_output=True, text=True).stdout.split()[0])
  v0, a0 = first('v:0'), first('a:0')
  vr = subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-i', f, '-vf', 'scale=8:8,format=gray', '-f', 'rawvideo', '-'], capture_output=True).stdout
  lum = [sum(vr[i:i + 64]) / 64 for i in range(0, len(vr), 64)]
  flashes = [v0 + i / F for i in range(1, len(lum)) if lum[i] > 120 and lum[i - 1] <= 120]
  ar = subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-i', f, '-ac', '1', '-ar', '48000', '-f', 's16le', '-'], capture_output=True).stdout
  smp = struct.unpack('<%dh' % (len(ar) // 2), ar)
  win = 240; env = [max(abs(x) for x in smp[i:i + win]) for i in range(0, len(smp) - win, win)]
  beeps = [a0 + i * win / 48000 for i in range(1, len(env)) if env[i] > 8000 and env[i - 1] <= 8000]
  offs = []
  for fl in flashes:
      near = min(beeps, key=lambda b: abs(b - fl)) if beeps else None
      if near is not None and abs(near - fl) < 0.5: offs.append((round(fl - v0, 1), round((near - fl) * 1000)))
  print('M5 flashes', len(flashes), 'beeps', len(beeps), '| audio-minus-video offset ms per flash (time s, ms):', offs, flush=True)
  print('M5 max |offset| ms:', max(abs(o) for _, o in offs) if offs else None, flush=True)
for st in (0, 4, 14):
    run(st); m5(f'pub{st}/out.flv')
print('M3-DONE')
