# M5 measured with REAL frame and sample times: no CFR padding (rawvideo defaults to cfr and pads frames before a late video start)
import json, struct, subprocess, sys
F = 25
def m5(f):
    fr = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'frame=pts_time', '-of', 'json', f], capture_output=True, text=True).stdout)['frames']
    vt = [float(x['pts_time']) for x in fr]
    vr = subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-i', f, '-map', '0:v:0', '-vf', 'scale=8:8,format=gray', '-fps_mode', 'passthrough', '-f', 'rawvideo', '-'], capture_output=True).stdout
    lum = [sum(vr[i:i + 64]) / 64 for i in range(0, len(vr), 64)]
    assert len(lum) == len(vt), (len(lum), len(vt))
    flashes = [vt[i] for i in range(1, len(lum)) if lum[i] > 120 and lum[i - 1] <= 120]
    af = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'frame=pts_time,nb_samples', '-of', 'json', f], capture_output=True, text=True).stdout)['frames']
    ar = subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-i', f, '-map', '0:a:0', '-ac', '1', '-f', 's16le', '-'], capture_output=True).stdout
    smp = struct.unpack('<%dh' % (len(ar) // 2), ar)
    t_of = []                                    # sample index -> its own frame's pts (exact, even across gaps)
    for x in af: t_of += [float(x['pts_time']) + k / 48000 for k in range(int(x['nb_samples']))]
    n = min(len(t_of), len(smp)); win = 48
    env = [max(abs(v) for v in smp[i:i + win]) for i in range(0, n - win, win)]
    beeps = [t_of[i * win] for i in range(1, len(env)) if env[i] > 8000 and env[i - 1] <= 8000]
    offs = [(round(fl - vt[0], 1), round((min(beeps, key=lambda b: abs(b - fl)) - fl) * 1000)) for fl in flashes if beeps and abs(min(beeps, key=lambda b: abs(b - fl)) - fl) < 0.5]
    print(f'M5b {f}: flashes {len(flashes)} beeps {len(beeps)} | samples decoded {len(smp)} vs frame-sum {len(t_of)} | audio-minus-video ms: {offs}', flush=True)
for f in sys.argv[1:]: m5(f)
