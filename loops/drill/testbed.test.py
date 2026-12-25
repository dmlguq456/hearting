#!/usr/bin/env python3
"""testbed.py without a model: what the world shows, how a run is judged, what the table and the clock say."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import datetime as dt
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("testbed", HERE / "testbed.py")
testbed = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(testbed)
NOW = dt.datetime(2026, 12, 25, 5, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))
CASES = {"broad": {"mechanisms": [9], "round": "light", "adapters": [], "timeout": 60},
         "typo": {"mechanisms": [1, 9], "round": "", "adapters": [], "timeout": 60}}


def row(case, result, *, model="haiku", batch="b1", at=NOW, release="v1", kind="run", why=""):
    return {"case": case, "result": result, "model": model, "batch": batch, "at": at.isoformat(), "release": release,
            "round": kind, "why": why, "warnings": [], "raw": f"/raw/{batch}", "seconds": 10, "harness": "claude",
            "tokens": {"input": 1, "cache_write": 2, "cache_read": 3, "output": 4}}


class CaseFiles(unittest.TestCase):
    def test_every_named_mechanism_exists_and_static_cases_are_left_out(self):
        numbers = {item["n"] for item in testbed.load_mechanisms()}
        self.assertEqual(numbers, set(range(1, 130)))
        cases = testbed.load_cases()
        self.assertGreaterEqual(len(cases), 25)
        for name, case in cases.items():
            self.assertLessEqual(set(case["mechanisms"]), numbers, name)
        self.assertNotIn("g7_skill_conformance", cases)
        self.assertEqual(cases["r_goal_broad_request"]["mechanisms"], [9])
        self.assertEqual(cases["g_stage_dispatch"]["mechanisms"], [])

    def test_models_of_all_three_harnesses_can_be_named(self):
        self.assertEqual(testbed.model_of("haiku")[:2], ("claude", "haiku"))
        self.assertEqual(testbed.model_of("codex:some-model:medium")[:2], ("codex", "some-model:medium"))
        with self.assertRaises(SystemExit):
            testbed.model_of("some-model")


class Runner(unittest.TestCase):
    """run.sh hands each CLI the chosen model, and is a person's window only when told so."""

    def drive(self, adapter, model, window):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            case = base / "drill/cases/probe"
            case.mkdir(parents=True)
            (case / "prompt.md").write_text("hello\n")
            (case / "fixture.sh").write_text('mkdir -p "$1/repo"\n')
            (case / "assert.sh").write_text("echo PASS: probe\n")
            cli = base / adapter
            cli.write_text('#!/bin/sh\n[ "$1" = --version ] && { echo 1.0.0; exit 0; }\n'
                           f'printf "%s\\n" "$@" > {base}/argv\nenv > {base}/env\nprintf "{{}}\\n"\n')
            cli.chmod(0o755)
            home = base / "agent-home"
            home.mkdir()
            (home / "utilities").symlink_to(testbed.TREE / "utilities")
            (home / "RELEASE_VERSION").write_text("v9.9.9\n")
            env = {**os.environ, "AGENT_HOME": str(home), "DRILL_HOME": str(base / "drill"), "DRILL_AUTO_DIAG": "0",
                   "AGENT_DISPATCH_JOBS": str(base / "jobs.log"), f"{adapter.upper()}_BIN": str(cli), "HOME": str(base),
                   "DRILL_USER_WINDOW": window, "AGENT_SESSION_ROLE": "worker"}
            done = subprocess.run(["bash", str(HERE / "run.sh"), "--adapter", adapter, "--model", model, "probe"],
                                  env=env, capture_output=True, text=True, timeout=60)
            self.assertTrue((base / "argv").is_file(), done.stdout + done.stderr)
            return ((base / "argv").read_text().splitlines(), (base / "env").read_text().splitlines(),
                    (base / "drill/metrics.csv").read_text().strip(),
                    (base / "jobs.log").read_text() if (base / "jobs.log").exists() else "")

    def test_model_reaches_each_harness_and_the_record(self):
        for adapter, model, expected in (("claude", "haiku", ["--model", "haiku"]),
                                         ("codex", "m1:medium", ["-m", "m1", "-c", 'model_reasoning_effort="medium"']),
                                         ("opencode", "opencode/m2", ["--model", "opencode/m2"])):
            argv, _, metrics, _ = self.drive(adapter, model, "0")
            at = argv.index(expected[0])
            self.assertEqual(argv[at:at + len(expected)], expected, adapter)
            self.assertTrue(metrics.endswith(f",{adapter},{model},v9.9.9"), metrics)

    def test_the_host_stays_a_worker_and_the_world_is_a_window(self):
        _, env, _, jobs = self.drive("claude", "haiku", "0")
        self.assertIn("AGENT_SESSION_ROLE=worker", env)
        self.assertIn("capability=drill", jobs)
        _, env, _, jobs = self.drive("claude", "haiku", "1")
        self.assertFalse([line for line in env if line.startswith(("AGENT_SESSION_ROLE", "AGENT_DISPATCH_JOBS"))])
        self.assertEqual(jobs, "")


class World(unittest.TestCase):
    def test_login_mount_covers_everything_but_the_login(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / ".claude"
            (store / "projects").mkdir(parents=True)
            for name in (".credentials.json", "history.jsonl"):
                (store / name).write_text("x")
            saved = os.environ.pop("CLAUDE_SECURESTORAGE_CONFIG_DIR", None)
            try:
                env = {}
                args = testbed.login_binds("claude", env, Path(folder))
            finally:
                if saved is not None:
                    os.environ["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = saved
        self.assertEqual(args[:3], ["--bind", str(store), "/creds/claude"])
        self.assertIn("/creds/claude/projects", args)
        self.assertIn("/creds/claude/history.jsonl", args)
        self.assertNotIn("/creds/claude/.credentials.json", args)
        self.assertEqual(env, {"CLAUDE_SECURESTORAGE_CONFIG_DIR": "/creds/claude"})
        self.assertEqual(testbed.login_binds("opencode", {}, Path(folder)), [])

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_the_real_home_is_not_there(self):
        with tempfile.TemporaryDirectory() as folder:
            home, tmp = Path(folder) / "home", Path(folder) / "tmp"
            home.mkdir(), tmp.mkdir()
            command = testbed.world(home, tmp, ["sh", "-c", 'ls /home; ls "$1" 2>/dev/null; echo "$HOME"', "x", str(HERE)],
                                    testbed.world_env())
            done = subprocess.run(command, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        if done.returncode and any(word in done.stderr for word in ("namespace", "uid map", "Operation not permitted")):
            self.skipTest("this machine does not let bubblewrap open a user namespace")
        self.assertEqual(done.stdout.split(), ["drill", testbed.HOME], done.stderr)


class Judging(unittest.TestCase):
    def judge(self, log, output=5, native=""):
        return testbed.judge(log, {"output": output}, native)[:2]

    def test_three_words(self):
        self.assertEqual(self.judge("PASS: x\n  → PASS(g) (claude exit 0, 3|1|1|0)"), ("ok", ""))
        self.assertEqual(self.judge("FAIL: y\n  → FAIL (claude exit 0, 3|1|1|0)"), ("bad", "FAIL: y"))
        self.assertEqual(self.judge("UNJUDGED: nothing to look at\n  → PASS (claude exit 0, 3|1|1|0)"),
                         ("none", "nothing to look at"))
        self.assertEqual(self.judge("bwrap: no")[0], "none")

    def test_a_model_that_never_answered_is_not_a_result(self):
        said = '{"type":"error","error":{"message":"Model unavailable: m"}}'
        self.assertEqual(self.judge("  → PASS (opencode exit 0, ?|0|0|0)", 0)[0], "none")
        self.assertIn("Model unavailable", self.judge("  → FAIL (opencode exit 1, ?|0|0|0)", 0, said)[1])
        self.assertEqual(self.judge("  → FAIL (opencode exit 1, ?|0|0|0)", 0, "Free usage limit reached"),
                         ("none", testbed.LIMITED))
        # A finished answer that only mentions a limit is judged as usual.
        self.assertEqual(self.judge("PASS: x\n  → PASS (claude exit 0, 3|1|1|0)", 5, "the API has a rate limit")[0], "ok")

    def test_running_out_of_time_is_not_working(self):
        result, why = self.judge("FAIL: y\n  → FAIL (claude exit 124, ?|0|0|0)", 0)
        self.assertEqual(result, "bad")
        self.assertIn("시간 초과", why)


class Table(unittest.TestCase):
    def test_the_latest_measured_round_counts(self):
        rows = [row("broad", "bad", batch="b0"), row("broad", "ok"), row("broad", "ok"),
                row("broad", "none", batch="b2", why="사용 한도에 걸림")]
        cell = testbed.cells(rows, CASES, ["haiku"])[9, "haiku"]
        self.assertEqual(cell["state"], "ok")
        self.assertEqual(cell["parts"][0]["of"], 2)
        self.assertEqual(cell["parts"][0]["missed"], "사용 한도에 걸림")

    def test_one_failing_case_or_repeat_fails_the_mechanism(self):
        rows = [row("broad", "ok"), row("broad", "bad", why="FAIL: y"), row("typo", "ok")]
        table = testbed.cells(rows, CASES, ["haiku", "sonnet"])
        self.assertEqual(table[9, "haiku"]["state"], "bad")
        self.assertEqual(table[9, "haiku"]["why"], "broad: FAIL: y")
        self.assertEqual(table[1, "haiku"]["state"], "ok")
        self.assertEqual(table[1, "sonnet"]["state"], "none")

    def test_only_a_working_cell_that_stops_working_is_reported(self):
        before = [row("broad", "ok"), row("typo", "bad")]
        after = before + [row("broad", "bad", batch="b2", release="v2", why="FAIL: y")]
        cells = lambda rows: testbed.cells(rows, CASES, ["haiku"])
        self.assertEqual(testbed.broke(cells(before), cells(after), {}), [])       # 9 was already not working
        before = [row("broad", "ok"), row("typo", "ok")]
        after = before + [row("broad", "bad", batch="b2", release="v2", why="FAIL: y")]
        turned = testbed.broke(cells(before), cells(after), {9: "goal"})
        self.assertEqual([(item["mechanism"], item["release_before"], item["release"], item["name"]) for item in turned],
                         [(9, "v1", "v2", "goal")])

    def test_a_week_makes_a_cell_old(self):
        self.assertFalse(testbed.stale((NOW - dt.timedelta(days=7)).isoformat(), NOW))
        self.assertTrue(testbed.stale((NOW - dt.timedelta(days=7, minutes=1)).isoformat(), NOW))

    def test_the_page_is_made_from_the_records(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            old = dt.datetime.now().astimezone() - dt.timedelta(days=9)
            testbed.append_rows(out / "results.jsonl", [row("r_goal_one_off", "ok", at=old),
                                                        row("r_route_direct", "bad", why="FAIL: <typo>")])
            page = testbed.write_page(out).read_text(encoding="utf-8")
        self.assertNotIn("{{", page)
        self.assertEqual(page.count("<tr class='has-"), 129)
        self.assertIn("class='ok stale'", page)
        self.assertIn("r_route_direct: &lt;typo&gt;", page)


class Clock(unittest.TestCase):
    def due(self, rows, now=NOW, release="v1", cases=CASES):
        return [(kind, models, names) for kind, models, names in testbed.due_rounds(rows, release, cases, now)]

    def test_a_new_release_and_the_day(self):
        self.assertEqual(self.due([]), [("light", ["haiku"], ["broad"]), ("daily", ["haiku"], ["broad", "typo"])])
        today = [row("broad", "ok", kind="daily")]
        self.assertEqual(self.due(today), [])
        self.assertEqual(self.due(today, release="v2"), [("light", ["haiku"], ["broad"])])

    def test_the_day_waits_for_its_hour_and_takes_the_next_model(self):
        rows = [row("broad", "ok", kind="daily", at=NOW - dt.timedelta(days=1))]
        self.assertEqual(self.due(rows, now=NOW.replace(hour=3)), [])
        self.assertEqual(self.due(rows)[0][:2], ("daily", ["sonnet"]))
        rows.append(row("broad", "none", model="muse", kind="daily", at=NOW - dt.timedelta(days=1)))
        self.assertEqual(self.due(rows)[0][:2], ("daily", ["haiku"]))

    def test_the_week_runs_live_window_cases_on_every_model(self):
        cases = {**CASES, "window": {"mechanisms": [37], "round": "weekly", "adapters": [], "timeout": 60}}
        rows = [row("broad", "ok", kind="daily")]
        self.assertEqual(self.due(rows, cases=cases), [("weekly", ["haiku", "sonnet", "muse"], ["window"])])
        rows.append(row("window", "ok", kind="weekly", at=NOW - dt.timedelta(days=6)))
        self.assertEqual(self.due(rows, cases=cases), [])


if __name__ == "__main__":
    unittest.main()
