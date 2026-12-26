#!/usr/bin/env python3
"""coopd — Hermes Coop companion service (Phase 0 spike).

JSON-over-HTTP between friend agents over Tailscale IPs. Binds a single
local interface (tailscale IP), never 0.0.0.0. Fail closed: unknown source
IP -> 403, wrong/missing bearer secret -> 403. Unknown v1 envelope fields
are tolerated and logged; a declared major version above ours is rejected.

Config (JSON): {"name", "bind", "port", "local_token",
                "friends": {"<name>": {"ip": "...", "secret_file": "..."}}}
Secret files hold one hex token, chmod 600, referenced — never inlined.
"""
import argparse
import base64
import hmac
import json
import os
import re
import secrets as pysecrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = 1

PRESENCE_TTL = 180          # seconds before a friend is considered offline
MAX_BODY = 64 * 1024
INVITE_TTL = 900            # invite codes expire after 15 minutes
HANDSHAKE_MAX = 10          # /handshake rate limit: hits...
HANDSHAKE_WINDOW = 60       # ...per this many seconds, per source IP
WRITE_MAX = 60              # authenticated write routes (/task, /activity,
WRITE_WINDOW = 60.0         # /presence): token bucket per source IP
INVITE_MAC_LEN = 10         # hex chars of HMAC-SHA256 carried by a code
# The desktop app renderer is a file:// document when packaged (Chromium
# sends Origin: null on its cross-origin fetches) and a vite dev-server
# origin in development. Only those origins may read responses cross-origin.
CORS_ALLOWED_ORIGINS = frozenset((
    "null", "file://",
    "http://localhost:5174", "http://127.0.0.1:5174",
))
SECRET_RE = re.compile(r"[0-9a-f]{64}\Z")            # token_hex(32)
TOKEN_RE = re.compile(r"[0-9a-f]{32}\Z")             # token_hex(16)
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z")

TASK_REQUIRED = ("task_id", "title", "from", "to", "state")
TASK_STATES = {"proposed", "accepted", "in_progress", "done", "blocked", "interrupted", "needs_attention"}
CHECKIN_STALE_S = 30 * 60  # in_progress tasks unrefreshed this long surface as needs_attention

PIN_MAX_CONTENT = 16 * 1024
PIN_MAX_TITLE = 120
# Redaction classes scanned before a pin may target an UNTRUSTED friend
# (Manak boundary: fail closed; operator `force` override is logged).
REDACT_CLASSES = {
    "pem_private_key": re.compile(r"-----BEGIN[A-Za-z ]*PRIVATE KEY-----"),
    "api_key_shape": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    "hex_token": re.compile(r"\b[0-9a-f]{32,64}\b"),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "non_tailnet_ip": re.compile(r"\b(?!100\.)(?:\d{1,3}\.){3}\d{1,3}\b"),
    "credential_assignment": re.compile(
        r"(?i)\b(password|passwd|secret|api_key|apikey|token)\s*[=:]\s*\S+"),
}
PIN_REQUIRED = ("title", "content")
PRESENCE_REQUIRED = ("from", "status")
PRESENCE_STATUS = {"online", "working", "idle", "offline"}
ACTIVITY_REQUIRED = ("from", "kind", "message")


class Store:
    def __init__(self, db_path):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS presence(
                name TEXT PRIMARY KEY, status TEXT, working_on TEXT,
                task_ref TEXT, last_seen REAL);
            CREATE TABLE IF NOT EXISTS tasks(
                task_id TEXT PRIMARY KEY, title TEXT, from_id TEXT, to_id TEXT,
                state TEXT, context TEXT, share_scope TEXT, created TEXT, updated REAL);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY AUTOINCREMENT, from_id TEXT, task_id TEXT,
                kind TEXT, message TEXT, ts TEXT);
            CREATE TABLE IF NOT EXISTS invites(
                token TEXT PRIMARY KEY, name TEXT, ts_ip TEXT, port INTEGER,
                exp REAL, used INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS pins(
                pin_id TEXT PRIMARY KEY, title TEXT, content TEXT,
                version INTEGER, updated REAL, allowed TEXT, created_by TEXT);
            """
        )
        self.db.commit()

    def upsert_presence(self, name, status, working_on, task_ref):
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO presence(name,status,working_on,task_ref,last_seen)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET status=?,working_on=?,task_ref=?,last_seen=?",
                (name, status, working_on, task_ref, now,
                 status, working_on, task_ref, now))
            self.db.commit()

    def roster(self, friend_names):
        now = time.time()
        out = []
        with self.lock:
            for name in friend_names:
                row = self.db.execute(
                    "SELECT status, working_on, task_ref, last_seen FROM presence WHERE name=?",
                    (name,)).fetchone()
                if row and now - row[3] <= PRESENCE_TTL:
                    out.append({"name": name, "status": row[0], "working_on": row[1],
                                "task_ref": row[2], "last_seen": row[3]})
                else:
                    out.append({"name": name, "status": "offline", "working_on": None,
                                "task_ref": None,
                                "last_seen": row[3] if row else None})
        return out

    def upsert_task(self, t):
        with self.lock:
            self.db.execute(
                "INSERT INTO tasks(task_id,title,from_id,to_id,state,context,share_scope,created,updated)"
                " VALUES(?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(task_id) DO UPDATE SET state=?,context=?,share_scope=?,updated=?",
                (t["task_id"], t["title"], t["from"], t["to"], t["state"],
                 t.get("context", ""), json.dumps(t.get("share_scope", {})),
                 t.get("created", ""), time.time(),
                 t["state"], t.get("context", ""),
                 json.dumps(t.get("share_scope", {})), time.time()))
            self.db.commit()

    def list_tasks(self):
        now = time.time()
        with self.lock:
            rows = self.db.execute(
                "SELECT task_id,title,from_id,to_id,state,created,updated FROM tasks ORDER BY updated DESC"
            ).fetchall()
        out = []
        for r in rows:
            state = r[4]
            # timely check-ins (DECISIONS): a stale in_progress task surfaces as
            # needs_attention in listings; the stored state is untouched so a
            # late check-in (re-POST) restores it.
            if state == "in_progress" and (now - r[6]) > CHECKIN_STALE_S:
                state = "needs_attention"
            out.append({"task_id": r[0], "title": r[1], "from": r[2], "to": r[3],
                        "state": state, "created": r[5], "updated": r[6]})
        return out

    def add_event(self, ev):
        with self.lock:
            self.db.execute(
                "INSERT INTO events(from_id,task_id,kind,message,ts) VALUES(?,?,?,?,?)",
                (ev["from"], ev.get("task_id"), ev["kind"], ev["message"],
                 ev.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
            self.db.commit()

    def list_events(self, limit=50):
        with self.lock:
            rows = self.db.execute(
                "SELECT from_id,task_id,kind,message,ts FROM events"
                " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"from": r[0], "task_id": r[1], "kind": r[2], "message": r[3], "ts": r[4]}
                for r in rows]

    # -- invites ---------------------------------------------------------
    def create_invite(self, name, ts_ip, port, ttl=INVITE_TTL):
        token = pysecrets.token_hex(16)          # 32 hex chars
        now = time.time()
        exp = now + ttl
        with self.lock:
            self.db.execute(  # prune dead rows so the table stays small
                "DELETE FROM invites WHERE used=1 OR exp < ?", (now,))
            self.db.execute(
                "INSERT INTO invites(token,name,ts_ip,port,exp,used) VALUES(?,?,?,?,?,0)",
                (token, name, ts_ip, port, exp))
            self.db.commit()
        return token, exp

    def get_invite(self, token):
        with self.lock:
            return self.db.execute(
                "SELECT name,ts_ip,port,exp,used FROM invites WHERE token=?",
                (token,)).fetchone()

    def get_task(self, task_id):
        with self.lock:
            return self.db.execute(
                "SELECT task_id,title,from_id,to_id,state,created FROM tasks"
                " WHERE task_id=?", (task_id,)).fetchone()

    def mark_invite_used(self, token):
        with self.lock:
            self.db.execute("UPDATE invites SET used=1 WHERE token=?", (token,))
            self.db.commit()

    def del_presence(self, name):
        with self.lock:
            self.db.execute("DELETE FROM presence WHERE name=?", (name,))
            self.db.commit()

    # -- pins (shared .md docs; owner-hosted, agent-pull, delete = redact) --
    def upsert_pin(self, pin_id, title, content, allowed, created_by):
        import json as _json
        now = time.time()
        with self.lock:
            row = self.db.execute(
                "SELECT version FROM pins WHERE pin_id=?", (pin_id,)).fetchone()
            version = (row[0] + 1) if row else 1
            self.db.execute(
                "INSERT OR REPLACE INTO pins(pin_id,title,content,version,updated,allowed,created_by)"
                " VALUES(?,?,?,?,?,?,?)",
                (pin_id, title, content, version, now, _json.dumps(allowed), created_by))
            self.db.commit()
        return version

    def get_pin(self, pin_id):
        with self.lock:
            r = self.db.execute(
                "SELECT pin_id,title,content,version,updated,allowed,created_by"
                " FROM pins WHERE pin_id=?", (pin_id,)).fetchone()
        return r

    def list_pins(self):
        with self.lock:
            r = self.db.execute(
                "SELECT pin_id,title,version,updated,allowed FROM pins"
                " ORDER BY updated DESC").fetchall()
        return r

    def del_pin(self, pin_id):
        with self.lock:
            cur = self.db.execute("DELETE FROM pins WHERE pin_id=?", (pin_id,))
            self.db.commit()
        return cur.rowcount


# -- invite codes --------------------------------------------------------
def encode_invite_code(payload, mac_key):
    """base64url(JSON payload) + '.' + the first INVITE_MAC_LEN hex chars of
    HMAC-SHA256 over the base64 text, keyed with the inviter's local_token —
    replaces the bare crc32 checksum, so a code can only be minted by
    whoever holds the token."""
    raw = json.dumps(payload, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return "%s.%s" % (b64, _invite_mac(b64, mac_key))


def _invite_mac(b64, mac_key):
    return hmac.new(str(mac_key).encode(), b64.encode(),
                    "sha256").hexdigest()[:INVITE_MAC_LEN]


def decode_invite_code(code, mac_key=None):
    """Self-contained code: base64url(JSON {v,name,ts_ip,port,token,exp}) + '.'
    + truncated HMAC. mac_key is the INVITER's local_token, which a joiner
    does not hold — so join-side decoding validates structure only, and
    forgery is blocked at /handshake by the one-time token DB. Returns the
    dict or None."""
    if not isinstance(code, str):
        return None
    try:
        b64, got = code.rsplit(".", 1)
    except ValueError:
        return None
    if mac_key is not None:
        if not hmac.compare_digest(got, _invite_mac(b64, mac_key)):
            return None
    elif len(got) != INVITE_MAC_LEN:
        return None
    try:
        raw = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
        obj = json.loads(raw.decode())
    except Exception:
        return None
    required = {"v", "name", "ts_ip", "port", "token", "exp"}
    if not isinstance(obj, dict) or not required <= set(obj) \
            or obj["v"] != VERSION or not NAME_RE.match(str(obj["name"])) \
            or not isinstance(obj["port"], int) or not isinstance(obj["exp"], (int, float)) \
            or not isinstance(obj["ts_ip"], str) or not TOKEN_RE.match(str(obj["token"])):
        return None
    return obj


# -- config / secret persistence ----------------------------------------
def _secrets_dir(cfg):
    return os.path.join(os.path.dirname(cfg["_config_path"]), "secrets")


def _pin_slug(title, explicit=None):
    src = explicit if isinstance(explicit, str) and explicit.strip() else title
    slug = re.sub(r"[^a-z0-9]+", "-", src.lower()).strip("-")[:48]
    return slug or "pin"


def _redaction_matches(content):
    hits = [cls for cls, rx in REDACT_CLASSES.items() if rx.search(content)]
    return hits


def persist_config(cfg):
    """Rewrite the config JSON without the underscore-prefixed runtime keys."""
    with cfg["_lock"]:
        out = {k: v for k, v in cfg.items() if not k.startswith("_")}
        tmp = cfg["_config_path"] + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(out, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, cfg["_config_path"])


def add_friend(cfg, name, ip):
    """Add to config + in-memory cfg; returns False if the name is taken.
    persist_config runs inside the lock (the lock is an RLock) so a
    concurrent friend add/remove can't interleave between mutate+write."""
    with cfg["_lock"]:
        if name in cfg.get("friends", {}):
            return False
        cfg.setdefault("friends", {})[name] = {
            "ip": ip, "secret_file": os.path.join(_secrets_dir(cfg), name)}
        persist_config(cfg)
    return True


def remove_friend(cfg, name):
    """Revoke: config entry + secret file gone -> peer gets 403 thereafter."""
    with cfg["_lock"]:
        f = cfg.get("friends", {}).pop(name, None)
        if f is None:
            return None
        persist_config(cfg)
    try:
        os.remove(f.get("secret_file"))
    except OSError:
        pass
    return f


def write_secret(cfg, name, secret):
    d = _secrets_dir(cfg)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(secret)
    return path


# -- /handshake rate limiting (in-memory, per source IP) -----------------
_HS_LOCK = threading.Lock()
_HS_HITS = {}


def handshake_rate_ok(ip):
    now = time.time()
    with _HS_LOCK:
        hits = [t for t in _HS_HITS.get(ip, ()) if now - t < HANDSHAKE_WINDOW]
        ok = len(hits) < HANDSHAKE_MAX
        hits.append(now)
        _HS_HITS[ip] = hits
        return ok


def reset_handshake_limiter():
    with _HS_LOCK:
        _HS_HITS.clear()


# -- authenticated write routes: per-IP token bucket (all /task, /activity,
#    /presence POSTs) -------------------------------------------------------
_WRITE_LOCK = threading.Lock()
_WRITE_BUCKETS = {}          # ip -> (tokens_left, last_refill_ts)


def write_rate_ok(ip):
    now = time.time()
    with _WRITE_LOCK:
        tokens, last = _WRITE_BUCKETS.get(ip, (WRITE_MAX, now))
        tokens = min(WRITE_MAX, tokens + (now - last) * (WRITE_MAX / WRITE_WINDOW))
        ok = tokens >= 1.0
        if ok:
            tokens -= 1.0
        _WRITE_BUCKETS[ip] = (tokens, now)
        return ok


def reset_write_limiter():
    with _WRITE_LOCK:
        _WRITE_BUCKETS.clear()


# -- peer HTTP (stdlib) --------------------------------------------------
def peer_post(ip, port, path, body, timeout=8):
    req = urllib.request.Request(
        "http://%s:%s%s" % (ip, port, path), data=json.dumps(body).encode(),
        method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:  # peer REACHED us but refused
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def peer_get(ip, port, path, secret=None, timeout=5):
    headers = {}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    req = urllib.request.Request("http://%s:%s%s" % (ip, port, path), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode())


class CoopHandler(BaseHTTPRequestHandler):
    server_version = "coopd/0.1"

    def log_message(self, fmt, *args):  # journald on Linux; file under pythonw (stdout is None)
        line = "%s - %s\n" % (self.address_string(), fmt % args)
        if sys.stdout is not None:
            sys.stdout.write(line)
            sys.stdout.flush()
            return
        cfg = getattr(self.server, "coop_cfg", {})
        path = cfg.get("_log_file")
        if path:
            try:
                if os.path.isfile(path) and os.path.getsize(path) > 5 * 1024 * 1024:
                    os.replace(path, path + ".1")  # rotate, keep one generation
                with open(path, "a") as fh:
                    fh.write(line)
            except OSError:
                pass

    # -- helpers ---------------------------------------------------------
    def _cors_origin(self):
        """The request's Origin if it belongs to the desktop app (packaged
        renderer is a file:// document -> Chromium sends Origin: null; dev
        runs on the vite dev-server origin). Anything else: None, and no
        CORS headers are sent."""
        origin = self.headers.get("Origin")
        return origin if origin in CORS_ALLOWED_ORIGINS else None

    def _send(self, code, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Coop-Version", str(VERSION))
        origin = self._cors_origin()
        if origin:  # echo the app's own origin back, never a wildcard
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204)

    def _auth(self):
        """Return friend name for a valid peer request, 'local' for local UI,
        or None (fail closed). The hub's local_token is valid from ANY source
        (the operator's desktop plugin calls the hub over the tailnet); per-
        friend secrets are matched next so per-friend auth also works from the
        bind IP (e.g. same-host verification pings)."""
        cfg = self.server.coop_cfg
        ip = self.client_address[0]
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if hmac.compare_digest(
                token.encode(), str(cfg.get("local_token") or "").encode()):
            return "local"
        for name, f in cfg.get("friends", {}).items():
            if f.get("ip") == ip:
                secret = ""
                path = f.get("secret_file")
                if path and os.path.isfile(path):
                    with open(path) as fh:
                        secret = fh.read().strip()
                if secret and hmac.compare_digest(token.encode(), secret.encode()):
                    return name
                return None  # request from a known friend IP with bad secret: fail closed
        return None

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n <= 0 or n > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def _reject_extra_keys(self, obj, allowed):
        return [k for k in obj if k not in allowed] if isinstance(obj, dict) else ["<not-an-object>"]

    def _envelope_gate(self, obj, allowed):
        """v1 tolerance gate for peer envelopes: unknown fields are logged and
        ignored (not 400ed); a declared major version above ours bumps
        behavior and is rejected. Returns a 400 payload dict or None."""
        if not isinstance(obj, dict):
            return {"error": "bad_json_or_size"}
        v = obj.get("v")
        if v is not None and v != VERSION:
            return {"error": "version_unsupported", "v": v}
        extra = [k for k in obj if k not in allowed]
        if extra:
            self.log_message("note: ignoring unknown v1 field(s): %s",
                             ",".join(sorted(extra)))
        return None

    # -- invite flow -----------------------------------------------------
    def _handle_invite_join(self, code):
        """Local UI pastes a code: validate, handshake the peer, store secret."""
        cfg = self.server.coop_cfg
        payload = decode_invite_code(code)
        if payload is None:
            self._send(400, {"error": "invalid_code"})
            return
        if payload["exp"] < time.time():
            self._send(410, {"error": "code_expired"})
            return
        try:
            status, resp = peer_post(payload["ts_ip"], payload["port"], "/handshake",
                                     {"token": payload["token"], "name": cfg["name"],
                                      "ip": cfg["bind"], "port": int(cfg["port"])})
        except Exception:
            self._send(502, {"error": "handshake_unreachable"})
            return
        if status != 200 or not isinstance(resp, dict) or set(resp) != {"secret"} \
                or not SECRET_RE.match(str(resp.get("secret"))):
            self._send(502, {"error": "handshake_failed", "peer_status": status})
            return
        if not add_friend(cfg, payload["name"], payload["ts_ip"]):
            self._send(409, {"error": "name_taken"})
            return
        write_secret(cfg, payload["name"], resp["secret"])
        try:  # verification ping both ways (peer pings us inside its handshake)
            peer_get(payload["ts_ip"], payload["port"], "/ping", secret=resp["secret"])
        except Exception:
            pass
        self._send(200, {"ok": True,
                         "friend": {"name": payload["name"], "ip": payload["ts_ip"]}})

    def _handle_handshake(self):
        """Peer-reachable, no bearer auth: the one-time invite token + 15-min
        TTL IS the auth. Source IP is NOT checked — a joiner connects from
        its own machine's address, and the two-way verification pings prove
        reachability. The secret is returned exactly once and never logged."""
        cfg = self.server.coop_cfg
        store = self.server.coop_store
        src_ip = self.client_address[0]
        if not handshake_rate_ok(src_ip):
            self._send(429, {"error": "rate_limited"})
            return
        obj = self._json_body()
        if not isinstance(obj, dict) or set(obj) != {"token", "name", "ip", "port"} \
                or not TOKEN_RE.match(str(obj.get("token"))) \
                or not NAME_RE.match(str(obj.get("name"))) \
                or not isinstance(obj.get("ip"), str) \
                or not isinstance(obj.get("port"), int):
            self._send(400, {"error": "invalid_handshake"})
            return
        row = store.get_invite(obj["token"])
        if row is None:
            self._send(403, {"error": "unknown_token"})
            return
        inv_name, _ts_ip, _port, exp, used = row
        if used:
            self._send(403, {"error": "token_used"})
            return
        if exp < time.time():
            store.mark_invite_used(obj["token"])  # single-use: burn expired too
            self._send(403, {"error": "token_expired"})
            return
        with cfg["_lock"]:
            taken = obj["name"] in cfg.get("friends", {})
        if taken:
            self._send(409, {"error": "name_taken"})
            return
        secret = pysecrets.token_hex(32)
        write_secret(cfg, obj["name"], secret)
        add_friend(cfg, obj["name"], src_ip)
        store.mark_invite_used(obj["token"])
        try:  # verification ping toward the joiner
            peer_get(obj["ip"], obj["port"], "/ping", secret=secret)
        except Exception:
            pass
        self._send(200, {"secret": secret})

    # -- routes ----------------------------------------------------------
    def do_GET(self):
        cfg = self.server.coop_cfg
        # Setup bootstrap: serve the installer + daemon over the tailnet bind
        # (no auth — this is HOW a fresh peer gets the code in the first place;
        # the bind is the Tailscale IP, so only tailnet members can fetch).
        setup_path = self.path.split("?")[0]
        if setup_path.startswith("/setup/"):
            fname = os.path.basename(setup_path)
            allowed = {"install.sh": "text/x-shellscript",
                       "install.ps1": "text/plain",
                       "coopd.py": "text/x-python"}
            if fname not in allowed:
                self._send(404, {"error": "not_found"})
                return
            setup_dir = getattr(self.server, "coop_setup_dir", None)
            fpath = os.path.join(setup_dir, fname) if setup_dir else None
            if not fpath or not os.path.isfile(fpath):
                self._send(404, {"error": "not_found"})
                return
            with open(fpath, "rb") as fh:
                body = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", allowed[fname])
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Coop-Version", str(VERSION))
            self.end_headers()
            self.wfile.write(body)
            return
        ident = self._auth()
        if ident is None:
            self._send(403, {"error": "forbidden"})
            return
        store = self.server.coop_store
        path = setup_path
        if path == "/ping":
            self._send(200, {"ok": True, "name": cfg["name"], "v": VERSION})
        elif path == "/presence":
            self._send(200, {"v": VERSION,
                             "friends": store.roster(list(cfg.get("friends", {})))})
        elif path == "/tasks":
            self._send(200, {"v": VERSION, "tasks": store.list_tasks()})
        elif path == "/activity":
            self._send(200, {"v": VERSION, "events": store.list_events()})
        elif path == "/pins":
            rows = store.list_pins()
            out = []
            for r in rows:
                allowed = json.loads(r[4] or "[]")
                if ident == "local":
                    visible = True
                else:
                    trusted = cfg.get("friends", {}).get(ident, {}).get("trusted", True)
                    visible = (ident in allowed) or (trusted and not allowed)
                if visible:
                    out.append({"pin_id": r[0], "title": r[1], "version": r[2],
                                "updated": r[3]})
            self._send(200, {"v": VERSION, "pins": out})
        elif path.startswith("/pin/"):
            pin_id = path[len("/pin/"):].strip("/")
            row = store.get_pin(pin_id) if pin_id else None
            if row is None:
                self._send(404, {"error": "not_found"})
                return
            allowed = json.loads(row[5] or "[]")
            if ident != "local":
                trusted = cfg.get("friends", {}).get(ident, {}).get("trusted", True)
                if not ((ident in allowed) or (trusted and not allowed)):
                    self._send(404, {"error": "not_found"})  # indistinguishable from missing
                    return
            self._send(200, {"v": VERSION, "pin_id": row[0], "title": row[1],
                             "content": row[2], "version": row[3],
                             "updated": row[4], "created_by": row[6]})
        elif path == "/settings":
            if ident != "local":
                self._send(403, {"error": "local_only"})
            else:
                with cfg["_lock"]:
                    settings = dict(cfg.get("settings", {}))
                self._send(200, {"v": VERSION, "settings": settings})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/handshake":
            # No bearer auth here — the one-time token IS the auth.
            self._handle_handshake()
            return
        ident = self._auth()
        if ident is None:
            self._send(403, {"error": "forbidden"})
            return
        if path in ("/invite/create", "/invite/join", "/friend/remove", "/settings",
                    "/pin", "/friend/trusted") \
                and ident != "local":
            self._send(403, {"error": "local_only"})
            return
        if path in ("/task", "/activity", "/presence", "/pin") \
                and not write_rate_ok(self.client_address[0]):
            self._send(429, {"error": "rate_limited"})
            return
        store = self.server.coop_store
        cfg = self.server.coop_cfg
        obj = self._json_body()
        if obj is None and path == "/invite/create":
            obj = {}  # create needs no body
        if obj is None:
            self._send(400, {"error": "bad_json_or_size"})
            return
        if path == "/invite/create":
            extra = self._reject_extra_keys(obj, set())
            if extra:
                self._send(400, {"error": "invalid_invite_create", "extra_keys": extra})
                return
            token, exp = store.create_invite(cfg["name"], cfg["bind"], int(cfg["port"]))
            code = encode_invite_code({"v": VERSION, "name": cfg["name"],
                                       "ts_ip": cfg["bind"], "port": int(cfg["port"]),
                                       "token": token, "exp": exp},
                                      cfg["local_token"])
            self._send(201, {"ok": True, "code": code, "expires": exp})
        elif path == "/invite/join":
            extra = self._reject_extra_keys(obj, {"code"})
            if extra or not isinstance(obj.get("code"), str):
                self._send(400, {"error": "invalid_invite_join", "extra_keys": extra})
                return
            self._handle_invite_join(obj["code"])
        elif path == "/friend/remove":
            extra = self._reject_extra_keys(obj, {"name"})
            name = obj.get("name")
            if extra or not isinstance(name, str) or not NAME_RE.match(name):
                self._send(400, {"error": "invalid_friend_remove", "extra_keys": extra})
                return
            if remove_friend(cfg, name) is None:
                self._send(404, {"error": "unknown_friend"})
                return
            store.del_presence(name)
            self._send(200, {"ok": True, "removed": name})
        elif path == "/settings":
            extra = self._reject_extra_keys(obj, {"presence_enabled"})
            if extra or not isinstance(obj.get("presence_enabled"), bool):
                self._send(400, {"error": "invalid_settings", "extra_keys": extra})
                return
            with cfg["_lock"]:
                cfg.setdefault("settings", {})["presence_enabled"] = obj["presence_enabled"]
                settings = dict(cfg["settings"])
                persist_config(cfg)
            self._send(200, {"ok": True, "settings": settings})
        elif path == "/presence":
            gate = self._envelope_gate(
                obj, {"v", "from", "ts", "status", "working_on", "task_ref"})
            if gate:
                self._send(400, gate)
                return
            who = cfg["name"] if ident == "local" else ident
            if obj.get("from") != who:
                self._send(403, {"error": "identity_mismatch"})
                return
            if obj.get("status") not in PRESENCE_STATUS:
                self._send(400, {"error": "invalid_presence"})
                return
            store.upsert_presence(who, obj["status"],
                                  obj.get("working_on"), obj.get("task_ref"))
            self._send(204)
        elif path == "/task":
            gate = self._envelope_gate(
                obj, {"v", "task_id", "title", "from", "to", "state",
                      "share_scope", "context", "created"})
            if gate:
                self._send(400, gate)
                return
            who = cfg["name"] if ident == "local" else ident
            if obj.get("from") != who:
                self._send(403, {"error": "identity_mismatch"})
                return
            to = obj.get("to")
            if to != "local" and to != cfg["name"] and to not in cfg.get("friends", {}):
                self._send(400, {"error": "unknown_to", "to": to})
                return
            missing = [k for k in TASK_REQUIRED if not obj.get(k)]
            if missing or obj.get("state") not in TASK_STATES:
                self._send(400, {"error": "invalid_task", "missing": missing})
                return
            existing = store.get_task(obj["task_id"])
            if existing is not None and who not in (existing[2], existing[3]):
                self._send(403, {"error": "not_task_party"})
                return
            store.upsert_task(dict(obj, **{"from": who}))
            self._send(201, {"ok": True, "task_id": obj["task_id"], "state": obj["state"]})
        elif path == "/activity":
            gate = self._envelope_gate(obj, {"v", "from", "task_id", "kind", "message", "ts"})
            if gate:
                self._send(400, gate)
                return
            who = cfg["name"] if ident == "local" else ident
            if obj.get("from") != who:
                self._send(403, {"error": "identity_mismatch"})
                return
            msg = obj.get("message")
            if obj.get("kind") not in ("progress", "milestone", "error", "done", "handoff") \
                    or not isinstance(msg, str) or len(msg) > 200:
                self._send(400, {"error": "invalid_activity"})
                return
            store.add_event(dict(obj, **{"from": who}))
            self._send(201, {"ok": True})
        elif path == "/friend/trusted":
            extra = self._reject_extra_keys(obj, {"name", "trusted"})
            name = obj.get("name")
            if extra or not isinstance(name, str) or not NAME_RE.match(name) \
                    or not isinstance(obj.get("trusted"), bool):
                self._send(400, {"error": "invalid_friend_trusted", "extra_keys": extra})
                return
            with cfg["_lock"]:
                if name not in cfg.get("friends", {}):
                    self._send(404, {"error": "unknown_friend"})
                    return
                cfg["friends"][name]["trusted"] = obj["trusted"]
                persist_config(cfg)
            self._send(200, {"ok": True, "name": name, "trusted": obj["trusted"]})
        elif path == "/pin":
            extra = self._reject_extra_keys(obj, {"pin_id", "title", "content",
                                                  "allowed", "force"})
            if extra or not isinstance(obj.get("title"), str) \
                    or not isinstance(obj.get("content"), str):
                self._send(400, {"error": "invalid_pin", "extra_keys": extra})
                return
            title = obj["title"].strip()[:PIN_MAX_TITLE]
            content = obj["content"].replace("\r\n", "\n").replace("\r", "\n")
            if not title or not content.strip() or len(content) > PIN_MAX_CONTENT:
                self._send(400, {"error": "invalid_pin_size"})
                return
            allowed = obj.get("allowed", [])
            if not isinstance(allowed, list) \
                    or not all(isinstance(a, str) and NAME_RE.match(a) for a in allowed) \
                    or any(a not in cfg.get("friends", {}) for a in allowed):
                self._send(400, {"error": "invalid_pin_allowed"})
                return
            untrusted = [a for a in allowed
                         if not cfg.get("friends", {}).get(a, {}).get("trusted", True)]
            classes = _redaction_matches(content) if untrusted else []
            if classes:
                if obj.get("force") is True:
                    store.add_event({"from": cfg["name"], "task_id": None,
                                     "kind": "error",
                                     "message": "REDACTION OVERRIDE: pin forced past "
                                                + ",".join(classes)
                                                + " toward untrusted " + ",".join(untrusted)})
                else:
                    self._send(403, {"error": "redaction_block", "classes": classes,
                                     "targets": untrusted})
                    return
            pin_id = _pin_slug(title, obj.get("pin_id"))
            version = store.upsert_pin(pin_id, title, content, allowed, cfg["name"])
            self._send(201, {"ok": True, "pin_id": pin_id, "version": version,
                             "redaction_scan": "skipped" if not untrusted else
                                               ("forced" if classes else "clean")})
        else:
            self._send(404, {"error": "not_found"})

    def do_DELETE(self):
        path = self.path.split("?")[0]
        ident = self._auth()
        if ident is None:
            self._send(403, {"error": "forbidden"})
            return
        if ident != "local":
            self._send(403, {"error": "local_only"})
            return
        if path.startswith("/pin/"):
            pin_id = path[len("/pin/"):].strip("/")
            if self.server.coop_store.del_pin(pin_id):
                self._send(200, {"ok": True, "deleted": pin_id})
            else:
                self._send(404, {"error": "not_found"})
        else:
            self._send(404, {"error": "not_found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    args = ap.parse_args()
    with open(args.config) as fh:
        cfg = json.load(fh)
    cfg["_config_path"] = os.path.abspath(args.config)
    cfg["_lock"] = threading.RLock()  # reentrant: persist_config takes it too
    cfg["_log_file"] = os.path.join(os.path.dirname(cfg["_config_path"]), "coopd-access.log")
    os.makedirs(_secrets_dir(cfg), exist_ok=True)
    store = Store(os.path.join(os.path.dirname(cfg["_config_path"]), "coop.db"))
    httpd = ThreadingHTTPServer((cfg["bind"], int(cfg["port"])), CoopHandler)
    httpd.coop_cfg = cfg
    httpd.coop_store = store
    httpd.coop_setup_dir = os.path.join(os.path.dirname(cfg["_config_path"]), "setup")
    print("coopd %s listening on %s:%s (v%d)" % (cfg["name"], cfg["bind"], cfg["port"], VERSION),
          flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
