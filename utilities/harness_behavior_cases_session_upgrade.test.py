#!/usr/bin/env python3
"""Offline checks for the live session-upgrade scenarios (no TUI is launched)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_scenarios as hb  # noqa: E402
import harness_behavior_cases_session_upgrade as su  # noqa: E402

NAMES = ("session-upgrade", "session-upgrade-scrollback", "session-upgrade-draft",
         "session-upgrade-turn", "session-upgrade-question", "session-upgrade-page",
         "session-upgrade-delivery", "session-upgrade-fail", "session-upgrade-fail-old", "route-resume")


def fixture_env(root: Path) -> dict:
    return {"CLAUDE_CONFIG_DIR": str(root / ".claude"), "CODEX_HOME": str(root / ".codex"),
            "XDG_CONFIG_HOME": str(root / ".config"), "XDG_STATE_HOME": str(root / "state")}


class RegistrationTest(unittest.TestCase):
    def test_every_scenario_is_registered_once_with_a_summary(self):
        self.assertEqual(tuple(cls.name for cls in su.SCENARIOS), NAMES)
        hb._load_extra()
        for name in NAMES:
            self.assertIn(name, hb.SCENARIOS)
            self.assertTrue(hb.SCENARIOS[name].summary)
        # No other companion registers one of these names.
        owners = [cls for cls in hb.SCENARIOS.values() if cls.name in NAMES]
        self.assertEqual(len(owners), len(NAMES))

    def test_held_variants_and_fail_variant_are_marked(self):
        held = {cls.name for cls in su.SCENARIOS if getattr(cls, "hold", False)}
        self.assertEqual(held, {"session-upgrade-draft", "session-upgrade-turn",
                                "session-upgrade-question", "session-upgrade-page",
                                "session-upgrade-delivery"})
        self.assertTrue(su.FailScenario.fail)
        self.assertTrue(su.ScrollbackScenario.scrollback)


class ArgvTest(unittest.TestCase):
    def test_link_entry_is_under_the_install_link_per_harness(self):
        with tempfile.TemporaryDirectory() as raw:
            env = fixture_env(Path(raw))
            tail = Path("hearting/utilities/session-shell/entry.py")
            self.assertEqual(su.link_entry("claude", env), Path(raw) / ".claude" / tail)
            self.assertEqual(su.link_entry("codex", env), Path(raw) / ".codex" / tail)
            self.assertEqual(su.link_entry("opencode", env),
                             Path(raw) / ".config" / "opencode" / tail)

    def test_upgrade_argv_runs_the_link_entry_not_the_source_entry(self):
        entry = Path("/fx/.claude/hearting/utilities/session-shell/entry.py")
        for harness in hb.HARNESSES:
            native = hb._native_argv(harness, "/bin/native")
            argv = su.upgrade_argv(harness, native, entry)
            self.assertEqual(argv[:3], [sys.executable, str(entry), harness])
            self.assertEqual(argv[3:], native)
            self.assertNotIn(str(hb.SOURCE), " ".join(argv[1:2]))

    def test_resume_argv_names_the_same_session_for_each_harness(self):
        self.assertEqual(su.resume_native("claude", "c", "sid1", "m"),
                         ["c", "--model", "m", "--resume", "sid1"])
        self.assertEqual(su.resume_native("codex", "x", "sid1", "m"),
                         ["x", "--no-alt-screen", "resume", "sid1"])
        self.assertEqual(su.resume_native("opencode", "o", "ses_1", "m"),
                         ["o", "--standalone", "-s", "ses_1"])


class DigestTest(unittest.TestCase):
    def test_same_screen_same_digest_and_a_changed_row_differs(self):
        a = "hello\nworld   \n\n"
        self.assertEqual(su.screen_digest(a)["sha"], su.screen_digest("hello\nworld")["sha"])
        self.assertNotEqual(su.screen_digest(a)["sha"], su.screen_digest("hello\nworlds")["sha"])

    def test_time_only_rows_are_dropped_and_counted(self):
        base = "answer one\nprompt >"
        noisy = "answer one\n✻ Thinking… (12s · esc to interrupt)\nclock 10:42:07\nprompt >"
        plain, other = su.screen_digest(base), su.screen_digest(noisy)
        self.assertEqual(plain["sha"], other["sha"])
        self.assertEqual(other["dropped"], 2)
        self.assertIn("spinner", su.VOLATILE_RULE)

    def test_waiting_note_and_panel_are_left_out_of_a_held_comparison(self):
        before = "native row               ┌ idle ──────────┐\n❯                        │ ◑ to answer 1  │\n"
        held = "native row               ┌ idle ──────────┐\n❯  New release waiting   │ ◑ to answer 1 ⚠│\n"
        one = su.screen_digest(before, blank=su.WAIT_NOTE, native=True)
        two = su.screen_digest(held, blank=su.WAIT_NOTE, native=True)
        self.assertEqual(one["sha"], two["sha"])
        self.assertNotEqual(su.screen_digest(before)["sha"], su.screen_digest(held)["sha"])
        # A real change on the native side still differs.
        changed = held.replace("❯", "X")
        self.assertNotEqual(one["sha"], su.screen_digest(changed, blank=su.WAIT_NOTE, native=True)["sha"])

    def test_a_spinner_frame_or_progress_block_alone_does_not_change_the_digest(self):
        one = "⠧ fixture title +\n⬝⬝■⬝⬝⬝ esc interrupt\nbody"
        two = "⠦ fixture title +\n■⬝⬝⬝⬝⬝ esc interrupt\nbody"
        self.assertEqual(su.screen_digest(one)["sha"], su.screen_digest(two)["sha"])
        self.assertNotEqual(su.screen_digest(one)["sha"], su.screen_digest(two.replace("title", "other"))["sha"])

    def test_tool_timers_are_time_only_rows(self):
        base = "Scenario step\nprompt"
        timed = "Scenario step\n⎿ $ python3 x (1m 26s)\n(ctrl+b to run in background)\nprompt"
        self.assertEqual(su.screen_digest(base)["sha"], su.screen_digest(timed)["sha"])

    def test_the_tab_row_and_the_waiting_reason_leave_the_native_part_the_same(self):
        panel = ("┌ ● claude ──────────────┐", "│  MODEL  x              │", "│  Work │ Talk │ Records  │", "└────────────────────────┘")
        before = "\n".join(f"{row:<40}{side}" for row, side in zip(("one", "two", "three", "~/w      hearting v4.1"), panel))
        moved = (panel[0], panel[1], "│  SAID   05:39 go       │", panel[3])
        shown = lambda note: "\n".join(  # noqa: E731
            f"{row:<40}{side}" for row, side in zip(("one", "two", "three", "~/w " + note), moved))
        after = shown("New release waiting: popup")
        digest = lambda text: su.screen_digest(text, blank=su.HOST_WORDS, native=True)["sha"]  # noqa: E731
        self.assertEqual(su.panel_column(before.splitlines()), 40)
        for note in ("New release waiting", "New release waiting: popup", "New release waiting: input?", "새 판 대기: 붙여넣기 모드?"):
            self.assertEqual(digest(before), digest(shown(note)), note)
        self.assertNotEqual(digest(before), digest(after.replace("three", "threw")))
        self.assertIsNone(su.panel_column(["no panel here", "nor here"]))

    def test_the_panels_words_are_compared_and_only_its_clock_and_gauges_are_not(self):
        def screen(*side):
            return "\n".join(f"{'native':<40}{row}" for row in ("┌ ● claude ─────────────┐", *side, "└───────────────────────┘"))
        shown = screen("│  MODEL  fixture ─ 12% │", "│  SAID   05:39 go      │", "│ box  0 92% 24/48G     │")
        later = screen("│  MODEL  fixture ─ 12% │", "│  SAID   05:41 go      │", "│ box  0 100% 9/48G     │")
        unread = screen("│  MODEL  fixture ─ 12% │", "│  SAID   05:39 go      │", "│                       │")
        self.assertEqual(su.panel_digest(shown), su.panel_digest(later))
        self.assertEqual(su.panel_digest(shown), su.panel_digest(unread))      # the machine was not read yet
        for broken in (screen("│ Error: panel failed   │", "│  SAID   05:39 go      │", "│ box  0 92% 24/48G     │"),
                       screen("│                       │", "│  SAID   05:39 go      │", "│                       │"),
                       "\n".join(["native"] * 5)):
            self.assertNotEqual(su.panel_digest(shown)["sha"], su.panel_digest(broken)["sha"])
        self.assertEqual(su.screen_digest(shown, native=True)["sha"], su.screen_digest(later, native=True)["sha"])

    def test_native_part_cuts_at_the_panel_left_border(self):
        self.assertEqual(su.native_part("abc    │ x │"), "abc")
        self.assertEqual(su.native_part("abc    ┌── ┐"), "abc")
        self.assertEqual(su.native_part("plain"), "plain")

    def test_ansi_is_ignored(self):
        self.assertEqual(su.screen_digest("\x1b[31mred\x1b[0m")["sha"], su.screen_digest("red")["sha"])

    def test_tmux_numbers(self):
        self.assertEqual(su.tmux_numbers("12,3\n"), (12, 3))
        self.assertEqual(su.tmux_numbers("x"), (None, None))


class ReleaseCopyTest(unittest.TestCase):
    def test_installed_release_without_git_is_copied(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "installed"
            shell = source / "utilities" / "session-shell"
            shell.mkdir(parents=True)
            (shell / "host.cjs").write_text("host", encoding="utf-8")
            (source / "asset.txt").write_text("release asset", encoding="utf-8")
            copy = su.release_copy(source, Path(raw) / "copy")
            self.assertEqual((copy / "asset.txt").read_text(), "release asset")
            self.assertTrue((copy / "utilities" / "session-shell" / su.MARKER_FILE).is_file())

    def make_source(self, root: Path) -> Path:
        source = root / "src"
        shell = source / "utilities" / "session-shell"
        shell.mkdir(parents=True)
        (shell / "host.cjs").write_text("#!/usr/bin/env node\nconsole.log('host');\n", encoding="utf-8")
        (source / "kept.txt").write_text("tracked\n", encoding="utf-8")
        (source / "ignored.log").write_text("ignored\n", encoding="utf-8")
        (source / ".gitignore").write_text("*.log\n", encoding="utf-8")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(source)]
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-qm", "x"], check=True)
        (source / "untracked.txt").write_text("new\n", encoding="utf-8")
        return source

    def test_copy_carries_working_tree_and_adds_only_the_marker(self):
        with tempfile.TemporaryDirectory() as raw:
            source = self.make_source(Path(raw))
            copy = su.release_copy(source, Path(raw) / "b")
            self.assertTrue((copy / "kept.txt").is_file())
            self.assertTrue((copy / "untracked.txt").is_file())
            self.assertFalse((copy / "ignored.log").exists())
            marker = copy / "utilities" / "session-shell" / su.MARKER_FILE
            self.assertTrue(marker.is_file())
            self.assertFalse((source / "utilities" / "session-shell" / su.MARKER_FILE).exists())
            self.assertNotIn(su.FAIL_ENV, (copy / "utilities/session-shell/host.cjs").read_text())

    def test_fail_copy_throws_only_for_a_successor_and_keeps_the_shebang(self):
        with tempfile.TemporaryDirectory() as raw:
            copy = su.release_copy(self.make_source(Path(raw)), Path(raw) / "b", fail=True)
            text = (copy / "utilities/session-shell/host.cjs").read_text()
            self.assertTrue(text.startswith("#!/usr/bin/env node\n"))
            self.assertIn(su.FAIL_ENV, text)
            self.assertIn("HEARTING_SHELL_GENERATION", text)
            self.assertEqual(su.inject_failure(text), text)   # idempotent
            self.assertTrue(su.inject_failure("x();").startswith("if("))

    def test_fail_old_copy_fails_only_the_first_host_after_its_seed_and_runs_in_node(self):
        with tempfile.TemporaryDirectory() as raw:
            copy = su.release_copy(self.make_source(Path(raw)), Path(raw) / "a", label="A", fail_old=True)
            text = (copy / "utilities/session-shell/host.cjs").read_text()
            self.assertTrue(text.startswith("#!/usr/bin/env node\n"))
            self.assertIn(su.FAIL_OLD_ENV, text)
            self.assertNotIn(su.FAIL_ENV + "==", text)
            self.assertEqual(su.inject_failure(text, su.FAIL_OLD_LINE, su.FAIL_OLD_ENV), text)
            node = shutil.which("node")
            if not node:
                self.skipTest("node not installed")
            probe = Path(raw) / "probe.cjs"
            probe.write_text(su.FAIL_OLD_LINE + "const fs=require('node:fs'),d=process.argv[2];"
                             "process.on('uncaughtException',e=>{console.log('THREW '+e.message);process.exit(0);});"
                             "fs.writeFileSync(d+'/x.tmp','{}');fs.renameSync(d+'/x.tmp',d+'/succession-1.json');"
                             "setTimeout(()=>console.log('NO THROW'),200);\n")
            for generation, expected in (("0", "THREW fixture: old host fails after its seed"), ("1", "NO THROW")):
                env = dict(os.environ, **{su.FAIL_OLD_ENV: "1", "HEARTING_SHELL_GENERATION": generation})
                done = subprocess.run([node, str(probe), raw], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(done.stdout.strip(), expected, done.stderr)


class ActivationTest(unittest.TestCase):
    def test_activation_is_the_packaged_runtime_activate_of_the_release_copy(self):
        argv = su.activation_argv(Path("/src"), "codex", Path("/fx/release-b"))
        self.assertEqual(argv[:2], ["sh", "/src/tools/install/harness.sh"])
        self.assertEqual(argv[2:], ["runtime", "activate", "--runtime", "codex", "--mode", "packaged",
                                    "--source", "/fx/release-b", "--json"])

    def test_release_copies_differ_only_by_their_marker_and_carry_no_git_dir(self):
        with tempfile.TemporaryDirectory() as raw:
            source = ReleaseCopyTest().make_source(Path(raw))
            one = su.release_copy(source, Path(raw) / "a", label="A")
            two = su.release_copy(source, Path(raw) / "b", label="B")
            marker = Path("utilities/session-shell") / su.MARKER_FILE
            self.assertNotEqual((one / marker).read_text(), (two / marker).read_text())
            self.assertFalse((one / ".git").exists())
            self.assertEqual((one / "kept.txt").read_text(), (two / "kept.txt").read_text())


class BindingTest(unittest.TestCase):
    def test_only_live_bindings_are_read_newest_first(self):
        with tempfile.TemporaryDirectory() as raw:
            env = fixture_env(Path(raw))
            folder = Path(env["XDG_STATE_HOME"]) / "agent-fleet" / "sessions" / "codex"
            folder.mkdir(parents=True)
            alive = {"host_pid": os.getpid(), "native_pid": os.getppid()}
            (folder / "session-shell-1.json").write_text(json.dumps(
                {"host_pid": 2 ** 22 + 5, "native_pid": os.getppid()}), encoding="utf-8")
            (folder / "session-shell-2.json").write_text(json.dumps(alive), encoding="utf-8")
            (folder / "session-shell-3.json").write_text("{not json", encoding="utf-8")
            found = su.bindings(env, "codex")
            self.assertEqual([b["host_pid"] for b in found], [os.getpid()])
            self.assertEqual(su.bindings(env, "claude"), [])


class TableTest(unittest.TestCase):
    ROWS = [{"harness": "claude", "scenario": "session-upgrade", "verdict": "pass",
             "evidence": {"upgrade": {"native_before": 11, "native_after": 11,
                                      "host_before": 20, "host_after": 31,
                                      "screen_same": True, "l3_before": {"history_size": "3"}}}},
            {"harness": "codex", "scenario": "session-upgrade-page", "verdict": "not-produced",
             "evidence": {"upgrade": {"deferred": "not-produced: no route row"}}},
            {"harness": "opencode", "scenario": "route-resume", "verdict": "error",
             "evidence": {}}]

    def test_table_has_a_header_row_per_result_and_dashes_for_blanks(self):
        table = su.render_table(self.ROWS).splitlines()
        self.assertEqual(len(table), 2 + len(self.ROWS))
        self.assertIn("native_before", table[0])
        self.assertIn("| claude | session-upgrade | pass | 11 | 11 | 20 | 31 |", table[2])
        self.assertIn("not-produced: no route row", table[3])
        self.assertIn("| opencode | route-resume | error | - |", table[4])
        self.assertEqual({line.count("|") for line in table}, {table[0].count("|")})

    def test_table_command_reads_a_results_file(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "results.json"
            path.write_text(json.dumps(self.ROWS), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(su.main(["--table", str(path)]), 0)
            self.assertEqual(out.getvalue(), su.render_table(self.ROWS))


class HeldScreenTest(unittest.TestCase):
    def test_a_running_turn_drops_spinner_verb_tip_and_blank_rows_only_when_asked(self):
        before = "native top\n✶ Computing…\n⎿  Tip: try this\n\n──────\n❯"
        after = "native top\n⎿  Tip: try this\n\n──────\n❯"
        self.assertEqual(su.screen_digest(before, running=True)["sha"], su.screen_digest(after, running=True)["sha"])
        self.assertNotEqual(su.screen_digest(before)["sha"], su.screen_digest(after)["sha"])
        self.assertNotEqual(su.screen_digest(before, running=True)["sha"],
                            su.screen_digest(after.replace("native top", "changed"), running=True)["sha"])

    def test_the_said_row_is_found_in_the_panel_alone_past_wide_characters(self):
        panel = [" │  MODEL  x ── 0% │", " │  SAID   05:39 go │", " └────────────────┘"]
        find = su.PageScenario().heading
        self.assertEqual(find("\n".join("SAID in the conversation"[:12].ljust(12) + row for row in panel)), (1, 12 + 4 + 1))
        self.assertEqual(find("\n".join("한글  " + row for row in panel)), (1, 6 + 4 + 1))
        self.assertIsNone(find("\n".join("SAID here   " + row for row in (panel[0], panel[0], panel[2]))))


class HeldQuestionTest(unittest.TestCase):
    """The verdict of ``session-upgrade-question``: a popup that closed, or an answer no request brought, is a fail."""

    def verdict(self, popup_kept, inputs, base="pass", first_enter_sent=False):
        from types import SimpleNamespace
        scenario = su.QuestionScenario()
        scenario.step_count = 1
        requests = [{"user_inputs": [{"id": None, "text": text}], "last_text": text, "text": text + su.OPTION_A}
                    for text in inputs]
        run = SimpleNamespace(evidence={"upgrade": {"popup_kept": popup_kept, "first_enter_sent": first_enter_sent}},
                              note=lambda _text: None,
                              main_requests=lambda: requests)
        with unittest.mock.patch.object(su.SessionUpgradeScenario, "drive", return_value=base), \
                unittest.mock.patch.object(su, "wait_for", side_effect=lambda look, *_: look()):
            return scenario.drive(run), run.evidence["upgrade"].get("answer_reached_model")

    def test_only_a_kept_popup_and_an_answer_the_model_received_pass(self):
        asked = "ask"
        self.assertEqual(self.verdict(True, [asked, f"↳ answer: {su.OPTION_A}"]), ("pass", True))
        # The choice stands in the question the model itself asked: that is no answer.
        self.assertEqual(self.verdict(True, [asked, "SCENARIO-UPGRADE-KEY"]), ("fail", False))
        self.assertEqual(self.verdict(False, [asked, f"answer: {su.OPTION_A}"])[0], "fail")
        self.assertEqual(self.verdict(True, [asked, f"answer: {su.OPTION_A}"], first_enter_sent=True)[0], "fail")
        self.assertEqual(self.verdict(True, [asked, f"answer: {su.OPTION_A}"], base="fail")[0], "fail")

    def test_the_second_enter_is_given_only_while_the_popup_still_stands(self):
        from types import SimpleNamespace
        for closes_after, presses, sent_early in ((2, 2, False), (1, 1, True)):
            keys = []
            scenario = su.QuestionScenario()
            scenario.step_count = 0
            run = SimpleNamespace(evidence={"upgrade": {}}, tui=SimpleNamespace(key=keys.append),
                                  main_requests=lambda: [], wait_idle=lambda *_: None)
            with unittest.mock.patch.object(su, "host_status", side_effect=lambda _run: {"focused": len(keys) < closes_after}), \
                    unittest.mock.patch.object(su, "wait_for", side_effect=lambda look, *_: look()):
                scenario.release_state(run)
            self.assertEqual((keys, run.evidence["upgrade"]),
                             (["Enter"] * presses, {"popup_kept": True, "first_enter_sent": sent_early}))


class ScriptTest(unittest.TestCase):
    def record(self, text, kind="user", index=0):
        return {"last_text": text, "last_kind": kind, "main_index": index, "text": text}

    def test_upgrade_script_answers_each_state_the_variants_ask_for(self):
        answer = su.SessionUpgradeScenario().script(None)
        self.assertIn("upgrade idle", answer(self.record("SCENARIO-UPGRADE idle"), []).text)
        scroll = answer(self.record("SCENARIO-UPGRADE-SCROLL fill"), [])
        self.assertGreaterEqual(len(scroll.text.splitlines()), 150)
        self.assertIn("native-question", str(answer(self.record("SCENARIO-UPGRADE-ASK x"), []).shell))
        scenario = su.SessionUpgradeScenario()
        answer = scenario.script(None)
        long_turn = answer(self.record("SCENARIO-UPGRADE-LONG run"), [])
        # The long turn is the model's own slow reply: no tool step a harness could background.
        self.assertIsNone(long_turn.shell)
        self.assertFalse(scenario.gate.is_set())
        self.assertIs(long_turn.gate, scenario.gate)
        scenario.cleanup(None)
        self.assertTrue(scenario.gate.is_set())
        self.assertEqual(answer(self.record(su.KEY_TEXT), []).text, "key noted")

    def test_route_resume_script_composes_one_solo_route_per_project(self):
        scenario = su.RouteResumeScenario()
        scenario.repos = [Path("/fx/o1"), Path("/fx/o2"), Path("/fx/o3")]
        scenario.state = {"current": 0, "routes": {}}
        scenario.root = Path("/fx")
        run = type("R", (), {})()
        run.__class__.__module__ = "harness_behavior_scenarios"
        answer = scenario.script(run)
        first = answer(self.record("SCENARIO-RR 1 compose"), [])
        self.assertIn("compose --shape solo --capability autopilot-code --campaign-key other1", first.shell)
        self.assertIn("FX-COMPOSE-1-RC", first.shell)
        self.assertNotIn("--start", first.shell)
        composed = answer(self.record('FX-COMPOSE-1-RC=0 "route_id": "rt-abc12345"', "tool"), [])
        self.assertEqual(composed.text, "route 1 composed")
        self.assertEqual(scenario.state["routes"][1], "rt-abc12345")
        second = answer(self.record("SCENARIO-RR 2 compose"), [])
        self.assertIn("--cwd /fx/o2", second.shell)
        # A fixture without a ready headless owner composes the same route directly, once.
        direct = answer(self.record("capability-route: quick-headless-unavailable\nFX-COMPOSE-2-RC=64", "tool"), [])
        self.assertIn("compose --shape direct --capability autopilot-code --campaign-key other2", direct.shell)
        answer(self.record('FX-COMPOSE-2-RC=0 "route_id": "rt-def67890"', "tool"), [])
        self.assertEqual(scenario.state["routes"][2], "rt-def67890")
        self.assertEqual(scenario.state["shapes"], {1: "solo", 2: "direct"})
        self.assertEqual([label for label, _status in scenario.ROUTES], ["never-started", "running", "ended"])

    def test_owner_row_is_the_registry_shape_the_route_resume_filter_reads(self):
        import dispatch_registry_cache as cache
        route = {"route_id": "rt-fx1", "route_hash": "sha256:fx1", "capability": "autopilot-code",
                 "nodes": [{"id": "one-shot", "worker_type": "owner"}]}
        child = {"pid": 4242, "start": "99", "ns": "pid:[1]"}
        fields = su.owner_row(route, "/fx/routes/rt-fx1.json", "sid-1", "claude", "open", child).split("\t")
        self.assertEqual(len(fields), 6)
        self.assertEqual(fields[1], "open")
        meta = dict(cache._parse_completion(fields[5]))
        self.assertEqual((meta["route_id"], meta["route_hash"], meta["parent_sid"], meta["worker_type"],
                          meta["route_node"], meta["pid"], meta["attempt_schema_version"]),
                         ("rt-fx1", "sha256:fx1", "sid-1", "owner", "one-shot", "4242", "2"))
        ended = dict(cache._parse_completion(su.owner_row(route, "/r", "sid-1", "codex", "done").split("\t")[5]))
        self.assertNotIn("pid", ended)


class VerdictTest(unittest.TestCase):
    """The held variants' verdict, driven through ``drive`` with the live plumbing replaced."""

    class Run:
        harness = "claude"

        def __init__(self):
            self.evidence = {}
            self.notes = []
            self.tui = self

        def note(self, text): self.notes.append(text)
        def prompt(self, text): return True
        def wait_requests(self, count, timeout): return True
        def wait_idle(self, quiet, timeout): return True
        def main_requests(self): return []
        def screen(self):
            # the first read is before the install, the second is the held screen
            self.reads += 1
            return self.held_text if self.reads == 2 and self.held_text is not None else self.text
        reads = 0
        held_text = None
        text = "native screen\nDRAFT-KEPT-HERE\nNew release waiting"

    def drive(self, scenario, *, changes, draft_on_screen=True, same_pids=True,
              held_text=None, held_host_pid=10, wait_reason=None, harness="claude", panel_after="p"):
        """``changes``: one answer per ``wait_host_change`` call (after release, then after the next prompt)."""
        answers = iter(changes)
        run = self.Run()
        run.harness = harness
        run.text = "native screen" + ("\nDRAFT-KEPT-HERE" if draft_on_screen else "") + "\nNew release waiting"
        run.held_text = held_text
        snap = {"host_pid": 10, "native_pid": 20, "digest": "d", "cursor": (1, 1), "history": "h", "history_size": 0,
                "panel": "p", "screen": ""}
        after = dict(snap, host_pid=11 if any(changes) else 10, panel=panel_after)
        shots = iter([snap, dict(snap, host_pid=held_host_pid), after] if scenario.hold else [snap, after])
        patches = {
            "snapshot": lambda *a, **k: next(shots),
            "session_id": lambda run: "sid",
            "install_release_b": lambda run, fail=False: {"exit": 0},
            "wait_host_change": lambda *a, **k: next(answers),
            "key_reaches_native": lambda run: True,
            "host_status": lambda run: {},
            "wait_reason": lambda run: wait_reason,
            "wait_for": lambda look, *_: look(),
            "DEFER_WAIT": 0,
        }
        saved = {name: getattr(su, name) for name in patches}
        for name, value in patches.items():
            setattr(su, name, value)
        scenario.hold_state = lambda run: "held"
        scenario.release_state = lambda run: run.evidence["upgrade"].update(popup_kept=True)
        scenario.answered = lambda run: True
        scenario.first_turn = lambda run: True
        try:
            verdict = scenario.drive(run)
        finally:
            for name, value in saved.items():
                setattr(su, name, value)
        return verdict, run.evidence["upgrade"]

    def test_a_draft_switch_right_after_release_passes_and_is_recorded_as_such(self):
        scenario = su.DraftScenario()
        scenario.DRAFT = "DRAFT-KEPT-HERE"
        verdict, ev = self.drive(scenario, changes=[True])
        self.assertEqual(verdict, "pass", ev)
        self.assertIs(ev["switched_after_release"], True)
        self.assertEqual(ev["switched_after_next_prompt"], "-")

    def test_a_draft_switch_only_after_the_next_turn_passes_and_is_recorded_as_such(self):
        scenario = su.DraftScenario()
        scenario.DRAFT = "DRAFT-KEPT-HERE"
        verdict, ev = self.drive(scenario, changes=[None, True])
        self.assertEqual(verdict, "pass", ev)
        self.assertIs(ev["switched_after_release"], False)
        self.assertIs(ev["switched_after_next_prompt"], True)

    def test_no_switch_even_after_the_next_turn_fails(self):
        scenario = su.QuestionScenario()
        verdict, ev = self.drive(scenario, changes=[None, None])
        self.assertEqual(verdict, "fail", ev)
        self.assertIs(ev["switched_after_next_prompt"], False)

    def test_a_native_repaint_while_held_with_the_same_host_is_still_deferred(self):
        scenario = su.QuestionScenario()
        verdict, ev = self.drive(scenario, changes=[True],
                                 held_text="native form re-laid out\nNew release waiting")
        self.assertEqual(verdict, "pass", ev)
        self.assertEqual(ev["deferred"], "yes")
        self.assertEqual(ev["held_screen_same"], "no")
        self.assertTrue(ev["held_row_diff"])

    def test_a_host_change_while_held_is_not_deferred(self):
        scenario = su.QuestionScenario()
        verdict, ev = self.drive(scenario, changes=[True], held_host_pid=11)
        self.assertEqual(verdict, "fail", ev)
        self.assertEqual(ev["deferred"], "NO")

    def test_a_held_state_without_the_waiting_line_is_not_deferred(self):
        scenario = su.QuestionScenario()
        verdict, ev = self.drive(scenario, changes=[True], held_text="native screen\nDRAFT-KEPT-HERE")
        self.assertEqual(verdict, "fail", ev)
        self.assertEqual(ev["waiting_note"], "no")

    def test_the_windows_own_wait_reason_stands_for_a_hidden_note_only_under_the_answer_popup(self):
        hidden = {"changes": [True], "held_text": "native screen\nDRAFT-KEPT-HERE", "harness": "codex"}
        # Claude and OpenCode have a row of their own for the note: there a missing one is a missing one.
        self.assertEqual(self.drive(su.QuestionScenario(), wait_reason="popup-open", **{**hidden, "harness": "claude"})[0], "fail")
        self.assertEqual(self.drive(su.QuestionScenario(), wait_reason="popup-open", **hidden)[0], "pass")
        self.assertEqual(self.drive(su.QuestionScenario(), wait_reason="native-busy", **hidden)[0], "fail")
        self.assertEqual(self.drive(su.TurnScenario(), wait_reason="popup-open", **hidden)[0], "fail")
        self.assertEqual(self.drive(su.QuestionScenario(), wait_reason="popup-open", held_host_pid=11, **hidden)[0], "fail")

    def test_an_idle_switch_whose_panel_says_something_else_fails(self):
        self.assertEqual(self.drive(su.SessionUpgradeScenario(), changes=[True])[0], "pass")
        verdict, ev = self.drive(su.SessionUpgradeScenario(), changes=[True], panel_after="other words")
        self.assertEqual((verdict, ev["screen_same"]), ("fail", False))

    def test_a_lost_draft_byte_fails(self):
        scenario = su.DraftScenario()
        scenario.DRAFT = "DRAFT-KEPT-HERE"
        verdict, ev = self.drive(scenario, changes=[True], draft_on_screen=False)
        self.assertEqual(verdict, "fail", ev)
        self.assertIs(ev["draft_kept"], False)

    def test_other_held_states_still_need_the_switch_right_after_release(self):
        verdict, ev = self.drive(su.TurnScenario(), changes=[None, True])
        self.assertEqual(verdict, "fail", ev)
        self.assertIs(ev["switched_after_next_prompt"], True)


if __name__ == "__main__":
    unittest.main()
