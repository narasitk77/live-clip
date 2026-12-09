# Measured 9 Dec: what one canvas publish costs (ffprobe of the packets + the copy remux) for a 1.92 s and a 0.96 s 1080p25
# piece at 4.5 Mbit/s, idle and with 1080p x264 encodes alongside. Idle ~70 ms each; with --cpus 2 and an ultrafast +
# a veryfast encode: probe ~95 ms, remux median 0.1-0.8 s, max 1.6 s - per process, not per second of video.
# Run: docker run --rm --network none --cpus 2 -v "$PWD/docs/canvas":/w -w /tmp --entrypoint python lccanvas-web:fix /w/publish_cost.py ultrafast veryfast
import subprocess, time, statistics, sys
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
ENC = ['-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-b:v', '4500k', '-maxrate', '4500k', '-bufsize', '9000k',
       '-g', '48', '-keyint_min', '48', '-sc_threshold', '0', '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2']
for n, name in ((48, 'p48.ts'), (24, 'p24.ts')):
    subprocess.run(FF + ['-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=25', '-f', 'lavfi', '-i', 'sine=r=48000',
                         '-frames:v', str(n), *ENC, '-mpegts_flags', '+initial_discontinuity', '-f', 'mpegts', name], check=True)
def probe(f):
    subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type,pts_time', '-of', 'json', f], capture_output=True, check=True)
def remux(f):
    subprocess.run(FF + ['-copyts', '-i', f, '-map', '0', '-c', 'copy', '-bsf:a', 'noise=drop=not(n)', '-output_ts_offset', '100',
                         '-muxdelay', '0', '-muxpreload', '0', '-mpegts_copyts', '1', '-mpegts_flags', '+initial_discontinuity',
                         '-f', 'mpegts', 'o.ts'], check=True)
def bench(tag):
    for f in ('p48.ts', 'p24.ts'):
        for fn in (probe, remux):
            ts = []
            for _ in range(15):
                t = time.time(); fn(f); ts.append(time.time() - t)
            print(f'{tag:8s} {f} {fn.__name__:6s} median {statistics.median(ts)*1000:6.0f} ms  max {max(ts)*1000:6.0f} ms', flush=True)
bench('idle')
load = [subprocess.Popen(FF + ['-re', '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=50', '-vf', 'fps=25', '-c:v', 'libx264', '-preset', p,
                               '-f', 'null', '-'], stderr=subprocess.DEVNULL) for p in sys.argv[1:]]
time.sleep(3)
bench('load')
for p in load: p.kill()
