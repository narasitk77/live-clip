FROM python:3.12-alpine
# deno + yt-dlp[default]: Relay asks YouTube for a live's stream URLs; without a JavaScript runtime yt-dlp is
# down to one deprecated client. No upper bound on yt-dlp on purpose: YouTube changes, each build takes the current one.
RUN apk add --no-cache ffmpeg deno && pip install --no-cache-dir "boto3>=1.35,<2" "yt-dlp[default]"
WORKDIR /app
COPY app/app.py app/index.html app/logo-thestandard.png ./
ENV DATA_DIR=/data PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1
CMD ["python", "app.py"]
