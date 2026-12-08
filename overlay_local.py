"""The desktop overlay's local message store, for overlay turns with Discord off.

When an overlay sends a question with "discord": false, nothing of that exchange is posted to the owner DM: the
question, the bot's final reply, and whatever the agent sends with dm.py say/ask/file are appended here instead, and
the bridge's /status hands them to the app (media through the authed GET /media?k=<key>). bot.py and dm.py both write
it (dm.py runs inside the agent, so this is a file with a lock, not bot.py memory). The owner's own questions are kept
too (who="owner"), so owner_dm_history() and `dm.py recent` can fold the overlay-only exchange into what later turns
see.

Lives in <data dir>/overlay_local/. Line format (messages.jsonl): {"id": snowflake str, "at": unix time,
"who": "bot" | "owner", "text": str, "images": [key], "files": [{"name", "key"}], "device": str?}. Media keys name
files in media/.
"""
import fcntl, json, os, secrets, shutil, time

import config

DIR = os.path.join(config.DATA_DIR, "overlay_local")
KEEP_DAYS = 14         # older lines (and their media) are dropped when the log is trimmed
MAX_LINES = 2000
TRIM_AT = 512 * 1024   # bytes of log before a trim is considered
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
DISCORD_EPOCH_MS = 1420070400000


def _path(*names):
    return os.path.join(DIR, *names)


class _Locked:
    def __enter__(self):
        os.makedirs(_path("media"), mode=0o700, exist_ok=True)
        self.f = open(_path(".lock"), "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _next_id():
    """A Discord-style snowflake for now, strictly above every id handed out before (call under the lock), so the
    apps' `after` cursor never skips a message and local ids sort with Discord ones."""
    seq = _path("seq")
    now = (int(time.time() * 1000) - DISCORD_EPOCH_MS) << 22
    try:
        last = int(open(seq).read().strip() or 0)
    except (OSError, ValueError):
        last = 0
    new = max(now, last + 1)
    with open(seq + ".tmp", "w") as f:
        f.write(str(new))
    os.replace(seq + ".tmp", seq)
    return str(new)


def new_id():
    with _Locked():
        return _next_id()


def _store(path, name=None):
    """Copy a file into media/ under a fresh random key; returns (key, display name)."""
    name = os.path.basename(name or path) or "file"
    ext = os.path.splitext(name)[1].lower()
    key = secrets.token_urlsafe(12) + (ext if ext[1:].isalnum() and len(ext) <= 8 else "")
    dest = _path("media", key)
    shutil.copyfile(path, dest)
    os.chmod(dest, 0o600)
    return key, name


def post(text="", images=(), files=(), who="bot", msg_id=None, device=None):
    """Append one message. images/files: local paths (copied in; a bot's image file shows as an image). Returns its
    id."""
    with _Locked():
        imgs, fls = [], []
        for p in images:
            imgs.append(_store(p)[0])
        for p in files:
            if who == "bot" and os.path.splitext(p)[1].lower() in IMAGE_EXT:
                imgs.append(_store(p)[0])
                continue
            key, name = _store(p)
            fls.append({"name": name, "key": key})
        mid = str(msg_id or _next_id())
        line = {"id": mid, "at": time.time(), "who": who, "text": text or "", "images": imgs, "files": fls}
        if device:
            line["device"] = device
        with open(_path("messages.jsonl"), "a") as f:
            f.write(json.dumps(line) + "\n")
        _trim()
        return mid


def _read():
    try:
        with open(_path("messages.jsonl")) as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            row = json.loads(ln)
            int(row["id"])
            out.append(row)
        except (ValueError, KeyError, TypeError):
            pass
    return out


def _trim():
    """Keep the log short (under the lock): drop old lines and the media only they used."""
    log = _path("messages.jsonl")
    try:
        if os.path.getsize(log) < TRIM_AT:
            return
    except OSError:
        return
    cut = time.time() - KEEP_DAYS * 86400
    keep = [r for r in _read() if r.get("at", 0) >= cut][-MAX_LINES:]
    used = {k for r in keep for k in r.get("images") or []} | {f["key"] for r in keep for f in r.get("files") or []}
    with open(log + ".tmp", "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in keep)
    os.replace(log + ".tmp", log)
    for k in os.listdir(_path("media")):
        if k not in used:
            try:
                os.remove(_path("media", k))
            except OSError:
                pass


def since(after, who="bot"):
    """`who`'s messages after snowflake `after` (str/int), oldest first, in the shape the apps render: {id, text,
    images: [url], files: [{name, url}]}, media as /media?k=<key> on the same authed endpoint."""
    a = int(after or 0)
    out = [{"id": r["id"], "text": r.get("text") or "",
            "images": [f"/media?k={k}" for k in r.get("images") or []],
            "files": [{"name": f["name"], "url": f"/media?k={f['key']}"} for f in r.get("files") or []]}
           for r in _read() if r.get("who") == who and int(r["id"]) > a]
    return sorted(out, key=lambda m: int(m["id"]))


def recent(n=20):
    """The last n lines (both sides), oldest first, for context: [{id, at, who, text, images, files}]."""
    return sorted(_read(), key=lambda r: int(r["id"]))[-n:] if n > 0 else []


def media_path(key):
    """The stored file for a media key, or None (keys are random; nothing outside media/ is ever served)."""
    if not key or key.startswith(".") or ".." in key:
        return None
    if not all((c.isascii() and c.isalnum()) or c in "-_." for c in key):
        return None
    p = _path("media", key)
    return p if os.path.isfile(p) else None
