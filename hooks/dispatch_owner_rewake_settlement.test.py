#!/usr/bin/env python3
"""The Claude hook waits for a run whose settlement only its own call performs.

A finished owner with ``workflow_completion=runtime-v1`` reads as pending until
`ensure_completion_record` settles it, and the hook used to make that call only after
its wait had already answered ``ready`` (2026-12-22: nine owners closed, no record, no
wake until the six-hour limit). These tests keep the answer real: the row, the
settlement, the record and the runner's own readiness pass are the product's functions,
and only the runner process and Claude Code itself are stood in for.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rewake = _load("dispatch_owner_rewake_settlement_hook", ROOT / "hooks/dispatch-owner-rewake.py")
prompt_hook = _load("dispatch_owner_rewake_settlement_prompt", ROOT / "hooks/dispatch-session-sweep.py")
boundary_hook = _load("dispatch_owner_rewake_settlement_boundary", ROOT / "hooks/peer-message-record.py")
steward = _load("dispatch_owner_rewake_settlement_steward", ROOT / "utilities/peer-steward.py")
OWNER = _load("dispatch_owner_rewake_settlement_owner", ROOT / "utilities/dispatch_terminal_commit.test.py")
pending = rewake.pending_delivery

SESSION = "fixture-parent"


class SettledByTheWaitingHookTest(unittest.TestCase):
    """One closed runtime-v1 owner, waited on by the real hook and read by the real runner pass."""

    WAIT_SECONDS = 120   # a bound for a loaded test host; every wait here ends on its own answer

    def setUp(self):
        case = OWNER.CarrierRecordApprovalTest(
            "test_unapproved_results_never_become_a_record_then_approval_makes_exactly_one")
        self.addCleanup(case.doCleanups)
        _fixture, _route, self.jobs, self.owner, self.meta = case._owner("claude", "claude-parent-runtime")
        self.state = self.jobs.resolve().parent
        self.assertEqual(self.meta["workflow_completion"], "runtime-v1")
        self.assertEqual(self.meta["parent_sid"], SESSION)
        self.launch = rewake.Launch(attempt_id=self.owner, jobs=self.jobs, session_id=SESSION)
        self.claude_home = self.state / "claude-home"
        self.transcript_path = self.claude_home / "projects" / "fixture" / (SESSION + ".jsonl")
        self.transcript_path.parent.mkdir(parents=True)
        self.transcript_path.write_text("", encoding="utf-8")
        environment = mock.patch.dict(os.environ, {
            "AGENT_HOME": str(ROOT), "AGENT_DISPATCH_JOBS": str(self.jobs),
            "CLAUDE_CONFIG_DIR": str(self.claude_home),
            "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1",
            "AGENT_CLAUDE_REWAKE_MAX_SECONDS": str(self.WAIT_SECONDS)})
        environment.start()
        self.addCleanup(environment.stop)

    def records(self):
        record = pending.read(self.state, SESSION, self.meta["delivery_id"])
        return [] if record is None else [record]

    @contextlib.contextmanager
    def runner(self, between=lambda: None):
        """The resident runner's readiness pass, run between two looks of the waiting hook.

        ``between`` stands for whatever else happens in the session meanwhile."""
        from dispatch_contract import process_start_ticks
        from peer_read_context import PeerReadContext
        from runtime_observation import ObservationContext
        real_sleep = time.sleep

        def one_pass(seconds=0.0):
            store = rewake.peer_obligations.ObligationStore(self.state)
            steward.shared_readiness.publish_runner_incarnation(
                store.root, os.getpid(), str(process_start_ticks(os.getpid())), "runner-fixture")
            steward._reconcile_readiness_observations(
                store, store.list(kinds={steward.shared_readiness.DUTY_KIND}),
                read_context=PeerReadContext(registry_append_only=True),
                observation_context=ObservationContext(), incarnation="runner-fixture")
            between()
            real_sleep(min(seconds, 0.05))

        with mock.patch.object(rewake.shared_readiness, "wake_runner"), \
             mock.patch.object(rewake.peer_obligations, "ensure_normal_runner", return_value=True), \
             mock.patch.object(rewake.peer_obligations, "retain_registered_completion"), \
             mock.patch.object(rewake.time, "sleep", side_effect=one_pass):
            yield

    def wait(self):
        with self.runner():
            return rewake._wait_for_shared_attempt(self.launch)

    def carry(self, between=lambda: None):
        """The whole hook process for this run: ``(exit code, what Claude Code is handed)``."""
        claim = rewake.claim_arm(self.jobs, self.owner, SESSION, fresh=True)
        self.assertIsInstance(claim, rewake.ArmClaim)
        stdout, stderr = io.StringIO(), io.StringIO()
        with self.runner(between), \
             mock.patch.object(rewake, "_incarnation_binding_matches", return_value=True), \
             mock.patch.object(rewake.sys, "stdout", stdout), mock.patch.object(rewake.sys, "stderr", stderr):
            code = rewake._observe_carrier(self.launch, claim, {})
        return code, stderr.getvalue()

    def transcript(self, *events):
        with self.transcript_path.open("a", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps({"sessionId": SESSION, **event}, ensure_ascii=False) + "\n")

    def tool_running(self):
        self.transcript({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1"}]}})

    def tool_returned(self):
        self.transcript({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}})

    def payload(self, event, **extra):
        return {"session_id": SESSION, "hook_event_name": event, "prompt_id": "prompt-fixture",
                "transcript_path": str(self.transcript_path), "cwd": str(self.state), **extra}

    def prompt(self, text):
        """What the prompt hook adds to the prompt Claude Code is taking."""
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            prompt_hook._process_session(self.payload("UserPromptSubmit", prompt=text), SESSION)
        return stdout.getvalue()

    def stop(self):
        class Out(io.StringIO):
            flushed = False

            def flush(self):
                self.flushed = True
        out = Out()
        with mock.patch.object(boundary_hook, "_STARTED", time.monotonic()):   # one process per Stop
            boundary_hook.handle_stop(self.payload("Stop"), out)
        return out.getvalue()

    @staticmethod
    def notification(text):
        return ("<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n"
                "<system-reminder>\n" + text + "\n</system-reminder>")

    def lease_expired(self):
        """The rewake's claim lease has run out, as it does behind any longer tool call."""
        ahead = self.records()[0]["claim_deadline_ns"] - time.monotonic_ns() + 1
        real = time.monotonic_ns
        return mock.patch.object(time, "monotonic_ns", side_effect=lambda: real() + ahead)

    def test_the_wait_settles_the_closed_run_and_ends_ready_with_its_one_record(self):
        self.assertEqual(self.records(), [])
        self.assertEqual((self.wait(), len(self.records())), (("ready", "terminal-quiescent"), 1))
        self.assertEqual(self.records()[0]["state"], "pending")   # made, not yet claimed by anyone

    def test_a_run_that_is_still_open_is_never_asked_for_a_record(self):
        row = self.jobs.read_text(encoding="utf-8").splitlines()
        reopened = ["\t".join([*line.split("\t")[:1], "open", *line.split("\t")[2:]])
                    if f"attempt_id={self.owner}," in line else line for line in row]
        self.jobs.write_text("\n".join(reopened) + "\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_MAX_SECONDS": "3"}), \
             mock.patch.object(rewake, "ensure_completion_record") as creator:
            state, _reason = self.wait()
        self.assertEqual((state, self.records()), ("timeout", []))
        creator.assert_not_called()

    def test_a_run_whose_processes_are_still_draining_settles_once_they_are_gone(self):
        contract = OWNER.T.dispatch_contract
        from dispatch_contract_process import ProcessQuiescence
        real, asked = contract.attempt_process_quiescence, []

        def draining(*args, **kwargs):
            asked.append(len(self.records()))
            return (ProcessQuiescence("live", "attempt-process-group-live") if len(asked) <= 2
                    else real(*args, **kwargs))

        with mock.patch.object(contract, "attempt_process_quiescence", side_effect=draining):
            state, _reason = self.wait()
        self.assertEqual(asked[:3], [0, 0, 0])   # refused while they lived, no record made
        self.assertEqual((state, len(self.records())), ("ready", 1))

    def test_the_hook_wakes_the_parent_once_and_the_receipt_settles_it(self):
        code, body = self.carry()
        self.assertEqual(code, 2)
        self.assertEqual(body.count("HEARTING_RECEIPT_V1"), 1)
        self.assertEqual(self.records()[0]["state"], "sent-ambiguous")
        self.assertEqual(self.prompt(self.notification(body)), "")   # the turn the wake opens
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_wake_queued_behind_a_long_tool_is_not_carried_again_by_the_prompts_taken_with_it(self):
        # 2026-12-22 12:26-12:30: seven wakes waited behind one long tool call, and the prompt
        # hook of whatever else left the queue with them carried each completion again.
        self.tool_running()
        code, body = self.carry()
        self.assertEqual(code, 2)
        self.tool_returned()
        with self.lease_expired():
            for taken in ("사람 입력(작업 중): 이것도 봐 줘.", self.notification("another run's completion")):
                with self.subTest(taken=taken[:20]):
                    self.assertEqual(self.prompt(taken), "")
            self.transcript({"type": "attachment", "attachment": {
                "type": "queued_command", "commandMode": "task-notification",
                "prompt": self.notification(body), "origin": {"kind": "task-notification"}}})
            self.assertNotIn(self.owner, self.stop())
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_queued_wake_that_never_arrives_is_made_up_by_the_same_turns_stop(self):
        self.tool_running()
        self.assertEqual(self.carry()[0], 2)
        self.tool_returned()
        with self.lease_expired():
            self.assertEqual(self.prompt("사람 입력(작업 중): 이것도 봐 줘."), "")
            self.assertIn(self.meta["delivery_id"], self.stop())

    def test_a_wake_lost_with_a_cut_turn_is_carried_by_the_next_prompt(self):
        self.tool_running()
        self.assertEqual(self.carry()[0], 2)
        self.tool_returned()
        self.transcript({"type": "user", "message": {"content": [
            {"type": "text", "text": "[Request interrupted by user for tool use]"}]}})
        with self.lease_expired():
            self.assertIn(self.meta["delivery_id"], self.prompt("어떻게 됐어?"))
        self.assertEqual(self.records()[0]["state"], "acked")

    def test_a_person_who_goes_on_first_gets_the_completion_and_the_hook_stays_silent(self):
        self.transcript({"type": "assistant", "message": {"content": [{"type": "text", "text": "기다립니다."}]}})
        shown = []

        def person_types():
            if self.records() and not shown:
                shown.append(self.prompt("어떻게 됐어?"))

        code, body = self.carry(person_types)
        self.assertEqual(len(shown), 1)
        self.assertIn(self.meta["delivery_id"], shown[0])
        self.assertEqual((code, body), (0, ""))
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))


if __name__ == "__main__":
    unittest.main()
