"""Updates from the upstream repo (config "upstream_repo", default prominence-chan/prominence-chan).
Zero-LLM until there's something new: meant for launchd / cron / a systemd timer every 1-2 hours.
Run with python3, from anywhere:

  upstream.py check          fetch; if upstream has new commits since the last check, prepare a merge
                             proposal. Simple ones (credit/license, docs, purely cosmetic) are applied
                             right away; the rest are DMed to the owner (fast-model summary) and applied
                             on their own after "upstream_auto_hours" (default 36) unless held. Also
                             applies a pending proposal whose time is up. Prints "up to date" and exits 0
                             when there's nothing (no model call, no DM)
  upstream.py status         tracked base, upstream head, the pending proposal and when it auto-applies
  upstream.py show           the pending proposal in full (per-file result, where the files are)
  upstream.py apply [--clean-only]
                             take the pending proposal now: snapshot, copy the merged files in, check,
                             log, queue a restart (selfupdate.py). Refuses while any file has conflicts
                             unless --clean-only (then those files stay as they are and remain listed)
  upstream.py hold           the owner said no / wait: never auto-apply the pending proposal (or later
                             ones) until `apply`, `skip`, `base` or `unhold`
  upstream.py unhold         let auto-apply run again
  upstream.py rollback       undo the last apply (the exact files it replaced), log, queue a restart;
                             the proposal stays pending, on hold
  upstream.py skip           mark upstream's current head as handled without applying anything
  upstream.py base <commit>  set the upstream commit this install is in sync with

What applies without the owner (always snapshotted first, rollback kept, the owner told in one line after):
  - right away: changes classified simple = only docs/assets, comment/whitespace-only code, or credit/
    license text. Zero-LLM heuristics first (AST compare, size, red-flag words), then the fast model has to
    agree; anything touching logic, permissions, persona/voice/prompts, safety rules, config semantics or
    performance is not simple. "upstream_auto_simple": false turns this off.
  - after the timeout: everything else that merges clean. "upstream_auto_hours": 0 means never.
  Never on their own: conflicts/collisions, a held proposal, or a base that isn't an ancestor of upstream's
  head (upstream rewrote history or this install tracks a side branch: a diff could undo things).

How a merge works (core / overlay):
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
import ast, fnmatch, json, os, re, shutil, subprocess, sys, time, urllib.request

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
AUTO_HOURS = float(config.get("upstream_auto_hours", 36) or 0)  # 0: never apply on a timer
AUTO_SIMPLE = config.get_bool("upstream_auto_simple", True)     # apply simple changes right away
DOC_EXT = (".md", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")  # not .txt: data/*.txt is read by the code
SIMPLE_MAX_LINES = 60   # changed lines, at most, in a change that can count as simple
CREDIT = re.compile(r"\bMIT\b|licen[cs]e|attribution|credit|copyright|SOURCE_(URL|SHORT)|github\.com/prominence-chan", re.I)
RED_FLAG = re.compile(r"permission|bypass|dangerous|sandbox|safety|safe\b|persona|identity|style|voice|prompt|system|"
                      r"rule|admin|owner|allow|deny|token|secret|password|subprocess|os\.system|exec\(|eval\(|"
                      r"^\s*(import|from)\s|rm -|delete|remove|get(_bool|_list|_dict)?\(|environ|timeout|sleep|"
                      r"interval|every|model|effort|gate|chance|limit|cooldown|retry|thread|lock|def |class |lambda|"
                      r"return|if |while |for |try:|except", re.I)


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


def _strip_docstrings(tree):
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(getattr(body[0], "value", None), ast.Constant) and isinstance(body[0].value.value, str):
            body[0].value.value = ""
    return ast.dump(tree, include_attributes=False)


def same_code(old, new):
    """True when two versions of a .py file differ only in comments, whitespace and docstrings."""
    try:
        return _strip_docstrings(ast.parse(old or b"")) == _strip_docstrings(ast.parse(new or b""))
    except (SyntaxError, ValueError):
        return False


def classify(prop):
    """Is this proposal simple enough to apply without asking? -> (simple, why). Conservative: any doubt
    is "not simple". Zero-LLM heuristics decide most cases; the fast model has the last word on the rest."""
    take = [f for f in prop["files"] if f["result"].startswith(("clean", "new"))]
    _, bad = counts(prop)
    if bad or not take:
        return False, "conflicts" if bad else "nothing to take"
    if not ancestor(prop["base"], prop["head"]):
        return False, "base isn't an ancestor of upstream's head"
    code = []
    for f in take:
        path = f["path"]
        if path.endswith(DOC_EXT) or os.path.basename(path).upper().startswith("LICENSE"):
            continue                                   # docs and pictures
        if not path.endswith(".py") or f["status"] == "A":
            return False, f"{path}: not a doc, or a new file"
        if same_code(show(prop["base"], path), show(prop["head"], path)):
            continue                                   # comments / whitespace / docstrings only
        code.append(path)
    if not code:
        return True, "docs, comments or whitespace only"
    diff = git("diff", "-U0", prop["base"], prop["head"], "--", *code)
    changed = [ln[1:] for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
    if len(changed) > SIMPLE_MAX_LINES:
        return False, f"{len(changed)} changed lines"
    for ln in changed:
        bare = ln.strip()
        if not bare or bare.startswith("#"):
            continue
        if not CREDIT.search(ln) and RED_FLAG.search(ln):
            return False, f"touches code: {bare[:80]}"
    # what's left is small, red-flag-free or credit-related: the fast model has to call it simple too
    prompt = ("You review an upstream change to a Discord bot's code before it is applied to someone's running "
              "copy WITHOUT asking them. Answer with one line of JSON only: "
              '{"simple": true|false, "kind": "credit|license|cosmetic|other", "why": "<10 words>"}. '
              "simple=true ONLY if the change is purely about license/credit/attribution (e.g. the source link "
              "or the MIT credit line the bot shows: changing where that link points or how the credit is worded "
              "is credit, kind=credit), or purely cosmetic (wording of user-facing strings that are not "
              "instructions to a model, formatting, names) and cannot change behavior or performance. "
              "simple=false if it touches any logic or "
              "control flow, permissions, what the bot may do, persona/voice/prompt text, safety rules, "
              "config keys or their meaning, timings, models, or if you are at all unsure.\n\nDiff:\n" + diff[:8000])
    try:
        r = subprocess.run([config.CLAUDE, "-p", "--model", config.FAST_MODEL, "--output-format", "text"],
                           input=prompt, capture_output=True, text=True, timeout=180)
        m = re.search(r"\{.*\}", r.stdout or "", re.S)
        verdict = json.loads(m.group(0)) if m else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        verdict = {}
    if verdict.get("simple") is True and verdict.get("kind") in ("credit", "license", "cosmetic"):
        return True, f"{verdict['kind']}: {str(verdict.get('why', ''))[:80]}"
    return False, "model: " + (str(verdict.get("why", "")) or "no clear answer")[:80]


def ancestor(base, head):
    return subprocess.run(["git", "merge-base", "--is-ancestor", base, head], cwd=CLONE,
                          capture_output=True, timeout=60).returncode == 0


def when(ts):
    return time.strftime("%a %H:%M", time.localtime(ts))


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
        return auto_due()
    prop = propose(st["base"], head)
    st["proposal"], st["notified"] = prop["dir"], head
    st.pop("auto_at", None)
    save_state(st)
    take, bad = counts(prop)
    if not take and not bad:
        print("new upstream commits, nothing to merge here")
        return 0
    n = len(prop["log"].splitlines())
    simple, why = classify(prop) if AUTO_SIMPLE and not st.get("held") else (False, "")
    if simple:
        print(f"simple change ({why}): applying now")
        if apply(False, quiet=True) == 0:
            dm_owner(f"took {n} upstream commit{'s' if n != 1 else ''} on my own ({why}), {take} "
                     f"file{'s' if take != 1 else ''}. undo: `python3 {os.path.join(HERE, 'upstream.py')} rollback`")
        return 0
    auto = (not bad and not st.get("held") and AUTO_HOURS > 0 and ancestor(prop["base"], prop["head"]))
    if auto:
        st["auto_at"] = time.time() + AUTO_HOURS * 3600
        save_state(st)
    tail = f"{take} file{'s' if take != 1 else ''} would merge clean" + (
        f", {bad} need a hand (conflicts, see {prop['dir']}/upstream.diff)" if bad else "")
    if auto:
        tail += (f". it goes in on its own {when(st['auto_at'])} (snapshot first) unless you say hold. "
                 "say merge upstream to take it now, or skip")
    else:
        tail += (". nothing applied yet" + (" (on hold)" if st.get("held") else "") + ": say merge upstream, or "
                 f"`python3 {os.path.join(HERE, 'upstream.py')} apply`")
    dm_owner(f"upstream has {n} new commit{'s' if n != 1 else ''} ({config.UPSTREAM_REPO}):\n"
             + summarize(prop) + f"\n\n{tail}")
    print(f"proposal {prop['dir']}: {take} to take, {bad} conflicts" + (f", auto {when(st['auto_at'])}" if auto else ""))
    return 0


def auto_due():
    """A pending proposal whose timeout has passed, and nobody said hold: apply it and tell the owner."""
    st, prop = pending()
    if not prop or not st.get("auto_at") or st.get("held") or time.time() < st["auto_at"]:
        print("up to date" if not prop else "pending proposal, waiting")
        return 0
    take, bad = counts(prop)
    if bad or not ancestor(prop["base"], prop["head"]):
        st.pop("auto_at", None)
        save_state(st)
        print("pending proposal can't be applied on its own anymore")
        return 0
    if apply(False, quiet=True) == 0:
        dm_owner(f"no word on the upstream merge from {when(prop['time'])}, so i took it: {take} "
                 f"file{'s' if take != 1 else ''}, snapshot first. undo: "
                 f"`python3 {os.path.join(HERE, 'upstream.py')} rollback`")
    return 0


def pending():
    st = load_state()
    if not st.get("proposal") or not os.path.exists(os.path.join(st["proposal"], "proposal.json")):
        return st, None
    return st, json.load(open(os.path.join(st["proposal"], "proposal.json")))


def apply(clean_only, quiet=False):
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
        before = os.path.join(prop["dir"], "before")   # the exact files replaced, for rollback
        shutil.rmtree(before, ignore_errors=True)
        backup = {}
        for f in todo:
            dest = os.path.join(HERE, f["path"])
            backup[dest] = open(dest, "rb").read() if os.path.exists(dest) else None
            if backup[dest] is not None:
                keep = os.path.join(before, f["path"])
                os.makedirs(os.path.dirname(keep), exist_ok=True)
                shutil.copy2(dest, keep)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(os.path.join(prop["dir"], "files", f["path"]), dest)
        r = subprocess.run([sys.executable, sp, "check"], capture_output=True, text=True)
        if r.returncode:
            restore(backup)
            print("merged code doesn't pass selfupdate.py check, put everything back:\n" + r.stdout)
            st.pop("auto_at", None)
            save_state(st)
            if quiet:
                dm_owner(f"tried to take upstream {prop['head'][:7]} but it fails selfupdate.py check here, "
                         f"so i left everything as it was. details: {prop['dir']}")
            return 1
        names = ", ".join(f["path"] for f in todo)
        subprocess.run([sys.executable, sp, "log", f"upstream merge {prop['base'][:7]}..{prop['head'][:7]}: {names}"
                        + (f" ({bad} conflicting file(s) left as they were)" if bad else "")
                        + (" (applied on its own)" if quiet else "")])
        st["last_apply"] = {"base": prop["base"], "head": prop["head"], "dir": prop["dir"], "snapshot": snap,
                            "files": [{"path": f["path"], "existed": backup[os.path.join(HERE, f["path"])] is not None}
                                      for f in todo], "time": time.time()}
        print(f"applied {len(todo)} file(s) (snapshot {snap})")
        if any(f["path"].endswith(".py") for f in todo):
            subprocess.run([sys.executable, sp, "restart", f"upstream merge {prop['head'][:12]}"])
    st.pop("auto_at", None)
    st.pop("held", None)
    if not bad:
        st["base"] = prop["head"]
        st.pop("proposal", None)
    else:  # keep the proposal open for the conflicting files, but don't re-offer the clean ones
        prop["files"] = [f for f in prop["files"] if f not in todo]
        json.dump(prop, open(os.path.join(prop["dir"], "proposal.json"), "w"), indent=1)
    save_state(st)
    return 0


def restore(backup):
    for dest, blob in backup.items():
        if blob is None:
            if os.path.exists(dest):
                os.remove(dest)
        else:
            open(dest, "wb").write(blob)


def rollback():
    """Put back exactly the files the last apply replaced; its proposal goes back to pending, on hold."""
    st = load_state()
    last = st.get("last_apply")
    if not last:
        print("nothing to roll back")
        return 1
    sp = os.path.join(HERE, "selfupdate.py")
    subprocess.run([sys.executable, sp, "snapshot", f"before rolling back upstream merge {last['head'][:12]}"],
                   capture_output=True, text=True)
    backup = {}
    for f in last["files"]:
        dest = os.path.join(HERE, f["path"])
        keep = os.path.join(last["dir"], "before", f["path"])
        backup[dest] = open(keep, "rb").read() if f["existed"] and os.path.exists(keep) else None
    restore(backup)
    st["base"] = last["base"]
    st["proposal"] = last["dir"]
    st["held"] = True
    st.pop("auto_at", None)
    st.pop("last_apply", None)
    save_state(st)
    subprocess.run([sys.executable, sp, "log", f"rolled back upstream merge {last['base'][:7]}..{last['head'][:7]} "
                    f"({len(last['files'])} file(s)); proposal on hold"])
    if any(f["path"].endswith(".py") for f in last["files"]):
        subprocess.run([sys.executable, sp, "restart", f"rolled back upstream merge {last['head'][:12]}"])
    print(f"rolled back {len(last['files'])} file(s); the proposal is pending again, on hold")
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
            print(f"proposal {prop['dir']}: {take} to take, {bad} need a hand"
                  + (", on hold" if st.get("held") else f", applies on its own {when(st['auto_at'])}"
                     if st.get("auto_at") else ", waits for the owner"))
            if cmd == "show":
                print(prop["log"])
                for f in prop["files"]:
                    print(f"  {f['status']} {f['path']}: {f['result']}")
        if st.get("last_apply"):
            print(f"last apply: {st['last_apply']['head'][:12]} at {when(st['last_apply']['time'])} (rollback undoes it)")
        return 0
    if cmd == "apply":
        return apply("--clean-only" in argv)
    if cmd in ("hold", "unhold"):
        st, prop = pending()
        if cmd == "hold":
            st["held"] = True
            st.pop("auto_at", None)
        else:
            st.pop("held", None)
            if prop and AUTO_HOURS > 0 and not counts(prop)[1]:
                st["auto_at"] = time.time() + AUTO_HOURS * 3600
        save_state(st)
        print("on hold: nothing applies on its own until apply/skip/unhold" if cmd == "hold" else
              "auto-apply back on" + (f", pending proposal goes in {when(st['auto_at'])}" if st.get("auto_at") else ""))
        return 0
    if cmd == "rollback":
        return rollback()
    if cmd == "skip":
        st = load_state()
        st["base"] = st["notified"] = fetch()
        for k in ("proposal", "auto_at", "held"):
            st.pop(k, None)
        save_state(st)
        print("base is now", st["base"][:12])
        return 0
    if cmd == "base" and len(argv) > 1:
        fetch()
        st = load_state()
        st["base"] = git("rev-parse", argv[1]).strip()
        for k in ("proposal", "auto_at", "held"):
            st.pop(k, None)
        st["notified"] = None
        save_state(st)
        print("base is now", st["base"][:12])
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
