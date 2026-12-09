# Measured on 9.1 (9 Dec): which timeline the noise bsf's drop expression (and an output -to) sees in canvas_retime's copy
# remux (-copyts -output_ts_offset). Result: pts is on the INPUT timeline (before the offset), tb 1/90000; n counts each
# stream's packets from 0 in file order; -to is on the input timeline too and keeps an audio packet that straddles it.
# Run: docker run --rm --network none -v "$PWD/docs/canvas":/w -w /tmp --entrypoint python lccanvas-web:fix /w/bsf_timeline.py
import json, subprocess
FF = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y']
ENC = ['-c:v', 'libx264', '-preset', 'ultrafast', '-g', '48', '-c:a', 'aac', '-ar', '48000', '-ac', '2']
# a piece like an instance segment: 48 frames at 25 fps, video starts at 5.4 s (mpegts adds 1.4 s), audio a bit longer
subprocess.run(FF + ['-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=25', '-f', 'lavfi', '-i', 'sine=r=48000',
                     '-t', '2.0', *ENC, '-output_ts_offset', '4', '-f', 'mpegts', 'piece.ts'], check=True)
def pk(f):
    o = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'packet=codec_type,pts_time,pts,duration_time', '-of', 'json', f],
                                  capture_output=True, text=True).stdout)['packets']
    v = [float(x['pts_time']) for x in o if x['codec_type'] == 'video']
    a = [float(x['pts_time']) for x in o if x['codec_type'] == 'audio']
    return v, a
v, a = pk('piece.ts')
print(f'src: video {len(v)} [{min(v):.4f}..{max(v):.4f}] audio {len(a)} [{min(a):.4f}..{max(a):.4f}]')
OFF = 100.0 - min(v)     # output first video at 100.0
def run(extra, tag):
    r = subprocess.run(FF + ['-copyts', '-i', 'piece.ts', '-map', '0', '-c', 'copy', *extra, '-output_ts_offset', f'{OFF:.6f}',
                             '-muxdelay', '0', '-muxpreload', '0', '-mpegts_copyts', '1', '-f', 'mpegts', 'out.ts'], capture_output=True, text=True)
    if r.returncode:
        print(tag, 'FAILED', r.stderr.strip()[-300:]); return
    vv, aa = pk('out.ts')
    print(f'{tag:60s} video {len(vv)} [{min(vv):.4f}..{max(vv):.4f}] audio {len(aa)} [{min(aa):.4f}..{max(aa):.4f}]' if vv and aa else f'{tag} v{len(vv)} a{len(aa)}')
run([], 'no bsf')
# threshold 1.0 s into the piece, expressed on the input timeline vs the output timeline
cut_in, cut_out = min(v) + 1.0, 100.0 + 1.0
run(['-bsf:v', f'noise=drop=gte(pts*tb\\,{cut_in:.4f})'], f'video drop gte(pts*tb,{cut_in:.4f}) [input tl]')
run(['-bsf:v', f'noise=drop=gte(pts*tb\\,{cut_out:.4f})'], f'video drop gte(pts*tb,{cut_out:.4f}) [output tl]')
run(['-bsf:a', f'noise=drop=gte(pts*tb\\,{cut_in:.4f})'], f'audio drop gte(pts*tb,{cut_in:.4f}) [input tl]')
run(['-bsf:a', f'noise=drop=gte(pts*tb\\,{cut_out:.4f})'], f'audio drop gte(pts*tb,{cut_out:.4f}) [output tl]')
run(['-bsf:a', f'noise=drop=not(n)+gte(pts*tb\\,{cut_in:.4f})'], 'audio drop not(n)+gte(input)')
run(['-bsf:a', f'noise=drop=max(not(n)\\,gte(pts*tb\\,{cut_in:.4f}))'], 'audio drop max(not(n),gte(input))')
run(['-bsf:v', 'noise=drop=gte(n\\,25)'], 'video drop gte(n,25)')
run(['-bsf:v', 'noise=drop=gte(pts\\,%d)' % round(cut_in * 90000)], 'video drop gte(pts,90k ticks input)')
run(['-to', f'{cut_in:.4f}'], f'output -to {cut_in:.4f} [input tl]')
run(['-to', f'{cut_out:.4f}'], f'output -to {cut_out:.4f} [output tl]')
