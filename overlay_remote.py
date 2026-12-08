"""Optional remote mode for the desktop overlay bridge (off by default): lets an overlay (prominence-overlay) on
another machine reach this bot over Tailscale. The normal setup is an overlay on the same machine as the bot, which
uses the localhost endpoint + token file and needs none of this. Used by overlay_bridge.py (the server side) and overlay_pair.py (the CLI).

Three locks on the door, all required:
  1. the remote listener binds only to this computer's Tailscale address (never 0.0.0.0), so it isn't reachable from the
     LAN or the internet, and traffic is WireGuard-encrypted end to end;
  2. the peer must be a node owned by the same Tailscale user as this computer (`tailscale whois`), so devices shared into
     the tailnet by other people can't talk to it;
  3. every request carries a per-device bearer token "<device id>.<secret>" (32 random bytes), handed out once through
     a one-time pairing code from `overlay_pair.py new`. Only SHA-256 hashes of tokens and codes are stored.
"""
import hashlib, hmac, ipaddress, json, os, secrets, shutil, subprocess, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    import config
    _data = config.data
except Exception:  # used without the bot's config
    def _data(name):
        return os.path.join(HERE, name)
DEVICES_FILE = _data("overlay_devices.json")   # {"devices": {id: {name, os, hash, created, last_seen}}}
PAIRING_FILE = _data("overlay_pairing.json")   # {"codes": [{hash, name, expires}]}
PORT = 47823
CODE_TTL = 15 * 60
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
TS_NETS = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]

_lock = threading.Lock()
_whois = {}          # ip -> (monotonic time, user id or None)
_self = (0.0, None)  # (monotonic time, status dict)
_fails = []          # monotonic times of failed pair attempts (global rate limit)
_seen_write = {}     # device id -> last time last_seen was written


def _write_private(path, obj):
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=1)
    os.chmod(path + ".tmp", 0o600)
    os.replace(path + ".tmp", path)


def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _h(s):
    return hashlib.sha256(s.encode()).hexdigest()


def enabled():
    """Remote mode is opt-in: "overlay_remote": true in config.json, or PROMINENCE_OVERLAY_REMOTE=1. By default the
    overlay only talks to the bot on the same machine (localhost + token file)."""
    try:
        import config
        return config.get_bool("overlay_remote", False)
    except Exception:
        return os.environ.get("PROMINENCE_OVERLAY_REMOTE", "").lower() in ("1", "true", "yes", "on")


# --- tailscale ---

def tailscale_bin():
    for p in (shutil.which("tailscale"), "/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale",
              "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if p and os.path.exists(p):
            return p
    return None


def _ts(*args, timeout=8):
    b = tailscale_bin()
    if not b:
        return None
    try:
        r = subprocess.run([b, *args], capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def self_status(max_age=60):
    """{"ip", "ips", "user", "dns"} for this machine on the tailnet, or None when Tailscale isn't up."""
    global _self
    now = time.monotonic()
    if _self[1] and now - _self[0] < max_age:
        return _self[1]
    st = _ts("status", "--json")
    me = (st or {}).get("Self") or {}
    ips = me.get("TailscaleIPs") or []
    v4 = [i for i in ips if ":" not in i]
    out = None
    if st and st.get("BackendState") == "Running" and v4 and me.get("UserID"):
        out = {"ip": v4[0], "ips": ips, "user": me["UserID"], "dns": (me.get("DNSName") or "").rstrip(".")}
    _self = (now, out)
    return out


def in_tailnet(ip):
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return any(a in n for n in TS_NETS)


def peer_user(ip):
    now = time.monotonic()
    with _lock:
        hit = _whois.get(ip)
    if hit and now - hit[0] < (300 if hit[1] else 30):
        return hit[1]
    who = _ts("whois", "--json", ip)
    uid = ((who or {}).get("UserProfile") or {}).get("ID")
    with _lock:
        _whois[ip] = (now, uid)
    return uid


def peer_allowed(ip):
    """A Tailscale address whose node belongs to the same user as this computer."""
    if not in_tailnet(ip):
        return False
    me = self_status()
    return bool(me) and peer_user(ip) == me["user"]


# --- devices ---

def devices():
    return _read(DEVICES_FILE, {}).get("devices") or {}


def check_token(token):
    """The device dict for a valid "<id>.<secret>" token, else None. Re-reads the file so revokes apply at once."""
    did, _, secret = (token or "").partition(".")
    if not did or not secret:
        return None
    d = devices().get(did)
    if not d or not hmac.compare_digest(_h(secret), d.get("hash", "")):
        return None
    now = time.time()
    if now - _seen_write.get(did, 0) > 300:
        _seen_write[did] = now
        with _lock:
            data = _read(DEVICES_FILE, {})
            if did in (data.get("devices") or {}):
                data["devices"][did]["last_seen"] = int(now)
                _write_private(DEVICES_FILE, data)
    return dict(d, id=did)


def revoke(did):
    with _lock:
        data = _read(DEVICES_FILE, {})
        gone = (data.get("devices") or {}).pop(did, None)
        _write_private(DEVICES_FILE, data)
    return gone


# --- pairing ---

def new_code(name="", ttl=CODE_TTL):
    """A one-time pairing code like K7QX-M2PA-9DLW (60 bits), valid for `ttl` seconds."""
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
    with _lock:
        data = _read(PAIRING_FILE, {})
        codes = [c for c in data.get("codes") or [] if c.get("expires", 0) > time.time()]
        codes.append({"hash": _h(raw), "name": name, "expires": int(time.time() + ttl)})
        _write_private(PAIRING_FILE, {"codes": codes[-5:]})
    return code


def norm_code(code):
    return "".join(ch for ch in (code or "").upper() if ch in CODE_ALPHABET)


def redeem(code, name="", os_name=""):
    """Trade a pairing code for a device token. Returns (device id, token) or an error string."""
    now = time.monotonic()
    with _lock:
        _fails[:] = [t for t in _fails if now - t < 600]
        if len(_fails) >= 10:
            return "too many wrong codes, wait a few minutes"
        data = _read(PAIRING_FILE, {})
        codes = [c for c in data.get("codes") or [] if c.get("expires", 0) > time.time()]
        h = _h(norm_code(code))
        hit = next((c for c in codes if hmac.compare_digest(c["hash"], h)), None)
        if not hit:
            _fails.append(now)
            _write_private(PAIRING_FILE, {"codes": codes})
            return "wrong or expired code"
        codes.remove(hit)  # single use
        _write_private(PAIRING_FILE, {"codes": codes})
        did = secrets.token_hex(4)
        secret = secrets.token_urlsafe(32)
        devs = _read(DEVICES_FILE, {})
        devs.setdefault("devices", {})[did] = {
            "name": (name or hit.get("name") or "device")[:60], "os": os_name[:20], "hash": _h(secret),
            "created": int(time.time()), "last_seen": int(time.time())}
        _write_private(DEVICES_FILE, devs)
    return did, f"{did}.{secret}"


def pair_uri(code, host=None, port=PORT):
    me = self_status()
    host = host or (me or {}).get("ip") or "?"
    return f"prom://{host}:{port}/{code}"


# --- request check used by bot.py's remote listener ---

def authorize(client_ip, headers, path):
    """(None, device) when the request may proceed, else ((status, error), None). `/pair` only needs the network
    checks (device is None then)."""
    if headers.get("Origin"):
        return (403, "no browsers"), None
    if not peer_allowed(client_ip):
        return (403, "not your tailnet device"), None
    if path == "/pair":
        return None, None
    dev = check_token((headers.get("Authorization") or "").removeprefix("Bearer ").strip())
    if not dev:
        return (401, "unauthorized (pair again: overlay_pair.py new)"), None
    return None, dev
