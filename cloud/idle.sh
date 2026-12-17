#!/bin/sh
# Is anything live? "idle" and 0, or ABORT and 1. Asked before a deploy, a restart or a PIN change (cloud VM).
gate() {
  live=$(docker logs --since 5m live-clip-mediamtx 2>&1 | grep -c "is publishing" || true)
  recs=$(docker exec live-clip-mediamtx sh -c 'ps -o args | grep -c "[f]fmpeg.*streamid=read"' 2>/dev/null || true)
  push=$(docker exec live-clip-web sh -c 'ps -o stat,args | grep -v "^Z" | grep -c "[f]fmpeg"' 2>/dev/null || true)
  armed=$(docker exec -i live-clip-web python3 - <<'PY'
import base64, json, os, urllib.request
a = "Basic " + base64.b64encode((os.environ["WEB_USER"] + ":" + os.environ["WEB_PASSWORD"]).encode()).decode()
s = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8080/api/state", headers={"Authorization": a}), timeout=10))
n = sum(1 for x in s["streams"] if x.get("receiving"))
n += sum(1 for v in s["restream"]["stages"].values() for d in v.get("dests", []) if d.get("armed") or d.get("status") in ("connecting", "streaming", "waiting", "retrying"))
n += len(s.get("replays", []))
n += sum(1 for x in s.get("relay", {}).get("sources", []) if x.get("status") not in ("off", "idle", "ended", "stopped", "failed", None))
print(n)
PY
  ) || armed=unknown
  if [ "$live" = 0 ] && [ "${recs:-0}" = 0 ] && [ "${push:-0}" = 0 ] && [ "$armed" = 0 ]; then echo "gate $1: idle"
  else echo "ABORT at $1: something is live (publishing lines $live, recorders $recs, ffmpeg in web $push, receiving/armed/replays/relays $armed). Stopped here."; exit 1; fi
}
gate "$1"
