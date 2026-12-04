"""YouTube API for live-clip, step 1: hold an OAuth client and a refresh token on the VM, never print them.
  client-id      stdin = the OAuth client ID       -> /root/live-clip-youtube/client.json
  client-secret  stdin = the OAuth client secret   -> same file
  start          ask Google for a device code; prints ONLY the code a person types at google.com/device
  wait           poll until the person allowed it (up to 15 min) -> token.json (refresh token)
  check          read-only: which channel the token is for, and whether it can see its live broadcasts
"""
import json, os, re, sys, time, urllib.parse, urllib.request, urllib.error
D = "/root/live-clip-youtube"; CLIENT, TOKEN, DEV = D + "/client.json", D + "/token.json", D + "/device.json"
SCOPE = "https://www.googleapis.com/auth/youtube"
os.makedirs(D, mode=0o700, exist_ok=True); os.umask(0o077)
def load(p): return json.load(open(p)) if os.path.exists(p) else {}
def save(p, d): json.dump(d, open(p, "w")); os.chmod(p, 0o600)
def post(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.load(e)
def get(url, token):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=20) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.load(e)
cmd = sys.argv[1]
if cmd in ("client-id", "client-secret"):
    v = sys.stdin.read().strip()
    ok = re.fullmatch(r"\d+-[a-z0-9]+\.apps\.googleusercontent\.com", v) if cmd == "client-id" else re.fullmatch(r"GOCSPX-[A-Za-z0-9_-]{20,}", v)
    if not ok: sys.exit(f"ABORT: stdin does not look like an OAuth {cmd[7:]} (length {len(v)})")
    c = load(CLIENT); c[cmd[7:]] = v; save(CLIENT, c)
    print(f"saved {cmd[7:]} (length {len(v)}, not shown) | file has: {sorted(c)}")
elif cmd == "start":
    c = load(CLIENT)
    st, r = post("https://oauth2.googleapis.com/device/code", {"client_id": c["id"], "scope": SCOPE})
    if st != 200: sys.exit(f"device code refused: {st} {r.get('error')} {r.get('error_description', '')}")
    r["asked_at"] = time.time(); save(DEV, r)
    print("open:", r["verification_url"], "| type this code:", r["user_code"], "| valid for", r["expires_in"] // 60, "min")
elif cmd == "wait":
    c, d = load(CLIENT), load(DEV)
    every, until = d.get("interval", 5), d["asked_at"] + d["expires_in"]
    while time.time() < until:
        st, r = post("https://oauth2.googleapis.com/token", {"client_id": c["id"], "client_secret": c["secret"], "device_code": d["device_code"],
                                                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if st == 200 and r.get("refresh_token"):
            save(TOKEN, {"refresh_token": r["refresh_token"], "scope": r.get("scope"), "at": time.time()})
            os.remove(DEV)
            print("ALLOWED: refresh token saved (not shown) | scope:", r.get("scope")); break
        err = r.get("error")
        if err == "slow_down": every += 5
        elif err != "authorization_pending": sys.exit(f"STOPPED: {err} {r.get('error_description', '')}")
        time.sleep(every)
    else:
        sys.exit("STOPPED: the code expired before anyone allowed it")
elif cmd == "check":
    c, t = load(CLIENT), load(TOKEN)
    st, r = post("https://oauth2.googleapis.com/token", {"client_id": c["id"], "client_secret": c["secret"], "refresh_token": t["refresh_token"], "grant_type": "refresh_token"})
    if st != 200: sys.exit(f"refresh refused: {st} {r.get('error')} {r.get('error_description', '')}")
    at = r["access_token"]
    st, ch = get("https://www.googleapis.com/youtube/v3/channels?part=snippet,status,statistics&mine=true", at)
    items = ch.get("items") or []
    print("channels.list ->", st, [{"id": i["id"], "title": i["snippet"]["title"], "subscribers": i.get("statistics", {}).get("subscriberCount"),
                                    "longUploads": i.get("status", {}).get("longUploadsStatus")} for i in items] or ch.get("error", {}).get("message"))
    st, lb = get("https://www.googleapis.com/youtube/v3/liveBroadcasts?part=id,snippet,status&mine=true&maxResults=3", at)
    print("liveBroadcasts.list ->", st, [(i["snippet"]["title"][:40], i["status"]["privacyStatus"], i["status"]["lifeCycleStatus"]) for i in lb.get("items", [])] or lb.get("error", {}).get("message"))
    st, ls = get("https://www.googleapis.com/youtube/v3/liveStreams?part=id,snippet,cdn,status&mine=true&maxResults=5", at)
    print("liveStreams.list ->", st, [(i["snippet"]["title"][:30], i["cdn"].get("ingestionType"), i["status"]["streamStatus"]) for i in ls.get("items", [])] or ls.get("error", {}).get("message"))
