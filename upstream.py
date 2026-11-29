"""Updates from the upstream repo (config "upstream_repo", default prominence-chan/prominence-chan).
Zero-LLM until there's something new: meant for launchd / cron / a systemd timer every 1-2 hours.
Run with python3, from anywhere:

  upstream.py check          fetch; if upstream has new commits since the last check, prepare a merge
                             proposal, have the fast model summarize what changed and DM it to the owner.
                             Prints "up to date" and exits 0 otherwise (no model call, no DM)
  upstream.py status         tracked base, upstream head, the pending proposal
  upstream.py show           the pending proposal in full (per-file result, where the files are)
  upstream.py apply [--clean-only]
                             take the pending proposal: snapshot, copy the merged files in, check, log,
                             queue a restart (selfupdate.py). Refuses while any file has conflicts unless
                             --clean-only (then those files stay as they are and remain listed)
  upstream.py skip           mark upstream's current head as handled without applying anything
  upstream.py base <commit>  set the upstream commit this install is in sync with

Nothing is ever applied on its own: `check` only proposes. How a merge works (core / overlay):
  - core = the files upstream tracks. Each one changed upstream is merged three ways: the base version
    (upstream at the last commit this install took) -> upstream's new version, applied onto the local
    file. Local edits to core files (self-updates, the owner's tweaks) survive; where both sides
    changed the same lines the file is a conflict and is left for the owner (or their agent) to port
    by hand from the proposal's upstream.diff.
  - overlay = everything upstream doesn't track: config.json, the data dir (state, logs, token),
    the local/ folder and any other files of your own. Never read or written by a merge. A file new
    upstream whose name you already use is reported as a collision, not overwritten.
  - "upstream_skip" (config, list of globs): core files you've taken over completely; never merged.
"""
import fnmatch, json, os, shutil, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

STATE_FILE = config.data("upstream_state.json")
WORK = config.data("upstream")              # the upstream clone and the proposals live here
CLONE = os.path.join(WORK, "repo")
PROPOSALS = os.path.join(WORK, "proposals")
SKIP = config.get_list("upstream_skip")
REMOTE = config.get("upstream_url") or f"https://github.com/{config.UPSTREAM_REPO}.git"  # any git URL works
BRANCH = config.UPSTREAM_BRANCH


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except (OSError, ValueError):
        return {}


def save_state(st):
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(st, f, indent=1)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def git(*args, cwd=CLONE, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout


def fetch():
    """Upstream's head commit, after updating the local clone."""
    os.makedirs(WORK, exist_ok=True)
    if not os.path.isdir(os.path.join(CLONE, ".git")):
        subprocess.run(["git", "clone", "--quiet", "--no-checkout", REMOTE, CLONE], check=True,
                       capture_output=True, timeout=300)
    git("fetch", "--quiet", "origin", BRANCH)
    return git("rev-parse", "FETCH_HEAD").strip()


def initial_base(head):
    """Where an install with no recorded base stands: the merge base if this folder is itself a clone
    of upstream, else upstream's current head (a fresh install is in sync with what it was copied from)."""
    if os.path.isdir(os.path.join(HERE, ".git")):
        try:
            local = git("rev-parse", "HEAD", cwd=HERE).strip()
            git("fetch", "--quiet", HERE, local)  # make the local commit known to the clone
            return git("merge-base", local, head).strip()
        except RuntimeError:
            pass
    return head


def show(commit, path):
    r = subprocess.run(["git", "show", f"{commit}:{path}"], cwd=CLONE, capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 else None


def skipped(path):
    return path.startswith("local/") or any(fnmatch.fnmatch(path, g) for g in SKIP)


def propose(base, head):
    """Merge base..head onto this install into a proposal folder (nothing here is touched)."""
    out = os.path.join(PROPOSALS, head[:12])
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(os.path.join(out, "files"))
    files = []
    for line in git("diff", "--name-status", "--no-renames", base, head).splitlines():
        status, path = line.split("\t", 1)
        entry = {"path": path, "status": status}
        local = os.path.join(HERE, path)
        if skipped(path):
            entry["result"] = "skipped"
        elif status == "D":
            entry["result"] = "deleted upstream (left in place)"
        else:
            theirs = show(head, path)
            old = show(base, path) if status != "A" else b""
            mine = open(local, "rb").read() if os.path.exists(local) else None
            if mine is None and status != "A":
                entry["result"] = "not here (removed locally, left out)"
                merged = None
            elif mine is None:
                entry["result"] = "new"
                merged = theirs
            elif mine == theirs:
                entry["result"] = "already there"
                merged = None
            elif status == "A":
                entry["result"] = "collision"  # a local file of the same name: never overwritten
                merged = None
            elif mine == old:
                entry["result"] = "clean"
                merged = theirs
            else:
                tmp = os.path.join(out, "tmp")
                os.makedirs(tmp, exist_ok=True)
                paths = []
                for name, blob in (("mine", mine), ("base", old or b""), ("theirs", theirs)):
                    p = os.path.join(tmp, name)
                    open(p, "wb").write(blob)
                    paths.append(p)
                r = subprocess.run(["git", "merge-file", "-p", "-L", "local", "-L", "base", "-L", "upstream",
                                    *paths], capture_output=True, timeout=60)
                merged = r.stdout
                entry["result"] = "clean (merged with local edits)" if r.returncode == 0 else \
                    f"conflict ({r.returncode} hunk{'s' if r.returncode != 1 else ''})"
                shutil.rmtree(tmp, ignore_errors=True)
            if merged is not None:
                dest = os.path.join(out, "files", path)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                open(dest, "wb").write(merged)
        files.append(entry)
    open(os.path.join(out, "upstream.diff"), "w").write(git("diff", base, head))
    log = git("log", "--no-merges", "--format=%h %s", f"{base}..{head}")
    prop = {"base": base, "head": head, "dir": out, "files": files, "log": log, "time": time.time()}
    json.dump(prop, open(os.path.join(out, "proposal.json"), "w"), indent=1)
    return prop


def counts(prop):
    res = [f["result"] for f in prop["files"]]
    take = sum(r.startswith(("clean", "new")) for r in res)
    bad = sum(r.startswith(("conflict", "collision")) for r in res)
    return take, bad


def summarize(prop):
    """A few lines on what changed, from the fast model; the raw commit list if that fails."""
    diff = open(os.path.join(prop["dir"], "upstream.diff")).read()
    prompt = ("Summarize these upstream changes to a Discord bot's code for its owner, who runs their own "
              "copy. 2-5 short lowercase lines, plain text sentences, no headers, bullets, dashes or emoji: what changed and "
              "whether it matters to them. Don't list file names unless it helps.\n\nCommits:\n" + prop["log"]
              + "\n\nDiff (may be cut short):\n" + diff[:14000])
    try:
        r = subprocess.run([config.CLAUDE, "-p", "--model", config.FAST_MODEL, "--output-format", "text"],
                           input=prompt, capture_output=True, text=True, timeout=180)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "\n".join(prop["log"].splitlines()[:10])


def dm_owner(text, source="upstream"):
    """DM the owner as the bot (and log it where the bot looks for what it has told them)."""
    if not config.OWNER_ID:
        print(text)
        return
    headers = {"Authorization": "Bot " + config.token(), "Content-Type": "application/json",
               "User-Agent": "DiscordBot (https://github.com/prominence-chan/prominence-chan, 1)"}

    def call(method, path, body):
        req = urllib.request.Request("https://discord.com/api/v10" + path, method=method, headers=headers,
                                     data=json.dumps(body).encode())
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read() or b"{}")
    ch = call("POST", "/users/@me/channels", {"recipient_id": config.OWNER_ID})["id"]
    for part in [p for p in text.split("\n\n") if p.strip()]:
        call("POST", f"/channels/{ch}/messages", {"content": part[:2000], "allowed_mentions": {"parse": []}})
    try:
        import workflows
        workflows.log_sent(source, text)
    except Exception:  # noqa: BLE001  (an older workflows.py without the outbox)
        pass


def check():
    head = fetch()
    st = load_state()
    if not st.get("base"):
        st["base"] = st["notified"] = initial_base(head)
        save_state(st)
        print(f"tracking upstream from {st['base'][:12]}")
        if st["base"] == head:
            return 0
    if st.get("notified") == head:
        print("up to date")
        return 0
    prop = propose(st["base"], head)
    st["proposal"], st["notified"] = prop["dir"], head
    save_state(st)
    take, bad = counts(prop)
    if not take and not bad:
        print("new upstream commits, nothing to merge here")
        return 0
    n = len(prop["log"].splitlines())
    tail = f"{take} file{'s' if take != 1 else ''} would merge clean" + (
        f", {bad} need a hand (conflicts, see {prop['dir']}/upstream.diff)" if bad else "")
    dm_owner(f"upstream has {n} new commit{'s' if n != 1 else ''} ({config.UPSTREAM_REPO}):\n"
             + summarize(prop) + f"\n\n{tail}. nothing applied yet: say merge upstream, or "
             f"`python3 {os.path.join(HERE, 'upstream.py')} apply`")
    print(f"proposal {prop['dir']}: {take} to take, {bad} conflicts")
    return 0


def pending():
    st = load_state()
    if not st.get("proposal") or not os.path.exists(os.path.join(st["proposal"], "proposal.json")):
        return st, None
    return st, json.load(open(os.path.join(st["proposal"], "proposal.json")))


def apply(clean_only):
    st, prop = pending()
    if not prop:
        print("no pending proposal (upstream.py check makes one)")
        return 1
    take, bad = counts(prop)
    if bad and not clean_only:
        print(f"{bad} file(s) conflict; port them by hand from {prop['dir']}/upstream.diff, then run "
              "`upstream.py apply --clean-only` for the rest (or resolve and re-run)")
        return 1
    todo = [f for f in prop["files"] if f["result"].startswith(("clean", "new"))]
    if not todo:
        print("nothing to apply")
    else:
        sp = os.path.join(HERE, "selfupdate.py")
        r = subprocess.run([sys.executable, sp, "snapshot", f"upstream merge {prop['head'][:12]}"],
                           capture_output=True, text=True)
        snap = r.stdout.strip().split("snapshot:", 1)[-1].strip()
        backup = {}
        for f in todo:
            dest = os.path.join(HERE, f["path"])
            backup[dest] = open(dest, "rb").read() if os.path.exists(dest) else None
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(os.path.join(prop["dir"], "files", f["path"]), dest)
        r = subprocess.run([sys.executable, sp, "check"], capture_output=True, text=True)
        if r.returncode:
            for dest, blob in backup.items():
                if blob is None:
                    os.remove(dest)
                else:
                    open(dest, "wb").write(blob)
            print("merged code doesn't pass selfupdate.py check, put everything back:\n" + r.stdout)
            return 1
        names = ", ".join(f["path"] for f in todo)
        subprocess.run([sys.executable, sp, "log", f"upstream merge {prop['base'][:7]}..{prop['head'][:7]}: {names}"
                        + (f" ({bad} conflicting file(s) left as they were)" if bad else "")])
        print(f"applied {len(todo)} file(s) (snapshot {snap})")
        if any(f["path"].endswith(".py") for f in todo):
            subprocess.run([sys.executable, sp, "restart", f"upstream merge {prop['head'][:12]}"])
    if not bad:
        st["base"] = prop["head"]
        st.pop("proposal", None)
    else:  # keep the proposal open for the conflicting files, but don't re-offer the clean ones
        prop["files"] = [f for f in prop["files"] if f not in todo]
        json.dump(prop, open(os.path.join(prop["dir"], "proposal.json"), "w"), indent=1)
    save_state(st)
    return 0


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "check":
        return check()
    if cmd in ("status", "show"):
        st, prop = pending()
        print("upstream:", config.UPSTREAM_REPO, BRANCH)
        print("base:", (st.get("base") or "none yet (run check)")[:12], "| last seen head:", (st.get("notified") or "-")[:12])
        if not prop:
            print("no pending proposal")
        else:
            take, bad = counts(prop)
            print(f"proposal {prop['dir']}: {take} to take, {bad} need a hand")
            if cmd == "show":
                print(prop["log"])
                for f in prop["files"]:
                    print(f"  {f['status']} {f['path']}: {f['result']}")
        return 0
    if cmd == "apply":
        return apply("--clean-only" in argv)
    if cmd == "skip":
        st = load_state()
        st["base"] = st["notified"] = fetch()
        st.pop("proposal", None)
        save_state(st)
        print("base is now", st["base"][:12])
        return 0
    if cmd == "base" and len(argv) > 1:
        fetch()
        st = load_state()
        st["base"] = git("rev-parse", argv[1]).strip()
        st.pop("proposal", None)
        st["notified"] = None
        save_state(st)
        print("base is now", st["base"][:12])
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
