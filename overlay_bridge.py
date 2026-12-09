"""The bridge between the desktop overlay apps (github.com/prominence-chan/prominence-overlay, or any other local
client) and the bot: a small HTTP endpoint on 127.0.0.1.

bot.py starts it at boot (config "overlay", on by default) with a backend that feeds each question into the owner's
DM conversation. The overlay on the same computer finds it through an endpoint file {"port", "token"} (mode 0600)
in the per-user config dir, re-read on every request, so restarting the bot never needs an overlay restart:

  macOS    ~/Library/Application Support/prominence/overlay_endpoint.json
  Linux    $XDG_CONFIG_HOME/prominence/overlay_endpoint.json   (usually ~/.config/prominence/)
  Windows  %APPDATA%\\prominence\\overlay_endpoint.json          (also written there by a bot running in WSL)

PROMINENCE_OVERLAY_ENDPOINT=<path> overrides the file on both sides.

API, every request with "Authorization: Bearer <token>". Requests with an Origin header or a non-loopback Host are
refused, so web pages can't reach it:

  GET  /ping                        {"ok": true, "busy": bool}
  GET  /avatar                      the bot's avatar (PNG)
  POST /send {text, images: [b64], discord: bool}
                                    {"id", "after"}: a request id and the message id replies come after;
                                    or {"immediate": text} for things answered on the spot ("/stop")
  GET  /status?id=&after=           {"done", "working", "route", "messages": [{id, text, images: [url],
                                    files: [{name, url}]}]}
  GET  /media?k=<key>               a file a reply links to as /media?k=... (relative to this endpoint, same
                                    token), with its content type
  POST /cancel {id}                 {"result": text}: stop one question (the id /send returned) and leave the
                                    others alone: dropped if it's still waiting, its turn stopped if it's running

"discord" is the app's Discord switch (missing = false). On, the question is mirrored into the owner's DM and the
replies are the bot's DM messages after it. Off, nothing is posted to Discord: the question and the turn's replies
(its final answer and anything it sends with dm.py say/ask/file) stay in the bot's local store (overlay_local.py),
their images and files served by /media, while the exchange still joins the owner's conversation for later turns.

Try an overlay without Discord or a bot (also what CI uses):

  python3 overlay_bridge.py mock [--log sent.jsonl] [--save DIR] [--port 47823] [--delay 2.5]

serves the same endpoint (same code) with a stand-in backend: every /send is logged as a JSON line (text, image
sizes, and the color of each quarter of each image), and answered after a moment of "working" with a reply that
says what arrived (and whether the Discord switch was on). A question containing "/mockimage" also gets an image
back through /media; one cancelled while it's "working" is never answered. Ctrl+C stops it.
"""
import base64, hmac, http.server, json, os, secrets, struct, subprocess, sys, threading, time, urllib.parse, uuid
import zlib

PORT = 47823
MAX_BODY = 40 * 1024 * 1024
MAX_IMAGES = 4


# --- where the endpoint file lives ---
def user_file():
    """This user's endpoint file (see the top of this file)."""
    if os.environ.get("PROMINENCE_OVERLAY_ENDPOINT"):
        return os.environ["PROMINENCE_OVERLAY_ENDPOINT"]
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "prominence", "overlay_endpoint.json")


def wsl_windows_file():
    """Under WSL: the Windows user's endpoint file (WSL2 forwards localhost, so the Windows overlay can reach a bot
    running in WSL). None elsewhere."""
    if sys.platform != "linux" or os.environ.get("PROMINENCE_OVERLAY_ENDPOINT"):
        return None
    try:
        if "microsoft" not in open("/proc/version").read().lower():
            return None
        appdata = subprocess.run(["cmd.exe", "/c", "echo %APPDATA%"], capture_output=True, text=True,
                                 timeout=10, cwd="/mnt/c").stdout.strip()
        path = subprocess.run(["wslpath", "-u", appdata], capture_output=True, text=True, timeout=10).stdout.strip()
        return os.path.join(path, "prominence", "overlay_endpoint.json") if path.startswith("/") else None
    except (OSError, subprocess.SubprocessError):
        return None


def endpoint_files():
    return [f for f in (user_file(), wsl_windows_file()) if f]


def write_private(path, obj):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    try:
        os.chmod(path + ".tmp", 0o600)
    except OSError:
        pass
    os.replace(path + ".tmp", path)


def saved_token():
    """The token from the last run, so overlays that already read the file keep working across restarts."""
    for f in endpoint_files():
        try:
            return json.load(open(f))["token"]
        except (OSError, ValueError, KeyError):
            pass
    return None


# --- images ---
def png_size(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", data[16:24])


def png_pixels(data):
    """Decode an 8-bit, non-interlaced PNG (what the overlays send) to (width, height, rows of RGB tuples). Plain
    Python, so the mock needs nothing installed; returns None for anything it doesn't handle."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, hdr = 8, [], None
    while pos + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            idat.append(chunk)
        elif kind == b"IEND":
            break
        pos += 12 + n
    if not hdr:
        return None
    w, h, depth, ctype, _, _, interlace = hdr
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(ctype)
    if depth != 8 or interlace or not channels:
        return None
    raw = zlib.decompress(b"".join(idat))
    stride = w * channels
    rows, prev = [], bytearray(stride)
    for y in range(h):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - channels] if i >= channels else 0
            b = prev[i]
            c = prev[i - channels] if i >= channels else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        if channels >= 3:
            rows.append([tuple(line[x * channels:x * channels + 3]) for x in range(w)])
        else:
            rows.append([(line[x * channels],) * 3 for x in range(w)])
    return w, h, rows


COLORS = {"red": (229, 57, 53), "green": (67, 160, 71), "blue": (30, 136, 229), "yellow": (253, 216, 53),
          "black": (0, 0, 0), "white": (255, 255, 255)}


def color_name(rgb):
    name, best = min(((k, sum((a - b) ** 2 for a, b in zip(rgb, v))) for k, v in COLORS.items()), key=lambda t: t[1])
    return name if best < 60 ** 2 * 3 else "#%02x%02x%02x" % rgb


def quarters(data):
    """The color at the middle of each quarter of a PNG: [top-left, top-right, bottom-left, bottom-right]."""
    try:
        got = png_pixels(data)
    except (zlib.error, ValueError, IndexError):
        got = None
    if not got:
        return None
    w, h, rows = got
    return [color_name(rows[int(h * fy)][int(w * fx)]) for fy in (0.25, 0.75) for fx in (0.25, 0.75)]


def save_image(data, path, max_side=1568):
    """The overlay's PNG as a JPEG an agent can Read, at most `max_side` px (small regions are doubled so tiny
    text gets more pixels). Uses sips on macOS, else Pillow if it's installed, else keeps the PNG. Returns the
    path written, or None."""
    size = png_size(data)
    side = max(size) if size else 0
    target = max_side if side > max_side else min(side * 2, max_side) if 0 < side < max_side // 2 else None
    if sys.platform == "darwin" and os.path.exists("/usr/bin/sips"):
        raw = path + ".src.png"
        try:
            with open(raw, "wb") as f:
                f.write(data)
            cmd = ["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "85"]
            cmd += ["-Z", str(target)] if target else []
            subprocess.run(cmd + [raw, "--out", path], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            print("overlay image failed:", repr(e)[:120], flush=True)
        finally:
            if os.path.exists(raw):
                os.remove(raw)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        if target:
            k = target / max(im.size)
            im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))))
        im.save(path, "JPEG", quality=85)
        return path
    except Exception:
        png = path.rsplit(".", 1)[0] + ".png"
        with open(png, "wb") as f:
            f.write(data)
        return png


# --- the HTTP side ---
class Backend:
    """What the bridge asks of whoever answers (bot.py's backend, or MockBackend below)."""

    def busy(self):
        return False

    def avatar(self):
        """PNG bytes or None."""
        return None

    def send(self, text, images, device=None, discord=False):
        """`images`: PNG bytes, at most MAX_IMAGES. `discord`: the app's Discord switch. Returns {"id", "after"} or
        {"immediate": text}."""
        raise NotImplementedError

    def media(self, key):
        """A file a reply links to as /media?k=<key>: (bytes, content type), or None."""
        return None

    def status(self, rid, after):
        return {"done": True, "unknown": True, "messages": [], "working": None}

    def stop(self):
        """/stop typed in the overlay: stop whatever is running; returns what to show."""
        return "nothing running"

    def cancel(self, rid):
        """The stop button on one question (the id send() returned): drop it if it's still waiting, stop its turn if
        it's running, and leave every other task alone; returns what to show."""
        return "nothing running"


class Handler(http.server.BaseHTTPRequestHandler):
    backend = None  # set on the subclass serve() makes
    token = ""
    remote = None   # overlay_remote, for the tailscale listener (serve_remote)
    device = None   # the paired device behind a remote request
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def _reply(self, code, obj, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        if self.remote:
            err, self.device = self.remote.authorize(self.client_address[0], self.headers,
                                                     urllib.parse.urlparse(self.path).path)
            self._deny = err
            return err is None
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        # a browser page can't use this: no Origin allowed, the Host must be loopback, and the token is secret
        return bool(host in ("127.0.0.1", "localhost") and not self.headers.get("Origin") and self.token
                    and hmac.compare_digest(token.encode(), self.token.encode()))

    def _refuse(self):
        code, err = getattr(self, "_deny", None) or (401, "unauthorized")
        if self.remote:
            print(f"overlay remote: refused {self.client_address[0]} {self.path.split('?')[0]}: {err}", flush=True)
        return self._reply(code, {"error": err})

    def do_GET(self):
        if not self._authed():
            return self._refuse()
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/ping":
                return self._reply(200, {"ok": True, "busy": bool(self.backend.busy()),
                                         "device": (self.device or {}).get("name")})
            if u.path == "/avatar":
                data = self.backend.avatar()
                return self._reply(200, data, "image/png") if data else self._reply(404, {"error": "no avatar"})
            if u.path == "/status":
                after = (q.get("after") or ["0"])[0]
                if not after.isdigit():
                    return self._reply(400, {"error": "bad after"})
                return self._reply(200, self.backend.status((q.get("id") or [""])[0], after))
            if u.path == "/media":
                got = self.backend.media((q.get("k") or [""])[0])
                return self._reply(200, got[0], got[1]) if got else self._reply(404, {"error": "no such file"})
            return self._reply(404, {"error": "not found"})
        except Exception as e:
            print("overlay error:", repr(e), flush=True)
            return self._reply(500, {"error": repr(e)[:200]})

    def do_POST(self):
        if not self._authed():
            return self._refuse()
        if self.path not in ("/send", "/pair", "/cancel") or (self.path == "/pair" and not self.remote):
            return self._reply(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= (4096 if self.path == "/pair" else MAX_BODY):
            return self._reply(413, {"error": "too big"})
        try:
            body = json.loads(self.rfile.read(n))
            if self.path == "/pair":
                got = self.remote.redeem(str(body.get("code") or ""), str(body.get("name") or ""),
                                         str(body.get("os") or ""))
                if isinstance(got, str):
                    print(f"overlay remote: pairing from {self.client_address[0]} failed: {got}", flush=True)
                    return self._reply(403, {"error": got})
                print(f"overlay remote: paired {got[0]} ({body.get('name')}, {body.get('os')}) "
                      f"from {self.client_address[0]}", flush=True)
                return self._reply(200, {"device": got[0], "token": got[1]})
            if self.path == "/cancel":
                return self._reply(200, {"result": self.backend.cancel(str(body.get("id") or ""))})
            text = str(body.get("text") or "").strip()
            images = [base64.b64decode(str(b)) for b in (body.get("images") or []) if b][:MAX_IMAGES]
            if not text and not images:
                return self._reply(400, {"error": "empty"})
            if text.lower() == "/stop" and not images:
                return self._reply(200, {"id": None, "immediate": self.backend.stop()})
            return self._reply(200, self.backend.send(text, images, self.device, discord=bool(body.get("discord"))))
        except Exception as e:
            print("overlay error:", repr(e), flush=True)
            return self._reply(500, {"error": repr(e)[:200]})


def serve(backend, port=PORT, files=None, block=True):
    """Listen on 127.0.0.1 (`port`, or any free port if it's taken) and write the endpoint file(s). Returns the
    server when block=False."""
    token = saved_token() or secrets.token_urlsafe(32)
    handler = type("OverlayHandler", (Handler,), {"backend": backend, "token": token})
    srv = None
    for p in (port, 0):
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", p), handler)
            break
        except OSError as e:
            print(f"overlay: port {p} unavailable ({e})", flush=True)
    if not srv:
        return None
    srv.daemon_threads = True
    for path in files or endpoint_files():
        try:
            write_private(path, {"port": srv.server_address[1], "token": token})
        except OSError as e:
            print(f"overlay: can't write {path} ({e})", flush=True)
    print(f"overlay endpoint on 127.0.0.1:{srv.server_address[1]}", flush=True)
    if not block:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv
    srv.serve_forever()


def serve_remote(backend, remote):
    """Opt-in remote mode (overlay_remote.py): the same endpoint bound only to this computer's Tailscale IPv4
    (never 0.0.0.0); every request must come from one of the owner's own tailnet nodes and carry a paired device
    token. Waits for Tailscale to come up and rebinds if the address changes. Never returns."""
    handler = type("RemoteOverlayHandler", (Handler,), {"backend": backend, "remote": remote})
    srv, bound = None, None
    while True:
        me = remote.self_status(max_age=0)
        ip = (me or {}).get("ip")
        if ip != bound:
            if srv:
                srv.shutdown()
                srv.server_close()
                srv, bound = None, None
                print("overlay remote: tailscale address changed or went away, listener closed", flush=True)
            if ip:
                try:
                    srv = http.server.ThreadingHTTPServer((ip, remote.PORT), handler)
                    srv.daemon_threads = True
                    bound = ip
                    threading.Thread(target=srv.serve_forever, daemon=True).start()
                    print(f"overlay remote endpoint on {ip}:{remote.PORT} (tailscale only)", flush=True)
                except OSError as e:
                    srv = None
                    print(f"overlay remote: can't bind {ip}:{remote.PORT} ({e})", flush=True)
        time.sleep(60)


# --- the stand-in backend ---
def mock_avatar(side=128):
    """A magenta disc on transparent, easy for a test to find on screen."""
    raw = bytearray()
    r = side / 2
    for y in range(side):
        raw.append(0)
        for x in range(side):
            inside = (x + 0.5 - r) ** 2 + (y + 0.5 - r) ** 2 <= r * r
            raw += bytes((255, 0, 255, 255)) if inside else bytes(4)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))


class MockBackend(Backend):
    def __init__(self, log=None, save=None, delay=2.5):
        self.log, self.save, self.delay = log, save, delay
        self.reqs, self.lock = {}, threading.RLock()
        self.png = mock_avatar()
        self.files = {}  # media key -> (bytes, content type)

    def busy(self):
        now = time.time()
        return any(now - r["at"] < self.delay for r in self.reqs.values())

    def avatar(self):
        return self.png

    def send(self, text, images, device=None, discord=False):
        rid = uuid.uuid4().hex[:12]
        sizes = ["%dx%d" % png_size(b) if png_size(b) else "not-png" for b in images]
        grids = [quarters(b) for b in images]
        if self.save:
            os.makedirs(self.save, exist_ok=True)
            for k, b in enumerate(images):
                with open(os.path.join(self.save, f"{rid}-{k}.png"), "wb") as f:
                    f.write(b)
        entry = {"id": rid, "text": text, "images": sizes, "quarters": grids, "bytes": [len(b) for b in images],
                 "at": time.time(), "discord": bool(discord)}
        print("SEND", json.dumps(entry), flush=True)
        self._log(entry)
        after = str(int(time.time() * 1000))
        answer = f"got it: **{text or '(no text)'}**"
        if images:
            answer += "\n\n" + "\n".join(f"- image {k + 1}: {s}" + (f", quarters {' '.join(g)}" if g else "")
                                         for k, (s, g) in enumerate(zip(sizes, grids)))
        answer += f"\n\n(discord {'on' if discord else 'off'})"
        media = []
        if "/mockimage" in text:
            key = uuid.uuid4().hex[:16] + ".png"
            with self.lock:
                self.files[key] = (self.png, "image/png")
            media = [f"/media?k={key}"]
        with self.lock:
            self.reqs[rid] = {"at": time.time(), "after": after, "answer": answer, "images": media,
                              "delivered": False}
        return {"id": rid, "after": after}

    def status(self, rid, after):
        with self.lock:
            r = self.reqs.get(rid)
            if not r:
                return {"done": True, "unknown": True, "messages": [], "working": None}
            if r.get("cancelled"):
                return {"done": True, "working": None, "route": "queue", "messages": []}
            age = time.time() - r["at"]
            msgs = []
            if age > self.delay:
                msgs.append({"id": str(int(r["after"]) + 1), "text": r["answer"], "images": r["images"], "files": []})
                if not r["delivered"]:
                    r["delivered"] = True
                    self._log({"id": rid, "delivered": True, "at": time.time()})
        return {"done": age > self.delay + 0.5, "working": None if age > self.delay else "looking at it",
                "route": "queue", "messages": msgs}

    def stop(self):
        return "nothing running"

    def cancel(self, rid):
        with self.lock:
            r = self.reqs.get(rid)
            if not r or r["delivered"] or r.get("cancelled") or time.time() - r["at"] > self.delay:
                return "nothing running"
            r["cancelled"] = True
            r["at"] = 0  # no longer busy
        self._log({"id": rid, "cancelled": True, "at": time.time()})
        return "stopped"

    def media(self, key):
        with self.lock:
            return self.files.get(key)

    def _log(self, entry):
        if self.log:
            with self.lock, open(self.log, "a") as f:
                f.write(json.dumps(entry) + "\n")


def main(argv):
    if not argv or argv[0] != "mock":
        print(__doc__.strip())
        return 2

    def opt(k, default=None):
        return argv[argv.index(k) + 1] if k in argv and argv.index(k) + 1 < len(argv) else default
    backend = MockBackend(log=opt("--log"), save=opt("--save"), delay=float(opt("--delay", 2.5)))
    files = [opt("--endpoint")] if opt("--endpoint") else None
    srv = serve(backend, port=int(opt("--port", PORT)), files=files, block=False)
    if not srv:
        return 1
    print("mock bot ready; endpoint file:", ", ".join(files or endpoint_files()), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
