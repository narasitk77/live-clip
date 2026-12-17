# Pinned by digest (the multi-arch index of python:3.12-alpine3.25, ffmpeg 9.1): every build used to take whatever
# python:3.12-alpine was that day, so production moved from ffmpeg 8.1.4 to 9.1 between two builds on 8 Dec 2026 and
# nobody chose it. The continuous canvas of the logo channels (LOGO_CANVAS) relies on facts measured on 9.1
# (docs/continuous-canvas-plan.md 2b): a newer ffmpeg must be measured again first, then pinned here on purpose.
FROM python:3.12-alpine3.25@sha256:5d6f524024bca435ef0e1202bdc601fa883718491fc0a53bd139d08aeef2d419
# deno + yt-dlp[default]: Relay asks YouTube for a live's stream URLs; without a JavaScript runtime yt-dlp is
# down to one deprecated client. No upper bound on yt-dlp on purpose: YouTube changes, each build takes the current one.
# The checks after the install fail the build when the ffmpeg in the image is not the one measured, or lacks what the
# canvas uses: h264_metadata (one SPS for every piece), mpegts initial_discontinuity (no "corrupt" frame at a join),
# hls_segment_options (renamed from hls_ts_options in 9.x), noise=drop (the AAC priming packet at a join), libx264.
RUN apk add --no-cache "ffmpeg~9.1" deno && pip install --no-cache-dir "boto3>=1.35,<2" "yt-dlp[default]" \
 && ffmpeg -hide_banner -version | head -1 | grep -q '^ffmpeg version 9\.1' \
 && ffprobe -hide_banner -version | head -1 | grep -q '^ffprobe version 9\.1' \
 && ffmpeg -hide_banner -bsfs | grep -qx h264_metadata \
 && ffmpeg -hide_banner -h muxer=mpegts | grep -q initial_discontinuity \
 && ffmpeg -hide_banner -h muxer=hls | grep -q hls_segment_options \
 && ffmpeg -hide_banner -h bsf=noise | grep -qw drop \
 && ffmpeg -hide_banner -encoders | grep -qw libx264
WORKDIR /app
COPY app/app.py app/index.html app/live.html app/logo-thestandard.png app/slate.png ./
ENV DATA_DIR=/data PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1
CMD ["python", "app.py"]
