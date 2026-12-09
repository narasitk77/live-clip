# M4: the canvas instance (normalising filter + logo, -reinit_filter 0) must END when the source changes size or audio rate
import subprocess, os, time
os.chdir('/w')
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
def mk(n, size, rate, ar):
    subprocess.run(FF + ['-f', 'lavfi', '-i', f'testsrc2=size={size}:rate={rate}', '-f', 'lavfi', '-i', f'sine=frequency=600:sample_rate={ar}', '-t', '6',
                         '-c:v', 'libx264', '-preset', 'ultrafast', '-g', str(rate), '-c:a', 'aac', '-f', 'mpegts', n], check=True)
mk('a.ts', '1920x1080', 25, 48000); mk('b.ts', '1280x720', 25, 48000); mk('c.ts', '1920x1080', 25, 44100)
open('ab.ts', 'wb').write(open('a.ts', 'rb').read() + open('b.ts', 'rb').read())     # size change mid-stream
open('ac.ts', 'wb').write(open('a.ts', 'rb').read() + open('c.ts', 'rb').read())     # audio rate change mid-stream
HEAD = '[0:v:0]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:-1:-1,setsar=1,fps=25:start_time=0[base]'
for name in ('ab.ts', 'ac.ts'):
    r = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning', '-y', '-reinit_filter', '0', '-re', '-i', name, '-i', 'logo.png',
                        '-filter_complex', HEAD + ';[1:v]scale=w=115:h=-1[lg];[base][lg]overlay=24:24[v];[0:a:0]aresample=48000:async=1:first_pts=0[a]',
                        '-map', '[v]', '-map', '[a]', '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', '-ar', '48000', '-f', 'mpegts', 'out_' + name],
                       capture_output=True, text=True, timeout=60)
    d = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', 'out_' + name], capture_output=True, text=True).stdout.strip()
    print(f'M4 {name}: rc {r.returncode} | output {d}s of 12s input | last stderr: {" / ".join(r.stderr.strip().splitlines()[-2:])[:220]}', flush=True)
print('M4-DONE')
