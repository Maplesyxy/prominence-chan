"""Zero-LLM preflight checks for workflows (attach with `workflows.py add/edit ... --preflight "python3 preflight.py
..."`). The bot runs a workflow's preflight before waking any model: exit 10 = nothing to do (a quiet skip, no
model run); any other exit = run the model, with this output handed to it as context. A crash or timeout also
runs the model (fail open). Run with python3, from anywhere:

  preflight.py unchanged <key> [--due-window 8h] [--force-hours 12] [--force-at 11,14] [--wid W] -- <shell cmd>
                                           exit 10 when <cmd>'s output hashes the same as at the last real run, no
                                           memo `DUE:` line falls inside the due window, no memo `CHECK:` time has
                                           passed since the last real run, the last real run is newer than
                                           --force-hours and the hour isn't one of --force-at. Prints the output
                                           otherwise (the model gets it, so it needn't fetch it again)
  preflight.py inputs <name>               runs the shell commands listed under <name> in the config setting
                                           "preflight_inputs" and prints each one's output under a header: what a
                                           check reads that can be fetched without a model (good as the <cmd> of
                                           `unchanged`: `unchanged mail -- python3 preflight.py inputs mail`)
  preflight.py soon [36h] [--tags a,b] [--words REGEX] [--wid W] [-- <shell cmd>]
                                           exit 10 unless an exam / deadline / appointment / interview-like item is
                                           dated on a day inside the window: `EXAM:`/`DUE:` lines in the workflow
                                           memo, context notes with one of the tags (default: config
                                           "preflight_soon_tags", else exam,deadline), and <cmd>'s output lines.
                                           Dates are YYYY-MM-DD or MM-DD. Prints the hits

Memo lines these read (a run writes them into its memo with `workflows.py state`, one per line):
  DUE: 2026-12-02 20:30 rent transfer      something due then (wakes the run inside --due-window)
  CHECK: 2026-11-30 18:00 package tracking look again at this time
  EXAM: 2026-12-02 08:00 driving test      a dated event `soon` looks for
--wid defaults to $PREFLIGHT_WID (the bot sets it, and $PREFLIGHT_LAST_REAL: when the model last really ran).
"""
import os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402
import pulse  # noqa: E402

QUIET = 10


def _opt(args, k, default=None):
    if k in args:
        i = args.index(k)
        if i + 1 < len(args):
            return args[i + 1]
    return default


def _memo(wid):
    if not wid:
        return ""
    try:
        import workflows as wf
        return (wf.load()["workflows"].get(wid) or {}).get("state") or ""
    except Exception:
        return ""


def _sh(cmd, timeout=60):
    try:
        r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=timeout, cwd=HERE)
        return (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return f"(timed out: {cmd[:80]})"


def pulse_duration(s):
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([mhd])", str(s).lower()):
        total += float(num) * {"m": 60, "h": 3600, "d": 86400}[unit]
    return total or 36 * 3600


def soon_lines(wid, tags, cmd=""):
    lines = []
    for tag in tags:
        out = _sh(f"{sys.executable} {os.path.join(HERE, 'context.py')} notes --tag {tag}", 30)
        # drop the '#id created (expires ...)' prefix: those dates aren't the item's
        lines += [re.sub(r"^#\d+ \S+ (\(expires [^)]*\) )?", "note ", l) for l in out.splitlines() if l.startswith("#")]
    for kind, t, what in pulse.memo_items(_memo(wid)):
        if kind in ("EXAM", "DUE"):
            lines.append(f"memo {kind} {time.strftime('%Y-%m-%d %H:%M', time.localtime(t))} {what}")
    if cmd:
        lines += [l for l in _sh(cmd, 60).splitlines() if l.strip()]
    seen, out = set(), []
    for l in lines:
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out


def cmd_soon(args, now=None):
    now = now or time.time()
    cmd = ""
    if "--" in args:
        i = args.index("--")
        args, cmd = args[:i], " ".join(args[i + 1:])
    vals = {_opt(args, k) for k in ("--wid", "--tags", "--words")}
    window = pulse_duration(next((a for a in args if not a.startswith("-") and a not in vals), "36h"))
    wid = _opt(args, "--wid") or os.environ.get("PREFLIGHT_WID")
    tags = [t for t in (_opt(args, "--tags") or ",".join(config.PREFLIGHT_SOON_TAGS)).split(",") if t.strip()]
    lines = soon_lines(wid, tags, cmd)
    # memo lines carry exact times and DUE lines name anything due, so they count whatever words they use
    memo = [l for l in lines if l.startswith(("memo EXAM", "memo DUE"))]
    hits = pulse.exam_hits([l for l in lines if l not in memo], now, window, _opt(args, "--words"))
    hits += pulse.exam_hits(memo, now, window, r".")
    # a memo line whose time already passed today doesn't count
    hits = [h for h in hits if not (h.startswith("memo ") and _memo_ended(h, now))]
    if not hits:
        print(f"nothing dated within {window / 3600:g}h ({len(lines)} lines checked)")
        return QUIET
    print(f"dated items within {window / 3600:g}h:\n" + "\n".join(h[:400] for h in hits[:12]))
    return 0


def _memo_ended(line, now):
    try:
        t = time.mktime(time.strptime(" ".join(line.split()[2:4]), "%Y-%m-%d %H:%M"))
        return t < now - 3 * 3600
    except ValueError:
        return False


def cmd_unchanged(args, now=None):
    now = now or time.time()
    if "--" not in args or not args or args[0].startswith("-"):
        print("usage: preflight.py unchanged <key> [...] -- <shell cmd>")
        return 2
    i = args.index("--")
    head, cmd = args[:i], " ".join(args[i + 1:])
    key = head[0]
    wid = _opt(head, "--wid") or os.environ.get("PREFLIGHT_WID")
    try:
        last_real = float(os.environ.get("PREFLIGHT_LAST_REAL") or 0)
    except ValueError:
        last_real = 0.0
    due_window = pulse_duration(_opt(head, "--due-window", "8h"))
    force_hours = float(_opt(head, "--force-hours", "0") or 0)
    force_at = {int(h) for h in (_opt(head, "--force-at") or "").split(",") if h.strip().isdigit()}
    out = _sh(cmd, 90)
    same = pulse.fp_check(key, pulse.fingerprint(out), wid, now)
    why = []
    if not same:
        why.append("inputs changed since the last real run")
    why += pulse.memo_wake(_memo(wid), now, last_real, due_window)
    if force_hours and now - last_real >= force_hours * 3600:
        why.append(f"last real run over {force_hours:g}h ago")
    if time.localtime(now).tm_hour in force_at:
        why.append(f"{time.localtime(now).tm_hour}:00 is a forced full run")
    if not why:
        print(f"unchanged since the last real run ({key}), nothing due in the memo")
        return QUIET
    print("run because: " + "; ".join(why) + "\n--- inputs (already fetched for you) ---\n" + out.strip()[-6000:])
    return 0


def cmd_inputs(args):
    sets = config.PREFLIGHT_INPUTS
    if not args or args[0] not in sets:
        print("inputs <name>: names come from the config setting preflight_inputs "
              f"({', '.join(sorted(sets)) or 'none set'})")
        return 2
    cmds = sets[args[0]]
    if isinstance(cmds, str):
        cmds = [cmds]
    parts = []
    for c in cmds:
        parts += [f"## {c}", _sh(str(c), 60)]
    print("\n".join(p.strip() for p in parts))
    return 0


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    cmd, rest = argv[0], argv[1:]
    if cmd == "soon":
        return cmd_soon(rest)
    if cmd == "unchanged":
        return cmd_unchanged(rest)
    if cmd == "inputs":
        return cmd_inputs(rest)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
