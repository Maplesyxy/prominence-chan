"""Pair an overlay (prominence-overlay) on ANOTHER machine with this bot over Tailscale. Optional: an overlay on the
same machine as the bot needs no pairing (it reads the localhost endpoint file). Remote mode is off until
"overlay_remote": true is in config.json (then restart the bot).

  overlay_pair.py new [name] [--qr file.png]   one-time pairing code (15 min) + the prom:// link to paste in the app
  overlay_pair.py list                         paired devices
  overlay_pair.py revoke <id>                  forget a device (its token stops working at once)
  overlay_pair.py check                        is the remote listener up on the tailscale address?

The app's setup screen asks for the prom://<tailscale ip>:47823/<CODE> link (or just the code plus the address).
Both machines must be logged into the same Tailscale account. See overlay_remote.py for the security model.
"""
import json, os, sys, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import overlay_remote as R  # noqa: E402


def qr(text, png=None):
    try:
        import segno
    except ImportError:
        print("(pip install segno for a QR code)")
        return
    q = segno.make(text, error="m")
    q.terminal(compact=True)
    if png:
        q.save(png, scale=8, border=3)
        print("qr saved to", png)


def check():
    me = R.self_status(max_age=0)
    if not me:
        print("tailscale isn't running on this computer, so remote mode is off")
        return 1
    try:
        urllib.request.urlopen(f"http://{me['ip']}:{R.PORT}/ping", timeout=4)
    except urllib.error.HTTPError as e:
        print(f"remote listener is up on {me['ip']}:{R.PORT} ({me['dns']}), answering {e.code} to unauthenticated pings")
        return 0
    except OSError as e:
        print(f"nothing answers on {me['ip']}:{R.PORT}: {e} (bot not restarted since remote mode was added?)")
        return 1
    print(f"remote listener up on {me['ip']}:{R.PORT}, but it answered an unauthenticated ping: that's wrong")
    return 1


def main(argv):
    cmd = argv[0] if argv else "new"
    if cmd == "new":
        rest = [a for a in argv[1:]]
        png = None
        if "--qr" in rest:
            i = rest.index("--qr")
            png = rest[i + 1] if i + 1 < len(rest) else "overlay_pair.png"
            del rest[i:i + 2]
        me = R.self_status(max_age=0)
        if not me:
            print("tailscale isn't running on this computer; start it first (remote mode only listens on tailscale)")
            return 1
        if not R.enabled():
            print('note: remote mode is off. add "overlay_remote": true to config.json and restart the bot, '
                  "or the code below won't be accepted")
        code = R.new_code(" ".join(rest))
        uri = R.pair_uri(code)
        print(f"pairing link (valid {R.CODE_TTL // 60} min, single use):\n\n  {uri}\n")
        print(f"or in the app: address {me['ip']} (or {me['dns']}), code {code}")
        qr(uri, png)
        return 0
    if cmd == "list":
        devs = R.devices()
        if not devs:
            print("no paired devices")
        for did, d in sorted(devs.items(), key=lambda kv: kv[1].get("created", 0)):
            seen = time.strftime("%m-%d %H:%M", time.localtime(d.get("last_seen", 0)))
            print(f"{did}  {d.get('name', '?'):24} {d.get('os', ''):8} last seen {seen}")
        return 0
    if cmd == "revoke" and len(argv) > 1:
        gone = R.revoke(argv[1])
        print(f"revoked {argv[1]} ({gone['name']})" if gone else f"no device {argv[1]}")
        return 0 if gone else 1
    if cmd == "check":
        return check()
    if cmd == "json":  # machine-readable `new`, for the bot itself
        me = R.self_status(max_age=0)
        code = R.new_code(" ".join(argv[1:])) if me else None
        print(json.dumps({"code": code, "uri": R.pair_uri(code) if code else None, "dns": (me or {}).get("dns")}))
        return 0 if me else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
