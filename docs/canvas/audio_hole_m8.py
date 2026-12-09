# M8: the source's audio stops for 10 s while its video continues. Does the instance keep writing segments (video-only)
# or stall (the muxer waits for audio to interleave)? Paced like a live source (-re), segment arrival times logged.
import json, os, subprocess, time, shutil
os.chdir('/w'); F = 25
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
ENC = ['-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-b:v', '4500k', '-g', '48', '-keyint_min', '48',
       '-force_key_frames', 'expr:gte(t,n_forced*1.92)', '-sc_threshold', '0', '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2']
HEAD = '[0:v:0]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:-1:-1,setsar=1,fps=25:start_time=0[base]'
LOGO = '[1:v]scale=w=115:h=-1[lg];[base][lg]overlay=24:24[v]'
# source: 24 s of video; audio packets only for 0-6 s and 12-24 s (a real 6 s hole in the audio packets, not silence)
subprocess.run(FF + ['-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=25', '-f', 'lavfi', '-i', 'sine=frequency=600:sample_rate=48000',
                     '-filter_complex', "[1:a]aselect='not(between(t,6,12))'[a]", '-map', '0:v', '-map', '[a]', '-t', '24',
                     '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '25', '-c:a', 'aac', '-f', 'mpegts', 'hole.ts'], check=True)
pk = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'packet=pts_time', '-of', 'json', 'hole.ts'], capture_output=True, text=True).stdout)['packets']
ts = [float(x['pts_time']) for x in pk]
print('source audio: biggest packet gap %.2f s at %.2f' % max((b - a, a) for a, b in zip(ts, ts[1:])), flush=True)
for variant, af in (('async=1 first_pts=0 (plan)', 'aresample=48000:async=1:first_pts=0'),):
    shutil.rmtree('enc', ignore_errors=True); os.makedirs('enc')
    t0 = time.time()
    p = subprocess.Popen(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning', '-re', '-i', 'hole.ts', '-i', 'logo.png',
                          '-filter_complex', f'{HEAD};{LOGO};[0:a:0]{af}[a]', '-map', '[v]', '-map', '[a]', *ENC,
                          '-f', 'hls', '-hls_time', '1.92', '-hls_list_size', '0', '-hls_segment_filename', 'enc/seg_%05d.ts', 'enc/index.m3u8'],
                         stderr=subprocess.PIPE, text=True)
    seen = {}
    while p.poll() is None:
        try:
            for l in open('enc/index.m3u8'):
                l = l.strip()
                if l.endswith('.ts') and l not in seen: seen[l] = time.time() - t0
        except FileNotFoundError:
            pass
        time.sleep(0.05)
    err = p.stderr.read()
    print(f'M8 [{variant}] rc {p.returncode} wall {time.time() - t0:.1f}s', flush=True)
    for name, t in sorted(seen.items()):
        q = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type', '-of', 'json', 'enc/' + name], capture_output=True, text=True).stdout)['packets']
        print(f'   {name} listed at wall {t:5.1f}s | video {sum(x["codec_type"] == "video" for x in q):3d} audio {sum(x["codec_type"] == "audio" for x in q):3d}', flush=True)
    print('   stderr:', ' / '.join(err.strip().splitlines()[-3:])[:300], flush=True)
print('M8-DONE')
