"""Facebook API for live-clip, step 1: hold an app id, its client token and a Page access token on the VM, never print them.
  app-id        stdin = the Meta app id                  -> /root/live-clip-facebook/app.json
  client-token  stdin = the app's client token           -> same file
  start         ask Facebook for a device code; prints ONLY the code a person types at facebook.com/device
  wait          poll until the person allowed it (up to 7 min) -> user.json (user access token)
  pages         the Pages that person lets the app see: names and ids only
  page <id>     take that Page's access token             -> page.json
  check         read-only: the Page, what the token may do, when it runs out
"""
import json, os, re, sys, time, urllib.parse, urllib.request, urllib.error
D = "/root/live-clip-facebook"; APP, USER, PAGE, DEV = D + "/app.json", D + "/user.json", D + "/page.json", D + "/device.json"
G = "https://graph.facebook.com/v27.0"
SCOPE = os.environ.get("FB_SCOPE", "pages_show_list,pages_read_engagement,pages_manage_posts,publish_video")
os.makedirs(D, mode=0o700, exist_ok=True); os.umask(0o077)
def load(p): return json.load(open(p)) if os.path.exists(p) else {}
def save(p, d): json.dump(d, open(p, "w")); os.chmod(p, 0o600)
def call(method, path, params):
    data = urllib.parse.urlencode(params).encode()
    url = G + path + ("?" + data.decode() if method == "GET" else "")
    req = urllib.request.Request(url, data=None if method == "GET" else data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try: return e.code, json.load(e)
        except ValueError: return e.code, {}
def err(r): return {k: (r.get("error") or {}).get(k) for k in ("message", "type", "code", "error_subcode", "error_user_title", "error_user_msg")}
def app_token():
    a = load(APP)
    if not (a.get("id") and a.get("client_token")): sys.exit("ABORT: app id or client token not saved yet")
    return a["id"] + "|" + a["client_token"]
cmd = sys.argv[1]
if cmd in ("app-id", "client-token"):
    v = sys.stdin.read().strip()
    ok = re.fullmatch(r"\d{10,20}", v) if cmd == "app-id" else re.fullmatch(r"[0-9a-f]{32}", v)
    if not ok: sys.exit(f"ABORT: stdin does not look like a Meta {cmd} (length {len(v)})")
    a = load(APP); a["id" if cmd == "app-id" else "client_token"] = v; save(APP, a)
    print(f"saved {cmd} (length {len(v)}, not shown) | file has: {sorted(a)}")
elif cmd == "start":
    st, r = call("POST", "/device/login", {"access_token": app_token(), "scope": SCOPE})
    if st != 200 or "code" not in r: sys.exit(f"device/login -> {st} {err(r)}")
    save(DEV, {"code": r["code"], "at": time.time(), "expires_in": r.get("expires_in"), "interval": r.get("interval", 5)})
    print("GO TO:", r.get("verification_uri"), "| TYPE THIS CODE:", r.get("user_code"), "| valid for", r.get("expires_in"), "s | asking for:", SCOPE)
elif cmd == "wait":
    d = load(DEV)
    if not d: sys.exit("ABORT: run start first")
    end = d["at"] + (d.get("expires_in") or 420)
    while time.time() < end:
        st, r = call("POST", "/device/login_status", {"access_token": app_token(), "code": d["code"]})
        if st == 200 and r.get("access_token"):
            save(USER, {"access_token": r["access_token"], "expires_in": r.get("expires_in"), "at": time.time()})
            os.remove(DEV)
            st2, p = call("GET", "/me/permissions", {"access_token": r["access_token"]})
            print("ALLOWED. user token saved (not shown) | expires_in:", r.get("expires_in"), "| permissions:",
                  sorted(f'{x["permission"]}={x["status"]}' for x in p.get("data", [])))
            sys.exit(0)
        e = r.get("error") or {}
        if e.get("error_subcode") not in (1349174, 1349172):      # authorization_pending / slow_down
            sys.exit(f"login_status -> {st} {err(r)}")
        time.sleep(max(5, d.get("interval", 5)) + (5 if e.get("error_subcode") == 1349172 else 0))
    sys.exit("TIMEOUT: the code ran out before anyone allowed it")
elif cmd == "pages":
    u = load(USER)
    st, r = call("GET", "/me/accounts", {"access_token": u["access_token"], "fields": "id,name,tasks,followers_count", "limit": 100})
    if st != 200: sys.exit(f"me/accounts -> {st} {err(r)}")
    for x in r.get("data", []): print(x["id"], "|", x.get("name"), "| followers", x.get("followers_count"), "| tasks", ",".join(x.get("tasks") or []))
    print("pages listed:", len(r.get("data", [])), "| more pages:", bool((r.get("paging") or {}).get("next")))
elif cmd == "page":
    u = load(USER)
    st, r = call("GET", "/" + sys.argv[2], {"access_token": u["access_token"], "fields": "id,name,access_token"})
    if st != 200 or not r.get("access_token"): sys.exit(f"page -> {st} {err(r) if st != 200 else 'no access_token field: this person cannot act for that Page through this app'}")
    save(PAGE, {"id": r["id"], "name": r.get("name"), "access_token": r["access_token"], "at": time.time()})
    print("page token saved (not shown) for:", r.get("name"), r["id"])
elif cmd == "check":
    u, p = load(USER), load(PAGE)
    st, me = call("GET", "/me", {"access_token": p["access_token"], "fields": "id,name,followers_count"})
    print("page:", st, {k: me.get(k) for k in ("id", "name", "followers_count")} if st == 200 else err(me))
    st, lv = call("GET", f"/{p['id']}/live_videos", {"access_token": p["access_token"], "fields": "id,status,title,creation_time", "limit": 3})
    print("live_videos (read):", st, [(x.get("status"), (x.get("title") or "")[:40], x.get("creation_time")) for x in lv.get("data", [])] if st == 200 else err(lv))
    st, dbg = call("GET", "/debug_token", {"input_token": p["access_token"], "access_token": u["access_token"]})
    d = dbg.get("data") or {}
    print("page token:", st, {k: d.get(k) for k in ("type", "is_valid", "expires_at", "data_access_expires_at", "scopes")} if st == 200 else err(dbg))
    st, dbg = call("GET", "/debug_token", {"input_token": u["access_token"], "access_token": u["access_token"]})
    d = dbg.get("data") or {}
    print("user token:", st, {k: d.get(k) for k in ("type", "is_valid", "expires_at", "data_access_expires_at")} if st == 200 else err(dbg))
