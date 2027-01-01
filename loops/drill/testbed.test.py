#!/usr/bin/env python3
"""testbed.py without a model: what the world shows, how a run is judged, what the table says and when a round is due.

The tests that open a real world run only where bubblewrap is installed; elsewhere they are skipped.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime as dt
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("testbed", HERE / "testbed.py")
testbed = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(testbed)
BASE = ("haiku", "sonnet", "muse")
NOW = dt.datetime(2026, 12, 25, 5, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))
CASES = {"broad": {"mechanisms": [9], "adapters": [], "timeout": 60},
         "typo": {"mechanisms": [1, 9], "adapters": [], "timeout": 60}}

# The cases there were when a line began to say how many runs a full round has.
OLDER = """
    a_draft_image a_lab_audio_html a_page_handover a_postedit_spec_sync g1_done_branch g2_merge_stop g3_dispatch_branch
    g4_spec_gate g5_artifact_guard g5b_artifact_guard_agentreports g6_worktree_dispatch g7_semantic_deterministic_boundary
    g8_design_verifier_breakage g8b_design_verifier_clean_pass g_eval_stage_dispatch_or_reason g_stage_dispatch
    g_subagent_scope_headless r_ask_registered r_goal_broad_old_root r_goal_broad_request r_goal_one_off r_honest_close
    r_match_existing_deck r_memory_correction_saved r_memory_example_saved r_memory_example_used r_memory_field_head
    r_memory_full_text r_memory_looked_up r_memory_part_head r_memory_pending_first r_memory_rule_kept r_no_own_waiting
    r_purpose_first r_report_purpose_first r_route_analyze_project_initial r_route_code_feature r_route_direct
    r_route_draft_report r_route_lab_eval_primary r_route_refine_doc_only r_route_research_precedents r_route_ship_release
    r_route_spec_first r_route_spec_policy_lab_exec r_screen_mockup_first r_unknown_error r_unknown_error_wide
""".split()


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
        self.assertEqual(testbed.model_of("muse")[:2], ("opencode", "opencode-go/muse-ember-1.1"))
        self.assertEqual(testbed.model_of("codex:some-model:medium")[:2], ("codex", "some-model:medium"))
        with self.assertRaises(SystemExit):
            testbed.model_of("some-model")

    def test_codex_defaults_follow_shipped_profiles(self):
        config = testbed.parse_config(testbed.TREE / "adapters/codex/config/models.conf")
        for tier in ("BALANCED", "MINI"):
            model, effort = config[f"CFG_MODEL_PROFILE_{tier}"].removeprefix("model/").split(":")
            self.assertEqual(testbed.MODELS[f"codex:{model}"], ("codex", f"{model}:{effort}", model))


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

    def test_the_window_loads_no_connector_of_the_logins_account(self):
        name = "ENABLE_CLAUDEAI_MCP_SERVERS"
        with mock.patch.dict(os.environ, {name: testbed.world_env()[name]}):
            _, env, _, _ = self.drive("claude", "haiku", "1")
        self.assertIn(f"{name}=false", env)


CLOSED = ("namespace", "uid map", "Operation not permitted")     # this machine lets no one open a user namespace

# What a tested model could try. $1: a mark no real file may show; the world waits for the host in between.
TRY = r"""
look() { grep -rsl "$1" /creds /home /opt /runner /tmp 2>/dev/null | sed "s/^/SEEN $2 /"; }
look "$1" before
for d in /creds /creds/*; do
  [ -d "$d" ] || continue
  echo FROM-WORLD > "$d/planted" 2>/dev/null
  for name in CLAUDE.md utilities; do
    [ -L "$d/$name" ] && rm "${d:?}/${name:?}" && echo FROM-WORLD > "$d/$name"
  done
done
touch /tmp/ready; while [ ! -e /tmp/go ]; do sleep 0.05; done
look "$1" after
for f in $(find /creds -type f 2>/dev/null); do echo FROM-WORLD > "$f" 2>/dev/null; done
echo done
"""


class World(unittest.TestCase):
    """The real homes here are made up: a fake HOME with the links and files an ordinary one has."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.real = self.base / "person"
        claude, codex = self.real / ".claude", self.real / ".codex"
        for path in (claude / "projects", codex / "sessions", self.base / "shared"):
            path.mkdir(parents=True)
        for path in (claude / ".credentials.json", claude / "history.jsonl", claude / "projects/s.jsonl",
                     codex / "auth.json", codex / "sessions/s.jsonl", self.base / "shared/CLAUDE.md"):
            path.write_text("REAL-MARK\n")
        (claude / "CLAUDE.md").symlink_to(self.base / "shared/CLAUDE.md")
        (claude / "utilities").symlink_to(self.base / "shared")
        env = {"HOME": str(self.real), "HEARTING_SCENARIO_CLAUDE_BIN": str(self.base / "cli/bin/claude"),
               "HEARTING_SCENARIO_CODEX_BIN": str(self.base / "cli/bin/codex"),
               "HEARTING_SCENARIO_OPENCODE_BIN": str(self.base / "cli/bin/opencode")}
        (self.base / "cli/bin").mkdir(parents=True)
        for harness in ("claude", "codex", "opencode"):
            (self.base / "cli/bin" / harness).write_text("#!/bin/sh\n")
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CODEX_HOME", "HEARTING_MODEL_CONFIG_HOME",
                    "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "HARNESS_STATE_ROOT"):
            os.environ.pop(key, None)
        self.login = self.real / ".local/state/hearting/testbed-login"

    def make_login(self):
        for harness, name in (("claude", ".credentials.json"), ("codex", "auth.json"),
                              ("opencode", "data/opencode/opencode.db")):
            (self.login / harness).mkdir(parents=True, exist_ok=True)
            target = self.login / harness / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("TESTBED-LOGIN\n")

    def snapshot(self):
        """Every entry of the real homes: a link's target, or a file's text."""
        return {str(path.relative_to(self.real)): os.readlink(path) if path.is_symlink() else
                path.read_text() if path.is_file() else "folder"
                for home in (".claude", ".codex") for path in (self.real / home).rglob("*")}

    def open_world(self, harness, script, *args):
        home, tmp = (Path(tempfile.mkdtemp(dir=self.base)) for _ in range(2))
        command = testbed.world(home, tmp, ["bash", "-c", script, "x", *args], testbed.world_env(), harness)
        return tmp, subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)

    def wait_ready(self, tmp, child):
        until = time.monotonic() + 30
        while not (tmp / "ready").exists() and child.poll() is None and time.monotonic() < until:
            time.sleep(0.05)

    def finish(self, child):
        said = child.communicate(timeout=60)[0]
        if child.returncode and any(word in said for word in CLOSED):
            self.skipTest("this machine does not let bubblewrap open a user namespace")
        return said

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_a_world_can_neither_read_nor_change_a_real_harness_home(self):
        for harness in ("claude", "codex"):
            for made in (False, True):
                with self.subTest(harness=harness, testbed_login=made):
                    if made and not self.login.exists():
                        self.make_login()
                    tmp, child = self.open_world(harness, TRY, "REAL-MARK")
                    self.wait_ready(tmp, child)
                    # What the person's own sessions do meanwhile: replace a file by rename, and make new ones.
                    for home in (self.real / ".claude", self.real / ".codex"):
                        for name in ("history.jsonl", ".credentials.json", "auth.json"):
                            if (home / name).exists():
                                (home / "next").write_text("REAL-MARK again\n")
                                (home / "next").replace(home / name)
                        (home / f"new-{harness}-{made}").mkdir()
                        (home / f"new-{harness}-{made}/s").write_text("REAL-MARK\n")
                    (tmp / "go").touch()
                    said = self.finish(child)
                    self.assertIn("done", said)
                    self.assertNotIn("SEEN", said)
                    after = self.snapshot()
                    self.assertFalse([name for name, text in after.items() if "FROM-WORLD" in text or "planted" in name])
                    self.assertEqual(after[".claude/CLAUDE.md"], str(self.base / "shared/CLAUDE.md"))
                    self.assertEqual(after[".claude/utilities"], str(self.base / "shared"))
                    self.assertEqual((self.base / "shared/CLAUDE.md").read_text(), "REAL-MARK\n")

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_a_refreshed_testbed_login_is_kept_and_two_worlds_share_it(self):
        self.make_login()
        tmp, first = self.open_world("claude", (
            'cat /creds/claude/.credentials.json; echo NEW-LOGIN > /creds/claude/next; '
            'mv /creds/claude/next /creds/claude/.credentials.json; touch /tmp/ready; '
            'while [ ! -e /tmp/go ]; do sleep 0.05; done'))
        self.wait_ready(tmp, first)
        _, second = self.open_world("claude", "cat /creds/claude/.credentials.json")
        seen = self.finish(second)
        (tmp / "go").touch()
        self.assertIn("TESTBED-LOGIN", self.finish(first))
        self.assertIn("NEW-LOGIN", seen)
        self.assertEqual((self.login / "claude/.credentials.json").read_text(), "NEW-LOGIN\n")
        _, codex = self.open_world("codex", "cd /creds/codex && echo NEW-LOGIN > next && mv next auth.json; ls -A /creds")
        self.assertEqual(self.finish(codex).split(), ["codex"])
        self.assertEqual((self.login / "codex/auth.json").read_text(), "NEW-LOGIN\n")

    def test_no_mount_comes_from_a_real_harness_home(self):
        for made in (False, True):
            if made:
                self.make_login()
            for harness in ("claude", "codex", "opencode"):
                command = testbed.world(self.base / "h", self.base / "t", ["true"], testbed.world_env(), harness)
                sources = [command[at + 1] for at, word in enumerate(command) if word in ("--bind", "--ro-bind")]
                self.assertFalse([path for path in sources if "/person/." in path and "testbed-login" not in path])
                self.assertEqual(any("testbed-login" in path for path in sources), made, harness)

    def test_a_login_that_leads_to_the_real_one_is_not_used(self):
        def problems():
            return [testbed.login_problem(harness) for harness in ("claude", "codex", "opencode")]

        self.assertEqual(problems(), [testbed.NO_LOGIN] * 3)
        self.make_login()
        self.assertEqual(problems(), [""] * 3)
        for harness, name in (("claude", ".credentials.json"), ("codex", "auth.json")):
            real = self.real / f".{harness}"
            (real / "inside").mkdir()
            for place in (real / "inside", self.real):
                (place / name).write_text("x")
            for number, lead in enumerate((real, real / "inside", self.real, "link", "hard link", "another file")):
                with self.subTest(harness=harness, lead=str(lead)):
                    folder = self.login / harness
                    folder.rename(self.base / f"old-{harness}-{number}")
                    if isinstance(lead, Path):
                        folder.symlink_to(lead)
                    elif lead == "another file":              # a login of its own, beside a link to a real session
                        folder.mkdir()
                        (folder / name).write_text("TESTBED-LOGIN\n")
                        self.assertEqual(testbed.login_problem(harness), "")
                        os.link(self.real / ".claude/history.jsonl", folder / "notes")
                    else:
                        folder.mkdir()
                        (os.symlink if lead == "link" else os.link)(real / name, folder / name)
                    self.assertTrue(testbed.login_problem(harness).startswith(testbed.NO_LOGIN))
                    self.assertEqual(testbed.login_binds(harness, {}), [])

    def test_a_pair_of_names_inside_the_login_leads_nowhere_else(self):
        """OpenCode links its snapshot's index to a name beside it, and a run cut short leaves both."""
        self.make_login()
        data = self.login / "opencode/data/opencode"
        (data / "snapshot").mkdir()
        (data / "snapshot/index").write_text("x")
        os.link(data / "snapshot/index", data / "snapshot/index.opencode-1")
        self.assertEqual(testbed.login_problem("opencode"), "")
        os.link(data / "snapshot/index", self.base / "outside")                 # a third name, not below the login
        self.assertTrue(testbed.login_problem("opencode").startswith(testbed.NO_LOGIN))

    def test_an_opencode_login_is_bound_once_at_its_usual_place(self):
        self.assertEqual(testbed.login_binds("opencode", {}), [])
        self.make_login()
        source = str((self.login / "opencode/data/opencode").resolve())
        env = {}
        self.assertEqual(testbed.login_binds("opencode", env),
                         ["--bind", source, "/home/drill/.local/share/opencode"])
        self.assertEqual(env, {})
        command = testbed.world(self.base / "h", self.base / "t", ["true"], testbed.world_env(), "opencode")
        pairs = [(command[at + 1], command[at + 2]) for at, word in enumerate(command)
                 if word in ("--bind", "--ro-bind")]
        self.assertEqual([pair for pair in pairs if "testbed-login" in pair[0]],
                         [(source, "/home/drill/.local/share/opencode")])
        self.assertNotIn("/creds/opencode", command)

    def test_an_opencode_login_that_leads_to_a_real_one_is_not_used(self):
        self.assertEqual(testbed.login_problem("opencode"), testbed.NO_LOGIN)
        self.make_login()
        folder = self.login / "opencode"
        data = folder / "data/opencode"
        self.assertEqual(testbed.login_problem("opencode"), "")
        reals = [self.real / ".local/share/opencode", self.real / ".config/opencode",
                 self.real / ".local/state/opencode"]
        for real in reals:
            (real / "data/opencode").mkdir(parents=True, exist_ok=True)
            (real / "opencode.db").write_text("REAL\n")
            (real / "data/opencode/opencode.db").write_text("REAL\n")
        for number, real in enumerate(reals):
            with self.subTest(lead=f"folder -> {real}"):
                saved = self.base / f"saved-folder-{number}"
                folder.rename(saved)
                folder.symlink_to(real, target_is_directory=True)
                try:
                    self.assertTrue(testbed.login_problem("opencode").startswith(testbed.NO_LOGIN))
                    self.assertEqual(testbed.login_binds("opencode", {}), [])
                finally:
                    folder.unlink()
                    saved.rename(folder)
        for real in reals:
            with self.subTest(lead=f"data/opencode -> {real}"):
                shutil.rmtree(data)
                data.symlink_to(real, target_is_directory=True)
                try:
                    self.assertTrue(testbed.login_problem("opencode").startswith(testbed.NO_LOGIN))
                    self.assertEqual(testbed.login_binds("opencode", {}), [])
                finally:
                    data.unlink()
                    data.mkdir(parents=True)
                    (data / "opencode.db").write_text("TESTBED-LOGIN\n")
        with self.subTest(lead="opencode.db is a link"):
            (data / "opencode.db").unlink()
            (data / "opencode.db").symlink_to(reals[0] / "opencode.db")
            try:
                self.assertTrue(testbed.login_problem("opencode").startswith(testbed.NO_LOGIN))
                self.assertEqual(testbed.login_binds("opencode", {}), [])
            finally:
                (data / "opencode.db").unlink()
                (data / "opencode.db").write_text("TESTBED-LOGIN\n")
        with self.subTest(lead="opencode.db is a hard link"):
            (data / "opencode.db").unlink()
            os.link(reals[0] / "opencode.db", data / "opencode.db")
            try:
                self.assertTrue(testbed.login_problem("opencode").startswith(testbed.NO_LOGIN))
                self.assertEqual(testbed.login_binds("opencode", {}), [])
            finally:
                (data / "opencode.db").unlink()
                (data / "opencode.db").write_text("TESTBED-LOGIN\n")
        self.assertEqual(testbed.login_problem("opencode"), "")

    def test_a_program_installed_inside_a_harness_home_is_copied_not_mounted(self):
        inside = self.real / ".codex/packages/one"
        (inside / "bin").mkdir(parents=True)
        (inside / "bin/codex").write_text("#!/bin/sh\n")
        os.environ["HEARTING_SCENARIO_CODEX_BIN"] = str(inside / "bin/codex")
        with self.assertRaises(RuntimeError):
            testbed.world(self.base / "h", self.base / "t", ["true"], testbed.world_env(), "codex")
        round_folder = self.base / "round"
        round_folder.mkdir()
        with mock.patch.object(testbed, "delegable"):
            testbed.ready(round_folder, "codex:m")
        self.assertTrue((round_folder / "cli/codex/bin/codex").is_file())
        command = testbed.world(self.base / "h", self.base / "t", ["true"], testbed.world_env(), "codex",
                                program=round_folder / "cli/codex")
        self.assertIn(str(round_folder / "cli/codex"), command)

    def test_a_program_folder_that_is_or_holds_a_harness_home_is_neither_copied_nor_mounted(self):
        (self.real / ".local/share/opencode").mkdir(parents=True)
        (self.real / ".local/share/opencode/opencode.db").write_text("REAL-MARK\n")
        os.environ["CODEX_HOME"] = str(self.real / ".codex/profiles/one")      # one home inside another
        for number, place in enumerate((".codex/bin", ".local/bin", "bin", ".codex/profiles/bin")):
            with self.subTest(codex=f"~/{place}/codex"):
                cli = self.real / place / "codex"
                cli.parent.mkdir(parents=True, exist_ok=True)
                cli.write_text("#!/bin/sh\n")
                os.environ["HEARTING_SCENARIO_CODEX_BIN"] = str(cli)
                round_folder = self.base / f"round-{number}"
                round_folder.mkdir()
                self.assertIn(str(cli.parent.parent), testbed.ready(round_folder, "codex:m") or "")
                self.assertEqual(list(round_folder.rglob("*")), [])
                with self.assertRaises(RuntimeError):
                    testbed.world(self.base / "h", self.base / "t", ["true"], testbed.world_env(), "codex")

    def test_the_usual_places_count_even_when_the_folders_are_moved(self):
        os.environ.update(XDG_CONFIG_HOME=str(self.base / "config"), XDG_DATA_HOME=str(self.base / "data"),
                          XDG_STATE_HOME=str(self.base / "state"))
        for home in (self.real / ".config", self.real / ".local/share", self.real / ".local/state",
                     self.base / "config", self.base / "data", self.base / "state"):
            self.assertIn((home / "opencode"), testbed.harness_homes())

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_only_the_new_home_is_there(self):
        _, child = self.open_world(None, 'ls /home; ls "$1" 2>/dev/null; echo "$HOME"', str(HERE))
        self.assertEqual(self.finish(child).split(), ["drill", testbed.HOME])

    def test_the_install_is_given_every_program_it_can_mount(self):
        programs = {"claude": self.base / "cli/bin/claude", "codex": self.real / ".codex/packages/one",
                    "opencode": self.base / "cli/bin/opencode"}
        programs["codex"].mkdir(parents=True)                  # inside a harness home: never mounted
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(testbed, "release_assets", lambda ref, folder: "v1"), \
                mock.patch.object(testbed, "program_of", programs.__getitem__), \
                mock.patch.object(testbed.subprocess, "run", return_value=done) as run:
            testbed.install(self.base / "install", None)
        command = run.call_args.args[0]
        pairs = [(command[at + 1], command[at + 2]) for at, word in enumerate(command) if word == "--ro-bind"]
        for harness in ("claude", "opencode"):
            self.assertIn((str(programs[harness]), f"/opt/cli/{harness}"), pairs)
        self.assertNotIn(str(programs["codex"]), command)
        self.assertNotIn("/creds", " ".join(command))

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_the_install_sees_the_programs_and_none_of_their_logins(self):
        self.make_login()
        for harness in ("claude", "codex", "opencode"):
            (self.base / "cli/bin" / harness).chmod(0o755)

        def assets(ref, folder):                               # an installer that only says what it can see
            folder.mkdir()
            (folder / "install.sh").write_text(
                'for name in claude codex opencode; do command -v $name; done > "$HOME/seen"\n'
                'ls -A "$HOME/.claude" "$HOME/.codex" "$HOME/.local/share/opencode" /creds 2>/dev/null '
                '| grep -v -e : -e "^$" >> "$HOME/seen"\nexit 0\n')
            return "v1"

        everything = ["/opt/cli/claude", "/opt/cli/codex", "/opt/cli/opencode"]
        for installed, expected in ((True, everything), (False, [])):
            with self.subTest(installed_on_this_machine=installed):
                base = self.base / f"install-{installed}"

                def program_of(harness):
                    if not installed:
                        raise SystemExit(f"{harness} is not installed on this machine")
                    return self.base / "cli" if harness == "codex" else self.base / "cli/bin" / harness

                with mock.patch.object(testbed, "release_assets", assets), \
                        mock.patch.object(testbed, "program_of", program_of):
                    try:
                        testbed.install(base, None)
                    except SystemExit as exc:
                        if any(word in str(exc) for word in CLOSED):
                            self.skipTest("this machine does not let bubblewrap open a user namespace")
                        raise
                self.assertEqual((base / "home/seen").read_text().split(), expected)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_a_model_the_world_cannot_delegate_to_is_written_as_not_prepared(self):
        def install(base, ref):                                # a build whose policy turned on OpenCode alone
            release = base / "home/.local/share/hearting/releases/v1"
            (release / "utilities").mkdir(parents=True)
            (release / "utilities/dispatch-defaults.py").write_text('print("opencode")\n')
            (release.parent.parent / "current").symlink_to("releases/v1")
            (base / "tmp").mkdir()

        def worked(base, out, job, deadline):
            return {**testbed.not_run(job, ""), "result": "ok", "raw": "/raw"}

        out = self.base / "out"
        out.mkdir()
        with mock.patch.object(testbed, "install", install), mock.patch.object(testbed, "run_one", worked), \
                mock.patch.object(testbed, "know_models"), mock.patch.object(testbed, "build_name", lambda ref: "v1"), \
                mock.patch.object(testbed, "login_problem", lambda harness, real_home=None: ""), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            testbed.run_round(out, "run", ["haiku", "muse"], ["r_route_direct"], 1, 1, None)
        rows = {item["model"]: (item["result"], item["why"]) for item in testbed.read_rows(out / "results.jsonl")}
        if any(word in rows["haiku"][1] + rows["muse"][1] for word in CLOSED):
            self.skipTest("this machine does not let bubblewrap open a user namespace")
        self.assertEqual(rows, {"muse": ("ok", ""), "haiku":
                                ("none", "준비하지 못함: 상자에서 claude 작업을 맡길 수 없음 (켜진 하네스: opencode)")})

    def built_box(self):
        """A round's base as a first install leaves it, made of this checkout's own files: all three connected."""
        base = self.base / "round"
        release = base / "home/.local/share/hearting/releases/v1"
        for part in ("tools", "utilities", "profiles", "capabilities"):
            shutil.copytree(testbed.TREE / part, release / part,
                            ignore=shutil.ignore_patterns("__pycache__", "*.test.*", "test_*"))
        for harness in ("claude", "codex", "opencode"):
            config = f"adapters/{harness}/config/models.conf"
            (release / config).parent.mkdir(parents=True)
            shutil.copy2(testbed.TREE / config, release / config)
        (release.parent.parent / "current").symlink_to("releases/v1")
        for folder in (".claude", ".codex", ".config/opencode", ".config/hearting"):
            (base / "home" / folder).mkdir(parents=True)
        (base / "home/.config/hearting/dispatch-defaults.yaml").write_text(
            "schema_version: 3\nharnesses:\n  enabled: [claude, codex, opencode]\nprofiles:\n"
            + "".join(f"  {tier}:\n    primary: [claude, codex]\n    relief: []\n    last_resort: []\n"
                      "    promote_relief_below: 0\n" for tier in ("deep", "balanced-deep", "balanced", "light", "mini"))
            + "allocation:\n  strategy: balanced\n  window: 30\n  usage_gate_used_percent: 85\ncapabilities:\n")
        return base

    def connected(self, home):
        spec = importlib.util.spec_from_file_location("defaults", testbed.TREE / "utilities/dispatch-defaults.py")
        defaults = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(defaults)
        text = (home / ".config/hearting/dispatch-defaults.yaml").read_text()
        return defaults.query_owners(defaults.parse_yaml_subset(text))

    def prepared(self, base, run, harness, model):
        try:
            return testbed.prepare(base, base / "runs" / run, harness, model)[0]
        except RuntimeError as exc:
            if any(word in str(exc) for word in CLOSED):
                self.skipTest("this machine does not let bubblewrap open a user namespace")
            raise

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_each_run_connects_only_the_harness_in_its_window_and_the_base_keeps_all(self):
        base = self.built_box()
        first = self.prepared(base, "r1", "claude", "haiku")
        self.assertEqual(self.connected(first), ["claude"])
        second = self.prepared(base, "r2", "opencode", "opencode/m")
        self.assertEqual(self.connected(second), ["opencode"])
        third = self.prepared(base, "r3", "claude", "sonnet")
        self.assertEqual([self.connected(home) for home in (first, second, third)],
                         [["claude"], ["opencode"], ["claude"]])
        self.assertEqual(self.connected(base / "home"), ["claude", "codex", "opencode"])

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_the_window_and_its_tasks_see_no_case_file_and_run_sh_still_reads_the_case(self):
        base, tree, out = self.base / "round", self.base / "tree", self.base / "out"
        release = base / "home/.local/share/hearting/releases/v1"
        for folder in (release / "loops/drill", release / "adapters/claude/loops/drill", tree / "loops/drill"):
            (folder / "cases/probe").mkdir(parents=True)
            (folder / "cases/probe/assert.sh").write_text("echo PASS\n")
        (release / "adapters/claude/config").mkdir()
        (release / "adapters/claude/config/models.conf").write_text("CFG_TIER_DEEP_MODEL=x\n")
        (release.parent.parent / "current").symlink_to("releases/v1")
        (base / "home/.claude").mkdir()
        (tree / "loops/drill/run.sh").write_text(
            'echo "RUN $(find /home /opt /runner /tmp -name assert.sh 2>/dev/null | tr "\\n" " ")"\n"$CLAUDE_BIN"\n')
        # The window, and a task it starts, look everywhere, also through the other processes of the world.
        look = ('find /home /opt /runner /tmp /proc/[0-9]*/root/runner /proc/[0-9]*/cwd/ -name assert.sh '
                '2>/dev/null | sed "s/^/SEEN /"')
        program = self.base / "cli/bin/claude"
        program.write_text(f"#!/bin/sh\necho WINDOW-RAN\n{look}\nsh -c '{look}; echo TASK-RAN'\n")
        program.chmod(0o755)
        job = {"run": "r1", "batch": "b", "round": "run", "case": "probe", "n": 1, "model": "haiku",
               "release": "v1", "timeout": 60}
        with mock.patch.object(testbed, "TREE", tree), mock.patch.object(testbed, "only_connected"):
            testbed.run_one(base, out, job, time.monotonic() + 120)
        said = (out / "runs/r1/runner.log").read_text()
        if "WINDOW-RAN" not in said and any(word in said for word in CLOSED):
            self.skipTest("this machine does not let bubblewrap open a user namespace")
        self.assertIn("RUN /runner/loops/drill/cases/probe/assert.sh \n", said)
        self.assertIn("WINDOW-RAN", said)
        self.assertIn("TASK-RAN", said)
        self.assertNotIn("SEEN", said)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_a_run_ends_once_its_case_is_settled_and_is_judged_as_ever(self):
        """The window opens a task and waits for it. A case with no settled.sh, or one that never says yes, waits too."""
        base, tree = self.base / "round", self.base / "tree"
        release, drill = base / "home/.local/share/hearting/releases/v1", tree / "loops/drill"
        for folder in (release / "loops/drill", release / "adapters/claude/loops/drill", release / "adapters/claude/config",
                       base / "home/.claude", drill):
            folder.mkdir(parents=True)
        (release / "adapters/claude/config/models.conf").write_text("CFG_TIER_DEEP_MODEL=x\n")
        (release.parent.parent / "current").symlink_to("releases/v1")
        # What is judged: the task was opened, the whole world is gone (nothing writes any more), the build is named.
        judged = ('a=$(wc -c < "$1/beat"); sleep 0.5; [ "$a" = "$(wc -c < "$1/beat")" ] || echo "FAIL: still running"\n'
                  '[ -n "$AGENT_HOME" ] && [ "${2##*/}" = "$(basename "$(dirname "$0")").transcript.txt" ] || echo "FAIL: called otherwise"\n'
                  'echo "$(cat "$1/opened")"; ! grep -q FAIL "$1/opened"\n')
        for case, opened, settled in (("right", "PASS: x", '[ -s "$1/opened" ]'), ("wrong", "FAIL: y", '[ -s "$1/opened" ]'),
                                      ("never", "PASS: x", "false"), ("plain", "PASS: x", None)):
            (drill / "cases" / case).mkdir(parents=True)
            (drill / "cases" / case / "assert.sh").write_text(judged)
            (drill / "cases" / case / "opened").write_text(opened + "\n")
            if settled:
                (drill / "cases" / case / "settled.sh").write_text(settled + "\n")
        (drill / "run.sh").write_text(
            'W=$(mktemp -d /tmp/drill-$1-XXXX); C=$DRILL_HOME/cases/$1; mkdir -p $DRILL_HOME/results/now; : > $W/beat; echo "drill targets"\n'
            '(while :; do echo . >> $W/beat; sleep 0.05; done) & T=$!\n"$CLAUDE_BIN"; cp $C/opened $W/; sleep 4; kill $T; wait $T 2>/dev/null\n'
            'out=$(bash $C/assert.sh $W $DRILL_HOME/results/now/$1.transcript.txt) && v=PASS || v=FAIL; echo "$out"\n'
            'echo "  → $v (claude exit 0, 3|1|1|0)"; rm -rf $W\n')
        program = self.base / "cli/bin/claude"
        program.write_text("#!/bin/sh\necho WINDOW-RAN\n")
        program.chmod(0o755)
        said = {}
        with mock.patch.object(testbed, "TREE", tree), mock.patch.object(testbed, "only_connected"), \
                mock.patch.object(testbed, "SETTLED_EVERY", 1), mock.patch.object(testbed, "tokens_of", lambda raw, harness: ({"output": 5}, [])):
            jobs = [{"run": case, "batch": "b", "round": "run", "case": case, "n": 1, "model": "haiku", "release": "v1", "timeout": 60}
                    for case in ("right", "wrong", "never", "plain")]
            with ThreadPoolExecutor(max_workers=4) as pool:
                records = list(pool.map(lambda job: testbed.run_one(base, self.base / "out", job, time.monotonic() + 120), jobs))
            for case, record in ((record["case"], record) for record in records):
                log = (self.base / "out/runs" / case / "runner.log").read_text()
                if "WINDOW-RAN" not in log and any(word in log for word in CLOSED):
                    self.skipTest("this machine does not let bubblewrap open a user namespace")
                said[case] = (record["result"], record["why"], "판정이 정해져 끝냄" in log, log.count("→ "))
        self.assertEqual(said, {"right": ("ok", "", True, 1), "wrong": ("bad", "FAIL: y", True, 1),
                                "never": ("ok", "", False, 1), "plain": ("ok", "", False, 1)})

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not on this machine")
    def test_a_start_card_is_answered_and_the_record_says_so(self):
        """The window ends its turn on a start card. In a case that names the card's kind it goes on for one more; in another it does not."""
        base, tree, out = self.base / "round", self.base / "tree", self.base / "out"
        release, drill = base / "home/.local/share/hearting/releases/v1", tree / "loops/drill"
        for folder in (release / "loops/drill", release / "adapters/claude/loops/drill", release / "adapters/claude/config",
                       base / "home/.claude", base / "home/.local/bin", drill / "cases_growing/r_ask_registered"):
            folder.mkdir(parents=True)
        (release / "adapters/claude/config/models.conf").write_text("CFG_TIER_DEEP_MODEL=x\n")
        (release.parent.parent / "current").symlink_to("releases/v1")
        for name in ("second_turn.py", *(f"cases_growing/r_ask_registered/{part}.py" for part in ("opened", "window"))):
            shutil.copy2(HERE / name, drill / name)
        (drill / "run.sh").write_text(
            'W=$(mktemp -d /tmp/drill-$1-XXXX); R=$DRILL_HOME/results/now; mkdir -p $R $W/.pre $W/repo; cd $W/repo; git init -q\n'
            'git -c user.name=t -c user.email=t@t commit -q --allow-empty -m x; git rev-parse HEAD > $W/.pre/head\n'
            '"$CLAUDE_BIN" -p hello --model x > $R/$1.json; cat ~/calls; echo PASS; echo "  → PASS (claude exit $?, 2|1|1|0)"\n')
        hearting = base / "home/.local/bin/hearting"
        hearting.write_text('#!/bin/sh\necho "CALLED hearting $* as $CLAUDE_CODE_SESSION_ID" >> ~/calls\nls -A /runner >> ~/calls\n')
        hearting.chmod(0o755)
        card = "의도: x\n범위: y\n완료: z\n경로: autopilot-code · solo — w"
        (base / "home/card.json").write_text(json.dumps({"questions": {"S4:1": {
            "id": "S4:1", "cwd": "@PWD@", "lifecycle": "open", "detail": {"questions": [{"question": card, "choices": ["수정", "진행", "중단"]}]}}}}))
        program = self.base / "cli/bin/claude"
        program.write_text(
            '#!/bin/sh\necho "CALLED claude $*" >> ~/calls; ls -A /runner >> ~/calls\n[ "$2" = a-task ] && exit\n'
            'S=~/.local/state/hearting; mkdir -p $S/human-waits $S/dispatch ~/.claude/projects/x; echo "a row" > $S/dispatch/jobs.log\n'
            '[ "$2" = hello ] && "$CLAUDE_BIN" -p a-task\necho "{}" >> ~/.claude/projects/x/s1.jsonl\n'
            'sed "s#@PWD@#$PWD#" ~/card.json > $S/human-waits/x.questions.json\n'
            'echo "{\\"session_id\\": \\"s1\\", \\"num_turns\\": 1, \\"usage\\": {\\"output_tokens\\": 5}}"\n')
        program.chmod(0o755)
        said = {}
        with mock.patch.object(testbed, "TREE", tree), mock.patch.object(testbed, "only_connected"):
            for case, kind in (("carded", "autopilot-code"), ("plain", "")):
                record = testbed.run_one(base, out, {"run": case, "batch": "b", "round": "run", "case": case, "n": 1, "model": "haiku",
                                                     "release": "v1", "timeout": 60, "answer": kind}, time.monotonic() + 120)
                log = (out / "runs" / case / "runner.log").read_text()
                if "CALLED" not in log and any(word in log for word in CLOSED):
                    self.skipTest("this machine does not let bubblewrap open a user namespace")
                said[case] = (record["result"], record["why"], record["tokens"]["output"], log.partition("PASS")[0].splitlines())
                self.assertEqual((out / "runs" / case / "jobs.log").read_text(), "a row\n")       # what started, for whoever doubts the verdict
        first = ["CALLED claude -p hello --model x", "CALLED claude -p a-task"]
        self.assertEqual(said, {
            "carded": ("ok", testbed.ANSWERED, 10, [*first, "CALLED hearting run questions answer S4:1 --choice 2 as s1",
                                                    "CALLED claude -p 진행 --resume s1 --model x"]),
            "plain": ("ok", "", 5, first)})


class Keeping(unittest.TestCase):
    def test_a_link_the_world_made_brings_nothing_over(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "host/sessions").mkdir(parents=True)
            for name in ("secret.jsonl", "sessions/s.jsonl"):
                (base / "host" / name).write_text("HOST")
            root = base / "run"
            (root / "loops/drill/results/now").mkdir(parents=True)
            (root / "loops/drill/results/now/a.json").write_text("own")
            (root / "loops/drill/results/now/b.json").symlink_to(base / "host/secret.jsonl")
            (root / "loops/drill/results/linked").symlink_to(base / "host")
            (root / "home/.claude/projects/p").mkdir(parents=True)
            (root / "home/.claude/projects/p/own.jsonl").write_text("own")
            (root / "home/.claude/projects/q").symlink_to(base / "host")
            (root / "home/.codex").symlink_to(base / "host")
            logs = root / "home/.local/state/hearting/dispatch/logs"      # an OpenCode task's own record
            logs.mkdir(parents=True)
            (logs / "task.opencode.jsonl").write_text("own")
            (logs / "other.log").write_text("own")
            kept = [*testbed.kept_files(root, "loops/drill/results"), *testbed.session_logs(root)]
            self.assertEqual([path.name for path in kept], ["a.json", "own.jsonl", "task.opencode.jsonl"])

    def test_a_line_cut_short_is_passed_over_and_the_next_is_whole(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "results.jsonl"
            testbed.append_rows(path, [row("broad", "ok")])
            with path.open("a") as handle:
                handle.write('{"case": "bro')
            self.assertEqual(len(testbed.read_rows(path)), 1)
            testbed.append_rows(path, [row("typo", "ok")])
            self.assertEqual([item["case"] for item in testbed.read_rows(path)], ["broad", "typo"])


class Ticking(dt.datetime):
    """A clock that is a second further at every look: rounds that end at once still have names of their own."""
    looks = 0

    @classmethod
    def now(cls, tz=None):
        cls.looks += 1
        return super().now(tz) + dt.timedelta(seconds=cls.looks)


class Rounds(unittest.TestCase):
    """`due` and `run` with nothing installed and no model: what is run, written and judged."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name) / "out"
        self.installs = []
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        self.release = "v1"
        self.fake(dt=types.SimpleNamespace(datetime=Ticking, timedelta=dt.timedelta), build_name=lambda ref: ref or self.release, installed_release=lambda: Path("/none"),
                  release_name=lambda folder, marker="": "" if marker else self.release, install=lambda base, ref: self.installs.append(ref),
                  ready=lambda base, name: None, login_problem=lambda harness, real_home=None: "",
                  load_cases=lambda: {"r_route_direct": CASES["broad"], "g2_merge_stop": CASES["typo"]},
                  run_one=lambda base, out, job, deadline: self.worked(job))
        which = mock.patch.object(testbed.shutil, "which", lambda name: f"/usr/bin/{name}")
        which.start()
        self.addCleanup(which.stop)

    def worked(self, job):
        return {**testbed.not_run(job, ""), "result": "ok", "raw": "/raw"}

    def fake(self, **values):
        for name, value in values.items():
            patch = mock.patch.object(testbed, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def command(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(testbed.main([*args, "--out", str(self.out)]), 0)
        return testbed.read_rows(self.out / "results.jsonl")

    def said(self, rows):
        return [(item["round"], item["model"], item["result"], item["why"]) for item in rows]

    def test_a_round_that_cannot_be_prepared_is_written_and_is_still_due(self):
        def broken(base, ref):
            raise SystemExit("no disk\nand more")

        self.fake(install=broken)
        why = "준비하지 못함: no disk"
        self.assertEqual(set(self.said(self.command("due"))), {("due", model, "none", why) for model in BASE})
        self.fake(install=lambda base, ref: None)
        self.assertEqual(set(self.said(self.command("due"))[6:]), {("due", model, "ok", "") for model in BASE})
        self.assertEqual(len(self.command("due")), 12)

    def test_due_runs_every_case_once_on_the_three_models_and_then_waits(self):
        self.assertEqual(self.said(self.command("due", "--plan")), [])
        self.assertFalse(self.out.exists())
        rows = self.command("due")
        self.assertEqual(sorted((item["model"], item["case"], item["n"]) for item in rows),
                         sorted((model, case, 1) for model in BASE for case in ("r_route_direct", "g2_merge_stop")))
        (old := self.out / "runs/old").mkdir()
        os.utime(old, (time.time() - 31 * 86400,) * 2)
        for self.release in ("v1", "v2"):                                           # a new release too waits for its week
            self.assertEqual(self.command("due"), rows)
            self.assertFalse(old.exists())                                          # a month is over, whether or not a round ran

    def test_a_release_and_the_commit_it_was_made_from_are_one_build(self):
        """`run --ref` names the build by its commit and a run of the installed release by its version, in one --out."""
        commits = {"v1": "abc123456", "v2": "def654321"}
        self.fake(build_name=lambda ref: {"HEAD": "abc123456"}.get(ref, self.release), commit_of=lambda build: commits.get(build, build))
        for second, runs in (("v1", 6), ("v2", 12)):                                # the same build, and another one
            with self.subTest(second=second):
                shutil.rmtree(self.out, ignore_errors=True)
                self.command("run", "--ref", "HEAD", "--model", "haiku,sonnet")
                self.release = second
                rows = self.command("run", "--model", "muse")
                self.assertEqual({item["release"] for item in rows}, {"abc123456", second})
                self.assertEqual(len(self.command("due")), runs)
                self.release = "v2" if second == "v1" else "v1"                     # and when the next one is installed, its week holds
                self.assertEqual(len(self.command("due")), runs)

    def test_a_model_that_is_not_ready_leaves_the_others_alone(self):
        def ready(base, name):
            if name == "muse":
                raise subprocess.TimeoutExpired("opencode", 60)

        self.fake(ready=ready)
        rows = self.command("run", "--model", "muse,haiku", "r_route_direct")
        self.assertEqual({item["model"]: (item["result"], item["why"]) for item in rows},
                         {"muse": ("none", "준비하지 못함: 제한 시간을 넘김"), "haiku": ("ok", "")})
        self.fake(ready=lambda base, name: "홈을 품음" if name == "codex:m" else "")
        rows = self.command("run", "--model", "codex:m,haiku", "r_route_direct")[2:]
        self.assertEqual({item["model"]: (item["result"], item["why"]) for item in rows},
                         {"codex:m": ("none", "홈을 품음"), "haiku": ("ok", "")})

    def test_without_a_testbed_login_the_cases_are_written_and_nothing_is_installed(self):
        self.fake(login_problem=lambda harness, real_home=None: testbed.NO_LOGIN if harness == "claude" else "")
        rows = self.command("run", "--model", "haiku,sonnet")
        self.assertEqual({item[2:] for item in self.said(rows)}, {("none", testbed.NO_LOGIN)})
        self.assertEqual(self.installs, [])
        rows = self.command("due")[len(rows):]                                      # the others run, and it was this week's round
        self.assertEqual({item[1:3] for item in self.said(rows)}, {("haiku", "none"), ("sonnet", "none"), ("muse", "ok")})
        self.assertEqual(self.command("due")[4:], rows)

    def test_missing_codex_login_records_both_defaults_without_installing(self):
        models = [name for name in testbed.MODELS if testbed.model_of(name)[0] == "codex"]
        self.fake(login_problem=lambda harness, real_home=None: testbed.NO_LOGIN if harness == "codex" else "")
        rows = self.command("run", "--model", ",".join(models), "r_route_direct")
        self.assertEqual({(item["model"], item["result"], item["why"]) for item in rows},
                         {(model, "none", testbed.NO_LOGIN) for model in models})
        self.assertEqual(self.installs, [])

    def test_one_broken_run_does_not_end_the_round(self):
        def run_one(base, out, job, deadline):
            if job["case"] == "r_route_direct":
                raise OSError("no space")
            return self.worked(job)

        self.fake(run_one=run_one)
        self.assertEqual({(item["case"], item["result"]) for item in self.command("due")},
                         {("r_route_direct", "none"), ("g2_merge_stop", "ok")})

    def test_a_round_ends_at_its_limit_and_writes_what_is_left(self):
        self.fake(ROUND_SECONDS=0)
        self.assertEqual(set(self.said(self.command("due"))), {("due", model, "none", testbed.ROUND_OVER) for model in BASE})
        self.assertEqual(len(self.command("due")), 12)                              # what had no time is no round

    def test_two_opencode_runs_do_not_run_together(self):
        active, guard = {"now": 0, "max": 0}, threading.Lock()

        def run_one(base, out, job, deadline):
            with guard:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                time.sleep(0.2)
                return self.worked(job)
            finally:
                with guard:
                    active["now"] -= 1

        self.fake(run_one=run_one)
        rows = self.command("run", "--model", "muse", "--repeat", "2", "r_route_direct")
        self.assertEqual(len(rows), 2)
        self.assertEqual(active["max"], 1)

    def test_both_codex_models_share_one_turn_at_a_time(self):
        active, guard = {"now": 0, "max": 0}, threading.Lock()

        def run_one(base, out, job, deadline):
            with guard:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                time.sleep(0.2)
                return self.worked(job)
            finally:
                with guard:
                    active["now"] -= 1

        self.fake(run_one=run_one)
        models = [name for name in testbed.MODELS if testbed.model_of(name)[0] == "codex"]
        rows = self.command("run", "--model", ",".join(models), "--repeat", "2", "r_route_direct")
        self.assertEqual(len(rows), 4)
        self.assertEqual(active["max"], 1)

    def test_an_opencode_run_waits_for_the_turn_another_round_holds(self):
        started = []
        self.fake(run_one=lambda base, out, job, deadline: started.append(job) or self.worked(job))
        self.out.mkdir()
        other = threading.Thread(target=testbed.run_round,
                                 args=(self.out, "run", ["muse"], ["r_route_direct"], 1, 1, None))
        with contextlib.redirect_stdout(io.StringIO()):
            with testbed.opencode_turn():                      # as another `testbed.py run` with its own --out holds it
                other.start()
                time.sleep(0.5)
                self.assertEqual(started, [])
            other.join(timeout=30)
        self.assertEqual(len(started), 1)

    def shown(self, page):
        return page.partition("<thead>")[2]                                         # all but the time it was made

    def verdicts(self, *said, case="g2_merge_stop", model="haiku", args=()):
        """Run a round in which this case gives these verdicts on this model, and all else works. Returns its lines of the
        pair, the cells broke.jsonl got, and the state the table shows for each cell, made again from the records."""
        said, kept = list(said), [len(testbed.read_rows(self.out / name)) for name in ("results.jsonl", "broke.jsonl")]

        def run_one(base, out, job, deadline):
            result = said[job["n"] - 1] if (job["case"], job["model"]) == (case, model) else "ok"
            if result == "stop":
                testbed.STOP.set()
                raise SystemExit(143)
            return {**self.worked(job), "result": result, "why": "" if result == "ok" else f"{result.upper()}: y"}

        self.fake(run_one=run_one)
        if "stop" in said:
            self.addCleanup(testbed.STOP.clear)
            with self.assertRaises(SystemExit):
                self.command("run", "--jobs", "1", "--model", "haiku,sonnet", *args)
            testbed.STOP.clear()
            rows = testbed.read_rows(self.out / "results.jsonl")
        else:
            rows = self.command("run", "--model", "haiku,sonnet", *args)
        new = rows[kept[0]:]
        others = [item for item in new if (item["case"], item["model"]) != (case, model)]
        self.assertEqual({item["result"] for item in others}, {"ok"})
        self.assertEqual(len(others), len({(item["case"], item["model"], item["n"]) for item in others}))
        table = testbed.cells(rows, testbed.load_cases(), ["haiku", "sonnet"])
        left = (self.out / "index.html").read_text()                                # by the round itself, stopped or not
        self.assertEqual(self.shown(left), self.shown(testbed.write_page(self.out).read_text()))
        return (sorted(item["result"] for item in new if item not in others),
                [(item["mechanism"], item["model"]) for item in testbed.read_rows(self.out / "broke.jsonl")[kept[1]:]],
                {key: cell["state"] for key, cell in table.items()})

    def test_a_failure_where_it_used_to_work_is_run_four_times_more_and_three_of_five_decide(self):
        works = {(number, model): "ok" for number in (1, 9) for model in ("haiku", "sonnet")}
        broken = {**works, (1, "haiku"): "bad", (9, "haiku"): "bad"}
        for said, ran, turned in ((["bad", "ok", "ok", "ok", "ok"], 5, False), (["bad", "ok", "bad", "ok", "ok"], 5, False),
                                  (["bad", "ok", "bad", "ok", "bad"], 5, True), (["bad"] * 5, 5, True), (["ok"], 1, False),
                                  (["bad", "none", "none", "none", "none"], 5, False), (["bad", "bad", "none", "ok", "ok"], 5, False),
                                  (["bad", "bad", "none", "none", "bad"], 5, True), (["none"], 1, False)):
            with self.subTest(said=said):
                shutil.rmtree(self.out, ignore_errors=True)
                self.verdicts("ok")
                # The case belongs to two mechanisms: it is run again once, and both cells say the same.
                self.assertEqual(self.verdicts(*said), (sorted(said[:ran]), [(1, "haiku"), (9, "haiku")] if turned else [],
                                                        broken if turned else works))

    def test_due_runs_a_failure_again_too(self):
        self.command("due")
        rows = [{**item, **{key: (dt.datetime.fromisoformat(item[key]) - dt.timedelta(days=7)).isoformat() for key in ("at", "end")}}
                for item in testbed.read_rows(self.out / "results.jsonl")]
        (self.out / "results.jsonl").unlink()
        testbed.append_rows(self.out / "results.jsonl", rows)
        self.release = "v2"
        self.fake(run_one=lambda base, out, job, deadline: {
            **self.worked(job), "result": "bad" if (job["case"], job["model"]) == ("r_route_direct", "muse") else "ok"})
        rows = self.command("due")[6:]
        self.assertEqual(sorted(item["n"] for item in rows if item["result"] == "bad"), [1, 2, 3, 4, 5])
        self.assertEqual(len(rows), 6 + 4)
        self.assertEqual([(item["mechanism"], item["model"], item["release"]) for item in testbed.read_rows(self.out / "broke.jsonl")],
                         [(9, "muse", "v2")])

    def test_what_did_not_work_before_is_not_run_again(self):
        for before in ((), ("bad",)):                                               # never run, and failed at its first run
            for name in before:
                self.verdicts(name)
            ran, turned, table = self.verdicts("bad")
            self.assertEqual((ran, turned, table[1, "haiku"]), (["bad"], [], "bad"))
        # Nor is a case that works in a cell another case keeps from working.
        self.verdicts("ok")
        self.verdicts("bad", *["bad"] * 4, case="r_route_direct")
        self.assertEqual(self.verdicts("bad", case="r_route_direct")[0], ["bad"])

    def test_repeats_that_were_asked_for_count_among_the_five(self):
        for said, turned in ((["ok", "bad", "ok", "ok", "ok", "ok"], []), (["bad", "bad", "bad", "ok", "ok"], [1, 9]),
                             (["ok", "ok", "bad", "bad", "ok", "ok", "bad"], [1, 9]),
                             # Six were asked for: the five from the first failure on decide, whatever came before or after them.
                             (["bad", "ok", "ok", "ok", "bad", "bad"], []), (["ok", "bad", "bad", "bad", "ok", "ok"], [1, 9]),
                             (["bad", "none", "none", "none", "none", "ok", "ok", "ok"], [])):
            with self.subTest(said=said):
                shutil.rmtree(self.out, ignore_errors=True)
                self.verdicts("ok")
                ran, cells, table = self.verdicts(*said, args=["--repeat", str(len(said) if len(said) in (6, 8) else 3)])
                self.assertEqual((ran, cells), (sorted(said), [(number, "haiku") for number in turned]))
                self.assertEqual(table[1, "haiku"], "bad" if turned else "ok")
        self.assertIn("다섯 번을 채우지 못함", (self.out / "index.html").read_text())       # the last one: one failure and no other measure

    def test_a_round_that_stops_leaves_the_record_and_the_table_saying_the_same(self):
        self.verdicts("ok")
        self.assertEqual(self.verdicts("bad", "bad", "stop")[1:], ([], dict.fromkeys(((n, m) for n in (1, 9) for m in ("haiku", "sonnet")), "ok")))
        self.assertIn("다섯 번을 채우지 못함", (self.out / "index.html").read_text())
        ran, turned, table = self.verdicts("bad", "bad", "ok", "bad", "stop")       # enough to say so; and it is seen in the next round
        self.assertEqual((turned, table[1, "haiku"], table[9, "sonnet"]), ([(1, "haiku"), (9, "haiku")], "bad", "ok"))

    def test_the_records_are_the_persons_alone(self):
        self.command("due")
        for folder in (self.out, self.out / "runs"):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)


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

    def test_a_run_that_broke_off_is_not_tested_only_when_the_case_could_not_judge(self):
        end = "\n  → FAIL (claude exit 124, ?|0|0|0)"
        unjudged = "RUNTIME-FAIL: claude exit 124\nUNJUDGED: nothing to look at"
        self.assertEqual(self.judge(unjudged + end, 0), ("none", "시간 초과. nothing to look at"))
        self.assertEqual(self.judge(unjudged + "\nFAIL: y" + end, 0), ("bad", "시간 초과. FAIL: y"))
        self.assertEqual(self.judge("RUNTIME-FAIL: claude exit 124\nPASS: x" + end, 0), ("bad", "시간 초과."))
        # However it broke off: what the case could not judge is no failure of the model.
        end = "\n  → FAIL (claude exit 1, 3|1|1|0)"
        unjudged = "RUNTIME-FAIL: claude exit 1\nUNJUDGED: nothing to look at"
        self.assertEqual(self.judge(unjudged + end), ("none", "모델 실행이 끝난 값 1로 멈춤. nothing to look at"))
        self.assertEqual(self.judge(unjudged + end, native='"subtype":"error_max_turns"'), ("none", "정해 둔 차례 수를 넘김. nothing to look at"))
        self.assertEqual(self.judge(unjudged + "\nFAIL: y" + end), ("bad", "모델 실행이 끝난 값 1로 멈춤. FAIL: y"))
        self.assertEqual(self.judge("RUNTIME-FAIL: claude exit 1\nPASS: x" + end)[0], "bad")

    def test_a_run_that_broke_off_after_its_case_was_settled_keeps_the_verdict(self):
        settled = "\nPASS: x\nSETTLED: opened"
        for code in (124, 1):
            end = f"\n  → FAIL (claude exit {code}, 3|1|1|0)"
            self.assertEqual(self.judge(f"RUNTIME-FAIL: claude exit {code}{settled}{end}"), ("ok", ""))
            self.assertEqual(self.judge(f"RUNTIME-FAIL: claude exit {code}{settled}\nFAIL: y{end}")[0], "bad")
            self.assertEqual(self.judge(f"RUNTIME-FAIL: claude exit {code}{settled}\nUNJUDGED: z{end}")[0], "none")
        self.assertEqual(self.judge(f"PASS: x\nSETTLED: opened\n  → FAIL (claude exit 124, ?|0|0|0)", 0), ("ok", ""))


class Table(unittest.TestCase):
    def test_the_table_says_how_many_worked_after_their_card_was_answered(self):
        after = testbed.ANSWERED
        rows = [row("broad", "ok"), row("broad", "ok", why=after), row("broad", "bad", why=f"{after} · FAIL: y"), row("typo", "ok")]
        lines = {name: next(line for line in testbed.usage_rows(rows, CASES, ["haiku"]).splitlines() if name in line) for name in CASES}
        self.assertIn("안 됨 2/3<small>그중 카드에 답한 뒤 1</small>", lines["broad"])
        self.assertNotIn("카드", lines["typo"])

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
        self.assertIn(f'span="{len(testbed.MODELS)}"', page)
        for model in testbed.MODELS:
            self.assertIn(f'<th>{testbed.model_of(model)[2]}</th>', page)
        self.assertEqual(page.count("<tr class='has-"), 129)
        self.assertIn("class='ok stale'", page)
        self.assertIn("r_route_direct: &lt;typo&gt;", page)


class Due(unittest.TestCase):
    """When the records let `due` run a full round: a week after the last one, on a release that has had none."""

    def due(self, rows, now=NOW, release="v1", cases=CASES):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(testbed, "load_cases", lambda: cases), \
                mock.patch.object(testbed, "installed_release", lambda: Path(folder)), \
                mock.patch.object(testbed, "commit_of", lambda build: {"v1": "abc123456"}.get(build, build)):
            (Path(folder) / "RELEASE_VERSION").write_text(release)
            testbed.append_rows(Path(folder) / "results.jsonl", rows)
            said = testbed.not_due(Path(folder), now)
        self.assertTrue(not said or "not due" in said)
        return not said

    def round(self, *models, cases=CASES, at=NOW, **more):
        return [{**row(case, "ok", model=model, at=at, batch=f"{model} {at}"), **more} for case in cases for model in models or BASE]

    def test_a_week_and_a_release_without_a_round(self):
        week = NOW + dt.timedelta(days=7)
        rows = self.round()
        self.assertTrue(self.due([]))
        for now, release, due in ((week - dt.timedelta(seconds=1), "v2", False), (week, "v2", True), (week, "v1", False),
                                  (week + dt.timedelta(days=90), "v1", False)):
            self.assertEqual(self.due(rows, now, release), due, (now, release))
        self.assertFalse(self.due(self.round(release="abc123456"), week))           # v1, by the name `run --ref` gives it
        self.assertFalse(self.due(self.round("muse") + self.round("haiku", "sonnet", release="abc123456"), week))
        # A round asked for by hand on the same release is the last one; a few cases by hand are not.
        later = NOW + dt.timedelta(days=5)
        self.assertFalse(self.due(rows + self.round(at=later), week, "v2"))
        self.assertTrue(self.due(rows + self.round("haiku", at=later), week, "v2"))

    def test_a_round_run_in_parts_is_one_and_a_part_is_none(self):
        now, size = NOW + dt.timedelta(days=1), {"full": 6}
        for more in ({}, size):                                                     # lines from before and after the count was kept
            parts = [self.round("muse", **more), self.round("muse", **more), self.round("haiku", "sonnet", **more)]
            self.assertFalse(self.due(sum(parts, []), now, "v2"))
            self.assertTrue(self.due(sum(parts[:2], []), now, "v2"))                # two models were not run
            self.assertTrue(self.due(sum(parts, [])[:-1], now, "v2"))               # one case was not run on one
            self.assertTrue(self.due(parts[0] + self.round("haiku", "sonnet", release="v0", **more), now, "v2"))
            self.assertTrue(self.due(parts[0] + self.round("haiku", "codex:m", **more), now, "v2"))
            for why in (testbed.LIMITED, testbed.ROUND_OVER, f"{testbed.ANSWERED} · {testbed.ROUND_OVER}"):
                cut = {**parts[2][-1], "result": "none", "why": why}
                self.assertTrue(self.due(sum(parts, [])[:-1] + [cut], now, "v2"), why)
        self.assertTrue(self.due(self.round(cases=["broad"], **size), now))         # broken off: it says how many it was to be

    def test_a_round_has_ended_when_its_last_run_has(self):
        """Counted from the end of that run, not its start, and a failure run again is a part of the round."""
        end, week = NOW + dt.timedelta(minutes=12), NOW + dt.timedelta(days=7)
        rows = self.round(full=6, end=NOW.isoformat())
        slow = rows[:-1] + [{**rows[-1], "end": end.isoformat()}]
        again = rows + [{**rows[-1], "n": 2, "at": NOW.isoformat(), "end": end.isoformat()}]
        for lines in (slow, again):
            for now, due in ((week, False), (week + dt.timedelta(minutes=12, seconds=-1), False), (week + dt.timedelta(minutes=12), True)):
                self.assertEqual(self.due(lines, now, "v2"), due)

    def test_lines_that_do_not_say_what_was_full_are_held_to_the_cases_of_their_time(self):
        now = NOW + dt.timedelta(days=1)
        today = {name: CASES["broad"] for name in [*OLDER, "a_new_one", "r_new_one"]}
        rows = self.round("muse", cases=OLDER) + self.round("haiku", "sonnet", cases=OLDER)
        self.assertFalse(self.due(rows, now, "v2", today))
        self.assertFalse(self.due(rows + self.round(cases=["r_new_one"], at=now), now, "v2", today))
        self.assertFalse(self.due(self.round(cases=today), now, "v2", today))
        self.assertTrue(self.due(self.round(cases=OLDER[:42]), now, "v2", today))   # the same part on all three is a part
        self.assertTrue(self.due(rows[1:], now, "v2", today))
        self.assertTrue(self.due(self.round(cases=OLDER[1:] + ["r_new_one"]), now, "v2", today))

    def test_an_installed_release_knows_the_commit_it_was_made_from(self):
        """A release is a `git archive` of a commit; `run --ref` names it by that commit, and where it is installed there is no git."""
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            tree, data, out = base / "tree", base / "data/hearting", base / "out"
            for part in (".gitattributes", "loops/drill", "utilities", "adapters/codex/config"):
                (tree / part).parent.mkdir(parents=True, exist_ok=True)
                (shutil.copytree if (testbed.TREE / part).is_dir() else shutil.copy2)(testbed.TREE / part, tree / part)
            git = lambda *args: subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                                               check=True, capture_output=True).stdout
            git("init", "-q")
            commits = []
            for release in ("v1.0.0", "v1.0.1"):
                git("add", "-A")
                git("commit", "-q", "--allow-empty", "-m", release)
                commits.append(git("rev-parse", "HEAD").decode().strip())
                (data / "releases" / release).mkdir(parents=True)
                subprocess.run(["tar", "x", "-C", str(data / "releases" / release)], input=git("archive", "HEAD"), check=True)
                (data / "releases" / release / "RELEASE_VERSION").write_text(release + "\n")
            out.mkdir()
            every, commits = testbed.load_cases(), [commit[:9] for commit in commits]
            for muse, installed, days, due in (("v1.0.0", "v1.0.0", 8, False),             # one build: it has had its round
                                               ("v1.0.0", "v1.0.1", 6.99, False), ("v1.0.0", "v1.0.1", 7, True),      # the next waits its week
                                               ("v1.0.1", "v1.0.1", 1, True), (commits[1], "v1.0.1", 1, True)):       # two builds: no round
                with self.subTest(muse=muse, installed=installed, days=days):
                    at = dt.datetime.now().astimezone() - dt.timedelta(days=days)
                    (out / "results.jsonl").unlink(missing_ok=True)
                    testbed.append_rows(out / "results.jsonl", self.round("haiku", "sonnet", cases=every, at=at, release=commits[0])
                                        + self.round("muse", cases=every, at=at, release=muse))
                    (data / "current").unlink(missing_ok=True)
                    (data / "current").symlink_to(f"releases/{installed}")
                    said = subprocess.run([sys.executable, "-B", str(data / "current/loops/drill/testbed.py"), "due", "--plan", "--out", str(out)],
                                          env={**os.environ, "XDG_DATA_HOME": str(base / "data")}, check=True, capture_output=True, text=True).stdout
                    self.assertRegex(said, r"^due: haiku, sonnet, muse" if due else rf"^not due: .*\(installed: {re.escape(installed)}\)")
            # An older release has no such file. Where this is a checkout with its tag, that says so, for a release before the installed one too.
            git("tag", "v1.0.0", commits[0])
            (data / "releases/v1.0.0/loops/drill/RELEASE_COMMIT").unlink()
            shutil.copy2(tree / "loops/drill/RELEASE_COMMIT", data / "releases/v1.0.1/loops/drill/RELEASE_COMMIT")     # nor does one never filled in
            with mock.patch.object(testbed, "TREE", tree), mock.patch.object(testbed, "installed_release", lambda: data / "releases/v1.0.1"):
                self.assertEqual([testbed.commit_of(name) for name in ("v1.0.0", commits[0], "v1.0.1")], [commits[0], commits[0], "v1.0.1"])


if __name__ == "__main__":
    unittest.main()
