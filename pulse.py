"""Cheap, mostly zero-LLM bookkeeping around scheduled workflows: which model tier a run gets, turn/time budgets
with a finishing reserve, the per-workflow usage ledger, the follow-up agenda, decline-aware topic suppression, the
overnight delivery queue and the weekly principles note. Pure functions plus small JSON files under runs/pulse/ in
the data dir, so bot.py, workflows.py and preflight.py can all share it and tests can point it at a temp dir
(PULSE_DIR). Run with python3, from anywhere:

  pulse.py usage [--days N]          cost / runs / sent% per workflow (same as workflows.py usage)
  pulse.py suppress                  topics muted after the owner declined them
  pulse.py principles                the current proactive-messaging principles note
"""
import fcntl, hashlib, json, os, re, subprocess, sys, tempfile, time
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

DIR = os.environ.get("PULSE_DIR") or os.path.join(config.DATA_DIR, "runs", "pulse")
USAGE = os.path.join(DIR, "usage.jsonl")
STATE = os.path.join(DIR, "preflight_state.json")
SUPPRESS = os.path.join(DIR, "suppress.json")
PENDING = os.path.join(DIR, "outbox_pending.json")
REACTIONS = os.path.join(DIR, "owner_reactions.jsonl")
PRINCIPLES = os.path.join(DIR, "principles.md")
MEMORY_STATE = os.path.join(DIR, "memory_state.json")


def _ensure():
    os.makedirs(DIR, exist_ok=True)


@contextmanager
def locked(path, default):
    """Read-modify-write a JSON file under a lock."""
    _ensure()
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.load(open(path))
        except (OSError, ValueError):
            data = default
        yield data
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)


def read_json(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


# --- tiers and budgets ---------------------------------------------------------------------------------
# low / mid / high, by default haiku / sonnet / the main Claude model (config "workflow_tiers" overrides any field).
# `turns` is a hard cap on model responses; the last `reserve` of them (and the last min(3 min, 1/3) of the time
# budget) are kept for finishing: a wrap-up steer goes in when the reserve starts, so a run that runs long ends
# with an honest text or SKIP + NOTE instead of being killed with nothing.
TIERS = {
    "low": {"model": config.FAST_MODEL, "effort": "low", "turns": 25, "reserve": 4},
    "mid": {"model": "sonnet", "effort": "medium", "turns": 80, "reserve": 8},
    "high": {"model": config.CLAUDE_MODEL, "effort": "medium", "turns": 600, "reserve": 30},
}
for _t, _over in config.WORKFLOW_TIERS.items():
    if _t in TIERS and isinstance(_over, dict):
        TIERS[_t].update({k: v for k, v in _over.items() if k in TIERS[_t]})
ORDER = ["low", "mid", "high"]
# workflows that are deep work rather than routine checks (the self-improvement and disk cleanup runs) run high
# unless they set their own --tier; these are id prefixes
HIGH_PREFIXES = tuple(config.WORKFLOW_HIGH_IDS)
DEFAULT_TIER = config.WORKFLOW_DEFAULT_TIER
if DEFAULT_TIER not in TIERS:
    DEFAULT_TIER = "mid"


def base_tier(w):
    """The tier a workflow normally runs at: its own `tier` if set, high for the self-initiated deep work, else the
    default (mid)."""
    t = (w.get("tier") or "").lower()
    if t in TIERS:
        return t
    if w.get("id", "").startswith(HIGH_PREFIXES):
        return "high"
    return DEFAULT_TIER


def max_tier(*tiers):
    return max((t for t in tiers if t in TIERS), key=ORDER.index, default="mid")


def budget(timeout, tier, now=0.0):
    """Deadlines for one run: soft (wrap-up steer) and hard (kill), in seconds and in model turns."""
    t = TIERS.get(tier, TIERS["mid"])
    reserve = min(180.0, timeout / 3.0)
    return {"soft_at": now + timeout - reserve, "hard_at": now + timeout, "reserve_s": reserve,
            "soft_turns": t["turns"] - t["reserve"], "hard_turns": t["turns"]}


WRAP_UP = ("Budget notice from the bot (not from the owner): this scheduled run is almost out of its {why} budget. "
           "Stop starting new work now. In the next turn or two, finish: either the text for the owner (only if it's worth "
           "sending) or SKIP, then the NOTE line saying what you got done and what's left for the next run.")


# --- usage ledger -----------------------------------------------------------------------------
def usage_from_result(ev):
    """The bits of a claude stream-json `result` event worth keeping."""
    if not isinstance(ev, dict):
        return {}
    u = ev.get("usage") or {}
    out = {"cost": round(float(ev.get("total_cost_usd") or 0), 5), "turns": ev.get("num_turns"),
           "in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
           "cache_read": u.get("cache_read_input_tokens", 0), "cache_create": u.get("cache_creation_input_tokens", 0)}
    if ev.get("duration_ms"):
        out["secs"] = round(ev["duration_ms"] / 1000)
    return out


def add_usage(a, b):
    """Sum two usage dicts (a run woken several times emits several result events)."""
    out = dict(a or {})
    for k, v in (b or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = round((out.get(k) or 0) + v, 5)
        elif k not in out:
            out[k] = v
    return out


def log_usage(wid, kind, sent=False, usage=None, tier=None, model=None, now=None, note=""):
    """kind: run | preflight-skip | triage-skip | triage | suppressed | queued | budget | cc | memory | review."""
    _ensure()
    rec = {"time": now or time.time(), "wid": wid, "kind": kind, "sent": bool(sent), "tier": tier, "model": model}
    rec.update(usage or {})
    if note:
        rec["note"] = note[:200]
    with open(USAGE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def read_usage(days=7, now=None):
    cutoff = (now or time.time()) - days * 86400
    out = []
    try:
        for line in open(USAGE):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("time", 0) >= cutoff:
                out.append(r)
    except OSError:
        pass
    return out


def summarize_usage(recs):
    """Per workflow: model runs, zero/cheap skips, texts, cost, tokens (input incl. cache)."""
    rows = {}
    for r in recs:
        row = rows.setdefault(r.get("wid") or "?", {"runs": 0, "skips": 0, "sent": 0, "cost": 0.0, "tokens": 0,
                                                      "turns": 0})
        if r.get("kind") in ("run", "budget", "cc", "memory", "review"):
            row["runs"] += 1
        elif r.get("kind") in ("preflight-skip", "triage-skip", "suppressed"):
            row["skips"] += 1
        row["sent"] += 1 if r.get("sent") else 0
        row["cost"] += float(r.get("cost") or 0)
        row["tokens"] += sum(int(r.get(k) or 0) for k in ("in", "out", "cache_read", "cache_create"))
        row["turns"] += int(r.get("turns") or 0)
    return rows


def usage_report(days=7):
    rows = summarize_usage(read_usage(days))
    if not rows:
        return f"no usage recorded in the last {days:g} days"
    lines = [f"last {days:g} days            model-runs  skips  texted   cost$   Mtok  turns"]
    tot = {"runs": 0, "skips": 0, "sent": 0, "cost": 0.0, "tokens": 0, "turns": 0}
    for wid, r in sorted(rows.items(), key=lambda kv: -kv[1]["cost"]):
        lines.append(f"{wid[:26]:<26} {r['runs']:>6} {r['skips']:>6} {r['sent']:>7} {r['cost']:>7.2f} "
                     f"{r['tokens'] / 1e6:>6.2f} {r['turns']:>6}")
        for k in tot:
            tot[k] += r[k]
    lines.append(f"{'total':<26} {tot['runs']:>6} {tot['skips']:>6} {tot['sent']:>7} {tot['cost']:>7.2f} "
                 f"{tot['tokens'] / 1e6:>6.2f} {tot['turns']:>6}")
    return "\n".join(lines)


# --- skip guard --------------------------------------------------------------------------
SKIP_PREFIXES = ("(preflight skip)", "(triage skip)", "(suppressed)")


def consecutive_skips(w):
    n = 0
    for h in reversed(w.get("history", [])):
        if (h.get("note") or "").startswith(SKIP_PREFIXES):
            n += 1
        else:
            break
    return n


def last_real_run(w):
    """When the model last actually ran for this workflow (not a preflight/triage skip)."""
    for h in reversed(w.get("history", [])):
        if not (h.get("note") or "").startswith(SKIP_PREFIXES):
            return h.get("time") or 0
    return 0


def must_force(w, now=None):
    """A preflight skip is overridden when the workflow asked for a real run at least every `force_hours`, or after
    `max_skips` skips in a row, so a buggy preflight that always says 'nothing' can't hide things forever."""
    now = now or time.time()
    if w.get("max_skips") and consecutive_skips(w) >= int(w["max_skips"]):
        return "max-skips"
    fh = w.get("force_hours")
    if fh and now - last_real_run(w) >= float(fh) * 3600:
        return "force-hours"
    return ""


# --- change fingerprints -----------------------------------------------------------------------
_VOLATILE = re.compile(r"\b(\d+(\.\d+)?\s*(s|sec|secs|seconds|m|min|mins|minutes|h|hrs|hours) ago|"
                       r"generated ?at[^\n]*|checked ?through[^\n]*|\d{1,2}:\d{2}:\d{2})\b", re.I)


def fingerprint(text):
    norm = _VOLATILE.sub("", text or "")
    norm = "\n".join(" ".join(l.split()) for l in norm.splitlines() if l.strip())
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


def fp_check(key, h, wid=None, now=None):
    """True if `h` matches the fingerprint from the last real run for `key`. Records `h` as pending (committed by
    commit_fingerprints only after the model run that saw it finished, so a failed run doesn't hide the change)."""
    now = now or time.time()
    with locked(STATE, {}) as st:
        e = st.setdefault(key, {})
        same = e.get("hash") == h
        e.update(pending=h, checked=now)
        if wid:
            e["wid"] = wid
    return same


def commit_fingerprints(wid):
    with locked(STATE, {}) as st:
        for e in st.values():
            if e.get("wid") == wid and e.get("pending"):
                e["hash"] = e.pop("pending")
                e["committed"] = time.time()


DUE_RE = re.compile(r"^\s*(DUE|CHECK|EXAM):\s*(\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2})?)\s*(.*)$", re.I | re.M)


def _ts(s):
    s = s.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            pass
    return None


def memo_items(text):
    """`DUE: 2026-12-02 20:30 rent transfer` / `CHECK: ...` / `EXAM: ...` lines a run keeps in its memo, as
    (kind, ts, what). A date without a time means the whole day (DUE/EXAM: its end, CHECK: its start)."""
    out = []
    for kind, when, what in DUE_RE.findall(text or ""):
        t = _ts(when)
        if t is None:
            continue
        if len(when.strip()) == 10 and kind.upper() != "CHECK":
            t += 86399
        out.append((kind.upper(), t, what.strip()))
    return out


def memo_wake(text, now, last_real, due_window=8 * 3600):
    """Reasons the memo says a real run is needed now: a DUE inside the window or a CHECK time passed since the last
    real run."""
    why = []
    for kind, t, what in memo_items(text):
        if kind in ("DUE", "EXAM") and now <= t <= now + due_window:
            why.append(f"{kind.lower()} {time.strftime('%m-%d %H:%M', time.localtime(t))} {what}".strip())
        elif kind == "CHECK" and last_real < t <= now:
            why.append(f"check {time.strftime('%m-%d %H:%M', time.localtime(t))} {what}".strip())
    return why


# --- dated items coming up (preflight.py soon) -----------------------------------------------------
EXAM_WORDS = re.compile(r"\b(exam|midterm|final|quiz|assessment|test|demo|interview|presentation|appointment|"
                        r"deadline|due|flight)\b", re.I)
_MD = re.compile(r"(?<![\d-])(?:(\d{4})-)?(\d{1,2})-(\d{1,2})(?![\d-])")


def dates_in(line, now):
    """Calendar days (as local midnight timestamps) mentioned as MM-DD or YYYY-MM-DD in a line. A bare MM-DD is taken
    in the year that puts it nearest to now."""
    out = []
    cur = time.localtime(now)
    for y, mo, d in _MD.findall(line):
        mo, d = int(mo), int(d)
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            continue
        years = [int(y)] if y else [cur.tm_year - 1, cur.tm_year, cur.tm_year + 1]
        best = None
        for yy in years:
            try:
                t = time.mktime((yy, mo, d, 0, 0, 0, 0, 0, -1))
            except (OverflowError, ValueError):
                continue
            if time.localtime(t).tm_mday != d:
                continue
            if best is None or abs(t - now) < abs(best - now):
                best = t
        if best is not None:
            out.append(best)
    return out


def exam_hits(lines, now, window=36 * 3600, words=None):
    """Lines that name an exam-like thing (or one of `words`, a regex) on a calendar day overlapping
    [now, now + window]."""
    start_day = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    pat = re.compile(words, re.I) if words else EXAM_WORDS
    hits = []
    for line in lines:
        if not pat.search(line):
            continue
        for day in dates_in(line, now):
            if start_day <= day <= now + window:
                hits.append(line.strip())
                break
    return hits


# --- follow-up agenda ---------------------------------------------------------------------------
MAX_FOLLOWUPS = 6
FOLLOWUP_RE = re.compile(r"^\s*FOLLOWUP(?:\[[^\]]*\])?:\s*(\{.*\})\s*$")


def parse_followups(lines):
    out = []
    for l in lines:
        m = FOLLOWUP_RE.match(l)
        if not m:
            continue
        try:
            fu = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(fu, dict):
            out.append(fu)
    return out


def intent_slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:32]


def validate_followup(fu, now=None):
    """(clean dict, "") or (None, why). check_at >= now+30m, <= 30 days; expires_at after check_at, <= 30 days."""
    now = now or time.time()
    key = intent_slug(fu.get("key") or fu.get("intent_key") or "")
    q = (fu.get("question") or fu.get("task") or "").strip()
    if not key or not q:
        return None, "needs key and question"
    ca = _ts(str(fu.get("check_at") or ""))
    if ca is None:
        return None, "bad check_at"
    if ca < now + 1800:
        return None, "check_at must be at least 30 min ahead"
    if ca > now + 30 * 86400:
        return None, "check_at more than 30 days out"
    ea = _ts(str(fu.get("expires_at") or "")) or ca + 86400
    if ea < ca:
        ea = ca + 3600
    ea = min(ea, now + 30 * 86400)
    return {"key": key, "question": q[:1500], "check_at": ca, "expires_at": ea}, ""


# --- suppression -------------------------------------------------------------------------------
LEVELS = [1, 7, 30]  # days muted after the 1st, 2nd, 3rd+ decline
RESET_AFTER = 60 * 86400  # a topic not declined for this long starts over at 1 day


def topic_slug(s):
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")[:40]


def suppressed(now=None):
    now = now or time.time()
    return {k: v for k, v in read_json(SUPPRESS, {}).items() if v.get("until", 0) > now}


def is_suppressed(topic, now=None):
    t = topic_slug(topic)
    return bool(t) and t in suppressed(now)


def decline(topic, why="", now=None):
    """Escalate a topic's mute: 1 day, then 7, then 30. Returns the new entry."""
    now = now or time.time()
    t = topic_slug(topic)
    if not t:
        return None
    with locked(SUPPRESS, {}) as s:
        e = s.get(t) or {}
        level = e.get("level", 0) if now - e.get("at", 0) < RESET_AFTER else 0
        level = min(level + 1, len(LEVELS))
        e = {"level": level, "until": now + LEVELS[level - 1] * 86400, "at": now, "why": why[:200]}
        s[t] = e
    return e


def unsuppress(topic):
    t = topic_slug(topic)
    with locked(SUPPRESS, {}) as s:
        return s.pop(t, None) is not None


def suppress_text(now=None):
    s = suppressed(now)
    if not s:
        return ""
    return ("Topics the owner waved off lately (muted until the date; don't text about them unless it turned urgent or "
            "they asked to be reminded):\n" + "\n".join(
                f"  {k} until {time.strftime('%m-%d %H:%M', time.localtime(v['until']))}"
                + (f" ({v['why']})" if v.get("why") else "") for k, v in sorted(s.items())) + "\n")


REACTION_PROMPT = """A personal assistant bot texted its owner on its own initiative (topic: {topic}):
<<<
{sent}
>>>
The owner's next messages, within {mins} min:
<<<
{reply}
>>>
How did the owner take the bot's text? Answer with exactly one word:
ACTED - they engaged with it, thanked it, did the thing or asked a follow-up about it
DECLINED - they waved it off: already knew, don't care, stop reminding, not relevant, annoyed
REMIND - they explicitly asked to be reminded again later about it
OTHER - their messages are about something else or it's unclear"""


def parse_reaction(word):
    w = (word or "").strip().upper()
    for k in ("ACTED", "DECLINED", "REMIND", "OTHER"):
        if w.startswith(k):
            return k.lower()
    return "other"


def log_reaction(rec):
    _ensure()
    with open(REACTIONS, "a") as f:
        f.write(json.dumps(rec) + "\n")


def reactions(days=7, now=None):
    cutoff = (now or time.time()) - days * 86400
    out = []
    try:
        for line in open(REACTIONS):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("time", 0) >= cutoff:
                out.append(r)
    except OSError:
        pass
    return out


def classified(sent_time):
    """Whether the proactive text sent at `sent_time` already got its reaction classified."""
    return any(abs(r.get("sent_time", 0) - sent_time) < 1 for r in reactions(3))


# --- presence-aware delivery -----------------------------------------------------------------------
# local hours [start, end) when a non-urgent text waits for the owner to be around (config "night_hours"; [] = never)
NIGHT = tuple(int(h) for h in config.NIGHT_HOURS[:2])
NIGHT = NIGHT if len(NIGHT) == 2 else (0, 0)
QUIET_FOR = 3600  # ...if they haven't been active (a DM to the bot, or Discord presence) for this long


def night(now=None):
    h = time.localtime(now or time.time()).tm_hour
    start, end = NIGHT
    return start <= h < end if start <= end else (h >= start or h < end)  # [23, 7] wraps past midnight


def should_queue(urgent, now, last_active, status=None):
    """Hold a proactive text for later: it's night, it isn't urgent, and the owner hasn't been around for an hour
    (a dnd or idle status says little on its own; 'online' does count as around)."""
    if urgent or not night(now):
        return False
    if status == "online":
        return False
    return now - (last_active or 0) > QUIET_FOR


def queue_text(text, source, topic=None, now=None):
    now = now or time.time()
    with locked(PENDING, []) as q:
        q.append({"time": now, "source": source, "text": text, "topic": topic})


def take_flushable(now, last_active, max_age=12 * 3600):
    """Pending texts to send now: the owner has been active since it was queued, the night is over, or it's old."""
    with locked(PENDING, []) as q:
        out, keep = [], []
        for e in q:
            if last_active > e["time"] or not night(now) or now - e["time"] > max_age:
                out.append(e)
            else:
                keep.append(e)
        q[:] = keep
    return out


def pending():
    return read_json(PENDING, [])


# --- coalescing ----------------------------------------------------------------------------------
COALESCE_WINDOW = 15 * 60
COALESCE_MAX = 3


def can_batch(w):
    """Only routine runs share an agent: not high-tier work, not ones that asked to run alone."""
    return base_tier(w) in ("low", "mid") and not w.get("solo")


def batch_candidates(head, ws, now, window=COALESCE_WINDOW, limit=COALESCE_MAX):
    """Other workflows to run in the same agent as `head`: batchable, due now or (recurring ones only) due within
    `window`. One-off reminders are never pulled forward, only joined when they're already due."""
    if not can_batch(head):
        return []
    out = []
    for w in sorted(ws, key=lambda w: w.get("next_run") or 9e12):
        if w["id"] == head["id"] or not w.get("enabled", True) or not w.get("next_run") or not can_batch(w):
            continue
        recurring = "at" not in w.get("schedule", {}) and "on" not in w.get("schedule", {})
        if w["next_run"] <= now or (recurring and w["next_run"] <= now + window):
            out.append(w)
        if len(out) >= limit - 1:
            break
    return out


# --- run output parsing -------------------------------------------------------------------------------
TAGGED = re.compile(r"^\s*(NOTE|TOPIC|FOLLOWUP|URGENT)\[([a-z0-9-]+)\]:\s*(.*)$", re.I)


def split_output(text, ids):
    """Pull the bookkeeping lines out of a run's final message. Returns (text, per-id dict, untagged dict) where each
    dict maps NOTE/TOPIC/FOLLOWUP/URGENT to lists of values. Lines may be tagged with a workflow id (batched runs:
    `NOTE[check-in]: ...`) or untagged (`NOTE: ...`)."""
    per = {i: {"NOTE": [], "TOPIC": [], "FOLLOWUP": [], "URGENT": []} for i in ids}
    plain = {"NOTE": [], "TOPIC": [], "FOLLOWUP": [], "URGENT": [], "GENERAL": []}
    keep = []
    for l in (text or "").strip().splitlines():
        s = l.strip()
        m = TAGGED.match(s)
        if m and m.group(2) in per:
            per[m.group(2)][m.group(1).upper()].append(m.group(3).strip())
            continue
        hit = False
        for k in plain:
            if s.startswith(k + ":"):
                plain[k].append(s[len(k) + 1:].strip())
                hit = True
                break
        if not hit:
            keep.append(l)
    return "\n".join(keep).strip(), per, plain


def is_urgent(vals):
    return any(v.strip().lower().startswith(("y", "true", "1")) or v.strip() == "" for v in vals)


# --- cheap model calls ---------------------------------------------------------------------------------
CODEX, CHEAP_CODEX_MODEL = config.CODEX, config.GATE_MODEL
CODEX_FLAGS = ["-c", 'web_search="disabled"', "-c", "features.shell_tool=false", "-c", "features.js_repl=false",
               "-c", "features.apps=false", "-c", "features.plugins=false"]


def cheap(prompt, timeout=90, prefer="codex"):
    """One short answer from a cheap model: the gate model through Codex first (or the fast Claude model first with
    prefer="haiku"), the other one if that fails. Returns (text, usage dict); ("", {}) if both failed."""
    order = ["codex", "haiku"] if prefer == "codex" else ["haiku", "codex"]
    for which in order:
        if which == "codex":
            out_path = os.path.join(tempfile.gettempdir(), f"pulse_cheap_{os.getpid()}_{time.time_ns()}.txt")
            try:
                subprocess.run([CODEX, "exec", "-m", CHEAP_CODEX_MODEL, "--ignore-user-config", "-c",
                                'model_reasoning_effort="low"'] + CODEX_FLAGS +
                               ["--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
                                "--output-last-message", out_path, "-"],
                               input=prompt, capture_output=True, text=True, timeout=timeout,
                               cwd=tempfile.gettempdir())
                text = open(out_path).read().strip()
                if text:
                    return text, {"model": CHEAP_CODEX_MODEL}
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                try:
                    os.remove(out_path)
                except OSError:
                    pass
        else:
            cmd = [config.CLAUDE, "-p", "--model", config.FAST_MODEL, "--effort", "low", "--tools", "", "--strict-mcp-config",
                   "--no-session-persistence", "--disable-slash-commands", "--no-chrome", "--output-format", "json"]
            try:
                out = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout,
                                     cwd=tempfile.gettempdir()).stdout
                ev = json.loads(out)
                text = (ev.get("result") or "").strip()
                if text and not ev.get("is_error"):
                    return text, {"model": config.FAST_MODEL, **usage_from_result(ev)}
            except (subprocess.TimeoutExpired, ValueError, OSError):
                pass
    return "", {}


def json_in(text):
    """The first JSON object or array in a model answer (fenced or not); None if there isn't one."""
    if not text:
        return None
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M)
    pairs = sorted((("{", "}"), ("[", "]")), key=lambda oc: t.find(oc[0]) if t.find(oc[0]) != -1 else 10 ** 9)
    for opener, closer in pairs:  # whichever comes first: an array of objects stays an array
        i = t.find(opener)
        while i != -1:
            depth = 0
            for j in range(i, len(t)):
                if t[j] == opener:
                    depth += 1
                elif t[j] == closer:
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(t[i:j + 1])
                        except ValueError:
                            break
            i = t.find(opener, i + 1)
    return None


# --- triage ---------------------------------------------------------------------------------------
TRIAGE_PROMPT = """You triage scheduled check-ins for a personal assistant bot. Most runs end quietly, so most of the \
time the answer is no. A full agent run is expensive. Decide whether one is needed now, based on the evidence below.

Workflow `{wid}` ({sched}), run #{n}. Now: {now}.
Task (abridged):
{task}

Its memo: {memo}
Its last runs (oldest first):
{hist}
{preflight}{suppress}{principles}
Texted to the owner lately (newest last):
{told}

Recent DM lines (newest last):
{dms}

Answer ONLY with JSON:
{{"run": false, "why": "<short reason>"}}  when nothing relevant changed since the last runs and nothing in the memo is \
due/at a check time now, so a full run would almost certainly end in SKIP;
{{"run": true, "why": "<short>", "focus": "<one or two sentences: what the run should look at first>", "tier": \
"low|mid|high"}}  otherwise. tier: low = a simple lookup or reminder, mid = normal checking across a few sources, \
high = needs careful multi-step judgment or real work. When unsure, run."""


def parse_triage(text):
    d = json_in(text)
    if not isinstance(d, dict) or "run" not in d:
        return None
    run = d["run"] if isinstance(d["run"], bool) else str(d["run"]).lower() in ("true", "yes", "1")
    tier = str(d.get("tier") or "").lower()
    return {"run": run, "why": str(d.get("why") or "")[:200], "focus": str(d.get("focus") or "")[:500],
            "tier": tier if tier in TIERS else None}


TRIAGE_MAX_SKIPS = 2  # in a row; then the model runs anyway


def triage_eligible(w):
    """Triage only routine recurring workflows with some history; never one-offs, event runs, or high-tier work."""
    s = w.get("schedule", {})
    if "at" in s or "on" in s or w.get("triage") is False:
        return False
    if base_tier(w) == "high" or len(w.get("history", [])) < 3:
        return False
    tail = [h for h in w.get("history", [])[-TRIAGE_MAX_SKIPS:] if (h.get("note") or "").startswith("(triage skip)")]
    return len(tail) < TRIAGE_MAX_SKIPS


# --- memory extraction after DM conversations -------------------------------------------------------
SECRET_RE = re.compile(
    r"(passw(or)?d|passcode|\bpin\b|api[_ -]?key|secret|token|bearer|private key|ssh-|BEGIN [A-Z ]*KEY|"
    r"\b(sk|pk|ghp|gho|xox[abp]|AKIA)[-_A-Za-z0-9]{8,}|\b[A-Za-z0-9+/_-]{32,}={0,2}\b|\b\d{6}\b.*\bcode\b|"
    r"\bcode\b.*\b\d{6}\b|2fa|otp|ssn|social security|card number|cvv|routing number|account number)", re.I)


def looks_secret(text):
    return bool(SECRET_RE.search(text or ""))


MEMORY_PROMPT = """You maintain long-term memory for a personal assistant bot. Below is a recent DM conversation \
between the bot ("you") and its owner, plus notes already saved. Extract up to {limit} NEW durable facts worth \
remembering for future conversations: preferences about how the bot should behave toward them in a specific way \
only if stated as a preference (not commands for one task), plans and dates (deadlines, trips, events), projects and \
their status, people and relationships, decisions. Skip: anything already in the saved notes, one-off task chatter, \
the bot's own claims, guesses, and ANY secret or credential (passwords, codes, tokens, keys, account numbers, private \
links) - never include those even partially. Each fact is one standalone sentence with absolute dates (today is \
{today}). Tags: 1-3 lowercase words from: profile, plans, school, work, projects, people, prefs, health, money, misc \
(never 'rule'). expires: YYYY-MM-DD for facts that stop mattering (an event date), else null.

Saved notes (newest first, abridged):
{notes}

Conversation (oldest first):
{convo}

Answer ONLY with a JSON array, [] if nothing new: [{{"text": "...", "tags": ["..."], "expires": null}}]"""

ALLOWED_TAGS = {"profile", "plans", "school", "work", "projects", "people", "prefs", "health", "money", "misc"}


def clean_memories(items, limit=5):
    """Model output -> safe notes: no secrets, no 'rule' tags, short, deduped."""
    out, seen = [], set()
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        text = " ".join(str(it.get("text") or "").split())[:400].lstrip("-– ")
        if len(text) < 12 or looks_secret(text) or text.lower() in seen:
            continue
        tags = [t for t in (str(x).lower().strip() for x in (it.get("tags") or [])) if t in ALLOWED_TAGS][:3]
        exp = it.get("expires")
        exp = exp if isinstance(exp, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp) else None
        seen.add(text.lower())
        out.append({"text": text, "tags": ["auto-memory"] + (tags or ["misc"]), "expires": exp})
        if len(out) >= limit:
            break
    return out


# --- weekly self-review -> principles note ---------------------------------------------------------------
REVIEW_PROMPT = """You review a week of messages a personal assistant bot sent its owner on its own initiative \
(reminders, heads-ups, results), each with how the owner responded (their next DM messages within an hour, or no \
reply, plus any classified reaction). Distil what kind of proactive messages the owner valued vs ignored or waved off into at \
most 6 short principles (one line each, imperative, concrete, e.g. "deadline nudges only when <24h out and not \
submitted"). Base them only on this evidence; keep any still-valid ones from last week's note.

Last week's principles:
{old}

This week's proactive messages and responses (oldest first):
{items}

Answer with just the principles, one per line, at most 6 lines, no numbering or preamble."""


def clean_principles(text):
    lines = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", l).strip() for l in (text or "").splitlines()]
    lines = [l[:200] for l in lines if l and not l.lower().startswith(("here", "principles", "```"))]
    return lines[:6]


def principles_text():
    try:
        p = open(PRINCIPLES).read().strip()
    except OSError:
        return ""
    return ("What the owner has liked vs ignored in proactive texts (weekly self-review; weigh it):\n" + p + "\n") if p else ""


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    if argv[0] == "usage":
        days = float(argv[argv.index("--days") + 1]) if "--days" in argv else 7
        print(usage_report(days))
    elif argv[0] == "suppress":
        print(suppress_text() or "nothing muted")
    elif argv[0] == "principles":
        print(principles_text() or "no principles note yet (the weekly review writes one)")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
