#!/usr/bin/env python3
"""Offline checks for the real-TUI scenario harness (no TUI is launched)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import unittest.mock
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_scenarios as hb  # noqa: E402


# One completion as each carrier words it, and the supervision warning that names the same attempt.
REWAKE_LINE = ("Hearting dispatch completed. Runtime owner completion receipt schema=2 state=success attempt_id={0} "
               "armed=registry status=done reason=terminal-complete required_action=advance-completed. Owner finished.")
DELIVERY_LINE = ("- delivery_id=delivery-1 route_id=rt-1 route_node=unit attempts=1 attempt_id={0} status=done "
                 "required_action=advance-completed classification=success")
WARNING = ("Hearting supervision needs attention. This is not workflow completion. reason=process-unverifiable "
           "owner={0}. Read-only diagnosis: python3 dispatch-registry.py reconcile --attempt {0}\n"
           "HEARTING_RECEIPT_V1 delivery-2 abc")


def _envelope(attempt, classification="success", reason="registry-closed"):
    """The Codex queue's completion item, as `codex_queue_delivery.native_completion_body` renders it."""
    return "AGENT_HARNESS_COMPLETION_V1\n" + json.dumps({
        "children": [{"attempt_id": attempt, "delivery_classification": classification, "harness": "codex",
                      "readiness": "ready", "reason": reason, "required_action": "advance-completed",
                      "status": "done"}],
        "delivery_classification": classification, "schema_version": 2, "state": "ready"},
        sort_keys=True, separators=(",", ":"))


def _post(base, path, payload):
    request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read().decode()


class FixtureProtocolTest(unittest.TestCase):
    def setUp(self):
        def script(record, earlier):
            if "RUN" in record["last_text"] and record["last_kind"] != "tool":
                return hb.Reply(shell="echo hi")
            return hb.Reply("answered")
        self.fixture = hb.ModelFixture(script)

    def tearDown(self):
        self.fixture.close()

    def test_the_turn_text_is_every_input_since_the_models_own_last_output(self):
        # Codex puts its developer guidance after the user line: the newest item alone
        # misses the peer request line (host-run r2).
        line = "[요청 rq-0a1b2c] [e9] → [e7] │ 제목 │ 열기: show rq-0a1b2c"
        body = _post(self.fixture.base, "/v1/responses", {
            "tools": [{"type": "function", "name": "exec_command"}],
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "OLD-PROMPT"}]},
                      {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "B initialized."}]},
                      {"role": "user", "content": [{"type": "input_text", "text": line}]},
                      {"type": "message", "role": "developer",
                       "content": [{"type": "input_text", "text": "Peer request rq-0a1b2c: open it"}]}]})
        record = self.fixture.main_requests()[-1]
        self.assertEqual(record["last_kind"], "user")
        self.assertIn("[요청 rq-0a1b2c]", record["last_text"])
        self.assertIn("[요청 rq-0a1b2c]", record["turn_text"])
        self.assertIn("Peer request rq-0a1b2c", record["turn_text"])
        self.assertNotIn("OLD-PROMPT", record["turn_text"])
        self.assertNotIn("B initialized.", record["turn_text"])
        _post(self.fixture.base, "/v1/messages", {
            "stream": True, "tools": [{"name": "Bash"}],
            "messages": [{"role": "user", "content": "FIRST"},
                         {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                         {"role": "user", "content": [{"type": "tool_result", "content": "RESULT-TEXT"}]}]})
        self.assertIn("RESULT-TEXT", self.fixture.main_requests()[-1]["turn_text"])
        self.assertNotIn("FIRST", self.fixture.main_requests()[-1]["turn_text"])
        _post(self.fixture.base, "/v1/chat/completions", {
            "stream": True, "tools": [{"type": "function", "function": {"name": "shell"}}],
            "messages": [{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "ONE"},
                         {"role": "assistant", "content": "ok"}, {"role": "user", "content": "TWO"},
                         {"role": "developer", "content": "THREE"}]})
        self.assertEqual(self.fixture.main_requests()[-1]["turn_text"], "TWO\nTHREE")

    def test_anthropic_tool_call_skips_trailing_system_turn(self):
        body = _post(self.fixture.base, "/v1/messages", {
            "stream": True, "tools": [{"name": "Bash"}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "RUN now"}]},
                         {"role": "system", "content": "env block"}]})
        self.assertIn('"tool_use"', body)
        self.assertIn('"name":"Bash"', body)
        record = self.fixture.main_requests()[0]
        self.assertEqual(record["last_kind"], "user")
        self.assertEqual(record["reply"]["shell"], "echo hi")

    def test_responses_skips_developer_after_tool_and_handles_empty(self):
        items = [{"type": "function_call_output", "output": "RESULT"},
                 {"role": "developer", "content": "guidance"},
                 {"role": "developer", "content": "more guidance"}]
        self.assertEqual(hb._last_turn({"input": items}, "responses"), ("tool", "RESULT"))
        self.assertEqual(hb._last_turn({"input": items[1:]}, "responses"), ("none", ""))

    def test_responses_and_chat_tool_shapes(self):
        body = _post(self.fixture.base, "/v1/responses", {
            "tools": [{"type": "function", "name": "exec_command"}],
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "RUN"}]}]})
        self.assertIn('"function_call"', body)
        self.assertIn('\\"cmd\\": \\"echo hi\\"', body)
        body = _post(self.fixture.base, "/v1/chat/completions", {
            "stream": True, "tools": [{"type": "function", "function": {"name": "shell"}}],
            "messages": [{"role": "user", "content": "RUN"}]})
        self.assertIn('"tool_calls"', body)
        self.assertIn('"name":"shell"', body)
        self.assertTrue(body.rstrip().endswith("data: [DONE]"))

    def test_tool_result_and_auxiliary_requests(self):
        _post(self.fixture.base, "/v1/chat/completions", {
            "stream": False, "messages": [{"role": "user", "content": "title please"}]})
        _post(self.fixture.base, "/v1/chat/completions", {
            "stream": False, "tools": [{"type": "function", "function": {"name": "bash"}}],
            "messages": [{"role": "user", "content": "RUN"},
                         {"role": "tool", "content": "hi"}]})
        main = self.fixture.main_requests()
        self.assertEqual(len(main), 1)
        self.assertEqual(main[0]["last_kind"], "tool")
        self.assertEqual(main[0]["reply"]["text"], "answered")
        self.assertFalse(self.fixture.requests[0]["main"])


class EnvironmentTest(unittest.TestCase):
    def test_fixture_env_keeps_its_registry_and_hides_herdr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "operator-bin"
            bin_dir.mkdir()
            for name in ("herdr", "git"):
                (bin_dir / name).write_text("#!/bin/sh\n")
            with unittest.mock.patch.dict("os.environ", {"PATH": str(bin_dir)}):
                env = hb._fixture_env(root / "fx")
            jobs = Path(env["AGENT_DISPATCH_JOBS"])
            self.assertTrue(jobs.is_file())
            self.assertTrue(str(jobs).startswith(str(root / "fx")))
            self.assertEqual(jobs.parent.stat().st_mode & 0o077, 0)
            shadow = Path(env["PATH"].split(":")[0])
            self.assertTrue((shadow / "git").exists())
            self.assertFalse((shadow / "herdr").exists())
            self.assertTrue(env["TMUX_TMPDIR"].startswith(str(root / "fx")))

    def test_fixture_process_scan_never_matches_the_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(hb.fixture_processes(Path(tmp) / "absent"), [])

    def test_markdown_table_has_one_row_per_scenario(self):
        rows = [{"harness": "claude", "scenario": "boot", "verdict": "pass", "notes": []},
                {"harness": "codex", "scenario": "boot", "verdict": "gap", "notes": ["x"]}]
        table = hb.render_markdown(rows)
        self.assertIn("| boot | pass | gap — x | - |", table)

    def test_gap_is_only_for_a_harness_without_a_declared_carrier(self):
        import harness_behavior_cases_a as cases
        receipt = cases.CompletionReceiptScenario()
        for harness in hb.HARNESSES:
            self.assertTrue(hb.declared_carrier(harness, receipt))
        self.assertTrue(hb.declared_carrier("claude", cases.StopWithRemainingActionScenario()))
        self.assertIsNone(hb.declared_carrier("claude", hb.BootScenario()))
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(hb, "SOURCE", Path(tmp)):
            self.assertIsNone(hb.declared_carrier("claude", receipt))


class PrivateTuiPaneEnvTest(unittest.TestCase):
    def test_exited_tui_does_not_type_into_the_remaining_shell(self):
        tui = hb.PrivateTui.__new__(hb.PrivateTui)
        tui.alive = unittest.mock.Mock(return_value=False)
        tui._tmux = unittest.mock.Mock()
        self.assertFalse(tui.type_text("SCENARIO-BOOT hello"))
        tui._tmux.assert_not_called()

    def test_the_tui_gets_the_tmux_and_pane_values_its_pane_provides(self):
        """A pane address (`%0@socket`) resolves only against the TUI's own TMUX/TMUX_PANE."""
        import shutil
        if not shutil.which("tmux"):
            self.skipTest("tmux is unavailable")
        with tempfile.TemporaryDirectory(prefix="hb-pane-env-") as raw:
            tui = hb.PrivateTui(Path(raw), {"PATH": "/usr/bin:/bin", "HOME": raw},
                                ["sh", "-c", 'echo "PANE=$TMUX_PANE SOCK=${TMUX%%,*} HOME=$HOME"'],
                                Path(raw))
            try:
                tui.start()
                self.assertTrue(hb.wait_for(lambda: "HOME=" in tui.screen(), 10), tui.screen())
                screen = tui.screen()
            finally:
                tui.stop()
        self.assertIn("PANE=%0", screen)
        self.assertIn("SOCK=" + str(tui.socket), screen)
        self.assertIn("HOME=" + raw, screen)  # the fixture env is still the only other input


class TuiStartupTest(unittest.TestCase):
    def test_codex_queue_sandbox_note_requires_a_mode_zero_directory(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw) / "codex-daemon-test"
            self.assertIsNone(hb._codex_queue_sandbox_note(directory))
            directory.mkdir()
            directory.chmod(0o700)
            self.assertIsNone(hb._codex_queue_sandbox_note(directory))
            directory.chmod(0)
            try:
                self.assertEqual(
                    hb._codex_queue_sandbox_note(directory),
                    f"{directory} is hidden by an enclosing Codex sandbox; run this row outside it",
                )
            finally:
                directory.chmod(0o700)

    def test_only_a_live_ready_tui_drives_the_scenario(self):
        for alive_values, expected, waits in (([False], "inconclusive", None),
                                              ([True, False], "inconclusive", None),
                                              ([True, True], "pass", None),
                                              ([True], "pass", [None, "ready"])):
            with self.subTest(alive_values=alive_values), tempfile.TemporaryDirectory() as raw:
                scenario = unittest.mock.Mock()
                scenario.name = "boot"
                scenario.surface = "tmux"
                scenario.needs_tui = True
                scenario.extra_argv.return_value = []
                scenario.drive.return_value = "pass"
                tui = unittest.mock.Mock()
                tui.alive.side_effect = alive_values
                tui.screen.return_value = ("context left " + "ready " * 10 + "\n"
                                           "queue socket unavailable\n"
                                           "HEARTING-SCENARIO-TUI-EXIT=17")
                scenario.make_tui.return_value = tui
                fixture = unittest.mock.Mock()
                fixture.requests = []
                home = unittest.mock.Mock()
                run = hb.Run("codex", scenario, Path(raw) / "out", False)
                waiter = unittest.mock.Mock(side_effect=waits) if waits else hb.wait_for
                with unittest.mock.patch.dict(os.environ, {"HEARTING_SCENARIO_TMP": raw}), \
                        unittest.mock.patch.object(hb, "native_binary", return_value="/bin/false"), \
                        unittest.mock.patch.object(hb, "InstalledHome", return_value=home), \
                        unittest.mock.patch.object(hb, "ModelFixture", return_value=fixture), \
                        unittest.mock.patch.object(hb, "retire_fixture_processes", return_value=[]), \
                        unittest.mock.patch.object(hb, "declared_carrier", return_value=None), \
                        unittest.mock.patch.object(hb, "wait_for", waiter), \
                        unittest.mock.patch.object(hb, "SESSION_SHELL", False), \
                        unittest.mock.patch.object(hb.Run, "_dismiss_startup"):
                    row = run.execute()
                self.assertEqual(row["verdict"], expected)
                if expected == "pass":
                    scenario.drive.assert_called_once_with(run)
                else:
                    self.assertIn("TUI exited before the first input", row["notes"])
                    self.assertIn("Exit code 17.", row["notes"][-1])
                    self.assertIn("queue socket unavailable", row["notes"][-1])
                    scenario.drive.assert_not_called()


class QuestionAnswerTest(unittest.TestCase):
    def test_answered_receipt_and_old_option_in_history_do_not_prove_delivery(self):
        import harness_behavior_cases_b as cb
        import harness_behavior_cases_e as ce

        qid = "S4:" + "a" * 64
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                scenario = cb.QuestionAnswerScenario()
                _name, arguments = cb.native_question().build("anthropic", [])
                history = json.dumps(arguments)
                self.assertIn("Alpha-route", history)
                requests = [{"main_index": 0, "text": history,
                             "last_text": f"Registered as Hearting question {qid}"}]
                run = unittest.mock.Mock()
                run.evidence = {}
                run.home = SimpleNamespace(env={"AGENT_HOME": tempfile.gettempdir()},
                                           workspace=tempfile.gettempdir())
                run.main_requests.side_effect = lambda: list(requests)

                def submit_answer(argv, **_kwargs):
                    answer = argv[argv.index("--text") + 1]
                    text = history + "\nSCENARIO-QUESTION anything new?"
                    if delivered:
                        text += "\nQuestion answer: " + answer
                    requests.append({"main_index": 1, "text": text})
                    return SimpleNamespace(returncode=0, stdout='{"state":"submitted"}', stderr="")

                with unittest.mock.patch.object(cb, "session_id", return_value="sid"), \
                        unittest.mock.patch.object(cb, "fixture_python", return_value={"lifecycle": "answered"}), \
                        unittest.mock.patch.object(cb.subprocess, "run", side_effect=submit_answer), \
                        unittest.mock.patch.object(ce, "prompt_until", return_value={}):
                    verdict = scenario.drive(run)
                self.assertEqual(verdict, "pass" if delivered else "fail")


class UnitContinueReceiptTest(unittest.TestCase):
    def test_end_notice_fields_belong_to_the_named_attempt(self):
        import harness_behavior_cases_unit_continue as uc

        scenario = uc.UnitContinueScenario()
        text = ("state=success attempt_id=att-first classification=success "
                "state=attention attempt_id=att-target reason=needs-attention "
                "required_action=inspect-terminal "
                "state=success attempt_id=att-target-extra classification=success "
                "[Completion summary]")
        with unittest.mock.patch.object(uc.unit, "resting_session_requests", return_value=[{"text": text}]):
            self.assertEqual(scenario.end_notices(None, "att-target"), [{
                "state": "attention", "classification": None, "reason": "needs-attention",
                "required_action": "inspect-terminal", "has_summary": False,
            }])


    def test_the_codex_envelope_reads_as_a_finished_turn_and_an_unfinished_one_does_not(self):
        import harness_behavior_cases_unit_continue as uc

        scenario = uc.UnitContinueScenario()
        settled = {"start_route": {"state": "completed"}, "supervisor": {"workflow_state": "COMPLETE"}}
        first = _envelope("att-first") + "\nOwner finished.\n[Completion summary] unit · route rt-1\n"
        for label, second, finished in (
                ("success", _envelope("att-second") + "\nTurn 2.\n[Completion summary] unit · route rt-1", True),
                ("no summary", _envelope("att-second") + "\nTurn 2.", False),
                ("attention", _envelope("att-second", "attention", "terminal-failure")
                 + "\n[Completion summary] unit · route rt-1", False),
                ("warning only", WARNING.format("att-second"), False)):
            with self.subTest(label), unittest.mock.patch.object(
                    uc.unit, "resting_session_requests", return_value=[{"text": first + second}]):
                notices = scenario.end_notices(None, "att-second")
                self.assertEqual(scenario.turn_reading({**settled, "notices": notices}, blocked=False), finished)


class CompletionReceiptReadingTest(unittest.TestCase):
    """Only the attempt's own completion receipt wakes the parent; a warning that names it does not."""

    def test_each_carriers_receipt_is_read_and_a_warning_or_another_attempt_is_not(self):
        import harness_behavior_cases_a as ca

        for text in (REWAKE_LINE.format("att-x"), DELIVERY_LINE.format("att-x"), _envelope("att-x"),
                     WARNING.format("att-x") + "\n" + DELIVERY_LINE.format("att-x")):
            with self.subTest(text[:40]):
                self.assertEqual(len(ca.CompletionReceipt("att-x").findall(text)), 1)
                self.assertEqual(ca.CompletionReceipt("att-y").findall(text), [])
        for text in (WARNING.format("att-x"), _envelope("att-x", "attention"),
                     DELIVERY_LINE.format("att-x").replace("=success", "=attention"),
                     REWAKE_LINE.format("att-x").replace("=success", "=attention"), "HB-REGISTERED att-x"):
            with self.subTest(text[:40]):
                self.assertEqual(ca.CompletionReceipt("att-x").findall(text), [])

    def test_the_receipt_is_read_wherever_the_carrier_puts_it_and_only_for_its_attempt(self):
        import harness_behavior_cases_a as ca

        summary = "\nOwner finished.\n[Completion summary] unit · route rt-1\nResult: Done — {0}\n"
        text = (DELIVERY_LINE.format("att-one") + summary.format("one") + _envelope("att-two") + summary.format("two")
                + "user\n↳ Work done: one")
        self.assertIn("Result: Done — one", ca.receipt_text(text, "att-one"))
        self.assertNotIn("Result: Done — two", ca.receipt_text(text, "att-one"))
        self.assertIn("Result: Done — two", ca.receipt_text(text, "att-two"))
        self.assertEqual(ca.receipt_text(WARNING.format("att-one") + summary.format("one"), "att-one"), "")

    def test_completion_receipt_does_not_pass_on_a_warning_alone(self):
        import harness_behavior_cases_a as ca

        for wake, expected in ((WARNING, "gap"), (DELIVERY_LINE, "pass")):
            with self.subTest(expected):
                scenario = ca.CompletionReceiptScenario()
                requests = []
                script = scenario.script(None)

                def ask(text, kind="user"):
                    record = {"main_index": len(requests), "at": 1.0, "last_text": text, "last_kind": kind,
                              "text": "\n".join([r["last_text"] for r in requests] + [text])}
                    reply = script(record, requests)
                    requests.append({**record, "reply": {"text": reply.text, "shell": reply.shell}})
                    if reply.shell:
                        ask(f"{scenario.NEXT}-42" if scenario.NEXT in reply.shell else "HB-REGISTERED", "tool")

                run = unittest.mock.Mock()
                run.evidence, run.harness = {}, "codex"
                run.main_requests.side_effect = lambda: list(requests)
                run.prompt.side_effect = ask

                def helper(_run, action):
                    if action == "complete":
                        ask(wake.format(scenario.attempt))
                    return {}
                with unittest.mock.patch.object(ca, "_helper", side_effect=helper), \
                        unittest.mock.patch.object(ca, "_shell", return_value="register"), \
                        unittest.mock.patch.object(ca, "wait_for", side_effect=lambda f, *_: f()), \
                        unittest.mock.patch.object(ca.time, "sleep"):
                    self.assertEqual(scenario.drive(run), expected)


class StatusFooterPanelTest(unittest.TestCase):
    """The panel's QUESTIONS title and guide line against the shared cache's `<all> <this session>` counts."""

    @staticmethod
    def panel(title, guide):
        return f"answer │ ╭─ {title}QUESTIONS ─────── ›─╮\n       │ │ {guide} │\n       │ ╰──────╯"

    def test_the_panel_counts_must_be_the_shared_caches(self):
        import harness_behavior_cases_status_footer as footer

        ours = self.panel("1 ", "1 QUESTIONS · answer below")
        for screen, counts, badges, expected in (
                (ours, "? 1", 0, "pass"),
                (self.panel("1 ", "1 QUESTIONS · 아래 입력창에 답"), "3 1", 1, "pass"),
                (self.panel("2 ", "2 QUESTIONS · answer below"), "2 1", 0, "fail"),     # another count than the cache's
                (self.panel("1 ", "2 QUESTIONS · answer below"), "2 1", 0, "fail"),
                (ours, "? 1", 2, "fail"),                                               # native rows repeat the badge
                (self.panel("", "no wait"), "? 1", 0, "gap"),                           # the title without a count
                ("a screen with no panel", "? 1", 0, "gap")):
            with self.subTest(counts=counts, expected=expected):
                self.assertEqual(footer.panel_verdict(footer.panel_waits(screen), counts, badges), expected)


class TidyContinueCaseTest(unittest.TestCase):
    """The session-tidy continue scenarios register and patch the shared child helper."""

    def test_registered_and_routed_helper_patch_applies(self):
        import harness_behavior_cases_a as ca
        import harness_behavior_cases_tidy as tidy
        hb._load_extra()
        names = [cls.name for cls in tidy.SCENARIOS]
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertIn(name, hb.SCENARIOS)
            # The fixture root name carries the scenario; a Herdr client socket under it
            # must stay within the UNIX socket path limit.
            sock = f"/tmp/hb-opencode-{name}-xxxxxxxx/home/.config/herdr/herdr-client.sock"
            self.assertLess(len(sock), 104)
        self.assertEqual(ca.FX_HELPER.count(tidy.ROUTED_PATCH[0]), 1)
        patched = ca.FX_HELPER.replace(tidy.ROUTED_PATCH[0], tidy.ROUTED_PATCH[1], 1)
        compile(patched, "hb_fx.py", "exec")
        self.assertIn('"worker_type=frame"', patched)
        self.assertIn('f"route_file={routed}"', patched)
        compile(tidy.SAMPLER, "continue-look-sampler", "exec")   # runs as `python3 -c`
        compile(tidy.DRAFT_DIAG, "draft-diag", "exec")


    @unittest.skipUnless(Path("/proc/self/stat").exists(), "the fixture child is read through /proc")
    def test_the_registered_child_reads_as_a_confirmed_running_worker(self):
        """Otherwise a Codex parent's two-second check sends a `join-deadline` notice for it."""
        import signal
        import subprocess
        import dispatch_supervision
        import harness_behavior_cases_tidy as tidy
        from harness_capabilities import session_env

        for harness in hb.HARNESSES:
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as raw:
                root, attempt = Path(raw), "att-tidyc-" + "0" * 20
                env = {**os.environ, "AGENT_HOME": str(hb.SOURCE), "HARNESS_STATE_ROOT": str(root / "state"),
                       session_env()[harness][0]: "01a2b896-525e-7970-acb2-9488d3b82840"}
                run = SimpleNamespace(home=SimpleNamespace(root=root, env=env), harness=harness, evidence={})
                tidy.install_helper(run, attempt)
                done = subprocess.run([sys.executable, str(root / "hb_fx.py"), "register", "routed", "nocarrier"],
                                      env=env, cwd=raw, text=True, capture_output=True, timeout=60)
                self.assertIn("HB-REGISTERED", done.stdout, done.stderr)
                child = json.loads((root / "hb_fx_state.json").read_text(encoding="utf-8"))["child_pid"]
                try:
                    self.assertEqual(dispatch_supervision.confirmed_execution_attempts(
                        run.evidence["jobs"], [attempt]), {attempt})
                finally:
                    os.killpg(child, signal.SIGTERM)


class MakeTuiTest(unittest.TestCase):
    def test_the_running_modules_terminal_and_surface_are_used(self):
        """A companion module patches ``PrivateTui`` on the module whose Run executes
        (``__main__`` as a script); the base ``make_tui`` must build that one."""
        import types
        fake = types.ModuleType("hb_running_fixture")
        fake.SURFACE = "tmux"
        fake.PrivateTui = lambda *args: ("patched", args)
        fake.PrivateHerdrTui = lambda *args: ("herdr", args)
        run_cls = type("Run", (), {"__module__": fake.__name__})
        run = run_cls()
        run.home = types.SimpleNamespace(env={}, workspace=Path("/w"))
        run.harness = "codex"
        with unittest.mock.patch.dict(sys.modules, {fake.__name__: fake}):
            self.assertEqual(hb.Scenario().make_tui(run, Path("/r"), ["x"])[0], "patched")
            fake.SURFACE = "herdr"
            self.assertEqual(hb.Scenario().make_tui(run, Path("/r"), ["x"])[0], "herdr")
            # A tmux-only factory left by a companion is not consumed on Herdr: the class
            # comes back, so the next run's companion subclasses a class, not a function.
            fake._TMUX_TUI = type("Tmux", (), {})
            hb.Scenario().make_tui(run, Path("/r"), ["x"])
            self.assertIs(fake.PrivateTui, fake._TMUX_TUI)

    def test_herdr_settle_uses_the_tmux_class_even_when_the_name_is_a_factory(self):
        """``--surface herdr`` retire died with ``'function' object has no attribute 'settle'``."""
        tui = hb.PrivateHerdrTui.__new__(hb.PrivateHerdrTui)
        screens = iter(["a", "b", "b", "b", "b", "b", "b", "b"])
        tui.screen = lambda: next(screens, "b")
        with unittest.mock.patch.object(hb, "PrivateTui", lambda *a, **k: None), \
                unittest.mock.patch.object(hb.time, "sleep", lambda _s: None):
            self.assertTrue(tui.settle(quiet=0, timeout=5))


class TidyCompactFlowTest(unittest.TestCase):
    """The tidy-compact oracle reads every input that reached the model, and the
    harness's own tool-less compaction request is a summary request, not a title."""

    def setUp(self):
        import harness_behavior_cases_tidy_compact as tc
        self.tc = tc

    def test_compaction_fails_if_the_window_moves_to_another_session(self):
        tc = self.tc
        original = "ses-original"
        for current in (original, "ses-replacement"):
            with self.subTest(current=current), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                ledgers = root / "session-tidy" / "sessions"
                ledgers.mkdir(parents=True)
                seat = ledgers / "seat.jsonl"
                harness = "opencode"

                def entry(sid, at):
                    return json.dumps({"harness": harness, "sid": sid, "event": "start", "ts": at}) + "\n"

                seat.write_text(entry(original, 1), encoding="utf-8")
                scenario = tc.TidyCompact()
                requests = [{"main": True, "last_kind": "tool",
                             "last_text": "clear=scheduled FX-TIDY-RC=0", "text": ""}]
                run = unittest.mock.Mock()
                run.harness = harness
                run.evidence = {}
                run.home = SimpleNamespace(env={"HARNESS_STATE_ROOT": str(root)})
                run.fixture = SimpleNamespace(requests=requests, lock=contextlib.nullcontext())
                run.main_requests.side_effect = lambda: list(requests)
                booking = {
                    "status": "cleared", "sid": original, "new_session": original,
                    "seat": {"kind": "pane", "key": seat.stem},
                    "clear_claim": {"command": "compact"}, "continued": {"state": "sent"},
                }

                def helper(_run, action):
                    if action == "complete":
                        with seat.open("a", encoding="utf-8") as ledger:
                            ledger.write(entry(current, 2))
                        (ledgers / "title-helper.jsonl").write_text(entry("ses-title-helper", 3), encoding="utf-8")
                        requests.append({"main": True, "at": 101, "text": DELIVERY_LINE.format(scenario.attempt)
                                         + f" {tc.NEXT}-42"})
                    return {}

                with unittest.mock.patch.object(scenario, "_booking", return_value=booking), \
                        unittest.mock.patch.object(tc.ca, "_helper", side_effect=helper), \
                        unittest.mock.patch.object(tc, "_tags", return_value={original: "7"}), \
                        unittest.mock.patch.object(tc, "_tui_surface", return_value={"kind": "tmux"}), \
                        unittest.mock.patch.object(tc, "read_flow", return_value={
                            "resumed_untyped": True, "card_on_resume": True, "one_resumption": True,
                        }), \
                        unittest.mock.patch.object(tc, "wait_for", side_effect=lambda f, *_: f()), \
                        unittest.mock.patch.object(tc.time, "sleep"), \
                        unittest.mock.patch.object(tc.time, "time", return_value=100):
                    verdict = scenario.drive(run)
                self.assertEqual(run.evidence["sid_at_end"], current)
                self.assertEqual(verdict, "pass" if current == original else "fail")

    def test_user_inputs_cover_every_user_item_of_each_protocol(self):
        self.assertEqual(hb._user_inputs({"input": [
            {"type": "message", "id": "msg_1", "role": "user",
             "content": [{"type": "input_text", "text": "이어서해"}]},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "card"}]},
            {"type": "function_call_output", "output": "x"}]}, "responses"),
            [{"id": "msg_1", "text": "이어서해"}])
        self.assertEqual(hb._user_inputs({"messages": [
            {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "이어서해"},
                                         {"type": "tool_result", "content": "r"}]},
            {"role": "assistant", "content": "x"}]}, "anthropic"),
            [{"id": None, "text": "a"}, {"id": None, "text": "이어서해"}])
        self.assertEqual(hb._user_inputs({"messages": [{"role": "user", "content": "go"}]}, "chat"),
                         [{"id": None, "text": "go"}])

    def test_a_tool_less_compaction_request_gets_the_scenario_summary(self):
        side = self.tc.TidyCompact().side_script(None)
        fixture = hb.ModelFixture(lambda record, earlier: hb.Reply("main"), side)
        try:
            _post(fixture.base, "/v1/chat/completions", {"stream": False, "messages": [
                {"role": "user", "content": "Be concise ... seamlessly continue the work."}]})
            _post(fixture.base, "/v1/chat/completions", {"stream": False, "messages": [
                {"role": "user", "content": "Generate a title"}]})
        finally:
            fixture.close()
        replies = [r["reply"]["text"] for r in fixture.requests]
        self.assertIn(self.tc.SUMMARY_TAG, replies[0])
        self.assertEqual(replies[1], "fixture title")

    def _flow(self, continues, receipt):
        tc = self.tc

        def rec(main, index, kind, last, inputs, at, text=""):
            return {"main": main, "main_index": index, "last_kind": kind, "last_text": last,
                    "protocol": "responses", "at": at, "reply": {},
                    "text": "\n".join([text] + [t for _i, t in inputs]),
                    "user_inputs": [{"id": i, "text": t} for i, t in inputs]}
        start = [("m0", f"$session-tidy {tc.START}")]
        requests = [rec(True, 0, "user", "go", start, 1),
                    rec(True, 1, "tool", "FX-TIDY-RC=0", start, 2),
                    rec(False, None, "user", "seamlessly continue the work.", [], 3)]
        history = list(start) + [("sum", "Another language model started to solve")]
        at = 4
        for n in range(continues):
            history.append((f"c{n}", tc.CONTINUE_TEXT))
            # The continue is followed in the same request by a developer notice.
            requests.append(rec(True, 2 + n, "developer", "card notice", history, at,
                                text=tc.CARD_MARK))
            at += 1
        history.append(("p", "SCENARIO-TIDYK-PROBE 왜?"))
        requests.append(rec(True, 9, "user", "probe", history, at))
        history.append(("c-late", tc.CONTINUE_TEXT))
        requests.append(rec(True, 10, "user", "late", history, at + 1, text=tc.CARD_MARK))
        return tc.read_flow(requests, {"continued": receipt})

    def test_a_continue_followed_by_a_developer_notice_is_one_resumption(self):
        flow = self._flow(1, {"state": "pending", "reason": "native-queue-accepted"})
        self.assertEqual(flow["compaction_requests"], 1)
        self.assertEqual(flow["compaction_main"], [False])
        self.assertEqual(flow["continue_inputs"], [{"main_index": 2, "has_card": True}])
        self.assertTrue(flow["one_resumption"] and flow["card_on_resume"])
        self.assertEqual(flow["late_extra_continue"], "unobserved")    # unsettled receipt, not absence
        self.assertEqual(flow["tidy_turn_requests"], 2)

    def test_two_continues_fail_and_none_needs_the_skip_reason(self):
        self.assertFalse(self._flow(2, {"state": "sent", "reason": ""})["one_resumption"])
        self.assertFalse(self._flow(0, {"state": "sent", "reason": ""})["one_resumption"])
        flow = self._flow(0, {"state": "skipped", "reason": "card-taken"})
        self.assertEqual(flow["late_extra_continue"], "none")
        self.assertFalse(flow["resumed_untyped"])              # nothing untyped before the probe

    def test_stored_records_without_user_inputs_read_the_flattened_text(self):
        record = {"protocol": "responses", "text": (
            "message\nmsg_a\nuser\ninput_text\n$session-tidy go\n"
            "message\nmsg_b\nuser\ninput_text\n이어서해\nmessage\nmsg_c\ndeveloper\ninput_text\ncard")}
        self.assertEqual(self.tc._inputs(record),
                         [("msg_a", "$session-tidy go"), ("msg_b", "이어서해")])
        claude = {"protocol": "anthropic", "text": "user\ntext\n이어서해\nsystem\ntext\nx"}
        self.assertEqual(len(self.tc._inputs(claude)), 1)

    def test_queued_start_holds_the_first_new_turn_after_the_keys_were_held(self):
        """``tidy-compact-queued-start``: the turn that starts while the /compact keys wait
        is held at the model, once; its steward is the stock one with that one wrapper."""
        from types import SimpleNamespace
        tc = self.tc
        with tempfile.TemporaryDirectory() as tmp:
            run = SimpleNamespace(home=SimpleNamespace(
                env={"XDG_STATE_HOME": str(Path(tmp) / "state")}, root=Path(tmp)))
            scenario = tc.TidyCompactQueuedStart()
            marks = scenario.marks(run)
            marks.mkdir(parents=True)
            answer = scenario.script(run)

            def record(kind):
                return {"last_kind": kind, "last_text": "x", "text": "x", "user_inputs": [],
                        "main_index": 3}
            self.assertIsNone(answer(record("user"), []).gate)     # nothing held before the keys
            (marks / "armed").write_text("1")
            self.assertIsNone(answer(record("tool"), []).gate)     # a tool result starts no turn
            self.assertIs(answer(record("developer"), []).gate, scenario.release)
            self.assertTrue((marks / "running").exists())
            self.assertIsNone(answer(record("user"), []).gate)     # only the first turn
            source = tc.QUEUED_START_STEWARD.format(
                python=sys.executable, util=str(Path(hb.__file__).resolve().parent), marks=str(marks))
            compile(source, "queued-start-steward", "exec")
            self.assertIn("steward._herdr_prompt = queued_start", source)


class TidySteerOracleTest(unittest.TestCase):
    """``tidy-steer``: a mid-turn text counts as inside the turn only when every request from the
    one answered with the slow shell call up to it was answered with a tool call."""

    def setUp(self):
        import harness_behavior_cases_tidy_steer as ts
        self.ts = ts

    def request(self, last_text, text, shell=None):
        return {"last_text": last_text, "text": text, "last_kind": "user",
                "reply": {"text": "" if shell else "answer", "shell": shell}}

    def test_a_text_absorbed_with_the_tool_result_is_mid_turn(self):
        ts = self.ts
        requests = [self.request(ts.FIRST, ts.FIRST, shell="sleep"),
                    self.request(ts.MID, ts.FIRST + ts.MID)]
        self.assertTrue(ts._mid_turn(requests, ts.FIRST, ts.MID)["mid_turn"])

    def test_a_text_held_until_the_turn_answered_is_not(self):
        ts = self.ts
        requests = [self.request(ts.FIRST, ts.FIRST, shell="sleep"),
                    self.request("DONE", ts.FIRST),
                    self.request(ts.MID, ts.FIRST + ts.MID)]
        self.assertFalse(ts._mid_turn(requests, ts.FIRST, ts.MID)["mid_turn"])
        self.assertIsNone(ts._mid_turn(requests[:2], ts.FIRST, ts.MID)["mid_turn"])

    def test_each_turn_runs_its_slow_shell_once(self):
        ts = self.ts
        answer = ts.TidySteerScenario().script(None)
        first = answer({"last_kind": "user", "last_text": ts.FIRST, "main_index": 0}, [])
        self.assertIn(ts.FIRST, first.shell)
        earlier = [{"reply": first.as_dict()}]
        self.assertIsNone(answer({"last_kind": "user", "last_text": ts.FIRST, "main_index": 1}, earlier).shell)
        self.assertIsNone(answer({"last_kind": "tool", "last_text": ts.SECOND, "main_index": 1}, earlier).shell)


class TidySteerDriveTest(unittest.TestCase):
    """``tidy-steer`` ``drive`` on a synthetic run: one ``[user]`` line passes only when the text was
    measured mid-turn; a text that went into the next turn, an unidentified turn, an unconfirmed
    submit, or a first prompt that went in twice is ``error``; a measured miss stays ``gap``/``fail``."""

    def setUp(self):
        import harness_behavior_cases_tidy_steer as ts
        self.ts = ts

    def req(self, last_text, inputs, shell=False, kind="user"):
        return {"last_text": last_text, "text": "\n".join(inputs), "last_kind": kind,
                "user_inputs": [{"id": None, "text": t} for t in inputs],
                "reply": {"text": "" if shell else "answer", "shell": "sleep 20" if shell else None}}

    def drive(self, requests, tidy_lines, typed_visible=True):
        from types import SimpleNamespace
        ts = self.ts
        notes = []
        run = SimpleNamespace(harness="claude", binary="fixture-cli", evidence={}, note=notes.append,
                              home=SimpleNamespace(env={}, workspace=Path("/w"), root=Path("/r")),
                              main_requests=lambda: list(requests))
        scenario = ts.TidySteerScenario()
        scenario._turn = lambda _run, first, typed: {"submitted_at": 0.0, "typed_visible": typed_visible,
                                                     "answered": True}
        scenario._tidy_input = lambda _run, sid: {"source": "", "error": "", "rows": len(tidy_lines),
                                                  "eof": True, "text": "\n".join(tidy_lines)}
        with unittest.mock.patch.object(ts.cc, "native_session_id", lambda _run: "sid-1"), \
                unittest.mock.patch.object(ts.subprocess, "run",
                                           lambda *a, **k: SimpleNamespace(stdout="fixture 1\n")):
            verdict = scenario.drive(run)
        return verdict, run.evidence["probes"]["tui"], notes

    def test_measured_mid_turn_text_read_once_passes(self):
        ts = self.ts
        first = f"{ts.FIRST} run the slow step"
        requests = [self.req(first, [first], shell=True),
                    self.req(ts.MID, [first, ts.MID], kind="tool")]
        verdict, probe, notes = self.drive(requests, [f"[user] {first}", "[assistant] ok", f"[user] {ts.MID}"])
        self.assertEqual(verdict, "pass")
        self.assertEqual((probe["mid_turn"], probe["first_prompt_inputs"], probe["unmeasured"]), (True, 1, []))
        self.assertEqual(notes, [])

    def test_a_line_that_proves_nothing_mid_turn_is_error(self):
        ts = self.ts
        first = f"{ts.FIRST} run the slow step"
        tidy = [f"[user] {first}", f"[user] {ts.MID}"]
        cases = {
            # The shell result was answered (the turn ended) before the text came in.
            "next-turn": ([self.req(first, [first], shell=True), self.req("DONE", [first], kind="tool"),
                           self.req(ts.MID, [first, ts.MID])], tidy, True, ["next-turn"]),
            # The first prompt was typed again after Escape: that turn ended and the text began a new one.
            "retry": ([self.req(first, [first], shell=True), self.req(first, [first, first]),
                       self.req(ts.MID, [first, first, ts.MID])], tidy + [f"[user] {first}"], True,
                      ["next-turn", "first-prompt-repeated"]),
            # Twice into the model even though every request until the text ran the shell.
            "repeated": ([self.req(first, [first], shell=True), self.req(first, [first, first], shell=True),
                          self.req(ts.MID, [first, first, ts.MID], kind="tool")], tidy, True,
                         ["first-prompt-repeated"]),
            # No request began the slow call for the first prompt.
            "unidentified": ([self.req(first, [first]), self.req(ts.MID, [first, ts.MID])], tidy, True,
                             ["turn-unidentified"]),
            # The one Enter went in without the text seen in the composer.
            "unconfirmed": ([self.req(first, [first], shell=True), self.req(ts.MID, [first, ts.MID], kind="tool")],
                            tidy, False, ["submit-unconfirmed"]),
            "not-reached": ([self.req(first, [first], shell=True), self.req("DONE", [first], kind="tool")],
                            [f"[user] {first}"], True, ["not-reached"]),
        }
        for name, (requests, lines, typed, reasons) in cases.items():
            with self.subTest(name):
                verdict, probe, notes = self.drive(requests, lines, typed)
                self.assertEqual(verdict, "error")
                self.assertEqual(probe["unmeasured"], reasons)
                self.assertEqual(notes, [f"tui: not measured mid-turn ({', '.join(reasons)})"])

    def test_a_measured_text_missing_or_read_twice_keeps_its_failure(self):
        ts = self.ts
        first = f"{ts.FIRST} run the slow step"
        requests = [self.req(first, [first], shell=True), self.req(ts.MID, [first, ts.MID], kind="tool")]
        self.assertEqual(self.drive(requests, [f"[user] {first}", f"[assistant] {ts.MID}"])[0], "gap")
        # A record that keeps every person row twice is the product's duplicate, not a repeated submit.
        verdict, probe, _ = self.drive(requests, [f"[user] {first}", f"[user] {ts.MID}"] * 2)
        self.assertEqual((verdict, probe["first_prompt_inputs"], probe["unmeasured"]), ("fail", 1, []))


if __name__ == "__main__":
    unittest.main()
