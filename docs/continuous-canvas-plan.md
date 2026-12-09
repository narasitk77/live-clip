# Continuous canvas plan for logo channels (live-clip)

## 1. Verdict

**Pick design 1 (output-side switcher: Python writes the playlist the pushes read) as the core, with grafts from 2 and 3 plus fixes I found today.**

| Criterion | 1 HLS filler | 2 Python frame clock | 3 GStreamer |
|---|---|---|---|
| (1) Platform connection never drops | Strongest. Source drop, re-pull, resolution change and encoder crash/slowness are all hidden. Only a fatal logo error or the app dying ends it. | Hides the source, but the encoder (E) dying still reconnects every channel. | Hides the source, but the canvas process dying reconnects. |
| (2) A/V sync | Re-anchored at each join, residual about 1 AAC frame, does not accumulate. The mechanism is verified in FFmpeg source (below). | Best: frame/sample counting, no joins at all. | Not measured at all. |
| (3) CPU on a box that starved on 9 Dec | Same as today (one encoder). Lower during an outage. | +0.15–0.35 core, +90 MB RAM, 93 MB/s raw video through the web process twice. | Similar, plus a new 150–250 MB toolchain. |
| (4) Build/test in this repo's style | Closest to run_logo (spawn ffmpeg writing HLS into a dir). The fake ffmpeg just writes files. Core plus tests fit in 1 day. | New IPC (pass_fds, F_SETPIPE_SZ). Needs a 3-role fake and a 1 h deadlock soak. | Fake gst-launch, `-v` parsing, push input changes from HLS to TCP. 4–5 days. |
| (5) Failures made loud | Yes | Yes | Yes, but a new failure class: gdkpixbufoverlay passes through silently if `location` is missing. |
| (6) Logo channels never go out without the logo | Yes: the pushes only read out.m3u8; slate overlays the logo; hold is a frame of the canvas. | Yes | Yes, but depends on that assert. |

Why not 2: what the owner asked for is "never drops", and design 1 also covers encoder trouble (the actual cause of the 7 restarts on 9 Dec) without spending CPU. Design 2's no-joins advantage is real; it is the Plan B if measurement M3 fails.

Why not 3: it replaces the whole ffmpeg toolchain whose behaviour this repo measured case by case (the README's "ห้ามถอย" list), plus 4–5 days and the largest set of unknowns.

**Grafts on top of design 1:**
- **From design 3:** pin the base image by digest and add a build-time check. Keep the old path behind a flag. Removing run_logo needs your go-ahead (rule 3).
- **From design 2:** do not air the slate before the stage has ever had live picture. The first feed waits for 3 live segments, exactly as today.
- **Fixes found today:** two bugs in design 1's rules, a hold limit that was too short, and a missing "ahead" rule (sections 2 and 3).

## 2. What I verified today (not guessed)

1. **The production image is not on the ffmpeg the README measured.**
   - `sha-c39987f` (the pin in `docker-compose.cloud.yml`, built 2026-12-08 15:27 UTC) is built on `alpine-minirootfs-3.25.0`. I read its config history from GHCR.
   - pkgs.alpinelinux.org lists ffmpeg **9.1-r0** for v3.25 and **8.1.4-r0** for v3.24.
   - `python:3.12-alpine` (amd64) has the same digest as `3.12-alpine3.25` (`sha256:fbf2c61c…`).
   - `sha-551ed69` (00:33 UTC on 8 Dec) was still 3.24.4. `sha-94fab7d` (05:53 UTC) was already 3.25.0.
   - CI (`.github/workflows/docker-build.yml`) has no build cache, so every build takes whatever the base is that day.
   - Consequences:
     - The README's "measured on ffmpeg 8.1.4, 7 Dec" facts (`-reinit_filter 0`, PNG colour tags, `-live_start_index -3`) have not been checked on production's ffmpeg.
     - The rule "a resolution change must end the encoder, not drop the logo" is therefore unverified in production right now, regardless of this work.
     - The 9 Dec CPU numbers were measured on 9.1.
2. **FFmpeg (master) behaves the way design 1 relies on:**
   - The hls demuxer declares `AVFMT_TS_DISCONT`.
   - `ts_discontinuity_detect` corrects a jump when `|delta| > dts_delta_threshold` (10 s) or when a timestamp goes backward by more than 0.1 s. The offset is file-wide (`d->ts_offset_discont`).
   - `readrate_sleep` paces on the corrected `ds->dts`.
   - hls.c keeps one mpegts sub-demuxer across segments and does not re-stamp TS packets. `#EXT-X-DISCONTINUITY` is only bookkept (for subtitles).
   - A broken continuity counter becomes a "corrupt input packet" warning; the packet is not dropped.
   - `max_reload` defaults to 100, but `logo_input` already sets 1000.
3. **Simulating design 1's rules** (`/private/tmp/claude-505/-Users-narasit-Desktop-Google-Drive-Project/e27435bc-1842-4767-b0df-f147b3b920fc/scratchpad/canvas/tick_sim.py`) found:
   - **Bug A:** when the encoder ends at EOF, the rules fall through to the slate before the hold render has even started. Viewers never see the frozen last frame.
   - **Bug B:** the "ahead" check must come before publishing a segment, otherwise a burst grows e to 15 s.
   - **A 4 s hold is too short.** A relay re-pull of about 3 s plus 4 s of encoder start shows 4 s of hold, then a slate flash. 8 s gives hold only.
   - After the fixes, all 8 scenarios pass with e between −2.25 and 3.0 s (9 for a 2× burst), and the rules hold: no hold after slate in one outage, and nothing from an instance after it is cut.
4. **Repo facts:**
   - `start_restream` refuses a stage that is not flowing (app.py:1862–1871).
   - The `RECONNECT_MIN` give-up is at :1636.
   - The "waiting over 60 s" bar is at :1402.
   - Live-set readiness is checked at :3015 / :3518 / :3522.
   - The `replay_check_joins` comment confirms that `-c copy` sends the first piece's SPS for the whole stream, so all pieces must share one SPS.

## 2b. Step 0 results (9 Dec, image ffmpeg 9.1 in a local arm64 container, `--network none`)

Scripts: `docs/canvas/joins_m3_m5.py` (M2/M3/M5/M7), `av_sync.py` (exact A/V measurement), `m4_reinit.py`, `audio_hole_m8.py`.
Run each with `docker run --rm --network none -v <dir>:/w -w /w --entrypoint python <image> /w/<script>` (the dir needs a `logo.png`).

- **M0:** ffmpeg 9.1. `-hls_ts_options` was renamed to **`-hls_segment_options`** (the old name is gone).
- **M1:** passed (README facts hold on 9.1).
- **M2:** SPS identical for A (1080p50 bt709, 48 k), B (720p30 untagged, 44.1 k), C, slate and hold, with `h264_metadata` forcing the VUI.
- **M4:**
  - A size change mid-stream (1080 → 720) does **not** end the instance on 9.1. All 301 output frames are 1920x1080, 0 irregular steps, and the logo is intact (checked by eye).
  - A sample-rate change (48 → 44.1 kHz) **ends** it (rc 234, "Invalid argument"). Both outcomes are safe.
- **M6:** hold render 0.12 s (Mac). `-sseof` and an input `-ss` on a 2 s TS give **no frame** on 9.1. Use `-i last_piece` + `reverse,trim=end_frame=1,…`.
- **M7:** fillers ~80001.4 s, instance ~1.42 s, as designed.
- **M3 with design 1's join mechanism FAILED on A/V sync.**
  - Video was clean, but audio had a duplicate DTS at every join.
  - Lip sync moved by **21–450 ms** across joins, depending on which stream's packet came first.
  - Cause, read in `fftools/ffmpeg_demux.c` `ts_discontinuity_detect`:
    - The correction takes delta from whichever stream's packet arrives first after the jump, then applies it to all streams.
    - Every fresh encode (each filler, and the first segment of each instance) starts with an AAC priming packet 1024 samples before its video.
    - So audio and video get different deltas, and the join shifts one against the other.
- **Fix, measured (replaces "fillers at 80000 + DISCONTINUITY + the push corrects"): the publisher re-times every piece onto one continuous output timeline.**
  - One `ffprobe` gives the piece's first video pts, frame count and first audio pts. Then one copy remux:
    `ffmpeg -copyts -i piece -map 0 -c copy [-bsf:a noise=drop=not(n)] -output_ts_offset <T - v0> -muxdelay 0 -muxpreload 0 -mpegts_copyts 1 -mpegts_flags +initial_discontinuity -f mpegts pub/pNNNNNN.ts`
  - The bsf drops the priming packet only when the first audio pts is before the first video pts.
  - T advances by frames/fps. Each piece's audio is anchored to its own video, so nothing can accumulate.
  - The playlist has **no** `#EXT-X-DISCONTINUITY`, and the push corrects nothing.
  - Without `+initial_discontinuity`, the last video frame of every piece is flagged "corrupt" (hls.c feeds one mpegts demuxer, and the continuity counter restarts per file). With it: 0.
  - Result, 3 starts (on live / at a join / on a filler), live A ×5 → hold ×8 → slate ×10 → B ×5 → slate ×3 → C ×5:
    - video and audio irregular steps 0, backward 0
    - "timestamp discontinuity" 0, corrupt 0
    - "Resumed reading" 0 once the test's publisher kept 9 s ahead of the *reader*
- **M5 (exact frame/sample times; the first harness padded frames because rawvideo defaults to CFR, and over-reported by ~40 ms):**
  - Constant **−17 to −19 ms** (audio early) in A, B and C after 20+ joins. It does not accumulate.
  - The first flash after each cut is +21/+23 ms: the priming packet of a new source is dropped.
  - The −19 ms already appears with rawvideo + PCM output, so it comes from the ffmpeg CLI decoding the source's AAC. Today's `logo_cmd` has it too.
  - It is below the ~45 ms threshold where audio-early becomes noticeable. Not compensated (an `adelay` would only be right for 48 kHz AAC sources).
- **Filler length** must make the audio length equal the video length exactly, or the remux leaves an overlap or gap at the next join:
  - 25 fps: 24 frames = 0.96 s = 45 AAC frames
  - 30 fps: 32 frames = 1.0667 s = 50 AAC frames
  - audio `atrim=end_sample=<frames/F*48000>`
  - Instance segments need no alignment: inside one instance the remux offset stays constant.
- **M8:** the source's audio stops while its video continues:
  - a 6 s hole: the instance writes **nothing** for the whole hole (the muxer waits to interleave). When audio returns, `async=1` fills silence and the backlog comes out in one burst.
  - a hole over 10 s: the input's own `ts_discontinuity_detect` re-bases the timestamps (and `-re` pacing bursts).
  - So `late` must be worded "ต้นทางภาพหรือเสียงขาด", not "CPU ไม่พอ". The speed-under-0.98 wording must also allow for an audio hole.
- **Still to do:** M9 (CPU on the VM, idle window, your go-ahead). M10 is optional.

**What changes in step 2 because of this:**
- `canvas_publish`: re-time (above) instead of `os.link`, and no DISCONTINUITY tags.
- Fillers: drop `-output_ts_offset 80000` and `CANVAS_FILL_TS`. Use the frame counts above (`-frames:v`) and the trimmed audio.
- `run_push`: "timestamp discontinuity" / "corrupt input packet" are now expected to be **0**, so any count is a fault signal. Log it loudly, not at 1/100/1000.
- `-hls_segment_options` instead of `-hls_ts_options`.

### 2b, continued (9 Dec, after the end-to-end test): smooth delivery, the audio hole at a drop, filler cost

**Overrides section 3's "Rules" and step 2's `canvas_tick` / `canvas_publish` text.** An end-to-end test (MediaMTX stack,
a ticked push to a local RTMP sink, 10 stage drops) found the push's 'ไม่เรียบ' at 50 in 18 min (stalls of 0.4–2.3 s then
bursts), an audio hole of 51–197 ms at every live→hold switch, and fillers falling behind real time under load.

Measured on ffmpeg 9.1 (image built from this branch, arm64, `--network none`):
- **Why the push ran dry.** A push reads from 3 pieces back, at real time from the moment it connects (`-live_start_index
  -3`, `-readrate 1`, plus ffmpeg's 0.5 s initial burst), whatever the canvas does afterwards. Its margin is therefore
  `(3 pieces − 0.5) + e(t) − e(connect)`, e = published edge − now. e swung from +6.3 (an instance's start burst published
  at once) to +0.5 on the slate (−2.7 under load): every push that joined during an instance ran dry on the slate.
  **The level of e changes no push's margin, only its swing does** (sim: identical numbers for a lead of 1, 3 or 6 s).
- **noise bsf in the copy remux** (`docs/canvas/bsf_timeline.py`): with `-copyts -output_ts_offset X`, a `drop=`
  expression's `pts` is on the **input** timeline (before the offset), `tb` = 1/90000; `n` counts each stream's packets
  from 0 in file order. An output `-to` is on the input timeline too and keeps an audio packet that straddles it.
- **Cost of one publish** (`docs/canvas/publish_cost.py`, a 1.92 s 1080p piece at 4.5 Mbit/s): ffprobe ~70 ms, copy remux
  ~70 ms idle; with `--cpus 2` and two 1080p x264 encodes alongside: probe ~95 ms, remux median 0.1–0.8 s, max 1.6 s.
  It is per process, not per second of video (a 0.96 s piece costs the same). Done at the moment a piece is due, all of
  it comes off every push's margin.
- **The EOF audio hole:** at EOF an instance's last segment can carry 50–200 ms more picture than sound (the end-to-end
  test; reproduced here with a source whose sound stops 150 ms early: 4–5 frames over). Inside an instance segments end
  together (a segment is whole AAC frames: 48 frames at 25 fps = 90, 64 at 30 = 100).

The rule now (`docs/canvas/tick_sim.py`, ported to `app.canvas_tick` as is; `canvas_tick` gets `e − CANVAS_LEAD`):
- **Gate:** every piece, live or filler, goes out only while e < `CANVAS_LEAD` (env, default 3). Live pieces wait in the
  instance's queue, fillers likewise; e sits in [lead − tick, lead + one piece] in every state.
- **Relative thresholds:** cut `late` at lead − 1.5 (`CANVAS_LATE` 1.5, was 2: the push's budget), and what replaces it
  goes out in the same tick; speculative hold at lead − 0.5; hold wait until lead − 1.5. `ahead` = more than
  `CANVAS_AHEAD` (10) s waiting in the instance's queue (an instance start burst of ~6 s only waits).
- **Anchor:** real time for the canvas starts at its first feed, the piece just published being the one playing. A fixed
  anchor would wait for content an instance with no start burst never delivers (and cut it "late"), or hold back what the
  first push already counts on after a big burst.
- **Fillers are one instance segment long** (one GOP: 1.92 s at 25 fps, 2.13 s at 30). With half-length fillers a push that
  joins on the slate starts only ~2.9 s back and the slate's own steps leave it ~1.2 s, nothing for a slow filler.
- **The next piece is re-timed ahead, off the tick** (`canvas_stage`): the head of the queue, or the filler the rule would
  pick when no instance delivers. The gate then lands it with a rename. Its key is (seq, frames so far, path, size,
  mtime_ns, last-piece flag); a different next piece replaces it and its file is removed, never aired; a stage that
  failed raises at the gate like any failed piece.
- **Each filler is probed once** (`canvas_probe`, an `lru_cache` keyed by path, size, mtime_ns; live pieces bypass it).
- **Ends trimmed together** (`canvas_retime`): the longer stream's last packets are dropped with `noise=drop=gte(n,K)` so
  that sound and picture end within half an AAC frame - the picture's always, the sound's only on a filler or an
  instance's last piece (inside an instance the next segment carries that sound on). T advances by the frames kept; the
  hold is rendered from the published (trimmed) piece. `canvas_enc` adds `-bf 0` (ultrafast has none anyway) so the
  last packets in file order are the last frames. An instance's last piece with no sound left is not aired (logged);
  any other piece without sound is a fault.
- **Connect guard:** `logo_feed` makes a push wait (2–6 s, right after a drop only) while the 3 pieces it would start from
  include an instance's short last piece (sum < 3 × the longest − 0.5 s): from a 0.05 s piece it would have ~2 s less to
  go on for as long as it runs.
- **Stuck** = the edge `CANVAS_STUCK` (4) s under the lead (was: 4 s behind real time).

Sim (`tick_sim.py`, a push connecting at every moment after the first feed, margin ≥ 1 s asserted): the old rule (with
its half-length fillers) in the same harness stays under 1 s in 12 of 14 scenarios and runs a push dry in 8 (freeze,
0.9x instance, flapping, 10 drops, the three 0.7x filler cases, load: down to −11.2 s at 25 fps); only "steady" and "no
start burst" pass. The new rule: ≥ 1.0 s everywhere (lowest: slow hold render 3 s / freeze / 0.9x instance 1.52–1.58 s at 25 fps); fillers at
0.7x real time for 3 s starting anywhere from 4 s into an outage ≥ 1.49 s (25 fps) / 2.62 s (30 fps). **Limit:** 0.7x
inside the first ~4 s of an outage, before its first filler can be re-timed ahead (the hold must be rendered first),
leaves −0.49 s at 25 fps (+1.26 at 30): a stall of about one re-time.

End to end (`docs/canvas/canvas_real.py`: the app's own run_canvas, 3 real copy pushes - one at canvas birth, one started
mid-instance, one dropped and reconnected mid-slate -, the stage read with a 6 s start burst, live A (its sound 150 ms
short) / B (720p30 44.1 kHz), 5–7 EOFs of which half with a stage drop, ffmpeg 9.1, arm64 Mac):

| run | 'ไม่เรียบ' (all pushes) | reader margin, min (birth / mid / reconnect) | audio at the 6–15 switches per push | video irregular | A/V | fillers |
|---|---|---|---|---|---|---|
| 25 fps | 0 | 3.04 / 3.46 / 4.47 s | −2 … 0 ms | 0 | −17 … −19 ms (+21/+23 first flash after a new source) | e 4.67–4.91 after each |
| 30 fps | 0 | 3.48 / 3.97 / 4.46 s | −9 … +6 ms | 0 | −13 ms (+21/+24 first flash) | e 4.88–5.11 |
| 25 fps, `--cpus 2` + a 1080p encode alongside (×2, 5 and 7 EOFs) | 0 | 2.89 / 2.93 / 4.01 s | −2 … 0 ms | 0 | −19/−20 ms | slate re-time p95 ≤ 91 ms, max 216 ms |
| 30 fps, same load | 0 | 3.69 / 3.51 / 4.41 s | −9 … +6 ms | 0 | −13 ms | slate re-time p95 74 ms, max 295 ms |

- Retries 0 on every push except the one dropped on purpose, joins (discontinuity/corrupt) 0, no canvas fault, no cut.
  One exception, not reproduced in 3 more load runs: in the first loaded 25 fps run push 1 reconnected once at ~72 s,
  with its margin ≥ 3.48 s and no 'Resumed reading' (so not starved by the canvas); the harness did not print its reason
  then (it does now). Suspect the per-push watchdog under CFS throttling.
- An EOF while the stage still flows (a re-pull) now needs no filler at all when the new instance's start burst arrives in
  time (0 fillers idle; 1 hold under load).
- Trimmed: A's last piece 17/21 frames (25 fps) / 20/25 (30 fps) for its 150 ms of missing sound; B's last piece one
  audio packet. Re-time cost ahead: live median ~80 ms (p95 ~0.3 s under load), fillers ~50 ms; hold render ≤ 0.40 s,
  slate render ≤ 0.84 s under load.
- Re-run all of this (and `tick_sim.py`) after changing a canvas rule or command, and before any ffmpeg upgrade.

### 2b, continued (9 Dec, evening): the first seconds after live returns, root cause and fix

The end-to-end test had seen the first flash after a return lead its beep by 32-437 ms (or no beep), flash spacing 1.08-2.3 s.
Measured on ffmpeg 9.1 / MediaMTX 1.21.2 (local stack: the app's own path, a real Relay of a YouTube live, synthetic flash/beep
sources published over RTMP; an exact replica of `canvas_cmd` with a `-c copy` second output = what the instance's own demuxer got):
- **What an instance reads first:** MediaMTX gives a new reader the sound at once and the picture from the sender's next keyframe.
  The first video packet IS a keyframe (nothing is dropped by the decoder - the "mid-GOP decode" guess was wrong). Video started
  0.1-1.0 s after audio with a 1 s GOP source, 1.8-3.6 s with the YouTube live (TPchannel10, a keyframe every 5 s, 1080p30, 44.1 kHz).
- **Why the picture freezes:** ffmpeg's start offset is the earliest stream (audio). Then `fps=F:start_time=0` and, independently,
  ffmpeg's own CFR sync (`-fps_mode auto` = cfr for the HLS muxer) fill 0..first-frame with copies of the first frame; `aresample
  first_pts=0` keeps the sound where it is. The first frame thus shows early, frozen, over sound that has no picture. Per instance the
  first flash's beep offset equalled the measured audio lead within 1 ms (226 -> 227, 330 -> 331, 525 -> 525 ...), spacing = 1 + lead.
  At the sink (synthetic): 12/12 returns glitched, +226..+490 ms or no beep, spacing 1.23-1.83 s. Real YouTube source at the sink: the
  picture frozen 2.1-4.4 s after each of 7 returns (instance segments: copies of the first frame for 1.6-3.6 s = its audio lead).
- **Removing `start_time=0` alone changes nothing** (measured: video still starts at 0; the CLI's CFR sync pads it).
- **Fix:** no `start_time`; the instance gets `-fps_mode passthrough` (the fps filter is already CFR); `canvas_retime` drops every
  audio packet starting more than half an AAC frame before the piece's first frame (it used to drop the priming packet only).
- **Alignment is needed too:** `-force_key_frames expr:` counts `t` from the instance's FIRST frame (not from 0), so without
  alignment a late first frame puts every keyframe off the AAC grid: measured, each segment's sound ran 14.7 ms past its picture (it
  would overlap the hold after a late/ahead cut). `canvas_head` therefore starts at the first frame that also starts an AAC frame:
  `select=gt(selected_n\,0)+not(mod(round(t*F)\,P))`, P = 16 at 30 fps, 8 at 25 (<= 0.53 s of the first picture). Measured: every
  segment's sound and picture end together again (0.0 ms), the SPS is bit-identical to the slate's.
- **After the fix (same runs):** synthetic 12/12 returns (10 drops of 3-25 s, 2 sender freezes = late cuts): first flash -16..+14 ms
  from its beep, spacing 1.00 s; steady A/V -17..+15 ms; one sink session, 0 arrival stalls, 0 irregular video steps, audio steps at
  switches within half an AAC frame (as before), push warnings 0. The return is later by the stretch that used to be frozen (the
  hold/slate covers it), and what returns is moving live picture with its own sound.
- **Guard for an ffmpeg upgrade:** `docs/canvas/late_video.py` (offline, the image's own `canvas_cmd`/`canvas_retime`, a read whose
  sound leads its keyframe-first picture by 0.3-4.9 s at 30 fps/48 kHz and 25 fps/44.1 kHz; exit 1 on any failure). On 9.1 it passes;
  each half undone fails it: no `-fps_mode passthrough` (CFR sync) -> the picture starts at the sound's 0, beeps without flashes; no
  `select` -> inner segments' sound off their picture by +2.7..+18.7 ms depending on where the picture starts (the 14.7 ms above is one
  such case); the old priming-only drop -> the first published piece's sound starts 0.53-5.3 s before its picture. The first segment
  carries picture even with a 5.3 s lead (the HLS muxer does not cut an audio-only piece ahead of it).

## 3. Design decisions (where this differs from design 1's text)

- **Flag `LOGO_CANVAS`** (default 0). When 0, run_logo works exactly as today and `test_logo.py` stays unchanged and green. When 1, `logo_feed` starts `run_canvas` instead. run_logo is deleted later only with your go-ahead.
- **No slate before the first live picture.**
  - `logo_feed` returns a feed only after the first instance has published 3 live segments (6–9 s, as today). Fillers are only allowed after that (`c['ever']`).
  - Start and resume-after-restart behave exactly as today: wait for the stage, `RECONNECT_MIN` applies.
- **Hold up to 8 s** (`CANVAS_HOLD_S`, a tuning knob), then the slate. Hold is rendered as soon as an instance ends, or speculatively when e < −1. If it is not ready by e = −1.5, the slate goes out. Viewers never get a gap.
- **Rules:**
  - Cut `late` when e < −2.
  - Cut `ahead` when e > 8, checked before publishing.
  - Fillers when e < 0.5.
  - The playlist lists 12 pieces and keeps 16 on disk, so the reader stays inside the window even at e of about 9.
- **Audio is mandatory in the instance** (`-map [a]`, no `?`).
  - A video-only stretch of more than 10 s followed by audio returning would make the push correct the file-wide offset from the audio, which shifts the video timeline.
  - A stage without audio is already refused by `start_restream`.
- **Instance spawning:**
  - Immediately when the stage is flowing.
  - When MediaMTX cannot be asked (flow None), still try on backoff (2/5/10/20/30 s). The slate should not stay on air only because the API is unreachable.
  - At session start the rule is as today: 2 starts that never produced, or `LOGO_CONNECT` = refuse.
  - After the first live picture, the canvas never gives up by itself (slate plus bar).
- **No automatic stop on the slate**, as you asked. Alerts escalate instead (section 7).
- **Pin the base image** (step 1). ~~Set the code defaults `LOGO_PRESET='ultrafast'` and `LOGO_KBPS=4500`~~ - reverted after review: with
  `LOGO_CANVAS=0` the branch must behave exactly as main, so the defaults stay veryfast / 6000 here; changing them is a separate change for you
  to approve (production's `.env` is said to set ultrafast / 4500 already, which would make it a no-op there).
- **No apk packages added.** Only the image's own ffmpeg/ffprobe is used. The slate is a PNG committed to the repo; no fonts or drawtext.

## 4. Steps in order

### Step 0: measure on real ffmpeg first (gate: no code before this passes)

**Where:**
- Pull the exact production image (`docker pull ghcr.io/narasitk77/live-clip-web:sha-c39987f`) — the gh token can pull it, I read its manifest with it.
- Run `docker run --rm --network none -v "$PWD/canvasexp":/w -w /w --entrypoint python <image> /w/canvasexp.py`, following `scratchpad/logoexp/exp.py`.
- Never on 203.170.129.68.
- On this Mac, Docker Desktop has to be opened, which needs your OK. Run `docker ps -a` first: the old probook container (with real credentials) was stopped on 2 Nov.
- The Mac is arm64 and the image is amd64 (emulated): fine for checking behaviour, not for timing or CPU.
- For M6 timing, use x86 or build the same pinned Dockerfile natively for arm64.

**Sources:** generated with lavfi only (testsrc2 + sine): 1080p50 tagged bt709 48 kHz; 720p30 untagged 44.1 kHz; a 1 s flash/beep source; a 1080p→720p switch mid-file; an audio track that stops for 15 s.

**Measurements:**
- **M0 – toolchain:** `ffmpeg -version`. `-bsfs` contains `h264_metadata`. `-h muxer=mpegts` lists `initial_discontinuity`. `-h muxer=hls` lists `hls_ts_options`.
- **M1 – re-check the README's 7 Dec facts on 9.1:**
  - `-reinit_filter 0` still ends the encoder at a resolution change; check the logo pixel area of the last frames.
  - The PNG colour-tag lines match `LOGO_COLOUR_TAGS` exactly.
  - `-live_start_index -3` reads smoothly.
  - **Urgent even without the canvas.** If anything fails, pin 3.24 (8.1.4) instead of 3.25.
- **M2 – SPS/PPS identity:** compare instance (both sources) vs slate.ts vs hold.ts with `-c:v copy -bsf:v trace_headers -frames:v 1 -f null -`. They must be identical; a differing field goes into `h264_metadata`.
- **M3 – joins (the heart of it):**
  - A ~30-line script publishes out.m3u8 in real time: live ×5, hold ×8, slate ×10, new instance ×5, slate ×3, live ×5 (twice).
  - Run the exact push command (`logo_input` + `-map 0:v:0 -map 0:a:0? -c copy`) to `-f flv out.flv`. Start it 3 times, with the "3 back" piece being live, at a join, and on a filler.
  - Check with ffprobe `-show_packets`:
    - video dts steps by 1/fps, with at most 1 frame of slack at a join
    - audio steps by 1024/48000
    - no gap over 50 ms, no backward DTS
    - total duration equals wall time ±1% (no burst or freeze)
    - "timestamp discontinuity" lines equal the number of joins
    - "corrupt input packet" = 0 with `initial_discontinuity` (and count how many without it)
  - **If M3 fails, switch to Plan B:** use design 2's decoder→Python→encoder as the canvas source. Pushes, UI and most tests stay.
- **M4:** resolution change and 44.1→48 kHz change with the new normalising filter. The instance must END (record rc and the stderr line).
- **M5 – A/V sync:** flash/beep through instance + 20 joins + push. Offset ≤ 45 ms everywhere and not accumulating. The first segment must have no audio-only head (`fps start_time=0` + `aresample first_pts=0`).
- **M6:** hold render wall time while an instance is encoding: must be under 1.5 s, and it must be the last frame.
- **M7:** slate.ts first pts about 80001.4 s; instance first pts about 1.4 s.
- **M8 – audio stalls while video continues:** see whether the instance stops writing (interleave wait, 10 s) or writes video-only. This decides the wording of the `late` reason.
- **M9 – CPU, relative ratios:** new instance vs today's `logo_cmd` on the same machine, for 50→25, 50→30, 30→30 and 720→1080. Numbers on the VM only in an idle window with your go-ahead.
- **M10 (optional):** in a local MediaMTX container, does `overridePublisher` close existing readers? Both cases are handled; only the hold length differs.

### Step 1: separate small PR, the image pin

```dockerfile
FROM python:3.12-alpine3.25@sha256:5d6f524024bca435ef0e1202bdc601fa883718491fc0a53bd139d08aeef2d419   # or 3.24 if M1 fails
RUN apk add --no-cache "ffmpeg~9.1" deno && pip install ... \
 && ffmpeg -hide_banner -bsfs | grep -qx h264_metadata && ffmpeg -hide_banner -encoders | grep -q libx264
COPY app/app.py app/index.html app/logo-thestandard.png app/slate.png ./
```

- A missing slate.png or a changed ffmpeg minor version fails the build loudly.
- (Reverted: the `LOGO_PRESET` / `LOGO_KBPS` defaults in the compose files stay veryfast / 6000.) The compose files pass `LOGO_CANVAS`,
  `LOGO_FPS`, `CANVAS_HOLD_S`, `CANVAS_LEAD` to web (without them the flag could not be turned on from `.env` / Portainer).

### Step 2: code (app/app.py), about 400 lines

- **Constants:** `LOGO_CANVAS`, `CANVAS_W/H=1920,1080`, `CANVAS_TICK=0.25`, `FILL_LEAD=0.5`, `LATE=2`, `AHEAD=8`, `CANVAS_HOLD=float(env CANVAS_HOLD_S or 8)`, `HOLD_WAIT=-1.5`, `CANVAS_FILL_TS=80000` with `# ponytail:` (an instance alive over 22 h comes within 10 s of 80000; YouTube allows 12 h per live), `CANVAS_LIST, CANVAS_KEEP=12,16`, `CANVAS_STUCK=4`, `LOGO_FPS=env` (empty means auto), `LOGO_SLATE=HERE/'slate.png'`.
- **`logo_filter(cfg, head='[0:v:0]null')`:**
  - Still the one place the logo geometry is computed.
  - The logo is sized against the fixed width (`scale=w={1920*size//100}:h=-1`).
  - The canvas passes `head=[0:v:0]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:-1:-1,setsar=1,fps=F:start_time=0`.
  - The `save_logo` preview passes nothing (its base is already 1920x1080).
  - Keep the overlay's default pixel format.
- **`canvas_enc(F)`:** the one encode argument list, used verbatim by instance, slate and hold:
  `-c:v libx264 -preset LOGO_PRESET -pix_fmt yuv420p -b:v/-maxrate/-bufsize -g 2F -keyint_min 2F -force_key_frames expr:gte(t,n_forced*2) -sc_threshold 0 -bsf:v h264_metadata=video_full_range_flag=0:colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:chroma_sample_loc_type=0 -c:a aac -b:a 128k -ar 48000 -ac 2`
- **`canvas_cmd(stage, cfg, d, via, F)`** (logo_cmd stays for LOGO_CANVAS=0):
  - `-reinit_filter 0` + `restream_input`.
  - The filter above + `;[0:a:0]aresample=48000:async=1:first_pts=0[a]`, then `-map [v] -map [a]`, then `canvas_enc`.
  - HLS into `d/enc-K/`, with `hls_flags` today's set + `program_date_time`, so the existing `parse_playlist`/`SEG_RE` can read it, and `-hls_ts_options mpegts_flags=+initial_discontinuity`.
- **`canvas_slate_cmd`** and **`canvas_hold_cmd`** as in design 1:
  - Slate: `-loop 1 -framerate F -t 1 -i slate.png` + the stage logo through `logo_filter` + `anullsrc`.
  - Hold: `-sseof -0.3 -i <last published live piece>` → `trim=end_frame=1,loop=loop=-1:size=1,fps=F,trim=duration=1,setpts=PTS-STARTPTS`, no second logo overlay.
  - Both end with `-t 1 -output_ts_offset 80000 -mpegts_flags +initial_discontinuity -f mpegts`, write `.tmp` then `os.replace`, with `timeout=30`.
  - slate.png is our own committed file (checked by `png_check` in a test), not a user upload, so the "no `-loop`" rule for logos is not broken.
- **`canvas_fps(stage)`:**
  - `LOGO_FPS` if set.
  - Otherwise ffprobe `r_frame_rate` of the newest DVR segment of the stage (`iter_sessions`/`read_segments`): 25 or 50 → 25, otherwise 30.
  - Failure → 30 plus `rs_event`.
- **`canvas_tick(e, inst, hold, out)`:** a pure function, the fixed version from the sim. Ported into the test as is:

```python
def canvas_tick(e, inst, hold, out):
    producing = bool(inst and inst['alive'] and inst['produced'])
    if producing and e > CANVAS_AHEAD:
        return [('cut', 'ahead')]            # before publishing: a burst must not run the reader out of the window
    if inst and inst['ready']:
        return [('live', inst['ready'])]
    acts = []
    if producing and e < -CANVAS_LATE:
        return [('cut', 'late'), ('hold',)] if hold is None else [('cut', 'late')]
    if producing and e < -1 and hold is None:
        acts.append(('hold',))
    if producing or e is None or e >= CANVAS_FILL_LEAD:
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
```

- **`canvas_publish(c, src, dur, kind)`:**
  - `os.link` into `pub/p%06d.ts`.
  - Write out.m3u8 (`#EXTM3U`, `VERSION:3`, `TARGETDURATION:ceil(max dur)`, `MEDIA-SEQUENCE`, `#EXT-X-DISCONTINUITY` whenever the kind or instance changes) via `.tmp` + `os.replace`.
  - Delete pieces more than 16 back.
  - Update `edge`, `published_at`, `shown` (live/hold/slate), `since`, and the counters for the last 10 minutes.
- **`run_canvas(stage)`:** replaces run_logo when the flag is on. Same skeleton:
  - Setup: `logo_conf` (sha256), `canvas_fps`, dir, the free-space check with the new formula, slate render (failure = fatal at start).
  - 0.25 s loop: reap the instance → spawn (backoff) → read new segments → poll the hold job → `canvas_tick` → act → warnings.
  - Each tick is wrapped in try/except: bar plus continue.
  - `finally`: kill the instance and hold job, `rmtree`, `logo_drop` only at session end or fatal.
  - Fatal calls `stop_restream` with today's reason ("ใส่โลโก้ไม่ได้ … ไม่ส่งออกแบบไม่มีโลโก้แทน").
- **Instance stderr:** move run_logo's stderr loop (progress/speed, `logo_dec_line` makes the instance fatal, decode-error bar, DTS lines counted) into a shared `logo_read(enc, proc, d, stage)`. Both paths use it; the behaviour is unchanged and `test_logo.py` must stay green without edits.
- **`logo_feed`**: starts `run_canvas` when the flag is on, and returns out.m3u8 only when `c['ever']`.
- **`logo_ok`**: canvas alive and `now - published_at < CANVAS_STUCK`.
- **`logo_live`**: grabs from the newest published piece, so the page shows exactly what goes out, slate included.
- **`logo_view`** adds `canvas={shown, since, fps, speed, fills_10m, late_10m}`.
- **`run_push`:**
  - `holding = run['logo'] and canvas_holding(stage)` (flag on, `c['ever']`, session not over).
  - The stage-flow wait / `RECONNECT_MIN` at :1626 and the post-attempt check at :1757 run only when `not holding`.
  - Add a counter for `timestamp discontinuity` / `corrupt input packet` lines (`run['joins']`): not in the failure tail, logged at 1/100/1000.
- **`restream_watch_once`:**
  - With the flag on, the encoder `connect/stall/behind` checks are not used; those are judged inside `run_canvas`.
  - Add a bar when the canvas has `ever` and `published_at` is older than 4 s ("ตัวต่อภาพต่อเนื่องของเวที X ค้าง").
  - Per-push checks use the new `logo_ok`.
- **Live-set readiness** (:3015, :3518, :3522): a member with the logo tick whose canvas does not show `live` gives `(False, 'เวทียังไม่มีภาพสด (ช่องนี้ออกภาพพักอยู่)')`. This stops a set from auto-going live onto the slate.
- **`dest_view`:** expose `shown`/`since` on ticked rows.

### Step 3: tests (new app/test_canvas.py, same fake style; set `LOGO_CANVAS=1` and `LOGO_FPS=30` before `import app`)

- **Fake changes:**
  - The instance fake is recognised by an `enc-` output dir and writes a playlist with PDT.
  - Filler renders are recognised by `-output_ts_offset`: they write the file and exit 0 (plan `slatefail` exits 1).
  - The push fake is reused unchanged.
- **Tests:**
  1. `canvas_tick` table: the sim's scenarios, including bug A, bug B and the burst case. e stays in [−2.6, 4]; no hold after slate; nothing from an instance after it is cut.
  2. `canvas_publish`: playlist format, `DISCONTINUITY` at each change, window 12/16, hard link (same inode), no `.tmp` left behind.
  3. Stage drops while 2 ticked pushes run: each push fake is spawned once (`count-<key>` == 1); the playlist grows hold then slate; when the stage returns a new `enc-K` appears; rows go live→hold→slate→live; event lines record durations.
  4. Instance ends while the stage flows (`end0.5`): immediate respawn, at least 1 filler between the two instances, push not restarted.
  5. `freeze` → cut `late` within LATE + 1 tick; its later segments are never linked.
  6. `slow` → repeated `late` cuts → CPU bar with the count; pushes not touched.
  7. Logo invariant:
     - every slate command has the stage PNG as an input and the overlay from `logo_filter`
     - the hold command reads only pieces in `pub/`
     - a sha256 change at respawn stops ticked rows with "ใส่โลโก้ไม่ได้"
     - `badlogo` is fatal
     - the closing sweep "every ticked push read out.m3u8" covers the new playlist
  8. Same-encode guard: the `canvas_enc(F)` slice appears verbatim in all 3 command types; fillers carry `-output_ts_offset 80000` and `+initial_discontinuity`; the instance carries `hls_ts_options`, `-reinit_filter 0` and `-map [a]` (no `?`).
  9. Slate render fails at start → refused with the reason; an unticked row of the same stage starts with exactly today's SRT `-c copy` command.
  10. Push prints join lines → stays `streaming`, lines not in the tail, `joins` counted.
  11. `canvas_publish` raises once (monkeypatched) → bar, loop continues; watch flags the canvas stuck after 4 s.
  12. Long outage with `RECONNECT_MIN` shortened: ticked rows are NOT stopped and `canvas:<stage>` is in the bar; an unticked row of the same stage stops as today.
  13. Session end: stopping the last ticked row kills the instance and hold job and removes the dir.
  14. Live set: a member on the slate is not counted ready; auto Go Live waits and says why.
  15. Never live (instance never produces): today's rule (2 tries / `LOGO_CONNECT`) and no slate is ever published.
  16. Resume after restart with the stage down: waits like today and `RECONNECT_MIN` applies.
- All existing suites (README run line, with `LOGO_CANVAS` unset) stay green, and **no existing test is edited**.

### Step 4: UI and README

- index.html changes are in section 5.
- `app/slate.png`: 1920x1080, dark background, "กำลังรอสัญญาณ", at most 1 MB. Made once on a Mac with a Thai font, or supplied by you.
- README, "โลโก้บนภาพที่ส่งออก" section:
  - what viewers see when the signal drops
  - no automatic stop on ticked rows
  - continuity only on ticked rows
  - latency unchanged (about 7–8 s behind plain rows)
  - the M0–M9 facts added to the "ห้ามถอย" list, and that the ffmpeg version is now pinned

### Step 5: rollout

1. **PR1 (pin):** deploy in a window with no stage live, with your go-ahead. Check `ffmpeg -version` in the new image.
2. **PR2 (canvas, `LOGO_CANVAS=0`):** deploy with no stage live. No behaviour change.
3. **Private platform test (U3), with your go-ahead:**
   - Set `LOGO_CANVAS=1` in the Portainer env, restart while idle.
   - Use a test stage with YouTube Private + Facebook unpublished.
   - Stop and restart the sender at least 10 times, including a 3-minute slate.
   - Check: the row never reconnects; YouTube stream health and the same video id; the Facebook preview keeps playing.
4. **CPU on the real VM (M9)** in an idle window, with your go-ahead.
5. Then real shows.
6. **Kill switch:** `LOGO_CANVAS=0` + restart while idle, or the old image (the rollback script still refuses while ticked rows exist).
7. Deleting run_logo comes later, only with your explicit go-ahead.

**Effort:** about ½ day of measurements, 1 day of code + tests 1–8, 1 day for tests 9–16 + UI + README, then the platform test.

## 5. What you will see on the page

- **Each ticked row:** chip "ภาพสด" / "ภาพค้าง (สัญญาณเวทีขาด)" / "ภาพพัก 'รอสัญญาณ' ตั้งแต่ 14:32 · ช่องยังต่ออยู่".
- **Logo box status line:** "ภาพต่อเนื่อง 25 fps · ความเร็ว 1.00x · แทรกภาพค้าง/ภาพพัก 3 ครั้งใน 10 นาที".
- **Tick label:** "ใส่โลโก้ + ภาพต่อเนื่อง (สัญญาณเวทีขาดแล้วไลฟ์ไม่หลุด)".
- **Yellow bar + Discord when:**
  - the slate has been on for over 60 s
  - after `RECONNECT_MIN`, a new key with "ยังออกภาพพักอยู่ X นาที กดหยุดถ้าจบรายการแล้ว"
  - 3 or more `late` cuts in 10 minutes, or speed under 0.98 for 60 s (two different wordings: CPU short vs output stuck, decided by M8)
  - an instance cannot start while the stage flows (with ffmpeg's reason)
  - the canvas is stuck
- **Event log:** "สัญญาณเวทีขาด 14:32:10 → ภาพค้าง 8 วิ → ภาพพัก 46 วิ → ภาพสดกลับมา 14:33:04".
- **Live-set backstage:** a ticked member shows "เวทียังไม่มีภาพสด (ออกภาพพักอยู่)" until live returns.
- **Unticked rows:** exactly as today (they still drop and wait).

## 6. What can still fail

- The app or container restarts: every channel reconnects once, as today. Resume follows the existing rule.
- A logo error (sha256 / PNG decoder): ticked rows stop with the reason. This is deliberate, to keep "never without the logo".
- The push fails on its own (platform or network): today's rules.
- The joins fail on a newer ffmpeg: M2/M3/M4/M7 must be re-run before every ffmpeg upgrade. The pin plus the build check fail the build first.

## 7. Decisions for you

1. **No automatic stop on the slate**, as you asked. The risk: if nobody presses stop after a show, the public channel shows the slate until YouTube's 12 h / Facebook's 8 h limit, with alerts repeating. If you want a cap (for example 60 minutes), say so.
2. **A 1080p50 source goes out at 25 fps** (cheaper, no judder). For 50 fps output (about 1.4 cores) or 30 fps, set `LOGO_FPS`.
3. **Continuity only applies to logo-ticked channels.** Unticked channels stay `-c copy` with drops as today. Giving them continuity means one extra encode per stage.
4. **Pin 3.25 (ffmpeg 9.1, what production runs now) or 3.24 (8.1.4, where the README was measured)**: decided by M1.
5. **The relay's planned end still stops the outputs it started** (unchanged). The canvas could keep them on the slate instead, if you prefer.

Nothing was run on the VM or deployed, and Docker on this Mac was not opened. The rules sim is at `/private/tmp/claude-505/-Users-narasit-Desktop-Google-Drive-Project/e27435bc-1842-4767-b0df-f147b3b920fc/scratchpad/canvas/tick_sim.py`.