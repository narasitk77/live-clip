"""live-clip: DVR buffer + clip cutter for SRT live streams.

MediaMTX receives SRT; its runOnReady hook (dvr.sh) writes a rolling HLS buffer per
stream under DATA_DIR/dvr/<stream>/<session>/. This app serves that buffer to the
browser, cuts clips with ffmpeg, and uploads them to S3-compatible storage (Wasabi).
Stdlib HTTP server on purpose: a handful of editors, one process. See README.md.
"""
import base64
import functools
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

log = logging.getLogger('live-clip')

DATA = Path(os.environ.get('DATA_DIR', '/data'))
DVR, CLIPS, SETTINGS = DATA / 'dvr', DATA / 'clips', DATA / 'settings'
YOUTUBE = DATA / 'youtube'   # cloud/rtmp/youtube.sh: <stage>.key arms the push, <stage>.status reports it
HERE = Path(__file__).resolve().parent
WEB_USER = os.environ.get('WEB_USER', '')
WEB_PASSWORD = os.environ.get('WEB_PASSWORD', '')
S3 = {k: os.environ.get('S3_' + k, '').strip() for k in
      ('ENDPOINT', 'REGION', 'BUCKET', 'ACCESS_KEY', 'SECRET_KEY', 'PREFIX')}
S3_REQUIRED = ('ENDPOINT', 'BUCKET', 'ACCESS_KEY', 'SECRET_KEY')
S3_ON = all(S3[k] for k in S3_REQUIRED)
MEDIAMTX_API = os.environ.get('MEDIAMTX_API', 'http://mediamtx:9997')
SRT_PUBLIC_HOST = os.environ.get('SRT_PUBLIC_HOST', '')
SRT_PUBLIC_PORT = os.environ.get('SRT_PUBLIC_PORT', '8890')
INGEST_HELP = os.environ.get('INGEST_HELP', 'srt')  # 'rtmp': per-stage RTMP keys (docker-compose.rtmp.yml)
MIN_FREE_GB = float(os.environ.get('MIN_FREE_GB', '20'))
LOCAL_CLIP_HOURS = float(os.environ.get('LOCAL_CLIP_HOURS', '24'))
CUT_WORKERS = int(os.environ.get('CUT_WORKERS', '2'))
RECONNECT_MIN = int(os.environ.get('RECONNECT_MIN', '10'))  # same value dvr.sh uses
MEDIAMTX_API_USER = os.environ.get('MEDIAMTX_API_USER', 'liveclip')
MEDIAMTX_API_PASS = os.environ.get('MEDIAMTX_API_PASS', '')
BKK = timezone(timedelta(hours=7))  # Thailand has no DST
LIVE_SECONDS = 20          # playlist rewritten within this many seconds = stream is live
ORPHAN_SECONDS = 120       # segment files older than this and not in the playlist get removed

# Shared with dvr.sh, which reads DATA_DIR/settings/buffer_minutes as a plain integer.
DEFAULTS = {'buffer_minutes': 120, 'keep_hours': 24}
LIMITS = {'buffer_minutes': (1, 720), 'keep_hours': (1, 168)}

NAME_RE = re.compile(r'^[a-z0-9_-]{1,32}$')
SESSION_RE = re.compile(r'^\d{8}-\d{6}$')
SEG_RE = re.compile(r'^seg_\d{1,12}\.ts$')
CLIP_ID_RE = re.compile(r'^[0-9a-f]{32}$')
PDT_OFFSET_RE = re.compile(r'^(#EXT-X-PROGRAM-DATE-TIME:.*[+-]\d{2})(\d{2})$', re.M)

LOCK = threading.Lock()                 # guards clip json writes + WARNINGS
WARNINGS = {}                           # source -> message, shown in the UI
CUT_POOL = ThreadPoolExecutor(max_workers=CUT_WORKERS)
UPLOAD_POOL = ThreadPoolExecutor(max_workers=2)
RUNNING = set()                         # (clip id, stage) submitted and not finished; LOCK
EARLY = []                              # (time, session) removed early by the disk guard
_playlist_cache = {}                    # path -> (mtime_ns, segs)
_bitrate = {}                           # stream -> (t, bytesReceived)


class ClipError(Exception):
    """A failure the editor should read as-is (Thai message)."""


class BadRequest(Exception):
    pass


class ClipGone(BadRequest):
    """The clip was deleted while a writer still held its record."""

    def __init__(self):
        super().__init__('ไม่พบคลิปนี้ (ถูกลบไปแล้ว)')


class Forbidden(Exception):
    """Wrong or missing RESTREAM_PIN."""


# ---------- settings ----------

def get_setting(key):
    try:
        raw = (SETTINGS / key).read_text().strip()
    except FileNotFoundError:
        return DEFAULTS[key]
    return int(raw)  # a corrupt file raises: loud, not a silent default


def set_setting(key, value):
    lo, hi = LIMITS[key]
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise BadRequest(f'{key} ต้องเป็นจำนวนเต็ม {lo}–{hi}')
    SETTINGS.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS / (key + '.tmp')
    tmp.write_text(str(value))
    tmp.replace(SETTINGS / key)


# ---------- playlist ----------

@dataclass
class Seg:
    start: float  # unix seconds, from EXT-X-PROGRAM-DATE-TIME
    dur: float
    name: str

    @property
    def end(self):
        return self.start + self.dur


def parse_pdt(value):
    s = value.strip().replace('Z', '+00:00')
    s = re.sub(r'([+-]\d{2})(\d{2})$', r'\1:\2', s)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError(f'PROGRAM-DATE-TIME has no timezone: {value!r}')
    return dt.timestamp()


def parse_playlist(text):
    segs, pdt, dur = [], None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXT-X-PROGRAM-DATE-TIME:'):
            pdt = parse_pdt(line.split(':', 1)[1])
        elif line.startswith('#EXTINF:'):
            dur = float(line[8:].split(',')[0])
        elif line and not line.startswith('#'):
            if dur is None:
                raise ValueError(f'segment {line} has no #EXTINF')
            if not SEG_RE.match(line):
                raise ValueError(f'unexpected segment name {line!r}')
            if pdt is None:
                if not segs:
                    raise ValueError('playlist has no #EXT-X-PROGRAM-DATE-TIME')
                pdt = segs[-1].end
            segs.append(Seg(pdt, dur, line))
            pdt = dur = None
    return segs


def read_segments(session_dir):
    pl = session_dir / 'index.m3u8'
    mtime = pl.stat().st_mtime_ns
    hit = _playlist_cache.get(str(pl))
    if hit and hit[0] == mtime:
        return hit[1]
    segs = parse_playlist(pl.read_text())
    _playlist_cache[str(pl)] = (mtime, segs)
    return segs


def plan_cut(segs, t_in, t_out):
    """Map a wall-clock range onto the segments played back to back (the concat timeline).

    Returns (segments, offset, duration, gap): offset/duration in concat seconds; gap is
    how many seconds of the requested range had no picture (encoder reconnects).
    """
    if t_out <= t_in:
        raise ClipError('จุด Out ต้องอยู่หลังจุด In')
    if not segs:
        raise ClipError('ยังไม่มีภาพในบัฟเฟอร์')
    if t_in < segs[0].start - 0.5:
        raise ClipError(f'จุด In หลุดบัฟเฟอร์ไปแล้ว ภาพเก่าสุดที่ยังมีคือ {fmt_time(segs[0].start)}')
    if t_out > segs[-1].end + 0.5:
        wait = t_out - segs[-1].end
        raise ClipError(f'ภาพยังมาไม่ถึงจุด Out อีกประมาณ {wait:.0f} วินาที ลองใหม่อีกครั้ง')
    chosen = [s for s in segs if s.start < t_out and s.end > t_in]
    if not chosen:
        raise ClipError('ช่วงนี้ไม่มีภาพเลย สัญญาณขาดตลอดช่วง')
    offset = max(0.0, t_in - chosen[0].start)
    pos, end_pos = 0.0, None
    for s in chosen:
        if t_out <= s.end:
            end_pos = pos + max(0.0, t_out - s.start)  # Out inside a gap: clamp to s.start
            break
        pos += s.dur
    if end_pos is None:
        end_pos = pos
    covered = sum(min(s.end, t_out) - max(s.start, t_in) for s in chosen)
    return chosen, offset, end_pos - offset, max(0.0, (t_out - t_in) - covered)


def fmt_time(ts):
    return datetime.fromtimestamp(ts, BKK).strftime('%H:%M:%S')


# ---------- streams / sessions ----------

def iter_sessions():
    if not DVR.exists():
        return
    for sd in sorted(DVR.iterdir()):
        if not (sd.is_dir() and NAME_RE.match(sd.name)):
            continue
        for d in sorted(sd.iterdir(), reverse=True):
            if d.is_dir() and SESSION_RE.match(d.name):
                yield sd.name, d


def session_dir(stream, session):
    if not (NAME_RE.match(stream or '') and SESSION_RE.match(session or '')):
        raise BadRequest('ชื่อสัญญาณหรือรอบไม่ถูกต้อง')
    d = DVR / stream / session
    if not (d / 'index.m3u8').exists():
        raise BadRequest('ไม่พบบัฟเฟอร์ของรอบนี้ อาจถูกลบไปแล้ว')
    return d


def mediamtx_paths():
    """{name: item} from the MediaMTX API, or None (and a warning) when it can't be reached."""
    try:
        token = base64.b64encode(f'{MEDIAMTX_API_USER}:{MEDIAMTX_API_PASS}'.encode()).decode()
        req = urllib.request.Request(MEDIAMTX_API + '/v3/paths/list?itemsPerPage=1000',
                                     headers={'Authorization': 'Basic ' + token})
        with urllib.request.urlopen(req, timeout=2) as r:
            items = json.load(r).get('items') or []
    except Exception as e:  # noqa: BLE001 - surfaced to the UI, not swallowed
        set_warning('mediamtx', f'ติดต่อ MediaMTX ไม่ได้ ({type(e).__name__}) สถานะการรับสัญญาณอาจไม่ตรง')
        return None
    set_warning('mediamtx', None)
    return {i.get('name'): i for i in items}


def build_state():
    now = time.time()
    keep = get_setting('keep_hours') * 3600
    paths = mediamtx_paths()
    streams, warn = {}, {}
    for name, d in iter_sessions():
        pl = d / 'index.m3u8'
        if not pl.exists():
            continue
        try:
            segs = read_segments(d)
        except (OSError, ValueError) as e:
            warn[f'pl:{name}/{d.name}'] = f'อ่านบัฟเฟอร์ {name}/{d.name} ไม่ได้: {e}'
            continue
        mtime = pl.stat().st_mtime
        live = now - mtime < LIVE_SECONDS
        streams.setdefault(name, []).append({
            'id': d.name, 'live': live,
            'first': segs[0].start if segs else None,
            'last': segs[-1].end if segs else None,
            'expires_at': None if live else mtime + keep,
        })
    names = sorted(set(streams) | set(paths or {}))
    out = []
    for name in names:
        item = (paths or {}).get(name) or {}
        receiving = bool(item.get('ready'))
        sessions = streams.get(name, [])
        recording = any(s['live'] for s in sessions)
        kbps = None
        if receiving and item.get('bytesReceived') is not None:
            prev = _bitrate.get(name)
            _bitrate[name] = (now, item['bytesReceived'])
            if prev and now - prev[0] >= 1 and item['bytesReceived'] >= prev[1]:
                kbps = round((item['bytesReceived'] - prev[1]) * 8 / 1000 / (now - prev[0]))
        ready_for = now - _iso_ts(item.get('readyTime')) if receiving and item.get('readyTime') else 0
        if receiving and not recording and ready_for > 30:
            warn[f'rec:{name}'] = f'{name}: รับสัญญาณอยู่แต่ไม่ได้บันทึกบัฟเฟอร์ ดู log ของ mediamtx'
        yt = youtube_state(YOUTUBE, name, now)
        if yt and yt[0] == 'failing':
            warn[f'yt:{name}'] = (f'YouTube {name}: ส่งไม่ขึ้น ({yt[1] or "ดู log ของ mediamtx"}) '
                                  'ตรวจ Stream key และไลฟ์ใน YouTube Studio')
        out.append({'name': name, 'receiving': receiving if paths is not None else None,
                    'recording': recording, 'kbps': kbps, 'sessions': sessions,
                    'youtube': yt[0] if yt else None})
    sync_warnings('pl:', {k: v for k, v in warn.items() if k.startswith('pl:')})
    sync_warnings('rec:', {k: v for k, v in warn.items() if k.startswith('rec:')})
    sync_warnings('yt:', {k: v for k, v in warn.items() if k.startswith('yt:')})
    du = shutil.disk_usage(DATA)
    with LOCK:
        warnings = list(WARNINGS.values())
    replays = load_replays()
    return {
        'now': now, 'streams': out, 'warnings': warnings,
        'settings': {k: get_setting(k) for k in DEFAULTS}, 'limits': LIMITS,
        'disk': {'free_gb': round(du.free / 1e9, 1), 'total_gb': round(du.total / 1e9, 1)},
        'storage': 'wasabi' if S3_ON else 'local',
        'srt': {'host': SRT_PUBLIC_HOST, 'port': SRT_PUBLIC_PORT},
        'ingest': INGEST_HELP,
        # every running replay (its row holds the only stop button), then the latest finished ones
        'replays': [r for r in replays if r.get('status') not in REPLAY_FINAL]
                   + [r for r in replays if r.get('status') in REPLAY_FINAL][:20],
        'replay_max': REPLAY_MAX, 'replay_max_hours': REPLAY_MAX_HOURS,
        'restream': {**restream_state(names), 'youtube_api': yt_state(), 'facebook_api': fb_state()},
        'relay': relay_state(now),
    }


def youtube_state(ydir, name, now):
    """None if the stage's YouTube push is not armed, else ('on' | 'failing', detail).
    Looks only at whether the key file exists, never at the key."""
    if not (ydir / f'{name}.key').exists():
        return None
    try:
        words = (ydir / f'{name}.status').read_text().strip().split(' ', 2)
    except OSError:
        return 'on', ''   # armed; the stage has not been live since
    # youtube.sh rewrites "failing" on every failed try (~every 15 s while live); older = stage went offline
    if words[0] == 'failing' and len(words) > 1 and words[1].isdigit() and now - int(words[1]) < 60:
        return 'failing', words[2] if len(words) > 2 else ''
    return 'on', ''


def _iso_ts(value):
    try:
        return parse_pdt(value)
    except (TypeError, ValueError):
        return time.time()


def set_warning(key, msg):
    with LOCK:
        if msg:
            if WARNINGS.get(key) != msg:
                log.warning(msg)
            if key not in WARNINGS:
                WARN_SINCE[key] = time.time()
            WARNINGS[key] = msg
            _warn_out(key, msg)
        else:
            WARNINGS.pop(key, None)


def sync_warnings(prefix, current):
    """Replace every warning under `prefix` with `current`, so fixed problems disappear."""
    with LOCK:
        for k in [k for k in WARNINGS if k.startswith(prefix) and k not in current]:
            del WARNINGS[k]
        for k, v in current.items():
            if WARNINGS.get(k) != v:
                log.warning(v)
            if k not in WARNINGS:
                WARN_SINCE[k] = time.time()
            WARNINGS[k] = v
            _warn_out(k, v)


# ---------- notify: the yellow bar, outside the page ----------
# Nobody has this page open when a scheduled relay starts at 08:00. A warning that APPEARS in the
# yellow bar (its key, not every change of its text) is also sent to a Discord webhook, if one is set.
# A warning is owed an alert when it appeared after the last time its key was sent. One held back by the
# 10-minute hold-off, or one whose alert did not get out (then forgotten as sent), is offered again
# while it stands: relay_loop works the bar out and offers what is owed every 30 s, page open or not.

NOTIFY_WEBHOOK = os.environ.get('NOTIFY_WEBHOOK', '')
NOTIFY_AGAIN = 600               # the same warning is not sent again within this many seconds
NOTIFY_WAIT = 2                  # between tries
NOTIFY_SENT = {}                 # warning key -> when it last went out (LOCK)
WARN_SINCE = {}                  # warning key -> when it last entered the bar (LOCK)


def _warn_out(key, msg):         # caller holds LOCK
    now, sent = time.time(), NOTIFY_SENT.get(key, 0)
    if (NOTIFY_WEBHOOK and not key.startswith('notify') and sent < WARN_SINCE.get(key, now)
            and now - sent > NOTIFY_AGAIN):
        NOTIFY_SENT[key] = now
        notify('⚠️ ' + msg, key)


def warn_owed():
    """Offer every standing warning whose alert is still owed (held back earlier, or not delivered)."""
    with LOCK:
        for k, v in list(WARNINGS.items()):
            _warn_out(k, v)


def notify_send(text, tries=1):
    """True only when Discord answers with the message it stored (?wait=true): a request sent is not
    a message delivered, and neither is a 2xx - other webhooks (Lark's) answer 200 with the refusal
    in the body. Never raises, never shows the URL (it is the secret)."""
    if not NOTIFY_WEBHOOK:
        return False
    url = NOTIFY_WEBHOOK + ('&' if '?' in NOTIFY_WEBHOOK else '?') + 'wait=true'
    body = json.dumps({'content': str(text)[:1800], 'allowed_mentions': {'parse': []}}, ensure_ascii=False).encode()
    err = None
    for i in range(tries):
        try:
            # Discord sits behind Cloudflare, which refuses urllib's default User-Agent
            req = urllib.request.Request(url, data=body, headers={
                'Content-Type': 'application/json', 'User-Agent': 'live-clip-notify/1'})
            with urllib.request.urlopen(req, timeout=5) as r:
                try:
                    stored = isinstance(json.loads(r.read(1 << 20)).get('id'), str)
                except (ValueError, AttributeError):
                    stored = False
                if 200 <= r.status < 300 and stored:
                    set_warning('notify', None)
                    return True
                err = f'HTTP {r.status} แต่ปลายทางไม่ยืนยันว่ารับข้อความ: ต้องเป็น webhook ของ Discord'
        except urllib.error.HTTPError as e:
            err = f'HTTP {e.code}'
        except Exception as e:  # noqa: BLE001 - reported below, by kind only
            err = type(e).__name__
        if i + 1 < tries:
            time.sleep(NOTIFY_WAIT)
    set_warning('notify', f'ส่งแจ้งเตือนออกนอกหน้าเว็บไม่ได้ ({err}) ตรวจ NOTIFY_WEBHOOK บนเซิร์ฟเวอร์')
    return False


def notify(text, key=None):
    """Send in a thread of its own, three tries. `key`: the warning this is the alert of."""
    def send():
        if not notify_send(text, tries=3) and key:
            with LOCK:
                NOTIFY_SENT.pop(key, None)   # not delivered = not sent: the bar tries again
    if NOTIFY_WEBHOOK:
        threading.Thread(target=send, daemon=True, name='notify').start()


# ---------- clips ----------

IN_PROGRESS = ('queued', 'cutting', 'uploading')


def clip_path(cid, ext):
    return CLIPS / f'{cid}.{ext}'


def _write_clip(clip):   # caller holds LOCK
    tmp = clip_path(clip['id'], 'json.tmp')
    tmp.write_text(json.dumps(clip, ensure_ascii=False))
    tmp.replace(clip_path(clip['id'], 'json'))


def save_clip(clip):
    with LOCK:
        _write_clip(clip)


def update_clip(clip, **fields):
    """Change a clip that exists. One deleted meanwhile stays deleted: a late writer (a retry,
    the janitor) holding the old record must not bring it back into the list."""
    clip.update(fields)
    with LOCK:
        if not clip_path(clip['id'], 'json').exists():
            raise ClipGone()
        _write_clip(clip)


def load_clips():
    out = []
    for p in CLIPS.glob('*.json'):
        try:
            out.append(json.loads(p.read_text()))
        except FileNotFoundError:
            continue  # deleted between the listing and this read: gone, not damaged
        except (OSError, ValueError) as e:
            out.append({'id': p.stem, 'name': p.name, 'status': 'failed', 'created': 0,
                        'error': f'อ่านข้อมูลคลิปไม่ได้: {e}'})
    return sorted(out, key=lambda c: c.get('created', 0), reverse=True)


def load_clip(cid):
    if not CLIP_ID_RE.match(cid or ''):
        raise BadRequest('รหัสคลิปไม่ถูกต้อง')
    try:
        return json.loads(clip_path(cid, 'json').read_text())
    except FileNotFoundError:
        raise BadRequest('ไม่พบคลิปนี้')


def has_local_file(clip):
    return bool(clip.get('local')) and clip_path(clip['id'], 'mp4').exists()


def safe_filename(name):
    keep = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '_', name).strip(' .') or 'clip'
    return keep[:120]


def submit(cid, stage):
    """Queue a job. Cuts and uploads use separate pools so a slow Wasabi never holds up cutting."""
    with LOCK:
        RUNNING.add((cid, stage))
    (CUT_POOL if stage == 'cut' else UPLOAD_POOL).submit(run_job, cid, stage)


def run_job(cid, stage):
    try:
        process_clip(cid, stage)
    except Exception as e:  # noqa: BLE001 - process_clip could not even record the failure
        log.exception('clip %s %s: result could not be recorded', cid, stage)
        set_warning(f'job:{cid}', f'คลิป {cid[:8]} บันทึกสถานะไม่ได้ ({type(e).__name__}) ดู log ของ web')
    finally:
        with LOCK:
            RUNNING.discard((cid, stage))


def create_clip(body):
    stream, session = body.get('stream'), body.get('session')
    session_dir(stream, session)
    try:
        t_in, t_out = float(body['t_in']), float(body['t_out'])
    except (KeyError, TypeError, ValueError):
        raise BadRequest('ต้องมี t_in และ t_out เป็นตัวเลขวินาที')
    name = str(body.get('name') or '').strip()[:100] or f'{stream}-{fmt_time(t_in).replace(":", "")}'
    clip = {
        'id': uuid.uuid4().hex, 'name': name, 'stream': stream, 'session': session,
        't_in': t_in, 't_out': t_out, 'accurate': bool(body.get('accurate')),
        'created': time.time(), 'status': 'queued', 'error': None, 'local': False,
        'storage': 'wasabi' if S3_ON else 'local', 's3_key': None, 'size': None,
        'duration': None, 'gap': 0, 'preroll': 0,
    }
    pin_segments(clip)  # bad range -> ClipError -> 409, nothing saved
    save_clip(clip)
    submit(clip['id'], 'cut')
    return clip


def process_clip(cid, stage):
    clip = load_clip(cid)
    try:
        if stage == 'cut':
            update_clip(clip, status='cutting', error=None)
            run_cut(clip)
            if S3_ON:
                update_clip(clip, status='uploading', error=None)  # local download works already
                submit(cid, 'upload')
                return
        elif S3_ON:
            update_clip(clip, status='uploading', error=None)
            run_upload(clip)
        update_clip(clip, status='done', error=None, failed_stage=None)
    except Exception as e:  # noqa: BLE001 - recorded on the clip, never reported as success
        failed = 'upload' if clip.get('status') == 'uploading' else 'cut'
        if isinstance(e, ClipError):
            log.warning('clip %s %s failed: %s', cid, failed, e)
            msg = str(e)
        else:
            log.exception('clip %s %s crashed', cid, failed)
            msg = f'{type(e).__name__}: {e}'
        update_clip(clip, status='failed', error=msg, failed_stage=failed)


def work_dir(clip):
    return CLIPS / f'tmp-{clip["id"]}'


def pin_segments(clip):
    """Hard-link the clip's segments into its work dir right away, so they cannot roll out of
    the buffer (or be deleted by the muxer) while the job waits in the queue."""
    sdir = DVR / clip['stream'] / clip['session']
    segs, offset, dur, gap = plan_cut(read_segments(sdir), clip['t_in'], clip['t_out'])
    work = work_dir(clip)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        lines = ['ffconcat version 1.0']
        for s in segs:
            try:
                os.link(sdir / s.name, work / s.name)
            except FileNotFoundError:
                raise ClipError('ภาพช่วงต้นคลิปเพิ่งหลุดบัฟเฟอร์ เลื่อนจุด In ให้ใหม่ขึ้น')
            except OSError:
                shutil.copy2(sdir / s.name, work / s.name)
            lines += [f"file '{s.name}'", f'duration {s.dur:.6f}']
        (work / 'list.ffconcat').write_text('\n'.join(lines) + '\n')
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    clip['plan'] = {'offset': offset, 'dur': dur, 'gap': gap}


def cut_nice(clip):
    """A frame-accurate cut is x264 too, in this container: it always runs at the lowest priority, so a logo encoder
    (or anything live) that starts while a long cut is under way still gets the cores first and keeps real time. On an
    otherwise idle machine nice changes nothing: the cut is as fast as before."""
    return ['nice', '-n', '19'] if clip.get('accurate') else []


def run_cut(clip):
    work = work_dir(clip)
    if not (work / 'list.ffconcat').exists():  # retry: pin again from the current buffer
        pin_segments(clip)
    offset, dur, gap = clip['plan']['offset'], clip['plan']['dur'], clip['plan']['gap']
    try:
        out = work / 'out.mp4'
        # Never seek on the input side: the concat demuxer's seek over MPEG-TS overshoots to
        # the next segment (clip started ~1 s late in testing). Instead:
        #  accurate: decode from the first segment and drop frames before In (output -ss),
        #            costs at most one segment of extra decoding;
        #  fast:     no seek at all, start on the first segment's keyframe, so the clip may
        #            begin up to one segment before In but never after it.
        cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
               '-f', 'concat', '-i', str(work / 'list.ffconcat'), '-map', '0:v?', '-map', '0:a?']
        if clip['accurate']:
            preroll = 0.0
            # cfr: after a reconnect the first segment carries audio before its first video
            # keyframe; fill that hole with repeated frames so editing software sees a
            # constant frame rate instead of a variable one
            cmd += ['-ss', f'{offset:.3f}', '-t', f'{dur:.3f}', '-fps_mode', 'cfr',
                    '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac', '-b:a', '192k']
        else:
            preroll = offset
            cmd += ['-t', f'{offset + dur:.3f}', '-c', 'copy', '-avoid_negative_ts', 'make_zero']
        cmd += ['-movflags', '+faststart', str(out)]
        r = subprocess.run(cut_nice(clip) + cmd, capture_output=True, text=True, timeout=max(300, dur * 4))
        if r.returncode != 0:
            raise ClipError('ffmpeg ตัดคลิปไม่สำเร็จ: ' + (r.stderr.strip()[-400:] or f'exit {r.returncode}'))
        got, want = probe_duration(out), preroll + dur
        if abs(got - want) > 1.0:
            raise ClipError(f'ความยาวคลิปผิด ได้ {got:.1f} วินาที แต่ควรได้ {want:.1f} วินาที')
        out.replace(clip_path(clip['id'], 'mp4'))
        update_clip(clip, local=True, size=clip_path(clip['id'], 'mp4').stat().st_size,
                    duration=round(got, 2), gap=round(gap, 1), preroll=round(preroll, 2))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def probe_duration(path):
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                        '-of', 'default=nw=1:nk=1', str(path)], capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except ValueError:
        raise ClipError(f'อ่านความยาวคลิปไม่ได้: {r.stderr.strip()[-200:]}')


def s3_client():
    import boto3
    from botocore.config import Config
    return boto3.client(
        's3', endpoint_url=S3['ENDPOINT'], region_name=S3['REGION'] or 'us-east-1',
        aws_access_key_id=S3['ACCESS_KEY'], aws_secret_access_key=S3['SECRET_KEY'],
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                      connect_timeout=10, read_timeout=60,
                      retries={'max_attempts': 3, 'mode': 'standard'}))


def s3_key(clip):
    day = datetime.fromtimestamp(clip['t_in'], BKK).strftime('%Y/%m/%d')
    stem = re.sub(r'[^A-Za-z0-9ก-๙_-]+', '-', clip['name']).strip('-')[:80] or 'clip'
    prefix = S3['PREFIX'].strip('/')
    return '/'.join(p for p in (prefix, day, clip['stream'], f'{stem}-{clip["id"][:8]}.mp4') if p)


def run_upload(clip):
    path = clip_path(clip['id'], 'mp4')
    if not path.exists():
        raise ClipError('ไฟล์คลิปในเครื่องหายไปก่อนอัปโหลด ต้องตัดใหม่')
    size = path.stat().st_size
    key = s3_key(clip)
    c = s3_client()
    c.upload_file(str(path), S3['BUCKET'], key, ExtraArgs={'ContentType': 'video/mp4'})
    remote = c.head_object(Bucket=S3['BUCKET'], Key=key)['ContentLength']
    if remote != size:
        raise ClipError(f'ไฟล์บน Wasabi มีขนาด {remote} ไบต์ ไม่ตรงกับในเครื่อง {size} ไบต์')
    update_clip(clip, s3_key=key)


def content_disposition(name):
    fname = safe_filename(name) + '.mp4'
    ascii_name = fname.encode('ascii', 'replace').decode().replace('?', '_').replace('"', '_')
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(fname)}'


def presign(clip):
    return s3_client().generate_presigned_url(
        'get_object', ExpiresIn=3600,
        Params={'Bucket': S3['BUCKET'], 'Key': clip['s3_key'],
                'ResponseContentDisposition': content_disposition(clip['name'])})


def retry_clip(cid):
    # One step under LOCK: a second retry (double click, two editors) sees 'queued' and is refused,
    # so a clip never has two jobs. delete_clip relies on that: no job in RUNNING means none exists.
    with LOCK:
        clip = load_clip(cid)
        if clip.get('status') != 'failed':
            raise BadRequest('ลองใหม่ได้เฉพาะคลิปที่ล้มเหลว')
        if any(c == cid for c, _ in RUNNING):  # the failed job wrote its result but has not left RUNNING yet
            raise BadRequest('งานก่อนหน้ายังปิดไม่เสร็จ กดลองใหม่อีกครั้ง')
        # an mp4 only exists after the cut passed its length check, so never cut it again
        stage = 'upload' if has_local_file(clip) else 'cut'
        clip.update(status='queued', error=None, failed_stage=stage)
        _write_clip(clip)
        RUNNING.add((cid, stage))
    (CUT_POOL if stage == 'cut' else UPLOAD_POOL).submit(run_job, cid, stage)
    return clip


def delete_clip(cid, seen=None):
    """Remove a clip for good: the file on this server, its record and any leftover work dir.
    A copy that already reached Wasabi is left in the bucket; the reply names it, so nobody
    takes "deleted" to mean the archive copy is gone too. `seen` is what the page's row showed
    ({status, failed_stage, local}): lists are up to 10 s old (longer while the confirm is open),
    and a row someone else has since retried must not be deleted on the strength of the old row.
    Status alone is not enough: a failed cut retried into a good mp4 whose upload then fails is
    "failed" again, now holding the only copy."""
    if not CLIP_ID_RE.match(cid or ''):
        raise BadRequest('รหัสคลิปไม่ถูกต้อง')
    jp = clip_path(cid, 'json')
    with LOCK:  # one step against retry and the janitor: they write through update_clip, under this lock
        try:
            clip = json.loads(jp.read_text())
        except FileNotFoundError:
            raise BadRequest('ไม่พบคลิปนี้')
        except ValueError:
            clip = None  # a record nobody can read is exactly what someone wants out of the list
        if not isinstance(clip, dict):
            clip = {}
        if clip.get('status') in IN_PROGRESS or any(c == cid for c, _ in RUNNING):
            raise ClipError('คลิปนี้กำลังตัดหรืออัปโหลดอยู่ รอให้เสร็จหรือขึ้นว่าล้มเหลวก่อน แล้วค่อยลบ')
        cur = {'status': clip.get('status'), 'failed_stage': clip.get('failed_stage'), 'local': bool(clip.get('local'))}
        if seen and clip and any(cur[k] != v for k, v in seen.items() if k in cur):
            raise ClipError('สถานะของคลิปนี้เปลี่ยนไปแล้ว ดูรายการใหม่ก่อนลบ')
        kept, maybe = clip.get('s3_key') or None, None
        if not kept and clip.get('storage') == 'wasabi' and clip.get('failed_stage') == 'upload':
            try:
                maybe = s3_key(clip)  # an upload can land without being recorded (the check after it failed)
            except (KeyError, TypeError, ValueError):
                pass
        # the file first: if it cannot be removed the record stays, and the clip is still in the
        # list to try again, instead of an mp4 nobody can see filling the disk
        clip_path(cid, 'mp4').unlink(missing_ok=True)
        jp.unlink()
    shutil.rmtree(CLIPS / f'tmp-{cid}', ignore_errors=True)
    log.info('clip %s deleted (%r) wasabi=%r maybe=%r', cid, clip.get('name'), kept, maybe)
    reply = {'ok': True, 'wasabi_kept': kept}
    if maybe:
        reply['wasabi_maybe'] = maybe
    return reply


def stage_after_interruption(clip):
    return 'upload' if has_local_file(clip) else 'cut'


def recover_interrupted():
    """Jobs that were running when the app stopped: mark failed so nobody waits forever."""
    for clip in load_clips():
        if clip.get('status') in IN_PROGRESS:
            update_clip(clip, status='failed', failed_stage=stage_after_interruption(clip),
                        error='แอปรีสตาร์ทระหว่างทำงาน กด "ลองใหม่"')


# ---------- replay: send an ended round back out over RTMP, the way OBS plays a file ----------
# One ffmpeg per replay, -re -c copy: no re-encode (CPU ~10% of a core, same picture), one stage's
# bitrate on the VM's uplink. Copy can only start on a keyframe, so a range snaps to whole segments.
# A loop is one connection (-stream_loop): reconnecting would look like "stream ended" to YouTube.

REPLAYS = DATA / 'replay'        # <id>.json (never the stream key) + <id>/ hard links to the segments
REPLAY_MAX = int(os.environ.get('REPLAY_MAX', '2'))
REPLAY_MAX_HOURS = float(os.environ.get('REPLAY_MAX_HOURS', '12'))  # a forgotten loop stops itself
# hosts allowed although they resolve to a private address (an RTMP server on the office LAN)
REPLAY_ALLOW_HOSTS = {h.strip() for h in os.environ.get('REPLAY_ALLOW_HOSTS', '').split(',') if h.strip()}
REPLAY_FFMPEG = ['ffmpeg']       # test_replay.py swaps in a fake
REPLAY_STEADY = 30               # seconds of picture sent before a drop counts as a blip, not a refusal
REPLAY_RETRY_WAIT = 5
REPLAY_REWIND = 5                # resume this far before the last second handed to the network
REPLAY_FINAL = ('finished', 'stopped', 'failed')
REPLAY_LOCK = threading.Lock()   # guards REPLAY_RUN
REPLAY_RUN = {}                  # id -> {rec, dest, stop, proc, reason} while its thread runs
PROGRESS_RE = re.compile(r'^[a-z_0-9]+=\s*\S*$')   # ffmpeg -progress lines (values may be padded), mixed into stderr
RESTREAM_RUN = {}                # (stage, id) -> run, see the restream section


def dest_in_use(dest):
    """True while a replay or a restream is sending to this server + key. Callers hold their own
    lock; the two registries are only read here."""
    return (any(r['dest']['ident'] == dest['ident'] for r in list(REPLAY_RUN.values()))
            or any(r['dest']['ident'] == dest['ident'] for r in list(RESTREAM_RUN.values())))


def host_addrs(host):
    return {ai[4][0] for ai in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}


def rtmp_dest(server, key, resolve=True):
    """OBS-style Server + Stream key, checked -> what ffmpeg needs and what the page may show.
    rtmp(s) only, and the name must resolve to public addresses when checked: a web login must not
    be able to make the VM probe the docker network, the office LAN or a metadata address (the error
    text would tell what answers where). Checked again before every connection; it cannot stop a
    name that changes its answer between this check and ffmpeg's own lookup.
    The key never goes into the URL: ffmpeg cuts an RTMP URL's path+query at 1023 characters without
    a word (char path[1024] in rtmpproto.c) and TikTok's signed keys are longer. -rtmp_playpath has
    no such limit (4,000 characters arrived intact, 10 Nov 2026) and skips ffmpeg's ".mp4"/".flv"
    rewriting of the key; app = the server's whole path, as OBS sends it."""
    server, key = str(server or '').strip(), str(key or '').strip()
    m = re.match(r'^(rtmps?)://([A-Za-z0-9.-]+)(:\d{1,5})?(/[\x21-\x7e]*)?$', server)
    if not m:
        raise BadRequest('Server ต้องเป็น rtmp://… หรือ rtmps://… เช่น rtmps://a.rtmps.youtube.com:443/live2')
    if not re.fullmatch(r'[\x21-\x7e]{1,4096}', key):   # printable ASCII: no spaces, no control characters
        raise BadRequest('ใส่ Stream key (ตัวอักษรอังกฤษ ตัวเลข และสัญลักษณ์เท่านั้น ห้ามมีช่องว่าง ยาวไม่เกิน 4,096 ตัว)')
    host = m[2]
    if resolve and host not in REPLAY_ALLOW_HOSTS:
        try:
            addrs = host_addrs(host)
        except OSError:
            raise BadRequest(f'หาเครื่อง {host} ไม่เจอ ตรวจชื่อใน Server อีกครั้ง')
        if not addrs or any(not ipaddress.ip_address(a.split('%')[0]).is_global for a in addrs):
            raise BadRequest(f'{host} ไม่ใช่ที่อยู่บนอินเทอร์เน็ต ส่งออกได้เฉพาะปลายทางภายนอก')
    base, app = f'{m[1]}://{host}{m[3] or ""}', (m[4] or '').strip('/')
    expire = re.search(r'[?&]expire=(\d{10})(?:&|$)', key)   # TikTok signs an expiry into the key
    port = int(m[3][1:]) if m[3] else 443 if m[1] == 'rtmps' else 1935
    return {'url': f'{base}/{app}', 'app': app, 'key': key, 'shown': base, 'server': server,
            # one push per server+key: "HOST", "host." and the default port are the same server
            'ident': f'{m[1]}://{host.lower().rstrip(".")}:{port}/{app}/{key}',
            'expires': int(expire[1]) if expire else None}


def rtmp_out_args(dest):
    # ffmpeg 8 checks no TLS certificate unless told to (see cloud/rtmp/youtube.sh)
    tls = ['-tls_verify', '1'] if dest['url'].startswith('rtmps://') else []
    # no_duration_filesize: RTMP cannot seek, so without it every ending prints two warnings that
    # push the real cause out of the lines the operator gets to read
    return ['-f', 'flv', '-flvflags', 'no_duration_filesize', '-rtmp_app', dest['app'], '-rtmp_playpath', dest['key'],
            *tls, '-rw_timeout', '10000000', dest['url']]


REPEATED_RE = re.compile(r'^Error opening (in|out)put files?\b')   # ffmpeg says it three times; the first is the specific one


def tidy(line):
    """An ffmpeg log line for the page: "[tls @ 0x7f34...] IO error" -> "[tls] IO error"."""
    return re.sub(r'\[([^\]@]+?) @ 0x[0-9a-f]+\]', r'[\1]', line)


def redact(line, *secrets):
    """ffmpeg prints its URLs on most errors: the destination, and the MediaMTX login in rtsp://.
    Every string that reaches the log or the page goes through here, exception text included."""
    line = re.sub(r'[a-z][a-z0-9+.-]*://\S*', lambda m: '<ปลายทาง>' if m[0].startswith('rtmp') else '<ที่อยู่>', line)
    for secret in secrets:
        if secret and len(secret) >= 4:
            line = line.replace(secret, '***')
    return line


def replay_segments(segs, t_in=None, t_out=None):
    """Whole segments covering t_in..t_out of an ENDED round (None = that end of the round). A
    point past either end is clamped: the round will not grow, so "wait and retry" would lie."""
    if not segs:
        raise ClipError('รอบนี้ยังไม่มีภาพ')
    t_in = segs[0].start if t_in is None else max(t_in, segs[0].start)
    t_out = segs[-1].end if t_out is None else min(t_out, segs[-1].end)
    chosen = plan_cut(segs, t_in, t_out)[0]
    if sum(s.dur for s in chosen) < 1:
        raise ClipError('ช่วงที่เลือกสั้นเกินไป')
    return chosen


def stream_params(path):
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                        'stream=codec_type,codec_name,width,height,sample_rate,channels', '-of', 'json', str(path)],
                       capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise ClipError(f'อ่านไฟล์ {path.name} ไม่ได้: {r.stderr.strip()[-200:]}')
    return sorted(json.dumps(s, sort_keys=True) for s in json.loads(r.stdout).get('streams', []))


def replay_check_joins(d, segs):
    """dvr.sh continues a round when an encoder rejoins within RECONNECT_MIN, maybe a backup with
    other settings. Copy mode sends the first part's audio/video setup for the whole stream, so a
    different resolution or audio format after a join would play broken while the page says OK."""
    first = None
    for prev, s in zip([None] + segs[:-1], segs):
        if prev is not None and s.start <= prev.end + 1:
            continue
        p = stream_params(d / s.name)
        if first is None:
            first = p
        elif p != first:
            raise ClipError(f'เครื่องส่งต่อเข้ามาใหม่ตอน {fmt_time(s.start)} ด้วยภาพ/เสียงคนละแบบกับช่วงก่อน '
                            'ส่งรวดเดียวไม่ได้ ตั้ง In/Out แยกเป็นก่อนและหลังเวลานั้น')


def replay_index(segs, pos):
    """(index, start in seconds) of the segment that plays at `pos` seconds into the range."""
    acc = 0.0
    for i, s in enumerate(segs):
        if acc + s.dur > pos:
            return i, acc
        acc += s.dur
    return 0, 0.0


def replay_concat(segs, start, loop):
    """ffconcat for one pass from segment `start`: to the end of the range, or (loop) round to it
    again. A loop has no beginning, so starting it mid-range changes nothing on air."""
    order = segs[start:] + (segs[:start] if loop else [])
    lines = ['ffconcat version 1.0']
    for s in order:
        lines += [f"file '{s.name}'", f'duration {s.dur:.6f}']
    return '\n'.join(lines) + '\n'


def save_replay(rec):
    """Only the replay's own thread writes after creation (the janitor only after it is gone)."""
    tmp = REPLAYS / f'{rec["id"]}.json.tmp'
    tmp.write_text(json.dumps(rec, ensure_ascii=False))
    tmp.replace(REPLAYS / f'{rec["id"]}.json')


def update_replay(rec, **fields):
    rec.update(fields)
    save_replay(rec)


def load_replays():
    out = []
    for p in REPLAYS.glob('*.json'):
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError) as e:
            out.append({'id': p.stem, 'status': 'failed', 'created': 0, 'error': f'อ่านข้อมูล replay ไม่ได้: {e}'})
    return sorted(out, key=lambda r: r.get('created', 0), reverse=True)


RESTREAM_HOLDS_UPLINK = ('กำลังส่งเวทีสดออกหลายช่องอยู่ (Restream) เน็ตขาออกของเซิร์ฟเวอร์สงวนไว้ให้ไลฟ์จริง '
                         'เริ่ม Replay ได้เมื่อ Restream หยุดแล้ว')


def create_replay(body):
    stream, session = body.get('stream'), body.get('session')
    d = session_dir(stream, session)
    if RESTREAM_RUN:   # said first, before any probing; checked again under the lock below
        raise ClipError(RESTREAM_HOLDS_UPLINK)
    if time.time() - (d / 'index.m3u8').stat().st_mtime < LIVE_SECONDS:
        raise ClipError('รอบนี้ยังไลฟ์อยู่ replay ได้เมื่อเวทีจบแล้ว')
    try:
        t_in = None if body.get('t_in') is None else float(body['t_in'])
        t_out = None if body.get('t_out') is None else float(body['t_out'])
    except (TypeError, ValueError):
        raise BadRequest('t_in / t_out ต้องเป็นตัวเลขวินาที')
    stop_when_live = bool(body.get('stop_when_live', True))
    dest = rtmp_dest(body.get('server'), body.get('key'))
    segs = replay_segments(read_segments(d), t_in, t_out)
    if stop_when_live and ((mediamtx_paths() or {}).get(stream) or {}).get('ready'):
        raise ClipError(f'เวที {stream} ไลฟ์อยู่ตอนนี้ ถ้าติ๊ก "หยุดเองเมื่อเวทีนี้กลับมาไลฟ์" replay จะหยุดทันที '
                        'เอาติ๊กออกถ้าปลายทางนี้ไม่ใช่ช่องเดียวกับไลฟ์')
    replay_check_joins(d, segs)
    rid = uuid.uuid4().hex
    rec = {'id': rid, 'stream': stream, 'session': session, 't_in': segs[0].start, 't_out': segs[-1].end,
           'pass_seconds': round(sum(s.dur for s in segs), 3), 'loop': bool(body.get('loop')),
           'stop_when_live': stop_when_live, 'dest': dest['shown'],
           'status': 'starting', 'created': time.time(), 'run_started': None, 'run_from': 0.0,
           'streamed': 0.0, 'error': None, 'reason': None, 'ended': None}
    run = {'rec': rec, 'dest': dest, 'stop': threading.Event(), 'proc': None, 'reason': None}
    with REPLAY_LOCK:
        if RESTREAM_RUN:
            raise ClipError(RESTREAM_HOLDS_UPLINK)
        if len(REPLAY_RUN) >= REPLAY_MAX:
            raise ClipError(f'ส่ง replay พร้อมกันได้ไม่เกิน {REPLAY_MAX} ช่อง (แต่ละช่องใช้เน็ตขาออกเท่าบิตเรตเวที) หยุดอันเก่าก่อน')
        if dest_in_use(dest):
            raise ClipError('มีการส่งไป Server + Stream key นี้อยู่แล้ว สองตัวบนคีย์เดียวกันจะเตะกันเอง')
        REPLAY_RUN[rid] = run
    work, saved = REPLAYS / rid, False
    try:
        work.mkdir(parents=True)
        # hard links: the janitor may delete the round (keep_hours) while a loop is still on air
        for s in segs:
            try:
                os.link(d / s.name, work / s.name)
            except FileNotFoundError:
                raise ClipError('ภาพบางท่อนในช่วงนี้หลุดบัฟเฟอร์ไปแล้ว เลือกช่วงใหม่')
            except OSError:
                shutil.copy2(d / s.name, work / s.name)
        save_replay(rec)
        saved = True
        threading.Thread(target=run_replay, args=(rid, segs), daemon=True, name=f'replay-{rid[:8]}').start()
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        with REPLAY_LOCK:
            REPLAY_RUN.pop(rid, None)
        if saved:  # never leave a record saying "starting" that no thread will move on
            try:
                update_replay(rec, status='failed', ended=time.time(), error='เริ่ม replay ไม่ได้ ดู log ของ web')
            except OSError:
                pass
        raise
    return rec


def run_replay(rid, segs):
    run = REPLAY_RUN[rid]
    rec, work, pass_s = run['rec'], REPLAYS / rid, run['rec']['pass_seconds']
    pos, ok_once, quick = 0.0, False, 0   # pos: seconds into the range where this ffmpeg starts
    try:
        while not run['stop'].is_set():
            start, pos = replay_index(segs, pos)
            try:
                run['dest'] = rtmp_dest(run['dest']['server'], run['dest']['key'])   # the name must still be public
            except BadRequest as e:
                update_replay(rec, status='failed', error=str(e), run_started=None, ended=time.time())
                return
            (work / 'list.ffconcat').write_text(replay_concat(segs, start, rec['loop']))
            want = None if rec['loop'] else pass_s - pos
            loop = ['-stream_loop', '-1'] if rec['loop'] else []
            cmd = REPLAY_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2',
                                   *loop, '-re', '-f', 'concat', '-i', 'list.ffconcat', '-map', '0:v?',
                                   '-map', '0:a?', '-c', 'copy', *rtmp_out_args(run['dest'])]
            update_replay(rec, status='starting', run_started=None, run_from=pos)   # connecting
            proc = subprocess.Popen(cmd, cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, errors='replace')
            run['proc'] = proc
            if run['stop'].is_set():  # stop pressed while this ffmpeg was starting
                proc.terminate()
            tail = deque(maxlen=4)    # the cause is a few lines up: the last says only "I/O error"
            sent = 0.0                # seconds of the range ffmpeg has handed to the network
            for line in proc.stderr:
                line = line.strip()
                if PROGRESS_RE.match(line):
                    k, _, v = line.partition('=')
                    if k == 'out_time_us' and v.isdigit():
                        if not sent and int(v):
                            # progress comes only after the output opened: the RTMP server took
                            # the publish and picture is leaving. Not before: no "sending" on a hope.
                            update_replay(rec, status='streaming', error=None,
                                          run_started=time.time() - int(v) / 1e6)
                        sent = int(v) / 1e6
                    continue
                line = redact(line, run['dest']['key'])
                if line:
                    log.info('replay %s: %s', rid[:8], line[-300:])
                    if not REPEATED_RE.match(line):
                        tail.append(tidy(line)[-200:])
            rc = proc.wait()
            rec['streamed'] = round(rec['streamed'] + sent, 1)
            if run['stop'].is_set():
                break
            if want is not None and rc == 0 and sent >= want - 3:
                update_replay(rec, status='finished', run_started=None, ended=time.time())
                return
            # anything else is a drop: a loop never ends by itself; a pass that ended short did not finish
            if rc == 0:
                err = f'ffmpeg หยุดก่อนครบ (ส่งไป {sent:.0f} วิ)'
            else:
                err = ' / '.join(tail) or f'ffmpeg จบด้วยรหัส {rc}'
            ok_once = ok_once or sent > 0                     # the destination took this key once
            quick = 0 if sent >= REPLAY_STEADY else quick + 1
            if not ok_once or quick >= 3:
                hint = ('ส่งไม่ขึ้นตั้งแต่แรก: ตรวจ Server กับ Stream key และว่าปลายทางเปิดรับไลฟ์แล้ว'
                        if not ok_once else 'สายหลุดซ้ำ 3 ครั้งติด')
                update_replay(rec, status='failed', error=f'{hint} ({err})', run_started=None, ended=time.time())
                return
            nxt = pos + max(0.0, sent - REPLAY_REWIND)
            # one pass never wraps back to the start: at worst its last segment goes out again
            pos = nxt % pass_s if rec['loop'] else min(nxt, pass_s - segs[-1].dur)
            update_replay(rec, status='retrying', error=err, run_started=None)
            run['stop'].wait(REPLAY_RETRY_WAIT)
        update_replay(rec, status='stopped', reason=run['reason'], run_started=None, ended=time.time())
    except Exception as e:  # noqa: BLE001 - recorded on the replay, never left "streaming"
        log.exception('replay %s crashed', rid[:8])
        try:
            update_replay(rec, status='failed', error=f'{type(e).__name__}: {e}', run_started=None,
                          ended=time.time())
        except OSError:
            pass  # disk full: the janitor marks it failed once it can write again
    finally:
        proc = run.get('proc')
        if proc and proc.poll() is None:
            proc.kill()
        shutil.rmtree(work, ignore_errors=True)
        with REPLAY_LOCK:
            REPLAY_RUN.pop(rid, None)


def stop_replay(rid, reason='มีคนกดหยุด'):
    with REPLAY_LOCK:
        run = REPLAY_RUN.get(rid)
    if not run:
        raise BadRequest('replay นี้ไม่ได้ส่งอยู่แล้ว')
    run['reason'] = reason
    run['stop'].set()
    proc = run.get('proc')
    if proc and proc.poll() is None:
        proc.terminate()  # rtmp output: ffmpeg closes the stream cleanly; kill if it hangs
        threading.Timer(15, lambda: proc.poll() is None and proc.kill()).start()
    return run['rec']


def replay_watch_once(now=None):
    """Stops a replay that has been on air REPLAY_MAX_HOURS (a loop nobody remembered eats the
    VM's traffic allowance), and one whose stage is back on air (two feeds on one key fight)."""
    now = now or time.time()
    with REPLAY_LOCK:
        runs = [(rid, r['rec']) for rid, r in REPLAY_RUN.items() if not r['stop'].is_set()]
    for rid, rec in runs:
        on_air = rec['streamed'] + (now - rec['run_started'] if rec.get('run_started') else 0)
        if on_air > REPLAY_MAX_HOURS * 3600:
            try:
                stop_replay(rid, f'ส่งครบ {REPLAY_MAX_HOURS:g} ชม. หยุดให้เอง (ค่า REPLAY_MAX_HOURS)')
            except BadRequest:
                pass  # it ended by itself in between
    runs = [(rid, rec) for rid, rec in runs if rec['stop_when_live']]
    if not runs:
        return
    paths = mediamtx_paths()
    if paths is None:
        return  # cannot tell (a warning is already up): keep sending rather than guess
    for rid, rec in runs:
        if (paths.get(rec['stream']) or {}).get('ready'):
            try:
                stop_replay(rid, f'เวที {rec["stream"]} กลับมาไลฟ์ หยุด replay ให้เอง')
            except BadRequest:
                pass


def replay_watch_loop():
    while True:
        try:
            replay_watch_once()
        except Exception:  # noqa: BLE001
            log.exception('replay watch failed')
        time.sleep(5)


def recover_replays():
    """At startup nothing is sending: a record still 'streaming' died with the old process."""
    for rec in load_replays():
        if rec.get('status') not in REPLAY_FINAL:
            update_replay(rec, status='failed', run_started=None, ended=time.time(),
                          error='แอปรีสตาร์ทระหว่างส่ง replay กดเริ่มใหม่ (ใส่ Stream key อีกครั้ง)')
    for d in REPLAYS.glob('*'):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def janitor_replays(now):
    with REPLAY_LOCK:
        running = set(REPLAY_RUN)
    for rec in load_replays():
        p = REPLAYS / f'{rec["id"]}.json'
        if rec.get('status') in REPLAY_FINAL:   # finished replays stay listed for a day
            when = rec.get('ended') or rec.get('created') or (p.stat().st_mtime if p.exists() else now)
            if now - when > 24 * 3600:
                p.unlink(missing_ok=True)
        elif rec['id'] not in running and p.exists() and now - p.stat().st_mtime > 120:
            # its thread is gone without writing an end (disk was full): say so, never "sending"
            update_replay(rec, status='failed', run_started=None, ended=now,
                          error='replay หยุดกลางคันโดยไม่ได้บันทึกผล ดู log ของ web')


# ---------- restream: push a LIVE stage to up to RESTREAM_MAX platforms at once ----------
# One ffmpeg per destination, -c copy: no re-encode (about 11% of a core each, measured 10 Nov 2026).
# It reads the stage back from MediaMTX over SRT, like dvr.sh: that keeps the encoder's own audio/
# video timing. RTSP is only the fallback for an encoder whose messy timestamps make MediaMTX drop
# SRT readers (4 Nov 2026): through RTSP, MediaMTX re-times each track by itself and audio lands
# 40-240 ms late depending on B-frames (measured 10 Nov 2026), so it is never the first choice.
# Unlike replay, destinations AND their stream keys are saved on this server (0600):
# a live push has to survive an encoder reconnect and an app restart. So control needs RESTREAM_PIN
# on top of the web login, because that login is shared with every editor's machine.
#
# What this can know: the platform's ingest took the stream and bytes are leaving. It cannot know
# that the broadcast is public (Facebook needs "Go live", a YouTube event may not have started), so
# no status here says "on air".

RESTREAM = DATA / 'restream'       # <stage>.json: saved destinations with keys; <stage>.log: events
RESTREAM_PIN = os.environ.get('RESTREAM_PIN', '')
RESTREAM_MAX = int(os.environ.get('RESTREAM_MAX', '4'))     # pushes at once, all stages, replays included
RESTREAM_PER_STAGE = 4
RESTREAM_SOURCE = os.environ.get('RESTREAM_SOURCE', '')     # replaces the SRT read-back, {stage} = stage name
RESTREAM_FRESH = 6       # "sending" is shown only while bytes left within this many seconds
RESTREAM_STALL = 20      # no bytes leaving for this long: kill the ffmpeg, it will not recover by itself
RESTREAM_CONNECT = 30    # this long without the first picture leaving: kill it
RESTREAM_LAG_WINDOW = 60 # look at this much of a push at a time ...
RESTREAM_LAG_MAX = 5     # ... and kill it if it sent this many seconds less than real time (see watch)
RESTREAM_READ_ENDS = 3   # the SRT read ending this often within a minute, stage fine: read over RTSP
RESTREAM_WARN_AFTER = 30 # a channel that cannot hold a stream for this long goes into the yellow bar
RESTREAM_GIVEUP = 300    # a destination that had worked is retried for this long, then failed
RESTREAM_BACKOFF = (2, 5, 10, 20, 30)
RESTREAM_TICK = 2
RESTREAM_SAMPLE_GAP = 1  # between the two looks at a stage's byte counter when Start is pressed
RESTREAM_MIN_GAP = 0.3   # two looks closer than this cannot tell a moving counter from a still one
RESTREAM_LOCK = threading.RLock()  # guards RESTREAM_RUN, STAGE_FLOW, RS_LOG and the destination files
STAGE_FLOW = {}                    # stage -> {ready, flowing, bytes, tracks, t}, sampled by the watcher
FLOW_ASKED = [False]               # has MediaMTX answered the last time it was asked?
RS_LOG = {}                        # stage -> deque of the latest events (also appended to <stage>.log)
PIN_FAILS = []                     # times of wrong PINs (RESTREAM_LOCK)
RS_ON = ('connecting', 'streaming', 'retrying', 'waiting', 'stopping')
RTSP_NOTE = ('เครื่องส่งของเวทีมี timestamp ไม่เรียง จึงอ่านสัญญาณแบบสำรอง (RTSP): ภาพไม่ขาด '
             'แต่เสียงที่ปลายทางอาจช้ากว่าภาพ 0.04-0.24 วินาที ควรแก้ที่เครื่องส่ง')
# ---- a logo on the output, like StreamYard: one logo per stage, a tick per destination ----
# A destination without the tick is pushed with "-c copy" exactly as before. For the ticked ones the stage is encoded
# ONCE (x264: ~1.9 of the VM's 4 cores at 1080p25 veryfast, measured) by one encoder per stage into a short rolling HLS
# on tmpfs, and each ticked destination's own push reads that instead of the stage - so every per-destination rule
# (start, stop, reconnect, stall, the platform hooks) is the code that runs without a logo. A ticked destination has
# no other input: when the logo cannot be drawn it stops and says so, it never goes out without it.
LOGOS = DATA / 'logos'             # <stage>.png as uploaded, .json {corner, size, sha256, ...}, .preview.png (ffmpeg's own render)
LOGO_TMP = Path(os.environ.get('LOGO_TMP') or ('/dev/shm/live-clip-logo' if os.path.isdir('/dev/shm')
                                               else os.path.join(tempfile.gettempdir(), 'live-clip-logo')))
LOGO_MAX_STAGES = int(os.environ.get('LOGO_MAX_STAGES') or 1)   # stages encoded at once: the CPU's limit, not a taste
LOGO_PRESET = os.environ.get('LOGO_PRESET') or 'veryfast'        # superfast: ~1.3 cores, a softer picture
LOGO_KBPS = int(os.environ.get('LOGO_KBPS') or 6000)
LOGO_SEG, LOGO_LIST, LOGO_MIN_SEGS = 2, 6, 3   # s per segment; segments listed; listed before a push may read (it starts 3 back)
LOGO_CONNECT = 30                  # the feed not readable this long after the encoder started: kill it
LOGO_CALM = 600                    # a feed steady this long clears the "encoder restarted" bar
LOGO_MAX_BYTES, LOGO_MAX_PX = 1 << 20, 2048
LOGO_CORNERS = {'tl': 'บนซ้าย', 'tr': 'บนขวา', 'bl': 'ล่างซ้าย', 'br': 'ล่างขวา'}
LOGO_SIZE = (4, 30)                # % of the picture's width
LOGO_FFMPEG = ['ffmpeg']           # test_logo.py swaps in a fake
LOGO_BUILTIN = HERE / 'logo-thestandard.png'   # THE STANDARD's logo, in the image: one click instead of an upload
LOGO_RUN = {}                      # stage -> its logo encoder (RESTREAM_LOCK)
LOGO_LIVE = {}                     # stage -> (when, jpeg): the last frame of the feed grabbed for the page (LOCK)
# ---- the continuous canvas of the logo channels (LOGO_CANVAS=1; docs/continuous-canvas-plan.md, measured on ffmpeg 9.1) ----
# The ticked pushes then read out.m3u8, which this process writes piece by piece: the encoder's segments while the stage
# delivers, the frozen last frame ("hold") and then a slate with the stage's logo while it does not. Every piece is re-timed
# onto ONE continuous timeline (canvas_publish), so a push reads one unbroken stream and its platform connection outlives
# the stage dropping, a re-pull, a resolution change or the encoder dying. The encoder is now an "instance": started, cut
# and replaced without the pushes noticing. Off (0): run_logo exactly as before.
LOGO_CANVAS = os.environ.get('LOGO_CANVAS') == '1'
LOGO_FPS = os.environ.get('LOGO_FPS') or ''     # the canvas's frame rate; empty = from the stage (canvas_fps)
LOGO_FFPROBE = ['ffprobe']                       # test_canvas.py swaps in a fake
LOGO_SLATE = HERE / 'slate.png'                 # the picture under the logo while the stage has none (our own file)
CANVAS_W, CANVAS_H = 1920, 1080
CANVAS_TICK = 0.25
# A push reads out.m3u8 from 3 pieces back at real time from the moment it connects, whatever the canvas does after: what
# keeps it smooth is the published edge never falling much below where it stood then (measured end to end: an edge left
# to swing +6 s .. -2.7 s ran a push dry 50 times in 18 min). So every piece - live or filler - goes out only while the
# edge is less than CANVAS_LEAD ahead of real time (real time for the canvas starts at its first feed), and the rule's
# thresholds are relative to that lead (docs/canvas/tick_sim.py: every push's margin >= 1 s in every scenario). The level
# itself changes no push's margin, only the swing does.
CANVAS_LEAD = float(os.environ.get('CANVAS_LEAD') or 3)
CANVAS_LATE = 1.5          # an instance this far under the lead is cut: its source's picture or sound stopped (M8)
CANVAS_AHEAD = 10          # an instance with more than this many seconds waiting is cut (a burst): its delay would only grow
CANVAS_HOLD = float(os.environ.get('CANVAS_HOLD_S') or 8)   # the frozen last frame at most this long, then the slate
CANVAS_HOLD_WAIT = -1.5    # a hold not rendered by this far under the lead: the slate goes out instead (never a gap)
CANVAS_LIST, CANVAS_KEEP = 12, 16   # pieces listed in out.m3u8 / kept on disk
CANVAS_STUCK = 4           # the published edge this far under the lead: the canvas itself is stuck (its rule keeps it there)
CANVAS_T0 = 10.0           # where the output timeline starts (s). ponytail: 33-bit MPEG-TS wraps it at ~26.5 h; YouTube ends a live at 12 h
CANVAS_LATE_BAR = 3        # late cuts within 10 minutes that put it in the yellow bar
CANVAS_SLOW = 60           # an instance under 0.98x for this long: the yellow bar
CANVAS_SLATE_BAR = 60      # the slate on air this long: the yellow bar (a new alert every RECONNECT_MIN after that)
CANVAS_RESLATE_RETRY = 10      # LOGO_GFX: s before a slate that could not be drawn again with the new graphics is tried once more
CANVAS_SHOWN = {'live': 'ภาพสด', 'hold': 'ภาพค้าง', 'slate': 'ภาพพัก "รอสัญญาณ"'}
# ---- graphics over the picture, changed while on air (LOGO_GFX=1; docs/gfx/loop_overlay.py, measured on ffmpeg 9.1) ----
# Like StreamYard's overlays: beside its logo a stage keeps a few full-frame PNGs (1920x1080, transparent), each with a
# tick. What is ticked, and the logo on top, is drawn by ffmpeg into ONE transparent 1920x1080 picture when it is saved
# (gfx_build), and the encoder draws that one picture over the stage's: on air it is one overlay, however many graphics.
# The encoder opens that picture again GFX_RATE times a second (image2 -loop 1), so a save reaches the output within seconds
# and neither the encoder nor a push restarts. What it opens is the picture's raw twin (gfx_raw), not the PNG: nothing to
# decode, nothing to convert. Off (0): one logo per stage, fixed while it is on air, exactly as before.
LOGO_GFX = os.environ.get('LOGO_GFX') == '1'
GFX = LOGOS / 'gfx'                # <stage>.json {layers, sha256, raw}, <stage>.png (the drawn picture), <stage>.yuva (the encoder's), <stage>.<id>.png + .thumb.png
GFX_MAX_LAYERS, GFX_MAX_BYTES, GFX_MAX_PX = 8, 8 << 20, 3840
# Times a second the encoder opens the picture again. ffmpeg reads ~15 of them ahead (and 9.1 has no input option to
# shorten that), so a save reaches the encoder's output 15/GFX_RATE s later - measured 7.5 s at 2, 2.8 s at 5, 1.4 s at
# 10, 0.7 s at 25.
# Read as a PNG, every one of those was inflated and converted to YUV again: on the VM (25 Dec 2026, 1080p50, ultrafast)
# the encoder took 2.10 cores against the corner logo's 1.19 - 0.57 of the difference for the reads, 0.31 for laying a
# whole frame over a whole frame. So the picture has a raw twin, already yuva420p in BT.709 limited range (what the
# encoder's own scale made of the PNG on a BT.709 stage: luma byte-identical, chroma within rounding), read as it is:
# 1.59 cores, and 1.65 at 10 reads a second.
GFX_RATE = 5
GFX_RAW_BYTES = CANVAS_W * CANVAS_H * 5 // 2      # yuva420p: Y, U/4, V/4, A
GFX_RAW_VF = 'scale=out_color_matrix=bt709:out_range=tv,format=yuva420p'
GFX_RAW_TAG = 'setparams=colorspace=bt709:range=tv'    # a raw file says nothing about itself: without this the stage's scale guesses
GFX_SIZE = (3, 100)                # a placed graphic's width, % of the frame's (one that is not placed fills the frame)
GFX_SAVE = threading.Lock()        # one save (logo or graphic) at a time: each reads the list, draws, then writes it back
GFX_REV = {}                       # stage -> a number that moves with every save: the canvas redraws its slate (RESTREAM_LOCK)


def check_pin(body):
    """The second secret. Unset = the whole feature is off: with saved keys, "start" alone would
    put a stage on the public channels for anyone holding the shared web login. No lockout on wrong
    tries: a lockout would let any editor keep the operator from pressing Stop. Guessing is made
    loud instead, and check_config insists on a PIN long enough that guessing is pointless."""
    if not RESTREAM_PIN:
        raise Forbidden('Restream ปิดอยู่: ตั้ง RESTREAM_PIN (12 ตัวขึ้นไป) ใน .env ของเซิร์ฟเวอร์ก่อน')
    if hmac.compare_digest(str(body.get('pin') or '').encode(), RESTREAM_PIN.encode()):
        return
    now = time.time()
    with RESTREAM_LOCK:
        PIN_FAILS[:] = [t for t in PIN_FAILS if now - t < 600] + [now]
        n = len(PIN_FAILS)
    log.warning('restream: wrong PIN (%d in the last 10 minutes)', n)
    if n >= 5:
        set_warning('rspin', f'มีการใส่ PIN ของ Restream ผิด {n} ครั้งใน 10 นาที (ล่าสุด {fmt_time(now)})')
    raise Forbidden('PIN ไม่ถูกต้อง')


def restream_file(stage):
    if not NAME_RE.match(stage or ''):
        raise BadRequest('ชื่อเวทีไม่ถูกต้อง')
    return RESTREAM / f'{stage}.json'


def load_dests(stage):
    try:
        return json.loads(restream_file(stage).read_text())
    except FileNotFoundError:
        return []   # a corrupt file raises instead: loud, never "no destinations"


def save_dests(stage, dests):
    RESTREAM.mkdir(parents=True, exist_ok=True)
    p = restream_file(stage)
    tmp = p.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # holds stream keys
    with os.fdopen(fd, 'w') as f:
        f.write(json.dumps(dests, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def set_dest(stage, did, **fields):
    """The file is the only copy of a destination: every change loads, edits one and saves, under
    the lock, so one destination's write can never put back another's older state."""
    with RESTREAM_LOCK:
        dests = load_dests(stage)
        for d in dests:
            if d['id'] == did:
                d.update(fields)
                save_dests(stage, dests)
                return d
    return None


def rs_event(stage, name, text):
    """One line per thing that happened to a destination: the page shows the latest, the file keeps
    them, so "Facebook was down this afternoon" has an answer after the fact."""
    line = {'at': time.time(), 'dest': name, 'text': text}
    with RESTREAM_LOCK:
        rs_log(stage)   # first use after a restart: read what the file already holds
        RS_LOG[stage].append(line)
        try:
            with (RESTREAM / f'{stage}.log').open('a') as f:
                f.write(json.dumps(line, ensure_ascii=False) + '\n')
        except OSError:
            log.exception('restream: could not write the event log of %s', stage)
    log.info('restream %s/%s: %s', stage, name, text)


def rs_log(stage):
    with RESTREAM_LOCK:
        if stage not in RS_LOG:
            RS_LOG[stage] = deque(maxlen=40)
            try:
                for raw in (RESTREAM / f'{stage}.log').read_text().splitlines()[-40:]:
                    RS_LOG[stage].append(json.loads(raw))
            except (OSError, ValueError):
                pass   # no log yet, or a torn last line: the live events still show
        return list(RS_LOG[stage])[-30:]


def dest_view(stage, d, now=None):
    """What the page gets: never the key (its last 4 characters tell two YouTube slots apart)."""
    now = now or time.time()
    key = d.get('key') or ''
    expire = re.search(r'[?&]expire=(\d{10})(?:&|$)', key)
    api, fb = d.get('kind') in API_KINDS, d.get('kind') == 'fbapi'
    now_on = (FB_PAGE if fb else YT_CHANNEL).get('id')
    other = api and now_on and now_on != d.get('channel')
    server = (f'{"Facebook" if fb else "YouTube"} API ({d.get("channel_title") or d.get("channel")})'
              + (f' · ไม่ใช่{"เพจ" if fb else "ช่อง"}ที่เชื่อมอยู่ตอนนี้' if other else '') if api else d.get('server'))
    made = (d.get('fb_live' if fb else 'yt_broadcast') or {}) if api else {}
    v = {'id': d['id'], 'name': d.get('name'), 'server': server, 'has_key': bool(key) or api,
         'kind': d.get('kind') or 'rtmp', 'privacy': d.get('privacy') if api else None, 'title': d.get('title') if api else None,
         'broadcast': made.get('id'), 'link': (made.get('link') if fb else f'https://youtu.be/{made["id"]}') if made.get('id') else None,
         'held': bool(fb and made.get('held')),   # a public destination's live still a preview (a set's backstage)
         'logo': bool(d.get('logo')), 'logo_on': False,   # the saved tick / what the push on air is really carrying
         'channel': d.get('channel_title') if api else None,
         'key_tail': key[-4:] if len(key) >= 12 else '', 'key_saved_at': d.get('key_saved_at'),
         'key_expires': int(expire[1]) if expire else None, 'armed': bool(d.get('armed')),
         'status': 'off', 'text': None, 'note': None, 'since': None, 'kbps': None, 'retries': 0,
         'air': 0, 'at': None, 'by': None, 'idle': None, 'down_since': None}
    run = RESTREAM_RUN.get((stage, d['id']))
    if run:
        status, text = run['status'], run['text']
        idle = now - run['advance_at'] if run['advance_at'] else None
        if status == 'streaming' and idle is not None and idle > RESTREAM_FRESH:
            # derived when read, so a wrong transition cannot keep a dead push looking alive
            status, text = 'stalled', f'ไม่มีข้อมูลออกไปปลายทางมา {idle:.0f} วินาทีแล้ว'
        note = run['note']
        if run['via'] == 'rtsp':
            note = RTSP_NOTE + ((' · ' + note) if note else '')
        if run['ts_warn'] > 25:
            note = ((note + ' · ') if note else '') + (f'timestamp ของเครื่องส่งไม่เรียง {run["ts_warn"]} ครั้งในการเชื่อมต่อนี้ '
                                                       'ภาพที่ปลายทางอาจกระตุก')
        v.update(status=status, text=text, note=note, retries=run['retries'], down_since=run['down_since'],
                 logo_on=bool(run.get('logo')),
                 since=run['advance_at'] if status == 'stalled' else run['since'],
                 kbps=run['kbps'] if status == 'streaming' else None,
                 air=round(run['air'] + run['sent'], 1), idle=round(idle, 1) if idle is not None else None)
        c = LOGO_RUN.get(stage) if run.get('logo') else None
        if c and c.get('canvas') and c['shown']:
            v['canvas'] = {'shown': c['shown'], 'since': c['shown_since']}     # live / hold / slate, and since when
    elif d.get('armed'):
        # the file says armed but no thread is: its end could not be written (disk full)
        v.update(status='failed', by='system',
                 text='ตัวส่งหยุดไปโดยไม่ได้บันทึกสาเหตุ ดู log ของ web แล้วกดเริ่มใหม่')
    elif d.get('last'):
        last = d['last']
        v.update(status=last.get('status') or 'off', text=last.get('text'), at=last.get('at'),
                 air=last.get('air') or 0, by=last.get('by'))
    return v


def restream_state(names):
    now = time.time()
    stages, bad, warn = {}, {}, {}
    files = {f.stem for f in RESTREAM.glob('*.json')} if RESTREAM.exists() else set()
    files |= {f.stem for f in LOGOS.glob('*.json')} if LOGOS.exists() else set()
    files |= gfx_stages() if LOGO_GFX else set()
    try:
        shows, show_error = load_shows(), None
        files |= {x.get('stage') for x in shows if isinstance(x.get('stage'), str)}
    except (OSError, ValueError) as e:
        shows, show_error = [], f'อ่านไฟล์ชุดไลฟ์ไม่ได้: {type(e).__name__}: {e}'
    for stage in sorted(set(names) | files):
        if not NAME_RE.match(stage):
            continue
        try:
            with RESTREAM_LOCK:
                views = [dest_view(stage, d, now) for d in load_dests(stage)]
            error = None
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            # never "no destinations": say so, and keep the rows (and Stop buttons) of what is still running
            error = bad[f'restream:{stage}'] = f'อ่านรายการปลายทาง Restream ของ {stage} ไม่ได้: {type(e).__name__}: {e}'
            with RESTREAM_LOCK:
                views = [dest_view(stage, {'id': r['id'], 'name': r['name'], 'armed': True}, now)
                         for (st, _), r in list(RESTREAM_RUN.items()) if st == stage]
        stages[stage] = {'dests': views, 'log': rs_log(stage), 'error': error,
                         'hook': youtube_state(YOUTUBE, stage, now) is not None,
                         'shows': [show_view(x, views, now) for x in shows if x.get('stage') == stage],
                         'logo': logo_view(stage), **({'gfx': gfx_view(stage)} if LOGO_GFX else {})}
        for v in views:
            # the yellow bar on every editor's page: nobody watches this card during a show
            head = f'Restream {stage} → {v["name"]}: '
            age = now - v['since'] if v['since'] else 0
            if v['status'] == 'failed' or (v['status'] == 'stopped' and v['by'] == 'system'):
                if now - (v['at'] or now) < 12 * 3600:
                    # a key of its own: the end must APPEAR in the bar to be sent outside the page, and it
                    # usually follows "ส่งไม่นิ่ง…" on the same destination, which would otherwise hide it
                    warn[f'rs:{stage}:{v["id"]}:end'] = head + ('ล้มเหลว ' if v['status'] == 'failed' else 'ระบบหยุดส่งเอง ') + (v['text'] or '')
            elif (v['down_since'] and now - v['down_since'] > RESTREAM_WARN_AFTER
                  and v['status'] in ('retrying', 'connecting', 'streaming')):
                # "since" restarts on every reconnect, so a flapping channel would never get here by its age
                warn[f'rs:{stage}:{v["id"]}'] = head + f'ส่งไม่นิ่งมาตั้งแต่ {fmt_time(v["down_since"])} ' + (v['text'] or '')
            elif v['status'] == 'stalled' or (v['status'] == 'waiting' and age > 60):
                warn[f'rs:{stage}:{v["id"]}'] = head + (v['text'] or v['status'])
    sync_warnings('restream:', bad)
    sync_warnings('rs:', warn)
    with RESTREAM_LOCK:
        if PIN_FAILS and now - PIN_FAILS[-1] > 600:
            PIN_FAILS.clear()
            set_warning('rspin', None)
        running = len(RESTREAM_RUN)
    return {'enabled': bool(RESTREAM_PIN), 'max': RESTREAM_MAX, 'per_stage': RESTREAM_PER_STAGE, 'logo_max': LOGO_MAX_STAGES,
            'canvas': LOGO_CANVAS, 'gfx': LOGO_GFX, 'gfx_max': GFX_MAX_LAYERS, 'gfx_max_mb': GFX_MAX_BYTES >> 20,
            'window_min': RECONNECT_MIN, 'running': running, 'stages': stages, 'show_error': show_error,
            'show_max': SHOW_MAX, 'show_wait_min': SHOW_WAIT // 60}


def save_restream_dest(stage, body):
    name = re.sub(r'[\x00-\x1f\x7f]', '', str(body.get('name') or '')).strip()[:60]
    if not name:
        raise BadRequest('ตั้งชื่อปลายทาง เช่น YouTube public')
    did = body.get('id') or None
    if body.get('kind') == 'ytapi':
        return save_ytapi_dest(stage, did, name, body)
    if body.get('kind') == 'fbapi':
        return save_fbapi_dest(stage, did, name, body)
    server = str(body.get('server') or '').strip()
    new_key = str(body.get('key') or '').strip()
    with RESTREAM_LOCK:
        cur = next((d for d in load_dests(stage) if d['id'] == did), None) if did else None
    if did and not cur:
        raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
    if cur and cur.get('kind') in API_KINDS:
        raise BadRequest('ปลายทางนี้เป็นแบบสร้างไลฟ์ผ่าน API เปลี่ยนชนิดไม่ได้ ลบแล้วเพิ่มใหม่')
    if cur and not new_key and server.rstrip('/') != str(cur.get('server') or '').rstrip('/'):
        # ffmpeg sends the key in the clear to whatever host "server" names: keeping the saved key
        # while pointing the destination elsewhere would hand the key to that host
        raise BadRequest('เปลี่ยน Server ต้องใส่ Stream key ใหม่ด้วย')
    key = new_key or (cur or {}).get('key', '')
    rtmp_dest(server, key)   # refuses a bad server/key before anything is saved (DNS: outside the lock)
    with RESTREAM_LOCK:
        dests = load_dests(stage)
        rec = next((d for d in dests if d['id'] == did), None) if did else None
        if did and not rec:
            raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
        if rec and (stage, did) in RESTREAM_RUN:
            raise ClipError('ปลายทางนี้กำลังส่งอยู่ หยุดก่อนแล้วค่อยแก้')
        if not rec:
            if len(dests) >= RESTREAM_PER_STAGE:
                raise ClipError(f'เวทีหนึ่งมีปลายทางได้ไม่เกิน {RESTREAM_PER_STAGE} ช่อง ลบอันที่ไม่ใช้ก่อน')
            rec = {'id': uuid.uuid4().hex, 'armed': False, 'armed_at': None, 'proven': False, 'last': None}
            dests.append(rec)
        if new_key or 'key_saved_at' not in rec:
            rec['key_saved_at'] = time.time()
        rec.update(name=name, server=server, key=key)
        if 'logo' in body:      # (only when the page sent it: a tab from before this existed cannot untick it)
            rec['logo'] = bool(body['logo'])
        save_dests(stage, dests)
        rs_event(stage, name, 'บันทึกปลายทาง' + (' พร้อม key ใหม่' if new_key else ''))
        return dest_view(stage, rec)


def save_ytapi_dest(stage, did, name, body):
    """A destination that makes its own broadcast on the connected channel: no server, no key here."""
    try:
        connected = bool(yt_files())
    except (OSError, ValueError) as e:
        raise ClipError(f'อ่านไฟล์ youtube-api ไม่ได้ ({type(e).__name__})')
    if not connected:
        raise BadRequest('ยังไม่ได้เชื่อมช่อง YouTube กับเซิร์ฟเวอร์ ใช้ปลายทางแบบใส่ Stream key แทน')
    privacy = str(body.get('privacy') or 'private')
    if privacy not in yt_privacies():
        raise BadRequest('การมองเห็นต้องเป็น ' + ' หรือ '.join(yt_privacies())
                         + ('' if YT_PUBLIC else ' (Public เปิดได้เฉพาะเมื่อผู้ดูแลตั้ง YOUTUBE_API_PUBLIC=1 บนเซิร์ฟเวอร์)'))
    title = re.sub(r'[<>\x00-\x1f\x7f]', '', str(body.get('title') or '')).strip()[:100]
    channel = None
    if not did:
        try:
            channel = (yt_channel(), YT_CHANNEL.get('title'))   # outside the lock: a network call
        except YTError as e:
            raise ClipError(f'ถามช่อง YouTube ที่เชื่อมไว้ไม่ได้ จึงยังไม่บันทึก: {e}')
    with RESTREAM_LOCK:
        dests = load_dests(stage)
        rec = next((d for d in dests if d['id'] == did), None) if did else None
        if did and not rec:
            raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
        if rec and rec.get('kind') != 'ytapi':
            raise BadRequest('ปลายทางนี้เป็นอีกชนิดหนึ่ง เปลี่ยนชนิดไม่ได้ ลบแล้วเพิ่มใหม่')
        if rec and (stage, did) in RESTREAM_RUN:
            raise ClipError('ปลายทางนี้กำลังส่งอยู่ หยุดก่อนแล้วค่อยแก้')
        if not rec:
            if len(dests) >= RESTREAM_PER_STAGE:
                raise ClipError(f'เวทีหนึ่งมีปลายทางได้ไม่เกิน {RESTREAM_PER_STAGE} ช่อง ลบอันที่ไม่ใช้ก่อน')
            # its channel is fixed for good: every later call checks the token is still for it
            rec = {'id': uuid.uuid4().hex, 'kind': 'ytapi', 'armed': False, 'armed_at': None, 'proven': False, 'last': None,
                   'channel': channel[0], 'channel_title': channel[1]}
            dests.append(rec)
        rec.update(name=name, privacy=privacy, title=title)
        if 'logo' in body:
            rec['logo'] = bool(body['logo'])
        save_dests(stage, dests)
        rs_event(stage, name, f'บันทึกปลายทางแบบสร้างไลฟ์เอง ({privacy})')
        return dest_view(stage, rec)


def tick_logo(stage, did, on):
    """A destination's "put the logo on" tick and nothing else: save_restream_dest writes the name, the privacy and the
    title it is sent too, and /live only knows them from a state that is seconds old. Fixed while it sends, like the rest."""
    if not isinstance(on, bool):
        raise BadRequest('คำสั่งติ๊กโลโก้ไม่ถูกต้อง')
    with RESTREAM_LOCK:
        if (stage, did) in RESTREAM_RUN:
            raise ClipError('ปลายทางนี้กำลังส่งอยู่ หยุดก่อนแล้วค่อยแก้')
        d = set_dest(stage, did, logo=on)
        if not d:
            raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
        rs_event(stage, d.get('name'), 'ติ๊กใส่โลโก้ให้ช่องนี้' if on else 'เอาติ๊กใส่โลโก้ออกจากช่องนี้')
        return dest_view(stage, d)


def delete_restream_dest(stage, did):
    with RESTREAM_LOCK:
        if (stage, did) in RESTREAM_RUN:
            raise ClipError('ปลายทางนี้กำลังส่งอยู่ หยุดก่อนแล้วค่อยลบ')
        dests = load_dests(stage)
        gone = [d for d in dests if d['id'] == did]
        if not gone:
            raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
        d = gone[0]
        left = d.get('kind') == 'ytapi' and (d.get('yt_broadcast') or d.get('yt_pending') or d.get('yt_stream'))
        if left:
            # its broadcast still to end, a lost insert, its stream key: the repair settles them from the orphan
            # list. Written before the destination goes, so a crash in between keeps both, never neither.
            keep = {k: d.get(k) for k in ('id', 'name', 'channel', 'channel_title', 'yt_broadcast', 'yt_pending', 'yt_stream')}
            yt_save_orphans([x for x in yt_load_orphans() if x['id'] != did]
                            + [{**keep, 'stage': stage, 'orphan': True, 'at': time.time()}])
        fb_left = d.get('kind') == 'fbapi' and d.get('fb_live')
        if fb_left:
            keep = {k: d.get(k) for k in ('id', 'name', 'channel', 'channel_title', 'fb_live')}
            fb_save_orphans([x for x in fb_load_orphans() if x['id'] != did]
                            + [{**keep, 'stage': stage, 'orphan': True, 'at': time.time()}])
        save_dests(stage, [x for x in dests if x['id'] != did])
        rs_event(stage, d.get('name'), 'ลบปลายทาง')
    if left:
        threading.Thread(target=repair_ytapi, daemon=True, name='ytapi-repair').start()
    if fb_left:
        threading.Thread(target=repair_fbapi, daemon=True, name='fbapi-repair').start()


def sample_stages():
    """Which stages deliver: path there AND its byte counter moved since the last look. "Ready"
    alone lies: an encoder can hold the connection and send nothing (20 minutes on 4 Nov 2026).
    Three answers, never two: True, False, or None when MediaMTX cannot be asked or does not say -
    unknown starts nothing, stops nothing, and is never worded as "no signal"."""
    paths = mediamtx_paths()
    now = time.time()
    with RESTREAM_LOCK:
        FLOW_ASKED[0] = paths is not None
        if paths is None:
            for flow in STAGE_FLOW.values():
                flow.update(ready=None, flowing=None)
            return
        for name in set(STAGE_FLOW) - set(paths):
            STAGE_FLOW[name] = {'ready': False, 'flowing': False, 'bytes': None, 'tracks': None, 't': now}
        for name, item in paths.items():
            prev = STAGE_FLOW.get(name) or {}
            if prev.get('t') and now - prev['t'] < RESTREAM_MIN_GAP and prev.get('ready') is not None:
                continue
            ready = item.get('available', item.get('ready'))       # v1.21 renamed the fields
            got = item.get('inboundBytes', item.get('bytesReceived'))
            if ready is None or (ready and got is None):
                flowing = None
            else:
                flowing = None if prev.get('bytes') is None else bool(ready) and got > prev['bytes']
                if not ready:
                    flowing = False
            STAGE_FLOW[name] = {'ready': None if ready is None else bool(ready), 'flowing': flowing,
                                'bytes': got if ready else None, 'tracks': item.get('tracks'), 't': now}


def stage_flow(stage):
    with RESTREAM_LOCK:
        if stage in STAGE_FLOW:
            return dict(STAGE_FLOW[stage])
        # not listed by MediaMTX = no signal, but only if MediaMTX has actually been asked
        known = False if FLOW_ASKED[0] else None
        return {'ready': known, 'flowing': known, 'bytes': None, 'tracks': None}


def restream_input(stage, via='srt'):
    """ffmpeg input arguments for reading a stage back from MediaMTX (same login as the API)."""
    user, pw = quote(MEDIAMTX_API_USER, safe=''), quote(MEDIAMTX_API_PASS, safe='')
    host = urlparse(MEDIAMTX_API).hostname
    if via == 'rtsp':
        src = f'rtsp://{user}:{pw}@{host}:8554/{stage}'
    elif RESTREAM_SOURCE:
        src = RESTREAM_SOURCE.replace('{stage}', stage)
    else:
        # latency=1 s (libsrt's default is 120 ms): a packet late by more than that is dropped, not waited for.
        # 8 Dec 2026, a push to YouTube: "RCV-DROPPED 5 packet(s)" then "Packet corrupt" - a broken picture on air
        # from a moment's stall inside this machine. A restream can afford the second; a broken frame it cannot.
        src = f'srt://{host}:8890?streamid=read:{stage}:{MEDIAMTX_API_USER}:{MEDIAMTX_API_PASS}&latency={SRT_LATENCY_US}'
    # -timeout is the socket timeout only for RTSP (for rtmp it would mean "listen"); elsewhere rw_timeout
    opts = ['-rtsp_transport', 'tcp', '-timeout', '10000000'] if src.startswith('rtsp') else ['-rw_timeout', '10000000']
    return [*opts, '-i', src]


def yt_placeholder(d):
    """An API destination's server and key exist only once its live does (in run_push)."""
    return {'url': '', 'app': '', 'key': '', 'shown': 'Facebook API' if d.get('kind') == 'fbapi' else 'YouTube API', 'server': '',
            'ident': f'{d.get("kind")}:{d["id"]}', 'expires': None}


def new_run(stage, d, dest, meta=None):
    return {'meta': dict(meta or {}), 'stage': stage, 'id': d['id'], 'name': d.get('name'), 'dest': dest, 'proven': bool(d.get('proven')),
            'stop': threading.Event(), 'reason': None, 'proc': None,
            'status': 'connecting', 'text': None, 'note': None, 'since': time.time(), 'kbps': None,
            'retries': 0, 'air': 0.0, 'sent': 0.0, 'bytes': 0, 'spawned': None, 'advance_at': None,
            'rate': None, 'lag': None, 'killed': None, 'via': 'srt', 'ts_warn': 0, 'down_since': None, 'by': None,
            'yt': None, 'kind': d.get('kind'), 'logo': bool(d.get('logo')), 'feed_edge': 0, 'joins': 0}


def rs_status(run, status, text=None):
    """Change a running destination's status; the time and the event log move only on a real change."""
    if run['status'] != status:
        run['since'] = time.time()
        if status != 'connecting':
            rs_event(run['stage'], run['name'], {'streaming': 'ปลายทางรับสัญญาณแล้ว', 'retrying': 'ช่องนี้หลุด: ',
                                                 'waiting': 'รอเวที: ', 'stopping': 'กำลังหยุด'}.get(status, status)
                     + ((text or '') if status in ('retrying', 'waiting') else ''))
    run.update(status=status, text=text)


def run_push(stage, did):
    run = RESTREAM_RUN[(stage, did)]
    name = run['name']
    proven, fails, fail_since, away_since = run['proven'], 0, None, None
    read_ends = deque(maxlen=RESTREAM_READ_ENDS)   # when the READ of the stage ended although the stage was fine
    final = ('failed', 'ตัวส่งหยุดโดยไม่ทราบสาเหตุ ดู log ของ web', 'system')
    secrets = [run['dest']['key'], run['dest']['key'].split('?')[0], MEDIAMTX_API_PASS]
    try:
        while not run['stop'].is_set():
            flow, now = stage_flow(stage), time.time()
            # the canvas carries a logo push through the stage's absence (hold, then slate): no wait, no RECONNECT_MIN
            if flow['flowing'] is not True and not (run['logo'] and canvas_holding(stage)):
                # the stage is not delivering: wait for it like dvr.sh waits to continue a round
                away_since = away_since or now
                fails, fail_since = 0, None     # whatever the destination was doing, it starts clean
                run['down_since'] = None
                why = ('ติดต่อ MediaMTX ไม่ได้ ยังไม่รู้ว่าเวทีมีสัญญาณไหม' if flow['ready'] is None
                       else 'เวทีไม่มีสัญญาณเข้า' if not flow['ready']
                       else 'กำลังดูว่าเวทีมีภาพเข้าหรือไม่' if flow['flowing'] is None
                       else 'เครื่องส่งของเวทีต่ออยู่แต่ไม่มีภาพเข้า')
                if now - away_since > RECONNECT_MIN * 60:
                    final = ('stopped', f'{why}เกิน {RECONNECT_MIN:g} นาที ระบบหยุดส่งและปลดช่องนี้ให้เอง '
                                        'ถ้ายังต้องออกอากาศ กดเริ่มส่งใหม่เมื่อเวทีกลับมา', 'system')
                    return
                until = fmt_time(away_since + RECONNECT_MIN * 60)[:5]
                rs_status(run, 'waiting', f'{why} จะส่งต่อเองเมื่อภาพกลับมา ถ้าไม่กลับภายใน {until} จะหยุดเอง')
                run['stop'].wait(1)
                continue
            if away_since and now - away_since > 60:
                gap = now - away_since
                run['note'] = (f'ส่งต่อเมื่อ {fmt_time(now)[:5]} หลังเวทีขาดไป {gap // 60:.0f}:{gap % 60:02.0f} นาที '
                               'ตรวจที่แพลตฟอร์มว่าไลฟ์เดิมยังเปิดอยู่')
                rs_event(stage, name, run['note'])
            away_since = None
            feed = None
            if run['logo']:
                feed = logo_feed(stage)     # (starts the stage's encoder when none runs)
                if not feed:
                    if run['status'] != 'retrying':
                        rs_status(run, 'connecting', 'กำลังเตรียมภาพใส่โลโก้ (ตัวใส่โลโก้ของเวทีกำลังเริ่ม)')
                    run['stop'].wait(0.5)
                    continue
            run.update(spawned=time.time(), advance_at=None, rate=None, lag=None, killed=None, sent=0.0, bytes=0,
                       kbps=None, ts_warn=0, joins=0)
            set_warning(f'canvas-joins:{stage}:{did}', None)    # (its text counts "in this connection")
            rs_status(run, 'connecting', run['text'] if run['status'] == 'retrying' else None)
            tail = deque(maxlen=8)    # the cause is several lines up: the last ones only say "I/O error"
            rc, api_err = None, False
            try:
                # checked before every connection, not only when saved: the name must still be public
                d = next((x for x in load_dests(stage) if x['id'] == did), None)
                if not d:
                    final = ('stopped', 'ปลายทางนี้ถูกลบไปแล้ว', 'system')
                    return
                if d.get('kind') in API_KINDS:
                    # (a live set's title and caption go with this run only: the destination keeps its own)
                    dest = run['dest'] = (fb_dest if d['kind'] == 'fbapi' else yt_dest)(stage, {**d, **run['meta']}, run)
                    secrets += [dest['key'], dest['key'].split('?')[0]]
                else:
                    dest = run['dest'] = rtmp_dest(d.get('server'), d.get('key'))
            except YTEnded as e:
                final, run['over'] = ('stopped', str(e), 'system'), True    # (said here: the end need not say it again)
                return
            except YTRefused as e:
                final = ('failed', str(e), 'system')
                return
            except (BadRequest, YTError) as e:
                api_err = isinstance(e, YTError)
                tail.append(str(e))
            else:
                # one video and one audio track: a second one would go out as multitrack FLV, which the
                # platforms do not take, and a track that never delivers would hold "sending" back for good
                cmd = REPLAY_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2',
                                       *(logo_input(feed) if run['logo'] else restream_input(stage, run['via'])),
                                       '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', *rtmp_out_args(dest)]
                run['spawned'] = time.time()   # (again: preparing a YouTube API broadcast may have taken a while)
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True, errors='replace')
                run['proc'] = proc
                if run['stop'].is_set():  # stop pressed while this ffmpeg was starting
                    proc.terminate()
                for line in proc.stderr:
                    line = line.strip()
                    if PROGRESS_RE.match(line):
                        k, _, v = line.partition('=')
                        now = time.time()
                        if k == 'total_size' and v.isdigit():
                            size = int(v)
                            # ffmpeg prints this block twice a second whether or not anything moves:
                            # only GROWING bytes mean something is leaving
                            if size > run['bytes']:
                                run.update(bytes=size, advance_at=now)
                            t0, size0 = run['rate'] or (now, size)
                            if run['rate'] is None:
                                run['rate'] = (now, size)
                            elif now - t0 >= 2:
                                run.update(kbps=round((size - size0) * 8 / 1000 / (now - t0)), rate=(now, size))
                        elif k == 'out_time_us' and v.isdigit() and int(v):
                            if run['status'] != 'streaming' and run['status'] != 'stopping':
                                # a position only appears after the output opened: the platform took
                                # the publish and picture is leaving. Never "sending" on a hope.
                                rs_status(run, 'streaming')
                            run['sent'] = int(v) / 1e6
                            if run['sent'] >= REPLAY_STEADY and (not proven or run['down_since']):
                                # it works: said now, not when the attempt ends - a show that ends
                                # because the stage dropped, or an app restart, must not lose this
                                run['down_since'] = None
                                if not proven:
                                    proven = True
                                    try:
                                        set_dest(stage, did, proven=True)
                                    except (OSError, ValueError):
                                        log.exception('restream %s/%s: could not save "proven"', stage, did[:8])
                        continue
                    line = redact(line, *secrets)
                    if 'Invalid DTS' in line or 'Non-monotonic DTS' in line or 'Invalid timestamps' in line:
                        # a messy encoder: ffmpeg repairs one frame's timestamp and says so for every frame.
                        # Counted, not logged one by one, and kept out of the tail that explains a failure.
                        run['ts_warn'] += 1
                        if run['ts_warn'] in (1, 100, 1000) or run['ts_warn'] % 10000 == 0:
                            log.warning('restream %s/%s: encoder timestamps out of order, %d so far in this connection (%s)',
                                        stage, did[:8], run['ts_warn'], line[-160:])
                        continue
                    if run['logo'] and LOGO_CANVAS and ('timestamp discontinuity' in line or 'corrupt input packet' in line):
                        # measured on 9.1: a canvas re-timed piece by piece gives 0 of these at the push. Any is a fault -
                        # a join ffmpeg had to correct, a picture or a sound that may jump at the platform. Said, not buried.
                        run['joins'] += 1
                        if run['joins'] in (1, 10, 100, 1000) or run['joins'] % 10000 == 0:
                            text = (f'ภาพต่อเนื่องที่ส่งไป "{name}" มีรอยต่อที่ ffmpeg ต้องแก้เวลาหรือข้อมูลเสีย {run["joins"]} ครั้ง'
                                    'ในการเชื่อมต่อนี้ (ควรเป็น 0) ภาพหรือเสียงที่ปลายทางอาจกระตุก แจ้งผู้ดูแล')
                            log.warning('restream %s/%s: canvas join fault #%d (%s)', stage, did[:8], run['joins'], line[-160:])
                            rs_event(stage, name, text)
                            set_warning(f'canvas-joins:{stage}:{did}', f'Restream {stage} → {name}: {text}')
                        continue
                    if run['logo'] and ('Resumed reading at pts' in line or 'expired from playlists' in line):
                        # the reader ran into the live edge of the logo feed: from here it gets the picture in bursts
                        run['feed_edge'] += 1
                        if run['feed_edge'] in (5, 50, 500):
                            run['note'] = (f'ภาพใส่โลโก้ไปถึงปลายทางเป็นช่วง ๆ ไม่เรียบ ({run["feed_edge"]} ครั้ง) '
                                           'ถ้าที่แพลตฟอร์มกระตุก ให้หยุดช่องนี้แล้วเริ่มใหม่')
                            rs_event(stage, name, run['note'])
                        continue
                    if line:
                        log.info('restream %s/%s: %s', stage, did[:8], line[-300:])
                        if not REPEATED_RE.match(line):
                            tail.append(tidy(line)[-200:])
                rc = proc.wait()
            sent, killed = run['sent'], run['killed']
            run.update(proc=None, kbps=None, air=run['air'] + sent, sent=0.0, advance_at=None)
            if sent >= REPLAY_STEADY:
                fails, fail_since = 0, None   # a good spell: whatever follows is a new episode
            if run['stop'].is_set():
                break
            sample_stages()   # a fresh look: was the stage still delivering when this ended?
            if stage_flow(stage)['flowing'] is not True and not (run['logo'] and canvas_holding(stage)):
                # the stage ended, went silent, or cannot be asked: not this destination's doing.
                # The top of the loop waits for the picture and gives up after RECONNECT_MIN.
                run['stop'].wait(1)
                continue
            if run['logo'] and (killed == 'logo' or (not killed and (rc == 0 or any('Error opening input' in t for t in tail)))):
                # the logo feed ended or could not be read (the encoder restarted, or is behind): not this destination's
                # doing, and no word about its key. It waits for the next feed; a feed that reads as fine and still
                # cannot be read is handed to the encoder (bounded by the encoder's own give-up)
                if killed != 'logo':
                    read_ends.append(time.time())
                    if len(read_ends) == RESTREAM_READ_ENDS and read_ends[-1] - read_ends[0] < 60:
                        read_ends.clear()
                        logo_kill(stage, 'unread')
                run['retries'] += 1
                rs_status(run, 'retrying', 'ภาพใส่โลโก้ของเวทีขาดช่วง กำลังต่อใหม่ (ไม่เกี่ยวกับ Stream key ของช่องนี้)')
                run['stop'].wait(1)
                continue
            # the stage delivers, so this attempt failed: the destination, or our read of the stage
            fails += 1
            fail_since = fail_since or time.time()
            run['down_since'] = run['down_since'] or fail_since   # the yellow bar counts from here
            # ffmpeg ends with 0 when its INPUT ended (it swallows demux errors) and non-zero when the
            # output failed; an input that could not even be opened says so
            cant_open = any('Error opening input' in t for t in tail)
            input_side = not killed and (rc == 0 or cant_open)
            lines = sorted(tail, key=lambda t: 'Server error' not in t)   # the platform's own reason first
            err = ({'stall': f'ไม่มีข้อมูลออก {RESTREAM_STALL:g} วินาทีทั้งที่เวทีมีสัญญาณ',
                    'connect': f'ภาพแรกไม่ออกภายใน {RESTREAM_CONNECT:g} วินาที',
                    'behind': 'ปลายทางรับไม่ทันเวลาจริง (เน็ตขาออกไม่พอ หรือปลายทางช้า) ตัดแล้วต่อใหม่เพื่อไม่ให้ภาพเสีย'}.get(killed)
                   or ' / '.join(lines[:4]) or f'ffmpeg จบด้วยรหัส {rc}')
            if input_side:
                err = ('อ่านสัญญาณเวทีจาก MediaMTX ไม่ได้ ไม่เกี่ยวกับ Stream key (ตรวจสิทธิ์ read ของผู้ใช้ liveclip'
                       f'{" และ rtsp: yes" if run["via"] == "rtsp" else ""} ใน mediamtx.yml): {err}' if cant_open
                       else 'การอ่านสัญญาณเวทีหลุดทั้งที่เวทียังส่งอยู่')
                read_ends.append(time.time())
                if (run['via'] == 'srt' and not RESTREAM_SOURCE and not cant_open and len(read_ends) == RESTREAM_READ_ENDS
                        and read_ends[-1] - read_ends[0] < 60):
                    # MediaMTX keeps dropping the SRT reader: this encoder's timestamps are messy.
                    # RTSP survives that, at the price of audio arriving a little late.
                    run['via'] = 'rtsp'   # dest_view shows RTSP_NOTE for as long as this holds
                    rs_event(stage, name, RTSP_NOTE)
            if not proven and fails >= 2 and (not input_side or cant_open):
                hint = ('' if input_side else f'เตรียมไลฟ์บน {"Facebook" if run.get("kind") == "fbapi" else "YouTube"} ไม่สำเร็จ ' if api_err
                        else 'ส่งไม่ขึ้นตั้งแต่แรก: ตรวจ Server กับ Stream key และว่าปลายทางเปิดรับไลฟ์แล้ว ')
                final = ('failed', f'{hint}({err})' if hint else err, 'system')
                return
            if time.time() - fail_since > RESTREAM_GIVEUP:
                final = ('failed', f'ส่งให้นิ่งเกิน {REPLAY_STEADY:g} วินาทีไม่ได้เลยมา {RESTREAM_GIVEUP // 60:g} นาที '
                                   f'มีเครื่องอื่นส่งเข้า key นี้อยู่หรือไม่ ({err})', 'system')
                return
            run['retries'] += 1
            rs_status(run, 'retrying', f'{err} (หลุดครั้งที่ {fails} กำลังต่อใหม่)')
            run['stop'].wait(RESTREAM_BACKOFF[min(fails, len(RESTREAM_BACKOFF)) - 1])
        final = ('stopped', run['reason'] or 'มีคนกดหยุด', run['by'] or ('user' if run['reason'] is None else 'system'))
    except Exception as e:  # noqa: BLE001 - recorded on the destination, never left "sending"
        log.exception('restream %s/%s crashed', stage, did[:8])
        final = ('failed', redact(f'{type(e).__name__}: {e}', *secrets), 'system')
    finally:
        proc = run.get('proc')
        if proc and proc.poll() is None:
            proc.kill()
        if run.get('kind') in API_KINDS:
            ended, site = None, 'Facebook' if run['kind'] == 'fbapi' else 'YouTube'
            try:
                d = next((x for x in load_dests(stage) if x['id'] == did), None)
                if d and run['kind'] == 'fbapi':
                    # this server made the live: it ends it too. Unfed: made by this very run, and not a frame went out
                    lid = (d.get('fb_live') or {}).get('id')
                    ended = fb_end(stage, d, unfed=bool(lid) and run.get('made') == lid and run['air'] + run['sent'] == 0,
                                   said=bool(run.get('over')))
                elif d:
                    ended = yt_end(stage, d, said=bool(run.get('over')))
            except Exception as e:  # noqa: BLE001 - the run must still be cleared and its end written
                log.exception('restream %s/%s: ending the %s live failed', stage, did[:8], site)
                ended = f'ยังไม่ได้จบไลฟ์บน {site} ({type(e).__name__}) ระบบจะลองจบให้อีกทุกนาที'
            text = final[1] + (f' · {ended}' if ended else '')
        else:
            text = final[1] + (' · ไลฟ์ที่แพลตฟอร์มยังไม่จบจนกว่าจะกดจบที่นั่น' if final[0] == 'stopped' and final[2] == 'user' else '')
        set_warning(f'canvas-joins:{stage}:{did}', None)
        with RESTREAM_LOCK:
            RESTREAM_RUN.pop((stage, did), None)
            rs_event(stage, name, {'stopped': 'หยุดส่งแล้ว: ', 'failed': 'ล้มเหลว: '}[final[0]] + final[1])
            try:
                set_dest(stage, did, armed=False, last={'status': final[0], 'text': text, 'at': time.time(),
                                                        'air': round(run['air'], 1), 'by': final[2]})
            except (OSError, ValueError):
                # dest_view shows an armed destination without a thread as failed, so this is not silent
                log.exception('restream %s/%s: could not record that it ended (%s)', stage, did[:8], final[0])


def start_restream(stage, ids, known=None, meta=None, metas=None, why='กดเริ่มส่ง'):
    """[{id, ok, error}] per destination: one bad destination never holds back the others, and a
    refusal is written on the destination so the next poll still shows it. known: the kinds the page that
    asked knows how to describe (None = the server itself asks, e.g. Relay). meta: title/caption for this run,
    the same for every destination; metas: per destination id (a live set: each member's caption, backstage).
    why: the event-log line of each start (who started it: a person, a set's start time, Relay)."""
    if not RESTREAM_PIN:
        # the server's own callers (a live set's start time) are held by the same switch as the page: with it off,
        # nothing on the page could stop what they started
        raise ClipError('Restream ปิดอยู่ (ไม่มี RESTREAM_PIN ใน .env ของเซิร์ฟเวอร์) จึงไม่เริ่มส่ง')
    now = time.time()
    if youtube_state(YOUTUBE, stage, now) is not None:
        raise ClipError(f'เวที {stage} ยังมี key ของ YouTube push แบบเก่าค้างอยู่ (ปิดด้วย cloud/set-youtube-key.sh <IP ของ VM> {stage} --off) '
                        'ปิดก่อน ไม่อย่างนั้นจะมีสองตัวส่งพร้อมกันโดยที่การ์ดนี้มองไม่เห็น')
    sample_stages()
    time.sleep(RESTREAM_SAMPLE_GAP)
    sample_stages()
    flow = stage_flow(stage)
    if flow['ready'] is None or flow['flowing'] is None:
        raise ClipError('ติดต่อ MediaMTX ไม่ได้ จึงยังไม่รู้ว่าเวทีมีสัญญาณหรือไม่ ลองใหม่อีกครั้ง')
    if not flow['ready']:
        raise ClipError(f'เวที {stage} ไม่มีสัญญาณเข้า เริ่มส่งได้เมื่อเวทีมีสัญญาณแล้ว')
    if not flow['flowing']:
        raise ClipError(f'เครื่องส่งของเวที {stage} ต่ออยู่แต่ไม่มีภาพเข้ามา ตรวจเครื่องส่งก่อน')
    tracks = flow.get('tracks')
    if isinstance(tracks, list) and tracks and not ('H264' in tracks and 'MPEG-4 Audio' in tracks):
        raise ClipError(f'เวที {stage} ส่งมาเป็น {", ".join(map(str, tracks))} แพลตฟอร์มต้องการวิดีโอ H.264 พร้อมเสียง AAC')
    out = []
    for did in ids:
        try:
            out.append({'id': did, 'ok': True, 'note': start_one(stage, did, known, (metas or {}).get(did, meta), why)})
        except (ClipError, BadRequest) as e:
            out.append({'id': did, 'ok': False, 'error': str(e)})
            with RESTREAM_LOCK:
                if (stage, did) not in RESTREAM_RUN:
                    d = set_dest(stage, did, last={'status': 'failed', 'text': f'ไม่ได้เริ่มส่ง: {e}', 'at': time.time(),
                                                   'air': 0, 'by': 'system'})
                    if d:
                        rs_event(stage, d.get('name'), f'ไม่ได้เริ่มส่ง: {e}')
    return out


def start_one(stage, did, known=None, meta=None, why='กดเริ่มส่ง'):
    def running():
        run = RESTREAM_RUN.get((stage, did))
        if run and run['stop'].is_set():
            raise ClipError('ช่องนี้กำลังหยุดอยู่ รอให้หยุดเสร็จแล้วกดเริ่มส่งใหม่')
        return run
    with RESTREAM_LOCK:
        d = next((x for x in load_dests(stage) if x['id'] == did), None)
        if d and running():
            return 'ส่งอยู่แล้ว'
    if not d:
        raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
    if known is not None and d.get('kind') == 'fbapi' and 'fbapi' not in known:
        # a tab left open from before this kind existed would start it without saying what it does (public!)
        raise ClipError('หน้านี้เปิดค้างจากรุ่นก่อนและไม่รู้จักปลายทางแบบ Facebook API รีเฟรชหน้าแล้วกดใหม่')
    dest = yt_placeholder(d) if d.get('kind') in API_KINDS else rtmp_dest(d.get('server'), d.get('key'))
    # REPLAY_LOCK inside RESTREAM_LOCK, held to the end: create_replay takes only REPLAY_LOCK for its
    # own admission, so a restream and a replay can never both pass the "key in use" and uplink checks
    with RESTREAM_LOCK, REPLAY_LOCK:
        if running():
            return 'ส่งอยู่แล้ว'
        replays = len(REPLAY_RUN)
        if len(RESTREAM_RUN) + replays >= RESTREAM_MAX:
            also = f' (นับ Replay ที่กำลังส่ง {replays} ตัวด้วย หยุด Replay ก่อน)' if replays else ''
            held = {}
            for st, _ in RESTREAM_RUN:
                held[st] = held.get(st, 0) + 1
            who = ' ตอนนี้: ' + ', '.join(f'{st} {n} ช่อง' for st, n in sorted(held.items())) if held else ''
            raise ClipError(f'ส่งพร้อมกันได้ไม่เกิน {RESTREAM_MAX} ช่องรวมทุกเวที เพราะใช้เน็ตขาออกเส้นเดียวกัน{also}{who}')
        if (stage, did) in YT_ENDING or (stage, did) in FB_ENDING:
            raise ClipError('กำลังจบไลฟ์ครั้งก่อนของช่องนี้ที่ค้างอยู่ รอสักครู่แล้วกดเริ่มส่งใหม่')
        if dest_in_use(dest):
            raise ClipError('Server + Stream key นี้กำลังถูกใช้ส่งอยู่ (อีกช่องหนึ่ง หรือ Replay) สองตัวบนคีย์เดียวกันจะเตะกันเอง')
        if any(x.get('logo') for x in load_dests(stage) if x['id'] == did):   # the tick as saved NOW (d: before the lookup above)
            logo_admit(stage, d.get('name'))    # the logo is there and intact, and the CPU has room for this stage
        d = set_dest(stage, did, armed=True, armed_at=time.time(), proven=False, last=None)
        if not d:
            raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
        RESTREAM_RUN[(stage, did)] = new_run(stage, d, dest, meta)
        rs_event(stage, d.get('name'), why)
        try:
            threading.Thread(target=run_push, args=(stage, did), daemon=True,
                             name=f'restream-{stage}-{did[:8]}').start()
        except BaseException:
            RESTREAM_RUN.pop((stage, did), None)
            set_dest(stage, did, armed=False, last={'status': 'failed', 'text': 'เริ่มตัวส่งไม่ได้ ดู log ของ web',
                                                    'at': time.time(), 'air': 0, 'by': 'system'})
            raise
    return None


def stop_restream(stage, ids, reason=None, by=None):
    """by: None = a person pressed Stop (or 'system' when a reason is given); 'relay' = the relay
    ended the outputs it had started, which is a planned end and raises no yellow bar."""
    out = []
    for did in ids:
        with RESTREAM_LOCK:
            run = RESTREAM_RUN.get((stage, did))
            if not run:
                out.append({'id': did, 'ok': False, 'error': 'ช่องนี้ไม่ได้ส่งอยู่แล้ว'})
                continue
            try:
                # disarm on disk BEFORE signalling: a restart in the next seconds must not bring it back
                set_dest(stage, did, armed=False)
            except (OSError, ValueError) as e:
                log.exception('restream %s/%s: could not save the stop', stage, did[:8])
                out.append({'id': did, 'ok': True, 'error': f'สั่งหยุดแล้ว แต่บันทึกลงดิสก์ไม่ได้ ({type(e).__name__}) '
                                                             'ถ้าแอปรีสตาร์ท ช่องนี้อาจกลับมาส่งเอง ตรวจพื้นที่ดิสก์'})
            else:
                out.append({'id': did, 'ok': True})
            run['reason'], run['by'] = reason, by
            run['stop'].set()
            rs_status(run, 'stopping', 'กำลังหยุด รอ ffmpeg ปิดการเชื่อมต่อ')
            proc = run.get('proc')
        if proc and proc.poll() is None:
            proc.terminate()  # ffmpeg closes the RTMP stream cleanly: the platform sees it end
            # one SIGTERM does not break a blocked RTSP read: this kill is what ends a silent stage
            threading.Timer(15, lambda p=proc: p.poll() is None and p.kill()).start()
    return out


def png_check(raw, max_px=None, what='โลโก้'):
    """A PNG no decoder will trip over: signature, every chunk's CRC, an ordinary 8-bit non-interlaced header within
    LOGO_MAX_PX, and pixel data that inflates to exactly what the header promises. (Measured: given a PNG with a good
    header and broken pixels, ffmpeg sends ~10 frames WITHOUT the logo before it gives up - so it never gets one.)
    -> (width, height, has_alpha)"""
    if raw[:8] != b'\x89PNG\r\n\x1a\n':
        raise BadRequest(f'{what}ต้องเป็นไฟล์ PNG (พื้นโปร่งใสได้)')
    pos, ihdr, idat, alpha, end = 8, None, [], False, False
    while pos + 12 <= len(raw) and not end:
        n, kind = struct.unpack('>I4s', raw[pos:pos + 8])
        body, crc = raw[pos + 8:pos + 8 + n], raw[pos + 8 + n:pos + 12 + n]
        if len(body) != n or len(crc) != 4 or struct.unpack('>I', crc)[0] != zlib.crc32(kind + body):
            raise BadRequest('ไฟล์ PNG เสีย (ข้อมูลไม่ครบหรือ checksum ไม่ตรง) บันทึกไฟล์ใหม่แล้วอัปโหลดอีกครั้ง')
        if kind == b'IHDR':
            ihdr = body
        elif kind == b'IDAT':
            idat.append(body)
        elif kind == b'tRNS':
            alpha = True
        elif kind in (b'acTL', b'fcTL', b'fdAT'):
            raise BadRequest(f'PNG แบบภาพเคลื่อนไหว (APNG) ยังไม่รองรับ บันทึก{what}เป็น PNG ภาพนิ่งแล้วอัปโหลดอีกครั้ง')
        elif kind == b'IEND':
            end = True
        pos += 12 + n
    if end and pos != len(raw):     # ffmpeg reads on past the end of the picture: what is there would air, unchecked
        raise BadRequest('ไฟล์ PNG มีข้อมูลต่อท้ายหลังจบภาพ บันทึกไฟล์ใหม่แล้วอัปโหลดอีกครั้ง')
    if not ihdr or len(ihdr) != 13 or not idat or not end:
        raise BadRequest('ไฟล์ PNG เสีย (ไม่ครบส่วน) บันทึกไฟล์ใหม่แล้วอัปโหลดอีกครั้ง')
    w, h, depth, ctype, comp, flt, lace = struct.unpack('>IIBBBBB', ihdr)
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if not channels or comp or flt or depth not in ((1, 2, 4, 8) if ctype == 3 else (8,)):
        raise BadRequest('PNG แบบนี้ยังไม่รองรับ (ต้องเป็น 8 บิตต่อช่องสี) บันทึกใหม่เป็น PNG-24 หรือ PNG-32 ธรรมดา')
    if lace:
        raise BadRequest('PNG แบบ interlaced ยังไม่รองรับ บันทึกใหม่โดยปิด interlace')
    max_px = max_px or LOGO_MAX_PX
    if not (16 <= w <= max_px and 16 <= h <= max_px):
        raise BadRequest(f'ภาพ{what}ต้องกว้างและสูงระหว่าง 16 ถึง {max_px} พิกเซล (ไฟล์นี้ {w}x{h})')
    want = h * (1 + (w * channels * depth + 7) // 8)
    z = zlib.decompressobj()
    try:
        got = len(z.decompress(b''.join(idat), want + 1))    # (bounded: a small file cannot inflate without end)
    except zlib.error:
        got = -1
    if got != want or not z.eof or z.unused_data:    # (bytes after the pixel data: ffmpeg's decoder warns, and on air that cuts)
        raise BadRequest('ไฟล์ PNG เสีย (ข้อมูลภาพข้างในไม่ครบ) บันทึกไฟล์ใหม่แล้วอัปโหลดอีกครั้ง')
    return w, h, alpha or ctype in (4, 6)


def logo_paths(stage):
    if not NAME_RE.match(stage or ''):
        raise BadRequest('ชื่อเวทีไม่ถูกต้อง')
    return LOGOS / f'{stage}.png', LOGOS / f'{stage}.json', LOGOS / f'{stage}.preview.png'


# ffmpeg 8.1.4 (the image's) says these about a PNG's COLOUR TAGS and draws exactly the same pixels (measured: an
# Adobe RGB / ProPhoto cHRM, cICP with unknown primaries/transfer, tv range or a matrix - each frame byte-identical to
# the same logo without the tag). They are not a broken picture. Anything else the decoder says still counts.
LOGO_BAD = ('ffmpeg อ่านภาพกราฟิกของเวทีไม่ได้ (ไฟล์เสียหรือหาย) บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง' if os.environ.get('LOGO_GFX') == '1'
            else 'ffmpeg อ่านไฟล์โลโก้ไม่ได้ (ไฟล์เสีย) อัปโหลดโลโก้ใหม่')
LOGO_RETRY = 'ffmpeg อ่านภาพกราฟิกของเวทีไม่ได้ชั่วขณะ กำลังตรวจไฟล์แล้วเริ่มตัวใส่โลโก้ใหม่'     # LOGO_GFX: said while it is retried
LOGO_COLOUR_TAGS = ('unknown cHRM primaries', 'unrecognized cICP primaries', 'unrecognized cICP transfer',
                    'tv-range cICP tag found', 'nonzero cICP matrix')


def logo_chatter(line):
    """What the encoder says at a start that is no fault and explains none: on a stage that names no colour standard the
    raw twin (BT.709) is converted to the stage's, and an x86 swscale says it has no fast path for that (measured on the
    VM, 9.1: drawn right, said once or twice). Kept out of the lines that explain a later end."""
    return '[swscaler @' in line and 'No accelerated colorspace conversion found' in line


def logo_dec_line(line):
    """ffmpeg's PNG decoder saying anything at all about the logo (but a colour tag). ONE rule, at upload (save_logo)
    and on air (run_logo): what would cut the encoder on air is refused when it is uploaded.
    LOGO_GFX: also the reader of the stage's picture ("[in#1/image2 @ ..] Could not open file") - measured on 9.1, once
    it has said that it never reads the file again: the picture on air stays as it was and every later save is ignored. So
    the encoder is cut. So is it for the raw picture's decoder ("[rawvideo @ ..] Packet too small" or "Invalid buffer size",
    measured on 9.1 with a file cut short: said for every read, no frame ever again, the encoder stalled). Under LOGO_GFX that cut is not final (run_logo, run_canvas): the next spawn reads the picture's
    sha256 again under the lock - gone or changed = stopped with that true reason, intact = back within seconds."""
    return ((('[png @' in line or 'dec:png' in line) and not any(t in line for t in LOGO_COLOUR_TAGS))
            or (LOGO_GFX and ('/image2 @' in line or '[rawvideo @' in line or 'dec:rawvideo' in line)))


def logo_own(stage, missing_ok=False):
    """The stage's saved logo, checked against what was uploaded (sha256): a file lost or changed on disk is said, never
    skipped. missing_ok: no logo at all is None (LOGO_GFX: a stage may carry graphics and no logo)."""
    png, js, _ = logo_paths(stage)
    if missing_ok and not js.exists():
        return None
    try:
        cfg, raw = json.loads(js.read_text()), png.read_bytes()
    except FileNotFoundError:
        raise ClipError(f'เวที {stage} ยังไม่มีโลโก้: ตั้งโลโก้ของเวทีก่อน หรือเอาติ๊ก "ใส่โลโก้" ออกจากช่องนี้')
    except (OSError, ValueError) as e:
        raise ClipError(f'อ่านโลโก้ของเวที {stage} ไม่ได้ ({type(e).__name__}) อัปโหลดโลโก้ใหม่')
    size = cfg.get('size') if isinstance(cfg, dict) else None
    if (not isinstance(cfg, dict) or hashlib.sha256(raw).hexdigest() != cfg.get('sha256') or cfg.get('corner') not in LOGO_CORNERS
            or not isinstance(size, int) or not LOGO_SIZE[0] <= size <= LOGO_SIZE[1]):
        raise ClipError(f'ไฟล์โลโก้ของเวที {stage} บนดิสก์ไม่ตรงกับที่อัปโหลดไว้ อัปโหลดโลโก้ใหม่')
    return {**cfg, 'path': str(png)}


def logo_conf(stage):
    """What the stage's logo encoder draws over the picture, checked against what was saved (sha256). Asked before every
    start AND before every encoder spawn: a file lost or changed on disk stops the logo channels with this reason, it is
    never skipped. LOGO_GFX: the stage's one drawn picture (gfx_conf) - call it with RESTREAM_LOCK held, a save swaps
    that picture and its record under the same lock."""
    return gfx_conf(stage) if LOGO_GFX else logo_own(stage)


def logo_xy(corner):
    """A corner as the overlay's x and y, 2 % of the picture's width from the edges: the ONE place it is computed."""
    m = 'W*2/100'
    return {'tl': (m, m), 'tr': (f'W-w-{m}', m), 'bl': (m, f'H-h-{m}'), 'br': (f'W-w-{m}', f'H-h-{m}')}[corner]


def logo_filter(cfg, head=None, live=False):
    """Where and how large the logo is drawn: the ONE place it is computed, for the encoder and for the preview the
    page shows. From an enum and an integer only (nothing typed reaches the filter). The logo's width is cfg['size'] %
    of the picture's ("ref" = the stage's own frame), 2 % of the width from the edges. The overlay keeps its default
    pixel format: "format=auto" costs almost one more core at 1080p (measured on the VM: 2.7 against 1.9).
    head: the canvas's picture (canvas_head), always CANVAS_W wide, so there the logo is sized once against that.
    cfg['full'] (LOGO_GFX): input 1 is the stage's one drawn picture, CANVAS_W x CANVAS_H with the logo already in its
    place, laid over the whole frame (fitted and centred on a stage that is not 16:9).
    live: input 1 is the picture's raw twin, read again and again (logo_png_input), and so never ends; it is tagged as
    what gfx_build made it (GFX_RAW_TAG), so on a BT.709 1920x1080 stage the scale has nothing to do. shortest=1 is not decoration: without it
    the encoder outlives the stage's read, the last picture frozen for ever (measured on 9.1: 45 s in, 150 MB out and
    counting). With it the VIDEO ends when that input does - not the process, which goes on with the sound (measured, with the
    app's own command: a file swapped for an empty one outside the program is read as nothing, said nowhere, the playlist
    freezes and the pushes stall). What ends the encoder is what ffmpeg SAYS about the input: logo_dec_line. The program
    only ever swaps in a picture it drew and checked itself, by one rename."""
    end = ':shortest=1' if live else ''
    if cfg.get('full'):
        tag, pic = (f'[1:v]{GFX_RAW_TAG}[pic];', '[pic]') if live else ('', '[1:v]')     # (live: the raw twin; else the PNG, one frame)
        if head:
            # (live: the stage's own picture carries the same tag. There is no scale on the graphics' side here to take up
            # a difference, so without it an untagged or BT.601 stage is the one converted - every frame, through RGB,
            # the whole picture off-colour. Measured on 9.1; a BT.709 stage is byte for byte the same either way.)
            return f'{head}{"," + GFX_RAW_TAG if live else ""}[base];{tag}[base]{pic}overlay=x=0:y=0{end}[v]'
        return (f'{tag}[0:v:0]split[base][ref];{pic}[ref]scale=w=rw:h=rh:force_original_aspect_ratio=decrease[lg];'
                f'[base][lg]overlay=x=(W-w)/2:y=(H-h)/2{end}[v]')
    x, y = logo_xy(cfg['corner'])
    if head:
        return f'{head}[base];[1:v]scale=w={CANVAS_W * int(cfg["size"]) // 100}:h=-1[lg];[base][lg]overlay=x={x}:y={y}[v]'
    return f'[0:v:0]split[base][ref];[1:v][ref]scale=w=rw*{int(cfg["size"])}/100:h=-1[lg];[base][lg]overlay=x={x}:y={y}[v]'


def logo_png_input(cfg):
    """The encoder's second input. One logo: its file, one frame held by the overlay (no -loop: that hangs on a bad
    file). LOGO_GFX: the stage's drawn picture opened again GFX_RATE times a second, so what a save swaps in is on air
    without a restart - the raw twin of a file this program's own ffmpeg wrote and png_check passed, replaced in one rename.
    -pattern_type none: the path is a path, never a sequence pattern."""
    if cfg.get('full'):
        return ['-f', 'image2', '-c:v', 'rawvideo', '-pixel_format', 'yuva420p', '-video_size', f'{CANVAS_W}x{CANVAS_H}',
                '-chroma_sample_location', 'left',      # (unsaid, the canvas's graph warns at every start: the first words of any later failure)
                '-pattern_type', 'none', '-loop', '1', '-framerate', str(GFX_RATE), '-i', cfg['raw']]
    return ['-i', cfg['path']]


# ---- LOGO_GFX: a stage's graphics and the one picture drawn from them ----
def gfx_raw(png):
    """The drawn picture's raw twin, beside it (and a temporary picture's beside that): what the encoder reads."""
    return png.with_suffix('.yuva')


def gfx_paths(stage, lid=None):
    """(record, drawn picture) of a stage's graphics, or (file as uploaded, thumbnail) of one of them."""
    if not NAME_RE.match(stage or ''):
        raise BadRequest('ชื่อเวทีไม่ถูกต้อง')
    if lid is None:
        return GFX / f'{stage}.json', GFX / f'{stage}.png'
    if not isinstance(lid, str) or not CLIP_ID_RE.match(lid):
        raise BadRequest('รหัสกราฟิกไม่ถูกต้อง')
    return GFX / f'{stage}.{lid}.png', GFX / f'{stage}.{lid}.thumb.png'


def gfx_place(p):
    """Where a placed graphic sits, {x, y, size}, or None when p does not say. size: its width in % of the frame's. x and
    y: % of the room left beside it (0 = the left / top edge, 100 = the right / bottom one), which is CSS's own
    background-position, so /live shows it over the player with the numbers the server draws it with."""
    try:
        x, y, size = (round(float(p[k]), 1) for k in ('x', 'y', 'size'))
    except (TypeError, KeyError, ValueError, OverflowError):
        return None
    return {'x': x, 'y': y, 'size': size} if 0 <= x <= 100 and 0 <= y <= 100 and GFX_SIZE[0] <= size <= GFX_SIZE[1] else None


def gfx_load(stage):
    """The stage's graphics as saved: {'layers': [{id, name, on, sha256, w, h, alpha, at, and from /live's editor place,
    text, look}], 'of', 'sha256'}. None saved = no layers. A record that cannot be read raises: read as "no graphics",
    the next save would write the list back empty."""
    try:
        st = json.loads(gfx_paths(stage)[0].read_text())
    except FileNotFoundError:
        return {'layers': [], 'of': None, 'sha256': None}
    except (OSError, ValueError) as e:
        raise ClipError(f'อ่านรายการกราฟิกของเวที {stage} ไม่ได้ ({type(e).__name__}) แจ้งผู้ดูแลก่อนแก้กราฟิกของเวทีนี้')
    if not isinstance(st, dict) or not isinstance(st.get('layers'), list) or not all(
            isinstance(x, dict) and isinstance(x.get('id'), str) and CLIP_ID_RE.match(x['id']) and isinstance(x.get('on'), bool)
            and isinstance(x.get('sha256'), str) and re.fullmatch(r'[0-9a-f]{64}', x['sha256'])
            and (x.get('place') is None or gfx_place(x['place'])) for x in st['layers']):
        raise ClipError(f'รายการกราฟิกของเวที {stage} บนดิสก์ผิดรูป แจ้งผู้ดูแลก่อนแก้กราฟิกของเวทีนี้')
    return st


def gfx_of(logo, layers):
    """What a drawn picture was drawn from: the logo (file, corner, size) and the ticked graphics in order, each with its
    place when it has one."""
    return [logo and [logo['sha256'], logo['corner'], logo['size']],
            [[x['id'], x['sha256'], *([x['place']] if x.get('place') else [])] for x in layers if x.get('on')]]


def gfx_conf(stage, quick=False):
    """logo_conf under LOGO_GFX: the stage's drawn picture, its raw twin and their record, read together (RESTREAM_LOCK
    held: gfx_commit swaps the three under it). 'any': something is drawn on it - a stage whose graphics were all unticked on
    air goes on with an empty picture, but nothing STARTS with one (logo_admit).
    quick (the page's poll): the twin by its size only, not 5 MB hashed every two seconds for every open page."""
    js, png = gfx_paths(stage)
    try:
        st = json.loads(js.read_text())
    except FileNotFoundError:
        try:
            has_logo = logo_own(stage, missing_ok=True) is not None
        except ClipError:
            has_logo = True
        if has_logo:      # a logo is saved but its picture never was (the draw at start-up failed): not "nothing set up"
            raise ClipError(f'ภาพกราฟิกของเวที {stage} ยังไม่ถูกวาด (วาดตอนเริ่มแอปไม่สำเร็จ ดูบันทึกของแอป) บันทึกโลโก้ของเวทีอีกครั้ง')
        raise ClipError(f'เวที {stage} ยังไม่มีโลโก้หรือกราฟิก: ตั้งโลโก้หรือเพิ่มกราฟิกของเวทีก่อน หรือเอาติ๊ก "ใส่โลโก้" ออกจากช่องนี้')
    except (OSError, ValueError) as e:
        raise ClipError(f'อ่านภาพกราฟิกของเวที {stage} ไม่ได้ ({type(e).__name__}) บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง')
    try:
        raw = png.read_bytes()
    except FileNotFoundError:
        raise ClipError(f'ภาพกราฟิกของเวที {stage} ที่บันทึกไว้หายจากดิสก์ บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง')
    except OSError as e:
        raise ClipError(f'อ่านภาพกราฟิกของเวที {stage} ไม่ได้ ({type(e).__name__}) บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง')
    of = st.get('of') if isinstance(st, dict) else None
    if not isinstance(of, list) or len(of) != 2 or hashlib.sha256(raw).hexdigest() != st.get('sha256'):
        raise ClipError(f'ภาพกราฟิกของเวที {stage} บนดิสก์ไม่ตรงกับที่บันทึกไว้ บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง')
    twin = gfx_raw(png)
    try:
        ok = (twin.stat().st_size == GFX_RAW_BYTES and isinstance(st.get('raw'), str)
              and (quick or hashlib.sha256(twin.read_bytes()).hexdigest() == st['raw']))
    except OSError:
        ok = False
    if not ok:      # (a record from before the twin existed has none: gfx_boot draws it)
        raise ClipError(f'ภาพกราฟิกของเวที {stage} ฉบับที่ตัวใส่โลโก้อ่าน หายหรือไม่ตรงกับที่บันทึกไว้ บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง')
    return {'path': str(png), 'raw': str(twin), 'full': True, 'any': bool(of[0] or of[1]), 'sha256': st['sha256']}


def gfx_opaque(png):
    """True when no pixel of the file is even partly transparent: ffmpeg's own reading of its alpha (signalstats YMIN of
    alphaextract = 255; measured on 9.1: a colour-type-6 file with every alpha 255 says 255, one transparent pixel says 0).
    The header's alpha channel says only that the file CAN be transparent. Unreadable = refused, never guessed."""
    try:
        r = subprocess.run(LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'error', '-i', str(png), '-vf',
                                          'format=rgba,alphaextract,signalstats,metadata=mode=print:key=lavfi.signalstats.YMIN:file=-',
                                          '-frames:v', '1', '-f', 'null', '-'],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=60)
    except subprocess.TimeoutExpired:
        raise BadRequest('ตรวจว่ากราฟิกมีส่วนโปร่งใสไหมไม่ได้ (ffmpeg ไม่ตอบใน 60 วินาที) จึงไม่บันทึก')
    m = re.search(r'lavfi\.signalstats\.YMIN=(\d+)', r.stdout)
    if r.returncode or not m:
        raise BadRequest('ตรวจว่ากราฟิกมีส่วนโปร่งใสไหมไม่ได้ จึงไม่บันทึก: ' + ' / '.join(tidy(x)[-160:] for x in r.stderr.strip().splitlines()[-2:]))
    return int(m[1]) >= 255


def gfx_stale(stage):
    """LOGO_GFX: why the stage's drawn picture is not what its logo and its ticks say now, or None. gfx_conf only proves the
    picture is the one its record names; the logo's own files are swapped one step before the commit that redraws it, and a
    failure between the two (a full disk, an I/O error) leaves the page on the new logo with the old one on air. gfx_boot and
    the next save heal it. RESTREAM_LOCK held. It never stops a channel that is sending - only a start, and the page, say it."""
    st = gfx_load(stage)
    if not gfx_paths(stage)[0].exists():
        return None     # nothing saved: gfx_conf says so
    if json.loads(json.dumps(gfx_of(logo_own(stage, missing_ok=True), st['layers']))) == st.get('of'):
        return None
    return (f'ภาพกราฟิกของเวที {stage} ที่ออกอากาศไม่ตรงกับโลโก้/กราฟิกที่บันทึกไว้ตอนนี้ (บันทึกครั้งก่อนค้างครึ่งทาง) '
            'บันทึกโลโก้หรือกราฟิกของเวทีอีกครั้ง')


def gfx_compose_cmd(logo, files, out, places=()):
    """ffmpeg drawing what goes over the picture into ONE transparent CANVAS_W x CANVAS_H PNG: the ticked graphics in
    their order, each fitted whole into the frame and centred (a 16:9 file fills it) or, where places (one per file) says
    so, at its own size and place (gfx_place), then the logo on top by
    logo_filter's own arithmetic. format=rgb: the overlay keeps the alpha it is handed (measured on 9.1: empty stays
    0,0,0,0 and a 50 % band stays 127; drawn over a picture it is the layers overlaid one by one but for 0.2 % of the
    values, at edges)."""
    cmd = LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-y', '-f', 'lavfi',
                         '-i', f'color=c=black@0.0:s={CANVAS_W}x{CANVAS_H},format=rgba']
    chain, last = [], '0:v'
    for i, f in enumerate(files, 1):
        cmd += ['-i', str(f)]
        at = places[i - 1] if places else None
        size, x, y = ((f'w={round(CANVAS_W * at["size"] / 100)}:h=-1', f'(W-w)*{at["x"]}/100', f'(H-h)*{at["y"]}/100') if at
                      else (f'{CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=decrease', '(W-w)/2', '(H-h)/2'))
        chain.append(f'[{i}:v]scale={size}[g{i}];[{last}][g{i}]overlay=x={x}:y={y}:format=rgb[o{i}]')
        last = f'o{i}'
    if logo:
        n = len(files) + 1
        x, y = logo_xy(logo['corner'])
        cmd += ['-i', logo['path']]
        chain.append(f'[{n}:v]scale=w={CANVAS_W * int(logo["size"]) // 100}:h=-1[lg];[{last}][lg]overlay=x={x}:y={y}:format=rgb[o{n}]')
        last = f'o{n}'
    return cmd + (['-filter_complex', ';'.join(chain), '-map', f'[{last}]'] if chain else ['-map', '0:v']) + [
        '-frames:v', '1', '-update', '1', '-pix_fmt', 'rgba', str(out)]


def gfx_render(cmd, out, what):
    """One still drawn by ffmpeg. What it could not draw - or drew while its PNG decoder had something to say (on air
    that cuts the encoder) - raises, with the file gone."""
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=60)
        said = [x for x in r.stderr.splitlines() if logo_dec_line(x)]
        why = (said or r.stderr.strip().splitlines())[-2:] if r.returncode or said else None
    except subprocess.TimeoutExpired:
        why = ['ffmpeg ไม่ตอบใน 60 วินาที']
    if why is not None or not out.exists() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        raise BadRequest(f'ffmpeg {what}ไม่ได้ จึงไม่บันทึก: ' + ' / '.join(tidy(x)[-160:] for x in (why or ['ไม่ได้ภาพ'])))


def gfx_build(stage, layers, logo):
    """Draw the stage's picture from this logo (None: no logo) and these layers into a temporary file, the encoder's
    rules applied to it as to an upload (png_check), and its raw twin from that file (gfx_raw: what the encoder reads).
    -> (file, its sha256, the twin's sha256). Runs ffmpeg: never under RESTREAM_LOCK.
    A ticked graphic whose file is gone or changed raises; nothing is changed by a build that fails."""
    files, places = [], []
    for x in layers:
        if x.get('on'):
            f = gfx_paths(stage, x['id'])[0]
            try:
                ok = hashlib.sha256(f.read_bytes()).hexdigest() == x.get('sha256')
            except OSError:
                ok = False
            if not ok:
                raise ClipError(f'ไฟล์กราฟิก "{x.get("name")}" บนดิสก์หายหรือไม่ตรงกับที่อัปโหลดไว้ ลบชิ้นนี้แล้วอัปโหลดใหม่')
            files.append(f)
            places.append(gfx_place(x.get('place')))
    GFX.mkdir(parents=True, exist_ok=True)
    tmp = GFX / f'.{stage}.{uuid.uuid4().hex[:8]}.png'
    gfx_render(gfx_compose_cmd(logo, files, tmp, places), tmp, 'ประกอบภาพกราฟิก')
    try:
        raw = tmp.read_bytes()
        w, h, alpha = png_check(raw, GFX_MAX_PX, 'กราฟิก')
        if (w, h, alpha) != (CANVAS_W, CANVAS_H, True):
            raise BadRequest(f'ภาพกราฟิกที่ประกอบได้ผิดขนาด ({w}x{h}) จึงไม่บันทึก')
        twin = gfx_raw(tmp)
        gfx_render(LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-y', '-i', str(tmp), '-vf', GFX_RAW_VF,
                                  '-frames:v', '1', '-f', 'rawvideo', str(twin)], twin, 'แปลงภาพกราฟิกให้ตัวใส่โลโก้')
        yuva = twin.read_bytes()
        if len(yuva) != GFX_RAW_BYTES:      # (a short one stalls the encoder that reads it: never swapped in)
            raise BadRequest(f'ภาพกราฟิกฉบับที่ตัวใส่โลโก้อ่านผิดขนาด ({len(yuva)} ไบต์) จึงไม่บันทึก')
    except BaseException:
        gfx_drop(tmp)
        raise
    return tmp, hashlib.sha256(raw).hexdigest(), hashlib.sha256(yuva).hexdigest()


def gfx_drop(tmp):
    """A built picture that was not swapped in (or was: then there is nothing left to remove), with its twin."""
    for f in (tmp, gfx_raw(tmp)):
        f.unlink(missing_ok=True)


def gfx_commit(stage, layers, logo, tmp, sha, raw_sha):
    """The drawn picture, its raw twin and the record that describes them, swapped in together. RESTREAM_LOCK held by the
    caller (with whatever else changes in the same breath: save_logo's own three files)."""
    js, png = gfx_paths(stage)
    tmp_js = GFX / f'.{stage}.{uuid.uuid4().hex[:8]}.json'
    try:
        tmp_js.write_text(json.dumps({'layers': layers, 'of': gfx_of(logo, layers), 'sha256': sha, 'raw': raw_sha, 'at': time.time()}, ensure_ascii=False))
        os.replace(gfx_raw(tmp), gfx_raw(png))       # (the encoder on air reads this one again within the second)
        os.replace(tmp, png)
        os.replace(tmp_js, js)
    finally:
        tmp_js.unlink(missing_ok=True)
    GFX_REV[stage] = GFX_REV.get(stage, 0) + 1


def gfx_sync(stage):
    """The stage's drawn picture brought in line with its logo and its ticked graphics, when it is not: a logo saved
    before LOGO_GFX was switched on, or files left half-swapped by a crash. At start-up (gfx_boot)."""
    with GFX_SAVE:
        with RESTREAM_LOCK:
            st, logo = gfx_load(stage), logo_own(stage, missing_ok=True)
            try:
                if gfx_conf(stage) and st.get('of') == json.loads(json.dumps(gfx_of(logo, st['layers']))):
                    return False
            except ClipError:
                pass
            if not logo and not st['layers'] and not gfx_paths(stage)[0].exists():
                return False               # a stage with nothing to draw and nothing saved stays without a picture
        tmp, sha, raw_sha = gfx_build(stage, st['layers'], logo)
        try:
            with RESTREAM_LOCK:
                gfx_commit(stage, st['layers'], logo, tmp, sha, raw_sha)
        finally:
            gfx_drop(tmp)
    return True


def gfx_boot():
    """Before anything is resumed: every stage with a logo or graphics has its picture. One that cannot be drawn is said
    in the log and again by every start of a logo channel of that stage (gfx_conf)."""
    names = {f.stem for d in (LOGOS, GFX) if d.exists() for f in d.glob('*.json')}
    for stage in sorted(n for n in names if NAME_RE.match(n)):
        try:
            if gfx_sync(stage):
                log.info('gfx %s: drew the stage\'s picture', stage)
        except (ClipError, BadRequest, OSError) as e:
            log.error('gfx %s: the stage\'s picture could not be drawn: %s', stage, e)
        except Exception:  # noqa: BLE001 - one stage's record must never keep the app, and every other stage, from starting
            log.exception('gfx %s: the stage\'s picture could not be drawn', stage)
    try:
        gfx_sweep()
    except Exception:  # noqa: BLE001 - tidying is never worth the start
        log.exception('gfx: sweeping the leftovers of an interrupted save failed')


def gfx_sweep():
    """What a crash in the middle of a save leaves in GFX: its temp files (dot files nothing names) and the layer files no
    record lists (an upload written before its commit, a delete killed after it). Only at start-up, before anything saves;
    a stage whose record cannot be read, or has none, keeps all its layer files for whoever repairs it."""
    if not GFX.exists():
        return
    keep = {}
    for f in GFX.glob('*.json'):
        if f.name.startswith('.'):
            continue
        try:
            keep[f.stem] = {x['id'] for x in gfx_load(f.stem)['layers']}
        except (ClipError, BadRequest, OSError):
            keep[f.stem] = None
    for f in GFX.iterdir():
        m = re.fullmatch(r'([a-z0-9_-]{1,32})\.([0-9a-f]{32})(\.thumb)?\.png', f.name)
        if f.name.startswith('.') or (m and keep.get(m[1]) is not None and m[2] not in keep[m[1]]):
            # (a stage with layer files and no record at all is kept too: the record is the only thing that names them, and
            # a volume restored without it must not lose its uploads at the next start)
            try:
                f.unlink(missing_ok=True)
                log.warning('gfx: removed %s (left by a save that did not finish)', f.name)
            except OSError as e:
                log.error('gfx: could not remove %s: %s', f.name, e)


def gfx_stages():
    """Stages with graphics saved, for the page's list. A record without any (a logo removed on air leaves the empty
    picture its encoder is reading) lists nothing; one that cannot be read does, and gfx_view says why."""
    out = set()
    for f in GFX.glob('*.json') if GFX.exists() else ():
        try:
            if json.loads(f.read_text()).get('layers'):
                out.add(f.stem)
        except (OSError, ValueError, AttributeError):
            out.add(f.stem)
    return out


def gfx_view(stage):
    """What the page shows of a stage's graphics. A record that cannot be read is said, not "no graphics". rev: which
    drawn picture the record names (the page's cache key); whether that picture is intact on disk is logo_view's word."""
    v = {'layers': [], 'max': GFX_MAX_LAYERS, 'max_mb': GFX_MAX_BYTES >> 20, 'rev': None, 'error': None}
    try:
        with RESTREAM_LOCK:     # (never between gfx_commit's two renames)
            st = gfx_load(stage)
        v['layers'] = [{**{k: x.get(k) for k in ('id', 'name', 'on', 'w', 'h', 'alpha', 'at')},
                        **{k: x[k] for k in ('place', 'text', 'look') if x.get(k)}} for x in st['layers']]
        v['rev'] = str(st.get('sha256') or '')[:12] or None
    except (ClipError, BadRequest) as e:
        v['error'] = str(e)
    return v


def save_gfx(stage, body):
    """A stage's graphics (LOGO_GFX). {data, name}: one more PNG, unticked unless on says so - an upload alone
    never reaches the air; it fills the frame unless a place comes with it (gfx_place). {id, on}: tick it on or off. {id, remove}: take it away.
    {id, place}: move or resize it. {id, data}: another picture for it, its tick, place and turn in the list kept. text
    and look (/live's editor draws a bar from words): kept beside the picture so that the page can open them again, never
    drawn by the server. Every change redraws the stage's one picture with the
    real ffmpeg before anything is written, so what cannot be drawn is refused now, not on air; and it may be made while
    logo channels are sending - their encoder reads the new picture within seconds."""
    if not LOGO_GFX:
        raise ClipError('เซิร์ฟเวอร์นี้ยังไม่เปิดใช้กราฟิกเต็มจอ (LOGO_GFX=1)')
    gfx_paths(stage)
    made, gone, tmp, note = [], None, None, None
    with GFX_SAVE:
        try:
            with RESTREAM_LOCK:
                st, logo = gfx_load(stage), logo_own(stage, missing_ok=True)
            layers = [dict(x) for x in st['layers']]
            data, lid = body.get('data'), body.get('id')
            cur = next((x for x in layers if x['id'] == lid), None)
            if not cur and (data is None or lid is not None):
                raise BadRequest('ไม่พบกราฟิกนี้ อาจถูกลบไปแล้ว โหลดหน้าใหม่')
            place = gfx_place(body.get('place'))
            if body.get('place') is not None and not place:
                raise BadRequest(f'ตำแหน่งหรือขนาดของกราฟิกไม่ถูกต้อง (ขนาด {GFX_SIZE[0]} ถึง {GFX_SIZE[1]} % ของความกว้างภาพ)')
            if data is not None:
                if not cur and len(layers) >= GFX_MAX_LAYERS:
                    raise BadRequest(f'เวทีหนึ่งมีกราฟิกได้ไม่เกิน {GFX_MAX_LAYERS} ชิ้น ลบชิ้นที่ไม่ใช้ก่อน')
                # (half an emoji, cut by a page's slice(0, 40), cannot be written as UTF-8: the save would fail on every try)
                name = re.sub(r'[\x00-\x1f\x7f\ud800-\udfff]', '', str(body.get('name') or (cur or {}).get('name') or '')).strip()[:40]
                if not name:
                    raise BadRequest('ตั้งชื่อกราฟิกก่อน (เช่น "แถบชื่อรายการ")')
                try:
                    raw = base64.b64decode(data, validate=True)
                except (ValueError, TypeError):
                    raise BadRequest('ไฟล์กราฟิกเสีย อ่านไม่ได้')
                if not raw:
                    raise BadRequest('ไฟล์กราฟิกว่างเปล่า (0 ไบต์) เลือกไฟล์ใหม่')
                if len(raw) > GFX_MAX_BYTES:
                    raise BadRequest(f'ไฟล์กราฟิกใหญ่เกิน {GFX_MAX_BYTES >> 20} MB')
                w, h, alpha = png_check(raw, GFX_MAX_PX, 'กราฟิก')
                lid = uuid.uuid4().hex
                png, thumb = gfx_paths(stage, lid)
                GFX.mkdir(parents=True, exist_ok=True)
                made += [png, thumb]
                png.write_bytes(raw)       # (not in the record yet: nothing reads it until the commit below names it)
                gfx_render(LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-y', '-i', str(png),
                                          '-vf', 'scale=960:540:force_original_aspect_ratio=decrease', '-frames:v', '1',
                                          '-update', '1', str(thumb)], thumb, 'วาดกราฟิกนี้')
                opaque = alpha and gfx_opaque(png)      # (a file with an alpha channel whose every pixel is solid covers just as much)
                new = {'id': lid, 'name': name, 'on': cur['on'] if cur else body.get('on') is True, 'sha256': hashlib.sha256(raw).hexdigest(), 'w': w, 'h': h,
                       'alpha': alpha and not opaque, 'at': time.time()}
                place = place or (cur or {}).get('place')
                if place:
                    new['place'] = place
                if body.get('text'):
                    new.update(text=re.sub(r'[\x00-\x09\x0b-\x1f\x7f\ud800-\udfff]', '', str(body['text']))[:200],
                               look=re.sub(r'[^a-z]', '', str(body.get('look') or ''))[:12])
                if cur:      # (a new id, so a new file: the old one is whole on disk until the record stops naming it)
                    layers[layers.index(cur)], gone = new, cur['id']
                else:
                    layers.append(new)
                # (one that was placed was placed by eye, over the picture: nothing to warn about)
                note = None if place else ' · '.join(filter(None, [
                    'ไฟล์นี้ไม่มีพื้นโปร่งใส: เปิดแล้วจะบังภาพเวทีทั้งหมดในส่วนที่ไฟล์คลุม' if not alpha else
                    'ไฟล์นี้มีช่องโปร่งใสแต่ทุกพิกเซลทึบ: เปิดแล้วจะบังภาพเวทีทั้งหมดในส่วนที่ไฟล์คลุม' if opaque else None,
                    None if w * CANVAS_H == h * CANVAS_W else f'ไฟล์นี้ {w}x{h} ไม่ใช่สัดส่วน 16:9: จะถูกย่อ/ขยายให้พอดีจอแล้ววางกลางภาพ'])) or None
                did = (f'เปลี่ยนภาพของกราฟิก "{name}" ({w}x{h})' if cur else
                       f'เพิ่มกราฟิก "{name}" ({w}x{h}) ' + ('และเปิดเลย' if new['on'] else 'ยังไม่เปิด'))
            else:
                if body.get('remove') is True:
                    layers.remove(cur)
                    gone = cur['id']
                    did = f'ลบกราฟิก "{cur.get("name")}"'
                elif isinstance(body.get('on'), bool):
                    cur['on'] = body['on']
                    did = f'{"เปิด" if cur["on"] else "ปิด"}กราฟิก "{cur.get("name")}"'
                elif place:
                    cur['place'] = place
                    did = f'ย้าย/ย่อขยายกราฟิก "{cur.get("name")}"'
                else:
                    raise BadRequest('คำสั่งกราฟิกไม่ถูกต้อง')
            tmp, sha, raw_sha = gfx_build(stage, layers, logo)
            with RESTREAM_LOCK:
                if logo_own(stage, missing_ok=True) != logo:
                    raise ClipError('โลโก้ของเวทีถูกแก้ระหว่างที่กำลังบันทึกกราฟิก กดใหม่อีกครั้ง')    # (save_logo holds GFX_SAVE too: not expected)
                gfx_commit(stage, layers, logo, tmp, sha, raw_sha)
                made = []
                on_air = bool(logo_users(stage))
                on_air = on_air and sha != st.get('sha256')     # (an upload, or an unticked one removed: the same picture)
                plain = [r['name'] for (st_, _), r in RESTREAM_RUN.items() if st_ == stage and not r.get('logo') and not r['stop'].is_set()]
                if plain and sha != st.get('sha256'):
                    note = ' · '.join(filter(None, [note, 'ช่องที่กำลังส่งอยู่แต่ไม่ได้ติ๊ก "ใส่โลโก้/กราฟิก" (' + ', '.join(map(str, plain))
                                                    + ') ไม่ได้กราฟิกนี้ ติ๊กได้เฉพาะตอนยังไม่ส่ง']))
                rs_event(stage, 'กราฟิก', did + (' (กำลังส่งอยู่: ภาพที่ออกเปลี่ยนในราว 10 วินาที)' if on_air else ''))
        finally:
            for f in made + ([tmp, gfx_raw(tmp)] if tmp else []):
                f.unlink(missing_ok=True)
        if gone:
            for f in gfx_paths(stage, gone):
                f.unlink(missing_ok=True)
    return {**gfx_view(stage), 'note': note, 'on_air': on_air}


def logo_cmd(stage, cfg, d, via):
    """The encoder: stage in, logo burnt in, x264 once, audio copied, out as a rolling HLS in d. "-reinit_filter 0"
    is not decoration: without it a resolution change in the middle of a show rebuilds the filter graph and ffmpeg
    carries on WITHOUT the logo, exit code 0 (measured on ffmpeg 8.1). With it the encoder ends at the change and is
    started again on the new size. The logo is one frame held by the overlay (no -loop: that hangs on a bad file)."""
    return LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2',
                          '-reinit_filter', '0', *restream_input(stage, via), *logo_png_input(cfg),
                          '-filter_complex', logo_filter(cfg, live=bool(cfg.get('full'))), '-map', '[v]', '-map', '0:a:0?',
                          '-c:v', 'libx264', '-preset', LOGO_PRESET, '-pix_fmt', 'yuv420p',
                          '-b:v', f'{LOGO_KBPS}k', '-maxrate', f'{LOGO_KBPS}k', '-bufsize', f'{2 * LOGO_KBPS}k',
                          '-force_key_frames', f'expr:gte(t,n_forced*{LOGO_SEG})', '-sc_threshold', '0',
                          '-c:a', 'copy', '-max_muxing_queue_size', '1024',
                          '-f', 'hls', '-hls_time', str(LOGO_SEG), '-hls_list_size', str(LOGO_LIST), '-hls_delete_threshold', '2',
                          '-hls_flags', 'delete_segments+omit_endlist+temp_file+independent_segments',
                          '-hls_segment_filename', str(d / 'seg_%05d.ts'), str(d / 'index.m3u8')]


def logo_input(feed):
    """What a logo destination's push reads instead of the stage: the encoder's playlist, at real-time pace, starting
    3 segments back (ffmpeg's default, pinned). Measured: at "-1" the reader runs into the playlist's end before every
    segment - a freeze of over a second, then a burst, on a row that says "sending"; at -3 it is steady."""
    return ['-readrate', '1', '-readrate_catchup', '10', '-live_start_index', '-3', '-max_reload', '1000',
            '-m3u8_hold_counters', '1000', '-i', feed]


def logo_users(stage):
    """The pushes of a stage that carry its logo and are not on their way out. Called with RESTREAM_LOCK held."""
    return [r for (st, _), r in RESTREAM_RUN.items() if st == stage and r.get('logo') and not r['stop'].is_set()]


def logo_admit(stage, who=None, resumed=False):
    """May a logo push of this stage start? Its logo must be there and intact, and the CPU must have room: one stage
    encoded at a time unless LOGO_MAX_STAGES says more. Pushes without the tick are never asked. RESTREAM_LOCK held.
    resumed: a push that was on air when the app restarted. Its stage's graphics may all have been unticked on air (the
    operator's own choice, and an encoder respawn goes on with that empty picture): a restart must not end it for that."""
    if LOGO_GFX and not resumed:
        why = gfx_stale(stage)
        if why:
            raise ClipError(why)
    if not logo_conf(stage).get('any', True) and not resumed:
        raise ClipError(f'เวที {stage} ไม่มีโลโก้และไม่มีกราฟิกที่เปิดอยู่: ตั้งโลโก้หรือเปิดกราฟิกอย่างน้อยหนึ่งชิ้นก่อน '
                        'หรือเอาติ๊ก "ใส่โลโก้" ออกจากช่องนี้')
    busy = {st for (st, _), r in RESTREAM_RUN.items() if r.get('logo') and not r['stop'].is_set()} | set(LOGO_RUN)
    if stage not in busy and len(busy) >= LOGO_MAX_STAGES:
        raise ClipError(f'ใส่โลโก้ได้ทีละ {LOGO_MAX_STAGES} เวที (ต้องเข้ารหัสภาพใหม่ เครื่องมีกำลังจำกัด) ตอนนี้เวที '
                        f'{", ".join(sorted(busy))} ใช้อยู่' + (f' จึงยังไม่เริ่ม "{who}"' if who else '')
                        + ' · ช่องที่ไม่ติ๊กใส่โลโก้เริ่มได้ตามปกติ')


def logo_feed(stage):
    """The playlist of the stage's logo encoder once a push can read it, None until then. Starts the encoder when
    none runs: it lives exactly as long as a logo push of the stage does. (LOGO_CANVAS: the canvas's out.m3u8, once
    it has had live picture.)"""
    with RESTREAM_LOCK:
        enc = LOGO_RUN.get(stage)
        if not enc:
            enc = LOGO_RUN[stage] = {'stage': stage, 'proc': None, 'dir': None, 'feed': None, 'status': 'starting', 'text': None,
                                     'via': 'srt', 'since': time.time(), 'spawned': time.time(), 'out_s': 0.0, 'advance_at': None,
                                     'lag': None, 'speed': None, 'dec_err': 0, 'warned': False, 'fed_at': None, 'bad_at': 0.0}
            if LOGO_CANVAS:
                enc.update(canvas=True, fps=None, inst=None, dying=None, hold=None, out=None, ever=False, edge=None, seq=0,
                           frames=0, items=[], last_live=None, published_at=None, shown=None, shown_since=None, out_at=None,
                           fills=deque(maxlen=200), lates=deque(maxlen=200), ends=deque(maxlen=200), end_why=None, fault=None,
                           slow_since=None, staged=None)
            try:
                threading.Thread(target=run_canvas if LOGO_CANVAS else run_logo, args=(stage,), daemon=True,
                                 name=f'logo-{stage}').start()
            except BaseException:
                LOGO_RUN.pop(stage, None)
                raise
        last3 = [x for _, x in enc['items'][-3:]] if enc.get('canvas') else []
        if last3 and sum(last3) < 3 * max(last3) - 0.5:
            # a push starts 3 pieces back: not from an instance's last piece (as short as 0.05 s), it would have up to 2 s
            # less to go on for as long as it runs (tick_sim.py). It waits for 3 whole pieces: 2-6 s, right after a drop
            return None
        return enc['feed']


def logo_cut(proc, why):
    """End one encoder process for a reason. The reason is written on that process, not on the stage's record: the
    watch may still be holding the old process when a new one has started, and a verdict about the old one must
    never land on the new one (it would be left running with "already cut" on it, for ever)."""
    if proc and proc.poll() is None and not proc.why:
        proc.why = why
        proc.kill()


def logo_kill(stage, why):
    with RESTREAM_LOCK:
        enc = LOGO_RUN.get(stage)
    if enc and enc.get('canvas'):
        # the pushes read the canvas's own playlist, not the instance: cutting the instance would fix nothing
        canvas_fault(enc, 'ช่องที่ใส่โลโก้อ่านภาพต่อเนื่อง (out.m3u8) ไม่ได้ซ้ำ ๆ ทั้งที่ตัวต่อภาพยังทำงาน แจ้งผู้ดูแล')
        return
    logo_cut(enc and enc.get('proc'), why)


def logo_ok(stage):
    """Is the stage's logo feed there and its encoder not being cut? (A push is judged only while this holds.) The
    canvas: it has had live picture and its published edge is not CANVAS_STUCK under its lead - whatever its current
    instance is doing."""
    enc = LOGO_RUN.get(stage)
    if enc and enc.get('canvas'):
        return bool(enc['feed'] and enc['edge'] and enc['edge'] - time.time() > CANVAS_LEAD - CANVAS_STUCK)
    proc = enc and enc.get('proc')
    return bool(enc and enc['feed'] and proc and proc.poll() is None and not proc.why)


def logo_drop(stage):
    """The feed has ended: every push reading it is cut now (killed 'logo': not its doing, run_push says so) instead of
    sitting on a dead playlist until its own stall check blames the destination."""
    with RESTREAM_LOCK:
        runs = [r for (st, _), r in RESTREAM_RUN.items() if st == stage and r.get('logo')]
    for r in runs:
        proc = r.get('proc')
        if proc and proc.poll() is None and not r['killed'] and not r['stop'].is_set():
            r['killed'] = 'logo'
            proc.kill()


def logo_segments(d):
    try:
        return (d / 'index.m3u8').read_text().count('#EXTINF')
    except OSError:
        return 0


def logo_read(enc, proc, stage, fed):
    """An encoder's stderr to its end - run_logo's and run_canvas's alike: progress and speed onto enc, the logo's own
    decoder cuts it ('logo'), a broken picture coming in is said in the bar, a messy sender's timestamp chatter is counted.
    fed(now) runs at every progress block (run_logo makes its feed there). -> the last lines, which explain an end"""
    tail, ts_warn = deque(maxlen=8), 0
    for line in proc.stderr:
        line = line.strip()
        if PROGRESS_RE.match(line):
            k, _, v = line.partition('=')
            now = time.time()
            if k == 'out_time_us' and v.strip().isdigit() and int(v) / 1e6 > enc['out_s']:
                enc.update(out_s=int(v) / 1e6, advance_at=now)
            elif k == 'speed' and re.match(r'\s*[0-9.]+x$', v):
                enc['speed'] = float(v.strip()[:-1])
            elif k == 'progress':
                fed(now)
                if enc['warned'] and enc['fed_at'] and now - max(enc['fed_at'], enc['bad_at']) > LOGO_CALM:    # (calm since the LAST trouble)
                    enc['warned'] = False
                    set_warning(f'logo:{stage}', None)
            continue
        line = redact(line, MEDIAMTX_API_PASS)
        if logo_dec_line(line):
            # the logo's own decoder complains: frames may be leaving WITHOUT it. Not one more.
            logo_cut(proc, 'logo')
        elif '[png @' in line or 'dec:png' in line:
            # a colour tag of the logo file (LOGO_COLOUR_TAGS), said on every spawn: drawn the same, so never
            # the first words of a failure that has another cause (a lost stage read would read as "the logo")
            continue
        elif logo_chatter(line):
            continue
        elif enc['fed_at'] and re.search(r'error while decoding|concealing \d+', line):
            # after the start, a broken picture coming IN: the read of the stage is falling behind
            enc['dec_err'] += 1
            enc['bad_at'] = time.time()
            if enc['dec_err'] in (5, 50, 500) or (enc['dec_err'] > 5 and not enc['warned']):
                enc['warned'] = True
                text = (f'ตัวใส่โลโก้ของเวที {stage} อ่านภาพจากเวทีได้ไม่ครบ ({enc["dec_err"]} ครั้ง) ภาพที่ช่องใส่โลโก้อาจแตก: '
                        'เครื่องอาจเข้ารหัสไม่ทัน เอาติ๊กใส่โลโก้ออกแล้วเริ่มส่งใหม่ถ้าไม่หาย')
                set_warning(f'logo:{stage}', text)
                rs_event(stage, 'โลโก้', text)
            continue
        elif 'Invalid DTS' in line or 'Non-monotonic DTS' in line or 'Invalid timestamps' in line:
            # as in run_push: ffmpeg says this for every packet of a sender with messy timestamps. Counted,
            # not logged one by one, and kept out of the lines that explain a failure
            ts_warn += 1
            if ts_warn in (1, 100, 1000) or ts_warn % 10000 == 0:
                log.warning('logo %s: sender timestamps out of order, %d so far in this run (%s)', stage, ts_warn, line[-160:])
            continue
        if line:
            log.info('logo %s: %s', stage, line[-300:])
            if not REPEATED_RE.match(line):
                tail.append(tidy(line)[-200:])
    return tail


def run_logo(stage):
    """The stage's one logo encoder, for as long as a logo push of the stage lives. Whatever goes wrong ends loudly on
    those pushes - retrying with the reason in the yellow bar, or stopped for good - and never as a push that goes out
    without the logo: they have no other input."""
    enc = LOGO_RUN[stage]
    fails, fail_since, ever, fatal, unread, shape_said = 0, None, False, None, 0, False
    read_ends = deque(maxlen=RESTREAM_READ_ENDS)
    try:
        while True:
            with RESTREAM_LOCK:
                if not logo_users(stage):
                    LOGO_RUN.pop(stage, None)    # decided and removed under one lock: a push starting now starts a new one
                    return
            if stage_flow(stage)['flowing'] is not True:
                enc.update(status='waiting', text='รอสัญญาณเวที', feed=None)   # (the pushes wait for the stage themselves)
                fails, fail_since = 0, None      # as run_push: what happened before the stage went away is another episode
                time.sleep(0.5)
                continue
            try:
                with RESTREAM_LOCK:
                    cfg = logo_conf(stage)       # the file's sha256 again, before EVERY spawn
                LOGO_TMP.mkdir(parents=True, exist_ok=True)
                need = LOGO_KBPS * 125 * LOGO_SEG * (LOGO_LIST + 6)
                if shutil.disk_usage(LOGO_TMP).free < need:
                    raise ClipError(f'ที่พักภาพใส่โลโก้ ({LOGO_TMP}) เหลือไม่พอ (ต้องการ {need >> 20} MB)')
                d = LOGO_TMP / f'{stage}-{uuid.uuid4().hex[:8]}'
                d.mkdir()
            except (ClipError, BadRequest, OSError) as e:
                fatal = str(e)
                return
            if LOGO_GFX and not shape_said:
                shape_said = True
                threading.Thread(target=shape_watch, args=(stage, enc), daemon=True, name=f'shape-{stage}').start()
            enc.update(proc=None, dir=d, feed=None, spawned=time.time(), out_s=0.0, advance_at=None, lag=None, speed=None,
                       dec_err=0, fed_at=None, bad_at=0.0, status='starting', text=enc['text'] if enc['status'] == 'retrying' else None)
            rc = None
            proc = subprocess.Popen(logo_cmd(stage, cfg, d, enc['via']), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, errors='replace')
            proc.why = None      # why it was cut, if it is (logo_cut)
            enc['proc'] = proc

            def fed(now):
                if not enc['feed'] and logo_segments(d) >= LOGO_MIN_SEGS:
                    enc.update(feed=str(d / 'index.m3u8'), status='streaming', text=None, since=now, fed_at=now)
            try:
                tail = logo_read(enc, proc, stage, fed)
                rc = proc.wait()
            finally:
                if proc.poll() is None:
                    proc.kill()
                enc.update(proc=None, feed=None)
                logo_drop(stage)                 # nobody keeps reading a feed that has ended
                shutil.rmtree(d, ignore_errors=True)
                with LOCK:
                    LOGO_LIVE.pop(stage, None)
            killed, fed_at = proc.why, enc['fed_at']
            if fed_at and time.time() - fed_at >= REPLAY_STEADY:
                ever = True
                # cut as too slow at the watch's first looks: it never kept real time, so this was no good spell (that
                # verdict only comes a window after the feed: counted as one, it would restart for ever, bar at "1")
                if not (killed == 'behind' and time.time() - fed_at < 2 * RESTREAM_LAG_WINDOW):
                    fails, fail_since = 0, None     # a good spell: whatever follows is a new episode
            if killed == 'idle':
                continue                         # (its last push left: the top of the loop ends the thread)
            sample_stages()
            if stage_flow(stage)['flowing'] is not True:
                continue                         # the stage went away: nobody's failure (the pushes wait for it too)
            fails += 1
            fail_since = fail_since or time.time()
            # a feed this side calls fine and the pushes cannot read: twice running is not a blip (and a "good spell"
            # of such a feed must not reset the count, or it would restart for ever)
            unread = unread + 1 if killed == 'unread' else 0
            cant_open = any('Error opening input' in t for t in tail)
            err = ({'connect': f'ภาพใส่โลโก้ไม่ออกภายใน {LOGO_CONNECT:g} วินาที',
                    'stall': f'ตัวใส่โลโก้ค้าง ไม่มีภาพออก {RESTREAM_STALL:g} วินาที',
                    'behind': f'เข้ารหัสไม่ทันเวลาจริง (CPU ไม่พอ ความเร็ว {enc["speed"] or "?"}x): ตัดแล้วเริ่มใหม่',
                    'logo': LOGO_RETRY if LOGO_GFX else LOGO_BAD,
                    'unread': 'ช่องที่ใส่โลโก้อ่านภาพจากตัวใส่โลโก้ไม่ได้'}.get(killed)
                   or ' / '.join(list(tail)[:4]) or f'ffmpeg จบด้วยรหัส {rc}')
            read_end = not killed and rc == 0 and not cant_open
            if read_end:
                err = 'การอ่านสัญญาณเวทีของตัวใส่โลโก้หลุดทั้งที่เวทียังส่งอยู่ (เครื่องส่งอาจเริ่มส่งใหม่หรือเปลี่ยนความละเอียด)'
                # the READ of the stage ended while the stage is fine: the same rule as a push (see run_push)
                read_ends.append(time.time())
                if (enc['via'] == 'srt' and not RESTREAM_SOURCE and len(read_ends) == RESTREAM_READ_ENDS
                        and read_ends[-1] - read_ends[0] < 60):
                    enc['via'] = 'rtsp'
                    rs_event(stage, 'โลโก้', RTSP_NOTE)
            # (a clean end of the read is not counted towards "never worked": as in run_push, or the RTSP switch above -
            # which needs three of them - could never be reached from a cold start)
            if (killed == 'logo' and not LOGO_GFX) or unread >= 2 or (not ever and fails >= 2 and not read_end) or time.time() - fail_since > RESTREAM_GIVEUP:
                fatal = LOGO_BAD if killed == 'logo' else err     # (the file was cut on and has not come back: now it IS broken or lost)
                return
            text = f'ตัวใส่โลโก้ของเวที {stage} หยุด: {err} (ครั้งที่ {fails} กำลังเริ่มใหม่ ช่องที่ใส่โลโก้ขาดช่วงสั้น ๆ)'
            enc.update(status='retrying', text=text, warned=True)
            set_warning(f'logo:{stage}', text)
            rs_event(stage, 'โลโก้', text)
            end = time.time() + RESTREAM_BACKOFF[min(fails, len(RESTREAM_BACKOFF)) - 1]
            while time.time() < end:
                with RESTREAM_LOCK:
                    if not logo_users(stage):
                        break
                time.sleep(0.05)
    except Exception as e:  # noqa: BLE001 - said on every logo destination, never left "connecting"
        log.exception('logo %s crashed', stage)
        fatal = f'ตัวใส่โลโก้ขัดข้อง ({type(e).__name__}: {redact(str(e), MEDIAMTX_API_PASS)})'
    finally:
        with RESTREAM_LOCK:
            if LOGO_RUN.get(stage) is enc:
                LOGO_RUN.pop(stage, None)
            ids = [r['id'] for r in logo_users(stage)] if fatal else []
        set_warning(f'logo:{stage}', None)
        set_warning(f'logo:{stage}:shape', None)
        if fatal:
            reason = (f'ใส่โลโก้ไม่ได้: {fatal} · ไม่ส่งออกแบบไม่มีโลโก้แทน '
                      '(แก้แล้วกดเริ่มใหม่ หรือเอาติ๊ก "ใส่โลโก้" ออกจากช่องนี้)')
            rs_event(stage, 'โลโก้', reason)
            stop_restream(stage, ids, reason, 'system')


def save_logo(stage, body):
    """A stage's logo: a PNG (transparent background welcome), a corner, and a size in % of the picture's width. The
    file is checked here in Python AND drawn once by the real ffmpeg with the real filter - that drawing is the
    preview the page shows, so what cannot be drawn is refused now, not on air. No "data" keeps the image (corner
    and size only); remove takes the logo away. Fixed while a logo channel of the stage is sending - but under LOGO_GFX
    the stage's one picture is drawn again with the new logo and swapped in with it, and the encoder on air reads it."""
    if not LOGO_GFX:
        return save_logo_do(stage, body)
    with GFX_SAVE:      # one save at a time, save_gfx's too: the picture is drawn from one logo and one list
        return save_logo_do(stage, body)


def save_logo_do(stage, body):
    png, js, prev = logo_paths(stage)
    built = []      # LOGO_GFX: [layers, logo, the stage's picture drawn with this logo, its sha256] (gfx_commit's arguments)

    def in_use():
        if LOGO_GFX:
            return      # (the encoder reads the stage's picture again within the second)
        if stage in LOGO_RUN or any(st == stage and r.get('logo') for (st, _), r in RESTREAM_RUN.items()):
            raise ClipError('มีช่องของเวทีนี้กำลังส่งแบบใส่โลโก้อยู่ (โลโก้ถูกล็อกตอนเริ่มส่ง) หยุดช่องที่ใส่โลโก้ก่อนแล้วค่อยแก้')

    def draw(logo):     # ffmpeg: before the lock, never under it
        with RESTREAM_LOCK:
            layers = gfx_load(stage)['layers']
        built[:] = [layers, logo, *gfx_build(stage, layers, logo)]
    try:
        if LOGO_GFX and body.get('remove') and (js.exists() or gfx_paths(stage)[0].exists()):
            draw(None)      # (an empty picture when no graphic is ticked: an encoder on air goes on reading it)
        with RESTREAM_LOCK:
            in_use()
            ticked = [d.get('name') for d in load_dests(stage) if d.get('logo')]
            if body.get('remove'):
                for f in (js, png, prev):     # (the json first: without it there is no logo, whatever else is left)
                    try:
                        f.unlink()
                    except FileNotFoundError:
                        pass
                if built:
                    gfx_commit(stage, *built)
                rs_event(stage, 'โลโก้', 'ลบโลโก้ของเวที')
                bare = ticked and not (built and any(x.get('on') for x in built[0]))     # (graphics still ticked: it starts)
                return {**logo_view(stage), 'note': (f'ช่องที่ติ๊กใส่โลโก้ไว้ ({", ".join(map(str, ticked))}) จะเริ่มส่งไม่ได้'
                                                     f'จนกว่าจะตั้งโลโก้ใหม่{" เปิดกราฟิกสักชิ้น " if LOGO_GFX else ""}หรือเอาติ๊กออก') if bare else None}
        corner, size = body.get('corner'), body.get('size')
        if not isinstance(corner, str) or corner not in LOGO_CORNERS:     # (a list is unhashable: a 400, not a dropped connection)
            raise BadRequest('เลือกมุมของโลโก้: บนซ้าย บนขวา ล่างซ้าย หรือล่างขวา')
        if not isinstance(size, int) or isinstance(size, bool) or not LOGO_SIZE[0] <= size <= LOGO_SIZE[1]:
            raise BadRequest(f'ขนาดโลโก้ต้องอยู่ระหว่าง {LOGO_SIZE[0]} ถึง {LOGO_SIZE[1]} % ของความกว้างภาพ')
        data = body.get('data')
        if data is not None:      # sent at all = a file was chosen: an empty one is refused, never read as "keep the old image"
            try:
                raw = base64.b64decode(data, validate=True)
            except (ValueError, TypeError):
                raise BadRequest('ไฟล์โลโก้เสีย อ่านไม่ได้')
            if not raw:
                raise BadRequest('ไฟล์โลโก้ว่างเปล่า (0 ไบต์) เลือกไฟล์ใหม่')
            if len(raw) > LOGO_MAX_BYTES:
                raise BadRequest(f'ไฟล์โลโก้ใหญ่เกิน {LOGO_MAX_BYTES >> 20} MB')
        elif body.get('builtin'):
            try:
                raw = LOGO_BUILTIN.read_bytes()
            except FileNotFoundError:
                raise ClipError(f'ไม่พบโลโก้ THE STANDARD ในโปรแกรม ({LOGO_BUILTIN.name}) อัปโหลดไฟล์เองแทน')
        else:
            try:
                raw = png.read_bytes()
            except FileNotFoundError:
                raise BadRequest('เลือกไฟล์โลโก้ (PNG) ก่อน')
        w, h, alpha = png_check(raw)
        cfg = {'corner': corner, 'size': size, 'sha256': hashlib.sha256(raw).hexdigest(), 'at': time.time(), 'alpha': alpha, 'w': w, 'h': h}
        LOGOS.mkdir(parents=True, exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        tmp_png, tmp_prev, tmp_js = LOGOS / f'.{stage}.{tag}.png', LOGOS / f'.{stage}.{tag}.preview.png', LOGOS / f'.{stage}.{tag}.json'
        try:
            tmp_png.write_bytes(raw)
            try:
                r = subprocess.run(LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-y', '-f', 'lavfi',
                                                  '-i', 'color=c=0x3a3f47:s=1920x1080', '-i', str(tmp_png),
                                                  '-filter_complex', logo_filter(cfg), '-map', '[v]', '-frames:v', '1',
                                                  '-update', '1', '-s', '960x540', str(tmp_prev)],
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=60)
                said = [x for x in r.stderr.splitlines() if logo_dec_line(x)]     # (a warning counts: on air it cuts the encoder)
                why = (said or r.stderr.strip().splitlines())[-2:] if r.returncode or said else None
            except subprocess.TimeoutExpired:
                why = ['ffmpeg ไม่ตอบใน 60 วินาที']
            if why is not None or not tmp_prev.exists() or not tmp_prev.stat().st_size:
                raise BadRequest('ffmpeg วาดโลโก้นี้ไม่ได้ จึงไม่บันทึก: ' + ' / '.join(tidy(x)[-160:] for x in (why or ['ไม่ได้ภาพตัวอย่าง'])))
            tmp_js.write_text(json.dumps(cfg))
            if LOGO_GFX:
                draw({**cfg, 'path': str(tmp_png)})
            with RESTREAM_LOCK:
                in_use()     # (a logo push may have started while ffmpeg drew)
                os.replace(tmp_png, png)
                os.replace(tmp_prev, prev)
                os.replace(tmp_js, js)
                if built:
                    gfx_commit(stage, *built)
                rs_event(stage, 'โลโก้', f'บันทึกโลโก้{" THE STANDARD " if data is None and body.get("builtin") else ""}ของเวที '
                                        f'({w}x{h}, มุม{LOGO_CORNERS[corner]}, กว้าง {size}% ของภาพ)')
        finally:
            for f in (tmp_png, tmp_prev, tmp_js):
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
    finally:
        if built:
            gfx_drop(built[2])
    return {**logo_view(stage), 'note': None if alpha else 'ไฟล์นี้ไม่มีพื้นโปร่งใส: โลโก้จะออกเป็นสี่เหลี่ยมทึบ',
            'ticked': ticked}


def logo_view(stage):
    """What the page shows of a stage's logo and of its encoder. A logo that cannot be read is said, not "no logo"."""
    v = {'has': False, 'error': None, 'enc': None}
    try:
        cfg = json.loads(logo_paths(stage)[1].read_text())
        v.update(has=True, corner=cfg.get('corner'), size=cfg.get('size'), at=cfg.get('at'), alpha=bool(cfg.get('alpha')),
                 w=cfg.get('w'), h=cfg.get('h'), sig=str(cfg.get('sha256'))[:12])
        with RESTREAM_LOCK:     # (never between save_logo's three renames)
            logo_own(stage)     # what Start would say, said now: the picture gone, or not the one uploaded
    except FileNotFoundError:
        pass
    except ClipError as e:
        v['error'] = str(e)
    except (OSError, ValueError, AttributeError) as e:
        v['error'] = f'อ่านโลโก้ของเวทีไม่ได้ ({type(e).__name__}) อัปโหลดใหม่'
    if LOGO_GFX and not v['error'] and (v['has'] or gfx_paths(stage)[0].exists()):
        try:
            with RESTREAM_LOCK:     # (never between gfx_commit's two renames)
                gfx_conf(stage, quick=True)     # and the stage's drawn picture, the one that goes on air
                v['error'] = gfx_stale(stage)
        except ClipError as e:
            v['error'] = str(e)
    enc = LOGO_RUN.get(stage)
    if enc:
        v['enc'] = {'status': enc['status'], 'text': enc['text'], 'speed': enc['speed'], 'since': enc['since'],
                    'via': enc['via'], 'preset': LOGO_PRESET, 'kbps': LOGO_KBPS}
    if enc and enc.get('canvas'):
        now = time.time()
        v['canvas'] = {'shown': enc['shown'], 'since': enc['shown_since'], 'fps': enc['fps'], 'speed': enc['speed'],
                       'fills_10m': sum(now - t < 600 for t in list(enc['fills'])),
                       'late_10m': sum(now - t < 600 for t in list(enc['lates']))}
    return v


def logo_live(stage):
    """One frame of what the logo encoder is sending right now (its newest finished segment), for the page: the
    picture the logo channels carry, not a mock-up. -> JPEG bytes"""
    with RESTREAM_LOCK:
        enc = LOGO_RUN.get(stage)
        d = enc['dir'] if enc and enc['feed'] else None
        # the canvas: its newest published piece - exactly what the pushes get, hold and slate included
        newest = d / 'pub' / enc['items'][-1][0] if d and enc.get('canvas') and enc['items'] else None
    if not d:
        raise ClipError('ตัวใส่โลโก้ของเวทีนี้ไม่ได้ทำงานอยู่ (ดูภาพที่ออกจริงได้เมื่อมีช่องที่ใส่โลโก้กำลังส่ง)')
    with LOCK:
        at, raw = LOGO_LIVE.get(stage, (0, b''))
    if raw and time.time() - at < 3:
        return raw
    segs = [newest] if newest else sorted(d.glob('seg_*.ts'))[:-1]     # (the encoder's newest is still being written)
    try:
        r = subprocess.run(LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'error', '-i', str(segs[-1]), '-frames:v', '1',
                                          '-pix_fmt', 'yuvj420p', '-q:v', '4', '-s', '960x540', '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1'],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
    except (IndexError, subprocess.TimeoutExpired):
        raise ClipError('ยังดึงภาพจากตัวใส่โลโก้ไม่ได้ ลองใหม่อีกครั้ง')
    if r.returncode or not r.stdout:
        raise ClipError('ยังดึงภาพจากตัวใส่โลโก้ไม่ได้ ลองใหม่อีกครั้ง')
    with LOCK:
        LOGO_LIVE[stage] = (time.time(), r.stdout)
    return r.stdout


def canvas_fill(F):
    """(frames, audio samples) of the shortest stretch whose audio is exactly as long as its video in whole AAC frames
    (measured on 9.1: otherwise the re-timing leaves an overlap or a gap at the next join): 25 fps -> 24 frames = 45 AAC
    frames of 1024 at 48 kHz, 30 fps -> 32 = 50. Twice this is the canvas's piece: the instance's keyframe interval and
    segment, and every filler (a filler as long as a segment: with half-length fillers a push that joins on the slate
    starts only ~2.9 s back and the slate's own steps eat what is left - tick_sim.py)."""
    n = next((n for n in range(int(F * 0.9), 3 * F) if n * 48000 % (F * 1024) == 0), None)
    if not n:
        raise ClipError(f'ภาพต่อเนื่องใช้ {F} fps ไม่ได้ (ตั้ง LOGO_FPS เป็น 25, 30, 50 หรือ 60 หรือเว้นว่าง)')
    return n, n * 48000 // F


def canvas_head(F):
    """The stage's picture made the canvas's: 1920x1080 whatever comes in (letterboxed, never stretched), square pixels,
    F fps. Every instance and the slate go through it, so all pieces share one SPS (M2) and a resolution change
    mid-show leaves the logo exactly where it was (M4). reset_sar=1: the fit is by the source's DISPLAY aspect (measured
    on 9.1: without it 1440x1080 SAR 4:3 aired as a squeezed 4:3 picture, 720x576 SAR 64:45 1350 wide).
    No picture is made up before the first one (no fps start_time, and canvas_cmd's -fps_mode passthrough: ffmpeg's own
    CFR sync, the default for HLS, pads the same way). An instance's read of MediaMTX gets the sound at once but the
    picture only from the sender's next keyframe (measured 0.1-1.0 s later with a 1 s GOP, 1.8-3.6 s from YouTube, 5 s
    between its keyframes); that stretch was filled with copies of the first picture, so every return of live picture
    began frozen on a frame that belongs up to a GOP later, over sound without picture (end to end: a flash 32-437 ms
    before its beep; 2-4.4 s of frozen picture at the platform with a YouTube source). The picture now starts at the
    first frame that also starts an AAC frame (every 16 frames at 30 fps, 8 at 25: <= 0.53 s after the keyframe), so
    the instance's keyframes - every 2 x canvas_fill(F) frames from its first frame - and its sound still split into
    pieces that end together; canvas_retime drops the sound before that first picture."""
    step = next(n for n in range(1, 3 * F) if n * 48000 % (F * 1024) == 0)
    return (f'[0:v:0]scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=decrease:reset_sar=1,pad={CANVAS_W}:{CANVAS_H}:-1:-1,'
            f'setsar=1,fps={F},select=gt(selected_n\\,0)+not(mod(round(t*{F})\\,{step}))')


def canvas_enc(F):
    """The ONE encode of the canvas, used verbatim by the instances, the slate and the hold: a copy push sends the first
    piece's SPS for the whole stream (replay_check_joins), so every piece must carry the same one - h264_metadata forces
    the VUI whatever the source's colour tags (M2). Audio always AAC 48 kHz stereo. No B-frames ("-bf 0", what ultrafast
    does anyway, also with another LOGO_PRESET): canvas_publish trims a piece's last frames in file order."""
    g = 2 * canvas_fill(F)[0]
    return ['-c:v', 'libx264', '-preset', LOGO_PRESET, '-bf', '0', '-pix_fmt', 'yuv420p',
            '-b:v', f'{LOGO_KBPS}k', '-maxrate', f'{LOGO_KBPS}k', '-bufsize', f'{2 * LOGO_KBPS}k',
            '-g', str(g), '-keyint_min', str(g), '-force_key_frames', f'expr:gte(t,n_forced*{g}/{F})', '-sc_threshold', '0',
            '-bsf:v', 'h264_metadata=video_full_range_flag=0:colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1'
                      ':chroma_sample_loc_type=0',
            '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', '-ac', '2']


def canvas_cmd(stage, cfg, out, via, F):
    """An instance: logo_cmd's job made a canvas piece - the stage normalised (canvas_head), the logo, the audio re-sampled
    to 48 kHz from 0, one encode (canvas_enc), HLS with program dates into out/ (parse_playlist reads it). The audio is
    mandatory ([a], no "?"): a video-only stretch followed by audio would move the push's timeline, and start_restream
    refuses a stage without audio anyway. "-reinit_filter 0" as in logo_cmd: on 9.1 a size change goes on with the logo
    intact and a sample-rate change ends the instance (M4) - both safe. min_hard_comp=0.02: a lost source AAC frame
    (21.3 ms) is filled with silence; at the default 0.1 each one moved the sound 21 ms earlier, up to -100 ms (measured
    on 9.1). No omit_endlist: an instance that ends writes #EXT-X-ENDLIST, which is how its last piece is known (one that
    is cut never writes it, and is never aired)."""
    g = 2 * canvas_fill(F)[0]
    return LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2',
                          '-reinit_filter', '0', *restream_input(stage, via), *logo_png_input(cfg),
                          '-filter_complex', logo_filter(cfg, canvas_head(F), live=bool(cfg.get('full')))
                          + ';[0:a:0]aresample=48000:async=1:min_hard_comp=0.02:first_pts=0[a]',
                          '-map', '[v]', '-map', '[a]', *canvas_enc(F), '-fps_mode', 'passthrough', '-max_muxing_queue_size', '1024',
                          '-f', 'hls', '-hls_time', f'{g / F:g}', '-hls_list_size', str(LOGO_LIST), '-hls_delete_threshold', '2',
                          '-hls_flags', 'delete_segments+temp_file+independent_segments+program_date_time',
                          '-hls_segment_options', 'mpegts_flags=+initial_discontinuity',
                          '-hls_segment_filename', str(out / 'seg_%05d.ts'), str(out / 'index.m3u8')]


def canvas_slate_cmd(cfg, F, out):
    """The slate: our own dark picture (LOGO_SLATE, committed - not an upload, so -loop is fine here) under the stage's
    logo drawn by logo_filter exactly as on the live picture, with silence, one piece long (2 x canvas_fill). No time
    offset: canvas_publish places every piece."""
    n, smp = (2 * x for x in canvas_fill(F))
    return LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-y',
                          '-loop', '1', '-framerate', str(F), '-t', f'{n / F:g}', '-i', str(LOGO_SLATE), '-i', cfg['path'],
                          '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                          '-filter_complex', logo_filter(cfg, canvas_head(F)) + f';[2:a]atrim=end_sample={smp}[a]',
                          '-map', '[v]', '-map', '[a]', *canvas_enc(F), '-frames:v', str(n),
                          '-mpegts_flags', '+initial_discontinuity', '-f', 'mpegts', str(out)]


def canvas_hold_cmd(src, F, out):
    """The hold: the last frame of the last live piece that went out (src, in pub/ - it carries the logo already, so no
    second overlay) frozen for one filler piece, with silence. -sseof and an input -ss give NO frame on 9.1 (M6), hence
    reverse,trim=end_frame=1. ponytail: reverse decodes the whole ~2 s piece into memory (~150-190 MB for ~0.1 s); pick
    the last frame by number (select) if the VM is ever short of RAM."""
    n, smp = (2 * x for x in canvas_fill(F))
    return LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(src),
                          '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-filter_complex',
                          f'[0:v:0]reverse,trim=end_frame=1,loop=loop=-1:size=1,fps={F},trim=end_frame={n},setpts=PTS-STARTPTS[v];'
                          f'[1:a]atrim=end_sample={smp}[a]',
                          '-map', '[v]', '-map', '[a]', *canvas_enc(F), '-frames:v', str(n),
                          '-mpegts_flags', '+initial_discontinuity', '-f', 'mpegts', str(out)]


def stage_shape(stage):
    """(width, height, display aspect, sample aspect ratio) of the stage's newest DVR segment, or None when it cannot be
    read. The drawn picture is fitted by STORED pixels (scale=rw:rh), so an anamorphic stage that is 16:9 on the screen
    is still not one for it (measured: 1440x1080 SAR 4:3 gets the graphics squashed into 75 % of the height)."""
    try:
        sdir = next(x for st, x in iter_sessions() if st == stage)
        r = subprocess.run(LOGO_FFPROBE + ['-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                           'stream=width,height,sample_aspect_ratio', '-of', 'csv=p=0',
                                           str(sdir / read_segments(sdir)[-1].name)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=20)
        w, h, sar = r.stdout.strip().split(',')[:3]
        w, h = int(w), int(h)
        n, _, d = sar.partition(':')
        k = int(n) / int(d) if n.isdigit() and d.isdigit() and int(n) and int(d) else 1
        return w, h, w * k / h, k
    except (StopIteration, IndexError, OSError, ValueError, ZeroDivisionError, subprocess.TimeoutExpired):
        return None


SHAPE_TRIES, SHAPE_WAIT = 8, 4      # LOGO_GFX: probes of the stage's picture, s apart (it has no DVR segment for the first seconds)


def shape_watch(stage, enc):
    """LOGO_GFX, no canvas: is the stage's picture 16:9 (stored pixels, square)? The stage's one drawn picture is, and it goes
    over the stage's frame fitted and centred (measured: on a 4:3 stage the corner logo lands 136 px lower than the page's
    preview shows). Said in the yellow bar and the event list, not refused: nearly every stage is 16:9. Beside the encoder, so
    a slow ffprobe delays nothing; stops when the encoder's run ends. An answer that never comes is said too."""
    for _ in range(SHAPE_TRIES):
        if LOGO_RUN.get(stage) is not enc:
            return
        shape = stage_shape(stage)
        if shape:
            w, h, _, k = shape
            if abs(w / h - 16 / 9) > 0.02 or abs(k - 1) > 0.02:
                text = (f'เวที {stage}: ภาพ {w}x{h}' + (' (พิกเซลไม่สี่เหลี่ยมจัตุรัส)' if abs(k - 1) > 0.02 else '')
                        + ' ไม่ใช่ 16:9 แบบพิกเซลจริง โลโก้และกราฟิกถูกย่อเข้ากรอบ 16:9 วางกลางภาพ โลโก้จึงไม่ชิดมุมเหมือนตัวอย่างในหน้าเว็บ'
                        ' (LOGO_CANVAS=1 ปรับภาพเวทีเป็น 16:9 ให้ก่อนวางโลโก้)')
                if LOGO_RUN.get(stage) is enc:
                    set_warning(f'logo:{stage}:shape', text)
                    rs_event(stage, 'โลโก้', text)
            return
        time.sleep(SHAPE_WAIT)
    if LOGO_RUN.get(stage) is enc:
        rs_event(stage, 'โลโก้', 'อ่านรูปทรงภาพของเวทีไม่ได้ จึงไม่ได้ตรวจว่าเป็น 16:9 (ถ้าไม่ใช่ โลโก้จะไม่ชิดมุมเหมือนตัวอย่าง)')


def canvas_fps(stage):
    """The canvas's frame rate: LOGO_FPS when set, else from the stage's newest DVR segment - a 25 or 50 fps source goes
    out at 25 (cheaper than 50, and no judder), anything else at 30. Not known: 30, and said in the event log."""
    if LOGO_FPS:
        return int(LOGO_FPS)
    try:
        sd = next(x for st, x in iter_sessions() if st == stage)
        r = subprocess.run(LOGO_FFPROBE + ['-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=r_frame_rate',
                                           '-of', 'csv=p=0', str(sd / read_segments(sd)[-1].name)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=20)
        num, _, den = r.stdout.strip().partition('/')
        rate = float(num) / float(den or 1)
    except (StopIteration, IndexError, OSError, ValueError, ZeroDivisionError, subprocess.TimeoutExpired) as e:
        rs_event(stage, 'ภาพต่อเนื่อง', f'อ่านอัตราเฟรมของเวทีไม่ได้ ({type(e).__name__}) ใช้ภาพต่อเนื่อง 30 fps')
        return 30
    return 25 if round(rate) in (25, 50) else 30


def canvas_render(cmd, job=None):
    """A filler piece (the slate, a hold) rendered into cmd's last argument, whole or not at all. -> None, or why not.
    The slate draws the logo: a word from the PNG decoder is a refusal, as on air (logo_dec_line)."""
    out = Path(cmd[-1])
    tmp = out.with_name(out.name + '.tmp')
    try:
        proc = subprocess.Popen(cmd[:-1] + [str(tmp)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, errors='replace')
    except OSError as e:
        return f'เริ่ม ffmpeg ไม่ได้ ({e})'
    if job is not None:
        job['proc'] = proc
    try:
        err = proc.communicate(timeout=30)[1]
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return 'ffmpeg ไม่ตอบใน 30 วินาที'
    said = [x for x in err.splitlines() if logo_dec_line(x)]
    if proc.returncode or said or not tmp.is_file() or not tmp.stat().st_size:
        tmp.unlink(missing_ok=True)
        return ' / '.join(tidy(x)[-160:] for x in (said or err.strip().splitlines()[-2:])) or f'ffmpeg จบด้วยรหัส {proc.returncode}'
    os.replace(tmp, out)
    return None


def canvas_fault(c, text):
    """Something the canvas could not do: in the yellow bar for a minute after it last happened, and in the event log
    once a minute per reason (a fault repeating every tick must not bury the log). Never a silent skip."""
    now, last = time.time(), c['fault']
    said = last[2] if last and last[1] == text and now - last[2] < 60 else None
    if said is None:
        rs_event(c['stage'], 'ภาพต่อเนื่อง', text)
    c['fault'] = (now, text, said or now)


def canvas_new(c, inst):
    """The instance's segments not taken yet, in order (its playlist lists finished segments only: temp_file), and
    whether it has ended: #EXT-X-ENDLIST, written with its last segment - before its process is gone."""
    try:
        text = (inst['dir'] / 'index.m3u8').read_text()
    except FileNotFoundError:
        return []
    inst['ended'] = '#EXT-X-ENDLIST' in text
    names = [x.name for x in parse_playlist(text)]
    new = [n for n in names if int(n[4:-3]) > inst['last']]
    if new:
        if inst['last'] >= 0 and int(new[0][4:-3]) > inst['last'] + 1:
            canvas_fault(c, f'ตัวต่อภาพตามชิ้นภาพของตัวใส่โลโก้ไม่ทัน ข้ามไป {int(new[0][4:-3]) - inst["last"] - 1} ชิ้น (ภาพกระโดด)')
        inst['last'] = int(new[-1][4:-3])
    return new


def canvas_reset(c):
    """Before the first live picture nobody reads out.m3u8: what an instance that ended had published goes with it, and
    the next one starts the picture afresh (as run_logo's feed does)."""
    for f in (c['dir'] / 'pub').iterdir():
        f.unlink(missing_ok=True)
    c.update(items=[], edge=None, last_live=None, shown=None, shown_since=None)


@functools.lru_cache(maxsize=8)
def canvas_probe(path, size, mtime_ns):
    """(video pts, audio pts) of a piece, each in file order. The fillers come through the cache (key: path, size,
    mtime_ns): the slate is the same file all outage long, and its probe cost ~1 s of CPU each time under load (measured
    end to end). Live pieces are probed once each anyway: canvas_probe.__wrapped__. A failure is raised, never cached."""
    name = Path(path).name
    try:
        r = subprocess.run(LOGO_FFPROBE + ['-v', 'error', '-show_entries', 'packet=codec_type,pts_time', '-of', 'json', path],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=20)
        pk = (json.loads(r.stdout).get('packets') or []) if not r.returncode else []
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise ClipError(f'อ่านเวลาในชิ้นภาพ {name} ไม่ได้ ({type(e).__name__}) ชิ้นนี้ไม่ได้ออกอากาศ')
    v = tuple(float(x['pts_time']) for x in pk if x.get('codec_type') == 'video' and x.get('pts_time') not in (None, 'N/A'))
    a = tuple(float(x['pts_time']) for x in pk if x.get('codec_type') == 'audio' and x.get('pts_time') not in (None, 'N/A'))
    if not v:
        why = tidy(r.stderr.strip().splitlines()[-1])[-160:] if r.stderr.strip() else f'ffprobe จบด้วยรหัส {r.returncode}'
        raise ClipError(f'ชิ้นภาพ {name} ไม่มีภาพให้ต่อ ({why}) ชิ้นนี้ไม่ได้ออกอากาศ')
    return v, a


def canvas_retime(c, src, kind, tail, T, out):
    """src re-timed into out (whole or not at all) so that its first video frame lands at T: one probe and one copy
    remux. Its audio keeps its own relation to its own video (A/V cannot drift from join to join), minus whatever sound
    comes before its first picture (more than half an AAC frame before it): the AAC priming packet a fresh encode starts
    with (1024 samples before its video: it would overlap the last piece), and in an instance's first piece the sound
    that reached it before the sender's first keyframe (canvas_head: no picture is made up for it). Its audio and
    video END together too, within half an AAC frame: an instance that ends at EOF writes 50-200 ms more picture than
    sound (measured end to end: a hole of that length in the sound at every live->hold switch). The longer stream's last
    packets are dropped - the picture's always, the sound's only on a filler, an instance's last piece, or a piece whose
    picture was just cut to its sound (that is an instance's end even when one more piece follows it: a last piece of 1
    frame and no sound is not aired, and this one's sound must not run on into the hold - measured −16 ms end to end).
    Inside an instance the next piece carries that sound on; its segments end together anyway, being whole AAC frames.
    Measured on 9.1: the noise bsf's n counts each stream's packets in file order. -> video frames kept (0: nothing worth
    airing in an instance's last piece; raised for any other piece)"""
    F, st = c['fps'], src.stat()
    v, a = (canvas_probe if kind != 'live' else canvas_probe.__wrapped__)(str(src), st.st_size, st.st_mtime_ns)
    afr, vfr, half, eps = 1024 / 48000, 1 / F, 512 / 48000, 1e-4
    i0 = sum(x < v[0] - half for x in a)
    kv, i1 = len(v), len(a)
    if i1 > i0 and a[-1] + afr < v[-1] + vfr - half:          # the sound stops first: the picture is cut to match
        kv = sum(x + vfr <= a[-1] + afr + half + eps for x in v)
    if i1 <= i0:
        kv = 0
    elif kv and (kind != 'live' or tail or kv < len(v)):     # the sound runs on: cut to the (kept) picture
        i1 = i0 + sum(x + afr <= v[kv - 1] + vfr + half + eps for x in a[i0:])
    if not kv:
        if tail:
            log.info('canvas %s: last piece %s of an instance not aired: %d frames and no sound to go with them',
                     c['stage'], src.name, len(v))
            return 0
        raise ClipError(f'ชิ้นภาพ {src.name} มีภาพ {len(v)} เฟรมแต่ไม่มีเสียงไปด้วย ชิ้นนี้ไม่ได้ออกอากาศ')
    if kv < len(v) or i1 < len(a):
        log.info('canvas %s: %s ends with its sound: %d/%d frames, %d/%d audio packets', c['stage'], src.name, kv, len(v),
                 i1 - i0, len(a) - i0)
    drop_a = [x for x in ('' if not i0 else 'not(n)' if i0 == 1 else f'lt(n\\,{i0})', f'gte(n\\,{i1})' if i1 < len(a) else '') if x]
    tmp = out.with_name(out.name + '.tmp')
    try:
        r = subprocess.run(LOGO_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-copyts', '-i', str(src),
                                          '-map', '0', '-c', 'copy',
                                          *(['-bsf:v', f'noise=drop=gte(n\\,{kv})'] if kv < len(v) else []),
                                          *(['-bsf:a', 'noise=drop=' + '+'.join(drop_a)] if drop_a else []),
                                          '-output_ts_offset', f'{T - v[0]:.6f}',
                                          '-muxdelay', '0', '-muxpreload', '0', '-mpegts_copyts', '1',
                                          '-mpegts_flags', '+initial_discontinuity', '-f', 'mpegts', str(tmp)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace', timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ClipError(f'ต่อชิ้นภาพ {src.name} เข้าภาพต่อเนื่องไม่ได้ ({type(e).__name__}) ชิ้นนี้ไม่ได้ออกอากาศ')
    if r.returncode or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        why = tidy(r.stderr.strip().splitlines()[-1])[-160:] if r.stderr.strip() else f'ffmpeg จบด้วยรหัส {r.returncode}'
        raise ClipError(f'ต่อชิ้นภาพ {src.name} เข้าภาพต่อเนื่องไม่ได้ ({why}) ชิ้นนี้ไม่ได้ออกอากาศ')
    os.replace(tmp, out)
    return kv


def canvas_key(c, src, tail):
    """What makes a re-timed piece valid: where it goes (seq, frames so far) and exactly which file it is."""
    st = src.stat()
    return c['seq'], c['frames'], str(src), st.st_size, st.st_mtime_ns, tail


def canvas_unstage(c):
    """Forget the piece re-timed ahead (another one goes out at that place): its file goes, now or when it is written."""
    job, c['staged'] = c.get('staged'), None
    if job and job['done']:
        job['path'].unlink(missing_ok=True)


def canvas_stage(c, src, kind, tail):
    """Re-time the piece that will go out next, off the tick, so that the gate later lands it with a rename: the remux
    costs 0.07 s idle but up to 1.6 s with an encode alongside (measured), and done at the gate every bit of that would
    come off a push's margin. Only ever one; a different next piece replaces it. Each job has a file of its own (the
    same seq is staged again when the next piece changes while a remux still runs: on one shared path the old ffmpeg
    went on writing into the piece the gate had just aired, and its cleanup deleted the new job's file)."""
    try:
        key = canvas_key(c, src, tail)
    except OSError:
        return
    job = c.get('staged')
    if job and job['key'] == key:
        return
    canvas_unstage(c)
    job = c['staged'] = {'key': key, 'path': c['dir'] / 'pub' / f'p{c["seq"]:06d}.{uuid.uuid4().hex[:8]}.ts.stage',
                         'kept': None, 'err': None, 'done': False}
    T = CANVAS_T0 + c['frames'] / c['fps']

    def run():
        try:
            job['kept'] = canvas_retime(c, src, kind, tail, T, job['path'])
        except ClipError as e:
            job['err'] = e
        except Exception as e:  # noqa: BLE001 - raised at the gate like any other failed piece, never a silent skip
            job['err'] = ClipError(f'ต่อชิ้นภาพ {src.name} ล่วงหน้าไม่ได้ ({type(e).__name__}: {e}) ชิ้นนี้ไม่ได้ออกอากาศ')
        finally:
            job['done'] = True
            if c.get('staged') is not job:
                job['path'].unlink(missing_ok=True)
    job['thread'] = threading.Thread(target=run, daemon=True, name=f'canvas-stage-{c["stage"]}')
    job['thread'].start()


def canvas_publish(c, src, kind, tail=False):
    """One piece onto the output timeline (canvas_retime: re-timed, its ends trimmed together) and into out.m3u8 -
    landed by a rename when canvas_stage re-timed exactly it ahead. Measured on 9.1: 0 timestamp discontinuities and 0
    corrupt packets at the push, A/V -17..-19 ms after 20+ joins, not growing. out.m3u8 has no DISCONTINUITY: there is
    nothing for the push to correct. A piece that cannot be re-timed raises and is NOT published: T moves only with what
    went out, never desyncs. tail: the instance's last piece (it may end with picture and no sound)."""
    F, stage = c['fps'], c['stage']
    seq, T = c['seq'], CANVAS_T0 + c['frames'] / F
    name = f'p{seq:06d}.ts'
    out = c['dir'] / 'pub' / name
    job = c.get('staged')
    try:
        key = canvas_key(c, src, tail)
    except OSError as e:
        canvas_unstage(c)
        raise ClipError(f'ชิ้นภาพ {src.name} หายไปก่อนออกอากาศ ({type(e).__name__}) ชิ้นนี้ไม่ได้ออกอากาศ')
    if job and job['key'] == key:
        job['thread'].join()
        c['staged'] = None
        if job['err']:
            job['path'].unlink(missing_ok=True)
            raise job['err']
        kept = job['kept']
        if kept:
            os.replace(job['path'], out)
    else:
        canvas_unstage(c)
        kept = canvas_retime(c, src, kind, tail, T, out)
    if not kept:
        return
    dur, now = kept / F, time.time()
    c['seq'], c['frames'] = seq + 1, c['frames'] + kept
    c['items'] = (c['items'] + [(name, dur)])[-CANVAS_KEEP:]
    listed = c['items'][-CANVAS_LIST:]
    pl = c['dir'] / 'pub' / 'out.m3u8'
    pl.with_name('out.m3u8.tmp').write_text(
        f'#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:{math.ceil(max(x for _, x in listed))}\n'
        f'#EXT-X-MEDIA-SEQUENCE:{seq + 1 - len(listed)}\n' + ''.join(f'#EXTINF:{x:.3f},\n{n}\n' for n, x in listed))
    os.replace(pl.with_name('out.m3u8.tmp'), pl)
    (c['dir'] / 'pub' / f'p{seq - CANVAS_KEEP:06d}.ts').unlink(missing_ok=True)
    c['edge'] = (now if c['edge'] is None else c['edge']) + dur
    c['published_at'] = now
    if kind == 'live':
        c.update(last_live=out, hold=None)     # (a hold rendered before is of an older frame: the next outage renders anew)
        if c['out']:
            o = c['out']
            rs_event(stage, 'ภาพต่อเนื่อง', f'ภาพสดกลับมา {fmt_time(now)} หลังสัญญาณขาดไป {now - c["out_at"]:.0f} วินาที '
                                             f'(ภาพค้าง {o["hold_s"]:.0f} วิ · ภาพพัก {o["slate_s"]:.0f} วิ)')
            c['out'] = None
    else:
        if not c['out']:
            c['out'], c['out_at'] = {'hold_s': 0.0, 'slate': False, 'slate_s': 0.0}, now
            c['fills'].append(now)
            late_hold = kind == 'slate' and c['hold'] and c['hold']['state'] == 'rendering'
            rs_event(stage, 'ภาพต่อเนื่อง', f'สัญญาณเวทีขาด {fmt_time(now)}: ออก{CANVAS_SHOWN[kind]} แทน ช่องที่ใส่โลโก้ยังต่ออยู่'
                     + (' (ข้ามภาพค้าง: ทำภาพค้างไม่เสร็จทันเวลา เครื่องอาจช้า)' if late_hold else ''))
        elif kind == 'slate' and not c['out']['slate']:
            rs_event(stage, 'ภาพต่อเนื่อง', f'ภาพค้างครบ {c["out"]["hold_s"]:.0f} วินาที: ออกภาพพัก "รอสัญญาณ" แทน')
        if kind == 'hold':
            c['out']['hold_s'] += dur
        else:
            c['out']['slate'], c['out']['slate_s'] = True, c['out']['slate_s'] + dur
    if kind != c['shown']:
        c['shown'], c['shown_since'] = kind, now


def canvas_tick(e, inst, hold, out):
    """The canvas's rule, every CANVAS_TICK (docs/canvas/tick_sim.py's, ported as is). e: published edge minus now minus
    CANVAS_LEAD - where it stands against the lead (None before the first live publish). inst: None or {'alive',
    'produced', 'ready': [segments], 'seg': s per segment}. hold: None | 'rendering' | 'ready'. out: None or {'hold_s',
    'slate'} of this outage so far. -> list of actions ('live', n) / ('cut', why) / ('hold',) / ('fill', kind) / ('wait',)"""
    producing = bool(inst and inst['alive'] and inst['produced'])
    if producing and len(inst['ready']) * inst['seg'] > CANVAS_AHEAD:
        return [('cut', 'ahead')]            # its queue, before publishing: what a sender let out at once only adds delay
    if inst and inst['ready']:
        return [('live', 1)] if e is None or e < 0 else []    # the gate: a piece goes out only while under the lead
    acts = []
    if producing and e < -CANVAS_LATE:
        return [('cut', 'late')] + canvas_tick(e, None, hold, out)      # and what replaces it, in the same tick
    if producing and e < -0.5 and hold is None:
        acts.append(('hold',))               # speculative: the instance may be about to fall over
    if producing or e is None or e >= 0:
        return acts
    out = out or {'hold_s': 0, 'slate': False}
    if not out['slate'] and out['hold_s'] < CANVAS_HOLD:
        if hold == 'ready':
            return acts + [('fill', 'hold')]
        if hold is None:                     # (bug A of the original design: the hold was never started at EOF)
            acts.append(('hold',))
            hold = 'rendering'
        if e > CANVAS_HOLD_WAIT:
            return acts + [('wait',)]
    return acts + [('fill', 'slate')]


def canvas_next(c, inst, hold, e):
    """What goes out next, if that is known now: the head of the instance's queue, or - with no instance delivering
    (or one about to be cut) - the filler the rule would pick. -> (src, kind, tail) or None"""
    if inst and inst['ready']:
        return inst['dir'] / inst['ready'][0], 'live', not inst['alive'] and len(inst['ready']) == 1
    if inst and inst['alive'] and inst['produced'] and (e is None or e >= -1):
        return None
    kind = next((a[1] for a in canvas_tick(-1e-3, None, hold, c['out']) if a[0] == 'fill'), None)
    return kind and (c['dir'] / 'slate.ts' if kind == 'slate' else c['hold']['path'], kind, False)


def canvas_holding(stage):
    """Is the stage's canvas carrying its logo pushes through whatever the stage does (flag on, it has had live picture,
    it still runs)? Then such a push never waits for the stage and RECONNECT_MIN does not stop it: the slate is on."""
    c = LOGO_RUN.get(stage)
    return bool(LOGO_CANVAS and c and c.get('canvas') and c['ever'])


def canvas_not_live(stage, did):
    """A live-set member that carries the logo while its canvas airs the hold or the slate is not ready for Go Live: a set
    must not go live onto the slate by itself. Nor in the first moments of live picture: a push plays what is published
    about 3 pieces late (it reads 3 back at real time; measured 3.3-5.6 s with 2 s pieces), so live counts once it has
    been published for as long as the last 3 pieces last. -> the reason, or None"""
    run, c = RESTREAM_RUN.get((stage, did)), LOGO_RUN.get(stage)
    if LOGO_CANVAS and run and run.get('logo') and c and c.get('canvas'):
        if c['shown'] != 'live':
            return 'เวทียังไม่มีภาพสด (ช่องนี้ออกภาพพักอยู่)'
        if time.time() - c['shown_since'] < sum(x for _, x in c['items'][-3:]):
            return 'ภาพสดเพิ่งกลับมา รออีกไม่กี่วินาทีให้ภาพสดถึงปลายทาง'
    return None


def canvas_hold_start(c):
    """Render the hold off the tick, into a file of its own: one still rendering when live returns is simply forgotten."""
    for f in c['dir'].glob('hold-*.ts'):
        f.unlink(missing_ok=True)
    job = c['hold'] = {'state': 'rendering', 'path': c['dir'] / f'hold-{c["seq"]}.ts', 'err': None, 'proc': None}
    src, F = c['last_live'], c['fps']

    def render():
        job['err'] = canvas_render(canvas_hold_cmd(src, F, job['path']), job)
        job['state'] = 'failed' if job['err'] else 'ready'
    threading.Thread(target=render, daemon=True, name=f'canvas-hold-{c["stage"]}').start()


def canvas_spawn(c, stage, cfg, k):
    """Start instance k into enc-k/. Its stderr is read off the tick, by the same reader as run_logo's (logo_read).
    A start that fails raises, with its directory gone."""
    out = c['dir'] / f'enc-{k}'
    try:
        out.mkdir()
        proc = subprocess.Popen(canvas_cmd(stage, cfg, out, c['via'], c['fps']), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors='replace')
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    proc.why = None      # why it was cut, if it is (logo_cut)
    c.update(out_s=0.0, advance_at=None, speed=None, dec_err=0, fed_at=None, bad_at=0.0)
    inst = {'proc': proc, 'dir': out, 'spawned': time.time(), 'alive': True, 'ended': False, 'produced': False, 'ready': [],
            'last': -1, 'tail': (), 'seg': 2 * canvas_fill(c['fps'])[0] / c['fps']}

    def read():
        try:
            inst['tail'] = logo_read(c, proc, stage, lambda now: None)
        except Exception:  # noqa: BLE001 - its stderr then fills and it stalls: cut as late, loudly
            log.exception('canvas %s: reading instance %d failed', stage, k)
        finally:
            proc.wait()
    inst['reader'] = threading.Thread(target=read, daemon=True, name=f'canvas-{stage}-{k}')
    inst['reader'].start()
    return inst


def canvas_reslate(c, stage):
    """LOGO_GFX: the stage's picture was saved while its canvas runs. The slate is drawn again with it, off the tick, and
    swapped in whole (canvas_key: a piece staged from the old file is dropped by its mtime). One that cannot be drawn is
    said, and tried again after CANVAS_RESLATE_RETRY seconds (the tick sees c['gfx_rev'] behind GFX_REV); the slate then still
    carries the picture as it was. The canvas ending while it renders (its directory gone) is nobody's fault: not said."""
    try:
        with RESTREAM_LOCK:
            cfg = logo_conf(stage)
        new = c['dir'] / 'slate-new.ts'
        why = canvas_render(canvas_slate_cmd(cfg, c['fps'], new))
        if why:
            raise ClipError(why)
        os.replace(new, c['dir'] / 'slate.ts')
    except (ClipError, BadRequest, OSError) as e:
        if not c['dir'].exists():
            return
        c['gfx_rev'], c['reslate_at'] = -1, time.time() + CANVAS_RESLATE_RETRY
        canvas_fault(c, f'วาดภาพพัก "รอสัญญาณ" ใหม่ตามกราฟิกที่เพิ่งแก้ไม่ได้ ({e}) ภาพพักยังเป็นกราฟิกชุดเดิม')


def canvas_bar(c, now):
    """The canvas's yellow bar, built every tick - also one whose work raised, or a fault repeating every tick would never
    reach it (or leave it frozen on an old reason). Keys of their own, so each new condition (and every RECONNECT_MIN of
    slate) is an alert."""
    stage, inst, bar = c['stage'], c['inst'], {}
    if c['shown'] == 'slate' and now - c['shown_since'] > CANVAS_SLATE_BAR:
        mins = (now - c['shown_since']) / 60
        n = int(mins // (RECONNECT_MIN or 1))
        bar[f'canvas:{stage}:slate{n}'] = (
            f'เวที {stage}: ช่องที่ใส่โลโก้ออกภาพพัก "รอสัญญาณ" มาตั้งแต่ {fmt_time(c["shown_since"])[:5]} '
            + (f'นาน {mins:.0f} นาทีแล้ว ระบบไม่หยุดส่งให้เอง กดหยุดถ้าจบรายการแล้ว' if n else
               '(เวทีไม่มีสัญญาณ ช่องยังต่ออยู่ ภาพสดกลับมาเมื่อไรออกต่อเอง)'))
    late = sum(now - t < 600 for t in c['lates'])
    if late >= CANVAS_LATE_BAR:
        bar[f'canvas:{stage}:late'] = (f'เวที {stage}: ภาพหรือเสียงจากเครื่องส่งขาดเป็นช่วง ๆ ตัดตัวใส่โลโก้แล้วเริ่มใหม่ {late} ครั้ง'
                                       'ใน 10 นาที (ผู้ชมเห็นภาพค้าง/ภาพพักสั้น ๆ) ตรวจเครื่องส่งและเน็ตของเวที')
    ends = sum(now - t < 600 for t in c['ends'])
    if ends >= CANVAS_LATE_BAR:
        bar[f'canvas:{stage}:ends'] = (f'เวที {stage}: ตัวใส่โลโก้จบเองทั้งที่เวทียังส่งอยู่ {ends} ครั้งใน 10 นาที (ผู้ชมเห็นภาพค้าง/ภาพพักสั้น ๆ) '
                                       f'ล่าสุด: {c["end_why"]}')
    slow = bool(inst and inst['produced'] and c['speed'] is not None and c['speed'] < 0.98)
    c['slow_since'] = (c['slow_since'] or now) if slow else None
    if slow and now - c['slow_since'] > CANVAS_SLOW:
        bar[f'canvas:{stage}:slow'] = (f'เวที {stage}: ตัวใส่โลโก้ทำงานช้ากว่าเวลาจริง (ความเร็ว {c["speed"]}x นานกว่า '
                                       f'{CANVAS_SLOW:g} วินาที): ภาพหรือเสียงจากเครื่องส่งขาดเป็นช่วง หรือเครื่องเข้ารหัสไม่ทัน')
    if c['fault'] and now - c['fault'][0] < 60:
        bar[f'canvas:{stage}:fault'] = f'ภาพต่อเนื่องของเวที {stage}: {c["fault"][1]}'
    return bar


def run_canvas(stage):
    """The stage's continuous canvas (LOGO_CANVAS=1), for as long as a logo push of the stage lives: run_logo's job, but
    the pushes read out.m3u8, which is fed by instances while the stage delivers and by the hold, then the slate with the
    logo, while it does not - canvas_tick decides every CANVAS_TICK. Before the first live picture it is run_logo: it waits
    for the stage, and two starts that never produce (or LOGO_CONNECT, RESTREAM_GIVEUP) refuse. After it, it never gives
    up by itself: the slate stays on, with alerts that escalate. A logo it cannot trust (sha256 at every spawn, the PNG
    decoder) still stops every ticked push - they never go out without the logo."""
    c = LOGO_RUN[stage]
    fails, fail_since, fatal, ended_at, k = 0, None, None, 0.0, 0
    read_ends = deque(maxlen=RESTREAM_READ_ENDS)
    try:
        try:
            c['gfx_rev'] = GFX_REV.get(stage, 0)     # (read before the picture: a save in between draws the slate again)
            with RESTREAM_LOCK:
                cfg = logo_conf(stage)
            F = canvas_fps(stage)
            canvas_fill(F)                   # (a frame rate no filler fits: said now, before anything airs)
            LOGO_TMP.mkdir(parents=True, exist_ok=True)
            need = LOGO_KBPS * 125 * 2 * (LOGO_LIST + 6 + CANVAS_KEEP)    # an instance's segments + the pieces kept, ~2 s each
            if shutil.disk_usage(LOGO_TMP).free < need:
                raise ClipError(f'ที่พักภาพใส่โลโก้ ({LOGO_TMP}) เหลือไม่พอ (ต้องการ {need >> 20} MB)')
            c.update(dir=LOGO_TMP / f'{stage}-{uuid.uuid4().hex[:8]}', fps=F)
            (c['dir'] / 'pub').mkdir(parents=True)
            why = canvas_render(canvas_slate_cmd(cfg, F, c['dir'] / 'slate.ts'))
            if why:
                raise ClipError(f'ทำภาพพัก "รอสัญญาณ" ไม่ได้: {why}')
        except (ClipError, BadRequest, OSError, ValueError) as e:
            fatal = str(e)
            return
        d = c['dir']
        while True:
            with RESTREAM_LOCK:
                if not logo_users(stage):
                    LOGO_RUN.pop(stage, None)    # decided and removed under one lock: a push starting now starts a new one
                    return
            now = time.time()
            try:
                if (LOGO_GFX and GFX_REV.get(stage, 0) != c['gfx_rev'] and now >= c.get('reslate_at', 0)
                        and not (c.get('reslate') and c['reslate'].is_alive())):
                    c['gfx_rev'] = GFX_REV.get(stage, 0)
                    c['reslate'] = threading.Thread(target=canvas_reslate, args=(c, stage), daemon=True, name=f'canvas-slate-{stage}')
                    c['reslate'].start()
                flow = stage_flow(stage)['flowing']
                inst = c['inst']
                if inst:
                    # whether it lives is looked at BEFORE its playlist is read: an end seen here has nothing left unread.
                    # Its ENDLIST ends it too: the playlist is final while ffmpeg still tears down, and the last piece must
                    # go out as the last (its sound trimmed to its picture), not as one more inside the instance
                    inst['alive'] = inst['proc'].poll() is None
                    inst['ready'] += canvas_new(c, inst)
                    inst['alive'] = inst['alive'] and not inst['ended']
                    if inst['alive'] and not (c['ever'] and inst['produced']) and now - inst['spawned'] > LOGO_CONNECT:
                        logo_cut(inst['proc'], 'connect')
                dying = c['dying']
                if dying and dying['proc'].poll() is not None and not dying['reader'].is_alive():
                    shutil.rmtree(dying['dir'], ignore_errors=True)
                    c['dying'], ended_at = None, now
                if not inst and not c['dying']:
                    if flow is True or (flow is None and c['ever']):
                        # MediaMTX that cannot be asked does not keep the slate on air after the first picture: tried on backoff
                        wait = RESTREAM_BACKOFF[min(fails, len(RESTREAM_BACKOFF)) - 1] if fails else 0
                        if now - ended_at >= (wait if flow else max(wait, RESTREAM_BACKOFF[0])):
                            try:
                                with RESTREAM_LOCK:
                                    cfg = logo_conf(stage)   # the file's sha256 again, before EVERY spawn
                            except (ClipError, BadRequest) as e:
                                fatal = str(e)
                                return
                            k += 1
                            try:
                                inst = c['inst'] = canvas_spawn(c, stage, cfg, k)
                            except Exception as e:  # noqa: BLE001 - a start that fails is an instance that failed: counted, backed off, said
                                log.exception('canvas %s: starting instance %d failed', stage, k)
                                err = f'เริ่ม ffmpeg ไม่ได้ ({type(e).__name__}: {redact(str(e), MEDIAMTX_API_PASS)})'
                                ended_at, fails, fail_since = now, fails + 1, fail_since or now
                                if not c['ever']:    # run_logo's rule before the first picture: 2 tries, or RESTREAM_GIVEUP
                                    if fails >= 2 or now - fail_since > RESTREAM_GIVEUP:
                                        fatal = err
                                        return
                                    text = f'ตัวใส่โลโก้ของเวที {stage} เริ่มไม่ขึ้น: {err} (ครั้งที่ {fails} กำลังลองใหม่)'
                                    c.update(status='retrying', text=text, warned=True)
                                    set_warning(f'logo:{stage}', text)
                                    rs_event(stage, 'โลโก้', text)
                                else:                # the hold and the slate go on below, in this same tick
                                    canvas_fault(c, f'ตัวใส่โลโก้เริ่มไม่ขึ้น ({fails} ครั้งติดกัน): {err} · ช่องที่ใส่โลโก้ออกภาพค้าง/ภาพพักไว้ '
                                                    'ระบบลองใหม่เรื่อย ๆ')
                            else:
                                if not c['ever']:    # (as run_logo: a retry's reason stays on the page until the feed is there)
                                    c.update(status='starting', text=c['text'] if c['status'] == 'retrying' else None)
                    elif not c['ever']:
                        c.update(status='waiting', text='รอสัญญาณเวที')     # (the pushes wait for the stage themselves)
                        fails, fail_since = 0, None
                job = c['hold']
                if job and job['state'] == 'failed' and not job.get('said'):
                    job['said'] = True
                    canvas_fault(c, f'ทำภาพค้างไม่ได้ ({job["err"]}) ออกภาพพักแทน')
                hold = job and ('ready' if job['state'] == 'ready' else 'rendering')
                e = None if c['edge'] is None else c['edge'] - now - CANVAS_LEAD
                # before the first live picture nobody reads it: pieces as they come, never a filler
                acts = (canvas_tick(e, inst, hold, c['out']) if c['ever']
                        else [('live', len(inst['ready']))] if inst and inst['ready'] else [])
                for act in acts:
                    if act[0] == 'cut':
                        logo_cut(inst['proc'], act[1])
                        c['dying'], c['inst'], inst = inst, None, None    # nothing it writes from here on goes out
                        if act[1] == 'late':
                            c['lates'].append(now)
                        rs_event(stage, 'ภาพต่อเนื่อง', f'ตัดตัวใส่โลโก้: ภาพมาช้ากว่าเวลาจริงเกิน {CANVAS_LATE:g} วินาที (ภาพหรือเสียงจาก'
                                                       'เครื่องส่งขาด) เริ่มตัวใหม่ ระหว่างนี้ออกภาพค้าง' if act[1] == 'late' else
                                 'ตัดตัวใส่โลโก้: ภาพมาเร็วกว่าเวลาจริง (เครื่องส่งปล่อยภาพที่ค้างไว้ออกมารวด) เริ่มตัวใหม่ที่ภาพสด')
                    elif act[0] == 'live':
                        for _ in range(act[1]):
                            seq = c['seq']
                            src = inst['dir'] / inst['ready'].pop(0)
                            canvas_publish(c, src, 'live', tail=not inst['alive'] and not inst['ready'])
                            if c['seq'] > seq:
                                inst['produced'] = True
                                c['fed_at'] = c['fed_at'] or time.time()
                        if not c['ever'] and len(c['items']) >= LOGO_MIN_SEGS:
                            c.update(ever=True, feed=str(d / 'pub' / 'out.m3u8'), status='streaming', text=None, since=time.time())
                            # real time for the canvas starts here, with the piece just published the one playing now: the
                            # lead is held from what this instance delivers, however much it let out at its start
                            c['edge'] = time.time() + CANVAS_LEAD + c['items'][-1][1]
                    elif act[0] == 'hold' and not c['hold']:
                        canvas_hold_start(c)
                    elif act[0] == 'fill':
                        try:
                            canvas_publish(c, d / 'slate.ts' if act[1] == 'slate' else c['hold']['path'], act[1])
                        except ClipError as e:
                            if act[1] == 'hold':     # not tried again every tick: failed, so the slate goes out instead
                                c['hold'].update(state='failed', err=str(e))
                            raise
                if inst and not inst['alive'] and not inst['ready'] and not inst['reader'].is_alive():
                    c['inst'], ended_at = None, now
                    shutil.rmtree(inst['dir'], ignore_errors=True)
                    killed, rc, tail = inst['proc'].why, inst['proc'].returncode, inst['tail']
                    if killed == 'logo' and not LOGO_GFX:      # (LOGO_GFX: see run_logo - the next spawn tells the file's true state)
                        fatal = LOGO_BAD
                        return
                    sample_stages()
                    flowing = stage_flow(stage)['flowing']
                    cant_open = any('Error opening input' in t for t in tail)
                    read_end = not killed and rc == 0 and not cant_open
                    err = ('การอ่านสัญญาณเวทีของตัวใส่โลโก้หลุดทั้งที่เวทียังส่งอยู่ (เครื่องส่งอาจเริ่มส่งใหม่หรือเปลี่ยนความละเอียด)'
                           if read_end else {'connect': f'ภาพใส่โลโก้ไม่ออกภายใน {LOGO_CONNECT:g} วินาที', 'logo': LOGO_RETRY}.get(killed)
                           or ' / '.join(list(tail)[:4]) or f'ffmpeg จบด้วยรหัส {rc}')
                    if flowing is True and read_end:
                        # the READ of the stage ended while the stage is fine: the same rule as run_logo and a push
                        read_ends.append(now)
                        if (c['via'] == 'srt' and not RESTREAM_SOURCE and len(read_ends) == RESTREAM_READ_ENDS
                                and read_ends[-1] - read_ends[0] < 60):
                            c['via'] = 'rtsp'
                            rs_event(stage, 'โลโก้', RTSP_NOTE)
                    if not c['ever']:
                        canvas_reset(c)
                        if flowing is True:          # (the stage went away: nobody's failure, as in run_logo)
                            fails += 1
                            fail_since = fail_since or now
                            if (fails >= 2 and not read_end) or now - fail_since > RESTREAM_GIVEUP:
                                fatal = err
                                return
                            text = f'ตัวใส่โลโก้ของเวที {stage} หยุด: {err} (ครั้งที่ {fails} กำลังเริ่มใหม่ ช่องที่ใส่โลโก้ขาดช่วงสั้น ๆ)'
                            c.update(status='retrying', text=text, warned=True)
                            set_warning(f'logo:{stage}', text)
                            rs_event(stage, 'โลโก้', text)
                    elif inst['produced']:
                        fails, fail_since = 0, None
                        if flowing is True:          # (counted for the bar: one that keeps ending is said, as run_logo does)
                            c['ends'].append(now)
                            c['end_why'] = err
                            rs_event(stage, 'ภาพต่อเนื่อง', f'ตัวใส่โลโก้จบ ({err}) เริ่มตัวใหม่ทันที ระหว่างนี้ช่องที่ใส่โลโก้ออกภาพค้าง/ภาพพัก')
                    elif flowing is not False:
                        fails += 1
                        if fails >= 2:
                            canvas_fault(c, f'ตัวใส่โลโก้เริ่มไม่ขึ้นทั้งที่เวทีมีสัญญาณ ({fails} ครั้งติดกัน): {err} · '
                                            'ช่องที่ใส่โลโก้ออกภาพพักไว้ ระบบลองใหม่เรื่อย ๆ')
                    if c['ever'] and not c['hold']:
                        canvas_hold_start(c)         # at once, not first when the edge runs out (bug A)
                nxt = c['ever'] and canvas_next(c, c['inst'], c['hold'] and ('ready' if c['hold']['state'] == 'ready' else 'rendering'),
                                                None if c['edge'] is None else c['edge'] - time.time() - CANVAS_LEAD)
                if nxt:
                    canvas_stage(c, *nxt)
            except ClipError as e:
                canvas_fault(c, str(e))
            except Exception as e:  # noqa: BLE001 - said in the bar; the next tick carries on (the slate stays an option)
                log.exception('canvas %s: tick failed', stage)
                canvas_fault(c, f'ตัวต่อภาพขัดข้อง ({type(e).__name__}: {redact(str(e), MEDIAMTX_API_PASS)}) ลองต่อในรอบถัดไป')
            sync_warnings(f'canvas:{stage}:', canvas_bar(c, now))     # every tick, also one whose work raised
            time.sleep(CANVAS_TICK)
    except Exception as e:  # noqa: BLE001 - said on every logo destination, never left "connecting"
        log.exception('canvas %s crashed', stage)
        fatal = f'ตัวต่อภาพต่อเนื่องขัดข้อง ({type(e).__name__}: {redact(str(e), MEDIAMTX_API_PASS)})'
    finally:
        for x in (c.get('inst'), c.get('dying'), c.get('hold')):
            p = x and x.get('proc')
            if p and p.poll() is None:
                p.kill()
        with RESTREAM_LOCK:
            if LOGO_RUN.get(stage) is c:
                LOGO_RUN.pop(stage, None)
            ids = [r['id'] for r in logo_users(stage)] if fatal else []
        c.update(feed=None)
        if c.get('dir'):
            shutil.rmtree(c['dir'], ignore_errors=True)
        with LOCK:
            LOGO_LIVE.pop(stage, None)
        set_warning(f'logo:{stage}', None)
        sync_warnings(f'canvas:{stage}:', {})
        if fatal:
            reason = (f'ใส่โลโก้ไม่ได้: {fatal} · ไม่ส่งออกแบบไม่มีโลโก้แทน '
                      '(แก้แล้วกดเริ่มใหม่ หรือเอาติ๊ก "ใส่โลโก้" ออกจากช่องนี้)')
            rs_event(stage, 'โลโก้', reason)
            stop_restream(stage, ids, reason, 'system')


def restream_watch_once(now=None):
    """Every RESTREAM_TICK while anything is armed: refresh which stages deliver, and kill an
    ffmpeg from which nothing leaves (a stuck process must end loudly, not look like "sending")."""
    with RESTREAM_LOCK:
        runs = list(RESTREAM_RUN.values())
        encs = list(LOGO_RUN.values())
    now = now or time.time()
    # a canvas holds its published edge CANVAS_LEAD ahead of real time whatever the stage does: an edge fallen CANVAS_STUCK
    # under that is the canvas itself stuck (a hung ffmpeg, its thread). Not "nothing published for a while": between two
    # pieces (2 s each) nothing is published by design. Judged here, outside it. (Before the early return: an ended
    # canvas takes its bar with it.)
    sync_warnings('canvas-stuck:', {f'canvas-stuck:{c["stage"]}': f'ตัวต่อภาพต่อเนื่องของเวที {c["stage"]} ค้าง: ไม่มีภาพใหม่ออกมา '
                                    f'{now - c["published_at"]:.0f} วินาทีแล้ว ช่องที่ใส่โลโก้จะค้างตาม แจ้งผู้ดูแล'
                                    for c in encs if c.get('canvas') and c['ever'] and c['edge']
                                    and c['edge'] - now < CANVAS_LEAD - CANVAS_STUCK})
    if not runs and not encs:
        return
    sample_stages()
    for enc in encs:
        proc = enc.get('proc')
        if not proc or proc.poll() is not None or proc.why:
            continue        # (a canvas has none: its instances are judged inside run_canvas - late / ahead / LOGO_CONNECT)
        with RESTREAM_LOCK:
            idle = not logo_users(enc['stage'])
        if idle:
            logo_cut(proc, 'idle')      # its last logo push is gone: the encoder (and its CPU) goes too
        elif not enc['feed']:
            if now - enc['spawned'] > LOGO_CONNECT:
                logo_cut(proc, 'connect')
        elif now - (enc['advance_at'] or enc['spawned']) > RESTREAM_STALL:
            logo_cut(proc, 'stall')
        else:
            # does it keep up with real time? An encoder short of CPU reads the stage late, and every logo channel
            # gets a broken picture while all looks fine here: media seconds made are compared with the clock
            ref = enc['lag']
            if ref is None:
                enc['lag'] = (now, enc['out_s'])
            elif now - ref[0] >= RESTREAM_LAG_WINDOW:
                if (now - ref[0]) - (enc['out_s'] - ref[1]) > RESTREAM_LAG_MAX and stage_flow(enc['stage'])['flowing']:
                    logo_cut(proc, 'behind')
                else:
                    enc['lag'] = (now, enc['out_s'])
    for run in runs:
        proc = run.get('proc')
        if not proc or proc.poll() is not None or run['killed'] or run['status'] == 'stopping':
            continue
        if run.get('logo') and not logo_ok(run['stage']):
            run['lag'] = None           # its feed is the one in trouble: judged there, not as this destination's fault
            continue
        if run['status'] != 'streaming':
            # whatever the byte counter did (the FLV header alone moves it): no picture left in time
            if run['spawned'] and now - run['spawned'] > RESTREAM_CONNECT:
                run['killed'] = 'connect'
                proc.kill()
        elif now - (run['advance_at'] or run['since']) > RESTREAM_STALL:
            run['killed'] = 'stall'
            proc.kill()
        else:
            # Bytes move, but does the push keep up? A destination (or uplink) slower than real time
            # makes ffmpeg read the stage late, MediaMTX then discards packets for it and the picture
            # at the platform breaks up while everything here looks fine. Media seconds sent are
            # compared with the clock over a window; falling behind = cut and reconnect at the live edge.
            ref = run['lag']
            if ref is None:
                run['lag'] = (now, run['sent'])
            elif now - ref[0] >= RESTREAM_LAG_WINDOW:
                if (now - ref[0]) - (run['sent'] - ref[1]) > RESTREAM_LAG_MAX and stage_flow(run['stage'])['flowing']:
                    run['killed'] = 'behind'
                    proc.kill()
                else:
                    run['lag'] = (now, run['sent'])
    try:
        (RESTREAM / '.alive').touch()   # resume_restreams: how long was the app away?
    except OSError:
        log.exception('restream: could not touch the heartbeat file (a restart would not resume)')


def restream_watch_loop():
    while True:
        try:
            restream_watch_once()
            set_warning('rswatch', None)
        except Exception as e:  # noqa: BLE001 - keep looping, but say so on the page
            log.exception('restream watch failed')
            set_warning('rswatch', f'ตัวเฝ้า Restream ล้มเหลว (ช่องที่ค้างจะไม่ถูกตัดให้เอง): {type(e).__name__}: {e}')
        time.sleep(RESTREAM_TICK)


def repair_restreams(now=None):
    """An armed destination with no thread is one whose end could not be written (disk full). Left
    alone it would stay "armed" for ever and a restart would push it again: write the end now."""
    now = now or time.time()
    for f in sorted(RESTREAM.glob('*.json')) if RESTREAM.exists() else []:
        stage = f.stem
        if not NAME_RE.match(stage):
            continue
        with RESTREAM_LOCK:
            try:
                for d in load_dests(stage):
                    if d.get('armed') and (stage, d['id']) not in RESTREAM_RUN:
                        set_dest(stage, d['id'], armed=False, last={
                            'status': 'failed', 'at': now, 'air': 0, 'by': 'system',
                            'text': 'ตัวส่งหยุดไปโดยไม่ได้บันทึกสาเหตุ ดู log ของ web แล้วกดเริ่มใหม่'})
                        rs_event(stage, d.get('name'), 'พบช่องที่ค้างสถานะกำลังส่งโดยไม่มีตัวส่ง ปลดให้แล้ว')
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                log.exception('restream: could not repair the destinations of %s', stage)


def resume_restreams():
    """After a restart, carry on what was being sent - but only if the app was away for less than
    the reconnect window and the PIN is still set. A server that was off overnight must not put
    tomorrow's rehearsal on the public channels with yesterday's keys."""
    alive = RESTREAM / '.alive'
    away = time.time() - alive.stat().st_mtime if alive.exists() else None
    fresh = bool(RESTREAM_PIN) and away is not None and away <= RECONNECT_MIN * 60
    sample_stages()   # so a resumed push starts from what MediaMTX says, not from "never asked"
    try:
        # a live set's members push held (backstage). The hold lives on the run, not on the destination, so it is carried
        # on here: a reconnect still re-holds a broadcast someone set to Auto-start meanwhile (yt_broadcast)
        with RESTREAM_LOCK:
            in_sets = {(y.get('stage'), i): y['id'] for y in load_shows() if y.get('live') for i in y.get('dests') or []}
    except (OSError, ValueError):
        log.exception('restream: the live sets cannot be read: resumed members are not held again on a reconnect')
        in_sets = {}        # (show_tick says a bad shows file loud)
    for f in sorted(RESTREAM.glob('*.json')):
        stage = f.stem
        if not NAME_RE.match(stage):
            continue
        try:
            armed = [d for d in load_dests(stage) if d.get('armed')]
            for d in armed:
                did, text = d['id'], None
                if not fresh:
                    text = ('แอปเริ่มใหม่โดยไม่มี RESTREAM_PIN จึงไม่ส่งต่อให้เอง' if not RESTREAM_PIN else
                            f'แอปหยุดไป {away / 60:.0f} นาที เกินช่วงต่อกลับ จึงไม่ส่งต่อให้เอง กดเริ่มใหม่เมื่อพร้อม' if away is not None
                            else 'ไม่รู้ว่าแอปหยุดไปนานเท่าไร จึงไม่ส่งต่อให้เอง กดเริ่มใหม่เมื่อพร้อม')
                else:
                    try:
                        # no lookup here: the network may not be up yet in the first second after a
                        # restart, and run_push checks the name before every connection anyway
                        dest = (yt_placeholder(d) if d.get('kind') in API_KINDS
                                else rtmp_dest(d.get('server'), d.get('key'), resolve=False))
                    except BadRequest as e:
                        text = f'ส่งต่อหลังแอปเริ่มใหม่ไม่ได้: {e}'
                    if not text and d.get('logo'):
                        try:
                            with RESTREAM_LOCK:
                                logo_admit(stage, d.get('name'), resumed=True)
                        except (ClipError, BadRequest) as e:
                            text = f'ส่งต่อหลังแอปเริ่มใหม่ไม่ได้: {e}'
                if text:
                    set_dest(stage, did, armed=False, last={'status': 'stopped', 'text': text, 'at': time.time(),
                                                            'air': 0, 'by': 'system'})
                    rs_event(stage, d.get('name'), text)
                    continue
                with RESTREAM_LOCK:
                    run = RESTREAM_RUN[(stage, did)] = new_run(stage, d, dest, {'hold': True, 'set': in_sets[(stage, did)]} if (stage, did) in in_sets else None)
                    run['yt_resumed'] = d.get('kind') in API_KINDS   # carries on its live, never makes a new one
                rs_event(stage, d.get('name'), f'แอปเริ่มใหม่ (หยุดไป {away:.0f} วินาที) ส่งต่อให้เอง')
                threading.Thread(target=run_push, args=(stage, did), daemon=True,
                                 name=f'restream-{stage}-{did[:8]}').start()
        except (OSError, ValueError, KeyError, TypeError, AttributeError, BadRequest) as e:
            # a bad or unwritable file is a warning on the page; it must not stop the app from starting
            log.exception('restream: could not resume %s', stage)
            set_warning(f'restream:{stage}', f'อ่านหรือเขียนรายการปลายทาง Restream ของ {stage} ไม่ได้: {type(e).__name__}: {e}')


# ---------- live sets ("ชุดไลฟ์"): several destinations of one stage started, captioned and stopped as one ----------
# One button sends a stage out to several destinations (YouTube API + Facebook API, say) under one title and caption,
# by hand or at a time set ahead. Whatever ends one of them - Stop on its row, the platform ending it, the stage going
# away, a failure that will not recover, an app restart it did not come back from - stops the others too: a show never
# goes on half out. A reconnect is not an end. The server runs the times: nobody has to keep the page open.
# As StreamYard: a set first goes to BACKSTAGE - every member pushes into a preview that nobody sees (YouTube: a held
# broadcast, Facebook: an unpublished live) - and one Go Live puts them all on air (by hand, or by itself when ready
# and its start time has come). A YouTube member can be made AHEAD: the upcoming entry (its link, its thumbnail) is on
# the channel from the moment the set is saved. Facebook cannot be made ahead safely (its scheduling API is deprecated
# and undocumented), so it is made when the set enters backstage.
SHOWS = DATA / 'shows.json'        # every stage's sets in one file (the restream/ files are one per stage, globbed)
SHOW_THUMBS = DATA / 'show-thumbs'  # <set>-<destination>: a YouTube member's thumbnail, as uploaded
SHOW_LEAD = 5 * 60                 # a start time opens backstage this long before it (so it can go live on the minute)
SHOW_READY_EVERY = 10              # how often a set in backstage asks the platforms whether each member's picture is in
SHOW_READY_FAST = 3                # ... while one of them is not in yet (the page waits on it to press Go Live)
SHOW_HOLD_EVERY = 30               # ... and this often whether each held YouTube broadcast is still held (someone may turn
                                   # Auto-start on in Studio mid-backstage: with the picture arriving it would air)
SHOW_SYNC_EVERY = 60               # how often a set whose YouTube entries made ahead could not be written tries again
SHOW_THUMB_MAX = 2 * 1024 * 1024   # bytes: YouTube's limit for a thumbnail sent in one request
SHOW_READY = {}                    # set id -> {destination id: {'ok', 'why', 'at'}} (LOCK): for the page
SHOW_SYNCING = set()               # set ids whose entries made ahead are being written (RESTREAM_LOCK)
SHOW_GOING = set()                 # set ids a Go Live is working on (RESTREAM_LOCK): a second click or the schedule waits
SHOW_ASKING = set()                # set ids whose readiness / auto Go Live is being asked, off the loop (RESTREAM_LOCK)
SHOW_RUN_TH = {'connecting': 'กำลังเชื่อมต่อ', 'retrying': 'หลุด กำลังต่อใหม่', 'waiting': 'รอสัญญาณเวที',
               'stopping': 'กำลังหยุด', 'stalled': 'ไม่มีข้อมูลออก'}
SHOW_TICK = 2                      # the loop's turn: how soon "stop together" follows an end
SHOW_RETRY = 10                    # a due start the stage cannot take yet is tried again this often
SHOW_WAIT = 120 * 60               # a start time with no end time waits this long for the stage, then gives up (said)
SHOW_CAPTION_MAX = 5000            # bytes of UTF-8: YouTube's limit on a description
SHOW_MAX = 8                       # sets per stage
SHOW_STARTING = set()              # set ids a start is working on (RESTREAM_LOCK): a second click or the schedule waits


def load_shows():
    try:
        return json.loads(SHOWS.read_text())
    except FileNotFoundError:
        return []       # a corrupt file raises: loud, never "no sets" (and never a schedule silently dropped)


def save_shows(items):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = SHOWS.with_suffix('.tmp')
    tmp.write_text(json.dumps(items, ensure_ascii=False))
    tmp.replace(SHOWS)


def set_show(sid, **fields):
    """Like set_dest: load, change one, save, under the lock. -> the record, or None if it is gone."""
    with RESTREAM_LOCK:
        items = load_shows()
        for x in items:
            if x['id'] == sid:
                x.update(fields)
                save_shows(items)
                return x
    return None


def show_when(text):
    """'YYYY-MM-DDTHH:MM' (a datetime-local field) read as Thai time -> epoch; empty -> None."""
    if text in (None, ''):
        return None
    try:
        return datetime.strptime(str(text)[:16], '%Y-%m-%dT%H:%M').replace(tzinfo=BKK).timestamp()
    except ValueError:
        raise BadRequest(f'เวลา {str(text)[:20]!r} อ่านไม่ออก ใช้รูปแบบ ปี-เดือน-วัน ชั่วโมง:นาที')


def show_clock(t):
    return datetime.fromtimestamp(t, BKK).strftime('%d/%m %H:%M')


def show_caption(text):
    """A caption both platforms take: no < > (YouTube refuses them in a description), no control characters but
    new lines, at most SHOW_CAPTION_MAX bytes."""
    text = re.sub(r'[<>\x00-\x09\x0b-\x1f\x7f]', '', str(text or '').replace('\r\n', '\n')).strip()
    if len(text.encode()) > SHOW_CAPTION_MAX:
        raise BadRequest(f'แคปชั่นยาวเกินไป ({len(text.encode())} ไบต์) YouTube รับได้ไม่เกิน {SHOW_CAPTION_MAX} ไบต์ '
                         '(ภาษาไทยราว 1,600 ตัวอักษร)')
    return text


def show_warning_clear_if(sid, marker):
    """The set's alert line goes if it is still the one about marker (another alert written since stays)."""
    with LOCK:
        cur = WARNINGS.get(f'show:{sid}') or ''
    if marker in cur:
        set_warning(f'show:{sid}', None)


def show_hold_clear(sid, ids):
    """The members' own alert lines (a held broadcast that aired by itself, or could not be held): cleared once their
    claim is over (counted by Go Live, held again, the set ended or deleted, a new round)."""
    for i in ids:
        set_warning(f'show:{sid}:{i}', None)


def show_alarm(sid, msg):
    """A set's final word (did not start, started only in part): a new alert, not held back by the "still waiting"
    bar of the same set that went out a moment before (as relay_alarm)."""
    key = f'show:{sid}'
    with LOCK:
        WARNINGS.pop(key, None)
        NOTIFY_SENT.pop(key, None)
    set_warning(key, msg)


def show_state(x, now):
    """live (on air) / backstage (pushing into previews) / waiting (its time has come, backstage not opened yet)
    / scheduled / idle."""
    if x.get('live'):
        return 'live' if x.get('phase') == 'live' else 'backstage'
    if x.get('start_at') and not x.get('fired'):
        return 'waiting' if now >= x['start_at'] - SHOW_LEAD else 'scheduled'
    return 'idle'


def show_meta(x, did):
    """What a member pushes under: the set's title and caption, or the member's own where the set gives one."""
    per = (x.get('per') or {}).get(did) or {}
    title, caption = per.get('title') or x.get('title') or '', per.get('caption') or x.get('caption') or ''
    return {'caption': caption, **({'title': title} if title else {})}


def show_thumb_path(sid, did):
    return SHOW_THUMBS / f'{sid}-{did}'


def show_thumb_sig(sid, did):
    try:
        st = show_thumb_path(sid, did).stat()
        return f'{st.st_size}-{int(st.st_mtime)}'
    except FileNotFoundError:
        return None


def show_view(x, dests, now):
    by_id = {d['id']: d for d in dests}
    sigs = {i: s for i in x.get('dests') or [] if (s := show_thumb_sig(x['id'], i))}
    return {'id': x['id'], 'name': x.get('name'), 'dests': list(x.get('dests') or []), 'title': x.get('title') or '',
            'caption': x.get('caption') or '', 'start_at': x.get('start_at'), 'end_at': x.get('end_at'),
            'state': show_state(x, now), 'text': x.get('text'), 'at': x.get('at'), 'started_at': x.get('started_at'),
            'live_at': min((x.get('went') or {}).values(), default=None),      # the first Go Live that took
            'missing': [i for i in x.get('dests') or [] if i not in by_id], 'golive': x.get('golive') or 'manual',
            'ahead': bool(x.get('ahead')), 'lead_min': SHOW_LEAD // 60, 'went': sorted((x.get('went') or {}).keys()),
            'rehearsed': sorted(x.get('rehearsed') or []), 'golive_unconf': sorted(x.get('golive_unconf') or []),
            'per': {i: {'title': (v or {}).get('title') or '', 'caption': (v or {}).get('caption') or ''}
                    for i, v in (x.get('per') or {}).items()},
            'events': {i: {'id': e.get('id'), 'link': f'https://youtu.be/{e["id"]}' if e.get('id') else None,
                           'thumb': bool(e.get('thumb'))} for i, e in (x.get('events') or {}).items()},
            'thumbs': list(sigs), 'thumb_sigs': sigs,       # (the sig: a picture changed on another page is asked for again)
            'thumb_errors': [w for i in x.get('dests') or [] if (w := WARNINGS.get(f'showthumb:{(by_id.get(i) or {}).get("broadcast")}'))],
            'sync_error': x.get('sync_error'), 'ready': dict(SHOW_READY.get(x['id']) or {})}


def save_show(stage, body, now=None):
    now = now or time.time()
    restream_file(stage)    # refuses an odd stage name
    sid = body.get('id')
    if sid is not None and not (isinstance(sid, str) and CLIP_ID_RE.match(sid)):
        raise BadRequest('รหัสชุดไลฟ์ไม่ถูกต้อง')
    name = re.sub(r'[\x00-\x1f\x7f]', '', str(body.get('name') or '')).strip()[:60]
    if not name:
        raise BadRequest('ตั้งชื่อชุดไลฟ์ก่อน')
    ids = body.get('dests')
    if not isinstance(ids, list) or not all(isinstance(i, str) and CLIP_ID_RE.match(i) for i in ids):
        raise BadRequest('เลือกปลายทางของชุดนี้')
    ids = list(dict.fromkeys(ids))
    title = re.sub(r'[<>\x00-\x1f\x7f]', '', str(body.get('title') or '')).strip()[:100]
    caption = show_caption(body.get('caption'))
    start, end = show_when(body.get('start')), show_when(body.get('end'))
    golive = body.get('golive') or 'manual'
    if golive not in ('manual', 'auto'):
        raise BadRequest('Go Live ต้องเป็น manual หรือ auto')
    ahead = bool(body.get('ahead'))
    if ahead and start is None:
        raise BadRequest('สร้างไลฟ์ล่วงหน้าบน YouTube ต้องตั้งเวลาเริ่ม')
    per_in = body.get('per') or {}
    if not isinstance(per_in, dict):
        raise BadRequest('ค่าที่ตั้งแยกต่อช่องไม่ถูกต้อง')
    per = {}
    for i, v in per_in.items():
        if i in ids and isinstance(v, dict):
            t = re.sub(r'[<>\x00-\x1f\x7f]', '', str(v.get('title') or '')).strip()[:100]
            c = show_caption(v.get('caption'))
            if t or c:
                per[i] = {'title': t, 'caption': c}
    with RESTREAM_LOCK:
        known = {d['id'] for d in load_dests(stage)}
        if not ids or not set(ids) <= known:
            raise BadRequest('เลือกปลายทางของเวทีนี้อย่างน้อยหนึ่งช่อง (บางช่องที่เลือกอาจถูกลบไปแล้ว รีเฟรชหน้า)')
        if len(ids) > RESTREAM_PER_STAGE:
            raise BadRequest(f'ชุดหนึ่งมีได้ไม่เกิน {RESTREAM_PER_STAGE} ช่อง')
        items = load_shows()
        old = next((x for x in items if x['id'] == sid), None) if sid else None
        if sid and (not old or old.get('stage') != stage):
            raise BadRequest('ไม่พบชุดไลฟ์นี้ อาจถูกลบไปแล้ว')
        if sid in SHOW_STARTING:
            raise ClipError('กำลังเริ่มชุดนี้อยู่ รอสักครู่แล้วค่อยแก้')
        if old and old.get('live'):
            # a set in backstage or on air keeps its outputs and caption (both are on the platforms already), and its start
            # (in backstage it is when "Go Live by itself" fires): only its name, its end and how it goes live can change
            if (ids, title, caption, per, start, ahead) != (old.get('dests'), old.get('title') or '', old.get('caption') or '',
                                                           old.get('per') or {}, old.get('start_at'), bool(old.get('ahead'))):
                raise BadRequest('ชุดนี้อยู่ใน Backstage หรือออกอากาศอยู่ แก้ได้แค่ชื่อชุด เวลาจบ และวิธี Go Live '
                                 'หยุดก่อนถ้าจะเปลี่ยนช่อง แคปชั่น เวลาเริ่ม หรือไลฟ์ล่วงหน้า')
        elif start is not None and start != (old or {}).get('start_at') and start < now - 60:
            raise BadRequest(f'เวลาเริ่ม {show_clock(start)} ผ่านไปแล้ว')
        if end is not None:
            if end <= now and end != (old or {}).get('end_at'):
                raise BadRequest(f'เวลาจบ {show_clock(end)} ผ่านไปแล้ว')
            if start is not None and end <= start:
                raise BadRequest('เวลาจบต้องหลังเวลาเริ่ม')
        if not old and sum(1 for x in items if x.get('stage') == stage) >= SHOW_MAX:
            raise BadRequest(f'เวทีหนึ่งมีชุดไลฟ์ได้ไม่เกิน {SHOW_MAX} ชุด')
        dests = {d['id']: d for d in load_dests(stage)}
        # (only a start time or 'ahead' asked for now is held to it: a set on air, or one already made ahead for this
        # start, keeps saving its name and end time)
        if (ahead and not (old or {}).get('events') and start - now < 120 and any(dests[i].get('kind') == 'ytapi' for i in ids)
                and not (old and old.get('ahead') and start == old.get('start_at'))):
            raise BadRequest('ไลฟ์ล่วงหน้าบน YouTube ต้องตั้งเวลาเริ่มอย่างน้อย 2 นาทีจากนี้')
        rec = old or {'id': uuid.uuid4().hex, 'stage': stage}
        if not old:
            items.append(rec)
        moved = start != rec.get('start_at')
        dropped = [i for i in (old or {}).get('dests') or [] if i not in ids]
        rec.update(name=name, dests=ids, title=title, caption=caption, start_at=start, end_at=end, golive=golive,
                   ahead=ahead, per=per)
        # the members that were Public when the set was saved (the page asks first): only those may be made, or turned,
        # PUBLIC ahead - never by the clock after a destination is changed to Public later
        rec['public_ok'] = [i for i in ids if dests[i].get('kind') == 'ytapi' and dests[i].get('privacy') == 'public']
        if moved:
            rec.update(fired=False, tried=0, consumed=False)     # a new start time: it fires again
        rec['waited'] = None                     # (the bar is cleared below: a reason that still holds is said again)
        save_shows(items)
        set_warning(f'show:{rec["id"]}', None)
        sid = rec['id']
    for i in dropped:
        try:
            show_thumb_path(sid, i).unlink()
        except FileNotFoundError:
            pass
    show_sync(sid, check=True)      # the YouTube entries made ahead follow what was saved (outside the lock: it asks YouTube)
    with RESTREAM_LOCK:
        rec = next((x for x in load_shows() if x['id'] == sid), rec)
        return show_view(rec, load_dests(stage), now)


def delete_show(stage, sid):
    with RESTREAM_LOCK:
        items = load_shows()
        x = next((y for y in items if y['id'] == sid and y.get('stage') == stage), None)
        if not x:
            raise BadRequest('ไม่พบชุดไลฟ์นี้ อาจถูกลบไปแล้ว')
        if x.get('live') or sid in SHOW_STARTING or sid in SHOW_SYNCING:
            raise ClipError('ชุดนี้กำลังส่งหรือกำลังเริ่มอยู่ กดหยุดทั้งชุดก่อนแล้วค่อยลบ (ปลายทางในชุดไม่ถูกลบ)')
        # what it made ahead on YouTube is handed to the repair before the set goes: never forgotten on the channel
        show_drop_events(x, list((x.get('events') or {}).keys()))
        save_shows([y for y in items if y['id'] != sid])
    for i in x.get('dests') or []:
        try:
            show_thumb_path(sid, i).unlink()
        except FileNotFoundError:
            pass
    set_warning(f'show:{sid}', None)
    show_hold_clear(sid, x.get('dests') or [])


def show_start(stage, sid, known=None, by='user'):
    """Open BACKSTAGE: every destination of a set pushes into a preview nobody sees (a held YouTube broadcast - the
    one made ahead if there is one - and an unpublished Facebook live), under its title and caption. Nothing goes on
    air until Go Live (show_golive). If any member cannot start, the ones that did are stopped again: a set goes out
    whole, or not at all. -> {'results': [...], 'ok': bool, 'text': str}"""
    with RESTREAM_LOCK:
        x = next((y for y in load_shows() if y['id'] == sid and y.get('stage') == stage), None)
        if not x:
            raise BadRequest('ไม่พบชุดไลฟ์นี้ อาจถูกลบไปแล้ว')
        if x.get('live') or sid in SHOW_STARTING:
            raise ClipError('ชุดนี้กำลังส่งอยู่แล้ว')
        if sid in SHOW_SYNCING:
            # its entry made ahead (the link on the page) is being written: backstage takes it on, never makes its own
            raise ClipError('กำลังสร้างหรือแก้ไลฟ์ล่วงหน้าบน YouTube ของชุดนี้อยู่ รอสักครู่')
        dests = {d['id']: d for d in load_dests(stage)}
        ids = list(x.get('dests') or [])
        gone = [i for i in ids if i not in dests]
        if not ids or gone:
            raise BadRequest(f'ชุดนี้มีปลายทางที่ถูกลบไปแล้ว {len(gone)} ช่อง แก้ชุดแล้วเลือกใหม่' if gone else 'ชุดนี้ยังไม่มีปลายทาง')
        busy = [dests[i]['name'] for i in ids if (stage, i) in RESTREAM_RUN]
        if busy:
            raise ClipError(f'{", ".join(busy)} กำลังส่งอยู่นอกชุดนี้ หยุดช่องนั้นก่อน (ชุดต้องเริ่มทุกช่องพร้อมกันภายใต้แคปชั่นเดียวกัน)')
        # a set mid-start counts: it has not reached RESTREAM_RUN yet
        mine = {i for y in load_shows() if y.get('stage') == stage and (y.get('live') or y['id'] in SHOW_STARTING)
                for i in y.get('dests') or []}
        if mine & set(ids):
            raise ClipError('ปลายทางบางช่องของชุดนี้อยู่ในอีกชุดที่กำลังส่งหรือกำลังเริ่ม')
        if x.get('end_at') and time.time() >= x['end_at']:
            raise BadRequest(f'เวลาจบที่ตั้งไว้ {show_clock(x["end_at"])} ผ่านไปแล้ว แก้เวลาจบหรือเอาออกก่อน')
        # what start_one would refuse one member at a time is refused here for the whole set, as a ClipError: the
        # schedule tries again, and nothing goes up on the platforms only to be taken down again
        with REPLAY_LOCK:
            used = len(RESTREAM_RUN) + len(REPLAY_RUN)
        if used + len(ids) > RESTREAM_MAX:
            raise ClipError(f'ชุดนี้มี {len(ids)} ช่อง แต่เน็ตขาออกว่างอีก {max(0, RESTREAM_MAX - used)} ช่อง '
                            f'(ส่งพร้อมกันได้ไม่เกิน {RESTREAM_MAX} ช่องรวมทุกเวทีและ Replay)')
        if any((stage, i) in YT_ENDING or (stage, i) in FB_ENDING for i in ids):
            raise ClipError('บางช่องของชุดนี้กำลังจบไลฟ์ครั้งก่อนที่ค้างอยู่ รอสักครู่')
        ticked = [dests[i].get('name') for i in ids if dests[i].get('logo')]
        if ticked:
            logo_admit(stage, ', '.join(map(str, ticked)))     # refused whole, before anything is made on YouTube / Facebook
        SHOW_STARTING.add(sid)
    events = x.get('events') or {}
    metas = {i: {**show_meta(x, i), 'hold': True, 'set': sid,
                 **({'ahead_bid': events[i]['id']} if dests[i].get('kind') == 'ytapi' and (events.get(i) or {}).get('id') else {})}
             for i in ids}
    try:
        try:
            results = start_restream(stage, ids, known, metas=metas,   # (raises when the stage cannot be sent at all: nothing started)
                                     why=f'เริ่มส่ง: ชุดไลฟ์ "{x.get("name")}" ' + ('ตามเวลาที่ตั้งไว้' if by == 'schedule' else 'กดเข้า Backstage'))
            bad = [r for r in results if not r.get('ok')]
            now = time.time()
            # a hand start once its time has come IS that round: a later Stop is not undone by the schedule
            fired = True if by == 'schedule' or (x.get('start_at') and now >= x['start_at'] - SHOW_LEAD) else x.get('fired')
            with RESTREAM_LOCK:
                if bad:
                    names = '; '.join(f'{dests[r["id"]]["name"]}: {r.get("error")}' for r in bad)
                    text = f'ไม่ได้เริ่มทั้งชุด เพราะเริ่มไม่ได้ {len(bad)} ช่อง ({names})'
                    started = [r['id'] for r in results if r.get('ok')]
                    if started:
                        stop_restream(stage, started, f'หยุดคืนเพราะชุด "{x.get("name")}" เริ่มไม่ครบ', 'show')
                    set_show(sid, live=False, at=now, text=text[:600], fired=fired, waited=None)
                else:
                    text = (f'เข้า Backstage ทั้งชุด {len(ids)} ช่อง' + (' ตามเวลาที่ตั้งไว้' if by == 'schedule' else '')
                            + (' · Go Live เองเมื่อทุกช่องพร้อม' + (' และถึงเวลาเริ่ม' if x.get('start_at') else '')
                               if x.get('golive') == 'auto' else ' · ยังไม่ออกอากาศ กด Go Live เมื่อพร้อม'))
                    set_show(sid, live=True, started_at=now, at=now, text=text, fired=fired, waited=None, phase='backstage',
                             went={}, rehearsed=[], golive_unsure=[], golive_unconf=[], golive_waited=None)
                rs_event(stage, f'ชุด {x.get("name")}', text)
        except BaseException:
            # whatever went wrong after members started (a write that failed, anything unforeseen): none of them may
            # go on outside the set, with no end time and no "stop together"
            with RESTREAM_LOCK:
                left = [i for i in ids if (stage, i) in RESTREAM_RUN and not RESTREAM_RUN[(stage, i)]['stop'].is_set()]
                if left:
                    stop_restream(stage, left, f'หยุดคืนเพราะเริ่มชุด "{x.get("name")}" ไม่สำเร็จ', 'show')
            raise
        if bad and by == 'schedule':
            show_alarm(sid, f'ชุดไลฟ์ "{x.get("name")}" เวที {stage}: {text}')
        elif not bad:
            set_warning(f'show:{sid}', None)
            show_hold_clear(sid, ids)
        return {'results': results, 'ok': not bad, 'text': text}
    finally:
        with RESTREAM_LOCK:
            SHOW_STARTING.discard(sid)


def show_member(stage, did):
    """A member's destination record as a push sees it (its live/broadcast ids, privacy, channel), or None."""
    return next((d for d in load_dests(stage) if d['id'] == did), None)


def show_golive(stage, sid, by='user'):
    """One Go Live of a set at a time: two at once would both send ready -> live, and the loser's refusal would be
    written over the winner's "went"."""
    with RESTREAM_LOCK:
        if sid in SHOW_GOING:
            raise ClipError('กำลัง Go Live ชุดนี้อยู่ รอผลก่อน')
        SHOW_GOING.add(sid)
    try:
        return show_golive_once(stage, sid, by)
    finally:
        with RESTREAM_LOCK:
            SHOW_GOING.discard(sid)


def show_golive_once(stage, sid, by='user'):
    """GO LIVE: every member in backstage goes on air together - a YouTube broadcast transitions to live, a public
    Facebook preview is published (an unpublished one stays a preview: a rehearsal), a key destination is already
    out (its platform decides). Refused whole while any member is not ready, so a show never starts on one platform
    while another has no picture. One that fails on the way is said, and can be tried again (the others stay on air).
    -> {'results': [...], 'ok': bool, 'text': str}"""
    with RESTREAM_LOCK:
        x = next((y for y in load_shows() if y['id'] == sid and y.get('stage') == stage), None)
        if not x:
            raise BadRequest('ไม่พบชุดไลฟ์นี้ อาจถูกลบไปแล้ว')
        if not x.get('live'):
            raise ClipError('ชุดนี้ยังไม่ได้เข้า Backstage กดเข้า Backstage ก่อน')
        went = dict(x.get('went') or {})
        todo = [i for i in x.get('dests') or [] if i not in went]
        if not todo:
            return {'results': [], 'ok': True, 'text': 'ออกอากาศครบทุกช่องแล้ว' if not x.get('rehearsed')
                    else 'Go Live ครบทุกช่องแล้ว (บางช่องเป็นการซ้อม: Facebook ไม่เผยแพร่)'}
        recs, waits = {}, []
        for i in todo:
            run, d = RESTREAM_RUN.get((stage, i)), show_member(stage, i)
            if not d or not run or run['stop'].is_set():
                raise ClipError(f'"{(d or {}).get("name") or i[:8]}" ไม่ได้ส่งอยู่ Go Live ไม่ได้')
            if run['status'] != 'streaming':
                waits.append(f'"{d.get("name")}" ยังไม่ส่งถึงปลายทาง ({SHOW_RUN_TH.get(run["status"], run["status"])})')
            recs[i] = d
    # ready? asked of the platforms (outside the lock): YouTube sees the stream, Facebook has the preview
    for i, d in recs.items():
        if any(w.startswith(f'"{d.get("name")}"') for w in waits):
            continue
        if canvas_not_live(stage, i):
            waits.append(f'"{d.get("name")}" {canvas_not_live(stage, i)}')
            continue
        try:
            ok, why = (yt_ready(d) if d.get('kind') == 'ytapi' else fb_ready(d) if d.get('kind') == 'fbapi' else (True, ''))
        except YTError as e:
            ok, why = False, f'ถามแพลตฟอร์มไม่ได้ ({e})'
        if not ok:
            waits.append(f'"{d.get("name")}" {why}')
    if waits:
        raise ClipError('ยังไม่พร้อม Go Live: ' + ' · '.join(waits))
    results, sent = {}, set()

    def one(i, d):
        mark = lambda: sent.add(i)      # noqa: E731 - the call that changes the state is about to go out
        try:
            text = (yt_golive(stage, d, mark) if d.get('kind') == 'ytapi' else fb_golive(stage, d, mark) if d.get('kind') == 'fbapi'
                    else 'ปลายทางแบบใส่ Stream key ออกอากาศตามที่ตั้งไว้บนแพลตฟอร์ม')
            # what Facebook answered decides it: an unpublished preview stays a preview (done, nothing went out)
            results[i] = {'id': i, 'ok': True, 'note': text, 'rehearsal': text == FB_REHEARSAL,
                          'unconfirmed': text.startswith(YT_UNCONFIRMED)}
        except YTError as e:
            # no answer (or a 5xx) once the transition / publish went out: it may have happened - a press again finds
            # out ("อยู่แล้ว"). Before that (a read failed), nothing was asked of the platform: a plain "not yet"
            unsure = yt_unsure(e) and i in sent
            results[i] = {'id': i, 'ok': False, 'unsure': unsure,
                          'error': f'ไม่ได้คำตอบที่ชัดเจน ({e}): อาจออกอากาศไปแล้ว กด Go Live อีกครั้งเพื่อตรวจ' if unsure else str(e)}
        except Exception as e:  # noqa: BLE001 - one member's surprise must not hide the others' results
            log.exception('show %s: go live of %s', sid[:8], i[:8])
            results[i] = {'id': i, 'ok': False, 'error': f'{type(e).__name__}: {e}'}
    # together: each platform's call in its own thread, so the slowest does not hold the others back
    threads = [threading.Thread(target=one, args=(i, d), daemon=True, name=f'golive-{i[:8]}') for i, d in recs.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(YT_TIMEOUT * 4 + YT_LIVE_WAIT)     # (yt_golive's own worst case: three calls, the wait for live, one more ask)
    now = time.time()
    out = [results.get(i) or ({'id': i, 'ok': False, 'unsure': True,
                               'error': 'ยังไม่ได้คำตอบจากแพลตฟอร์มในเวลา: อาจออกอากาศไปแล้ว กด Go Live อีกครั้งเพื่อตรวจ'} if i in sent else
                              {'id': i, 'ok': False, 'error': 'ไม่ได้คำตอบจากแพลตฟอร์มในเวลา ลองกด Go Live อีกครั้ง'}) for i in recs]
    rehearsed = set(x.get('rehearsed') or [])       # members an earlier press found to be only a preview
    for r in out:
        if r['ok']:
            went[r['id']] = now
            if r.get('rehearsal'):
                rehearsed.add(r['id'])
    bad = [r for r in out if not r['ok']]
    names = {i: (show_member(stage, i) or {}).get('name') or i[:8] for i in x.get('dests') or []}
    # the headline is the whole set's (an earlier press counts): a retry of the one left never says "nothing aired"
    # while another member is on air, nor "the whole set" while one is a rehearsal
    # a transition YouTube took but has not shown live yet is counted (went), and said as waiting - never as on air
    unconf = [r for r in out if r.get('unconfirmed')]
    waiting = {r['id'] for r in unconf} | {i for i in x.get('golive_unconf') or [] if i in went and i not in recs and yt_cycle(stage, i) != 'live'}
    aired = [i for i in went if i not in rehearsed and i not in waiting]
    quote = lambda ids: ', '.join(f'"{names.get(i) or i[:8]}"' for i in ids)     # noqa: E731
    text = ' · '.join(filter(None, [
        ('ออกอากาศทั้งชุดแล้ว' if not bad and not rehearsed and not waiting else f'ออกอากาศ {len(aired)} จาก {len(x.get("dests") or [])} ช่อง'
         if aired else '' if waiting or any(r.get('unsure') for r in bad) else 'ยังไม่มีช่องไหนออกอากาศจริง'),     # (no answer: it may have)
        f'ซ้อม (Facebook ไม่เผยแพร่ ไม่มีผู้ชม): {quote(sorted(rehearsed))}' if rehearsed else '',
        (YT_WAITING + ': ' + '; '.join([f'"{names[r["id"]]}" {r["note"]}' for r in unconf]
                                        + [f'"{names.get(i) or i[:8]}" (ยังไม่ขึ้นว่า live)' for i in sorted(waiting - {r['id'] for r in unconf})]))
        if waiting else '',
        ('ยังไม่ออก: ' + '; '.join(f'"{names[r["id"]]}" {r["error"]}' for r in bad if not r.get('unsure'))) if any(not r.get('unsure') for r in bad) else '',
        ('ไม่รู้ผล: ' + '; '.join(f'"{names[r["id"]]}" {r["error"]}' for r in bad if r.get('unsure'))) if any(r.get('unsure') for r in bad) else '',
        'กด Go Live อีกครั้งเพื่อลองช่องที่เหลือ' if bad else '']))
    with RESTREAM_LOCK:
        cur = next((y for y in load_shows() if y['id'] == sid), None)
        left = bool(cur) and not (cur.get('live') and cur.get('started_at') == x.get('started_at'))
        maybe = bool(went) or any(r.get('unsure') for r in out)     # (no answer: it may be on air with no push behind it)
        if left and maybe:
            # the round was left while Go Live was on its way: its end saw nothing on air and kept what was made ahead,
            # which this Go Live may have put on air with no push behind it. Used all the same: the sync below hands
            # it to the repair, which ends one that aired
            set_show(sid, consumed=True)
        # (what failed, not how many went: a retry of the one left fails "1 of 1" where the first said "1 of 2")
        failed = '; '.join(sorted(f'{r["id"]}:{r["error"]}' for r in bad)) or None
        repeat = by == 'schedule' and bad and cur and cur.get('golive_failed') == failed
        if left:
            text = f'ชุดถูกหยุดระหว่าง Go Live ({text}) · ระบบจบไลฟ์ที่อาจขึ้นไปแล้วให้'
        elif cur:
            # golive_unsure: members whose transition may have gone through unanswered - a hold check that then finds
            # them on air must not blame Auto-start (this Go Live's own "no result" alert is the true one)
            unsure = {r['id'] for r in out if r.get('unsure')} | {i for i in cur.get('golive_unsure') or [] if i not in sent and i not in went}
            set_show(sid, went=went, rehearsed=sorted(rehearsed), golive_unsure=sorted(unsure), golive_unconf=sorted(waiting),
                     phase='live' if went else 'backstage', at=now, text=text[:600], golive_waited=None, golive_failed=failed)
        if not repeat:      # (an auto Go Live failing the same way every few seconds is said once)
            for r in out:
                rs_event(stage, names[r['id']], ('Go Live: ' + r['note']) if r['ok']
                         else ('Go Live ไม่รู้ผล: ' if r.get('unsure') else 'Go Live ไม่สำเร็จ: ') + r['error'])
            rs_event(stage, f'ชุด {x.get("name")}', text + (' (ตามเวลาที่ตั้งไว้)' if by == 'schedule' else ''))
    show_hold_clear(sid, [r['id'] for r in out if r['ok']])     # counted: a member's "aired by itself" alert is done
    if (bad or left or waiting) and not repeat:
        show_alarm(sid, f'ชุดไลฟ์ "{x.get("name")}" เวที {stage}: {text}')
    elif not bad and not left and not waiting:
        set_warning(f'show:{sid}', None)        # every member counted and confirmed: an earlier press's alert is over
    if left and maybe:
        show_sync(sid)
    return {'results': out, 'ok': not bad, 'text': text}


def show_drop_events(x, ids):
    """What a set made ahead on YouTube and no longer wants, handed to the repair (youtube-api/orphans.json): it
    deletes one that never aired, forgets one that did. Called with RESTREAM_LOCK held."""
    events = x.get('events') or {}
    left = []
    for i in ids:
        e = events.get(i) or {}
        if not e.get('id') and not e.get('pending'):
            continue
        d = show_member(x['stage'], i) or {}
        aired = bool(x.get('consumed')) and i in (x.get('went') or {})     # its push aired it, ended it and said so
        left.append({'id': uuid.uuid4().hex, 'stage': x['stage'], 'name': f'{d.get("name") or i[:8]} (ชุด {x.get("name")})',
                     'orphan': True, 'channel': e.get('channel') or d.get('channel'), 'channel_title': d.get('channel_title'),
                     **({'yt_broadcast': {'id': e['id'], 'at': time.time(), **({'aired': True} if aired else {})}} if e.get('id') else {}),
                     **({'yt_pending': [e['pending']]} if e.get('pending') else {})})
    if left:
        yt_save_orphans(yt_load_orphans() + left)
        threading.Thread(target=repair_ytapi, daemon=True, name='ytapi-repair').start()


def show_event_sig(x, d, did):
    m = show_meta(x, did)
    return json.dumps([m.get('title') or yt_title(x['stage'], d, x['start_at']), m['caption'], x.get('start_at'), d.get('privacy') or 'private'])


def yt_thumb(bid, path):
    """thumbnails.set: the image as the upload body (YouTube's own upload host; 50 units of quota)."""
    raw = path.read_bytes()
    ctype = 'image/png' if raw[:4] == b'\x89PNG' else 'image/jpeg'
    req = urllib.request.Request(f'{YT_UPLOAD}/thumbnails/set?videoId={quote(bid)}&uploadType=media',
                                 data=raw, method='POST', headers={'Authorization': 'Bearer ' + yt_token(), 'Content-Type': ctype})
    try:
        with urllib.request.urlopen(req, timeout=YT_TIMEOUT * 3) as r:
            r.read()
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get('error') or {}
        except (OSError, ValueError, http.client.HTTPException):
            err = {}
        why = ', '.join(x.get('reason', '') for x in err.get('errors') or []) or err.get('status') or ''
        out = YTError(f'ตั้งภาพปกบน YouTube ไม่ได้ ({e.code} {why}): {str(err.get("message") or "")[:160]}')
        out.code = e.code
        raise out
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise YTError(f'ส่งภาพปกไป YouTube ไม่ได้ ({type(e).__name__})')


def show_sync(sid, check=False):
    """Make the set's YouTube entries made ahead match it: one upcoming broadcast per YouTube API member while the
    set is made ahead and its round is still to come; title, caption, start time, privacy and thumbnail kept up to
    date; one no longer wanted handed to the repair. Every failure is said on the set and tried again later."""
    now = time.time()
    with RESTREAM_LOCK:
        x = next((y for y in load_shows() if y['id'] == sid), None)
        if not x or sid in SHOW_SYNCING:
            return
        SHOW_SYNCING.add(sid)
    try:
        stage = x['stage']
        with RESTREAM_LOCK:
            dests = {d['id']: d for d in load_dests(stage)}
        limit = (x.get('end_at') or (x.get('start_at') or 0) + SHOW_WAIT)
        wanted = (x.get('ahead') and x.get('start_at') and not x.get('consumed') and (x.get('live') or now < limit))
        want = {i for i in x.get('dests') or [] if wanted and (dests.get(i) or {}).get('kind') == 'ytapi'}
        events, errors = dict(x.get('events') or {}), []
        if not x.get('live'):
            drop = [i for i in events if i not in want]
            if drop:
                with RESTREAM_LOCK:
                    show_drop_events(x, drop)
                for i in drop:
                    events.pop(i, None)
        for i in want:
            d, e = dests[i], dict(events.get(i) or {})
            try:
                yt_guard(d)
                sig = show_event_sig(x, d, i)
                m = show_meta(x, i)
                title = m.get('title') or yt_title(stage, d, x['start_at'])
                start = datetime.fromtimestamp(x['start_at'], timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                privacy = d.get('privacy') or 'private'
                if privacy not in yt_privacies():
                    raise YTRefused(f'ปลายทางตั้งเป็น {privacy} แต่เซิร์ฟเวอร์ยอมให้แค่ ' + ' หรือ '.join(yt_privacies()))
                if privacy == 'public' and i not in (x.get('public_ok') or []) and not x.get('live'):
                    # changed to Public after the set was saved: nobody confirmed a PUBLIC upcoming entry for it
                    raise YTRefused('ปลายทางถูกเปลี่ยนเป็น Public หลังบันทึกชุด ระบบไม่ทำรายการล่วงหน้าเป็น PUBLIC เอง '
                                    'เปิดแก้ชุดแล้วบันทึกอีกครั้ง (หน้าเว็บจะถามยืนยันก่อน)')
                if e.get('refused'):
                    if e.get('sig') == sig:     # made with another privacy and deleted: not made again until the set changes
                        raise YTRefused(e['refused'])
                    e = {}
                if check and e.get('id') and not x.get('live'):
                    # asked when the set is saved: one deleted in Studio, or aired and ended outside the set, is made again
                    items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status', 'id': e['id']}).get('items') or []
                    if not items or items[0]['status']['lifeCycleStatus'] not in ('created', 'ready'):
                        if items:
                            with RESTREAM_LOCK:
                                show_drop_events({**x, 'events': {i: e}}, [i])
                        e = {}
                if not e.get('id') and e.get('pending'):
                    found = yt_find(e['pending'])           # an insert that got no answer last time: made after all?
                    if found:
                        e.update(id=found['id'], pending=None, sig=None)
                    elif now - e['pending']['at'] < YT_PENDING_GIVEUP:
                        raise YTError('สร้างไลฟ์ล่วงหน้าครั้งก่อนไม่ได้คำตอบ ยังตามหาอยู่ (จะไม่สร้างซ้ำ)')
                    else:
                        e['pending'] = None
                if e.get('id') and x.get('live'):
                    pass        # adopted by a push: its title and time are on the platform already
                elif e.get('id') and e.get('sig') != sig:
                    try:
                        yt_call('PUT', 'liveBroadcasts', {'part': 'id,snippet,status'}, {
                            'id': e['id'], 'snippet': {'title': title, 'description': m['caption'], 'scheduledStartTime': start},
                            'status': {'privacyStatus': privacy}})
                        e['sig'] = sig
                    except YTError as err:
                        if err.code != 404:
                            raise
                        e = {}              # deleted in Studio: made again below
                if not e.get('id') and x['start_at'] - now >= 60 and not x.get('live'):
                    pending = {'title': title, 'start': start, 'at': now}
                    events[i] = {'pending': pending, 'channel': d.get('channel')}
                    set_show(sid, events=events)       # written before the insert: an answer that never comes is looked for
                    try:
                        made = yt_call('POST', 'liveBroadcasts', {'part': 'id,snippet,status,contentDetails'}, {
                            'snippet': {'title': title, 'scheduledStartTime': start, **({'description': m['caption']} if m['caption'] else {})},
                            'status': {'privacyStatus': privacy, 'selfDeclaredMadeForKids': False},
                            'contentDetails': yt_contents(True)})
                    except YTError as err:
                        if not yt_unsure(err):
                            events.pop(i, None)
                            raise
                        made = yt_find(pending)
                        if not made:
                            raise YTError(f'สร้างไลฟ์ล่วงหน้าแล้วไม่ได้คำตอบที่ชัดเจน ({err}) ระบบตามหาอยู่ จะไม่สร้างซ้ำ')
                    e = {'id': made['id'], 'sig': sig, 'channel': d.get('channel')}
                    got = (made.get('status') or {}).get('privacyStatus')
                    if got and got != privacy:
                        events[i] = e
                        with RESTREAM_LOCK:
                            show_drop_events({**x, 'events': events}, [i])
                        # a marker with no id (the page shows no link): not made again until the set or destination changes
                        e = {'sig': sig, 'refused': f'YouTube สร้างไลฟ์ล่วงหน้าเป็น {got} ทั้งที่ขอ {privacy} จึงลบทิ้ง '
                                                   '(ไม่สร้างใหม่จนกว่าจะแก้ชุดหรือปลายทาง)'}
                        raise YTRefused(e['refused'])
                    rs_event(stage, f'ชุด {x.get("name")}', f'สร้างไลฟ์ล่วงหน้าบน YouTube ({privacy}) ให้ "{d.get("name")}" '
                                                           f'เวลา {show_clock(x["start_at"])} https://youtu.be/{made["id"]}')
                thumb = show_thumb_sig(sid, i)
                if e.get('id') and thumb and e.get('thumb') != thumb:
                    yt_thumb(e['id'], show_thumb_path(sid, i))
                    e['thumb'] = thumb
                if e:
                    events[i] = e
            except YTError as err:
                errors.append(f'"{d.get("name")}": {err}')
                if e:
                    events[i] = e
        with RESTREAM_LOCK:
            cur = next((y for y in load_shows() if y['id'] == sid), None)
            if cur:
                # (events of members the set holds right now only: a save meanwhile may have taken one out - its sync
                # returned at once, as this one was running - so what this pass holds for it goes to the repair)
                keep = cur.get('dests') or []
                show_drop_events({**cur, 'events': events}, [i for i in events if i not in keep])
                set_show(sid, events={i: v for i, v in events.items() if i in keep},
                         sync_error=('ไลฟ์ล่วงหน้าบน YouTube: ' + ' · '.join(errors))[:600] if errors else None, synced=now)
        if errors:
            set_warning(f'showsync:{sid}', f'ชุดไลฟ์ "{x.get("name")}" เวที {stage}: ไลฟ์ล่วงหน้าบน YouTube ยังไม่ครบ: '
                                           + ' · '.join(errors) + f' · ระบบลองใหม่ทุก {SHOW_SYNC_EVERY // 60} นาที')
        else:
            set_warning(f'showsync:{sid}', None)
    except (OSError, ValueError, KeyError, TypeError) as err:
        log.exception('show %s: sync', sid[:8])
        set_warning(f'showsync:{sid}', f'ชุดไลฟ์ "{x.get("name")}": ซิงก์ไลฟ์ล่วงหน้าไม่ได้ ({type(err).__name__})')
    finally:
        with RESTREAM_LOCK:
            SHOW_SYNCING.discard(sid)


def show_thumb_now(stage, name, bid, path):
    """A thumbnail onto a broadcast that exists (one made at backstage): said either way, never fatal to the push.
    -> why YouTube did not take it, or None"""
    try:
        yt_thumb(bid, path)
        rs_event(stage, name, f'ตั้งภาพปกบน YouTube แล้ว https://youtu.be/{bid}')
    except YTError as e:
        rs_event(stage, name, str(e))
        set_warning(f'showthumb:{bid}', f'"{name}": {e}')
        return str(e)
    else:
        set_warning(f'showthumb:{bid}', None)


def show_thumb(stage, sid, body):
    """A YouTube member's thumbnail, as uploaded from the page (JPEG or PNG, at most 2 MB): kept for the set and sent
    to YouTube with what is made ahead. data '' removes it."""
    did = body.get('did')
    if not (isinstance(did, str) and CLIP_ID_RE.match(did)):
        raise BadRequest('รหัสปลายทางไม่ถูกต้อง')
    with RESTREAM_LOCK:
        x = next((y for y in load_shows() if y['id'] == sid and y.get('stage') == stage), None)
        if not x or did not in (x.get('dests') or []):
            raise BadRequest('ไม่พบชุดไลฟ์หรือปลายทางนี้')
        if (show_member(stage, did) or {}).get('kind') != 'ytapi':
            raise BadRequest('ภาพปกตั้งผ่านระบบได้เฉพาะปลายทาง YouTube API (Facebook ไม่มี API ให้ตั้งภาพปกของไลฟ์)')
    data = body.get('data') or ''
    path = show_thumb_path(sid, did)
    if not data:
        sent = bool(((x.get('events') or {}).get(did) or {}).get('thumb'))
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        # (YouTube has no call that takes a custom thumbnail off: the one sent stays until another replaces it)
        return {'ok': True, 'note': 'ภาพปกที่ส่งขึ้น YouTube ไปแล้วยังอยู่ (YouTube ไม่มีคำสั่งลบภาพปก) ตั้งภาพใหม่แทนได้' if sent else None}
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        raise BadRequest('ไฟล์ภาพเสีย อ่านไม่ได้')
    if not (raw[:3] == b'\xff\xd8\xff' or raw[:8] == b'\x89PNG\r\n\x1a\n'):
        raise BadRequest('ภาพปกต้องเป็นไฟล์ JPEG หรือ PNG')
    if len(raw) > SHOW_THUMB_MAX:
        raise BadRequest(f'ภาพปกใหญ่เกิน 2 MB ({len(raw) // 1024} KB) ย่อหรือบีบอัดก่อน (YouTube แนะนำ 1280x720)')
    SHOW_THUMBS.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(raw)
    tmp.replace(path)
    d = show_member(stage, did) or {}
    bid, why = (d.get('yt_broadcast') or {}).get('id'), None
    if x.get('live') and bid and not ((x.get('events') or {}).get(did) or {}).get('id'):
        why = show_thumb_now(stage, d.get('name'), bid, path)     # in backstage / on air with a broadcast made at backstage
    else:
        show_sync(sid)      # made ahead: it goes up now (or when it is made)
    return {'ok': True, 'note': f'"{d.get("name")}": เก็บภาพปกไว้แล้ว แต่ยังไม่ขึ้น YouTube: {why}' if why else None}


def show_end(stage, x, reason, by, now):
    """Stop whatever of a set still sends, then mark it over. Called with RESTREAM_LOCK held, so the watch never reads
    the set's own stop as "one of them ended". Stop first: stop_restream stops even when its disk write fails, and a
    set that cannot be written (disk full) must not hold its members on air - a later turn writes it."""
    left = [i for i in x.get('dests') or [] if (stage, i) in RESTREAM_RUN and not RESTREAM_RUN[(stage, i)]['stop'].is_set()]
    if left:
        stop_restream(stage, left, reason[:300], by)
    # on air at least once: what was made ahead has been used (each push ends its own broadcast); never on air: it
    # stays for the next try of this round (the pushes hand it back: yt_end, keep)
    yt = {d['id'] for d in load_dests(stage) if d.get('kind') == 'ytapi'}     # (only a YouTube member uses an entry made ahead)
    set_show(x['id'], live=False, at=now, text=reason[:600], phase=None,
             **({'consumed': True} if yt & set(x.get('went') or {}) else {}))
    with LOCK:
        SHOW_READY.pop(x['id'], None)
        for e in (x.get('events') or {}).values():      # (a made-ahead entry keeps its id into the next round)
            YT_HOLD_SEEN.pop(e.get('id'), None)
    show_hold_clear(x['id'], x.get('dests') or [])
    if not x.get('golive_failed'):                    # (waiting for YouTube's live: over with the round - unless the
        show_warning_clear_if(x['id'], YT_WAITING)    # same line says another member's failure / no result)
    rs_event(stage, f'ชุด {x.get("name")}', reason)


def show_stop(stage, sid):
    with RESTREAM_LOCK:
        x = next((y for y in load_shows() if y['id'] == sid and y.get('stage') == stage), None)
        if not x:
            raise BadRequest('ไม่พบชุดไลฟ์นี้ อาจถูกลบไปแล้ว')
        if not x.get('live'):
            raise ClipError('ชุดนี้ไม่ได้ส่งอยู่')
        show_end(stage, x, f'กดหยุดทั้งชุด "{x.get("name")}"', 'user', time.time())
    return {'ok': True}


def show_why(stage, did, d, since):
    """Why a member of a set is no longer sending, in a few words. Its last end counts only if it came after the
    set started: an older one is another run's."""
    run = RESTREAM_RUN.get((stage, did))
    if run:
        return 'ถูกสั่งหยุด' + (f' ({run["reason"]})' if run.get('reason') else '')
    if not d:
        return 'ถูกลบออกไปแล้ว'
    last = d.get('last') or {}
    if last and (last.get('at') or 0) >= (since or 0):
        return ('ล้มเหลว' if last.get('status') == 'failed' else 'หยุดแล้ว') + (f': {last.get("text")}' if last.get('text') else '')
    return 'ไม่ได้ส่งอยู่ (อาจไม่ได้กลับมาส่งหลังแอปเริ่มใหม่)'


def show_tick(now=None):
    """The sets' watch and clock: a member that ended stops the rest; the end time stops all; a start time starts
    the set (or keeps trying while the stage cannot take it, until its end time or SHOW_WAIT)."""
    now = now or time.time()
    try:
        items = load_shows()
    except (OSError, ValueError) as e:
        set_warning('shows', f'อ่านไฟล์ชุดไลฟ์ไม่ได้ ({type(e).__name__}) เวลาเริ่ม-จบและการหยุดพร้อมกันจะไม่ทำงาน แจ้งผู้ดูแล')
        return
    set_warning('shows', None)
    for x in items:
        stage, sid, name = x.get('stage'), x['id'], x.get('name')
        try:
            with RESTREAM_LOCK:
                x = next((y for y in load_shows() if y['id'] == sid), None)    # as it is now: an earlier set's start takes seconds
            if not x:
                continue
            name = x.get('name')
            if (x.get('ahead') or x.get('events')) and not x.get('live') and now - (x.get('synced') or 0) >= SHOW_SYNC_EVERY:
                show_sync(sid)      # what was made ahead: kept in step, tried again after a failure, dropped once used or past
                with RESTREAM_LOCK:
                    x = next((y for y in load_shows() if y['id'] == sid), None)
                if not x:
                    continue
            if x.get('live'):
                if x.get('start_at') and not x.get('fired') and now >= x['start_at'] - SHOW_LEAD:
                    # its time came while it was in backstage or on air (opened by hand before it): this run IS that round
                    set_show(sid, fired=True, waited=None)
                    if x.get('waited'):     # (only the "cannot start yet" bar is this step's: a Go Live's own alert stays)
                        set_warning(f'show:{sid}', None)
                if x.get('phase') == 'backstage' or set(x.get('dests') or []) - set(x.get('went') or {}) or x.get('golive_unconf'):
                    # (on air with a member still to go: the page's "Go Live the rest" waits on it). Off the loop: the
                    # platforms may take seconds to answer, and stop-together and end times must not wait on them
                    with RESTREAM_LOCK:
                        busy = sid in SHOW_ASKING
                        if not busy:
                            SHOW_ASKING.add(sid)
                    if not busy:
                        threading.Thread(target=show_ask, args=(x, now), daemon=True, name=f'show-ask-{sid[:8]}').start()
                with RESTREAM_LOCK:
                    x = next((y for y in load_shows() if y['id'] == sid), None)    # decided and stopped under one lock
                    if not x or not x.get('live'):
                        continue
                    dests = {d['id']: d for d in load_dests(stage)}
                    ended = [i for i in x.get('dests') or []
                             if (stage, i) not in RESTREAM_RUN or RESTREAM_RUN[(stage, i)]['stop'].is_set()]
                    if ended:
                        d = dests.get(ended[0])
                        who = (d or {}).get('name') or ended[0][:8]
                        show_end(stage, x, f'หยุดพร้อมกันทั้งชุด "{name}" เพราะ "{who}" {show_why(stage, ended[0], d, x.get("started_at"))}'[:600], 'show', now)
                    elif x.get('end_at') and now >= x['end_at']:
                        show_end(stage, x, f'ถึงเวลาจบที่ตั้งไว้ {show_clock(x["end_at"])} หยุดทั้งชุด "{name}" แล้ว', 'show', now)
                continue
            start, end = x.get('start_at'), x.get('end_at')
            if not start or x.get('fired') or now < start - SHOW_LEAD or sid in SHOW_STARTING:
                continue
            limit = end or start + SHOW_WAIT
            if now >= limit:
                why = x.get('waited') or 'ยังไม่ได้ลองเริ่ม (แอปไม่ได้ทำงานช่วงนั้น)'
                msg = (f'ชุดไลฟ์ "{name}" เวที {stage} ไม่ได้เริ่มตามเวลา {show_clock(start)}: {why} · '
                       f'เลย{"เวลาจบที่ตั้งไว้" if end else f"ช่วงรอ {SHOW_WAIT // 60} นาที"}แล้วจึงไม่เริ่ม')
                set_show(sid, fired=True, at=now, text=msg[:600])
                rs_event(stage, f'ชุด {name}', msg)
                show_alarm(sid, msg)
                continue
            if now - (x.get('tried') or 0) < SHOW_RETRY:
                continue
            set_show(sid, tried=now)
            try:
                show_start(stage, sid, None, 'schedule')
            except ClipError as e:
                # the stage has no signal yet, the uplink is full, an output is busy: tried again until the limit
                text = f'ถึงเวลาเข้า Backstage แล้วแต่ยังเข้าไม่ได้: {e} · ลองใหม่เองทุก {SHOW_RETRY} วินาที จนถึง {show_clock(limit)}'
                why = str(e)[:300]
                if x.get('waited') != why:
                    set_show(sid, waited=why, at=now, text=text[:600])
                    set_warning(f'show:{sid}', f'ชุดไลฟ์ "{name}" เวที {stage}: {text}')
                    if not x.get('waited'):     # the log says it once a round; the row and the bar keep the latest reason
                        rs_event(stage, f'ชุด {name}', text)
            except BadRequest as e:
                msg = f'ชุดไลฟ์ "{name}" เวที {stage} เริ่มตามเวลาไม่ได้: {e}'
                set_show(sid, fired=True, at=now, text=msg[:600])
                rs_event(stage, f'ชุด {name}', msg)
                show_alarm(sid, msg)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.exception('shows: %s', sid[:8])
            set_warning(f'show:{sid}', f'ชุดไลฟ์ "{name}" เวที {stage}: ตัวจัดการล้มเหลว ({type(e).__name__}) แจ้งผู้ดูแล')


def show_ask(x, now):
    try:
        show_tick_backstage(x, now)
    except Exception:  # noqa: BLE001 - said in the log; the next turn asks again
        log.exception('show %s: readiness / auto go live', x['id'][:8])
    finally:
        with RESTREAM_LOCK:
            SHOW_ASKING.discard(x['id'])


def show_tick_backstage(x, now):
    """A set in backstage: ask the platforms, every SHOW_READY_EVERY, whether each member's picture is in (for the
    page), and - when it goes live by itself - Go Live once every member is ready and its start time has come."""
    sid, stage, name = x['id'], x['stage'], x.get('name')
    with LOCK:
        seen = SHOW_READY.get(sid) or {}
    real = time.time()      # (a cache of what the platforms said: real time, whatever clock the schedule runs on)
    every = SHOW_READY_EVERY if seen and all(v.get('ok') for v in seen.values()) else SHOW_READY_FAST
    if real - min([v.get('at') or 0 for v in seen.values()] or [0]) >= every or set(seen) != set(x.get('dests') or []):
        ready, confirmed = {}, []
        for i in x.get('dests') or []:
            with RESTREAM_LOCK:
                run, d = RESTREAM_RUN.get((stage, i)), show_member(stage, i)
                status = run['status'] if run else None
            try:
                if not d or not run:
                    ok, why = False, 'ไม่ได้ส่งอยู่'
                elif status != 'streaming':
                    ok, why = False, SHOW_RUN_TH.get(status, status or '')
                elif i in (x.get('went') or {}) and i in (x.get('golive_unconf') or []):
                    cycle = yt_cycle(stage, i)
                    ok, why = True, 'ออกอากาศแล้ว' if cycle == 'live' else f'{YT_WAITING} (สถานะ {cycle or "ถามไม่ได้"})'
                    if cycle == 'live':
                        confirmed.append(i)
                elif i in (x.get('went') or {}):
                    ok, why = True, 'ซ้อม (Facebook ไม่เผยแพร่)' if i in (x.get('rehearsed') or []) else 'ออกอากาศแล้ว'
                elif canvas_not_live(stage, i):
                    ok, why = False, canvas_not_live(stage, i)
                elif d.get('kind') == 'ytapi':
                    ok, why = yt_ready(d)
                    if sid not in SHOW_GOING and not show_on_air(x):     # (a Go Live under way changes it itself)
                        why = yt_hold_watch(stage, sid, d, real) or why
                elif d.get('kind') == 'fbapi':
                    ok, why = fb_ready(d)
                else:
                    ok, why = True, 'ส่งถึงปลายทางแล้ว (ช่องแบบใส่ key)'
            except YTError as e:
                ok, why = False, f'ถามแพลตฟอร์มไม่ได้ ({e})'
            ready[i] = {'ok': ok, 'why': why, 'at': real}
        with LOCK:
            SHOW_READY[sid] = ready
        if confirmed:
            with RESTREAM_LOCK:
                cur = next((y for y in load_shows() if y['id'] == sid), None) or {}
                still = [i for i in cur.get('golive_unconf') or [] if i not in confirmed]
                if cur.get('live'):
                    set_show(sid, golive_unconf=still, **({'text': show_line_confirmed(cur)[:600]} if not still else {}))
            for i in confirmed:
                rs_event(stage, (show_member(stage, i) or {}).get('name'), 'YouTube ยืนยันแล้ว: ออกอากาศ (live)')
            if not still and not cur.get('golive_failed'):      # (the same line also says a failure that still holds)
                show_warning_clear_if(sid, YT_WAITING)
    # (in backstage, or on air with a member that failed on the way: a set that goes live by itself tries that one again)
    if x.get('golive') != 'auto' or (x.get('start_at') and now < x['start_at']) or now - (x.get('golive_tried') or 0) < SHOW_RETRY:
        return
    set_show(sid, golive_tried=now)
    try:
        show_golive(stage, sid, 'schedule')
    except ClipError as e:
        # not ready yet (a member still connecting, YouTube not seeing the picture yet): tried again, said once a round
        why = str(e)[:300]
        if x.get('golive_waited') != why:
            text = f'ถึงเวลา Go Live แล้วแต่ยังไม่พร้อม: {e} · ลองใหม่เองทุก {SHOW_RETRY} วินาที'
            set_show(sid, golive_waited=why, at=now, text=text[:600])
            set_warning(f'show:{sid}', f'ชุดไลฟ์ "{name}" เวที {stage}: {text}')
            if not x.get('golive_waited'):
                rs_event(stage, f'ชุด {name}', text)


def show_loop():
    while True:
        try:
            show_tick()
        except Exception as e:  # noqa: BLE001 - keep looping, but say so on the page
            log.exception('show loop failed')
            set_warning('shows', f'ตัวจัดการชุดไลฟ์ล้มเหลว (เวลาเริ่ม-จบและการหยุดพร้อมกันอาจไม่ทำงาน): {type(e).__name__}: {e}')
        time.sleep(SHOW_TICK)


# ---------- youtube api: a destination that makes its own YouTube live, on a connected channel ----------
# For a channel connected once with OAuth (cloud: /root/live-clip-youtube/yt-oauth.py, files copied to
# DATA/youtube-api). A destination of kind "ytapi" has no server or key: when it starts, the server
# makes a new broadcast on the channel, Private unless told otherwise, binds it to a stream of its own,
# pushes there, and ends the broadcast when the push ends. Nothing else on the channel is touched:
# every broadcast and stream acted on is one this server made and wrote down first (the channel this
# was built for has 4.5 million subscribers and its own encoders live on the same account), and only
# while the token is still for the channel the destination was made on.

YTAPI = DATA / 'youtube-api'       # client.json {id, secret}, token.json {refresh_token}, orphans.json
YT_PUBLIC = os.environ.get('YOUTUBE_API_PUBLIC') == '1'   # without it a broadcast can only be private or unlisted
YT_OAUTH = 'https://oauth2.googleapis.com/token'          # test_youtube_api.py points both at a fake
YT_BASE = 'https://www.googleapis.com/youtube/v3'
YT_UPLOAD = 'https://www.googleapis.com/upload/youtube/v3'   # thumbnails.set takes the image here
YT_TIMEOUT = 20
YT_PENDING_WAIT = 120              # a lost insert is looked for by the repair only after this (s), and
YT_PENDING_GIVEUP = 1800           # given up as "never made" when still not there after this (s)
YT_LOCK = threading.Lock()         # the cached access token
YT_ACCESS = {}                     # {'token', 'until', 'mtime'}: good only for the token.json it was made from
YT_CHANNEL = {}                    # {'id', 'title', 'checked', 'error', 'refused', 'mtime'}: the channel of that token.json
YT_LIVE = ('created', 'ready', 'testStarting', 'testing', 'liveStarting', 'live')   # not over yet
YT_AIRED = ('testStarting', 'testing', 'liveStarting', 'live')
YT_REPAIR = threading.Lock()       # one repair pass at a time (the janitor starts one a minute)
YT_ENDING = set()                  # (stage, id) a repair is settling right now (RESTREAM_LOCK): no start meanwhile
YT_STARTS = [0]                    # the last start time handed to an insert (s, YT_LOCK): each one gets its own second
YT_INFLIGHT = set()                # start times of inserts a push is still resolving (RESTREAM_LOCK): the repair keeps off
YT_HOLD_SEEN = {}                  # broadcast id -> (when its hold was last checked in backstage, what was said) (LOCK)
YT_LIVE_WAIT = 20                  # Go Live waits this long for YouTube to say "live" (liveStarting takes ~10 s) before
YT_LIVE_POLL = 2                   # it says "on air", asking this often


class YTError(Exception):
    code = None                    # the HTTP status, when Google answered with one


class YTEnded(YTError):
    """The broadcast this push was carrying is over on YouTube's side (someone pressed End there):
    the push stops. A new broadcast in its place would put the stage back on air against that choice."""


class YTNoAnswer(YTError):
    """The request left and no usable answer came back (read timeout, cut connection): a POST may have
    happened. Errors before the request left (no DNS, refused, TLS, connect timeout) are plain YTError."""


def yt_unsure(e):
    """May the request have been carried out? No answer, or a 5xx (a gateway that gave up on a backend
    that then finished). A 4xx, or a request that never left, is a definite no."""
    return isinstance(e, YTNoAnswer) or (e.code or 0) >= 500


class YTRefused(YTError):
    """Trying again cannot help (the permission was taken back, the privacy is not allowed, another
    channel, YouTube made something other than asked): the push fails now."""


def yt_files():
    try:
        c = json.loads((YTAPI / 'client.json').read_text())
        t = json.loads((YTAPI / 'token.json').read_text())
    except FileNotFoundError:
        return None
    return c, t     # a corrupt file raises: loud, never "not connected"


def yt_privacies():
    return ('private', 'unlisted', 'public') if YT_PUBLIC else ('private', 'unlisted')


def yt_stamp():
    """The token file's modification time: what an access token and a known channel are good for.
    A file written again (the channel connected again, maybe another one) makes both stale."""
    try:
        return (YTAPI / 'token.json').stat().st_mtime
    except OSError:
        return None


def yt_token():
    """An access token, refreshed a minute before it runs out. The refresh token never leaves here."""
    mtime = yt_stamp()
    with YT_LOCK:
        if YT_ACCESS.get('token') and YT_ACCESS.get('mtime') == mtime and time.time() < YT_ACCESS['until']:
            return YT_ACCESS['token']
    try:
        files = yt_files()
        if files:
            c, t = files
            body = urllib.parse.urlencode({'client_id': c['id'], 'client_secret': c['secret'],
                                           'refresh_token': t['refresh_token'], 'grant_type': 'refresh_token'}).encode()
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise YTRefused(f'อ่านไฟล์ใน youtube-api ไม่ได้ ({type(e).__name__}) ต้องเชื่อมช่องใหม่หรือก็อปไฟล์ใหม่')
    if not files:
        raise YTRefused('ยังไม่ได้เชื่อมช่อง YouTube กับเซิร์ฟเวอร์ (ไม่มีไฟล์ใน youtube-api)')
    req = urllib.request.Request(YT_OAUTH, data=body, headers={'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(req, timeout=YT_TIMEOUT) as r:
            got = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e)
        except (OSError, ValueError, http.client.HTTPException):
            err = {}
        if err.get('error') == 'invalid_grant':
            raise YTRefused('สิทธิ์เข้าช่อง YouTube ถูกยกเลิกหรือหมดอายุ ต้องเชื่อมช่องใหม่ (yt-oauth.py start / wait บน VM)')
        raise YTError(f'ขอ token จาก Google ไม่ได้ (HTTP {e.code} {err.get("error") or ""})')
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise YTError(f'ติดต่อ Google ไม่ได้ ({type(e).__name__})')
    with YT_LOCK:
        YT_ACCESS.update(token=got['access_token'], until=time.time() + int(got.get('expires_in', 3600)) - 60, mtime=mtime)
        return YT_ACCESS['token']


def yt_call(method, path, params=None, body=None):
    """One YouTube Data API call -> its JSON. Every failure raises YTError with Google's own reason."""
    url = f'{YT_BASE}/{path}' + ('?' + urllib.parse.urlencode(params) if params else '')
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        'Authorization': 'Bearer ' + yt_token(), 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=YT_TIMEOUT) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get('error') or {}
        except (OSError, ValueError, http.client.HTTPException):
            err = {}
        if e.code == 401:
            with YT_LOCK:
                YT_ACCESS.clear()     # the next call asks for a fresh token
        why = ', '.join(x.get('reason', '') for x in err.get('errors') or []) or err.get('status') or ''
        out = YTError(f'YouTube ตอบ {e.code} ({why}): {str(err.get("message") or "")[:160]}')
        out.code = e.code
        raise out
    except urllib.error.URLError as e:
        # urllib wraps only what fails while connecting and sending: the request was not taken
        raise YTError(f'ติดต่อ YouTube ไม่ได้ ({type(e.reason).__name__})')
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise YTNoAnswer(f'ไม่ได้คำตอบจาก YouTube ({type(e).__name__})')


def yt_check():
    """Which channel the token is for: at start, and whenever it is unknown, was failing, or the token
    file has changed since. Stamped with the file it was asked under (read before the call)."""
    mtime = yt_stamp()
    try:
        items = yt_call('GET', 'channels', {'part': 'snippet', 'mine': 'true'}).get('items') or []
        if not items:
            raise YTRefused('token นี้ไม่ได้ผูกกับช่อง YouTube ใดเลย')
        YT_CHANNEL.update(id=items[0]['id'], title=items[0]['snippet']['title'], checked=time.time(), error=None,
                          refused=False, mtime=mtime)
        set_warning('ytapi', None)
    except (YTError, OSError, ValueError, KeyError, TypeError) as e:
        why = str(e) if isinstance(e, YTError) else f'อ่านคำตอบหรือไฟล์ของ youtube-api ไม่ได้ ({type(e).__name__})'
        YT_CHANNEL.update(id=None, checked=time.time(), error=why, refused=isinstance(e, YTRefused), mtime=mtime)
        if yt_files_safe():
            set_warning('ytapi', f'YouTube API: {why}')


def yt_channel():
    """The id of the channel the token is for now: asked again whenever unknown, failing, or known
    only for an earlier token file."""
    if not YT_CHANNEL.get('id') or YT_CHANNEL.get('error') or YT_CHANNEL.get('mtime') != yt_stamp():
        yt_check()
    if not YT_CHANNEL.get('id'):
        raise (YTRefused if YT_CHANNEL.get('refused') else YTError)(f'ยังไม่รู้ว่า token เป็นของช่องไหน: {YT_CHANNEL.get("error")}')
    return YT_CHANNEL['id']


def yt_guard(d):
    """Every call for a destination goes to the channel it was made on, or not at all: another
    channel's token sees none of its broadcasts, and would read "not found" as "over"."""
    if yt_channel() != d.get('channel'):
        raise YTRefused(f'"{d.get("name")}" ผูกกับช่อง {d.get("channel_title") or d.get("channel")} แต่ตอนนี้ token เป็นของช่อง '
                        f'{YT_CHANNEL.get("title")} ต้องเชื่อมช่องเดิมกลับมา (จะส่งเข้าช่องใหม่ ให้เพิ่มปลายทางใหม่)')


def yt_files_safe():
    try:
        return bool(yt_files())
    except (OSError, ValueError):
        return True     # the file is there but unreadable: that is a problem to show


def yt_startup():
    if yt_files_safe():
        yt_check()


def yt_state():
    try:
        connected = bool(yt_files())
        error = YT_CHANNEL.get('error')
    except (OSError, ValueError) as e:
        connected, error = False, f'อ่านไฟล์ youtube-api ไม่ได้: {type(e).__name__}'
    return {'connected': connected, 'channel': YT_CHANNEL.get('title'), 'channel_id': YT_CHANNEL.get('id'),
            'error': error, 'privacies': list(yt_privacies())}


def yt_title(stage, d, at=None):
    """The broadcast's title: the destination's own, or the relayed live's, or the stage and the time (at: a live set's
    entry made ahead is titled with its start, never the clock - a clock title would change at every sync)."""
    title = d.get('title') or ''
    if not title and stage == RELAY_STAGE:
        with RESTREAM_LOCK:
            run = next(iter(RELAY_RUN.values()), None)
        title = ((run or {}).get('video') or {}).get('title') or ''
    title = title or f'live-clip {stage} {fmt_time(at or time.time())[:5]}'
    return re.sub(r'[<>\x00-\x1f]', '', title).strip()[:100] or 'live-clip'


# What is left of a deleted destination (a broadcast to end, a lost insert to look for, a stream to delete)
# moves here, so deleting never forgets something on the channel. The repair settles and drops each entry.

def yt_orphans_file():
    return YTAPI / 'orphans.json'


def yt_load_orphans():
    try:
        return json.loads(yt_orphans_file().read_text())
    except FileNotFoundError:
        return []


def yt_save_orphans(items):
    YTAPI.mkdir(parents=True, exist_ok=True)
    p = yt_orphans_file()
    tmp = p.with_suffix('.tmp')
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.write(json.dumps(items, ensure_ascii=False))
    tmp.replace(p)


def yt_update(stage, d, fn):
    """Change a destination's record - or, for a deleted one, its orphan entry - under the lock, from
    what is on disk now. fn(record) edits it in place. -> the record, or None if it is gone."""
    with RESTREAM_LOCK:
        orphan = d.get('orphan')
        items = yt_load_orphans() if orphan else load_dests(stage)
        rec = next((x for x in items if x['id'] == d['id']), None)
        if rec:
            fn(rec)
            yt_save_orphans(items) if orphan else save_dests(stage, items)
        return rec


def yt_stream(stage, d):
    """The stream this destination pushes to: one of its own, made once and reused (its key does not
    change). -> {'id', 'server', 'key'}."""
    sid = d.get('yt_stream')
    if sid:
        items = yt_call('GET', 'liveStreams', {'part': 'id,cdn', 'id': sid}).get('items') or []
        if items:   # (none: deleted in Studio - yt_guard already made sure this is still its channel)
            info = items[0]['cdn']['ingestionInfo']
            return {'id': sid, 'server': info.get('rtmpsIngestionAddress') or info['ingestionAddress'], 'key': info['streamName']}
    label = f'live-clip {stage} → {d.get("name")}'[:128]
    try:
        made = yt_call('POST', 'liveStreams', {'part': 'id,snippet,cdn,contentDetails'}, {
            'snippet': {'title': label},
            'cdn': {'ingestionType': 'rtmp', 'resolution': 'variable', 'frameRate': 'variable'},
            'contentDetails': {'isReusable': True}})
    except YTError as e:
        if yt_unsure(e):
            # an extra stream key is all it can be (nothing airs without a broadcast): said, not hunted
            log.warning('ytapi %s/%s: liveStreams insert got no clear answer (%s): a spare stream key may be left', stage, d['id'][:8], e)
            rs_event(stage, d.get('name'), f'สร้าง stream key "{label}" ในช่อง YouTube แล้วไม่ได้คำตอบที่ชัดเจน อาจมีอันซ้ำค้างอยู่ ลบเองได้ใน YouTube Studio')
        raise
    log.info('ytapi %s/%s: made stream %s', stage, d['id'][:8], made['id'])
    set_dest(stage, d['id'], yt_stream=made['id'])
    info = made['cdn']['ingestionInfo']
    return {'id': made['id'], 'server': info.get('rtmpsIngestionAddress') or info['ingestionAddress'], 'key': info['streamName']}


def yt_start_time():
    """The scheduled start of a new broadcast: now, but never a second already given to another insert
    from this server, so a title and a start time name one insert only."""
    with YT_LOCK:
        t = YT_STARTS[0] = max(int(time.time()), YT_STARTS[0] + 1)
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def yt_records():
    """Everything that may hold something of ours on the channel: every stage's API destinations, and
    what deleted ones left (orphans.json)."""
    recs = list(yt_load_orphans())
    for f in sorted(RESTREAM.glob('*.json')) if RESTREAM.exists() else []:
        if NAME_RE.match(f.stem):
            with RESTREAM_LOCK:
                recs += [d for d in load_dests(f.stem) if d.get('kind') == 'ytapi']
    return recs


def yt_recorded_sets():
    """Broadcast ids live sets hold (made ahead): a set's members share its title and start, so a sibling's entry
    would match a lost insert."""
    try:
        with RESTREAM_LOCK:
            return {e.get('id') for x in load_shows() for e in (x.get('events') or {}).values()} - {None}
    except (OSError, ValueError):
        return set()


def yt_recorded():
    """Every broadcast id written down on a destination, an orphan entry or a live set: never one a lost insert is."""
    return ({(r.get('yt_broadcast') or {}).get('id') for r in yt_records()} | yt_recorded_sets()) - {None}


def yt_find(pending):
    """The upcoming broadcast an insert made, by the title and the start time it was asked with (a pair
    nothing else on the channel has), or None when every upcoming one was seen and it is not there."""
    want, taken = (pending['title'], pending['start']), yt_recorded()
    token = None
    for _ in range(10):
        got = yt_call('GET', 'liveBroadcasts', {'part': 'id,snippet,status', 'broadcastStatus': 'upcoming', 'maxResults': 50,
                                                **({'pageToken': token} if token else {})})
        for x in got.get('items') or []:
            sn = x.get('snippet') or {}
            if (sn.get('title'), yt_second(sn.get('scheduledStartTime'))) == want and x.get('id') not in taken:
                return x
        token = got.get('nextPageToken')
        if not token:
            return None
    raise YTError('ไลฟ์ที่ยังไม่เริ่มในช่องมีมากเกิน 500 รายการ หาไม่ครบ')


def yt_second(stamp):
    """'2026-12-03T16:19:11Z' (or with .000, or +00:00) -> the same string to the second, or None."""
    try:
        return datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return None


def yt_broadcast(stage, d, must_exist=False):
    """A broadcast for this push: the one already made for it while it is not over, else a new one -
    unless must_exist (a reconnect, or a resume after a restart): then an ended one ends the push.
    Written to the destination BEFORE anything is pushed, so an end that is missed can still be found."""
    privacy = d.get('privacy') or 'private'
    if privacy not in yt_privacies():
        raise YTRefused(f'ปลายทางนี้ตั้งเป็น {privacy} แต่เซิร์ฟเวอร์ยอมให้สร้างไลฟ์ได้แค่ ' + ' หรือ '.join(yt_privacies()))
    yt_guard(d)
    stream = yt_stream(stage, d)
    old = (d.get('yt_broadcast') or {}).get('id')
    if old:
        items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status,contentDetails', 'id': old}).get('items') or []
        st = items[0]['status'] if items else {}
        cycle, held = st.get('lifeCycleStatus'), bool(items) and (items[0].get('contentDetails') or {}).get('enableAutoStart') is False
        # a backstage (hold) takes on only a held broadcast that never aired - its own made-ahead one if it has one -
        # anything else would put the preview on air; an ordinary push never takes on a held one (it would never air)
        fits = (cycle in ('created', 'ready') and held and old == d.get('ahead_bid', old)) if d.get('hold') else (cycle in YT_AIRED or not held)
        if cycle in YT_LIVE and (must_exist or (st.get('privacyStatus') == privacy and fits)):
            if d.get('hold') and cycle in ('created', 'ready') and show_backstage(d.get('set')):
                # a reconnect in backstage: still held? (Auto-start turned on meanwhile would air it as the picture returns)
                yt_hold_ahead(stage, d, old, items[0].get('contentDetails') or {}, during=True)
            # (a reconnect keeps a privacy someone changed in Studio mid-show: that was their call)
            if (items[0].get('contentDetails') or {}).get('boundStreamId') != stream['id']:
                # a bind that failed before, or a stream remade since: never push into a broadcast not fed by it
                yt_call('POST', 'liveBroadcasts/bind', {'id': old, 'streamId': stream['id'], 'part': 'id,contentDetails'})
            set_warning(f'ytend:{old}', None)    # it is carrying the show now: "end it in Studio" would cut it
            return old, stream
    if must_exist:
        raise YTEnded(f'ไลฟ์บน YouTube https://youtu.be/{old} จบไปแล้วจากฝั่ง YouTube จึงหยุดส่ง (ไม่สร้างไลฟ์ใหม่แทนเอง)'
                      if old else 'ไม่มีไลฟ์บน YouTube ที่ช่องนี้ส่งอยู่ จึงไม่ส่งต่อ')
    if old:
        # a fresh start finds what is left of an earlier one (its end failed, or another privacy): ended first
        yt_end(stage, d)
        if (yt_update(stage, d, lambda r: None) or {}).get('yt_broadcast'):
            raise YTRefused(f'ไลฟ์ก่อนหน้า https://youtu.be/{old} ยังจบไม่สำเร็จ จึงยังไม่สร้างไลฟ์ใหม่')
    ahead = d.get('ahead_bid')
    if ahead:
        # a live set's broadcast made ahead (an upcoming entry, its link shared already): taken on, never made again
        items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status,contentDetails', 'id': ahead}).get('items') or []
        st = items[0]['status'] if items else {}
        if st.get('lifeCycleStatus') not in ('created', 'ready'):
            raise YTRefused(f'ไลฟ์ล่วงหน้าบน YouTube https://youtu.be/{ahead} '
                            + (f'อยู่ในสถานะ {st.get("lifeCycleStatus")}' if items else 'ไม่อยู่ในช่องแล้ว (ถูกลบใน Studio)')
                            + ' จึงไม่ส่ง · แก้ชุดแล้วบันทึกใหม่ ระบบจะสร้างรายการล่วงหน้าให้ใหม่')
        if st.get('privacyStatus') != privacy:
            raise YTRefused(f'ไลฟ์ล่วงหน้าบน YouTube https://youtu.be/{ahead} เป็น {st.get("privacyStatus")} แต่ปลายทางตั้งเป็น {privacy} '
                            'จึงไม่ส่ง · แก้ชุดแล้วบันทึกใหม่ให้ตรงกัน')
        yt_hold_ahead(stage, d, ahead, items[0].get('contentDetails') or {})
        # keep: never aired, its end hands it back to the set (the upcoming entry stays) instead of deleting it
        yt_update(stage, d, lambda r: r.update(yt_broadcast={'id': ahead, 'at': time.time(), 'keep': True}))
        yt_call('POST', 'liveBroadcasts/bind', {'id': ahead, 'streamId': stream['id'], 'part': 'id,contentDetails'})
        rs_event(stage, d.get('name'), f'ใช้ไลฟ์ล่วงหน้าบน YouTube ({privacy}) https://youtu.be/{ahead} ยังไม่ออกอากาศจนกว่าจะ Go Live')
        return ahead, stream
    title = yt_title(stage, d)
    pending = {'title': title, 'start': yt_start_time(), 'at': time.time()}
    unpend = lambda r: r.update(yt_pending=[p for p in r.get('yt_pending') or [] if p['start'] != pending['start']])  # noqa: E731
    body = {
        'snippet': {'title': title, 'scheduledStartTime': pending['start'], **({'description': d['caption']} if d.get('caption') else {})},
        'status': {'privacyStatus': privacy, 'selfDeclaredMadeForKids': False},
        # autoStart: live as soon as the picture arrives - except in a live set's backstage (hold), where it
        # goes live only on Go Live (yt_golive). No autoStop: a re-pull leaves the stream silent for seconds,
        # and YouTube would end the broadcast for good; the end is ours (yt_end).
        'contentDetails': yt_contents(bool(d.get('hold')))}
    with RESTREAM_LOCK:
        YT_INFLIGHT.add(pending['start'])    # until this insert is settled here, the repair does not touch its entry
    try:
        # written before the insert: an answer that never comes still leaves something to look for
        yt_update(stage, d, lambda r: r.update(yt_pending=(r.get('yt_pending') or []) + [pending]))
        try:
            made = yt_call('POST', 'liveBroadcasts', {'part': 'id,snippet,status,contentDetails'}, body)
        except YTError as e:
            if not yt_unsure(e):
                yt_update(stage, d, unpend)  # Google said no, or the request never left: nothing was made
                raise
            made = yt_find(pending)          # made after all: taken on. Not (yet) there: the repair looks again later
            if not made:
                raise YTError(f'สร้างไลฟ์บน YouTube แล้วไม่ได้คำตอบที่ชัดเจน ({e}) และยังไม่เห็นในช่อง จะลองใหม่ '
                              '(ระบบตามหาตัวที่อาจสร้างไปแล้วให้)')
        bid = made['id']
        log.info('ytapi %s/%s: made broadcast %s', stage, d['id'][:8], bid)
        # (if this write fails, the pending entry still names it for the repair)
        yt_update(stage, d, lambda r: (r.update(yt_broadcast={'id': bid, 'at': time.time()}), unpend(r)))
    finally:
        with RESTREAM_LOCK:
            YT_INFLIGHT.discard(pending['start'])
    got = (made.get('status') or {}).get('privacyStatus')
    if got != privacy:
        # never push into a broadcast that is not what was asked for: on this channel that is the news
        yt_end(stage, {**d, 'yt_broadcast': {'id': bid}})
        raise YTRefused(f'YouTube สร้างไลฟ์เป็น {got} ทั้งที่ขอ {privacy} จึงลบทิ้งและไม่ส่ง')
    yt_call('POST', 'liveBroadcasts/bind', {'id': bid, 'streamId': stream['id'], 'part': 'id,contentDetails'})
    rs_event(stage, d.get('name'), f'สร้างไลฟ์บน YouTube ({privacy}) https://youtu.be/{bid}')
    return bid, stream


def yt_end(stage, d, said=False):
    """End the broadcast this destination made: completed if it went on air, deleted if it never did
    (an empty "upcoming" entry is all it is). One that is over or gone already is left as it is, and that
    is SAID (unless the caller has said it: said) - "stopped" alone would read as "this server ended it". It
    does not say who ended it: that may be this server's own earlier end, whose answer was lost.
    Only ever the id this server wrote down, and only on the channel the destination was made on. -> text or None."""
    bid = (d.get('yt_broadcast') or {}).get('id')
    if not bid:
        return None
    try:
        yt_guard(d)
        items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status', 'id': bid}).get('items') or []
        cycle = items[0]['status']['lifeCycleStatus'] if items else None   # none: deleted in Studio
        if cycle in YT_AIRED:
            yt_call('POST', 'liveBroadcasts/transition', {'broadcastStatus': 'complete', 'id': bid, 'part': 'id,status'})
            text = f'จบไลฟ์บน YouTube แล้ว https://youtu.be/{bid}'
        elif cycle in ('created', 'ready') and (d.get('yt_broadcast') or {}).get('keep'):
            # a live set's broadcast made ahead, never aired: the upcoming entry (and its shared link) stays; the set
            # still holds it, and deletes it itself when it is no longer wanted
            text = f'ไลฟ์ล่วงหน้าบน YouTube ยังไม่ได้ออกอากาศ เก็บรายการ "กำลังจะมาถึง" ไว้ตามเดิม https://youtu.be/{bid}'
        elif cycle in ('created', 'ready'):
            yt_call('DELETE', 'liveBroadcasts', {'id': bid})
            text = 'ไลฟ์บน YouTube ที่สร้างไว้ยังไม่ได้ออกอากาศ ลบรายการทิ้งแล้ว'
        elif said or (cycle == 'complete' and (d.get('yt_broadcast') or {}).get('aired')):
            text = None     # already over, or gone - and the caller (or the push that ended it) has said so
        elif cycle:
            text = f'ไลฟ์บน YouTube จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ {cycle}) จึงไม่ได้จบหรือลบอะไรเพิ่ม https://youtu.be/{bid}'
        else:
            text = f'ไลฟ์บน YouTube ({bid}) ไม่อยู่ในช่องแล้วตอนที่ระบบไปจบ จึงไม่ได้จบหรือลบอะไรเพิ่ม'
        held = []       # did THIS record still hold the id? (not on a stale look: deleted, or started again, meanwhile)

        def clear(r):
            if (r.get('yt_broadcast') or {}).get('id') == bid:
                r['yt_broadcast'] = None
                held.append(bid)
        yt_update(stage, d, clear)
        set_warning(f'ytend:{bid}', None)
        if cycle not in YT_AIRED + ('created', 'ready') and not held:
            text = None     # nothing done here, nothing cleared: whoever cleared it has said so (or its orphan entry will)
        if text:
            rs_event(stage, d.get('name'), text)
        return text
    except YTError as e:
        log.warning('ytapi %s/%s: could not end broadcast %s: %s', stage, d['id'][:8], bid, e)
        where = ' (ปลายทางนี้ถูกลบแล้ว ถ้าจบเองแล้ว ผู้ดูแลลบรายการใน youtube-api/orphans.json ได้)' if d.get('orphan') else ''
        set_warning(f'ytend:{bid}', f'จบไลฟ์ YouTube https://youtu.be/{bid} ของ "{d.get("name")}" ไม่ได้: {e} · กดจบเองใน YouTube Studio'
                                     f' ระบบจะลองอีกทุกนาที{where}')
        return f'จบไลฟ์บน YouTube ไม่ได้ ({e}) กดจบเองใน YouTube Studio'


def yt_settle_pending(stage, d, now):
    """Inserts that got no answer, old enough that the push is done with them: one that exists after all
    is taken back (it never aired: nothing bound it); none after YT_PENDING_GIVEUP means none was made."""
    for p in d.get('yt_pending') or []:
        if now - p['at'] < YT_PENDING_WAIT:
            continue
        with RESTREAM_LOCK:
            # as it is NOW, not as this pass first read it: a push still deciding it, or done with it, owns it
            cur = yt_update(stage, d, lambda r: None) or {}
            if p['start'] in YT_INFLIGHT or not any(x['start'] == p['start'] for x in cur.get('yt_pending') or []):
                continue
        try:
            yt_guard(d)
            made = yt_find(p)       # (only ever one that has not started: the list asked for is "upcoming")
            set_warning(f'ytpending:{p["start"]}', None)     # the look-up works (again)
            if made:
                yt_call('DELETE', 'liveBroadcasts', {'id': made['id']})
                rs_event(stage, d.get('name'), f'ลบไลฟ์ที่สร้างค้างไว้ตอนไม่ได้คำตอบ ({p["title"]}) แล้ว')
            elif now - p['at'] < YT_PENDING_GIVEUP:
                continue
        except YTError as e:
            set_warning(f'ytpending:{p["start"]}', f'ตามหาไลฟ์ "{p["title"]}" ที่สร้างให้ "{d.get("name")}" แล้วไม่ได้คำตอบไม่ได้: {e} '
                                                  'อาจค้างใน Upcoming ของช่อง ระบบจะลองอีกทุกนาที')
            continue
        yt_update(stage, d, lambda r: r.update(yt_pending=[x for x in r.get('yt_pending') or [] if x['start'] != p['start']]))


def yt_settle_orphan(o, now):
    """A deleted destination's leftovers: its broadcast ended, its lost inserts looked for, its stream
    deleted. The entry goes once nothing is left."""
    stage = o.get('stage')
    with RESTREAM_LOCK:
        if any(x['id'] == o['id'] for x in load_dests(stage)):
            # the delete did not go through (its write failed after this entry was made): the destination still
            # owns these ids, and may be pushing into them - the entry goes, nothing on YouTube is touched
            yt_save_orphans([x for x in yt_load_orphans() if x['id'] != o['id']])
            return
    try:
        yt_guard(o)
    except YTRefused as e:
        # another channel's token, or none: nothing here can be settled, and ending things in Studio cannot be seen
        bid = (o.get('yt_broadcast') or {}).get('id')
        left = ', '.join(filter(None, [f'ไลฟ์ https://youtu.be/{bid}' if bid else '',
                                       f'ไลฟ์ที่อาจสร้างค้าง {len(o["yt_pending"])} รายการ' if o.get('yt_pending') else '',
                                       f'stream key "live-clip {stage} → {o.get("name")}"' if o.get('yt_stream') else '']))
        set_warning(f'ytorphan:{o["id"]}', f'ปลายทาง "{o.get("name")}" ที่ลบไปแล้วยังมีของค้างในช่อง {o.get("channel_title") or o.get("channel")}: '
                                           f'{left} · เก็บกวาดให้ไม่ได้ ({e}) · ทางออก: เชื่อมช่องนั้นกลับมา หรือเก็บกวาดเองใน YouTube Studio '
                                           'ของช่องนั้นแล้วให้ผู้ดูแลลบรายการนี้ออกจาก youtube-api/orphans.json')
        return
    except YTError:
        return      # the channel cannot be asked right now: the "YouTube API" bar says so; next pass
    set_warning(f'ytorphan:{o["id"]}', None)
    if (o.get('yt_broadcast') or {}).get('id'):
        yt_end(stage, o)
    yt_settle_pending(stage, o, now)
    sid = o.get('yt_stream')
    if sid:
        try:
            yt_guard(o)
            try:
                yt_call('DELETE', 'liveStreams', {'id': sid})
            except YTError as e:
                if e.code != 404:       # 404: already gone
                    raise
            yt_update(stage, o, lambda r: r.update(yt_stream=None))
            set_warning(f'ytstream:{sid}', None)
        except YTError as e:
            set_warning(f'ytstream:{sid}', f'ลบ stream key "live-clip {stage} → {o.get("name")}" ในช่อง YouTube ไม่ได้: {e} · '
                                           'ระบบจะลองอีกทุกนาที หรือลบเองใน YouTube Studio')
    with RESTREAM_LOCK:
        items = yt_load_orphans()
        rec = next((x for x in items if x['id'] == o['id']), None)
        if rec and not (rec.get('yt_broadcast') or rec.get('yt_pending') or rec.get('yt_stream')):
            yt_save_orphans([x for x in items if x['id'] != o['id']])


def yt_contents(hold):
    """contentDetails of a broadcast this server makes. Held (a live set's backstage, or made ahead): no auto
    start and no monitor stream, so Go Live is one transition straight to live (with the monitor on, YouTube
    demands a "testing" step first, which can hang for a minute and then needs a new broadcast - a new link)."""
    return {'enableAutoStart': not hold, 'enableAutoStop': False, 'enableDvr': True, 'latencyPreference': 'normal',
            'monitorStream': {'enableMonitorStream': False}} if hold else \
        {'enableAutoStart': True, 'enableAutoStop': False, 'enableDvr': True, 'latencyPreference': 'normal'}


YT_CD_KEEP = ('enableAutoStop', 'enableDvr', 'enableEmbed', 'recordFromStart', 'closedCaptionsType',
              'latencyPreference', 'projection')     # contentDetails a Studio user may set: sent back (closedCaptionsType
                                                     # supersedes enableClosedCaptions; both together can be refused)


def yt_held(cd):
    return cd.get('enableAutoStart') is False and not (cd.get('monitorStream') or {}).get('enableMonitorStream')


def yt_hold_ahead(stage, d, bid, cd, during=False):
    """A held broadcast (a live set's backstage, or one made ahead) found set to Auto-start (or monitor stream) - by
    someone in YouTube Studio, say - is held again: bound with Auto-start on, YouTube puts it on air the moment the
    picture arrives, before Go Live (in public for a public destination). Checked before a made-ahead entry's stream
    is bound, on a reconnect in backstage, and every SHOW_HOLD_EVERY in backstage (during=True). An update of
    contentDetails resets what it leaves out, so what a Studio user may set is sent back as it was. Refused when it
    does not stay held."""
    if yt_held(cd):
        return

    def why(c):     # which of the two settings is on, and what it would do
        return (('Auto-start', 'จะออกอากาศเองทันทีที่ภาพเข้า ก่อน Go Live') if c.get('enableAutoStart') is not False
                else ('monitor stream', 'Go Live จะไม่ผ่าน: YouTube จะบังคับขั้น testing ก่อน'))
    what, harm = why(cd)
    when = 'ระหว่าง Backstage' if during else 'ก่อนส่งภาพ'
    try:
        yt_call('PUT', 'liveBroadcasts', {'part': 'id,contentDetails'},
                {'id': bid, 'contentDetails': {**{k: cd[k] for k in YT_CD_KEEP if k in cd}, 'enableAutoStart': False,
                                               'monitorStream': {'enableMonitorStream': False, 'broadcastStreamDelayMs':
                                                                 (cd.get('monitorStream') or {}).get('broadcastStreamDelayMs', 0)}}})
        items = yt_call('GET', 'liveBroadcasts', {'part': 'id,contentDetails', 'id': bid}).get('items') or []
    except YTError as e:
        if yt_unsure(e):
            raise           # (no answer: the push tries again, and finds out)
        err = YTRefused(f'ไลฟ์บน YouTube https://youtu.be/{bid} พบว่าเปิด {what} อยู่ {when} (เช่น มีคนแก้ใน YouTube Studio) '
                        f'และปิดให้ไม่สำเร็จ ({e}): ถ้าส่งภาพ {harm} · ปิด Auto-start และ monitor stream ใน Studio แล้วลองใหม่')
        err.what = what
        raise err
    if not (items and yt_held(items[0].get('contentDetails') or {})):
        what, harm = why((items[0].get('contentDetails') or {}) if items else cd)
        err = YTRefused(f'ไลฟ์บน YouTube https://youtu.be/{bid} พบว่าเปิด {what} อยู่ {when} (เช่น มีคนแก้ใน YouTube Studio) '
                        f'และปิดให้ไม่สำเร็จ: ถ้าส่งภาพ {harm} · ปิด Auto-start และ monitor stream ใน Studio แล้วลองใหม่')
        err.what = what
        raise err
    rs_event(stage, d.get('name'), f'ไลฟ์บน YouTube https://youtu.be/{bid} พบว่าเปิด {what} อยู่ {when} (เช่น มีคนแก้ใน YouTube Studio): '
                                   f'ปิดให้แล้ว (ไม่งั้น {harm})')


def show_on_air(x):
    """Has the set put something out in public? A member that went and is not a rehearsal (an unpublished Facebook
    preview "goes" too, and turns the phase to live, while nothing is out)."""
    return bool(set(x.get('went') or {}) - set(x.get('rehearsed') or []))


def show_backstage(sid):
    """Is set sid still before air (nothing out in public yet; or not known)? A held broadcast is held again only then:
    once the set is on air, a YouTube member still to go is the operator's (they may bring it up from Studio). A shows
    file that cannot be read counts as before air (the conservative side)."""
    if not sid:
        return True
    try:
        with RESTREAM_LOCK:
            x = next((y for y in load_shows() if y['id'] == sid), None)
    except (OSError, ValueError):
        return True
    return not x or not show_on_air(x)


YT_SAID_TESTING = 'YouTube ย้ายไลฟ์'     # (the start of the hold check's "moved to testing" text)
YT_SAID_STUDIO = 'ออกอากาศแล้วจาก YouTube Studio'     # (... and of "then live from Studio": it stays that, check after check)


def yt_hold_watch(stage, sid, d, now):
    """In backstage, every SHOW_HOLD_EVERY: is this member's held broadcast still held? Held again when someone set it
    to Auto-start meanwhile; one that went on air by itself before Go Live, moved to testing, was ended or deleted
    outside, or cannot be held again, is said loud (event + the member's alert line). -> what the page should show
    for it instead of its readiness reason, or None. Every answer is weighed against the set as it is now (under the
    lock Go Live and the end write with): a Go Live under way or done for this member, an answer it lost, a set on
    air or over - not this check's to say. A question YouTube does not answer is asked again at the next check."""
    bid = (d.get('yt_broadcast') or {}).get('id')
    if not bid:
        return None
    with LOCK:
        at, said = YT_HOLD_SEEN.get(bid, (0, None))
    if now - at < SHOW_HOLD_EVERY:
        return said
    try:
        items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status,contentDetails', 'id': bid}).get('items') or []
        cycle = items[0]['status'].get('lifeCycleStatus') if items else None
        now_said = None
        link = f'https://youtu.be/{bid}'
        try:
            if cycle in ('created', 'ready'):
                yt_hold_ahead(stage, d, bid, items[0].get('contentDetails') or {}, during=True)
                # made PUBLIC, then turned Private in Studio (17 Dec 2026): Go Live does not turn it back, so nobody would see it
                got, want = items[0]['status'].get('privacyStatus'), d.get('privacy') or 'private'
                if got and got != want and want != 'private':
                    now_said = (f'ไลฟ์บน YouTube {link} ถูกเปลี่ยนเป็น {got} (ช่องนี้ตั้งไว้ {want}) คนดูอาจไม่เห็น: '
                                'แก้การเปิดเผยใน YouTube Studio ก่อน Go Live')
            elif cycle in ('liveStarting', 'live'):
                # (no state in the text: liveStarting then live is one event, said once)
                now_said = (f'{YT_SAID_STUDIO} (ต่อจากขั้นทดสอบ) ก่อน Go Live ที่นี่ {link} · '
                            'กด Go Live เพื่อนับว่าออกแล้ว หรือออกจาก Backstage เพื่อจบ'
                            if (said or '').startswith((YT_SAID_TESTING, YT_SAID_STUDIO)) else
                            f'ออกอากาศไปเองแล้วก่อน Go Live {link} · อาจมีคนเปิด Auto-start ใน YouTube Studio: '
                            'กด Go Live เพื่อนับว่าออกแล้ว หรือออกจาก Backstage เพื่อจบ')
            elif cycle in ('testStarting', 'testing'):
                now_said = (f'{YT_SAID_TESTING} {link} ไปขั้นทดสอบ (testing: เห็นเฉพาะเจ้าของช่อง ยังไม่มีผู้ชม · '
                            'อาจมีคนเปิด monitor stream ใน YouTube Studio): Go Live จากที่นี่ทำไม่ได้ในสถานะนี้ · '
                            'สั่ง live ใน YouTube Studio หรือออกจาก Backstage เพื่อจบ')
            else:       # complete / revoked / not on the channel any more: not "held" (its alert must not go quietly)
                now_said = (f'ไลฟ์บน YouTube {link} ' + (f'จบไปแล้ว (สถานะ {cycle})' if cycle else 'ไม่อยู่ในช่องแล้ว')
                            + ' (เช่น มีคนจบหรือลบใน YouTube Studio): Go Live ช่องนี้ไม่ได้ · ออกจาก Backstage แล้วเข้าใหม่')
        except YTRefused as e:
            # (monitor stream alone cannot air it: its text says Go Live would fail, and nothing more)
            now_said = str(e) + (' · ระหว่างนี้อาจออกอากาศเองได้ทุกเมื่อ ออกจาก Backstage ถ้ายังไม่พร้อม'
                                 if getattr(e, 'what', '') == 'Auto-start' else '')
    except YTError as e:
        log.warning('hold check of %s: %s', bid, e)
        now_said = said     # (quota: asked again at the next check, not at every readiness turn)
    with RESTREAM_LOCK:
        cur = next((y for y in load_shows() if y['id'] == sid), None) or {}
        moved_on = (sid in SHOW_GOING or not cur.get('live') or show_on_air(cur) or d['id'] in (cur.get('went') or {})
                    or d['id'] in (cur.get('golive_unsure') or []))
        with LOCK:
            YT_HOLD_SEEN[bid] = (now, said if moved_on else now_said)
    if moved_on:
        return said
    if now_said and now_said != said:
        rs_event(stage, d.get('name'), now_said)
        show_alarm(f'{sid}:{d["id"]}', f'ชุดไลฟ์ เวที {stage} "{d.get("name")}": {now_said}')
    elif said and not now_said:
        show_hold_clear(sid, [d['id']])          # held again: its alert is over
    return now_said


def yt_ready(d):
    """Does YouTube see this destination's picture right now? -> (True/False, reason). Its stream's status:
    active once data arrives (YouTube says so with a delay of seconds)."""
    sid = d.get('yt_stream')
    if not sid:
        return False, 'ยังไม่มี stream key'
    items = yt_call('GET', 'liveStreams', {'part': 'id,status', 'id': sid}).get('items') or []
    st = (items[0].get('status') or {}) if items else {}
    health = (st.get('healthStatus') or {}).get('status')
    if st.get('streamStatus') != 'active':
        return False, f'YouTube ยังไม่เห็นภาพ (stream {st.get("streamStatus") or "ไม่พบ"})'
    return True, 'YouTube รับภาพแล้ว' + (f' (สัญญาณ {health})' if health and health not in ('good', 'ok') else '')


YT_UNCONFIRMED = 'สั่ง Go Live แล้ว (YouTube รับคำสั่ง) แต่ยังไม่ขึ้นว่า live'
YT_WAITING = 'รอ YouTube ยืนยันว่าขึ้นแล้ว'      # (the set's line and alert while a member is in golive_unconf)


def show_line_confirmed(x):
    """The set's line once YouTube has confirmed every member it was waiting on: the waiting part goes, the count is
    the whole set's again (the rest of the line - a rehearsal, a failure that still holds - is kept)."""
    went, reh, dests = set(x.get('went') or {}), set(x.get('rehearsed') or []), x.get('dests') or []
    out = [i for i in dests if i in went and i not in reh]
    rest = [p for p in (x.get('text') or '').split(' · ')
            if p and not p.startswith(YT_WAITING) and not p.startswith('ออกอากาศ ') and p != 'ออกอากาศทั้งชุดแล้ว']
    head = ('ออกอากาศทั้งชุดแล้ว' if len(out) == len(dests) and not x.get('golive_failed')
            else f'ออกอากาศ {len(out)} จาก {len(dests)} ช่อง')
    return ' · '.join([head + ' (YouTube ยืนยันแล้ว)'] + rest)


def yt_cycle(stage, did):
    """The lifeCycleStatus of a member's broadcast now, or None when it cannot be told."""
    bid = ((show_member(stage, did) or {}).get('yt_broadcast') or {}).get('id')
    if not bid:
        return None
    try:
        items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status', 'id': bid}).get('items') or []
    except YTError:
        return None
    return items[0]['status'].get('lifeCycleStatus') if items else None


def yt_golive(stage, d, sent=lambda: None):
    """Go Live for a held broadcast: one transition, ready -> live (the stream must be active). -> text.
    sent() is called just before the transition goes out (from then on a lost answer may mean it is on air)."""
    bid = (d.get('yt_broadcast') or {}).get('id')
    if not bid:
        raise YTError('ช่องนี้ยังไม่มีไลฟ์บน YouTube')
    yt_guard(d)
    items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status', 'id': bid}).get('items') or []
    cycle = items[0]['status']['lifeCycleStatus'] if items else None
    if cycle in ('liveStarting', 'live'):
        return f'ออกอากาศบน YouTube อยู่แล้ว https://youtu.be/{bid}'
    if cycle != 'ready':
        raise YTError(f'ไลฟ์บน YouTube https://youtu.be/{bid} อยู่ในสถานะ {cycle or "ไม่พบ"} สั่ง Go Live ไม่ได้')
    ok, why = yt_ready(d)
    if not ok:
        raise YTError(why)
    sent()
    got = yt_call('POST', 'liveBroadcasts/transition', {'broadcastStatus': 'live', 'id': bid, 'part': 'id,status'})
    cycle, until = (got.get('status') or {}).get('lifeCycleStatus'), time.time() + YT_LIVE_WAIT
    try:
        while cycle != 'live' and time.time() < until:
            time.sleep(min(YT_LIVE_POLL, max(0, until - time.time())))
            items = yt_call('GET', 'liveBroadcasts', {'part': 'id,status', 'id': bid}).get('items') or []
            cycle = items[0]['status']['lifeCycleStatus'] if items else None
    except YTError as e:
        cycle = f'ถามไม่ได้ ({e})'
    if cycle == 'live':
        return f'ออกอากาศบน YouTube แล้ว https://youtu.be/{bid}'
    # accepted but not shown live within YT_LIVE_WAIT: counted (YouTube took the transition), said as waiting (YT_UNCONFIRMED)
    return f'{YT_UNCONFIRMED} ภายใน {YT_LIVE_WAIT} วินาที (สถานะ {cycle or "ไม่พบ"}) ตรวจใน YouTube Studio https://youtu.be/{bid}'


def yt_dest(stage, d, run):
    """What run_push pushes to for a ytapi destination: the same broadcast across reconnects."""
    bid, stream = yt_broadcast(stage, d, must_exist=bool(run['yt'] or run.get('yt_resumed')))
    first, run['yt'] = run['yt'] is None, bid
    if first and d.get('set') and not d.get('ahead_bid') and not run.get('yt_resumed') and show_thumb_sig(d['set'], d['id']):
        # a live set's member made now (not ahead): its thumbnail goes on THIS broadcast, once it exists (off the push)
        threading.Thread(target=show_thumb_now, args=(stage, d.get('name'), bid, show_thumb_path(d['set'], d['id'])),
                         daemon=True, name=f'thumb-{bid}').start()
    return rtmp_dest(stream['server'], stream['key'])


def repair_ytapi():
    """Settle what the pushes left: a broadcast written down on a destination that is not pushing (its
    end was missed), inserts that got no answer, and deleted destinations' leftovers - and only those."""
    if not YT_REPAIR.acquire(blocking=False):
        return
    try:
        now = time.time()
        orphans = yt_load_orphans()
        work = []
        for f in sorted(RESTREAM.glob('*.json')) if RESTREAM.exists() else []:
            if NAME_RE.match(f.stem):
                with RESTREAM_LOCK:
                    work += [(f.stem, d) for d in load_dests(f.stem) if d.get('kind') == 'ytapi'
                             and (d.get('yt_broadcast') or d.get('yt_pending'))]
        if yt_files_safe() and (YT_CHANNEL.get('error') or not YT_CHANNEL.get('checked') or YT_CHANNEL.get('mtime') != yt_stamp()):
            yt_check()      # a check that failed at start (no network yet) must not stay yellow for good
        for stage, d in work:
            with RESTREAM_LOCK:
                idle = not d.get('armed') and (stage, d['id']) not in RESTREAM_RUN
                if idle:
                    YT_ENDING.add((stage, d['id']))
            try:
                if idle and (d.get('yt_broadcast') or {}).get('id'):
                    yt_end(stage, d)
                yt_settle_pending(stage, d, now)   # also while pushing: a push is done with a lost insert by then
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                log.exception('ytapi: could not repair %s/%s', stage, d['id'][:8])
            finally:
                with RESTREAM_LOCK:
                    YT_ENDING.discard((stage, d['id']))
        for o in orphans:
            try:
                yt_settle_orphan(o, now)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                log.exception('ytapi: could not settle what deleted destination %s left', o.get('id', '?')[:8])
        # a bar about something no longer written down anywhere goes (e.g. an orphan entry an admin removed by hand)
        with LOCK:
            keys = [k for k in WARNINGS if k.startswith(('ytorphan:', 'ytend:', 'ytpending:', 'ytstream:'))]
        if keys:
            recs = yt_records()
            known = ({'ytend:' + r['yt_broadcast']['id'] for r in recs if (r.get('yt_broadcast') or {}).get('id')}
                     | {'ytpending:' + p['start'] for r in recs for p in r.get('yt_pending') or []}
                     | {'ytorphan:' + r['id'] for r in recs if r.get('orphan')}
                     | {'ytstream:' + r['yt_stream'] for r in recs if r.get('orphan') and r.get('yt_stream')})
            for k in keys:
                if k not in known:
                    set_warning(k, None)
    except (OSError, ValueError):
        log.exception('ytapi: repair pass failed')
        set_warning('ytrepair', 'งานเก็บกวาดไลฟ์ YouTube ที่ค้างอ่านไฟล์ไม่ได้ ดู log ของ web')
    else:
        set_warning('ytrepair', None)
    finally:
        YT_REPAIR.release()


# ---------- facebook api: a destination that makes its own live on a connected Facebook Page ----------
# For a Page connected once with a device login (cloud/fb-oauth.py; page.json copied to DATA/facebook-api).
# A destination of kind "fbapi" has no server or key: when it starts, the server makes a new live video on
# the Page - UNPUBLISHED (a preview that only the people who manage the Page see) unless told otherwise -
# pushes to the address that live video gives, and ends it when the push ends. Only a live video this server
# made and wrote down is ever acted on, and only while the token is still for the Page the destination was
# made on. A Page has no "private": public needs FACEBOOK_API_PUBLIC=1.
# Its errors are the YouTube destination's (YTError and its kin, named for the first of their kind), so
# run_push treats both the same.
# ponytail: no hunt for a lost insert here, unlike YouTube - a live video that got no stream never shows (it only
# goes live when data arrives), Facebook removes it by itself, and an unpublished one is not even in the Page's
# list (measured 4 Dec 2026). Revisit if a stray one ever shows up on the Page.

API_KINDS = ('ytapi', 'fbapi')
FBAPI = DATA / 'facebook-api'      # page.json {id, name, access_token}, orphans.json
FB_PUBLIC = os.environ.get('FACEBOOK_API_PUBLIC') == '1'   # without it only an unpublished preview can be made
FB_BASE = 'https://graph.facebook.com/v27.0'               # test_facebook_api.py points it at a fake
FB_TIMEOUT = 20
FB_PAGE = {}                       # {'id', 'name', 'checked', 'error', 'refused', 'mtime'}: the Page of that page.json
FB_STATUS = {'unpublished': 'UNPUBLISHED', 'public': 'LIVE_NOW'}   # what a destination's "privacy" asks Facebook for
FB_ALIVE = ('UNPUBLISHED', 'LIVE')                         # not over yet
FB_OVER = ('LIVE_STOPPED', 'PROCESSING', 'VOD', 'SCHEDULED_EXPIRED', 'SCHEDULED_CANCELED')
FB_GONE = (100, 33)                # error code/subcode: no such object (or not this token's to see)
FB_REPAIR = threading.Lock()       # one repair pass at a time
FB_ENDING = set()                  # (stage, id) a repair is settling right now (RESTREAM_LOCK): no start meanwhile
FB_PREVIEW = {}                    # live video id -> (preview address Facebook gave or None, when asked, why not) (LOCK)
FB_PREVIEW_EVERY = 5               # seconds before Graph is asked about one live video's preview again, however many ask
FB_PREVIEW_OK = re.compile(r'https://[A-Za-z0-9.-]+\.fbcdn\.net/')    # a preview is read from Facebook's CDN, nowhere else
FB_PREVIEW_NAME = re.compile(r'(?!\.+$)[A-Za-z0-9._-]{1,200}$')       # one path component, never "." or ".."
FB_PREVIEW_QUERY = re.compile(r'[A-Za-z0-9._~%&=+:,;@!*()-]{0,2000}$')
FB_PREVIEW_MAX = 32 * 1024 * 1024  # bytes of one answer passed on (a segment is a few hundred kB)
FB_PREVIEW_TYPES = ('application/dash+xml', 'video/mp4', 'audio/mp4', 'application/mp4')   # passed on as they are; anything else as bytes


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A preview is read from the address that was checked, never from wherever that address points on to."""
    def redirect_request(self, *a, **k):
        return None


FB_PREVIEW_OPEN = urllib.request.build_opener(NoRedirect)


def fb_file():
    try:
        return json.loads((FBAPI / 'page.json').read_text())
    except FileNotFoundError:
        return None     # a corrupt file raises: loud, never "not connected"


def fb_stamp():
    try:
        return (FBAPI / 'page.json').stat().st_mtime
    except OSError:
        return None


def fb_files_safe():
    try:
        return bool(fb_file())
    except (OSError, ValueError):
        return True     # the file is there but unreadable: that is a problem to show


def fb_privacies():
    return ('unpublished', 'public') if FB_PUBLIC else ('unpublished',)


def fb_call(method, path, params=None):
    """One Graph API call with the Page's token (in a header, never in a URL) -> its JSON. Every failure
    raises YTError with Facebook's own reason; .fb carries its (code, subcode)."""
    try:
        page = fb_file()
        token = page['access_token'] if page else None
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise YTRefused(f'อ่านไฟล์ใน facebook-api ไม่ได้ ({type(e).__name__}) ต้องเชื่อมเพจใหม่หรือก็อปไฟล์ใหม่')
    if not token:
        raise YTRefused('ยังไม่ได้เชื่อมเพจ Facebook กับเซิร์ฟเวอร์ (ไม่มีไฟล์ใน facebook-api)')
    data = urllib.parse.urlencode(params or {})
    get = method == 'GET'
    req = urllib.request.Request(f'{FB_BASE}/{path}' + ('?' + data if get and data else ''), method=method,
                                 data=None if get else data.encode(), headers={'Authorization': 'Bearer ' + token})
    try:
        with urllib.request.urlopen(req, timeout=FB_TIMEOUT) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get('error') or {}
        except (OSError, ValueError, http.client.HTTPException, AttributeError):
            err = {}
        if err.get('code') == 190:
            raise YTRefused('สิทธิ์เข้าเพจ Facebook ถูกยกเลิกหรือหมดอายุ ต้องเชื่อมเพจใหม่ (fb-oauth.py start / wait / page บน VM)')
        sub = f'/{err["error_subcode"]}' if err.get('error_subcode') else ''
        out = YTError(f'Facebook ตอบ {e.code} (#{err.get("code")}{sub}): {redact(str(err.get("message") or ""), token)[:200]}')
        # a transient error is not a "no": the request may have been carried out (yt_unsure)
        out.code = 500 if err.get('is_transient') or err.get('code') in (1, 2) else e.code
        out.fb = (err.get('code'), err.get('error_subcode'))
        raise out
    except urllib.error.URLError as e:
        raise YTError(f'ติดต่อ Facebook ไม่ได้ ({type(e.reason).__name__})')     # never left this machine
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise YTNoAnswer(f'ไม่ได้คำตอบจาก Facebook ({type(e).__name__})')


def fb_check():
    """Which Page the token is for: at start, and whenever unknown, failing, or the file has changed since."""
    mtime = fb_stamp()
    try:
        me = fb_call('GET', 'me', {'fields': 'id,name'})
        if not me.get('id'):
            raise YTRefused('token นี้ไม่ได้เป็นของเพจ Facebook')
        FB_PAGE.update(id=me['id'], name=me.get('name'), checked=time.time(), error=None, refused=False, mtime=mtime)
        set_warning('fbapi', None)
    except (YTError, OSError, ValueError, KeyError, TypeError) as e:
        why = str(e) if isinstance(e, YTError) else f'อ่านคำตอบหรือไฟล์ของ facebook-api ไม่ได้ ({type(e).__name__})'
        FB_PAGE.update(id=None, checked=time.time(), error=why, refused=isinstance(e, YTRefused), mtime=mtime)
        if fb_files_safe():
            set_warning('fbapi', f'Facebook API: {why}')


def fb_page():
    """The id of the Page the token is for now: asked again whenever unknown, failing, or known only for
    an earlier page.json."""
    if not FB_PAGE.get('id') or FB_PAGE.get('error') or FB_PAGE.get('mtime') != fb_stamp():
        fb_check()
    if not FB_PAGE.get('id'):
        raise (YTRefused if FB_PAGE.get('refused') else YTError)(f'ยังไม่รู้ว่า token เป็นของเพจไหน: {FB_PAGE.get("error")}')
    return FB_PAGE['id']


def fb_guard(d):
    """Every call for a destination goes to the Page it was made on, or not at all: another Page's token
    cannot see its live videos, and would read "not found" as "over"."""
    if fb_page() != d.get('channel'):
        raise YTRefused(f'"{d.get("name")}" ผูกกับเพจ {d.get("channel_title") or d.get("channel")} แต่ตอนนี้ token เป็นของเพจ '
                        f'{FB_PAGE.get("name")} ต้องเชื่อมเพจเดิมกลับมา (จะส่งเข้าเพจใหม่ ให้เพิ่มปลายทางใหม่)')


def fb_startup():
    if fb_files_safe():
        fb_check()


def fb_state():
    try:
        connected = bool(fb_file())
        error = FB_PAGE.get('error')
    except (OSError, ValueError) as e:
        connected, error = False, f'อ่านไฟล์ facebook-api ไม่ได้: {type(e).__name__}'
    return {'connected': connected, 'channel': FB_PAGE.get('name'), 'channel_id': FB_PAGE.get('id'),
            'error': error, 'privacies': list(fb_privacies())}


def fb_load_orphans():
    try:
        return json.loads((FBAPI / 'orphans.json').read_text())
    except FileNotFoundError:
        return []


def fb_save_orphans(items):
    FBAPI.mkdir(parents=True, exist_ok=True)
    tmp = FBAPI / 'orphans.tmp'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.write(json.dumps(items, ensure_ascii=False))
    tmp.replace(FBAPI / 'orphans.json')


def fb_update(stage, d, fn):
    """Change a destination's record - or, for a deleted one, its orphan entry - under the lock, from what
    is on disk now. -> the record, or None if it is gone."""
    with RESTREAM_LOCK:
        orphan = d.get('orphan')
        items = fb_load_orphans() if orphan else load_dests(stage)
        rec = next((x for x in items if x['id'] == d['id']), None)
        if rec:
            fn(rec)
            fb_save_orphans(items) if orphan else save_dests(stage, items)
        return rec


def fb_records():
    """Everything that may hold a live video of ours: every stage's Facebook destinations, and orphans.json."""
    recs = list(fb_load_orphans())
    for f in sorted(RESTREAM.glob('*.json')) if RESTREAM.exists() else []:
        if NAME_RE.match(f.stem):
            with RESTREAM_LOCK:
                recs += [d for d in load_dests(f.stem) if d.get('kind') == 'fbapi']
    return recs


def fb_look(lid, fields):
    """One live video by id -> its fields, or None when it is gone (deleted on Facebook's side). A status
    this code does not know is an error, never read as "running" or as "over"."""
    try:
        got = fb_call('GET', lid, {'fields': fields})
    except YTError as e:
        if getattr(e, 'fb', None) == FB_GONE:
            return None
        raise
    if 'status' in fields.split(',') and got.get('status') not in FB_ALIVE + FB_OVER:
        raise YTError(f'Facebook บอกสถานะไลฟ์เป็น {got.get("status")!r} ที่ระบบไม่รู้จัก จึงไม่ทำอะไรกับไลฟ์นี้')
    return got


def fb_live(stage, d, must_exist=False):
    """A live video for this push -> (id, its rtmps address, made just now?): the one already made for it
    while it is not over, else a new one - unless must_exist (a reconnect, or a resume after a restart): then
    an ended one ends the push. Written to the destination BEFORE anything is pushed, so a missed end can be found."""
    privacy = d.get('privacy') or 'unpublished'
    if privacy not in fb_privacies():
        raise YTRefused(f'ปลายทางนี้ตั้งเป็น {privacy} แต่เซิร์ฟเวอร์ยอมให้สร้างไลฟ์ได้แค่ ' + ' หรือ '.join(fb_privacies()))
    # a live set's backstage (hold) asks for a preview whatever the destination's privacy: Go Live publishes it
    ask = 'unpublished' if d.get('hold') else privacy
    fb_guard(d)
    old = (d.get('fb_live') or {}).get('id')
    if old:
        got = fb_look(old, 'status') or {}
        # (a reconnect keeps a live that someone published from the preview in Live Producer: that was their call)
        as_asked = (got.get('status') == 'UNPUBLISHED') == (ask == 'unpublished')
        url = (d.get('fb_live') or {}).get('url')    # the address it gave when made: asking again may give another
        if got.get('status') in FB_ALIVE and url and (must_exist or as_asked):
            set_warning(f'fbend:{old}', None)    # it is carrying the show now: "end it yourself" would cut it
            return old, url, False
    if must_exist:
        raise YTEnded(f'ไลฟ์บน Facebook ที่ช่องนี้ส่งอยู่จบไปแล้วจากฝั่ง Facebook จึงหยุดส่ง (ไม่สร้างไลฟ์ใหม่แทนเอง)'
                      if old else 'ไม่มีไลฟ์บน Facebook ที่ช่องนี้ส่งอยู่ จึงไม่ส่งต่อ')
    if old:
        # a fresh start finds what is left of an earlier one (its end failed, or another setting): ended first
        fb_end(stage, d)
        if (fb_update(stage, d, lambda r: None) or {}).get('fb_live'):
            raise YTRefused('ไลฟ์ก่อนหน้าบน Facebook ยังจบไม่สำเร็จ จึงยังไม่สร้างไลฟ์ใหม่')
    try:
        # stop_on_delete_stream off: a drop or a clean close must not end the live - the end is ours (fb_end)
        made = fb_call('POST', f'{d["channel"]}/live_videos', {'status': FB_STATUS[ask], 'title': yt_title(stage, d),
                                                               'stop_on_delete_stream': 'false',
                                                               **({'description': d['caption']} if d.get('caption') else {})})
    except YTError as e:
        if yt_unsure(e):
            # it may have been made, and cannot be looked for (an unpublished live video is not in the Page's
            # list): said, and left - without a picture it never shows, and Facebook removes it by itself
            rs_event(stage, d.get('name'), f'สร้างไลฟ์บน Facebook แล้วไม่ได้คำตอบที่ชัดเจน ({e}) จะสร้างใหม่ ตัวที่อาจถูกสร้างไปแล้ว'
                                           'ไม่มีภาพเข้าจึงไม่ออกอากาศ และ Facebook ลบเองภายหลัง')
        raise
    lid = made['id']
    log.info('fbapi %s/%s: made live video %s', stage, d['id'][:8], lid)
    try:
        # (with its address: the file is 0600 and holds stream keys already; the page never gets it)
        set_dest(stage, d['id'], fb_live={'id': lid, 'at': time.time(), 'url': made.get('secure_stream_url'),
                                          **({'held': True} if ask != privacy else {})})
    except (OSError, ValueError):
        # unrecorded, nothing could ever end it: take it back now, while its id is in hand
        try:
            fb_call('DELETE', lid)
        except YTError as e2:
            set_warning(f'fblost:{lid}', f'ไลฟ์ Facebook ที่เพิ่งสร้างให้ "{d.get("name")}" บันทึกไม่ได้และลบไม่ได้ ({e2}) ลบเองใน Meta Business Suite')
        raise
    got = fb_look(lid, 'status,permalink_url') or {}
    url = made.get('secure_stream_url')
    if ask == 'unpublished' and got.get('status') != 'UNPUBLISHED':
        # never push into a live that is not what was asked for: on this Page that is the news
        fb_end(stage, {**d, 'fb_live': {'id': lid}}, unfed=True)
        raise YTRefused(f'Facebook สร้างไลฟ์เป็น {got.get("status")} ทั้งที่ขอแบบไม่เผยแพร่ จึงลบทิ้งและไม่ส่ง')
    if not url:
        raise YTError('Facebook ไม่ให้ที่อยู่สำหรับส่งภาพของไลฟ์นี้ จะลองใหม่')
    link = got.get('permalink_url') or ''
    link = ('https://www.facebook.com' + link) if link.startswith('/') else link if link.startswith('https://') else None
    fb_update(stage, d, lambda r: r['fb_live'].update(link=link) if (r.get('fb_live') or {}).get('id') == lid else None)
    # (an unpublished live cannot be opened on Facebook by anyone, its link included: the row has a preview instead)
    rs_event(stage, d.get('name'), ('สร้างไลฟ์บน Facebook แบบพรีวิว (ยังไม่เผยแพร่จนกว่าจะกด Go Live)' if d.get('hold') and privacy != 'unpublished'
                                    else 'สร้างไลฟ์บน Facebook (ไม่เผยแพร่: ไม่ขึ้นบนเพจ ดูได้จากปุ่มพรีวิวในแถว)') if ask == 'unpublished'
             else 'สร้างไลฟ์บน Facebook (สาธารณะ)' + (f' {link}' if link else ''))
    return lid, url, True


def fb_end(stage, d, unfed=False, said=False):
    """End the live video this destination made. A preview (UNPUBLISHED) is deleted. A LIVE one is ended and
    its recording stays on the Page - deleted only when the caller KNOWS no picture ever reached it (unfed:
    the push that made it, which never got a frame out); every other case may have aired, and a recording is
    never deleted on a guess. One that is over or gone already is left as it is (its recording too: it may
    have aired), and that is SAID (unless the caller has said it: said) - "stopped" alone would read as "this
    server ended it". It does not say who ended it: that may be this server's own earlier end, whose answer
    was lost. Only ever the id this server wrote down, on the Page the destination was made on.
    -> text or None."""
    lid = (d.get('fb_live') or {}).get('id')
    if not lid:
        return None
    try:
        fb_guard(d)
        got = fb_look(lid, 'status')        # none: deleted on Facebook's side
        status = (got or {}).get('status')
        # (broadcast_start_time cannot tell whether it aired: it is set when the live video is made)
        if status == 'LIVE' and not unfed:
            fb_call('POST', lid, {'end_live_video': 'true'})
            text = 'จบไลฟ์บน Facebook แล้ว (วิดีโอย้อนหลังอยู่บนเพจ)'
        elif status in FB_ALIVE:
            fb_call('DELETE', lid)
            text = 'ไลฟ์บน Facebook ที่ยังไม่เผยแพร่ ลบทิ้งแล้ว' if status == 'UNPUBLISHED' else 'ไลฟ์บน Facebook ที่ยังไม่มีภาพออก ลบทิ้งแล้ว'
        elif said:
            text = None     # already over, or gone - and the caller has said so
        elif status:
            text = (f'ไลฟ์บน Facebook ({lid}) จบอยู่ก่อนแล้วตอนที่ระบบไปจบ (สถานะ {status}) จึงไม่ได้จบหรือลบอะไรเพิ่ม '
                    'ถ้ามีวิดีโอย้อนหลัง ยังอยู่บนเพจ')
        else:
            # (all that is known: Facebook's "no such object" - which it also answers for one this token may not see)
            text = (f'Facebook ตอบว่าไม่พบไลฟ์ ({lid}) แล้วตอนที่ระบบไปจบ (ถูกลบไปแล้ว หรือ token นี้มองไม่เห็น) จึงไม่ได้จบหรือลบอะไรเพิ่ม '
                    'ถ้ายังเห็นไลฟ์นี้บนเพจ กดจบเองใน Meta Business Suite / Live Producer')
        held = []       # did THIS record still hold the id? (not on a stale look: deleted, or started again, meanwhile)

        def clear(r):
            if (r.get('fb_live') or {}).get('id') == lid:
                r['fb_live'] = None
                held.append(lid)
        fb_update(stage, d, clear)
        set_warning(f'fbend:{lid}', None)
        if status not in FB_ALIVE and not held:
            text = None     # nothing done here, nothing cleared: whoever cleared it has said so (or its orphan entry will)
        if text:
            rs_event(stage, d.get('name'), text)
        return text
    except YTError as e:
        log.warning('fbapi %s/%s: could not end live video %s: %s', stage, d['id'][:8], lid, e)
        where = ' (ปลายทางนี้ถูกลบแล้ว ถ้าจบเองแล้ว ผู้ดูแลลบรายการใน facebook-api/orphans.json ได้)' if d.get('orphan') else ''
        set_warning(f'fbend:{lid}', f'จบไลฟ์ Facebook ของ "{d.get("name")}" ไม่ได้: {e} · กดจบเองใน Meta Business Suite / Live Producer'
                                     f' ระบบจะลองอีกทุกนาที{where}')
        return f'จบไลฟ์บน Facebook ไม่ได้ ({e}) กดจบเองใน Meta Business Suite'


FB_REHEARSAL = 'Facebook ตั้งเป็นไม่เผยแพร่: ยังเป็นพรีวิว ไม่ออกอากาศจริง (ซ้อม)'


def fb_golive(stage, d, sent=lambda: None):
    """Go Live for a live set's preview: published (LIVE_NOW) when the destination is public; an unpublished
    destination stays a preview (a rehearsal: nothing goes out). -> text"""
    lid = (d.get('fb_live') or {}).get('id')
    if not lid:
        raise YTError('ช่องนี้ยังไม่มีไลฟ์บน Facebook')
    fb_guard(d)
    got = fb_look(lid, 'status')
    status = (got or {}).get('status')
    if status == 'LIVE':
        return 'ออกอากาศบน Facebook อยู่แล้ว'
    if status != 'UNPUBLISHED':
        raise YTError(f'ไลฟ์บน Facebook ({lid}) ' + (f'อยู่ในสถานะ {status}' if got else 'ไม่พบแล้ว') + ' สั่ง Go Live ไม่ได้')
    if (d.get('privacy') or 'unpublished') != 'public':
        return FB_REHEARSAL
    if not FB_PUBLIC:
        raise YTRefused('เซิร์ฟเวอร์ยังไม่เปิดให้ออกสาธารณะบน Facebook (ตั้ง FACEBOOK_API_PUBLIC=1)')
    # (the page says "public" from the moment it is asked: a lost answer may still have published it)
    fb_update(stage, d, lambda r: r['fb_live'].pop('held', None) if (r.get('fb_live') or {}).get('id') == lid else None)
    sent()
    fb_call('POST', lid, {'status': 'LIVE_NOW'})
    got = fb_look(lid, 'status,permalink_url') or {}
    if got.get('status') != 'LIVE':
        raise YTError(f'สั่ง Go Live แล้ว แต่ Facebook บอกสถานะเป็น {got.get("status")} ตรวจใน Meta Business Suite')
    link = got.get('permalink_url') or ''
    link = ('https://www.facebook.com' + link) if link.startswith('/') else link if link.startswith('https://') else ''
    if link:
        fb_update(stage, d, lambda r: r['fb_live'].update(link=link) if (r.get('fb_live') or {}).get('id') == lid else None)
    return 'ออกอากาศบน Facebook แล้ว' + (f' {link}' if link else '')


def fb_ready(d):
    """Is this destination's preview there on Facebook? -> (True/False, reason). Asked only while its push is
    streaming (the picture is reaching Facebook's ingest); Facebook does not say whether it sees the picture
    (its stream health stays empty), so the reason says what is known, not more."""
    lid = (d.get('fb_live') or {}).get('id')
    if not lid:
        return False, 'ยังไม่มีไลฟ์บน Facebook'
    got = fb_look(lid, 'status')
    status = (got or {}).get('status')
    if status in ('UNPUBLISHED', 'LIVE'):
        return True, 'ส่งภาพถึง Facebook แล้ว' + (' (เผยแพร่อยู่)' if status == 'LIVE' else ' · ไลฟ์ยังเป็นพรีวิว (ดูภาพจริงได้จากปุ่ม "ดูพรีวิว")')
    return False, f'Facebook บอกสถานะ {status or "ไม่พบไลฟ์"}'


def fb_dest(stage, d, run):
    """What run_push pushes to for a Facebook destination: the same live video across reconnects."""
    lid, url, new = fb_live(stage, d, must_exist=bool(run['yt'] or run.get('yt_resumed')))
    run['yt'] = lid
    if new:
        run['made'] = lid       # this run made it: if it never gets a frame out, there is nothing to keep (fb_end)
    cut = url.find('/rtmp/') + 6 if '/rtmp/' in url else url.rfind('/') + 1
    return rtmp_dest(url[:cut], url[cut:])


def repair_fbapi():
    """Settle what the pushes left: a live video written down on a destination that is not pushing (its end
    was missed), and what deleted destinations left (orphans.json) - and only those."""
    if not FB_REPAIR.acquire(blocking=False):
        return
    try:
        if fb_files_safe() and (FB_PAGE.get('error') or not FB_PAGE.get('checked') or FB_PAGE.get('mtime') != fb_stamp()):
            fb_check()      # a check that failed at start (no network yet) must not stay yellow for good
        for f in sorted(RESTREAM.glob('*.json')) if RESTREAM.exists() else []:
            stage = f.stem
            if not NAME_RE.match(stage):
                continue
            with RESTREAM_LOCK:
                left = [d for d in load_dests(stage) if d.get('kind') == 'fbapi' and d.get('fb_live')
                        and not d.get('armed') and (stage, d['id']) not in RESTREAM_RUN]
            for d in left:
                with RESTREAM_LOCK:
                    if d.get('armed') or (stage, d['id']) in RESTREAM_RUN:
                        continue
                    FB_ENDING.add((stage, d['id']))
                try:
                    fb_end(stage, d)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    log.exception('fbapi: could not repair %s/%s', stage, d['id'][:8])
                finally:
                    with RESTREAM_LOCK:
                        FB_ENDING.discard((stage, d['id']))
        for o in fb_load_orphans():
            try:
                fb_settle_orphan(o)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                log.exception('fbapi: could not settle what deleted destination %s left', o.get('id', '?')[:8])
        # a bar about something no longer written down anywhere goes (e.g. an orphan entry an admin removed by hand)
        with LOCK:
            keys = [k for k in WARNINGS if k.startswith(('fborphan:', 'fbend:'))]
        if keys:
            recs = fb_records()
            known = ({'fbend:' + r['fb_live']['id'] for r in recs if (r.get('fb_live') or {}).get('id')}
                     | {'fborphan:' + r['id'] for r in recs if r.get('orphan')})
            for k in keys:
                if k not in known:
                    set_warning(k, None)
    except (OSError, ValueError):
        log.exception('fbapi: repair pass failed')
        set_warning('fbrepair', 'งานเก็บกวาดไลฟ์ Facebook ที่ค้างอ่านไฟล์ไม่ได้ ดู log ของ web')
    else:
        set_warning('fbrepair', None)
    finally:
        FB_REPAIR.release()


def fb_settle_orphan(o):
    """A deleted destination's leftover: its live video ended. The entry goes once nothing is left."""
    stage = o.get('stage')
    with RESTREAM_LOCK:
        if any(x['id'] == o['id'] for x in load_dests(stage)):
            # the delete did not go through (its write failed after this entry was made): the destination still
            # owns the live video, and may be pushing into it - the entry goes, nothing on Facebook is touched
            fb_save_orphans([x for x in fb_load_orphans() if x['id'] != o['id']])
            return
    try:
        fb_guard(o)
    except YTRefused as e:
        # another Page's token, or none: nothing here can be settled, and ending it by hand cannot be seen
        set_warning(f'fborphan:{o["id"]}', f'ปลายทาง "{o.get("name")}" ที่ลบไปแล้วยังมีไลฟ์ค้างในเพจ {o.get("channel_title") or o.get("channel")} · '
                                           f'เก็บกวาดให้ไม่ได้ ({e}) · ทางออก: เชื่อมเพจนั้นกลับมา หรือจบ/ลบไลฟ์นั้นเองใน Meta Business Suite '
                                           'แล้วให้ผู้ดูแลลบรายการนี้ออกจาก facebook-api/orphans.json')
        return
    except YTError:
        return      # the Page cannot be asked right now: the "Facebook API" bar says so; next pass
    set_warning(f'fborphan:{o["id"]}', None)
    fb_end(stage, o)
    with RESTREAM_LOCK:
        items = fb_load_orphans()
        rec = next((x for x in items if x['id'] == o['id']), None)
        if rec and not rec.get('fb_live'):
            fb_save_orphans([x for x in items if x['id'] != o['id']])


def fb_preview_remember(lid, url, at, why=None):
    with LOCK:
        FB_PREVIEW.pop(lid, None)        # (to the end: the oldest go first)
        FB_PREVIEW[lid] = (url, at, why)
        while len(FB_PREVIEW) > 16:      # (old lives: their addresses are of no use any more)
            FB_PREVIEW.pop(next(iter(FB_PREVIEW)))


def fb_preview_address(lid, fresh=False):
    """The preview address of a live video. Asked once per live video (Facebook gives the same one again), and
    again when its CDN refuses it (fresh) - but Graph is asked about one live video at most once per
    FB_PREVIEW_EVERY, however many requests come, and a failed answer stands for as long: a preview is read
    without the PIN, and every question is a Graph call with the Page's token."""
    now = time.time()
    with LOCK:
        url, at, why = FB_PREVIEW.get(lid) or (None, 0, None)
        if url and not fresh:
            return url
        if 0 <= now - at < FB_PREVIEW_EVERY:
            if url:
                return url      # asked a moment ago: that answer is the one there is
            raise BadRequest(why or 'เพิ่งถาม Facebook เรื่องพรีวิวของไลฟ์นี้ไปเมื่อครู่ ลองใหม่ในไม่กี่วินาที')
        FB_PREVIEW[lid] = (url, now, None)    # (before the call: requests that come together make one question)
    try:
        got = fb_look(lid, 'status,dash_preview_url')
        if got is None:
            raise BadRequest('Facebook ตอบว่าไม่พบไลฟ์นี้แล้ว จึงไม่มีพรีวิว')
        url = got.get('dash_preview_url')
        if not url:
            raise BadRequest(f'Facebook ไม่ให้ที่อยู่พรีวิวของไลฟ์นี้ (สถานะ {got.get("status")})')
        if not FB_PREVIEW_OK.match(url):
            raise BadRequest('ที่อยู่พรีวิวที่ Facebook ให้มาไม่ได้อยู่บน fbcdn.net ระบบจึงไม่เปิด แจ้งผู้ดูแล')
    except (BadRequest, YTError) as e:
        fb_preview_remember(lid, None, now, str(e))
        raise
    fb_preview_remember(lid, url, now)
    return url


def fb_preview(stage, did, sub, name, query=''):
    """Facebook's own preview of the live video a destination carries, passed through for the page's player.
    The server has to be in the middle: an unpublished live cannot be opened on Facebook at all, and a browser
    may read its preview address only from facebook.com (CORS). 'live/manifest.mpd' is the manifest; anything
    else is a segment the manifest names relative to itself ('../<sub>/<name>?<query>'). Only ever under the
    address Facebook gave for the live video THIS destination wrote down - a request cannot name a host or
    climb out of it. Reads only: nothing on the Page changes. -> (status, content type, body)"""
    if not (FB_PREVIEW_NAME.match(sub) and FB_PREVIEW_NAME.match(name) and FB_PREVIEW_QUERY.match(query or '')):
        raise BadRequest('ที่อยู่พรีวิวไม่ถูกต้อง')
    restream_file(stage)    # refuses an odd stage name
    try:
        with RESTREAM_LOCK:
            d = next((x for x in load_dests(stage) if x['id'] == did), None)
        lid = (d.get('fb_live') or {}).get('id') if d and d.get('kind') == 'fbapi' else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        # (a damaged file is said, as restream_state says it: never a dropped connection, never "no live")
        raise BadRequest(f'อ่านรายการปลายทาง Restream ของเวที {stage} ไม่ได้ ({type(e).__name__}) จึงเปิดพรีวิวไม่ได้ แจ้งผู้ดูแล')
    if not lid:
        raise BadRequest('ปลายทางนี้ไม่มีไลฟ์บน Facebook ที่ระบบสร้างไว้ตอนนี้ จึงไม่มีพรีวิว')
    if FB_PAGE.get('error') and 0 <= time.time() - (FB_PAGE.get('checked') or 0) < FB_PREVIEW_EVERY:
        raise BadRequest(f'Facebook API: {FB_PAGE["error"]}')     # (asked a moment ago: not again for every segment)
    fb_guard(d)     # (every time, not only when the address is asked for: nothing is done for another Page's destination)
    manifest = (sub, name) == ('live', 'manifest.mpd')
    for fresh in (False, True):
        url = fb_preview_address(lid, fresh)
        target = url if manifest else urllib.parse.urljoin(url, f'../{sub}/{name}' + (f'?{query}' if query else ''))
        if not FB_PREVIEW_OK.match(target):
            raise BadRequest('ที่อยู่พรีวิวไม่ถูกต้อง')
        try:
            with FB_PREVIEW_OPEN.open(urllib.request.Request(target, headers={'User-Agent': 'live-clip'}), timeout=FB_TIMEOUT) as r:
                body = r.read(FB_PREVIEW_MAX + 1)
                if len(body) > FB_PREVIEW_MAX:
                    raise BadRequest('Facebook ส่งพรีวิวกลับมาใหญ่ผิดปกติ ระบบจึงไม่ส่งต่อ')
                if r.length:    # (read(n) does not say so itself: the CDN closed before the length it announced)
                    raise http.client.IncompleteRead(body, r.length)
                # (this goes out under this site's own name: never as a page or a script, whatever the CDN calls it)
                ctype = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                return r.status, ctype if ctype in FB_PREVIEW_TYPES else 'application/octet-stream', body
        except urllib.error.HTTPError as e:
            if not manifest:
                return e.code, 'text/plain; charset=utf-8', b''     # the player asks again by itself
            if not fresh:
                continue    # the address may have gone stale (or the app restarted): asked for again, once
            raise BadRequest('Facebook ยังไม่พร้อมให้พรีวิวของไลฟ์นี้ (เพิ่งเริ่ม หรือยังไม่มีภาพเข้า) รอสักครู่' if e.code == 410
                             else f'Facebook ไม่ให้อ่านพรีวิวของไลฟ์นี้ (ตอบ {e.code})')
        except (OSError, http.client.HTTPException) as e:
            raise BadRequest(f'ดึงพรีวิวจาก Facebook ไม่ได้ ({type(e).__name__})')


def save_fbapi_dest(stage, did, name, body):
    """A destination that makes its own live video on the connected Page: no server, no key here."""
    try:
        connected = bool(fb_file())
    except (OSError, ValueError) as e:
        raise ClipError(f'อ่านไฟล์ facebook-api ไม่ได้ ({type(e).__name__})')
    if not connected:
        raise BadRequest('ยังไม่ได้เชื่อมเพจ Facebook กับเซิร์ฟเวอร์ ใช้ปลายทางแบบใส่ Stream key แทน')
    privacy = str(body.get('privacy') or 'unpublished')
    if privacy not in fb_privacies():
        raise BadRequest('การมองเห็นต้องเป็น ' + ' หรือ '.join(fb_privacies())
                         + ('' if FB_PUBLIC else ' (สาธารณะเปิดได้เฉพาะเมื่อผู้ดูแลตั้ง FACEBOOK_API_PUBLIC=1 บนเซิร์ฟเวอร์)'))
    title = re.sub(r'[<>\x00-\x1f\x7f]', '', str(body.get('title') or '')).strip()[:100]
    page = None
    if not did:
        try:
            page = (fb_page(), FB_PAGE.get('name'))     # outside the lock: a network call
        except YTError as e:
            raise ClipError(f'ถามเพจ Facebook ที่เชื่อมไว้ไม่ได้ จึงยังไม่บันทึก: {e}')
    with RESTREAM_LOCK:
        dests = load_dests(stage)
        rec = next((d for d in dests if d['id'] == did), None) if did else None
        if did and not rec:
            raise BadRequest('ไม่พบปลายทางนี้ อาจถูกลบไปแล้ว')
        if rec and rec.get('kind') != 'fbapi':
            raise BadRequest('ปลายทางนี้เป็นอีกชนิดหนึ่ง เปลี่ยนชนิดไม่ได้ ลบแล้วเพิ่มใหม่')
        if rec and (stage, did) in RESTREAM_RUN:
            raise ClipError('ปลายทางนี้กำลังส่งอยู่ หยุดก่อนแล้วค่อยแก้')
        if not rec:
            if len(dests) >= RESTREAM_PER_STAGE:
                raise ClipError(f'เวทีหนึ่งมีปลายทางได้ไม่เกิน {RESTREAM_PER_STAGE} ช่อง ลบอันที่ไม่ใช้ก่อน')
            # its Page is fixed for good: every later call checks the token is still for it
            rec = {'id': uuid.uuid4().hex, 'kind': 'fbapi', 'armed': False, 'armed_at': None, 'proven': False, 'last': None,
                   'channel': page[0], 'channel_title': page[1]}
            dests.append(rec)
        rec.update(name=name, privacy=privacy, title=title)
        if 'logo' in body:
            rec['logo'] = bool(body['logo'])
        save_dests(stage, dests)
        rs_event(stage, name, f'บันทึกปลายทางแบบสร้างไลฟ์บน Facebook เอง ({privacy})')
        return dest_view(stage, rec)


# ---------- relay: pull someone else's YouTube live into a stage, by hand or on a schedule ----------
# One ffmpeg, -c copy, publishes the live into the stage RELAY_STAGE over SRT. Everything downstream is
# what a stage already gets: dvr.sh records it (clips can be cut), Restream pushes it to the platforms.
# YouTube hands a live out over HLS, valid ~6 h: as one stream, or as two (video-only H.264, audio-only
# AAC) that have to be put together again; RELAY_ASKS and relay_cmd say which, and what each costs.
# What a relay may decide alone is kept narrow, because a scheduled one runs with nobody watching:
# a tool that could not ask YouTube is never read as "no live" or "the source is over"; within one run
# only the same video is pulled again; outputs start by themselves only for one unambiguous match and
# only after the alert about it left the building; an operator's Stop on a destination stays stopped.

RELAY = DATA / 'relay'             # sources.json: what to pull, when, and what a run in progress has done
RELAY_STAGE = 'relay1'             # cloud/rtmp/mediamtx.yml lets the user "relay" publish here
RELAY_USER = 'relay'
RELAY_PUBLISH_PASS = os.environ.get('RELAY_PUBLISH_PASS', '')
SRT_PASSPHRASE = os.environ.get('SRT_PASSPHRASE', '')
RELAY_YTDLP = [sys.executable, '-m', 'yt_dlp']   # test_relay.py swaps in fakes for both tools
RELAY_FFMPEG = ['ffmpeg']
RELAY_HOSTS = ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be')
RELAY_MUXED = 'b[vcodec^=avc1][height<=1080][protocol^=m3u8]'
RELAY_FORMAT = 'bv*[vcodec^=avc1][height<=1080][protocol^=m3u8]+ba[protocol^=m3u8]/' + RELAY_MUXED
# Who YouTube is asked as, and for what, in this order (measured on the parliament channel, 2 Dec 2026):
#  - as its Android app (then its mobile site / embedded player): ONE stream, picture and sound together,
#    behind a playlist of the last 3 segments. Nothing to align, 18 MB received for 17 MB of stream.
#  - as the default clients: picture and sound as two streams, each behind a playlist of the last HOUR
#    (4 MB) that ffmpeg fetches again for every 1 s segment: it works, in sync, but receives ~40 Mbps
#    for a 3 Mbps stream (relay_weigh measures it and the operator is told). Kept only as the way
#    through if the first doors close.
RELAY_ASKS = (('android', RELAY_MUXED), ('mweb,web_embedded', RELAY_MUXED), (None, RELAY_FORMAT))
RELAY_MIN_HEIGHT = 720       # a lower rendition means YouTube held formats back: said, not sent on
RELAY_MAX_SOURCES = 8
RELAY_TIMES_MAX = 6          # start times a day for one source
RELAY_TOOL_TIMEOUT = 45
RELAY_FIND_EVERY = 60
RELAY_STALL = 30             # no bytes into the stage for this long: kill and pull again
RELAY_CONNECT = 45           # this long without a first picture: kill
RELAY_BACKOFF = (2, 5, 10, 20, 30)
RELAY_TICK = 2
RELAY_HOUR, RELAY_MINUTE = 3600, 60   # test_relay.py shrinks both
RELAY_RESOLVE_MAX = 6        # questions to YouTube about one video per 10 minutes, whatever the loop does
RELAY_REFRESH = 300          # this long before the URLs expire: fetch new ones first, then swap
RELAY_OUT_WAIT = 60          # auto-out waits this long for the stage to deliver before saying it could not start
RELAY_HEAVY = 5              # Mbps of playlist reloads above which the operator is told what the pull costs
RELAY_MISS_WINDOW = 60       # 20 segments that could not be fetched inside this many seconds: the source is gone
RELAY_FLAP, RELAY_FLAP_WINDOW = 4, 600   # this many drops inside this many seconds: the pull is not holding, said
RELAY_REPEAT_MAX = 24        # hours: a run and its repeats end this long after the first one started, at the latest
RELAY_RUN = {}               # source id -> run (RESTREAM_LOCK); at most one, there is one relay stage
RELAY_TOOLS = {}             # {'ytdlp': version or None, 'js': bool}, looked up once in the background
# routine on a healthy pull. "expired from playlists": the one-stream playlist holds 3 segments, and the first
# seconds of a pull skip one or two while the output connects (measured: none after the first 15 s)
RELAY_NOISE = ('Resumed reading at pts', 'keepalive request failed', 'Failed to open segment', 'expired from playlists',
               'Last message repeated')
ZERO_WIDTH_RE = re.compile('[\u200b-\u200d\u2060\ufeff]')   # zero-width space/joiners, word joiner, BOM


def relay_off():
    """Why the relay cannot run here, or None."""
    if not RESTREAM_PIN:
        return 'ตั้ง RESTREAM_PIN ใน .env ของเซิร์ฟเวอร์ก่อน (Relay ใช้ PIN เดียวกับ Restream)'
    if not RELAY_PUBLISH_PASS or not SRT_PASSPHRASE:
        return ('Relay ใช้ได้เฉพาะชุดคลาวด์ที่รันด้วย docker-compose.rtmp.yml (ไฟล์เดียวที่ส่ง RELAY_PUBLISH_PASS ให้ web) '
                'และต้องมี RELAY_PUBLISH_PASS กับ SRT_PASSPHRASE ใน .env ของเซิร์ฟเวอร์นั้น')
    if not re.fullmatch(r'[A-Za-z0-9._~-]+', RELAY_PUBLISH_PASS + SRT_PASSPHRASE):
        return 'RELAY_PUBLISH_PASS และ SRT_PASSPHRASE ต้องเป็นตัวอักษรอังกฤษ ตัวเลข หรือ . _ ~ - เท่านั้น (ใช้ใน SRT streamid)'
    return None


def relay_gap():
    """How long a relay that had a picture may be without one. Shorter than the window in which a
    Restream push waits for a silent stage, so the relay ends first and says the true reason."""
    return max(RECONNECT_MIN * 60 - 90, RECONNECT_MIN * 30)


def relay_norm(text):
    """Titles and keywords compared the way a person reads them: Thai pasted from a CMS carries
    zero-width characters, and the same vowel can be typed in two orders."""
    return ZERO_WIDTH_RE.sub('', unicodedata.normalize('NFC', str(text or ''))).casefold()


# The day a live is about, as the parliament channel writes it in the title: "| 8 ธ.ค. 69", "| 26 พฤศจิกายน 2569".
TH_MONTHS = ('มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน', 'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม',
             'พฤศจิกายน', 'ธันวาคม')
TH_MON_ABBR = ('ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.')
TH_DATE_RE = re.compile(r'(\d{1,2})\s*(' + '|'.join(sorted(TH_MONTHS, key=len, reverse=True))
                        + '|' + '|'.join(re.escape(m).replace(r'\.', r'\.?') for m in TH_MON_ABBR) + r')\s*(\d{4}|\d{2})(?!\d)')
RELAY_FOLLOW_EVERY = 15     # s between searches while following: the outputs wait for the stage only 10 min


def relay_title_date(title):
    """'D M YY' of the first Thai date in a title (month as its number, year's last two digits), or None."""
    m = TH_DATE_RE.search(relay_norm(title))
    if not m:
        return None
    word = m[2].replace('.', '')
    month = next((i for i, (full, abbr) in enumerate(zip(TH_MONTHS, TH_MON_ABBR), 1)
                  if word == full or word == abbr.replace('.', '')), None)
    return f'{int(m[1])} {month} {int(m[3]) % 100:02d}' if month else None


def relay_follow_ok(follow, video, now):
    """A live found while following the one that ended: never that one again, and the same day - the date in its
    title when the ended one had a date in its own, else found on the same calendar day (Bangkok)."""
    if follow.get('exclude') and video['id'] == follow['exclude']:
        return False
    if follow.get('date'):
        return relay_title_date(video.get('title')) == follow['date']
    return relay_today(now) == follow.get('day')


def relay_url(url):
    """('channel', its URL) or ('video', its id). YouTube only: yt-dlp fetches whatever it is handed."""
    u = urlparse(str(url or '').strip())
    if u.scheme != 'https' or (u.hostname or '') not in RELAY_HOSTS:
        raise BadRequest('ลิงก์ต้นทางต้องเป็น https://www.youtube.com/… (ลิงก์ช่อง หรือลิงก์ไลฟ์หนึ่งรายการ)')
    path = u.path.rstrip('/')
    if u.hostname == 'youtu.be':
        vid = path.lstrip('/')
    elif path == '/watch':
        vid = (parse_qs(u.query).get('v') or [''])[0]
    elif path.startswith('/live/'):
        vid = path.split('/')[2]
    else:
        m = re.fullmatch(r'/(@[\w.%-]+|channel/UC[\w-]{22}|c/[\w.%-]+|user/[\w.%-]+)(/(streams|live|videos|featured))?', path)
        if not m:
            raise BadRequest('ไม่รู้จักลิงก์นี้ ใส่ลิงก์ช่อง เช่น https://www.youtube.com/@TPchannel10 หรือลิงก์ไลฟ์ …/watch?v=…')
        return 'channel', f'https://www.youtube.com/{m[1]}'
    if not re.fullmatch(r'[\w-]{11}', vid):
        raise BadRequest('ลิงก์ไลฟ์นี้ไม่มีรหัสวิดีโอที่ถูกต้อง')
    return 'video', vid


def relay_tool(args, run=None, clients=None):
    """One yt-dlp call: (exit code or None when it did not finish, stdout, its last error line).
    The process is kept on the run while it works, so Stop does not wait for it.
    lang=th: the titles as the channel wrote them (YouTube translates them otherwise), for the keywords."""
    if run is not None and run['stop'].is_set():
        return None, '', 'หยุดแล้ว'          # Stop was pressed: no new question goes out
    try:
        who = 'youtube:lang=th' + (f';player_client={clients}' if clients else '')
        proc = subprocess.Popen(RELAY_YTDLP + ['--no-warnings', '--extractor-args', who, *args],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors='replace')
    except OSError as e:
        return 127, '', f'เรียก yt-dlp ไม่ได้ ({type(e).__name__})'
    if run is not None:
        run['tool'] = proc
        if run['stop'].is_set():            # pressed between the check above and this line
            proc.kill()
    try:
        out, err = proc.communicate(timeout=RELAY_TOOL_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return None, '', f'yt-dlp ไม่ตอบใน {RELAY_TOOL_TIMEOUT:g} วินาที'
    finally:
        if run is not None:
            run['tool'] = None
    lines = [x.strip() for x in err.splitlines() if x.strip()]
    last = next((x for x in reversed(lines) if x.startswith('ERROR')), lines[-1] if lines else '')
    return proc.returncode, out, redact(last)[:300]


def relay_find(src, run=None):
    """Which live on the source matches: ('found', [{id, title}]) | ('none', {live: titles seen}) |
    ('unknown', why). Three answers, like sample_stages: a tool that failed, or a page YouTube
    rendered differently, is never "no live"."""
    kind, target = relay_url(src['url'])
    if kind == 'video':
        return 'found', [{'id': target, 'title': None}]
    fmt = '%(id)s\t%(live_status)s\t%(title)s'
    rc, out, err = relay_tool(['--flat-playlist', '--playlist-end', '20', '--print', fmt, target + '/streams'], run)
    rows = [x.split('\t', 2) for x in out.splitlines() if x.count('\t') >= 2]
    if rc != 0 or not rows:
        return 'unknown', err or ('YouTube ไม่ส่งรายการไลฟ์ของช่องนี้มา' if rc == 0 else f'yt-dlp จบด้วยรหัส {rc}')
    live = [{'id': r[0], 'title': r[2]} for r in rows if r[1] == 'is_live' and re.fullmatch(r'[\w-]{11}', r[0])]
    if not live:
        # Asked in Thai (relay_tool: the titles must be the channel's own words, YouTube translates them
        # otherwise), the list marks only what is live NOW; ended and upcoming rows carry no status at all
        # (measured 2 Dec 2026). So "no row is live" cannot be told from "the list stopped marking lives".
        # The channel's own /live page is the second opinion: it names the live it shows, or says in so
        # many words that the channel is not live. Anything else is "could not ask".
        rc, out, err = relay_tool(['--no-playlist', '--ignore-no-formats-error', '--print', fmt, target + '/live'], run)
        row = next((x.split('\t', 2) for x in reversed(out.splitlines()) if x.count('\t') >= 2), None)
        if rc == 0 and row and row[1] == 'is_live' and re.fullmatch(r'[\w-]{11}', row[0]):
            live = [{'id': row[0], 'title': row[2]}]     # the list missed it
        elif not ((rc == 0 and row and row[1] in ('is_upcoming', 'was_live', 'post_live', 'not_live'))
                  or (rc not in (0, None) and 'is not currently live' in err)):
            return 'unknown', err or 'YouTube ไม่บอกว่าช่องนี้กำลังสดอยู่หรือไม่ (หน้าเว็บอาจเปลี่ยนรูปแบบ ต้องอัปเดต yt-dlp)'
    keys = [relay_norm(k) for k in src.get('keywords') or []]
    hit = [v for v in live if not keys or any(k in relay_norm(v['title']) for k in keys)]
    follow = (run or {}).get('follow')
    if follow:
        hit = [v for v in hit if relay_follow_ok(follow, v, time.time())]
        if len(hit) > 1:
            # the outputs are on air and send whatever reaches the stage: with two candidates, nobody picks for them
            return 'none', {'live': [v['title'] for v in live], 'many': True,
                            'why': f'พบไลฟ์ใหม่ที่ตรงหัวข้อและวันเดียวกัน {len(hit)} รายการ ไม่รู้ว่าอันไหน จึงไม่ดึงเอง '
                                   '(กดหยุดแล้วตั้งลิงก์ไลฟ์ที่ต้องการเอง หรือเพิ่มคีย์เวิร์ดให้แคบลง)'}
        if not hit:
            when = f'วันที่ {follow["date"]}' if follow.get('date') else 'วันเดียวกัน'
            return 'none', {'live': [v['title'] for v in live],
                            'why': f'ไลฟ์ต้นทางจบ กำลังค้นไลฟ์ใหม่ของช่อง หัวข้อเดียวกัน ({", ".join(src.get("keywords") or [])}) {when}'}
    return ('found', hit) if hit else ('none', {'live': [v['title'] for v in live]})


def relay_resolve(vid, run=None):
    """The stream URLs of one live: ('ok', info) | ('notlive', text) | ('unknown', why)."""
    url = f'https://www.youtube.com/watch?v={vid}'
    info = err = rc = None
    # the door that answered last time is asked first: when the first ones are shut for this server, a
    # re-pull costs one question, not four
    first = (run or {}).get('door') or 0
    for n, door in enumerate([first] + [i for i in range(len(RELAY_ASKS)) if i != first]):
        clients, fmt = RELAY_ASKS[door]
        rc, out, why = relay_tool(['-j', '--no-playlist', '-f', fmt, url], run, clients)
        if rc == 0:
            try:
                info = json.loads(out)
            except ValueError:
                return 'unknown', 'อ่านคำตอบของ yt-dlp ไม่ได้'
            if run is not None:
                run['door'] = door
            break
        err = err or why
        if n == 0:
            # No usable format, or no such video. Before any other door is tried: what state is it in?
            # So "ended" and "could not ask" stay two different answers, and a live that is over costs
            # two questions, not four.
            rc2, out2, err2 = relay_tool(['--no-playlist', '--ignore-no-formats-error', '--print', '%(live_status)s', url], run)
            state = out2.strip().splitlines()[-1].strip() if rc2 == 0 and out2.strip() else None
            if state in ('was_live', 'post_live', 'not_live'):
                return 'notlive', 'ไลฟ์ต้นทางจบแล้ว'
            if state == 'is_upcoming':
                return 'notlive', 'ไลฟ์ต้นทางยังไม่เริ่ม'
            if state != 'is_live':
                return 'unknown', err or err2 or f'yt-dlp จบด้วยรหัส {rc}'
    if info is None:
        return 'unknown', err or f'yt-dlp จบด้วยรหัส {rc}'
    state = info.get('live_status')
    if not (info.get('is_live') or state == 'is_live'):
        if state == 'is_upcoming':
            return 'notlive', 'ไลฟ์ต้นทางยังไม่เริ่ม'
        if state in ('was_live', 'post_live', 'not_live') or info.get('is_live') is False:
            return 'notlive', 'ไลฟ์ต้นทางจบแล้ว'
        return 'unknown', 'yt-dlp ไม่บอกว่ารายการนี้ยังสดอยู่หรือไม่'
    fs = info.get('requested_formats') or [info]
    v, urls = fs[0], [str(f.get('url') or '') for f in fs]
    if len(fs) > 2 or not str(v.get('vcodec') or '').startswith('avc1') \
            or not all(str(f.get('protocol') or '').startswith('m3u8') for f in fs):
        return 'unknown', f'YouTube ให้รูปแบบที่ส่งต่อไม่ได้ ({v.get("vcodec")}, {v.get("protocol")}, {len(fs)} สาย)'
    for u in urls:
        p = urlparse(u)
        if p.scheme != 'https' or not (p.hostname or '').endswith(('.googlevideo.com', '.youtube.com')):
            return 'unknown', 'yt-dlp คืนที่อยู่ที่ไม่ใช่ของ YouTube จึงไม่ดึง'
    if (v.get('height') or 0) < RELAY_MIN_HEIGHT:
        return 'unknown', f'YouTube ให้ภาพมาแค่ {v.get("height")}p ต่ำกว่า {RELAY_MIN_HEIGHT}p จึงไม่ส่งต่อ'
    if len(fs) == 1 and str(v.get('acodec') or 'none') == 'none':
        return 'unknown', 'YouTube ให้มาแต่ภาพ ไม่มีเสียง จึงไม่ส่งต่อ'
    exp = [int(m[1]) for m in (re.search(r'/expire/(\d{10})/', u) for u in urls) if m]
    extra = relay_weigh(urls)
    note = (f'รายการไฟล์ของไลฟ์นี้ยาวมาก ตัวดึงจะรับข้อมูลเพิ่มราว {extra:.0f} Mbps นอกเหนือจากตัวภาพ ตลอดเวลาที่ดึง'
            if extra and extra >= RELAY_HEAVY else
            'ชั่งขนาดรายการไฟล์ของไลฟ์นี้ไม่ได้ และ YouTube ให้สัญญาณแบบสองสาย: ตัวดึงอาจรับข้อมูลมากกว่าบิตเรตของภาพหลายเท่า'
            if extra is None and len(urls) > 1 else None)
    return 'ok', {'urls': urls, 'title': info.get('title'), 'channel': info.get('channel'), 'height': v.get('height'),
                  'fps': v.get('fps'), 'kbps': round(v.get('tbr') or 0) or None, 'expire': min(exp) if exp else None,
                  'note': note}


def relay_weigh(urls):
    """Megabits per second that the playlists alone will cost. ffmpeg fetches a live playlist again for
    every segment, and one that lists the last hour in 1 s segments is 4 MB: 40 Mbps received for a
    3 Mbps stream (measured). Weighed, not guessed from the URL: a playlist marked DVR can be a small one
    (also measured). None = could not tell; that is never a reason not to pull."""
    total = 0.0
    try:
        for u in urls:
            with urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': 'live-clip-relay/1'}), timeout=8) as r:
                body = r.read(16 << 20)
            every = re.search(rb'#EXT-X-TARGETDURATION:(\d+)', body)
            total += len(body) * 8 / 1e6 / max(int(every[1]) if every else 1, 1)
    except Exception:  # noqa: BLE001
        return None
    return total


def relay_locate(src, run=None):
    """Find and resolve in one step, for the run AND for the "ลองค้น" button, so the preview and the
    real thing cannot disagree: ('ok', (video, info, matches)) | ('none', {live, why}) | ('unknown', why)."""
    kind, data = relay_find(src, run)
    if kind != 'found':
        return kind, data
    kind, info = relay_resolve(data[0]['id'], run)
    if kind == 'ok':
        return 'ok', ({'id': data[0]['id'], 'title': data[0]['title'] or info.get('title')}, info, len(data))
    return ('none', {'live': [], 'why': info}) if kind == 'notlive' else ('unknown', info)


def load_sources():
    try:
        return json.loads((RELAY / 'sources.json').read_text())
    except FileNotFoundError:
        return []   # a corrupt file raises instead: loud, never "nothing scheduled"


def save_sources(items):
    RELAY.mkdir(parents=True, exist_ok=True)
    tmp = RELAY / 'sources.tmp'
    tmp.write_text(json.dumps(items, ensure_ascii=False))
    tmp.replace(RELAY / 'sources.json')


def get_source(sid):
    return next((s for s in load_sources() if s['id'] == sid), None)


def set_source(sid, **fields):
    """Like set_dest: the file is the only copy, three writers (the page, the schedule, a run) change
    one record each, under the lock, so nobody writes back another's older state."""
    with RESTREAM_LOCK:
        items = load_sources()
        for s in items:
            if s['id'] == sid:
                s.update(fields)
                save_sources(items)
                return s
    return None


def relay_unwarn(sid):
    """A new start, an edit or a delete: what the yellow bar said about this source's last run is over."""
    for k in ('relay', 'relayask', 'relayout', 'relayflap'):
        set_warning(f'{k}:{sid}', None)


def relay_alarm(sid, msg):
    """Something about this source that someone must hear: it stands in the yellow bar until the next
    start or edit, and it is sent now - as a new alert, not held back because the same key went out in
    the last 10 minutes (a second failure soon after the first)."""
    key = f'relay:{sid}'
    with LOCK:
        WARNINGS.pop(key, None)         # a new appearance...
        NOTIFY_SENT.pop(key, None)      # ...that no earlier alert of this key holds back
    set_warning(key, msg)               # sent by the bar's own alert: retried until it is delivered


def relay_event(text):
    rs_event(RELAY_STAGE, 'Relay', text)   # one timeline with the stage's Restream events


def relay_times(src):
    """The start times of a source's schedule as 'HH:MM', in order. One source may have several a day."""
    at = src.get('at') or []
    return sorted({at} if isinstance(at, str) else set(at))


def relay_today(now):
    return datetime.fromtimestamp(now, BKK).strftime('%Y-%m-%d')


def relay_slot(src, now):
    """The round whose search window `now` falls in: (start, end, key), or None. The windows of one
    source never overlap (save_relay_source), so there is at most one. key = 'YYYY-MM-DD HH:MM' of the
    round's start: what last_fired and skipped remember, so each round of a day fires once."""
    d = datetime.fromtimestamp(now, BKK)
    if d.weekday() not in (src.get('days') or []):
        return None
    wait = src.get('wait_minutes', 120) * 60
    for hhmm in relay_times(src):
        h, m = map(int, hhmm.split(':'))
        start = d.replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
        if start <= now < start + wait:
            return start, start + wait, f'{d:%Y-%m-%d} {hhmm}'
    return None


def relay_due(src, now):
    """The key of the round that should start now, or None."""
    slot = relay_slot(src, now)
    # a day without a time (how a round was remembered before a source could have several) = that day is spent
    return slot[2] if slot and src.get('last_fired') not in (slot[2], slot[2][:10]) else None


def relay_next(src, now):
    """When the schedule starts next (epoch), computed here so the page cannot read the days differently."""
    times, days = relay_times(src), src.get('days') or []
    wait = src.get('wait_minutes', 120) * 60
    for add in range(8 if times and days else 0):
        day = datetime.fromtimestamp(now, BKK) + timedelta(days=add)
        if day.weekday() not in days:
            continue
        for hhmm in times:
            h, m = map(int, hhmm.split(':'))
            t = day.replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
            # ahead of now, or open right now and not started yet: never a round relay_due would refuse
            if t > now or (now < t + wait and src.get('last_fired') not in (f'{day:%Y-%m-%d} {hhmm}', f'{day:%Y-%m-%d}')):
                return t
    return None


def source_view(src, now=None):
    now = now or time.time()
    v = {k: src.get(k) for k in ('id', 'name', 'url', 'keywords', 'at', 'days', 'wait_minutes', 'max_hours',
                                 'repeat', 'follow', 'out', 'last_fired', 'last', 'pasted')}
    v.update(status='idle', text=None, since=None, video=None, kbps=None, held=None, out_text=None,
             deadline=None, by=None, run_out=None, fired_at=None, note=None, at=relay_times(src), next=relay_next(src, now))
    run = RELAY_RUN.get(src['id'])
    if run:
        status, text = run['status'], run['text']
        idle = now - run['advance_at'] if run['advance_at'] else None
        if status == 'pulling' and idle is not None and idle > RESTREAM_FRESH:
            status, text = 'stalled', f'ไม่มีภาพเข้ามาจากต้นทาง {idle:.0f} วินาทีแล้ว'
        v.update(status=status, text=text, since=run['since'], video=run['video'], held=run['held'],
                 kbps=run['kbps'] if status == 'pulling' else None, out_text=run['out_text'],
                 deadline=run['deadline'], by=run['by'], run_out=list(run['out'] or run.get('carried') or []), fired_at=run['fired_at'],
                 note=run.get('note'))
    elif src.get('running'):
        # the file says running but no thread is: its end could not be written
        v.update(status='failed', text='ตัวดึงหยุดไปโดยไม่ได้บันทึกสาเหตุ ดู log ของ web แล้วกดเริ่มใหม่')
    return v


def relay_state(now):
    off, error = relay_off(), None
    try:
        with RESTREAM_LOCK:
            sources = [source_view(s, now) for s in load_sources()]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        # never "nothing saved": say so, and keep the row (and Stop button) of what is running
        error = f'อ่านรายการดึงสัญญาณ (Relay) ไม่ได้: {type(e).__name__}: {e}'
        with RESTREAM_LOCK:
            sources = [source_view(r['src'], now) for r in RELAY_RUN.values()]
    sync_warnings('relayfile', {'relayfile': error} if error else {})
    with RESTREAM_LOCK:
        used = len(RESTREAM_RUN) + len(REPLAY_RUN)
    return {'enabled': not off, 'why_off': off, 'stage': RELAY_STAGE, 'notify': bool(NOTIFY_WEBHOOK),
            'max_sources': RELAY_MAX_SOURCES, 'slots': {'used': used, 'max': RESTREAM_MAX},
            'tools': dict(RELAY_TOOLS), 'sources': sources, 'error': error}


def _relay_num(value, default, lo, hi, what):
    try:
        x = float(default if value in (None, '') else value)
    except (TypeError, ValueError):
        raise BadRequest(f'{what} ต้องเป็นตัวเลข')
    if not lo <= x <= hi:
        raise BadRequest(f'{what} ต้องอยู่ระหว่าง {lo:g} ถึง {hi:g}')
    return x


def save_relay_source(body, now=None):
    name = re.sub(r'[\x00-\x1f\x7f]', '', str(body.get('name') or '')).strip()[:60]
    if not name:
        raise BadRequest('ตั้งชื่อรายการ เช่น ประชุมสภา (TPchannel)')
    kind, target = relay_url(body.get('url'))
    url = target if kind == 'channel' else f'https://www.youtube.com/watch?v={target}'
    kws = body.get('keywords') or []
    if isinstance(kws, str):
        kws = re.split(r'[,\n]', kws)
    if not isinstance(kws, list):
        raise BadRequest('คีย์เวิร์ดต้องเป็นรายการคำ')
    kws = [k for k in (re.sub(r'[\x00-\x1f\x7f]', '', ZERO_WIDTH_RE.sub('', unicodedata.normalize('NFC', str(k)))).strip()[:60]
                       for k in kws) if k][:8]
    at = body.get('at') or []           # one time, or several a day: '08:00', '08:00, 13:00', ['08:00', '13:00']
    if isinstance(at, str):
        at = re.split(r'[,\s]+', at)
    if not isinstance(at, list):
        raise BadRequest('เวลาเริ่มต้องเป็นแบบ HH:MM เช่น 08:00')
    at = sorted({str(t).strip() for t in at if str(t).strip()})
    if any(not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', t) for t in at):
        raise BadRequest('เวลาเริ่มต้องเป็นแบบ HH:MM เช่น 08:00 (หลายเวลาคั่นด้วย ,)')
    if len(at) > RELAY_TIMES_MAX:
        raise BadRequest(f'ตั้งได้ไม่เกิน {RELAY_TIMES_MAX} เวลาต่อรายการ')
    days = sorted({int(d) for d in body.get('days') or [] if str(d).isdigit() and int(d) <= 6}) if at else []
    if at and not days:
        raise BadRequest('เลือกวันที่จะให้เริ่มเองอย่างน้อยหนึ่งวัน')
    wait = _relay_num(body.get('wait_minutes'), 120, 5, 600, 'ช่วงที่รอค้นหา (นาที)')
    max_hours = _relay_num(body.get('max_hours'), 8, 0.5, 12, 'ดึงนานสุด (ชม.)')
    mins = [int(t[:2]) * 60 + int(t[3:]) for t in at]
    if at and mins[-1] + wait >= 24 * 60:
        raise BadRequest('เวลาเริ่ม (รอบสุดท้ายของวัน) + ช่วงที่รอค้นหา ต้องจบก่อนเที่ยงคืน')
    if any(b - a < wait for a, b in zip(mins, mins[1:])):
        # two searches of one source never run over each other: at any moment at most one round is open
        raise BadRequest(f'เวลาเริ่มแต่ละรอบต้องห่างกันอย่างน้อยเท่าช่วงที่รอค้นหา ({wait:g} นาที) หรือลดช่วงที่รอค้นหาลง')
    follow = bool(body.get('follow'))
    if follow and kind != 'channel':
        raise BadRequest('"ตามไลฟ์ใหม่เมื่อต้นทางจบ" ใช้ได้กับลิงก์ช่องเท่านั้น (ลิงก์ไลฟ์รายการเดียวไม่มีไลฟ์ใหม่ให้ตาม)')
    if follow and not kws:
        raise BadRequest('"ตามไลฟ์ใหม่เมื่อต้นทางจบ" ต้องมีคีย์เวิร์ดอย่างน้อยหนึ่งคำ ไม่อย่างนั้นไลฟ์อะไรก็ตามของช่องนี้จะถูกดึงต่อ')
    out = body.get('out') or []
    if not isinstance(out, list) or not all(isinstance(i, str) and CLIP_ID_RE.match(i) for i in out):
        raise BadRequest('รายการปลายทางที่จะส่งออกเองไม่ถูกต้อง')
    with RESTREAM_LOCK:
        dests = {d['id']: d for d in load_dests(RELAY_STAGE)}
    for i in out:
        if i not in dests or not (dests[i].get('key') or dests[i].get('kind') in API_KINDS):
            raise BadRequest(f'ปลายทางที่เลือกให้ส่งออกเองไม่มีแล้ว หรือยังไม่มี Stream key (เวที {RELAY_STAGE}) เลือกใหม่')
    if out and at:
        # a round that starts by itself and goes out by itself, with nobody watching: the narrow case
        if kind == 'channel' and not kws:
            raise BadRequest('ตั้งเวลา + ส่งออกเอง ต้องมีคีย์เวิร์ดอย่างน้อยหนึ่งคำ ไม่อย่างนั้นไลฟ์อะไรก็ตามของช่องนี้จะออกช่องเราเอง')
        if not NOTIFY_WEBHOOK:
            raise BadRequest('ตั้งเวลา + ส่งออกเอง ต้องตั้ง NOTIFY_WEBHOOK บนเซิร์ฟเวอร์ก่อน: รอบที่เริ่มเองตอนไม่มีคนดู ต้องแจ้งเตือนออกนอกหน้าเว็บได้')
        if not notify_send(f'ทดสอบแจ้งเตือน: บันทึกตารางดึงสัญญาณ "{name}" เวลา {", ".join(at)} น. แบบส่งออกเอง'):
            raise ClipError('ส่งข้อความทดสอบไปที่ NOTIFY_WEBHOOK ไม่ได้ จึงยังไม่บันทึกตารางที่ส่งออกเอง ตรวจ webhook ก่อน')
    now = now or time.time()
    with RESTREAM_LOCK:
        items, sid = load_sources(), body.get('id') or None
        rec = next((s for s in items if s['id'] == sid), None) if sid else None
        if sid and not rec:
            raise BadRequest('ไม่พบรายการนี้ อาจถูกลบไปแล้ว')
        if rec and sid in RELAY_RUN:
            raise ClipError('รายการนี้กำลังดึงอยู่ หยุดก่อนแล้วค่อยแก้')
        if not rec:
            if len(items) >= RELAY_MAX_SOURCES:
                raise ClipError(f'บันทึกได้ไม่เกิน {RELAY_MAX_SOURCES} รายการ ลบอันที่ไม่ใช้ก่อน')
            rec = {'id': uuid.uuid4().hex, 'last_fired': None, 'skipped': None, 'running': None, 'out_started': [], 'last': None}
            items.append(rec)
        rec.update(name=name, url=url, keywords=kws, at=at, days=days, wait_minutes=wait, max_hours=max_hours,
                   repeat=bool(body.get('repeat')), follow=follow, out=out)
        note, key = None, relay_due(rec, now)
        if key:
            # The schedule fires on reaching a time, never because a form was saved inside the window.
            # Only this round is spent: a time still ahead (today too) starts by itself.
            rec['last_fired'] = key
            note = f'รอบ {key[11:]} น. ของวันนี้เลยเวลาเริ่มมาแล้ว จึงไม่เริ่มเอง ถ้าต้องการรอบนี้ให้กด "เริ่มดึง"'
        save_sources(items)
        relay_event(f'บันทึกรายการ "{name}"' + (f' เริ่มเอง {", ".join(at)} น.' if at else '') + (f' ส่งออกเอง {len(out)} ช่อง' if out else ''))
        relay_unwarn(rec['id'])
        return {**source_view(rec, now), 'note': note}


def delete_relay_source(sid):
    with RESTREAM_LOCK:
        if sid in RELAY_RUN:
            raise ClipError('รายการนี้กำลังดึงอยู่ หยุดก่อนแล้วค่อยลบ')
        items = load_sources()
        gone = [s for s in items if s['id'] == sid]
        if not gone:
            raise BadRequest('ไม่พบรายการนี้ อาจถูกลบไปแล้ว')
        save_sources([s for s in items if s['id'] != sid])
        relay_event(f'ลบรายการ "{gone[0].get("name")}"')
    relay_unwarn(sid)


def relay_try(sid):
    """The "ลองค้น" button: what a run would take right now. Starts nothing."""
    src = get_source(sid)
    if not src:
        raise BadRequest('ไม่พบรายการนี้ อาจถูกลบไปแล้ว')
    kind, data = relay_locate(src)
    if kind == 'ok':
        video, info, n = data
        return {'found': True, 'title': video['title'], 'url': f'https://www.youtube.com/watch?v={video["id"]}',
                'height': info['height'], 'fps': info['fps'], 'kbps': info['kbps'], 'matches': n, 'note': info.get('note'),
                'expires_min': round((info['expire'] - time.time()) / 60) if info['expire'] else None}
    if kind == 'none':
        return {'found': False, 'unknown': False, 'live': data.get('live') or [], 'text': data.get('why')}
    return {'found': False, 'unknown': True, 'text': data}


def relay_keep(run, **fields):
    """Keep a run's progress on its source, for a restart. Never after Stop: Stop already wrote the end."""
    try:
        with RESTREAM_LOCK:
            cur = (get_source(run['id']) or {}).get('running')
            if cur is not None and not run['stop'].is_set():
                set_source(run['id'], running={**cur, **fields})
    except (OSError, ValueError):
        log.exception('relay %s: could not save its progress (a restart would not resume it)', run['id'][:8])


def relay_status(run, status, text=None):
    if run['status'] != status:
        run['since'] = time.time()
        if status in ('pulling', 'reconnecting'):
            relay_event({'pulling': 'ภาพจากต้นทางเข้าเวทีแล้ว', 'reconnecting': 'สัญญาณที่ดึงหลุด: '}[status]
                        + ((text or '') if status == 'reconnecting' else ''))
    run.update(status=status, text=text)


def start_relay(sid, by='user', auto=True, chain=None, out=None, origin=None, resume=None, day=None, follow=None, keep_out=None,
                found=None):
    """Admit one run. One relay stage, so one relay at a time. What the run is, is written to the
    source BEFORE its thread starts: a round that could not be saved does not run."""
    off = relay_off()
    if off:
        raise ClipError('Relay ปิดอยู่: ' + off)
    now = time.time()
    with RESTREAM_LOCK:
        src = get_source(sid)
        if not src:
            raise BadRequest('ไม่พบรายการนี้ อาจถูกลบไปแล้ว')
        if RELAY_RUN:
            other = next(iter(RELAY_RUN.values()))
            raise ClipError(f'กำลังดึง "{other["name"]}" อยู่ ดึงได้ทีละรายการ หยุดอันนั้นก่อน')
        state = resume or {'by': by, 'origin': origin or by, 'fired_at': now, 'chain': chain or now,
                           'picture_at': None, 'deadline': None,
                           'video': None, 'out': list(src.get('out') or []) if out is None and auto else list(out or []),
                           'follow': follow, 'carried': list(keep_out or [])}
        fields = {'running': state, 'last': None}
        if not resume:
            fields['out_started'] = list(keep_out or [])   # a follow round goes on with the outputs already on air
        if by == 'schedule':
            fields['last_fired'] = day or relay_due(src, now) or relay_today(now)   # the round the schedule saw, in the same save as the run
        src = set_source(sid, **fields)
        run = RELAY_RUN[sid] = {
            'id': sid, 'name': src.get('name'), 'src': src, 'stop': threading.Event(), 'reason': None,
            'proc': None, 'tool': None, 'status': 'searching', 'text': None, 'since': now, 'video': state.get('video'),
            'kbps': None, 'bytes': 0, 'sent': 0.0, 'rate': None, 'advance_at': None, 'spawned': None, 'killed': None,
            'held': None, 'out_text': None, 'out': list(state.get('out') or []), 'by': state['by'],
            'origin': state.get('origin') or state['by'],
            'fired_at': state['fired_at'], 'chain': state['chain'], 'picture_at': state.get('picture_at'),
            'deadline': state.get('deadline'), 'resumed': bool(resume and resume.get('picture_at')),
            'next_info': None, 'refreshing': False, 'noise': 0, 'done': False, 'door': 0, 'note': None, 'drop_at': None,
            'follow': state.get('follow'), 'carried': list(keep_out or state.get('carried') or []), 'proven': False,
            'found': found}
        relay_unwarn(sid)
        if run['resumed'] and run['out'] and not src.get('out_started'):
            # the restart fell between the first picture and the outputs (or the run was held): said, not skipped
            run['held'] = ('แอปเริ่มใหม่กลางรอบ และรอบนี้ยังไม่ได้ส่งออก จะไม่ส่งออกให้เองแล้ว '
                           'กด "เริ่มส่ง" ที่การ์ด Restream ถ้าต้องการ')
            set_warning(f'relayout:{sid}', f'Relay "{src.get("name")}": {run["held"]}')
        relay_event({'user': 'กดเริ่มดึง', 'schedule': 'เริ่มตามตารางเวลา', 'repeat': 'ครบเวลาแล้วดึงใหม่',
                     'follow': 'ไลฟ์ต้นทางจบ ค้นไลฟ์ใหม่หัวข้อเดียวกัน วันเดียวกัน แล้วดึงต่อ'}.get(state['by'], 'เริ่มดึง') + f' "{src.get("name")}"' + (' (ต่อจากก่อนแอปเริ่มใหม่)' if resume else ''))
        try:
            threading.Thread(target=run_relay, args=(sid,), daemon=True, name=f'relay-{sid[:8]}').start()
        except BaseException:
            RELAY_RUN.pop(sid, None)
            set_source(sid, running=None, last={'status': 'failed', 'text': 'เริ่มตัวดึงไม่ได้ ดู log ของ web', 'at': now})
            raise
        return source_view(src, now)


RELAY_LINKING = threading.Lock()   # one pasted link at a time
RELAY_LET_GO = 20                  # s for the old pull's thread to end (it may sit in a question to YouTube)


def relay_link(body):
    """The /live page's one box: pull THIS link now, whatever is being pulled. The link is looked up first, so a dead
    one never costs the picture that is on. Outputs stay as they are: they wait for the stage and go on with the new
    picture, the viewers keep their link."""
    url = str(body.get('url') or '')
    relay_url(url)                                  # an odd link is refused before anything is asked
    off = relay_off()
    if off:
        raise ClipError('ดึงไลฟ์ไม่ได้ตอนนี้: ' + off)
    if not RELAY_LINKING.acquire(blocking=False):
        raise ClipError('กำลังเปลี่ยนลิงก์อยู่ รอสักครู่')
    try:
        kind, data = relay_locate({'url': url, 'keywords': []})
        if kind == 'unknown':
            raise ClipError(f'ถาม YouTube ไม่ได้ ลองใหม่อีกครั้ง ({data})')
        if kind == 'none':
            raise ClipError(data.get('why') or 'ช่องนี้ไม่มีไลฟ์อยู่ตอนนี้')
        video, _, n = data
        if n > 1:
            raise ClipError(f'ช่องนี้ไลฟ์อยู่ {n} รายการพร้อมกัน เปิดไลฟ์ที่ต้องการแล้ววางลิงก์ของไลฟ์นั้นแทน')
        keep = []
        with RESTREAM_LOCK:
            items, run = load_sources(), next(iter(RELAY_RUN.values()), None)
            mine = next((s for s in items if s.get('pasted')), None)
            if not mine and len(items) >= RELAY_MAX_SOURCES:    # said while the old picture is still on
                raise ClipError(f'รายการดึงเต็มแล้ว ({RELAY_MAX_SOURCES} รายการ) ลบอันที่ไม่ใช้ในหน้าตั้งค่าละเอียดก่อน')
            if run and (run.get('video') or {}).get('id') == video['id'] and not run['stop'].is_set():
                return {'ok': True, 'title': video['title'], 'same': True}
            if run:
                old = get_source(run['id']) or {}
                keep = [i for i in old.get('out_started') or [] if (RELAY_STAGE, i) in RESTREAM_RUN]
                set_source(run['id'], out_started=[])           # handed to the new pull: this stop leaves them on
                stop_relay(run['id'], 'เปลี่ยนไปดึงลิงก์ใหม่')
        until = time.time() + RELAY_LET_GO
        while run and RELAY_RUN.get(run['id']) is run:
            if time.time() > until:
                raise ClipError('หยุดตัวดึงเดิมแล้วแต่ยังไม่จบ ภาพใหม่ยังไม่เข้า กดดึงภาพอีกครั้ง')
            time.sleep(0.1)
        src = save_relay_source({'id': (mine or {}).get('id'), 'name': 'ลิงก์ที่วาง', 'max_hours': 12,
                                 'url': f'https://www.youtube.com/watch?v={video["id"]}'})
        set_source(src['id'], pasted=True)
        start_relay(src['id'], auto=False, keep_out=keep, found=data)
        return {'ok': True, 'title': video['title'], 'same': False}
    finally:
        RELAY_LINKING.release()


# YouTube lists only the newest segments of a live (the parliament channel: three of 1 s). A reader that
# stalls longer than that - one slow request - finds the next segment gone and skips it: picture and sound
# jump (8 Dec 2026, on air). The segments themselves stay fetchable long after (measured: 600 back), so
# ffmpeg is handed a copy of the playlist that lists the last RELAY_WINDOW of them: a stall shorter than
# that costs nothing, ffmpeg fetches what it missed and carries on. Served by this app on 127.0.0.1 only.
RELAY_WINDOW = 30
RELAY_PL = {}                      # token -> {'url': YouTube's playlist, 'at', 'text'} (RELAY_PL_LOCK)
RELAY_PL_LOCK = threading.Lock()
RELAY_PL_PORT = int(os.environ.get('PORT', '8080'))


def relay_pl_url(url):
    """The address ffmpeg reads instead of YouTube's playlist."""
    tok = uuid.uuid4().hex
    with RELAY_PL_LOCK:
        if len(RELAY_PL) > 64:     # ponytail: tokens are never handed back; a day of pulls is a few dozen
            RELAY_PL.pop(next(iter(RELAY_PL)))
        RELAY_PL[tok] = {'url': url, 'at': 0.0, 'text': None}
    return f'http://127.0.0.1:{RELAY_PL_PORT}/relaypl/{tok}.m3u8'


def relay_pl_widen(text, window=RELAY_WINDOW):
    """YouTube's live playlist with its last `window` segments listed instead of the few it shows. Segments are
    addressed by number (/sq/N/ in the URL): the older ones are the newest URL with N counted back. A playlist
    of any other shape is passed on as it came (never a guess at URLs)."""
    lines = text.splitlines()
    segs = [l for l in lines if l.startswith('http')]
    m = segs and re.search(r'/sq/(\d+)/', segs[-1])
    if not m or '#EXT-X-ENDLIST' in text:
        return text
    last, tmpl = int(m[1]), segs[-1]
    dur = (re.search(r'/dur/([\d.]+)/', tmpl) or [None, None])[1] or (re.search(r'#EXT-X-TARGETDURATION:(\d+)', text) or [None, '1'])[1]
    first = max(0, last - window + 1)
    head = [l for l in lines if l.startswith(('#EXTM3U', '#EXT-X-VERSION', '#EXT-X-TARGETDURATION', '#EXT-X-INDEPENDENT-SEGMENTS'))]
    out = head + [f'#EXT-X-MEDIA-SEQUENCE:{first}']
    for n in range(first, last + 1):
        out += [f'#EXTINF:{dur},', re.sub(r'/sq/\d+/', f'/sq/{n}/', tmpl)]
    return '\n'.join(out) + '\n'


def relay_pl(tok):
    """The widened playlist for ffmpeg: YouTube asked at most every 0.4 s. -> text, or None (no such token)."""
    with RELAY_PL_LOCK:
        e = RELAY_PL.get(tok)
        if e is None:
            return None
        if e['text'] is not None and time.time() - e['at'] < 0.4:
            return e['text']
        url = e['url']
    with urllib.request.urlopen(url, timeout=10) as r:     # (a failure is ffmpeg's to see: a 502, then its retry)
        text = relay_pl_widen(r.read().decode('utf-8', 'replace'))
    with RELAY_PL_LOCK:
        e.update(at=time.time(), text=text)
    return text


SRT_LATENCY_US = 1_000_000          # SRT inside this machine: how long a late packet is waited for (see restream_input)


def relay_cmd(info):
    host = urlparse(MEDIAMTX_API).hostname
    urls = [relay_pl_url(u) for u in info['urls']]
    cmd = RELAY_FFMPEG + ['-nostdin', '-hide_banner', '-loglevel', 'warning', '-progress', 'pipe:2']
    # Paced at 1x into SRT, from the WIDENED playlist (relay_pl_url). Both halves are needed (8 Dec 2026, measured):
    #  - paced on YouTube's own 3-segment playlist, the reader asked for the next playlist late and skipped a
    #    segment every round: 1 s of picture and sound lost every 3 s, on air;
    #  - unpaced, each 1 s segment went into SRT as a burst and MediaMTX lost pieces of it: 0.07-0.3 s jumps a
    #    few times in 10 min, seen by every reader of the stage while the same pull into a file had none.
    # Paced with 30 segments listed, a late reader finds its segment still there; after a stall it catches up
    # at 2x (gently: a burst is what loses packets). A 6 s stall offline: no gap.
    pace = ['-rw_timeout', '15000000', '-readrate', '1', '-readrate_catchup', '2']
    if len(urls) > 1:
        # The AUDIO is opened first. ffmpeg opens its inputs one after the other, each at the live edge of
        # that moment, so the second starts 1-2 s after the first. Video first, those seconds are video
        # only at the head of the stream - over 1 MB at 1080p - and MediaMTX, which reads on until it
        # has seen every track, closes the connection with "max recorded size exceeded" (the parliament
        # channel, 2 Dec 2026: three starts, three cuts). Audio-only seconds are a few kilobytes.
        #  -probesize / -analyzeduration on the audio: YouTube's audio is raw AAC whose time comes from a
        #  tag at the head of each segment. Left to its default, ffmpeg reads 4 s of it while opening;
        #  when that spans several segments (the parliament channel cuts 1 s segments) it stamps the
        #  sound one segment late and keeps it there: 0.998 s behind the picture for the whole pull,
        #  measured against YouTube's own segments. Reading only the head of the first segment: 0.000 s.
        #  -isync 0 on the second input: both keep YouTube's clock, so the distance between their starts is kept
        cmd += [*pace, '-probesize', '8192', '-analyzeduration', '200000', '-i', urls[1],
                *pace, '-isync', '0', '-i', urls[0], '-map', '1:v:0', '-map', '0:a:0', '-shortest']
    else:
        cmd += [*pace, '-i', urls[0], '-map', '0:v:0', '-map', '0:a:0']   # one stream: nothing to align
    return cmd + ['-c', 'copy', '-f', 'mpegts',
                  f'srt://{host}:8890?streamid=publish:{RELAY_STAGE}:{RELAY_USER}:{RELAY_PUBLISH_PASS}'
                  f'&passphrase={SRT_PASSPHRASE}&pbkeylen=16&pkt_size=1316&latency={SRT_LATENCY_US}']


def relay_note(run, info):
    """What is special about the source in use, kept for the row; said once when it begins to apply
    (the costly two-stream way in can start in the middle of a run, at a re-pull or a URL refresh)."""
    note = (info or {}).get('note')
    if note and note != run.get('note'):
        relay_event(note)
    run['note'] = note


def relay_refresh(run, vid, proc):
    """Fresh URLs fetched while the old ones still play, so their expiry costs one ffmpeg start
    instead of a failure plus a question to YouTube. Only for the ffmpeg they were fetched for: if
    that one ended meanwhile, its successor already runs on newer URLs and must not be cut for these."""
    kind, info = relay_resolve(vid, run)    # with the run: Stop cuts it short, and it knows which door to try first
    if run.get('proc') is not proc:
        return
    if kind == 'ok':
        run['next_info'] = info   # the read loop swaps on its next line
    else:
        run['refreshing'] = None  # not again for this ffmpeg: its end is handled like any other drop
        log.warning('relay %s: could not fetch new URLs ahead of the expiry (%s)', run['id'][:8], info)


def run_relay(sid):
    run = RELAY_RUN[sid]
    src, secrets = run['src'], (RELAY_PUBLISH_PASS, SRT_PASSPHRASE)
    final, cut = ('failed', 'ตัวดึงหยุดโดยไม่ทราบสาเหตุ ดู log ของ web'), False
    wait_min = src.get('wait_minutes', 120)
    words = ', '.join(src.get('keywords') or []) or '(ไม่ได้ตั้งคีย์เวิร์ด)'
    try:
        # ---- find: until a matching live is on, or the wait is over ----
        unknowns, info, matches = 0, None, 1
        # A run that had its picture before a restart goes back to THAT video, like every re-pull inside
        # a run: a new search could put another live into outputs that are already on air.
        video = run['video'] if run['resumed'] else None
        search_until = min(run['fired_at'] + wait_min * RELAY_MINUTE, run['chain'] + RELAY_REPEAT_MAX * RELAY_HOUR)
        while not video:
            if run['stop'].is_set():
                final = ('stopped', run['reason'] or 'มีคนกดหยุด')
                return
            if run['status'] != 'searching':
                relay_status(run, 'searching', run['text'])
            # (a pasted link was looked up a second ago, before the old pull was let go: not asked twice)
            kind, data = ('ok', run.pop('found')) if run.get('found') else relay_locate(src, run)
            if run['stop'].is_set():
                continue                # a question cut short by Stop is not an answer
            if kind == 'ok':
                video, info, matches = data
                if run.get('follow'):
                    set_warning(f'relayout:{sid}', None)    # (a "which one?" said while following is answered now)
                break
            now = time.time()
            if kind == 'unknown':
                unknowns += 1
                run['text'] = f'ถาม YouTube ไม่ได้ ({unknowns} ครั้งติดกัน): {data}'
                if unknowns == 3:
                    # said now, not when the wait is over: this is the tool, not parliament. A key of its
                    # own, so the run's end is still a warning that APPEARS (and is sent)
                    set_warning(f'relayask:{sid}', f'Relay "{run["name"]}": ถาม YouTube ไม่ได้ 3 ครั้งติดกัน ยังลองต่อ ({data})')
                    relay_event(run['text'])
            else:
                set_warning(f'relayask:{sid}', None)
                unknowns = 0
                seen = data.get('live') or []
                if data.get('many'):        # in the yellow bar and out: a choice only a person can make, outputs waiting
                    if not WARNINGS.get(f'relayout:{sid}'):
                        notify(f'Relay "{run["name"]}": {data["why"]}')
                    set_warning(f'relayout:{sid}', f'Relay "{run["name"]}": {data["why"]}')
                run['text'] = (data.get('why') or f'ยังไม่พบไลฟ์ที่ชื่อมีคำว่า {words}') \
                    + (' · ที่สดอยู่ตอนนี้: ' + ' | '.join(t[:60] for t in seen[:3]) if seen else '')
            if now >= search_until:
                final = ('failed', (f'ถาม YouTube ไม่ได้จนหมดเวลารอ: {data}' if kind == 'unknown'
                                    else f'{run["text"]} (รอมา {wait_min:g} นาทีแล้ว)'))
                return
            # not asking more often while YouTube cannot be asked: 1, 2, 4, 8 minutes apart
            run['stop'].wait((RELAY_FOLLOW_EVERY if run.get('follow') and not unknowns else RELAY_FIND_EVERY) * min(2 ** max(unknowns - 1, 0), 8))
        link = f'https://www.youtube.com/watch?v={video["id"]}'
        set_warning(f'relayask:{sid}', None)
        if info is None:
            relay_event(f'ดึงต่อรายการเดิมหลังแอปเริ่มใหม่: {video.get("title") or video["id"]} {link}')
        else:
            run['video'] = video
            relay_keep(run, video=video)
            if matches > 1 and run['out']:
                run['held'] = (f'พบไลฟ์ที่ตรงคีย์เวิร์ด {matches} รายการ จึงดึงรายการแรกเข้าเวทีแต่ยังไม่ส่งออกเอง '
                               'ดูภาพในหน้าเว็บแล้วกด "เริ่มส่ง" ที่การ์ด Restream ถ้าใช่')
                set_warning(f'relayout:{sid}', f'Relay "{run["name"]}": {run["held"]}')
            relay_event(f'พบ: {video["title"]} {link} ({info["height"]}p)' + (f' · {run["held"]}' if run['held'] else ''))

        # ---- pull this video, and only this one ----
        proven = bool(run['picture_at'])      # a resumed run had its picture before the restart
        run['proven'] = proven                # (relay_finish: only a run whose picture held may follow)
        fails, first_try, last_picture, blind = 0, time.time(), time.time(), 0
        asked, drops = deque(maxlen=RELAY_RESOLVE_MAX), deque(maxlen=RELAY_FLAP)
        relay_note(run, info)
        while not run['stop'].is_set():
            now = time.time()
            if run['deadline'] and now >= run['deadline']:
                capped = now >= run['chain'] + RELAY_REPEAT_MAX * RELAY_HOUR
                final, cut = ('ended', f'รอบต่อเนื่องครบ {RELAY_REPEAT_MAX:g} ชม. นับจากรอบแรก ตัดตามเพดาน และไม่ดึงใหม่เอง' if capped
                              else f'ครบ {src.get("max_hours", 8):g} ชม. ตัดตามที่ตั้งไว้'), True
                return
            err = None
            if info is None:
                if len(asked) == RELAY_RESOLVE_MAX and now - asked[0] < 600:
                    # whatever went wrong, YouTube is not asked more often than this - but the clock
                    # on giving up keeps running while we wait
                    if proven and now - last_picture > relay_gap():
                        final = ('failed', f'ดึงต่อไม่ได้มา {(now - last_picture) / 60:.0f} นาที: {run["text"]}')
                        return
                    if not proven and now - first_try > RESTREAM_GIVEUP:
                        final = ('failed', f'ดึงภาพไม่ขึ้นตั้งแต่แรก: {run["text"]}')
                        return
                    run['stop'].wait(RELAY_BACKOFF[-1])
                    continue
                asked.append(now)
                relay_status(run, 'reconnecting' if proven else 'resolving', run['text'])
                kind, got = relay_resolve(video['id'], run)
                if run['stop'].is_set():
                    break               # a question cut short by Stop is not an answer
                if kind == 'notlive':
                    final = ('ended', got)
                    return
                if kind == 'ok':
                    info, blind = got, 0
                    set_warning(f'relayask:{sid}', None)
                    relay_note(run, info)
                else:
                    err, blind = f'ถาม YouTube ไม่ได้: {got}', blind + 1
                    if blind == 3:          # in the bar now, not only when the run gives up 8 minutes on
                        set_warning(f'relayask:{sid}', f'Relay "{run["name"]}": ถาม YouTube ไม่ได้ 3 ครั้งติดกันระหว่างดึง ยังลองต่อ ({got})')
            if info is not None:
                run.update(spawned=time.time(), advance_at=None, rate=None, killed=None, sent=0.0, bytes=0,
                           kbps=None, next_info=None, refreshing=False, noise=0)
                relay_status(run, 'connecting' if run['status'] != 'reconnecting' else 'reconnecting', run['text'])
                tail, rc, missed = deque(maxlen=8), None, deque(maxlen=20)
                proc = subprocess.Popen(relay_cmd(info), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True, errors='replace')
                run['proc'] = proc
                if run['stop'].is_set():
                    proc.kill()
                for line in proc.stderr:
                    line = line.strip()
                    now = time.time()
                    if PROGRESS_RE.match(line):
                        k, _, val = line.partition('=')
                        if k == 'total_size' and val.isdigit():
                            size = int(val)
                            if size > run['bytes']:      # the block comes twice a second whether or not anything moves
                                run.update(bytes=size, advance_at=now)
                            t0, size0 = run['rate'] or (now, size)
                            if run['rate'] is None:
                                run['rate'] = (now, size)
                            elif now - t0 >= 2:
                                run.update(kbps=round((size - size0) * 8 / 1000 / (now - t0)), rate=(now, size))
                        elif k == 'out_time_us' and val.isdigit() and int(val):
                            run['sent'] = int(val) / 1e6
                            if run['status'] not in ('pulling', 'stopping'):
                                relay_status(run, 'pulling')
                                relay_first_picture(run, video, info, link)
                        if run['next_info'] and not run['killed']:
                            run['killed'] = 'refresh'
                            proc.kill()
                        elif (info.get('expire') and now > info['expire'] - RELAY_REFRESH and run['refreshing'] is False
                              and run['status'] == 'pulling'):
                            run['refreshing'] = True
                            threading.Thread(target=relay_refresh, args=(run, video['id'], proc), daemon=True).start()
                        continue
                    line = redact(line, *secrets)
                    if not line:
                        continue
                    if any(n in line for n in RELAY_NOISE):
                        run['noise'] += 1      # routine on a healthy pull: counted, kept out of the cause
                        if 'Failed to open segment' in line:
                            # one missed segment is skipped by ffmpeg and is nothing; 20 inside a minute is a dead source
                            missed.append(now)
                            if len(missed) == missed.maxlen and now - missed[0] < RELAY_MISS_WINDOW and not run['killed']:
                                run['killed'] = 'segments'
                                proc.kill()
                        continue
                    log.info('relay %s: %s', sid[:8], line[-300:])
                    if not REPEATED_RE.match(line):
                        tail.append(tidy(line)[-200:])
                    if ('timestamp discontinuity' in line or 'Failed to reload playlist' in line) and not run['killed']:
                        # the two inputs are no longer one programme: start again, aligned
                        run['killed'] = 'discont' if 'discontinuity' in line else 'reload'
                        proc.kill()
                rc = proc.wait()
                sent, killed = run['sent'], run['killed']
                run.update(proc=None, kbps=None, advance_at=None)
                if sent >= REPLAY_STEADY:
                    fails, proven, last_picture = 0, True, time.time()
                    run['proven'] = True
                if run['stop'].is_set():
                    break
                if killed == 'refresh' and run['next_info']:
                    info = run['next_info']
                    relay_note(run, info)
                    continue
                if killed == 'deadline':
                    continue
                our_side = any('Error opening output' in t for t in tail)
                cut_here = not our_side and any('[out#' in t and 'I/O error' in t for t in tail)
                gone = any(re.search(r'\b(403|404|410)\b', t) for t in tail)
                err = ({'stall': f'ไม่มีภาพเข้ามา {RELAY_STALL:g} วินาที', 'connect': f'ภาพแรกไม่มาใน {RELAY_CONNECT:g} วินาที',
                        'discont': 'ภาพกับเสียงของต้นทางไม่ต่อเนื่องกัน ดึงใหม่ให้ตรงกัน', 'reload': 'อ่านรายการของต้นทางต่อไม่ได้',
                        'segments': 'เปิดไฟล์ภาพของต้นทางไม่ได้ต่อเนื่อง'}.get(killed)
                       or ' / '.join(list(tail)[-3:]) or f'ffmpeg จบด้วยรหัส {rc}')
                if our_side:
                    err = (f'MediaMTX ไม่รับสัญญาณที่เวที {RELAY_STAGE}: ตรวจสิทธิ์ publish ของผู้ใช้ {RELAY_USER} ใน mediamtx.yml '
                           f'และ RELAY_PUBLISH_PASS ({err})')
                elif cut_here:
                    # our end of the pipe, not YouTube's: the reason is in MediaMTX's log, not in ffmpeg's
                    err = f'MediaMTX ตัดการรับสัญญาณที่เวที {RELAY_STAGE} กลางคัน ดูเหตุผลใน log ของ mediamtx ({err})'
                elif (gone or killed in ('reload', 'segments') or sent < REPLAY_STEADY or (rc == 0 and not killed)
                      or (info.get('expire') and time.time() > info['expire'] - 60)):
                    # these URLs are finished, or did not hold: ask again, which is also how "the live is
                    # over" is learnt. A pull that had held is first tried again on the same URLs - but not one
                    # ffmpeg finished by itself (0): the playlist said END. Its URLs replay the last seconds for ever
                    # (17 Dec 2026: 76 minutes of a live's last 16 s, over and over, in backstage).
                    info = None
            now = time.time()
            fails += 1
            if not proven and (fails >= 3 or now - first_try > RESTREAM_GIVEUP):
                final = ('failed', f'ดึงภาพไม่ขึ้นตั้งแต่แรก: {err}')
                return
            # A pull that holds for half a minute and drops again never reaches the give-up rules above
            # and below, and between drops it reads "pulling": said once it has happened RELAY_FLAP times
            # in ten minutes (the stage and every output break each time). relay_watch_once clears it.
            drops.append(now)
            run['drop_at'] = now
            if len(drops) == RELAY_FLAP and now - drops[0] < RELAY_FLAP_WINDOW:
                set_warning(f'relayflap:{sid}', f'Relay "{run["name"]}": สัญญาณที่ดึงหลุด {RELAY_FLAP} ครั้งใน '
                                                f'{(now - drops[0]) / 60:.0f} นาที ล่าสุด: {err}')
            if proven and now - last_picture > relay_gap():
                final = ('failed', f'ดึงต่อไม่ได้มา {(now - last_picture) / 60:.0f} นาที: {err}')
                return
            relay_status(run, 'reconnecting', f'{err} (หลุดครั้งที่ {fails} กำลังต่อใหม่)')
            run['stop'].wait(RELAY_BACKOFF[min(fails, len(RELAY_BACKOFF)) - 1])
        final = ('stopped', run['reason'] or 'มีคนกดหยุด')
    except Exception as e:  # noqa: BLE001 - recorded on the source, never left "pulling"
        log.exception('relay %s crashed', sid[:8])
        final = ('failed', redact(f'{type(e).__name__}: {e}', *secrets))
    finally:
        for p in (run.get('proc'), run.get('tool')):
            if p and p.poll() is None:
                p.kill()
        relay_finish(run, final, cut)


def relay_first_picture(run, video, info, link):
    """The first picture of a run reached the stage: start its clock, and its outputs if it has any."""
    if run['picture_at']:
        return                      # a re-pull inside the same run: its clock and outputs are already set
    now = time.time()
    run['picture_at'] = now
    run['deadline'] = min(now + run['src'].get('max_hours', 8) * RELAY_HOUR, run['chain'] + RELAY_REPEAT_MAX * RELAY_HOUR)
    relay_keep(run, picture_at=now, deadline=run['deadline'], video=video)
    if run['out'] and not run['held']:      # never a resumed run: one that had a picture returned above
        threading.Thread(target=relay_auto_out, args=(run, link), daemon=True, name=f'relay-out-{run["id"][:8]}').start()
    elif run.get('follow'):
        with RESTREAM_LOCK:
            names = {d['id']: d.get('name') for d in load_dests(RELAY_STAGE)}
            # every output of the stage sends what reaches it, the ones started by hand too
            on_air = [names.get(i, i) for (st, i) in RESTREAM_RUN if st == RELAY_STAGE]
        said = (f'ตามไลฟ์ใหม่แล้ว (ต้นทางเดิมจบ): {video["title"]} {link} ({info["height"]}p) · '
                + (f'ส่งต่อทางช่องที่ออกอากาศอยู่: {", ".join(map(str, on_air))}' if on_air else 'ไม่มีช่องที่ส่งออกอยู่'))
        relay_event(said)
        notify(f'Relay "{run["name"]}": {said}')
    else:
        notify(f'Relay "{run["name"]}": ดึง {video["title"]} {link} เข้าเวที {RELAY_STAGE} แล้ว ({info["height"]}p)'
               + (f' · {run["held"]}' if run['held'] else ' · ยังไม่ได้ส่งออกไปไหน'))


def relay_auto_out(run, link):
    """Start the chosen Restream destinations once the stage delivers, then report what the
    platforms did with it - not what was asked of them. Runs beside the pull, never holds it up."""
    sid, stage, ids = run['id'], RELAY_STAGE, list(run['out'])

    def over():
        return run['stop'].is_set() or run['done']
    try:
        with RESTREAM_LOCK:
            names = {d['id']: d.get('name') or d['id'][:8] for d in load_dests(stage)}
        title = (run['video'] or {}).get('title') or ''
        said = notify_send(f'Relay "{run["name"]}" พบ: {title} {link} · กำลังจะส่งเวที {stage} ออกไปยัง: '
                           + ', '.join(names.get(i, i[:8]) for i in ids), tries=3)
        if over():
            return                      # the run ended while the announcement was on its way: nothing to hold or start
        if not said and run['origin'] != 'user':
            # nobody pressed anything and nobody could be told: pull, record, but do not go out alone
            run['held'] = 'ส่งแจ้งเตือนออกนอกหน้าเว็บไม่ได้ จึงยังไม่ส่งออกเอง กด "เริ่มส่ง" ที่การ์ด Restream ถ้าต้องการ'
            relay_event(run['held'])
            set_warning(f'relayout:{sid}', f'Relay "{run["name"]}": {run["held"]}')
            return
        t0, err, res = time.time(), 'เวทียังไม่มีสัญญาณ', None
        while time.time() - t0 < RELAY_OUT_WAIT and not over():
            try:
                res, err = start_restream(stage, ids, why='เริ่มส่งเอง: Relay (ภาพที่ดึงมาเข้าเวทีแล้ว)'), None
                break
            except ClipError as e:      # the stage is not listed yet, or MediaMTX missed one question
                err = str(e)
                run['stop'].wait(RESTREAM_TICK)
        if over() and res is None:
            return
        if res is None:
            run['held'] = f'ดึงอยู่ แต่ยังไม่ได้ส่งออก: {err}'
            relay_event(run['held'])
            set_warning(f'relayout:{sid}', f'Relay "{run["name"]}": {run["held"]}')
            return
        started = [r['id'] for r in res if r.get('ok')]
        with RESTREAM_LOCK:
            set_source(sid, out_started=started)
        if over():                      # the run ended (Stop, or its own end) while the outputs were being armed
            stop_restream(stage, started, reason='หยุดดึงสัญญาณ (Relay) แล้ว', by='relay')
            with RESTREAM_LOCK:
                set_source(sid, out_started=[])
            return
        t0, views = time.time(), {}
        while time.time() - t0 < RESTREAM_CONNECT + 20 and not over():
            with RESTREAM_LOCK:
                views = {d['id']: dest_view(stage, d) for d in load_dests(stage) if d['id'] in ids}
            if all(v['status'] in ('streaming', 'failed', 'stopped', 'off') for v in views.values()):
                break
            run['stop'].wait(RESTREAM_TICK)
        if over():
            return                      # the end of the run says what happened to its outputs
        ok = [names.get(i, i[:8]) for i, v in views.items() if v['status'] == 'streaming']
        bad = [f'{names.get(i, i[:8])} ({v["text"] or v["status"]})' for i, v in views.items() if v['status'] != 'streaming']
        bad += [f'{names.get(i, i[:8])} (ไม่พบปลายทางนี้แล้ว)' for i in ids if i not in views]
        run['out_text'] = ' · '.join(x for x in ('แพลตฟอร์มรับสัญญาณแล้ว: ' + ', '.join(ok) if ok else '',
                                                  'ยังไม่ขึ้น: ' + '; '.join(bad) if bad else '') if x)
        set_warning(f'relayout:{sid}', f'Relay "{run["name"]}" ส่งออกเองไม่ครบ: {"; ".join(bad)}' if bad else None)
        relay_event('ส่งออกเอง: ' + run['out_text'])
        notify(f'Relay "{run["name"]}": {run["out_text"]} · "รับสัญญาณ" ยังไม่ได้แปลว่าออกอากาศ: '
               'Facebook ต้องกด Go Live เอง และ YouTube ต้องเปิด Auto-start หรือกด Go live')
    except Exception as e:  # noqa: BLE001 - the pull goes on; this must not end silently either
        log.exception('relay %s: auto-out crashed', sid[:8])
        run['held'] = f'ส่งออกเองล้มเหลว ({type(e).__name__}) ดู log ของ web แล้วกด "เริ่มส่ง" ที่การ์ด Restream'
        set_warning(f'relayout:{sid}', f'Relay "{run["name"]}": {run["held"]}')


def relay_finish(run, final, cut):
    """The one way a run ends: its outputs first (with the true reason), then the record, then the word."""
    sid, (status, text) = run['id'], final
    repeat_out, follow, still, follow_err = None, None, [], None
    try:
        with RESTREAM_LOCK:
            src = get_source(sid) or {}
            still = [i for i in src.get('out_started') or [] if (RELAY_STAGE, i) in RESTREAM_RUN]
        # FOLLOW: the live it pulled is over (or its picture is gone for good) - the channel goes on in a new live
        # (YouTube cuts a broadcast at 12 h, or the channel starts one after a break). A round that HAD its picture,
        # not stopped by a person, not cut by its own hours: search the channel again for the same topic on the same
        # day, and leave the outputs on air - they wait for the stage (10 min), the YouTube live keeps its link.
        if (src.get('follow') and status in ('ended', 'failed') and run.get('proven') and not cut
                and not run['stop'].is_set() and time.time() - run['chain'] < RELAY_REPEAT_MAX * RELAY_HOUR):
            v = run['video'] or {}
            follow = {'exclude': v.get('id') if status == 'ended' else None, 'date': relay_title_date(v.get('title')),
                      'day': relay_today(run['picture_at']), 'after': v.get('title')}
        if still and not follow:
            # a planned end is the relay's doing (no alarm); a failed one is the system's (yellow bar)
            stop_restream(RELAY_STAGE, still, by='system' if status == 'failed' else 'relay',
                          reason={'ended': f'ต้นทางที่ดึงมา (Relay) จบ: {text}', 'stopped': 'หยุดดึงสัญญาณ (Relay) แล้ว',
                                  'failed': f'ตัวดึงสัญญาณ (Relay) ล้มเหลว: {text}'}[status])
        started = bool(src.get('out_started'))
        if (not follow and cut and src.get('repeat') and not run['stop'].is_set()
                and time.time() - run['chain'] < RELAY_REPEAT_MAX * RELAY_HOUR):
            # a destination someone stopped stays stopped: of what the relay started, only what still runs;
            # of a held round's list (the operator may have started and stopped them by hand), not those
            # whose last word is a person's Stop given during this round
            with RESTREAM_LOCK:
                mine = {d['id']: d.get('last') or {} for d in load_dests(RELAY_STAGE)}
            repeat_out = still if started else [i for i in run['out'] if not (
                mine.get(i, {}).get('by') == 'user' and (mine[i].get('at') or 0) >= run['fired_at'])]
        try:
            with RESTREAM_LOCK:
                api = {d['id'] for d in load_dests(RELAY_STAGE) if d.get('kind') in API_KINDS}
        except (OSError, ValueError):
            api = set()     # the old wording; the end itself must not depend on this read
        # a YouTube API destination's live was ended by its own push; only key destinations stay open
        tail = (' · ไลฟ์ที่ YouTube/Facebook ยังเปิดอยู่จนกว่าจะกดจบที่นั่น'
                if any(i not in api for i in src.get('out_started') or []) else '')
        with RESTREAM_LOCK:
            # the record, the event and the word, and only then is the run gone: whoever sees it gone sees its end
            try:
                set_source(sid, running=None, out_started=[], last={'status': status, 'text': text, 'at': time.time(),
                                                                     'video': run['video']})
            except (OSError, ValueError):
                # source_view shows "running in the file, no thread" as failed, so this is not silent
                log.exception('relay %s: could not record that it ended (%s)', sid[:8], status)
            relay_event({'ended': 'จบ: ', 'stopped': 'หยุดดึงแล้ว: ', 'failed': 'ล้มเหลว: '}[status] + text
                        + (' · ค้นไลฟ์ใหม่ต่อทันที (ตามไลฟ์ใหม่เมื่อต้นทางจบ)' if follow else ''))
            for k in ('relayask', 'relayout', 'relayflap'):
                set_warning(f'{k}:{sid}', None)     # they were about a run that is over
            if status == 'failed':                  # the end of a run always goes out, in its own words
                relay_alarm(sid, f'Relay "{run["name"]}" ล้มเหลว: {text}{tail}')
            else:
                set_warning(f'relay:{sid}', None)
                notify(f'Relay "{run["name"]}" {"จบ" if status == "ended" else "หยุดแล้ว"}: {text}{tail}')
            run['done'] = True
            RELAY_RUN.pop(sid, None)
            if follow is not None:
                # Handed over inside the lock that ended this run (an RLock): stop_relay sees the old run (its Stop
                # is seen here and wins) or the new one (its Stop stops the carried outputs), never neither.
                keep = [i for i in still if (RELAY_STAGE, i) in RESTREAM_RUN]
                if run['stop'].is_set():
                    follow, follow_err = None, 'มีคนกดหยุดระหว่างจบรอบ'
                else:
                    try:
                        start_relay(sid, by='follow', chain=run['chain'], out=[], origin=run['origin'], follow=follow, keep_out=keep)
                    except Exception as e:  # noqa: BLE001 - whatever it is, the outputs must not stay on air ownerless
                        follow, follow_err = None, f'{type(e).__name__}: {e}'
                        log.exception('relay %s: the follow round could not start', sid[:8])
    except Exception:  # noqa: BLE001
        log.exception('relay %s: could not finish cleanly', sid[:8])
        run['done'] = True
        with RESTREAM_LOCK:
            RELAY_RUN.pop(sid, None)
        set_warning(f'relay:{sid}', f'Relay "{run["name"]}" จบรอบไม่สมบูรณ์ ({status}: {text}) ดู log ของ web')
        if follow is not None and sid not in RELAY_RUN:
            follow, follow_err = None, 'จบรอบไม่สมบูรณ์'    # no new round from a broken end: the outputs are stopped below
    if follow_err:
        # a follow that was decided but did not happen: what it kept on air stops now, with the reason
        left = [i for i in still if (RELAY_STAGE, i) in RESTREAM_RUN]
        if left:
            stop_restream(RELAY_STAGE, left, by='system',
                          reason='หยุดดึงสัญญาณ (Relay) แล้ว' if follow_err == 'มีคนกดหยุดระหว่างจบรอบ'
                          else f'ตัวดึงสัญญาณ (Relay) ตามไลฟ์ใหม่ไม่ได้ ({follow_err}) จึงหยุดช่องที่รอภาพไว้')
        if follow_err and follow_err != 'มีคนกดหยุดระหว่างจบรอบ':
            relay_alarm(sid, f'Relay "{run["name"]}" ไลฟ์ต้นทางจบแล้วแต่ค้นไลฟ์ใหม่ต่อไม่ได้ ({follow_err})'
                        + (f' · หยุดช่องที่รอภาพไว้แล้ว {len(left)} ช่อง' if left else ''))
    if repeat_out is not None:
        try:
            start_relay(sid, by='repeat', chain=run['chain'], out=repeat_out, origin=run['origin'])
        except (ClipError, BadRequest, OSError, ValueError) as e:
            relay_alarm(sid, f'Relay "{run["name"]}" ครบเวลาแล้วแต่ดึงใหม่ไม่ได้: {e}')


def stop_relay(sid, reason=None, now=None):
    """Stop from the page or a phone: the outputs this relay started stop here, in this request, not
    when the relay's thread gets round to it (it may sit in a 45 s question to YouTube)."""
    with RESTREAM_LOCK:
        run = RELAY_RUN.get(sid)
        if not run:
            raise ClipError('รายการนี้ไม่ได้ดึงอยู่แล้ว')
        note, now = None, now or time.time()
        try:
            # A person's Stop on a source inside its own schedule window is a decision about that source
            # today: the schedule must not start it again 20 s later. Said, because it spends the round.
            spent = relay_due(get_source(sid) or {}, now)
            if spent:
                note = f'หยุดในช่วงเวลาตามตารางของรายการนี้ รอบ {spent[11:]} น. จึงจะไม่เริ่มเอง กด "เริ่มดึง" ถ้าต้องการ'
            # on disk BEFORE signalling: a restart in the next seconds must not bring it back
            src = set_source(sid, running=None, **({'last_fired': spent} if spent else {})) or {}
        except (OSError, ValueError) as e:
            log.exception('relay %s: could not save the stop', sid[:8])
            src = {}
            note = f'สั่งหยุดแล้ว แต่บันทึกลงดิสก์ไม่ได้ ({type(e).__name__}) ถ้าแอปรีสตาร์ทอาจกลับมาดึงเอง ตรวจพื้นที่ดิสก์'
        run['reason'] = reason
        run['stop'].set()
        relay_status(run, 'stopping', 'กำลังหยุด')
        ids = [i for i in src.get('out_started') or [] if (RELAY_STAGE, i) in RESTREAM_RUN]
        procs = [run.get('proc'), run.get('tool')]
    outputs = stop_restream(RELAY_STAGE, ids, reason='หยุดดึงสัญญาณ (Relay) แล้ว', by='relay') if ids else []
    for p in procs:
        if p and p.poll() is None:
            p.kill()
    return {'ok': True, 'note': note, 'outputs': outputs}


def relay_watch_once(now=None):
    """Every RELAY_TICK: kill a pull from which nothing arrives, and cut one whose hours are up."""
    with RESTREAM_LOCK:
        runs = list(RELAY_RUN.values())
    now = now or time.time()
    for run in runs:
        proc = run.get('proc')
        if not proc or proc.poll() is not None or run['killed'] or run['stop'].is_set():
            continue
        if run['deadline'] and now >= run['deadline']:
            run['killed'] = 'deadline'
        elif run['status'] != 'pulling':
            if not (run['spawned'] and now - run['spawned'] > RELAY_CONNECT):
                continue
            run['killed'] = 'connect'
        elif now - (run['advance_at'] or run['since']) > RELAY_STALL:
            run['killed'] = 'stall'
        else:
            if run['drop_at'] and now - run['drop_at'] > RELAY_FLAP_WINDOW:
                run['drop_at'] = None           # it has held for ten minutes: no longer "keeps dropping"
                set_warning(f'relayflap:{run["id"]}', None)
            continue
        proc.kill()
    if runs:
        try:
            RESTREAM.mkdir(parents=True, exist_ok=True)
            (RESTREAM / '.alive').touch()   # resume_relays: how long was the app away?
        except OSError:
            log.exception('relay: could not touch the heartbeat file (a restart would not resume)')


def relay_tick(now=None):
    """The schedule. Each round of a source (it may have several times a day) fires once, when its time
    is reached and the stage is free."""
    now = now or time.time()
    off, sources = relay_off(), load_sources()
    # a schedule that cannot run because of a setting is said, not skipped every morning in silence
    set_warning('relayoff', f'Relay ปิดอยู่ ตารางเวลาที่ตั้งไว้จะไม่เริ่ม: {off}' if off and any(relay_times(s) for s in sources) else None)
    if off:
        return
    for src in sources:
        key = relay_due(src, now)       # 'YYYY-MM-DD HH:MM' of the round that should start
        if not key:
            continue
        sid = src['id']
        with RESTREAM_LOCK:
            busy = next(iter(RELAY_RUN), None)
        if busy == sid:
            # The run of this very source that is on when a time of its schedule comes (started by hand,
            # the round before it, or a chain from yesterday) IS that round. Nothing starts over it, and -
            # the reason for this branch - a Stop pressed later inside the window is not undone by the
            # schedule 20 s afterwards. Said, because it also means the scheduled outputs do not start
            # by themselves for this round.
            with RESTREAM_LOCK:
                run = RELAY_RUN.get(sid)
                if not run or not run['video']:
                    # Still searching, with nothing on the stage: that is the round BEFORE this one in its
                    # last seconds (two times exactly one wait apart), or a search by hand. It is not this
                    # round. Left due: it starts on the tick after that search ends, or is counted on the
                    # tick after it finds its live.
                    continue
                run['chain'] = now          # this round: its 24 hours count from here
                relay_keep(run, chain=now)
            set_source(sid, last_fired=key)
            msg = (f'ถึงเวลาเริ่ม "{src.get("name")}" รอบ {key[11:]} น. ตามตาราง แต่รายการนี้กำลังดึงอยู่แล้ว จึงนับรอบที่ดึงอยู่เป็นรอบนี้ '
                   '(ไม่เริ่มใหม่ ช่องที่ส่งออกอยู่ส่งต่อตามเดิม ช่องที่ยังไม่ได้ส่งจะไม่เริ่มเอง: กด "เริ่มส่ง" ที่การ์ด Restream ถ้าต้องการ)')
            relay_event(msg)
            notify('Relay: ' + msg)
        elif busy:
            if src.get('skipped') != key:       # said once; it still starts if the stage frees inside the window
                set_source(sid, skipped=key)
                msg = (f'ถึงเวลาเริ่ม "{src.get("name")}" รอบ {key[11:]} น. ตามตาราง แต่กำลังดึงรายการอื่นอยู่ '
                       'จะเริ่มรอบนี้เองถ้าเวทีว่างก่อนหมดช่วงรอ')
                relay_event(msg)
                notify('Relay: ' + msg)
        else:
            try:
                start_relay(sid, by='schedule', day=key)
            except (ClipError, BadRequest, OSError, ValueError) as e:
                if WARNINGS.get(f'relay:{sid}') != (msg := f'Relay "{src.get("name")}" เริ่มตามตารางไม่ได้: {e}'):
                    relay_alarm(sid, msg)       # the tick comes round every 20 s: said when it changes, not each time


def relay_loop():
    n = 0
    while True:
        relay_loop_once(n)
        n += 1
        time.sleep(RELAY_TICK)


def relay_loop_once(n):
    """One turn (every RELAY_TICK): the watchdog always, the schedule every 10th, the alerts every 15th."""
    try:
        relay_watch_once()
        if n % 10 == 0:
            relay_tick()
            set_warning('relayloop', None)      # only a turn that ran the schedule clears it
    except Exception as e:  # noqa: BLE001 - keep looping, but say so on the page
        log.exception('relay loop failed')
        set_warning('relayloop', f'ตัวเฝ้า Relay ล้มเหลว (ตารางเวลาอาจไม่ทำงาน): {type(e).__name__}: {e}')
    if NOTIFY_WEBHOOK and n % 15 == 7:
        # Most warnings (a push that died, a stage that is not recorded) are worked out while the
        # state is built for a page. With alerts leaving the building, that must happen with no
        # page open too: an output the relay started can fail at 03:00.
        try:
            build_state()
            set_warning('statewatch', None)
        except Exception as e:  # noqa: BLE001
            log.exception('background state check failed')
            set_warning('statewatch', f'ตรวจสถานะเบื้องหลังไม่ได้ (แจ้งเตือนอาจไม่ออก): {type(e).__name__}: {e}')
        warn_owed()


def repair_relays():
    """A source that says "running" with no thread behind it is one whose end could not be written."""
    with RESTREAM_LOCK:
        try:
            for s in load_sources():
                if s.get('running') and s['id'] not in RELAY_RUN:
                    set_source(s['id'], running=None, out_started=[], last={
                        'status': 'failed', 'at': time.time(),
                        'text': 'ตัวดึงหยุดไปโดยไม่ได้บันทึกสาเหตุ ดู log ของ web แล้วกดเริ่มใหม่'})
                    relay_event(f'พบรายการ "{s.get("name")}" ค้างสถานะกำลังดึงโดยไม่มีตัวดึง ปลดให้แล้ว')
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.exception('relay: could not repair the sources file')


def resume_relays():
    """After a restart. A relay that was still searching had nothing on air: it carries on while its
    wait is open. One that had a picture resumes only inside the reconnect window, like the pushes;
    its outputs are resume_restreams' business alone (never armed again from here)."""
    alive = RESTREAM / '.alive'
    now = time.time()
    away = now - alive.stat().st_mtime if alive.exists() else None
    try:
        sources = load_sources()
    except (OSError, ValueError) as e:
        log.exception('relay: could not read the sources file')
        set_warning('relayfile', f'อ่านรายการดึงสัญญาณ (Relay) ไม่ได้: {type(e).__name__}: {e}')
        return
    for src in sources:
        state = src.get('running')
        if not state:
            continue
        sid = src['id']
        try:
            if relay_off():
                why = 'แอปเริ่มใหม่โดย Relay ถูกปิดไว้ จึงไม่ดึงต่อ'
            elif state.get('picture_at'):
                why = None if away is not None and away <= RECONNECT_MIN * 60 else (
                    f'แอปหยุดไป {away / 60:.0f} นาที เกินช่วงต่อกลับ จึงไม่ดึงต่อให้เอง กดเริ่มใหม่เมื่อพร้อม' if away is not None
                    else 'ไม่รู้ว่าแอปหยุดไปนานเท่าไร จึงไม่ดึงต่อให้เอง กดเริ่มใหม่เมื่อพร้อม')
            else:
                why = None if now < state.get('fired_at', 0) + src.get('wait_minutes', 120) * RELAY_MINUTE \
                    else 'แอปเริ่มใหม่หลังหมดช่วงรอค้นหาแล้ว จึงไม่ค้นต่อ'
            if why is None:
                start_relay(sid, resume=state)
                continue
            with RESTREAM_LOCK:
                left = [i for i in src.get('out_started') or [] if (RELAY_STAGE, i) in RESTREAM_RUN]
            if left:   # pushes that came back by themselves would wait ten minutes for a relay that is not coming
                stop_restream(RELAY_STAGE, left, reason='ตัวดึงสัญญาณ (Relay) ไม่ได้กลับมาหลังแอปเริ่มใหม่', by='system')
            set_source(sid, running=None, out_started=[], last={'status': 'stopped', 'text': why, 'at': now})
            relay_event(f'"{src.get("name")}": {why}')
            relay_alarm(sid, f'Relay "{src.get("name")}": {why}')
        except (ClipError, BadRequest, OSError, ValueError, KeyError, TypeError) as e:
            log.exception('relay: could not resume %s', sid[:8])
            set_warning(f'relay:{sid}', f'Relay "{src.get("name")}" ดึงต่อหลังแอปเริ่มใหม่ไม่ได้: {type(e).__name__}: {e}')


def relay_tools():
    """Which yt-dlp this image carries, and whether it has a JavaScript runtime to lean on."""
    try:
        r = subprocess.run(RELAY_YTDLP + ['--version'], capture_output=True, text=True, timeout=60)
        RELAY_TOOLS['ytdlp'] = r.stdout.strip()[:40] if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        RELAY_TOOLS['ytdlp'] = None
    RELAY_TOOLS['js'] = bool(shutil.which('deno'))


# ---------- janitor ----------

def janitor_once(now=None):
    now = now or time.time()
    keep = get_setting('keep_hours') * 3600
    reconnect_s = RECONNECT_MIN * 60
    ended = []  # (mtime, dir): past the reconnect window, so no encoder will continue them
    empty = {}
    for _, d in list(iter_sessions()):
        pl = d / 'index.m3u8'
        mtime = (pl if pl.exists() else d).stat().st_mtime
        if now - mtime > keep:
            log.info('janitor: removing expired buffer %s', d)
            shutil.rmtree(d, ignore_errors=True)
            continue
        if now - mtime >= reconnect_s:
            ended.append((mtime, d))
        if pl.exists():
            try:
                referenced = {s.name for s in read_segments(d)}
            except (OSError, ValueError):
                continue  # unreadable playlist: never delete segments blind
            if not referenced:
                # an empty playlist next to segment files is damage, not "nothing to keep"
                if any(d.glob('seg_*.ts')):
                    empty[f'empty:{d}'] = f'บัฟเฟอร์ {d.parent.name}/{d.name} มีไฟล์ภาพแต่รายการว่าง ไม่ได้ลบอะไร'
                continue
            for f in d.glob('seg_*.ts'):
                try:
                    old_enough = now - f.stat().st_mtime > ORPHAN_SECONDS
                except FileNotFoundError:
                    continue     # the recorder deleted it between glob and stat (hls delete_segments): nothing to do
                if f.name not in referenced and old_enough:
                    f.unlink(missing_ok=True)
    for sd in DVR.glob('*') if DVR.exists() else []:
        if sd.is_dir() and not any(sd.iterdir()):
            sd.rmdir()

    with LOCK:
        running = {cid for cid, _ in RUNNING}
    for c in load_clips():
        cid = c['id']
        p = clip_path(cid, 'mp4')
        # Only copies that are safely on Wasabi are removed; a local-only clip is the only copy.
        try:
            if (c.get('status') == 'done' and c.get('s3_key') and p.exists()
                    and now - c.get('created', now) > LOCAL_CLIP_HOURS * 3600):
                p.unlink(missing_ok=True)
                update_clip(c, local=False)
            # A job that is "in progress" but not in any pool died without recording its result.
            if c.get('status') in IN_PROGRESS and cid not in running and CLIP_ID_RE.match(cid):
                jp = clip_path(cid, 'json')
                if jp.exists() and now - jp.stat().st_mtime > 120:
                    update_clip(c, status='failed', failed_stage=stage_after_interruption(c),
                                error='งานหยุดกลางคันโดยไม่ได้บันทึกผล กด "ลองใหม่"')
        except (ClipGone, FileNotFoundError):
            continue  # someone deleted it between the listing and here
    for t in CLIPS.glob('tmp-*'):
        try:
            m = t.stat().st_mtime
        except FileNotFoundError:
            continue  # its clip was deleted between the listing and here
        if t.name[4:] not in running and now - m > 6 * 3600:
            shutil.rmtree(t, ignore_errors=True)
    janitor_replays(now)
    repair_restreams(now)
    repair_relays()
    # network calls: in a thread of their own, never inside the janitor's pass
    threading.Thread(target=repair_ytapi, daemon=True, name='ytapi-repair').start()
    threading.Thread(target=repair_fbapi, daemon=True, name='fbapi-repair').start()

    # disk guard: the volume shares a host with other services; never let it fill up
    free_gb = shutil.disk_usage(DATA).free / 1e9
    for _, d in sorted(ended):
        if free_gb >= MIN_FREE_GB:
            break
        log.warning('janitor: disk low (%.1f GB), removing ended buffer %s early', free_gb, d)
        shutil.rmtree(d, ignore_errors=True)
        EARLY.append((now, f'{d.parent.name}/{d.name}'))
        free_gb = shutil.disk_usage(DATA).free / 1e9
    if free_gb < MIN_FREE_GB:
        held = f' (replay {len(REPLAY_RUN)} ตัวที่กำลังส่งถือไฟล์ของรอบที่เล่นไว้ หยุดแล้วพื้นที่จะคืน)' if REPLAY_RUN else ''
        set_warning('disk', f'พื้นที่ดิสก์เหลือ {free_gb:.1f} GB ต่ำกว่า {MIN_FREE_GB:.0f} GB ลดบัฟเฟอร์หรือเพิ่มดิสก์{held}')
    else:
        set_warning('disk', None)
    EARLY[:] = [e for e in EARLY if now - e[0] < 6 * 3600]
    set_warning('disk_early', 'ลบบัฟเฟอร์ก่อนเวลาเพราะดิสก์ใกล้เต็ม: ' + ', '.join(n for _, n in EARLY) if EARLY else None)

    sync_warnings('empty:', {k: v for k, v in empty.items() if Path(k[len('empty:'):]).exists()})
    for k in list(_playlist_cache):
        if not Path(k).exists():
            _playlist_cache.pop(k, None)


def janitor_loop():
    while True:
        try:
            janitor_once()
            set_warning('janitor', None)
        except Exception as e:  # noqa: BLE001 - keep looping, but say so in the UI
            log.exception('janitor failed')
            set_warning('janitor', f'งานลบไฟล์เก่าล้มเหลว: {type(e).__name__}: {e}')
        time.sleep(60)


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = 'live-clip'
    protocol_version = 'HTTP/1.1'

    timeout = 60  # idle or half-open connections must not hold a thread forever

    def log_message(self, fmt, *args):
        log.info('%s %s', self.address_string(), fmt % args)

    def parse_request(self):
        ok = super().parse_request()
        # A request that declares a body we may never read (401, 415, any GET) must not leave it on
        # a kept-alive connection: it would be parsed as the next request, and behind a proxy that
        # pools connections the next request is someone else's, with their login.
        if ok and ((self.headers.get('Content-Length') or '0').strip() != '0'
                   or self.headers.get('Transfer-Encoding')):
            self.close_connection = True
        return ok

    def end_headers(self):
        if self.close_connection:
            self.send_header('Connection', 'close')  # the proxy must not put this connection back in its pool
        super().end_headers()

    def log_request(self, code='-', size='-'):
        # the UI polls every few seconds; only log what someone would act on
        polling = self.path.startswith(('/hls/', '/fbpreview/', '/relaypl/')) or self.path in ('/api/state', '/api/clips', '/healthz')
        if polling and str(code)[:1] in ('2' if self.path.startswith('/fbpreview/') else '23'):
            return
        if self.path.startswith('/fbpreview/'):     # (never its query: that is Facebook's, signatures included)
            return log.info('%s fbpreview %s -> %s', self.address_string(), self.path.split('?')[0], code)
        super().log_request(code, size)

    def authorized(self):
        h = self.headers.get('Authorization', '')
        if not h.startswith('Basic '):
            return False
        try:
            user, _, pw = base64.b64decode(h[6:], validate=True).decode().partition(':')
        except (ValueError, UnicodeDecodeError):
            return False
        ok_user = hmac.compare_digest(user.encode(), WEB_USER.encode())
        ok_pw = hmac.compare_digest(pw.encode(), WEB_PASSWORD.encode())
        return ok_user and ok_pw

    def send(self, code, body=b'', ctype='text/plain; charset=utf-8', headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False), 'application/json; charset=utf-8',
                  {'Cache-Control': 'no-store'})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/healthz':
            return self.send(200, 'ok')
        if path.startswith('/relaypl/') and self.client_address[0] == '127.0.0.1':   # Caddy's requests come from elsewhere
            try:
                text = relay_pl(path[len('/relaypl/'):].removesuffix('.m3u8'))
            except (OSError, ValueError) as e:
                return self.send(502, f'YouTube playlist: {type(e).__name__}')
            return self.send(404, 'no such pull') if text is None else self.send(
                200, text.encode(), 'application/vnd.apple.mpegurl', {'Cache-Control': 'no-store'})
        if not self.authorized():
            return self.send(401, 'login required', headers={'WWW-Authenticate': 'Basic realm="live-clip", charset="UTF-8"'})
        try:
            if path in ('/', '/index.html'):
                return self.send(200, (HERE / 'index.html').read_bytes(), 'text/html; charset=utf-8',
                                 {'Cache-Control': 'no-store'})
            if path == '/live':                 # paste a link, pick channels, Go Live: for people who run a live, not the server
                return self.send(200, (HERE / 'live.html').read_bytes(), 'text/html; charset=utf-8', {'Cache-Control': 'no-store'})
            if path == '/api/state':
                return self.json(build_state())
            if path == '/api/clips':
                return self.json(load_clips()[:300])
            parts = path.strip('/').split('/')
            if len(parts) == 4 and parts[0] == 'hls':
                return self.serve_hls(*parts[1:])
            if len(parts) == 3 and parts[0] == 'show-thumb' and CLIP_ID_RE.match(parts[1]) and CLIP_ID_RE.match(parts[2]):
                try:
                    raw = show_thumb_path(parts[1], parts[2]).read_bytes()
                except FileNotFoundError:
                    return self.send(404, 'no thumbnail')
                return self.send(200, raw, 'image/png' if raw[:4] == b'\x89PNG' else 'image/jpeg',
                                 {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
            if path == '/logo-builtin.png':     # the picture on the page's "THE STANDARD" choice (missing = 404, the button says it)
                try:
                    return self.send(200, LOGO_BUILTIN.read_bytes(), 'image/png', {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
                except FileNotFoundError:
                    return self.send(404, 'no built-in logo')
            if len(parts) == 3 and parts[0] == 'logo' and NAME_RE.match(parts[1]) and (
                    parts[2] in ('preview.png', 'logo.png', 'live.jpg') or (LOGO_GFX and (parts[2] == 'gfx.png' or re.fullmatch(r'g-[0-9a-f]{32}\.png', parts[2])))):
                try:
                    # gfx.png: the stage's drawn picture, what the encoder lays over the stage's; g-<id>.png: one graphic, small
                    raw = (logo_live(parts[1]) if parts[2] == 'live.jpg' else gfx_paths(parts[1])[1].read_bytes() if parts[2] == 'gfx.png'
                           else gfx_paths(parts[1], parts[2][2:-4])[1].read_bytes() if parts[2].startswith('g-')
                           else logo_paths(parts[1])[0].read_bytes() if parts[2] == 'logo.png'      # as uploaded
                           else logo_paths(parts[1])[2].read_bytes())
                except FileNotFoundError:
                    return self.send(404, 'no logo')
                except ClipError as e:
                    return self.json({'error': str(e)}, 409)
                return self.send(200, raw, 'image/jpeg' if parts[2] == 'live.jpg' else 'image/png',
                                 {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
            if len(parts) == 5 and parts[0] == 'fbpreview' and CLIP_ID_RE.match(parts[2]):
                try:
                    code, ctype, body = fb_preview(parts[1], parts[2], parts[3], parts[4], urlparse(self.path).query)
                except YTError as e:
                    return self.json({'error': str(e)}, 502)
                return self.send(code, body, ctype, {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
            if len(parts) == 3 and parts[0] == 'clips' and parts[2] == 'download':
                return self.download(parts[1])
            self.send(404, 'not found')
        except BadRequest as e:
            self.json({'error': str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_hls(self, stream, session, fname):
        d = session_dir(stream, session)
        if fname == 'index.m3u8':
            text = (d / 'index.m3u8').read_text()
            live = time.time() - (d / 'index.m3u8').stat().st_mtime < LIVE_SECONDS
            # some browsers can't parse "+0000"; give hls.js "+00:00"
            text = PDT_OFFSET_RE.sub(r'\1:\2', text)
            if not live and '#EXT-X-ENDLIST' not in text:
                text = text.rstrip('\n') + '\n#EXT-X-ENDLIST\n'  # ended: let the player treat it as VOD
            body, headers = text.encode(), {'Cache-Control': 'no-store'}
            if 'gzip' in self.headers.get('Accept-Encoding', ''):
                body, headers['Content-Encoding'] = gzip.compress(body, 5), 'gzip'
            return self.send(200, body, 'application/vnd.apple.mpegurl', headers)
        if not SEG_RE.match(fname):
            raise BadRequest('ชื่อไฟล์ไม่ถูกต้อง')
        try:
            data = (d / fname).read_bytes()
        except FileNotFoundError:
            return self.send(404, 'segment rolled out of the buffer')
        self.send(200, data, 'video/mp2t', {'Cache-Control': 'private, max-age=86400'})

    def download(self, cid):
        clip = load_clip(cid)
        f = None
        if clip.get('local'):
            try:  # opened before any header: a clip deleted right now is a 404, not a 200 that breaks off
                f = clip_path(cid, 'mp4').open('rb')
            except FileNotFoundError:
                pass
        if f:
            with f:
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Content-Length', str(os.fstat(f.fileno()).st_size))
                self.send_header('Content-Disposition', content_disposition(clip['name']))
                self.end_headers()
                if self.command != 'HEAD':
                    shutil.copyfileobj(f, self.wfile, 1024 * 1024)
            return
        if clip.get('s3_key') and S3_ON:
            return self.send(302, '', headers={'Location': presign(clip), 'Cache-Control': 'no-store'})
        self.send(404, 'ไฟล์คลิปนี้ไม่มีแล้ว', )

    def do_POST(self):
        if not self.authorized():
            return self.send(401, 'login required', headers={'WWW-Authenticate': 'Basic realm="live-clip", charset="UTF-8"'})
        origin = self.headers.get('Origin')
        if origin and urlparse(origin).netloc != self.headers.get('Host'):
            return self.json({'error': 'cross-origin request refused'}, 403)
        if not self.headers.get('Content-Type', '').startswith('application/json'):
            return self.json({'error': 'Content-Type must be application/json'}, 415)
        try:
            n = int(self.headers.get('Content-Length') or 0)
            # a live set's thumbnail is an image (base64 in JSON, at most SHOW_THUMB_MAX); every other request is small
            if n > (SHOW_THUMB_MAX * 4 // 3 + 4096 if urlparse(self.path).path.endswith('/thumb')
                     else LOGO_MAX_BYTES * 4 // 3 + 4096 if urlparse(self.path).path.endswith('/logo')
                     else GFX_MAX_BYTES * 4 // 3 + 4096 if LOGO_GFX and urlparse(self.path).path.endswith('/gfx') else 10_000):
                raise BadRequest('request too large')
            body = json.loads(self.rfile.read(n) or b'{}')
            if not isinstance(body, dict):
                raise BadRequest('body must be a JSON object')
            path = urlparse(self.path).path
            parts = path.strip('/').split('/')
            if path == '/api/clips':
                return self.json(create_clip(body), 201)
            if len(parts) == 4 and parts[:2] == ['api', 'clips'] and parts[3] == 'retry':
                return self.json(retry_clip(parts[2]))
            if len(parts) == 4 and parts[:2] == ['api', 'clips'] and parts[3] == 'delete':
                return self.json(delete_clip(parts[2], {k: body[k] for k in ('status', 'failed_stage', 'local') if k in body}))
            if path == '/api/replays':
                return self.json(create_replay(body), 201)
            if len(parts) == 4 and parts[:2] == ['api', 'replays'] and parts[3] == 'stop':
                if not CLIP_ID_RE.match(parts[2]):
                    raise BadRequest('รหัส replay ไม่ถูกต้อง')
                return self.json(stop_replay(parts[2]))
            if len(parts) >= 4 and parts[:2] == ['api', 'restream']:
                return self.json(self.restream(parts[2], parts[3:], body))
            if len(parts) >= 3 and parts[:2] == ['api', 'relay']:
                return self.json(self.relay(parts[2:], body))
            if path == '/api/settings':
                for key in DEFAULTS:
                    if key in body:
                        set_setting(key, body[key])
                return self.json({k: get_setting(k) for k in DEFAULTS})
            self.json({'error': 'not found'}, 404)
        except Forbidden as e:
            self.json({'error': str(e), 'pin': True}, 403)
        except OSError as e:
            log.exception('POST %s could not write', self.path.split('?')[0])
            self.json({'error': f'เขียนไฟล์บนเซิร์ฟเวอร์ไม่ได้ ({type(e).__name__}) คำสั่งนี้อาจยังไม่ได้ทำ ตรวจพื้นที่ดิสก์'}, 500)
        except ClipError as e:
            self.json({'error': str(e)}, 409)
        except (BadRequest, ValueError) as e:
            self.json({'error': str(e)}, 400)

    def restream(self, stage, rest, body):
        check_pin(body)   # every restream action, before anything else
        restream_file(stage)   # refuses an odd stage name
        ids = body.get('ids')
        if rest in (['start'], ['stop']):
            if not isinstance(ids, list) or not 0 < len(ids) <= 8 or not all(
                    isinstance(i, str) and CLIP_ID_RE.match(i) for i in ids):
                raise BadRequest('ids ต้องเป็นรายการรหัสปลายทาง')
            if rest == ['stop']:
                return {'results': stop_restream(stage, ids)}
            kinds = body.get('kinds')
            return {'results': start_restream(stage, ids, [k for k in kinds if isinstance(k, str)] if isinstance(kinds, list) else [])}
        if rest == ['dest']:
            if body.get('id') is not None and not (isinstance(body['id'], str) and CLIP_ID_RE.match(body['id'])):
                raise BadRequest('รหัสปลายทางไม่ถูกต้อง')
            return save_restream_dest(stage, body)
        if len(rest) == 3 and rest[0] == 'dest' and rest[2] == 'delete' and CLIP_ID_RE.match(rest[1]):
            delete_restream_dest(stage, rest[1])
            return {'ok': True}
        if len(rest) == 3 and rest[0] == 'dest' and rest[2] == 'logo' and CLIP_ID_RE.match(rest[1]):
            return tick_logo(stage, rest[1], body.get('on'))
        if rest == ['pin']:
            return {'ok': True}   # the page checks a typed PIN before keeping it
        if rest == ['logo']:
            return save_logo(stage, body)
        if rest == ['gfx']:
            return save_gfx(stage, body)
        if rest == ['show']:
            return save_show(stage, body)
        if len(rest) == 3 and rest[0] == 'show' and CLIP_ID_RE.match(rest[1]):
            if rest[2] == 'start':
                kinds = body.get('kinds')
                return show_start(stage, rest[1], [k for k in kinds if isinstance(k, str)] if isinstance(kinds, list) else [])
            if rest[2] == 'stop':
                return show_stop(stage, rest[1])
            if rest[2] == 'golive':
                return show_golive(stage, rest[1])
            if rest[2] == 'thumb':
                return show_thumb(stage, rest[1], body)
            if rest[2] == 'delete':
                delete_show(stage, rest[1])
                return {'ok': True}
        raise BadRequest('ไม่รู้จักคำสั่ง restream นี้')


    def relay(self, rest, body):
        check_pin(body)   # every relay action, like Restream: it can put a stage on the public channels
        if rest == ['pin']:
            return {'ok': True}
        if rest == ['link']:
            return relay_link(body)
        if rest == ['source']:
            if body.get('id') is not None and not (isinstance(body['id'], str) and CLIP_ID_RE.match(body['id'])):
                raise BadRequest('รหัสรายการไม่ถูกต้อง')
            return save_relay_source(body)
        if len(rest) == 3 and rest[0] == 'source' and rest[2] == 'delete' and CLIP_ID_RE.match(rest[1]):
            delete_relay_source(rest[1])
            return {'ok': True}
        if len(rest) == 2 and CLIP_ID_RE.match(rest[0]):
            if rest[1] == 'start':
                return start_relay(rest[0], by='user', auto=bool(body.get('out')))
            if rest[1] == 'stop':
                return stop_relay(rest[0])
            if rest[1] == 'find':
                return relay_try(rest[0])
        raise BadRequest('ไม่รู้จักคำสั่ง relay นี้')


def check_config():
    problems = []
    if not WEB_USER or len(WEB_PASSWORD) < 12:
        problems.append('WEB_USER and WEB_PASSWORD (12+ chars) are required')
    if not MEDIAMTX_API_PASS:
        problems.append('MEDIAMTX_API_PASS is required')
    for k in ('WEB_PASSWORD', 'SRT_PASSPHRASE', 'MEDIAMTX_API_PASS'):
        if 'change-me' in os.environ.get(k, ''):
            problems.append(f'{k} still has the example value')
    if RESTREAM_PIN and not re.fullmatch(r'[A-Za-z0-9._~-]+', MEDIAMTX_API_PASS):
        problems.append('MEDIAMTX_API_PASS must be letters, digits or . _ ~ - when RESTREAM_PIN is set: '
                        'Restream puts it in an SRT streamid, where : & = and friends change its meaning')
    if RESTREAM_PIN and (len(RESTREAM_PIN) < 12 or RESTREAM_PIN.isdigit()):
        problems.append('RESTREAM_PIN must be 12+ characters and not only digits (or unset to keep restream off): '
                        'any holder of the shared web login can try values')
    partial = [k for k in S3_REQUIRED if not S3[k]]
    if 0 < len(partial) < len(S3_REQUIRED):
        problems.append('S3 is half-configured, missing: ' + ', '.join('S3_' + k for k in partial))
    if LOGO_CANVAS and LOGO_FPS not in ('', '25', '30', '50', '60'):
        # (canvas_fill cuts every piece to whole AAC frames: 24/48 fps would make 5.3 s pieces, 29.97 is no int at all)
        problems.append(f'LOGO_FPS must be empty, 25, 30, 50 or 60 (got {LOGO_FPS!r})')
    if problems:
        raise SystemExit('live-clip refuses to start: ' + '; '.join(problems))


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    check_config()
    for d in (DVR, CLIPS, SETTINGS, REPLAYS, RESTREAM, RELAY):
        d.mkdir(parents=True, exist_ok=True)
    recover_interrupted()
    recover_replays()
    shutil.rmtree(LOGO_TMP, ignore_errors=True)     # (logo feeds of the run before: every encoder starts its own)
    if LOGO_GFX:
        gfx_boot()       # before the resume: a logo channel that carries on needs its stage's picture
    resume_restreams()
    resume_relays()      # after the pushes: a relay never arms outputs again on a restart
    threading.Thread(target=janitor_loop, daemon=True).start()
    threading.Thread(target=replay_watch_loop, daemon=True).start()
    threading.Thread(target=restream_watch_loop, daemon=True).start()
    threading.Thread(target=relay_loop, daemon=True).start()
    threading.Thread(target=show_loop, daemon=True, name='shows').start()
    threading.Thread(target=relay_tools, daemon=True).start()
    threading.Thread(target=yt_startup, daemon=True, name='ytapi-check').start()
    threading.Thread(target=fb_startup, daemon=True, name='fbapi-check').start()
    port = int(os.environ.get('PORT', '8080'))
    log.info('live-clip on :%d, storage=%s, logo canvas %s, graphics %s', port, 'wasabi' if S3_ON else 'local only',
             f'ON (LOGO_FPS {LOGO_FPS or "from the stage"})' if LOGO_CANVAS else 'off', 'ON' if LOGO_GFX else 'off')
    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()


if __name__ == '__main__':
    main()
