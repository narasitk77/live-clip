#!/bin/bash
# Set the live-clip PIN by hand: typed here twice (hidden), written to .env and the PIN file, web restarted. Never printed.
set -eu
ENVF=${ENVF:-/opt/live-clip/.env}; PINF=${PINF:-/root/live-clip-restream-pin.txt}
if [ -z "${TEST:-}" ]; then
  sh "$(dirname "$0")/idle.sh" "change pin" >/dev/null 2>&1 || { echo "ยังเปลี่ยนไม่ได้: มีสัญญาณหรือไลฟ์อยู่ หรือเพิ่งหยุดไม่ถึง 5 นาที (ยังไม่ได้เปลี่ยนอะไร)"; exit 1; }
fi
echo "PIN ใหม่: 12 ตัวขึ้นไป ใช้ a-z A-Z 0-9 . _ ~ - และไม่ใช่ตัวเลขล้วน (ตอนพิมพ์จะไม่เห็นตัวอักษร)"
read -rsp "PIN ใหม่: " a; echo; read -rsp "พิมพ์อีกครั้ง: " b; echo
[ "$a" = "$b" ] || { echo "สองครั้งไม่ตรงกัน ยังไม่ได้เปลี่ยนอะไร"; exit 1; }
LC_ALL=C
[[ ${#a} -ge 12 && "$a" =~ ^[A-Za-z0-9._~-]+$ && ! "$a" =~ ^[0-9]+$ ]] || { echo "PIN ไม่ผ่านเงื่อนไข ยังไม่ได้เปลี่ยนอะไร"; exit 1; }
umask 077
cp -p "$ENVF" "$ENVF.before-pin"; cp -p "$PINF" "$PINF.before"
put() { printf '%s' "$a" | ENVF=$ENVF PINF=$PINF python3 -c '
import os, sys
p, e, f = sys.stdin.read(), os.environ["ENVF"], os.environ["PINF"]
L = open(e).read().splitlines(); n = [i for i, l in enumerate(L) if l.startswith("RESTREAM_PIN=")]
assert len(n) == 1, "RESTREAM_PIN is not in .env exactly once"
L[n[0]] = "RESTREAM_PIN=" + p
for path, text in ((e, "\n".join(L) + "\n"), (f, p + "\n")):
    with open(path, "w") as h: h.write(text)
'; }
back() { cp -p "$ENVF.before-pin" "$ENVF"; cp -p "$PINF.before" "$PINF"; }
put || { back; echo "เขียนไม่ได้ ใช้ PIN เดิมต่อ"; exit 1; }
if [ -z "${TEST:-}" ]; then
  cd /opt/live-clip
  up() { docker compose up -d --no-deps web >/dev/null 2>&1 && for i in $(seq 60); do docker exec live-clip-web wget -qO- http://127.0.0.1:8080/healthz 2>/dev/null | grep -q ok && return 0; sleep 1; done; return 1; }
  up || { back; up || true; echo "เว็บไม่ขึ้นด้วย PIN ใหม่ ใส่ PIN เดิมคืนแล้ว"; exit 1; }
fi
rm -f "$ENVF.before-pin" "$PINF.before"
echo "เปลี่ยน PIN แล้ว ใช้ได้เลย"
