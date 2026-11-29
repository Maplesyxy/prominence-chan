"""Batched self-improvement upstream: at most about once a day, and only while the owner is away and
nothing is running, take the improvements this install made to itself since the last batch
(selfupdate.py changelog entries + the code diff), have an agent port the generally useful ones to a
fresh clone of upstream, and open an issue + pull request for them. Meant for launchd / cron / a
systemd timer every hour or so: the checks before any model wakes cost nothing. Run with python3:

  contribute.py preflight          just the zero-LLM checks; exit 10 = not now (says why), 0 = would run
  contribute.py run [--force] [--dry-run]
                                   preflight, then the batch. --force skips the idle/daily checks (not the
                                   leak check); --dry-run stops before anything leaves this machine (the
                                   commit stays in the clone, see status)
  contribute.py init [--since YYYY-MM-DD]
                                   start tracking from now (or from the oldest selfupdate snapshot after that
                                   date, so the first batch covers what changed since then)
  contribute.py send               push the batch waiting from --dry-run or review mode, open its issue + PR
  contribute.py discard            drop the waiting batch (its changes won't be offered again)
  contribute.py status             last batch, baseline, pending changelog entries

What leaves the machine: only the clone's diff, after leakcheck.py passes on it and on the issue/PR text.
A hit doesn't sink the batch: an agent pass rewrites flagged lines that aren't essential and drops the
changes that need them, files still flagged after that are reverted, and the rest ships (the commit
message is built from the already-checked PR text and trailers). Commits carry Co-authored-by trailers for
prominence-chan and for the GitHub account this install runs as ("contrib_coauthors" adds more).
With push access to upstream the branch goes there; otherwise to a fork on that account (made if needed).

Settings (config.json): contrib_every_hours (20), contrib_owner_quiet_hours (4), contrib_quiet_minutes
(90: no agent activity for this long), contrib_busy_patterns (extra process regexes that mean "busy"),
contrib_busy_check (a shell command: exit 0 = idle), contrib_model (default claude_model),
contrib_coauthors (["Name <email>", ...]), contrib_review (false: true = commit, DM the owner and wait for
`send`), gh_config_dir (which gh login to use), leak_patterns_file.
"""
import fcntl, glob, json, os, re, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402
import leakcheck  # noqa: E402
import upstream  # noqa: E402

QUIET = 10
WORK = config.data("contrib")
BASE = os.path.join(WORK, "base")           # the code as of the last batch
CLONE = os.path.join(WORK, "repo")
STATE_FILE = config.data("contrib_state.json")
CHANGELOG = config.data("CHANGELOG.md")
EVERY_H = float(config.get("contrib_every_hours", 20))
OWNER_QUIET_H = float(config.get("contrib_owner_quiet_hours", 4))
QUIET_MIN = float(config.get("contrib_quiet_minutes", 90))
BUSY = [r"(^|/)claude\s(.*\s)?-p\b", r"(^|/)codex\s(.*\s)?exec\b"]  # an agent at work + config.get_list("contrib_busy_patterns")
PROMINENCE = "prominence-chan <351247386+prominence-chan@users.noreply.github.com>"
REVIEW = config.get_bool("contrib_review", False)  # true: DM the owner and wait for `send` instead of sending
ME = os.getpid()


def env():
    e = dict(os.environ)
    if config.get("gh_config_dir"):
        e["GH_CONFIG_DIR"] = os.path.expanduser(config.get("gh_config_dir"))
    return e


def run(cmd, cwd=None, check=True, **kw):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env(), timeout=kw.pop("timeout", 300), **kw)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:3])}: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout.strip()


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except (OSError, ValueError):
        return {}


def save_state(st):
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(st, f, indent=1)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def entries_since(t):
    """Changelog lines ("- YYYY-MM-DD HH:MM (source): what") newer than t."""
    out = []
    try:
        for line in open(CHANGELOG):
            m = re.match(r"- (\d{4}-\d\d-\d\d \d\d:\d\d) ", line)
            if m and time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M")) > t:
                out.append(line.rstrip())
    except OSError:
        pass
    return out


def core_files():
    """Upstream's .py files that this install also has (the only code a batch can touch)."""
    upstream.fetch()
    names = upstream.git("ls-tree", "-r", "--name-only", "FETCH_HEAD").split()
    return [n for n in names if n.endswith(".py") and not upstream.skipped(n) and os.path.exists(os.path.join(HERE, n))]


def set_baseline(src_dir=None):
    shutil.rmtree(BASE, ignore_errors=True)
    for n in core_files():
        src = os.path.join(src_dir or HERE, n if not src_dir else os.path.basename(n))
        if not os.path.exists(src):
            src = os.path.join(HERE, n)
        os.makedirs(os.path.dirname(os.path.join(BASE, n)), exist_ok=True)
        shutil.copy2(src, os.path.join(BASE, n))


def batch_diff():
    parts = []
    for n in core_files():
        old = os.path.join(BASE, n)
        r = subprocess.run(["git", "diff", "--no-index", "--no-color", "-U4", old if os.path.exists(old) else "/dev/null",
                            os.path.join(HERE, n)], capture_output=True, text=True)
        if r.stdout:
            parts.append(r.stdout.replace(BASE + "/", "").replace(HERE + "/", ""))
    return "\n".join(parts)


def busy_reason():
    ps = run(["ps", "-Ao", "pid=,command="], check=False)
    for line in ps.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit() and int(pid) in (ME, os.getppid()):
            continue
        for p in BUSY:
            if re.search(p, cmd):
                return f"busy: a process matches {p!r}"
    check = config.get("contrib_busy_check")
    if check:
        r = subprocess.run(["/bin/sh", "-c", check], capture_output=True, text=True, timeout=60)
        if r.returncode:
            return "busy: " + ((r.stdout or r.stderr).strip()[:150] or "contrib_busy_check says so")
    return None


def last_activity():
    """When an agent last did anything: the newest file in runs/, the DM log, the outbox."""
    newest = 0.0
    paths = glob.glob(config.data("runs") + "/*") + glob.glob(config.data("runs") + "/*/*")
    paths += [config.data(n) for n in ("dm_log.jsonl", "outbox.jsonl", "work_log.jsonl")]
    for p in paths:
        try:
            newest = max(newest, os.path.getmtime(p))
        except OSError:
            pass
    return newest


def preflight(force=False):
    """None when a batch should run now, else why not."""
    st = load_state()
    now = time.time()
    if "since" not in st:
        return "not set up yet (contribute.py init)"
    if st.get("pending"):
        return f"a batch is waiting: {st['pending']['branch']} (contribute.py send / discard)"
    if not force:
        if now - st.get("last_batch", 0) < EVERY_H * 3600:
            return f"last batch {(now - st.get('last_batch', 0)) / 3600:.1f}h ago"
        try:
            seen = float(open(config.data("owner_seen.txt")).read().strip())
        except (OSError, ValueError):
            seen = 0
        if now - seen < OWNER_QUIET_H * 3600:
            return f"the owner was around {(now - seen) / 60:.0f} min ago"
        act = last_activity()
        if now - act < QUIET_MIN * 60:
            return f"an agent was active {(now - act) / 60:.0f} min ago"
        why = busy_reason()
        if why:
            return why
    if not entries_since(st["since"]):
        return "no changelog entries since the last batch"
    return None


PROMPT = """You're porting improvements from a private, customized install of this Discord bot back to the \
public repo, which is your current directory (a clean clone of upstream on a new branch). The private \
install improved itself over the last day; below are its changelog entries and the code diff of the \
files it shares with upstream. The private install differs from upstream in many owner-specific ways, \
so the diff's context lines won't always match here: port by intent, not by patch.

Port ONLY changes that would help anyone running their own copy: bug fixes, robustness, better \
heuristics, prompt improvements that aren't about particular people, generic new features. Skip \
anything about the owner's own life, people, servers, accounts, projects, schools, games or private \
tools, and anything that only makes sense for this one install. When in doubt, skip.

Hard rules for every line you write (the result is published on GitHub):
- no names of real people or handles, no Discord/user/channel/server ids, emails, phone numbers, IPs, \
hostnames, tokens or keys, no paths under anyone's home directory, no project or school names;
- use config settings (config.py, documented in config.example.json and docs/SETUP.md) instead of \
hardcoding anything install-specific, and "the owner" instead of a name;
- match the surrounding code style; keep changes small and focused; don't touch README.md, LICENSE, \
PRIVACY.md or TERMS.md; don't add state files;
- don't write that anything was left out, generalized, or came from a private copy: describe each change \
on its own merits.
Check every .py file you touch with `python3 -m py_compile <file>` and `python3 -m pyflakes <file>`.

When done, write {result} as JSON: {{"title": "<short lowercase summary of the batch, under 70 chars>", \
"items": [{{"title": "<one change>", "why": "<one or two sentences>"}}, ...]}}. If nothing in this batch \
is worth porting, make no edits and write {{"title": "", "items": []}}.

Changelog entries since the last batch:
{entries}

Diff of the shared files since the last batch (may be cut short; the full diff is {diff_path}):
{diff}"""


def gh_login():
    return run(["gh", "api", "user", "--jq", ".login"])


def coauthors(login):
    out = [PROMINENCE]
    if login and login != "prominence-chan":
        uid = run(["gh", "api", f"users/{login}", "--jq", ".id"], check=False)
        out.append(f"{login} <{uid + '+' if uid else ''}{login}@users.noreply.github.com>")
    out += config.get_list("contrib_coauthors")
    return list(dict.fromkeys(out))


def body_text(res, entries_n):
    lines = [f"- **{i['title']}**: {i['why']}" for i in res["items"]]
    return ("Improvements the bot made to itself while running, batched and ported to the public code.\n\n"
            + "\n".join(lines) + f"\n\nFrom a batch of {entries_n} self-update(s). Each change ran on a live install "
            "first; the port itself is checked with py_compile and pyflakes.")


def batch(dry_run=False):
    st = load_state()
    entries = entries_since(st["since"])
    diff = batch_diff()
    os.makedirs(WORK, exist_ok=True)
    diff_path, result = os.path.join(WORK, "batch.diff"), os.path.join(WORK, "result.json")
    open(diff_path, "w").write(diff)
    if os.path.exists(result):
        os.remove(result)
    # a fresh branch off upstream
    if not os.path.isdir(os.path.join(CLONE, ".git")):
        run(["git", "clone", "--quiet", upstream.REMOTE, CLONE], timeout=600)
    run(["git", "fetch", "--quiet", "origin", upstream.BRANCH], cwd=CLONE)
    branch = "self-improve/" + time.strftime("%Y-%m-%d-%H%M")
    run(["git", "checkout", "--quiet", "-B", branch, "FETCH_HEAD"], cwd=CLONE)
    run(["git", "clean", "-fdq"], cwd=CLONE)
    prompt = PROMPT.format(result=result, entries="\n".join(entries), diff=diff[:70000] or "(no code diff)",
                           diff_path=diff_path)
    r = agent(prompt)
    try:
        res = json.load(open(result))
    except (OSError, ValueError):
        raise RuntimeError("the porting agent didn't write its result: " + (r.stdout or r.stderr)[-300:])
    if not res.get("items") or not run(["git", "status", "--porcelain"], cwd=CLONE):
        return None, "nothing in this batch was worth porting"
    res, dropped = scrub(res, result)
    changed = run(["git", "status", "--porcelain"], cwd=CLONE)
    if not res.get("items") or not changed:
        return None, "nothing in this batch was worth porting" + (" once the leaky parts were dropped" if dropped else "")
    for f in re.findall(r"^\s*\S+\s+(\S+\.py)$", changed, re.M):
        subprocess.run([sys.executable, "-m", "py_compile", os.path.join(CLONE, f)], check=True)
    title = res["title"].strip()[:80] or "self-improvement batch"
    body = body_text(res, len(entries))
    hits = leakcheck.check_diff(CLONE) + leakcheck.check_text(title + "\n" + body, "issue/PR text", CLONE)
    if hits:  # scrub() leaves nothing that trips the check, so this is only a last guard
        raise LeakError("\n".join(f"{w}: {what}: {s[:100]}" for w, what, s in hits[:15]))
    login = gh_login()
    trailers = "\n".join("Co-authored-by: " + c for c in coauthors(login))
    msg = f"{title}\n\n" + "\n".join(f"- {i['title']}" for i in res["items"]) + "\n\n" + trailers
    name = config.get("git_name") or login
    uid = run(["gh", "api", "user", "--jq", ".id"], check=False)
    email = config.get("git_email") or f"{uid + '+' if uid else ''}{login}@users.noreply.github.com"
    run(["git", "add", "-A"], cwd=CLONE)
    run(["git", "-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "--quiet", "-m", msg], cwd=CLONE)
    hits = leakcheck.check_diff(CLONE, "FETCH_HEAD..HEAD")
    if hits:
        raise LeakError("\n".join(f"{w}: {what}: {s[:100]}" for w, what, s in hits[:15]))
    st = load_state()
    st["pending"] = {"branch": branch, "title": title, "body": body, "items": len(res["items"]), "started": time.time()}
    save_state(st)
    if dry_run:
        return None, f"dry run: committed on {branch} in {CLONE}, nothing pushed (contribute.py send pushes it)"
    if REVIEW:
        upstream.dm_owner(f"today's self-improvement batch is ready for a look before it goes public: {title} "
                          f"({len(res['items'])} change{'s' if len(res['items']) != 1 else ''}), commit on {branch} in "
                          f"{CLONE}. say send it, or `python3 {os.path.join(HERE, 'contribute.py')} send` "
                          "(discard drops it)", source="contribute")
        return None, f"waiting for review on {branch}"
    return send(), f"{len(res['items'])} change(s)"


def send():
    """Push the pending batch commit (leak-checked again) and open its issue and PR."""
    st = load_state()
    p = st.get("pending")
    if not p:
        raise RuntimeError("no pending batch")
    run(["git", "checkout", "--quiet", p["branch"]], cwd=CLONE)
    base = run(["git", "merge-base", "origin/" + upstream.BRANCH, "HEAD"], cwd=CLONE)
    hits = (leakcheck.check_diff(CLONE, f"{base}..HEAD")
            + leakcheck.check_text(p["title"] + "\n" + p["body"], "issue/PR text", CLONE))
    if hits:
        raise LeakError("\n".join(f"{w}: {what}: {s[:100]}" for w, what, s in hits[:15]))
    login, repo, branch = gh_login(), config.UPSTREAM_REPO, p["branch"]
    can_push = run(["gh", "api", f"repos/{repo}", "--jq", ".permissions.push"], check=False) == "true"
    target, head = repo, branch
    if not can_push:
        run(["gh", "repo", "fork", repo, "--clone=false"], check=False)
        target, head = f"{login}/{repo.split('/')[1]}", f"{login}:{branch}"
    issue = run(["gh", "issue", "create", "-R", repo, "--title", f"self-improvement batch: {p['title']}",
                 "--body", p["body"]])
    num = issue.rstrip("/").rsplit("/", 1)[-1]
    run(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", "push", "--quiet",
         f"https://github.com/{target}.git", f"HEAD:refs/heads/{branch}"], cwd=CLONE, timeout=600)
    pr = run(["gh", "pr", "create", "-R", repo, "--base", upstream.BRANCH, "--head", head, "--title", p["title"],
              "--body", p["body"] + f"\n\nCloses #{num}"])
    finish(st, f"sent: {pr}")
    return issue, pr


def finish(st, result):
    """The batch is done with (sent, discarded or empty): the next one starts from the code as it is now."""
    set_baseline()
    st.pop("pending", None)
    st["since"], st["last_result"] = time.time(), result
    save_state(st)


class LeakError(Exception):
    pass


def agent(prompt):
    """One agent run in the clone, allowed to edit files there and to revert or remove them."""
    tools = ["Read", "Edit", "Write", "Glob", "Grep", "Bash(python3 -m py_compile:*)", "Bash(python3 -m pyflakes:*)",
             "Bash(git diff:*)", "Bash(git status:*)", "Bash(git checkout:*)", "Bash(git rm:*)"]
    return subprocess.run([config.CLAUDE, "-p", "--model", config.get("contrib_model") or config.CLAUDE_MODEL,
                           "--permission-mode", "acceptEdits", "--allowedTools", *tools, "--add-dir", WORK,
                           "--output-format", "text"], input=prompt, cwd=CLONE, capture_output=True, text=True,
                          timeout=45 * 60, env=env())


SCRUB_PROMPT = """The changes in this repo (a public repo; see `git status` / `git diff HEAD`) are about to be \
published, but a leak check flagged these lines:

{hits}

For each flagged line decide whether it is an integral part of its change. If it isn't (an example value, a \
comment, a stray name, a hardcoded path or id), rewrite or remove just that line so it's generic, using a config \
setting or "the owner" where needed. If the change can't work or make sense without it, drop that whole change: \
`git checkout HEAD -- <file>` for edited files, delete new files, or undo just those hunks by hand. Don't touch \
anything else. Check every .py file you edit with `python3 -m py_compile <file>` and `python3 -m pyflakes <file>`.

Then rewrite {result} so it only lists the changes still here, with no flagged text in any title or why \
(same JSON shape: {{"title": ..., "items": [{{"title": ..., "why": ...}}]}}). Current content:
{res}"""


def scrub(res, result):
    """Leak hits don't sink the batch: an agent pass generalizes lines that aren't essential and drops the changes
    that depend on them; anything still flagged after that is reverted file by file. -> (res, dropped anything)"""
    hits = leakcheck.check_diff(CLONE) + leakcheck.check_text(
        (res.get("title") or "") + "\n" + body_text(res, 0), "issue/PR text", CLONE)
    if not hits:
        return res, False
    agent(SCRUB_PROMPT.format(hits="\n".join(f"{w}: {what}: {s[:160]}" for w, what, s in hits[:40]),
                              result=result, res=json.dumps(res, indent=1)))
    try:
        res = json.load(open(result))
    except (OSError, ValueError):
        pass
    for f, *_ in leakcheck.check_diff(CLONE):  # still flagged: revert those files outright
        if f in ("?", "/dev/null"):
            continue
        if subprocess.run(["git", "cat-file", "-e", f"HEAD:{f}"], cwd=CLONE, capture_output=True).returncode == 0:
            run(["git", "checkout", "HEAD", "--", f], cwd=CLONE, check=False)
        else:
            run(["git", "rm", "-rfq", "--cached", "--ignore-unmatch", f], cwd=CLONE, check=False)
            try:
                os.remove(os.path.join(CLONE, f))
            except OSError:
                pass
    res["items"] = [i for i in res.get("items", [])
                    if not leakcheck.check_text(i.get("title", "") + "\n" + i.get("why", ""), "item", CLONE)]
    if leakcheck.check_text(res.get("title") or "", "title", CLONE):
        res["title"] = "self-improvement batch"
    return res, True


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "preflight":
        why = preflight("--force" in argv)
        print(why or "would run now")
        return QUIET if why else 0
    if cmd == "init":
        st = load_state()
        since, src = time.time(), None
        if "--since" in argv:
            since = time.mktime(time.strptime(argv[argv.index("--since") + 1], "%Y-%m-%d"))
            snaps = sorted(d for d in glob.glob(config.data("versions") + "/*") if os.path.isdir(d)
                           and os.path.getmtime(d) >= since)
            src = snaps[0] if snaps else None
            if src:  # a snapshot is the code just before that change
                since = min(since, os.path.getmtime(src) - 60)
        set_baseline(src)
        st["since"] = since
        save_state(st)
        print("tracking from", time.strftime("%Y-%m-%d %H:%M", time.localtime(since)),
              f"(baseline from {src})" if src else "(baseline: the code as it is now)")
        return 0
    if cmd == "status":
        st = load_state()
        if "since" not in st:
            print("not set up yet (contribute.py init)")
            return 0
        print("since:", time.strftime("%Y-%m-%d %H:%M", time.localtime(st["since"])))
        print("last batch:", time.strftime("%Y-%m-%d %H:%M", time.localtime(st["last_batch"])) if st.get("last_batch") else "never",
              st.get("last_result", ""))
        print(f"pending changelog entries: {len(entries_since(st['since']))}")
        print("preflight:", preflight() or "would run now")
        return 0
    if cmd == "run":
        lock = open(config.data(".contrib.lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("not now: another batch is running")
            return QUIET
        why = preflight("--force" in argv)
        if why:
            print("not now:", why)
            return QUIET
        st = load_state()
        started = time.time()
        try:
            links, what = batch("--dry-run" in argv)
        except LeakError as e:
            st["last_batch"], st["last_result"] = started, "aborted: leak check"
            save_state(st)
            upstream.dm_owner("held back today's upstream batch: the leak check flagged the ported diff, nothing "
                              f"was pushed. look at {CLONE}:\n{e}"[:1900], source="contribute")
            print("leak check failed, nothing pushed:\n" + str(e))
            return 1
        except Exception as e:  # noqa: BLE001
            st["last_batch"], st["last_result"] = started, f"failed: {e}"[:300]
            save_state(st)
            print("batch failed:", e)
            return 1
        st = load_state()
        st["last_batch"], st["last_result"] = started, what
        save_state(st)
        if links:
            issue, pr = links
            upstream.dm_owner(f"sent today's self-improvements upstream ({what}): {pr}\nissue: {issue}",
                              source="contribute")
            print(pr)
        else:
            if what.startswith("nothing"):
                finish(st, what)
            print(what)
        return 0
    if cmd == "send":
        try:
            issue, pr = send()
        except LeakError as e:
            print("leak check failed, nothing pushed:\n" + str(e))
            return 1
        print(pr, "\nissue:", issue)
        return 0
    if cmd == "discard":
        st = load_state()
        if not st.get("pending"):
            print("no pending batch")
            return 1
        finish(st, "discarded " + st["pending"]["branch"])
        print("dropped; the next batch starts from now")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
