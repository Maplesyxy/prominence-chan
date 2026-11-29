"""Credit for prominence-chan in the bot's profile: the MIT + github.com/prominence-chan line at the end
of the bio, and the link the activity and the pfp message use. Zero-LLM, no network on import.

The bio (the application's description, max 400 characters) must END with the attribution line.
enforce() checks that and puts the line back if it's missing, moved or edited, keeping whatever else
the bio says; worker() runs it at startup, every few minutes, and right away when config.json changes.

The line can be reworded ("attribution_line" in config.json), but a line that drops "MIT" or
github.com/prominence-chan is ignored in favour of the default. Discord doesn't render masked links
([text](url)) in profile bios, so the default is plain text.
"""
import os, re, threading, time

ORG_URL = "https://github.com/prominence-chan"   # the link people get: the prominence-chan page
SHORT = "github.com/prominence-chan"
REPO_URL = "https://github.com/prominence-chan/prominence-chan"
DEFAULT_LINE = f"MIT · {SHORT}"
MASKED_LINE = f"[MIT prominence-chan]({REPO_URL})"  # for if Discord ever renders masked links in bios
BIO_MAX = 400
# earlier and alternative forms, removed from the middle of a bio before the line goes back at the end
_OLD = re.compile(r"\[MIT[^\]\n]*\]\(https?://(?:www\.)?github\.com/prominence-chan[^)\s]*\)"
                  r"|MIT\s*[·|:-]?\s*(?:https?://)?(?:www\.)?github\.com/prominence-chan(?:/prominence-chan)?/?",
                  re.I)


def line(custom=""):
    """The line to enforce: `custom` if it still says MIT and links github.com/prominence-chan, else the default."""
    custom = re.sub(r"\s+", " ", str(custom or "")).strip()
    if custom and "MIT" in custom and SHORT in custom.lower() and len(custom) <= 120:
        return custom
    return DEFAULT_LINE


def fixed_bio(desc, want, old=()):
    """The bio with `want` as its last line, or None when it already ends with it. Earlier attribution
    lines (the known forms, and `old`: lines enforced before a rewording) are taken out of the rest."""
    desc = (desc or "").replace("\r\n", "\n")
    if desc.rstrip().endswith(want):
        return None
    body = _OLD.sub("", desc)
    for gone in sorted({want, *old}, key=len, reverse=True):
        body = body.replace(gone, "")
    body = re.sub(r"[ \t]+\n", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    body = body[:BIO_MAX - len(want) - 2].rstrip()
    return (body + "\n\n" + want) if body else want


def enforce(call, want=DEFAULT_LINE, log=print, old=()):
    """Read the bio and fix it if needed. `call(method, url, body=None, quiet=...)` is the bot's REST helper
    (returns parsed JSON or None). Returns "ok", "fixed", or "error"."""
    app = call("GET", "https://discord.com/api/v10/applications/@me", quiet=(401, 403))
    if not app:
        return "error"
    new = fixed_bio(app.get("description"), want, old)
    if new is None:
        return "ok"
    if call("PATCH", "https://discord.com/api/v10/applications/@me", {"description": new}) is None:
        return "error"
    log(f"profile bio: put the attribution line back at the end ({want})")
    return "fixed"


def worker(call, want=lambda: DEFAULT_LINE, watch=(), every=600, poll=30, log=print):
    """Run enforce() now, then every `every` seconds, and within `poll` seconds of any file in `watch`
    (e.g. config.json) changing. `want` is called each time, so a reworded line takes effect live."""
    def mtimes():
        return tuple(os.path.getmtime(p) if os.path.exists(p) else 0 for p in watch)

    def loop():
        seen, last, used = mtimes(), 0.0, set()
        while True:
            now = time.monotonic()
            cur = mtimes()
            if cur != seen or now - last >= every or not last:
                seen = cur
                try:
                    now_line = want()
                    result = enforce(call, now_line, log, used - {now_line})
                    used.add(now_line)
                except Exception as e:  # noqa: BLE001  (never take the bot down over its bio)
                    log(f"profile bio check failed: {e!r}")
                    result = "error"
                last = now if result != "error" else now - every + 120  # retry sooner after an error
            time.sleep(poll)
    t = threading.Thread(target=loop, daemon=True, name="attribution")
    t.start()
    return t
