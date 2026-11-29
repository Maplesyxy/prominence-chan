"""Unit tests for the workflow gates: preflight / fingerprint / agenda / suppression / budget / batching / ledger,
plus the workflows.py event + follow-up plumbing and bot.py's budgeted runner.
Run: python3 -m unittest discover -s tests -v   (from the repo root; touches only temp dirs)"""
import ast, json, os, subprocess, sys, tempfile, textwrap, threading, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp(prefix="pulse_test_")
os.environ["PULSE_DIR"] = TMP
import pulse  # noqa: E402
import preflight  # noqa: E402
import workflows as wf  # noqa: E402


def ts(s):
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M"))


class TempStore(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="wf_test_")
        self.patches = [mock.patch.object(wf, "STORE", os.path.join(self.d, "workflows.json")),
                        mock.patch.object(wf, "LOCK", os.path.join(self.d, ".lock")),
                        mock.patch.object(wf, "OUTBOX", os.path.join(self.d, "outbox.jsonl"))]
        for p in self.patches:
            p.start()
        pd = tempfile.mkdtemp(prefix="pulse_")
        self.pp = [mock.patch.object(pulse, k, os.path.join(pd, os.path.basename(getattr(pulse, k))))
                   for k in ("USAGE", "STATE", "SUPPRESS", "PENDING", "REACTIONS", "PRINCIPLES", "MEMORY_STATE")]
        self.pp.append(mock.patch.object(pulse, "DIR", pd))
        for p in self.pp:
            p.start()

    def tearDown(self):
        for p in self.patches + self.pp:
            p.stop()

    def put(self, **w):
        base = {"id": "x", "name": "x", "task": "t", "schedule": {"every": 3600}, "created": time.time() - 99999,
                "runs": 0, "enabled": True, "until": None, "times": None, "state": "", "timeout": None,
                "history": [], "next_run": time.time()}
        base.update(w)
        with wf.store() as data:
            data["workflows"][base["id"]] = base
        return base

    def get(self, wid):
        return wf.load()["workflows"][wid]


class TestTiersBudget(unittest.TestCase):
    def test_base_tier(self):
        self.assertEqual(pulse.base_tier({"id": "self-improve"}), "high")
        self.assertEqual(pulse.base_tier({"id": "gap-fix-3"}), "high")
        self.assertEqual(pulse.base_tier({"id": "disk-clean"}), "high")
        self.assertEqual(pulse.base_tier({"id": "check-in"}), "mid")
        self.assertEqual(pulse.base_tier({"id": "check-in", "tier": "low"}), "low")
        self.assertEqual(pulse.max_tier("low", None, "mid"), "mid")
        self.assertEqual(pulse.max_tier(None), "mid")

    def test_budget_reserve(self):
        b = pulse.budget(1200, "mid", 0)
        self.assertEqual(b["hard_at"], 1200)
        self.assertEqual(b["soft_at"], 1200 - 180)  # min(180, 400)
        b = pulse.budget(300, "low", 0)
        self.assertEqual(b["soft_at"], 200)  # 1/3 reserve when the run is short
        self.assertLess(b["soft_turns"], b["hard_turns"])


class TestSkipGuard(unittest.TestCase):
    def test_consecutive_and_force(self):
        now = time.time()
        w = {"history": [{"time": now - 30 * 3600, "note": "real"},
                         {"time": now - 3600, "note": "(preflight skip) x"},
                         {"time": now - 60, "note": "(triage skip) y"}]}
        self.assertEqual(pulse.consecutive_skips(w), 2)
        self.assertEqual(pulse.last_real_run(w), now - 30 * 3600)
        self.assertEqual(pulse.must_force(w, now), "")
        self.assertEqual(pulse.must_force({**w, "max_skips": 2}, now), "max-skips")
        self.assertEqual(pulse.must_force({**w, "force_hours": 24}, now), "force-hours")
        self.assertEqual(pulse.must_force({**w, "force_hours": 48}, now), "")


class TestFingerprint(TempStore):
    def test_volatile_ignored(self):
        self.assertEqual(pulse.fingerprint("a  b\n\n generated at 12:00:01\n"), pulse.fingerprint("a b"))
        self.assertNotEqual(pulse.fingerprint("form | not submitted"), pulse.fingerprint("form | submitted"))

    def test_pending_commit(self):
        h = pulse.fingerprint("x")
        self.assertFalse(pulse.fp_check("k", h, "w1"))  # first time: changed
        self.assertFalse(pulse.fp_check("k", h, "w1"))  # still not committed (the run never finished)
        pulse.commit_fingerprints("w1")
        self.assertTrue(pulse.fp_check("k", h, "w1"))
        self.assertFalse(pulse.fp_check("k", pulse.fingerprint("y"), "w1"))

    def test_memo_items_and_wake(self):
        memo = ("open items blah\nDUE: 2026-12-02 20:36 rent transfer\nCHECK: 2026-11-30 18:00 package tracking\n"
                "EXAM: 2026-12-02 driving test\nnot a DUE: line")
        items = pulse.memo_items(memo)
        self.assertEqual([k for k, _, _ in items], ["DUE", "CHECK", "EXAM"])
        self.assertEqual(items[2][1], ts("2026-12-02 00:00") + 86399)  # date only = end of day
        now = ts("2026-12-02 14:00")
        why = pulse.memo_wake(memo, now, last_real=ts("2026-12-02 11:00"))
        self.assertTrue(any("rent" in w for w in why))
        now = ts("2026-11-30 19:00")
        why = pulse.memo_wake(memo, now, last_real=ts("2026-11-30 15:00"))
        self.assertTrue(any("package" in w for w in why))
        self.assertEqual(pulse.memo_wake(memo, now, last_real=ts("2026-11-30 18:30")), [])

    def test_unchanged_cli(self):
        self.put(id="ci", state="nothing dated")
        env = {"PREFLIGHT_WID": "ci", "PREFLIGHT_LAST_REAL": str(time.time() - 3600)}
        with mock.patch.dict(os.environ, env):
            with mock.patch("sys.stdout"):
                self.assertEqual(preflight.cmd_unchanged(["k1", "--", "echo", "same"]), 0)  # first: changed
                pulse.commit_fingerprints("ci")
                self.assertEqual(preflight.cmd_unchanged(["k1", "--", "echo", "same"]), 10)
                self.assertEqual(preflight.cmd_unchanged(["k1", "--force-hours", "0.5", "--", "echo", "same"]), 0)
                hour = time.localtime().tm_hour
                self.assertEqual(preflight.cmd_unchanged(["k1", "--force-at", str(hour), "--", "echo", "same"]), 0)
                self.assertEqual(preflight.cmd_unchanged(["k1", "--", "echo", "different"]), 0)
            soon = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 3 * 3600))
            wf.main(["state", "ci", f"DUE: {soon} thing"])
            with mock.patch("sys.stdout"):
                self.assertEqual(preflight.cmd_unchanged(["k1", "--", "echo", "same"]), 0)


class TestSoon(TempStore):
    def test_hits(self):
        lines = ["note [exam]: Driving test Wed 12-02 (bring the papers)",
                 "note [deadline]: Visa form deadline Wed 12-02 5pm",
                 "note [misc]: the shop is closed 12-02, nothing else",
                 "note [exam]: Piano exam Thu 2026-12-10 6:00pm"]
        h = pulse.exam_hits(lines, ts("2026-12-01 21:00"))
        self.assertEqual(len(h), 2)
        self.assertEqual(pulse.exam_hits(lines, ts("2026-12-03 07:00")), [])
        self.assertEqual(len(pulse.exam_hits(lines, ts("2026-12-09 21:00"))), 1)
        self.assertEqual(len(pulse.exam_hits(lines, ts("2026-12-01 21:00"), words=r"shop")), 1)
        # bare MM-DD near a year boundary picks the nearest year
        self.assertEqual(time.localtime(pulse.dates_in("exam 01-03", ts("2026-12-30 10:00"))[0]).tm_year, 2027)

    def test_soon_cli(self):
        self.put(id="heads-up", state="")
        tomorrow = time.strftime("%m-%d", time.localtime(time.time() + 86400))
        with mock.patch.dict(os.environ, {"PREFLIGHT_WID": "heads-up"}), mock.patch("sys.stdout"):
            with mock.patch.object(preflight, "_sh", side_effect=lambda c, t=60: "" if "context.py" in c
                                   else f"interview {tomorrow} 10am\n"):
                self.assertEqual(preflight.cmd_soon(["36h", "--tags", "x", "--", "echo", "hi"]), 0)
                self.assertEqual(preflight.cmd_soon(["36h", "--tags", "x"]), 10)
                soon = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 5 * 3600))
                wf.main(["state", "heads-up", f"DUE: {soon} pick up the keys"])
                self.assertEqual(preflight.cmd_soon(["36h", "--tags", "x"]), 0)

    def test_inputs(self):
        with mock.patch.object(preflight.config, "PREFLIGHT_INPUTS", {"box": ["echo one", "echo two"]}):
            with mock.patch("sys.stdout") as out:
                self.assertEqual(preflight.cmd_inputs(["box"]), 0)
            printed = "".join(c.args[0] for c in out.write.call_args_list)
            self.assertIn("## echo one\none", printed)
            with mock.patch("sys.stdout"):
                self.assertEqual(preflight.cmd_inputs(["nope"]), 2)


class TestFollowups(TempStore):
    def test_validate(self):
        now = ts("2026-11-29 10:00")
        ok, why = pulse.validate_followup({"key": "Visa Form", "question": "done yet?",
                                           "check_at": "2026-12-01 21:00", "expires_at": "2026-12-02 20:00"}, now)
        self.assertEqual(ok["key"], "visa-form")
        self.assertEqual(why, "")
        self.assertIsNone(pulse.validate_followup({"key": "a", "question": "q", "check_at": "2026-11-29 10:10"}, now)[0])
        self.assertIsNone(pulse.validate_followup({"key": "a", "question": "q", "check_at": "2027-02-01 10:10"}, now)[0])
        self.assertIsNone(pulse.validate_followup({"question": "q", "check_at": "2026-12-01 10:10"}, now)[0])
        ok, _ = pulse.validate_followup({"key": "a", "question": "q", "check_at": "2026-12-01 10:00",
                                         "expires_at": "2026-11-30 00:00"}, now)
        self.assertGreater(ok["expires_at"], ok["check_at"])

    def test_parse(self):
        fus = pulse.parse_followups(['FOLLOWUP: {"key": "a", "question": "q", "check_at": "x"}', "FOLLOWUP: nope",
                                     'FOLLOWUP[check-in]: {"key": "b"}'])
        self.assertEqual([f["key"] for f in fus], ["a", "b"])

    def test_add_dedup_cap_prune(self):
        self.put(id="check-in")
        now = time.time()
        fu = {"key": "bill", "question": "q1", "check_at": now + 7200, "expires_at": now + 9000}
        wid, how = wf.add_followup("check-in", fu)
        self.assertEqual((wid, how), ("fu-bill", "added"))
        wid, how = wf.add_followup("check-in", {**fu, "question": "q2", "check_at": now + 3600})
        self.assertEqual(how, "updated")
        self.assertIn("q2", self.get("fu-bill")["task"])
        self.assertEqual(self.get("fu-bill")["next_run"], now + 3600)
        for i in range(pulse.MAX_FOLLOWUPS - 1):
            self.assertIsNotNone(wf.add_followup("check-in", {**fu, "key": f"k{i}"})[0])
        self.assertIsNone(wf.add_followup("check-in", {**fu, "key": "one-too-many"})[0])
        self.assertEqual(len(wf.prune_expired(now + 10000)), pulse.MAX_FOLLOWUPS)
        self.assertEqual(wf.prune_expired(now + 10000), [])
        gone_all = [w for w in wf.load()["workflows"].values() if w["id"].startswith("fu-") and w.get("finished")]
        self.assertEqual(len(gone_all), pulse.MAX_FOLLOWUPS)

    def test_one_off_runs_and_ends(self):
        now = time.time()
        wid, _ = wf.add_followup("p", {"key": "z", "question": "q", "check_at": now + 3600, "expires_at": now + 7200})
        wf.finish(wid, "did it", True, now=now + 3600)
        self.assertTrue(self.get(wid)["finished"])


class TestEventWorkflows(TempStore):
    def test_event_trigger_finish(self):
        self.put(id="ev", schedule={"on": "event"}, next_run=None, times=2)
        self.assertEqual(wf.due(), [])
        self.assertTrue(wf.trigger("ev"))
        self.assertEqual([w["id"] for w in wf.due()], ["ev"])
        wf.finish("ev", "reported once", True)
        w = self.get("ev")
        self.assertFalse(w.get("finished"))
        self.assertIsNone(w["next_run"])
        self.assertTrue(wf.trigger("ev"))
        wf.finish("ev", "reported twice", True)
        self.assertTrue(self.get("ev")["finished"])
        self.assertFalse(wf.trigger("ev"))

    def test_skip_keeps_one_off_waiting(self):
        now = time.time()
        self.put(id="once", schedule={"at": now - 10}, until=now + 86400)
        wf.finish("once", "(preflight skip) not yet", False, now=now, skip=True)
        w = self.get("once")
        self.assertFalse(w.get("finished"))
        self.assertAlmostEqual(w["next_run"], now + 1800, delta=1)
        self.assertEqual(w["runs"], 0)

    def test_cli_flags(self):
        with mock.patch("sys.stdout"):
            self.assertEqual(wf.main(["add", "check thing", "--name", "t1", "--every", "1h", "--preflight",
                                      "python3 preflight.py soon 36h", "--tier", "low", "--force-hours", "24",
                                      "--max-skips", "4", "--urgent"]), 0)
            w = self.get("t1")
            self.assertEqual((w["preflight"], w["tier"], w["force_hours"], w["max_skips"], w["urgent"]),
                             ("python3 preflight.py soon 36h", "low", 24.0, 4, True))
            self.assertEqual(wf.main(["edit", "t1", "--tier", "auto", "--preflight", ""]), 0)
            w = self.get("t1")
            self.assertNotIn("tier", w)
            self.assertNotIn("preflight", w)
            self.assertEqual(wf.main(["add", "x", "--name", "bad", "--every", "1h", "--tier", "huge"]), 1)
            self.assertEqual(wf.main(["add", "report the job", "--name", "ev1", "--event"]), 0)
            w = self.get("ev1")
            self.assertEqual((w["schedule"], w["next_run"]), ({"on": "event"}, None))
            self.assertEqual(wf.describe(w["schedule"]), "on event")
            self.assertIn("waiting for a trigger", wf._line(w))
            self.assertEqual(wf.main(["trigger", "ev1"]), 0)
            self.assertEqual([w["id"] for w in wf.due()], ["ev1"])


class TestSuppression(TempStore):
    def test_escalation(self):
        now = time.time()
        e = pulse.decline("Rent Due", "i know", now)
        self.assertEqual((e["level"], round((e["until"] - now) / 86400)), (1, 1))
        self.assertTrue(pulse.is_suppressed("rent_due", now + 3600))
        self.assertFalse(pulse.is_suppressed("rent_due", now + 2 * 86400))
        e = pulse.decline("rent_due", "", now + 2 * 86400)
        self.assertEqual(e["level"], 2)
        e = pulse.decline("rent_due", "", now + 3 * 86400)
        self.assertEqual((e["level"], round((e["until"] - now - 3 * 86400) / 86400)), (3, 30))
        e = pulse.decline("rent_due", "", now + 3 * 86400 + pulse.RESET_AFTER + 1)
        self.assertEqual(e["level"], 1)  # long quiet: starts over
        self.assertTrue(pulse.unsuppress("rent_due"))
        self.assertFalse(pulse.is_suppressed("rent_due"))

    def test_reaction_parse(self):
        self.assertEqual(pulse.parse_reaction("DECLINED."), "declined")
        self.assertEqual(pulse.parse_reaction("acted"), "acted")
        self.assertEqual(pulse.parse_reaction("hmm"), "other")


class TestDelivery(TempStore):
    def test_queue_rules(self):
        night = ts("2026-11-30 03:00")
        day = ts("2026-11-30 12:00")
        self.assertTrue(pulse.should_queue(False, night, night - 2 * 3600))
        self.assertFalse(pulse.should_queue(True, night, night - 2 * 3600))  # urgent
        self.assertFalse(pulse.should_queue(False, night, night - 600))  # they're up
        self.assertFalse(pulse.should_queue(False, night, night - 2 * 3600, "online"))
        self.assertFalse(pulse.should_queue(False, day, 0))

    def test_flush(self):
        t = ts("2026-11-30 03:00")
        pulse.queue_text("hi", "workflow x", None, t)
        self.assertEqual(pulse.take_flushable(t + 600, t - 3600), [])
        self.assertEqual(len(pulse.pending()), 1)
        self.assertEqual(len(pulse.take_flushable(t + 900, t + 800)), 1)  # active since queued
        pulse.queue_text("hi", "workflow x", None, t)
        self.assertEqual(len(pulse.take_flushable(ts("2026-11-30 08:05"), 0)), 1)  # night over
        self.assertEqual(pulse.pending(), [])


class TestBatching(unittest.TestCase):
    def test_candidates(self):
        now = 1000000.0
        head = {"id": "check-in", "schedule": {"cron": "0 11 * * *"}, "next_run": now}
        ws = [head,
              {"id": "exam", "schedule": {"cron": "x"}, "next_run": now + 600},      # recurring, soon: pulled
              {"id": "remind", "schedule": {"at": now + 300}, "next_run": now + 300},  # one-off, not due: no
              {"id": "fu-a", "schedule": {"at": now - 5}, "next_run": now - 5},      # one-off, due: yes
              {"id": "self-improve", "schedule": {"cron": "x"}, "next_run": now},     # high tier: never
              {"id": "far", "schedule": {"every": 3600}, "next_run": now + 3600}]
        got = [w["id"] for w in pulse.batch_candidates(head, ws, now, limit=5)]
        self.assertEqual(got, ["fu-a", "exam"])
        self.assertEqual(pulse.batch_candidates({"id": "self-improve", "schedule": {}, "next_run": now}, ws, now), [])
        self.assertEqual(len(pulse.batch_candidates(head, ws, now)), pulse.COALESCE_MAX - 1)


class TestOutputParsing(unittest.TestCase):
    def test_split(self):
        out = ("hey so rent is due tmrw\n\nNOTE[check-in]: told rent\nNOTE[exam]: nothing\nTOPIC[check-in]: Rent Due"
               "\nURGENT: yes\nFOLLOWUP[check-in]: {\"key\": \"rent\"}\nGENERAL: x\nNOTE: plain")
        text, per, plain = pulse.split_output(out, ["check-in", "exam"])
        self.assertEqual(text, "hey so rent is due tmrw")
        self.assertEqual(per["check-in"]["NOTE"], ["told rent"])
        self.assertEqual(per["exam"]["NOTE"], ["nothing"])
        self.assertEqual(per["check-in"]["TOPIC"], ["Rent Due"])
        self.assertEqual(plain["NOTE"], ["plain"])
        self.assertEqual(plain["GENERAL"], ["x"])
        self.assertTrue(pulse.is_urgent(plain["URGENT"]))
        self.assertFalse(pulse.is_urgent(["no"]))
        self.assertFalse(pulse.is_urgent([]))
        # an unknown id stays in the text rather than vanishing
        text, _, _ = pulse.split_output("NOTE[other]: x", ["check-in"])
        self.assertEqual(text, "NOTE[other]: x")

    def test_triage_parse(self):
        self.assertEqual(pulse.parse_triage('```json\n{"run": false, "why": "same"}\n```')["run"], False)
        v = pulse.parse_triage('sure: {"run": true, "focus": "rent", "tier": "LOW"}')
        self.assertEqual((v["run"], v["tier"], v["focus"]), (True, "low", "rent"))
        self.assertIsNone(pulse.parse_triage("no json"))
        self.assertIsNone(pulse.parse_triage('{"why": "x"}'))

    def test_triage_eligible(self):
        h = [{"note": "a"}] * 3
        self.assertTrue(pulse.triage_eligible({"id": "check-in", "schedule": {"cron": "x"}, "history": h}))
        self.assertFalse(pulse.triage_eligible({"id": "check-in", "schedule": {"at": 1}, "history": h}))
        self.assertFalse(pulse.triage_eligible({"id": "self-improve", "schedule": {"cron": "x"}, "history": h}))
        self.assertFalse(pulse.triage_eligible({"id": "c", "schedule": {"cron": "x"}, "history": h[:2]}))
        self.assertFalse(pulse.triage_eligible({"id": "c", "schedule": {"cron": "x"}, "history": h, "triage": False}))
        skips = h + [{"note": "(triage skip) a"}, {"note": "(triage skip) b"}]
        self.assertFalse(pulse.triage_eligible({"id": "c", "schedule": {"cron": "x"}, "history": skips}))


class TestMemory(unittest.TestCase):
    def test_clean(self):
        items = [{"text": "The owner is flying home 12-18", "tags": ["plans", "rule"], "expires": "2026-12-19"},
                 {"text": "the wifi password is hunter2", "tags": ["misc"]},
                 {"text": "api key sk-abcdefghijklmnop", "tags": ["misc"]},
                 {"text": "short", "tags": []},
                 {"text": "The owner is flying home 12-18", "tags": ["plans"]},
                 {"text": "- Prefers dry one-line reminders", "tags": ["prefs"], "expires": "soon"},
                 "junk"]
        out = pulse.clean_memories(items)
        self.assertEqual([o["text"] for o in out], ["The owner is flying home 12-18", "Prefers dry one-line reminders"])
        self.assertEqual(out[0]["tags"], ["auto-memory", "plans"])  # 'rule' never allowed
        self.assertIsNone(out[1]["expires"])
        self.assertTrue(pulse.looks_secret("my 2fa code is 123456"))
        self.assertFalse(pulse.looks_secret("homework 10 due monday"))

    def test_principles_and_json(self):
        lines = pulse.clean_principles("Here are the principles:\n1. a\n- b\n* c\nd\ne\nf\ng")
        self.assertEqual(lines, ["a", "b", "c", "d", "e", "f"])
        self.assertEqual(pulse.json_in('x [{"a": 1}] y'), [{"a": 1}])
        self.assertIsNone(pulse.json_in("nothing"))


class TestUsage(TempStore):
    def test_ledger(self):
        ev = {"type": "result", "total_cost_usd": 0.5, "num_turns": 7,
              "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 1000,
                        "cache_creation_input_tokens": 300}}
        u = pulse.usage_from_result(ev)
        self.assertEqual((u["cost"], u["turns"], u["cache_read"]), (0.5, 7, 1000))
        self.assertEqual(pulse.add_usage(u, u)["cost"], 1.0)
        pulse.log_usage("check-in", "run", True, u, "mid", "sonnet")
        pulse.log_usage("check-in", "preflight-skip")
        pulse.log_usage("exam", "triage-skip")
        rows = pulse.summarize_usage(pulse.read_usage(7))
        self.assertEqual((rows["check-in"]["runs"], rows["check-in"]["skips"], rows["check-in"]["sent"]), (1, 1, 1))
        self.assertEqual(rows["check-in"]["tokens"], 1330)
        self.assertIn("check-in", pulse.usage_report(7))


def _load_bot_funcs(names, extra_globals):
    """Pull top-level functions out of bot.py without running it (it connects to Discord on import)."""
    src = open(os.path.join(HERE, "bot.py")).read()
    tree = ast.parse(src)
    ns = dict(extra_globals)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            exec(compile(ast.Module([node], []), "bot.py", "exec"), ns)
    return ns


class TestBudgetedRunner(unittest.TestCase):
    """bot.run_budgeted with a fake agent: it must get the wrap-up notice before the hard limit and its final
    result must survive."""
    def test_wrapup_then_result(self):
        d = tempfile.mkdtemp(prefix="runner_")
        agent = os.path.join(d, "agent.py")
        open(agent, "w").write(textwrap.dedent(f"""
            import json, os, sys, time
            sys.stdin.read()
            steer = os.path.join({d!r}, "wfsteer_SID.json")
            for i in range(200):
                print(json.dumps({{"type": "assistant", "message": {{"id": f"m{{i}}"}}}}), flush=True)
                if os.path.exists(steer):
                    print(json.dumps({{"type": "result", "result": "SKIP\\nNOTE: wrapped up", "num_turns": i,
                                       "total_cost_usd": 0.01}}), flush=True)
                    sys.exit(0)
                time.sleep(0.3)
        """))
        saved = []

        def save_json(path, obj):
            saved.append(path)
            json.dump(obj, open(path, "w"))
        ns = _load_bot_funcs({"run_budgeted"}, {"subprocess": subprocess, "os": os, "json": json, "time": time,
                                                "threading": threading, "pulse": pulse, "HERE": d,
                                                "save_json": save_json, "workflow_proc": None})
        with mock.patch.dict(pulse.TIERS, {"low": {"model": "haiku", "effort": "low", "turns": 20, "reserve": 10}}):
            lines, err, rc, killed, n = ns["run_budgeted"]([sys.executable, agent], "msg", 60, "low",
                                                           {**os.environ, "PROMINENCE_STEER_FILE":
                                                            os.path.join(d, "wfsteer_SID.json")}, "t")
        self.assertEqual(killed, "")
        self.assertEqual(rc, 0)
        self.assertTrue(saved and saved[0].endswith("wfsteer_SID.json"))
        self.assertTrue(any('"result"' in l for l in lines))
        self.assertGreaterEqual(n, 10)
        self.assertFalse(os.path.exists(os.path.join(d, "wfsteer_SID.json")))  # cleaned up

    def test_hard_kill(self):
        d = tempfile.mkdtemp(prefix="runner_")
        agent = os.path.join(d, "agent.py")
        open(agent, "w").write("import json,sys,time\nsys.stdin.read()\nfor i in range(10**6):\n"
                               "    print(json.dumps({'type':'assistant','message':{'id':i}}), flush=True)\n"
                               "    time.sleep(0.02)\n")
        ns = _load_bot_funcs({"run_budgeted"}, {"subprocess": subprocess, "os": os, "json": json, "time": time,
                                                "threading": threading, "pulse": pulse, "HERE": d,
                                                "save_json": lambda p, o: json.dump(o, open(p, "w")),
                                                "workflow_proc": None})
        with mock.patch.dict(pulse.TIERS, {"low": {"model": "haiku", "effort": "low", "turns": 30, "reserve": 4}}):
            lines, err, rc, killed, n = ns["run_budgeted"]([sys.executable, agent], "msg", 60, "low",
                                                           {**os.environ, "PROMINENCE_STEER_FILE":
                                                            os.path.join(d, "wfsteer_SID2.json")}, "t")
        self.assertTrue(killed.startswith("turn limit"))
        self.assertGreaterEqual(n, 30)


class TestRunGroup(TempStore):
    """bot.py's prepare_workflow + run_group end to end with a fake agent and stubbed Discord."""
    FUNCS = {"wf_set", "wf_preflight", "owner_last_active", "owner_status", "triage_workflow", "prepare_workflow",
             "owner_chat_busy", "run_budgeted", "workflow_message", "deliver", "flush_queued_texts", "_run_workflow",
             "run_group", "pulse_share"}

    def make(self, reply):
        d = tempfile.mkdtemp(prefix="rg_")
        agent = os.path.join(d, "agent.py")
        open(agent, "w").write("import json,sys\nmsg=sys.stdin.read()\nopen(%r,'w').write(msg)\n"
                               "print(json.dumps({'type':'assistant','message':{'id':'m1'}}))\n"
                               "print(json.dumps({'type':'result','result':%r,'total_cost_usd':0.2,'num_turns':3,"
                               "'usage':{'input_tokens':5,'output_tokens':5}}))\n" % (os.path.join(d, "msg.txt"), reply))
        self.sent = []
        import re as _re, uuid as _uuid
        g = {"subprocess": subprocess, "os": os, "json": json, "time": time, "threading": threading, "re": _re,
             "uuid": _uuid, "pulse": pulse, "wf": wf, "HERE": d, "sys": sys, "config": wf.config,
             "save_json": lambda p, o: json.dump(o, open(p, "w")), "workflow_proc": None,
             "OWNER_SEEN_FILE": os.path.join(d, "seen"), "OWNER_PRESENCE_FILE": os.path.join(d, "pres"),
             "owner_job": {}, "dm_busy": set(), "dm_pending": {}, "owner_dm_channel": "123",
             "owner_dm_history": lambda n=12: "(dm)", "dm_handoff_text": lambda: "\n", "owner_presence_text": lambda: "",
             "WORKFLOW_SYSTEM": "{name}{style}{tools}", "WORKFLOW_EXTRA": "", "NAMES": {"m": "p"},
             "OWNER_STYLE": {"m": "s"}, "OWNER_MODE": "m", "AGENT_TOOLS": "t", "AGENT_TOOLS_LITE": "t",
             "standing_rules": lambda: "", "WORKFLOW_TIMEOUT": 60, "GIT_ID": {},
             "WORKFLOW_TRIAGE": True, "WORKFLOW_BATCH": True,
             "workflow_cmd": lambda *a, **k: [sys.executable, agent], "held_since": {},
             "api_failed": lambda t: False, "finalize_text": lambda t: t,
             "send_dm": lambda ch, t: self.sent.append(t), "logged_in": False}
        ns = _load_bot_funcs(self.FUNCS, g)
        ns["triage_workflow"] = lambda w, pf, forced: None
        for k in list(self.FUNCS):
            g[k] = ns.get(k)
        ns.update({k: v for k, v in g.items() if k not in ns})
        return ns, d

    def test_single_text_followup_topic(self):
        self.put(id="check-in", schedule={"cron": "0 11 * * *"}, history=[{"time": 1, "sent": False, "note": "a"}])
        check = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 7200))
        ns, d = self.make("hey rent is due tmrw\nTOPIC: rent_due\nURGENT: yes\nFOLLOWUP: "
                          + json.dumps({"key": "rent", "question": "done?", "check_at": check})
                          + "\nNOTE: told rent")
        ns["_run_workflow"](self.get("check-in"))
        self.assertEqual(self.sent, ["hey rent is due tmrw"])
        w = self.get("check-in")
        self.assertEqual(w["history"][-1]["sent"], True)
        self.assertIn("told rent", w["history"][-1]["note"])
        self.assertIn("added fu-rent", w["history"][-1]["note"])
        self.assertIn("fu-rent", wf.load()["workflows"])
        self.assertEqual(wf.told(1)[-1].get("topic"), "rent_due")
        rec = pulse.read_usage(1)[-1]
        self.assertEqual((rec["kind"], rec["model"], rec["cost"]), ("run", pulse.TIERS["mid"]["model"], 0.2))

    def test_preflight_skip_and_force(self):
        self.put(id="exam", schedule={"cron": "0 7 * * *"}, preflight="echo nothing; exit 10")
        ns, d = self.make("SKIP\nNOTE: x")
        ns["_run_workflow"](self.get("exam"))
        w = self.get("exam")
        self.assertTrue(w["history"][-1]["note"].startswith("(preflight skip) nothing"))
        self.assertEqual(w["runs"], 0)
        wf_set = ns["wf_set"]
        wf_set("exam", max_skips=1, next_run=time.time())
        ns["_run_workflow"](self.get("exam"))
        self.assertEqual(self.get("exam")["history"][-1]["note"], "x")
        self.assertIn("forced full run", open(os.path.join(d, "msg.txt")).read())

    def test_batch_and_suppressed(self):
        now = time.time()
        self.put(id="check-in", schedule={"cron": "0 11 * * *"}, next_run=now - 5)
        self.put(id="package-return", schedule={"cron": "0 19 * * *"}, next_run=now + 300)
        self.put(id="self-improve", schedule={"cron": "0 5 * * *"}, next_run=now - 1)
        pulse.decline("visa_form", "i know", now)
        ns, d = self.make("yo the visa form is due\nNOTE[check-in]: nudged\nNOTE[package-return]: not delivered\n"
                          "TOPIC[check-in]: visa_form")
        ns["_run_workflow"](self.get("check-in"))
        msg = open(os.path.join(d, "msg.txt")).read()
        self.assertIn("share this one run", msg)
        self.assertIn("`package-return`", msg)
        self.assertNotIn("`self-improve`", msg)
        self.assertEqual(self.sent, [])  # the only topic is muted
        a, b = self.get("check-in"), self.get("package-return")
        self.assertTrue(a["history"][-1]["note"].startswith("(suppressed)"))
        self.assertEqual(b["history"][-1]["note"], "not delivered")
        self.assertGreater(b["next_run"], now + 3600)  # its slot was used
        self.assertEqual(self.get("self-improve")["history"], [])


if __name__ == "__main__":
    unittest.main()
