"""Scan text that's about to go public (a diff, an issue body) for secrets and personal data. Used by
contribute.py before every push; run it yourself before pushing anything by hand. Run with python3:

  leakcheck.py git [<range>]      the lines a git diff adds (default: origin/main..HEAD, plus uncommitted
                                  changes), from the current directory's repo; also checks the file names
  leakcheck.py text [<file>|-]    a text file, or stdin

Exit 0 = clean, 1 = something matched (each hit is printed with where it was found).

What counts as a leak: tokens and keys (Discord, GitHub, OpenAI/Anthropic, AWS, Slack, private keys),
email addresses (except noreply/example ones), Discord-style ids (17-20 digits) that the repo doesn't
already contain, IP addresses, home-directory paths with a real user name, state files (token.txt, *.json
other than config.example.json, *.jsonl, context.db, logs, runs/, versions/), every id and name in
config.json, this machine's user and host names, and every pattern in the leak patterns file
(config "leak_patterns_file", default leak_patterns.txt in the data dir: one case-insensitive regex per
line, # for comments). Put the owner's name, handles, friends' names, school, projects and anything else
that must never go public in that file.
"""
import ipaddress, json, os, re, socket, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

SECRET_PATTERNS = [
    (r"[MNO][A-Za-z\d_-]{23,27}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}", "discord token"),
    (r"\bgh[pousr]_[A-Za-z0-9]{30,}", "github token"),
    (r"\bgithub_pat_[A-Za-z0-9_]{30,}", "github token"),
    (r"\bsk-(ant-)?[A-Za-z0-9_-]{20,}", "api key"),
    (r"\bAKIA[0-9A-Z]{16}\b", "aws key"),
    (r"\bxox[abprs]-[A-Za-z0-9-]{10,}", "slack token"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key"),
    (r"(?i)\b(password|passwd|secret|api[_-]?key|token)\s*[:=]\s*['\"][^'\"\s]{8,}['\"]", "hardcoded secret"),
]
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
EMAIL_OK = re.compile(r"(?i)(noreply|no-reply)@|@(users\.noreply\.github\.com|example\.(com|org|net)|anthropic\.com)$")
SNOWFLAKE = re.compile(r"(?<![\w.])\d{17,20}(?![\w.])")
IPV4 = re.compile(r"(?<![\d.])(\d{1,3}\.){3}\d{1,3}(?![\d.])")
HOME = re.compile(r"(/Users/|/home/|C:\\\\Users\\\\)([A-Za-z0-9._-]+)")
HOME_OK = {"you", "me", "user", "username", "name", "runner", "shared", "<you>", "example"}
BAD_FILES = re.compile(r"(^|/)(token\.txt|context\.db.*|config\.json|\.env|[^/]*\.jsonl|[^/]*\.log|"
                       r"(runs|versions)/.*)$")


def private_terms():
    """Literal strings from this install that must never go public."""
    terms = set()
    try:
        raw = json.load(open(config.CONFIG_FILE))
    except (OSError, ValueError):
        raw = {}

    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if re.fullmatch(r"\d{15,21}", str(k)):
                    terms.add(str(k))
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, (str, int)) and re.fullmatch(r"\d{15,21}", str(v)):
            terms.add(str(v))
    walk(raw)
    for key in ("owner_id", "owner_name", "git_name", "git_email", "main_channel_id"):
        v = str(config.get(key, "") or "").strip()
        if len(v) >= 3 and not v.isupper():
            terms.add(v)
    for v in (os.environ.get("USER", ""), os.path.basename(os.path.expanduser("~")), socket.gethostname().split(".")[0]):
        if len(v) >= 3 and v.lower() not in ("root", "user", "ubuntu", "admin", "runner", "localhost"):
            terms.add(v)
    public = (config.NAME + " " + config.SOURCE_URL + " " + config.UPSTREAM_REPO).lower()
    return {t for t in terms if t and t.lower() not in public}  # the bot's own public name isn't a leak


def pattern_file():
    return os.path.expanduser(config.get("leak_patterns_file") or config.data("leak_patterns.txt"))


def custom_patterns():
    out = []
    try:
        for line in open(pattern_file()):
            line = line.strip()
            if line and not line.startswith("#"):
                try:
                    out.append(re.compile(line, re.I))
                except re.error:
                    out.append(re.compile(re.escape(line), re.I))
    except OSError:
        pass
    return out


def known_ids(repo):
    """Ids the repo's main branch already contains (public bots' ids and the like), so they don't count."""
    try:
        text = subprocess.run(["git", "-C", repo, "grep", "-hoE", r"[0-9]{17,20}", "origin/" + config.UPSTREAM_BRANCH],
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return set(re.findall(r"\d{17,20}", text))


def scan(lines, allowed_ids=frozenset()):
    """[(where, what, snippet)] for every hit in [(where, line)]."""
    terms = [(t, re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", re.I)) for t in private_terms()]
    custom = custom_patterns()
    secrets = [(re.compile(p), what) for p, what in SECRET_PATTERNS]
    hits = []
    for where, line in lines:
        found = []
        for rx, what in secrets:
            if rx.search(line):
                found.append(what)
        for m in EMAIL.finditer(line):
            if not EMAIL_OK.search(m.group(0)):
                found.append("email " + m.group(0))
        for m in SNOWFLAKE.finditer(line):
            if m.group(0) not in allowed_ids:
                found.append("id " + m.group(0))
        for m in IPV4.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(0))
            except ValueError:
                continue
            if not (ip.is_loopback or ip.is_unspecified or str(ip).startswith("0.") or ip.is_reserved):
                found.append("ip " + m.group(0))
        for m in HOME.finditer(line):
            if m.group(2).lower() not in HOME_OK:
                found.append("home path " + m.group(0))
        for t, rx in terms:
            if rx.search(line):
                found.append("private term")
        for rx in custom:
            if rx.search(line):
                found.append("pattern " + rx.pattern)
        for what in dict.fromkeys(found):
            hits.append((where, what, line.strip()[:160]))
    return hits


def diff_lines(repo=".", rng=None):
    """[(where, added line)] from git diff, plus a pseudo-line per touched file name."""
    rngs = [rng] if rng else [f"origin/{config.UPSTREAM_BRANCH}...HEAD", None]
    out = []
    for r in rngs:
        cmd = ["git", "-C", repo, "diff", "--no-color", "-U0"] + ([r] if r else ["HEAD"])
        text = subprocess.run(cmd, capture_output=True, text=True).stdout
        cur = "?"
        for line in text.splitlines():
            if line.startswith("+++ "):
                cur = line[6:] if line.startswith("+++ b/") else line[4:]
                out.append((cur, "@file " + cur))
            elif line.startswith("+") and not line.startswith("+++"):
                out.append((cur, line[1:]))
    if not rng:  # new files nobody has added yet
        for f in subprocess.run(["git", "-C", repo, "ls-files", "--others", "--exclude-standard"],
                                capture_output=True, text=True).stdout.split():
            out.append((f, "@file " + f))
            try:
                out += [(f, l) for l in open(os.path.join(repo, f), errors="replace")]
            except OSError:
                pass
    return out


def file_hits(lines):
    hits = []
    for where, line in lines:
        if line.startswith("@file "):
            name = line[6:]
            if BAD_FILES.search(name) or (name.endswith(".json") and not name.endswith("config.example.json")):
                hits.append((name, "state/secret file", name))
    return hits


def check_diff(repo=".", rng=None):
    lines = diff_lines(repo, rng)
    return file_hits(lines) + scan([l for l in lines if not l[1].startswith("@file ")], known_ids(repo))


def check_text(text, where="text", repo=None):
    return scan([(where, l) for l in text.splitlines()], known_ids(repo) if repo else frozenset())


def report(hits):
    for where, what, snippet in hits:
        print(f"LEAK {where}: {what}: {snippet}")
    print(f"{len(hits)} hit(s)" if hits else "clean")
    return 1 if hits else 0


def main(argv):
    if not argv or argv[0] not in ("git", "text"):
        print(__doc__)
        return 2
    if argv[0] == "git":
        return report(check_diff(".", argv[1] if len(argv) > 1 else None))
    src = argv[1] if len(argv) > 1 else "-"
    text = sys.stdin.read() if src == "-" else open(src).read()
    return report(check_text(text, src, "."))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
