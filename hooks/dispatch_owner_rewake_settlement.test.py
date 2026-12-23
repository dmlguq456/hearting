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
import datetime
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
import dispatch_completion_join as JOIN  # noqa: E402
import peer_address  # noqa: E402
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
    def runner(self, between=lambda: None, *, retained=False):
        """The resident runner's readiness pass, run between two looks of the waiting hook.

        ``between`` stands for whatever else happens in the session meanwhile; ``retained``
        lets the hook leave its real completion duty in the runner's store."""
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
             (contextlib.nullcontext() if retained else
              mock.patch.object(rewake.peer_obligations, "retain_registered_completion")), \
             mock.patch.object(rewake.time, "sleep", side_effect=one_pass):
            yield

    def wait(self):
        with self.runner():
            return rewake._wait_for_shared_attempt(self.launch)

    def carry(self, between=lambda: None, *, retained=False):
        """The whole hook process for this run: ``(exit code, what Claude Code is handed)``."""
        return self.carry_claimed(self.arm(self.owner), between, retained=retained)

    def carry_claimed(self, claim, between=lambda: None, *, retained=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        with self.runner(between, retained=retained), \
             mock.patch.object(rewake, "_incarnation_binding_matches", return_value=True), \
             mock.patch.object(rewake.sys, "stdout", stdout), mock.patch.object(rewake.sys, "stderr", stderr):
            code = rewake._observe_carrier(self.launch, claim, {})
        return code, stderr.getvalue()

    def hook_process_gone(self, attempt_id):
        for memory in (rewake._RECORD_MEMOS, rewake._PROBE_DIRECTORY_MTIME, rewake._PROBE_NEXT_DEADLINE_NS):
            memory.clear()
        path = rewake.arm_path(self.jobs, attempt_id)
        if path.exists():
            held = json.loads(path.read_text(encoding="utf-8"))
            held["holder"] = ["999999999", "1", rewake._process_identity(os.getpid())[2]]
            path.write_text(json.dumps(held), encoding="utf-8")

    def arm(self, attempt_id):
        """The arm a hook process that starts now takes. Every hook is a new process: the one
        before it is gone, and so is all it remembered."""
        self.hook_process_gone(attempt_id)
        claim = rewake.claim_arm(self.jobs, attempt_id, SESSION, fresh=True)
        self.assertIsInstance(claim, rewake.ArmClaim)
        return claim

    def arm_state(self, attempt_id):
        return rewake._read_arm(rewake.arm_path(self.jobs, attempt_id))["state"]

    def last_exit(self):
        path = rewake.arm_path(self.jobs, self.owner).with_suffix(".exits.jsonl")
        return json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["reason"]

    def longest_step(self, seconds):
        """The creator's longest backoff step, shortened: a real one is reached after ~5 minutes."""
        for module in (JOIN, rewake):
            shorter = mock.patch.object(module, "RECORD_WAIT_BACKOFF_CAP_SECONDS", seconds)
            shorter.start()
            self.addCleanup(shorter.stop)

    def close_first(self, **by):
        """The route is closed before the owner's own settlement; returns the closure's path."""
        routes = OWNER.owner_route_binding.ROUTE
        route_file = Path(self.meta.get("owner_route_file") or self.meta["route_file"])
        route = json.loads(route_file.read_text(encoding="utf-8"))
        closed, _created = routes.close_route(
            route, route_file, summary="paused by the parent", jobs=self.jobs, **by)
        self.assertIs(closed["terminal_gate_proven"], True)
        return routes.outcome_path(route_file)

    def refuse(self, why):
        """Make the settlement refuse until the parent acts; returns that act."""
        routes = OWNER.owner_route_binding.ROUTE
        route_file = Path(self.meta.get("owner_route_file") or self.meta["route_file"])
        route = json.loads(route_file.read_text(encoding="utf-8"))
        if why == "blocked":   # the parent closed the route first, over another execution's result
            closure = self.close_first()
            other = json.loads(closure.read_text(encoding="utf-8"))
            for row in other["terminal_gates"].values():
                row["marker_digest"] = "0" * 64
            closure.write_text(json.dumps(other), encoding="utf-8")
            return closure.unlink
        markers = {path: path.read_text(encoding="utf-8") for path in
                   routes.completion_dir(route["route_id"], jobs=self.jobs).glob("*.json")}
        self.assertTrue(markers)
        for path in markers:
            path.unlink()
        return lambda: [path.write_text(text, encoding="utf-8") for path, text in markers.items()]

    def duty(self):
        """The completion duty the hook retained with the resident runner for this run."""
        duty, = [item for item in rewake.peer_obligations.ObligationStore(self.state).list(
                    kinds={"registered-batch"})
                 if item["intent"]["identity"]["attempt_id"] == self.owner]
        return duty

    def runner_resumes_the_duty(self):
        """The runner's own pass over that duty, its backoff run out; the parent sits in no Hearting
        shell, so a record it makes waits there for the next prompt."""
        steward._RETAINED_RECORD_MEMO.clear()
        with mock.patch.object(steward, "_current_shell_binding", return_value=(None, "no-shell")), \
             mock.patch.object(peer_address, "presence", return_value="present"):
            steward._resume_registered_obligation(
                self.duty(), rewake.peer_obligations.ObligationStore(self.state))

    def runner_types_into_the_resting_window(self):
        """One runner pass while the parent rests in a Hearting shell with an empty input: what it types there."""
        import session_shell
        steward._RETAINED_RECORD_MEMO.clear()
        typed = []

        def shell_types(args, *, expected_recipient, **_kwargs):
            typed.append((expected_recipient, Path(args.body_file).read_text(encoding="utf-8")))
            return 0

        with mock.patch.object(steward, "_current_shell_binding", return_value=(object(), "")), \
             mock.patch.object(session_shell, "control", return_value={"ok": True, "state": "idle", "empty": True}), \
             mock.patch.object(peer_address, "presence", return_value="present"), \
             mock.patch.object(steward, "cmd_prompt", side_effect=shell_types):
            steward._resume_registered_obligation(
                self.duty(), rewake.peer_obligations.ObligationStore(self.state))
        return typed

    def assert_the_completion_arrives_once(self):
        shown = [self.times_received(self.turn(text)) for text in ("다음 말", "그다음 말")]
        self.assertEqual(shown, [1, 0])
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def transcript(self, *events):
        with self.transcript_path.open("a", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps({"sessionId": SESSION, "timestamp": self.now(), **event}, ensure_ascii=False) + "\n")

    @staticmethod
    def now():
        return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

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
        """The model's last words, and the Stop hook that turn then runs; what the hook adds."""
        self.replies = getattr(self, "replies", 0) + 1
        self.transcript({"type": "assistant", "message": {
            "id": "msg-%d" % self.replies, "content": [{"type": "text", "text": "알겠습니다."}]}})

        class Out(io.StringIO):
            flushed = False

            def flush(self):
                self.flushed = True
        out = Out()
        with mock.patch.object(boundary_hook, "_STARTED", time.monotonic()):   # one process per Stop
            boundary_hook.handle_stop(self.payload("Stop", last_assistant_message="알겠습니다."), out)
        return out.getvalue()

    @staticmethod
    def notification(text):
        return ("<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n"
                "<system-reminder>\n" + text + "\n</system-reminder>")

    BACKGROUND_TASK = ("<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n"
                       "<summary>Background command \"build\" completed</summary>\n</task-notification>")

    def queued(self, *notes):
        """Claude Code queues these behind a tool, the conversation is compacted, and the turn that
        follows takes all of them at once (the rows of 2026-12-23 00:20-00:23, in their order)."""
        self.tool_returned()
        self.transcript(*({"type": "queue-operation", "operation": "enqueue", "content": note} for note in notes),
                        {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
                        {"type": "user", "isCompactSummary": True, "message": {"content": "The summary so far."}},
                        *({"type": "queue-operation", "operation": "dequeue"} for _note in notes))

    def taken(self, note):
        """Claude Code puts one notification, or what a person typed, into the turn: the prompt hook runs
        first, then the transcript shows it and what the hook added. Returns everything the model reads for it."""
        return self.written(note, self.prompt(note))

    def written(self, note, context):
        """Claude Code writes a prompt and what its hook added; prompts that waited together only once all their
        hooks ran, or once the running tool returned."""
        self.transcript({"type": "user", "message": {"content": note}, **({
            "origin": {"kind": "task-notification", "producer": "session-task"}, "promptSource": "system",
            "turnOrigin": "task_notification"} if note.startswith("<task-notification>") else {})})
        self.added("UserPromptSubmit", context)
        return [note, context]

    def added(self, event, output):
        """Claude Code writes the context a hook gave it, if it gave any."""
        if output:
            self.transcript({"type": "attachment", "attachment": {
                "type": "hook_additional_context", "hookEvent": event,
                "content": [json.loads(output)["hookSpecificOutput"]["additionalContext"]]}})

    def session_starts(self, source):
        """The session is reopened (``resume``) or compacted; what the SessionStart hook adds to the conversation."""
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            prompt_hook._process_session(self.payload("SessionStart", source=source), SESSION)
        self.added("SessionStart", stdout.getvalue())
        return stdout.getvalue()

    def turn(self, note):
        """The whole turn ``note`` opens, the model's reply and its Stop included."""
        return [*self.taken(note), self.stop()]

    def times_received(self, read):
        return sum(self.meta["delivery_id"] in text for text in read)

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
        note, added = self.taken(self.notification(body))   # the turn the wake opens
        self.assertEqual((added, self.records()[0]["state"]), ("", "sent-ambiguous"))   # the model has not replied yet
        self.assertEqual(self.times_received([note, self.stop()]), 1)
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
            self.assertEqual(self.times_received(self.turn("어떻게 됐어?")), 1)
        self.assertEqual(self.records()[0]["state"], "acked")

    def check_a_wake_taken_with_another_notification_is_read_once(self, opener):
        self.tool_running()
        code, body = self.carry()
        self.assertEqual(code, 2)
        wake = self.notification(body)
        self.queued(opener, wake)
        with self.lease_expired():
            read = [*self.taken(opener), *self.taken(wake), self.stop()]
        self.assertEqual(self.times_received(read), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_wake_taken_behind_another_runs_wake_is_not_carried_by_that_ones_prompt(self):
        # 2026-12-23 00:23: two wakes waited out a compaction. The turn took both, and the first
        # one's prompt hook read the second as lost and carried its completion too.
        self.check_a_wake_taken_with_another_notification_is_read_once(
            self.notification("another run's completion"))

    def test_a_wake_taken_behind_a_background_tasks_notification_is_not_carried_by_its_prompt(self):
        self.check_a_wake_taken_with_another_notification_is_read_once(self.BACKGROUND_TASK)

    def test_a_wake_lost_from_a_turn_another_notification_opened_is_made_up_by_its_stop(self):
        self.tool_running()
        self.assertEqual(self.carry()[0], 2)
        self.queued(self.BACKGROUND_TASK)
        with self.lease_expired():
            read = self.taken(self.BACKGROUND_TASK)
            self.assertEqual(self.times_received(read), 0)
            read.append(self.stop())
        self.assertEqual(self.times_received(read), 1)

    def test_a_completion_whose_hook_died_before_its_wake_is_made_up_by_that_turns_stop(self):
        self.tool_running()
        with mock.patch.object(rewake, "emit_receipt", side_effect=KeyboardInterrupt), \
             self.assertRaises(KeyboardInterrupt):
            self.carry()
        self.assertEqual(self.records()[0]["state"], "claimed")   # claimed, and nothing was sent
        self.queued(self.BACKGROUND_TASK)
        with self.lease_expired():
            self.assertEqual(self.times_received(self.taken(self.BACKGROUND_TASK)), 0)
            self.assertEqual(self.times_received([self.stop()]), 1)

    def test_a_wake_lost_with_the_session_is_carried_by_the_sweep_of_the_next_typed_prompt(self):
        # The turn fails and the session is gone with its queue. What opens the resumed one is a
        # notification whose turn fails before any Stop too; the person's next prompt still gets
        # the completion, once.
        failed = {"type": "assistant", "isApiErrorMessage": True,
                  "message": {"content": [{"type": "text", "text": "API Error"}]}}
        self.tool_running()
        code, body = self.carry()
        self.assertEqual(code, 2)
        self.transcript({"type": "queue-operation", "operation": "enqueue", "content": self.notification(body)})
        self.tool_returned()
        self.transcript(failed)
        with self.lease_expired():
            read = self.taken(self.BACKGROUND_TASK)
            self.transcript(failed)
            self.assertEqual(self.times_received(read), 0)
            read += [*self.turn("어떻게 됐어?"), *self.turn("그다음 말")]
        self.assertEqual(self.times_received(read), 1)
        self.assertEqual(self.records()[0]["state"], "acked")
        self.assertTrue(self.records()[0]["acked_by"].startswith("native-receipt:claude:"))

    def test_a_completion_no_wake_was_sent_for_is_still_carried_by_a_notifications_prompt(self):
        self.assertEqual(self.wait(), ("ready", "terminal-quiescent"))
        self.assertEqual(self.records()[0]["state"], "pending")
        self.assertEqual(self.times_received(self.turn(self.BACKGROUND_TASK)), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def check_prompts_that_waited_together_carry_it_once(self, texts, *, long_wait):
        """Measured 12-23: five notifications left the queue at once, their hooks ran one after another over 15 s, and
        none of them was written before the last had run. A typed prompt's hook runs when it is typed and the prompt is
        written when it is taken: 22 of 611 waited longer than the claim lease, the longest 25 minutes."""
        self.wait()   # the run's record exists, and nobody has sent it
        self.transcript({"type": "assistant", "message": {"id": "m0", "content": [{"type": "text", "text": "기다립니다."}]}})
        contexts = [self.prompt(texts[0])]
        with self.lease_expired() if long_wait else contextlib.nullcontext():
            contexts += [self.prompt(text) for text in texts[1:]]
            self.assertEqual([self.meta["delivery_id"] in context for context in contexts], [True] + [False] * (len(texts) - 1))
            self.assertEqual(self.times_received([self.stop()]), 0)   # the turn they waited behind ends
            for text, context in zip(texts, contexts):
                self.written(text, context)
            self.assertEqual(self.records()[0]["state"], "sent-ambiguous")   # nobody has read it yet
            self.assertEqual(self.times_received([self.stop(), *self.turn("그다음 말")]), 0)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_two_typed_prompts_that_waited_together_carry_a_completion_once(self):
        self.check_prompts_that_waited_together_carry_it_once(("첫 입력", "둘째 입력"), long_wait=False)

    def test_a_prompt_typed_long_after_the_first_that_still_waits_carries_nothing_again(self):
        self.check_prompts_that_waited_together_carry_it_once(("첫 입력", "둘째 입력", "셋째 입력"), long_wait=True)

    def test_notifications_taken_together_carry_a_completion_once(self):
        self.check_prompts_that_waited_together_carry_it_once(
            (self.BACKGROUND_TASK, self.BACKGROUND_TASK.replace("b1", "b2")), long_wait=True)

    def test_a_waiting_prompt_that_a_later_one_passed_still_carries_its_completion_alone(self):
        """12-16 07:32: a prompt typed at 07:32:54 waited while a later one took a turn of its own at 07:33:25, and was
        written inside that turn (six times in 11,690 prompts, each passed by one turn)."""
        self.wait()
        self.transcript({"type": "assistant", "message": {"id": "m0", "content": [{"type": "text", "text": "기다립니다."}]}})
        first = self.prompt("먼저 친 입력")
        self.assertIn(self.meta["delivery_id"], first)
        time.sleep(0.01)
        with self.lease_expired():
            read = [*self.taken("나중 입력"), self.stop(), self.prompt("셋째 입력")]
            self.assertEqual(self.times_received(read), 0)
            read = [*self.written("먼저 친 입력", first), self.stop(), *self.turn("그다음 말")]
        self.assertEqual(self.times_received(read), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_completion_in_a_prompt_that_was_never_taken_is_carried_after_two_later_turns(self):
        """The person took the waiting prompt back out of the queue: nothing of it is ever written. Two later turns
        without it show that; the second one's Stop then carries the completion."""
        self.wait()
        self.transcript({"type": "assistant", "message": {"id": "m0", "content": [{"type": "text", "text": "기다립니다."}]}})
        self.assertIn(self.meta["delivery_id"], self.prompt("취소할 입력"))
        time.sleep(0.01)
        read = self.turn("고쳐 쓴 입력")
        self.assertEqual(self.times_received(read), 0)
        time.sleep(0.01)
        read += self.turn("그다음 말")
        self.assertEqual(self.times_received(read), 1)

    def test_a_completion_in_a_prompt_that_died_with_its_process_is_owed_again_when_the_session_resumes(self):
        """The machine stopped while the prompt waited. The process that would have taken it is gone, so nothing waits
        for a person's next words: the reopened session's own wait can bring it."""
        self.wait()
        self.transcript({"type": "assistant", "message": {"id": "m0", "content": [{"type": "text", "text": "기다립니다."}]}})
        self.assertIn(self.meta["delivery_id"], self.prompt("잃은 입력"))
        with contextlib.redirect_stdout(io.StringIO()):
            prompt_hook._process_session(self.payload("SessionStart", source="resume"), SESSION)
        self.assertEqual(self.records()[0]["state"], "pending")

    def check_a_completion_in_the_conversation_is_not_shown_again(self, *sources, answering=False):
        """The wake is in the conversation; its turn meets the usage limit, or the model is still at work on it. What
        the session shows as it starts again holds no second copy, and the next reply closes the record."""
        self.tool_running()
        _code, body = self.carry()
        self.tool_returned()
        read = self.taken(self.notification(body))
        if answering:
            self.tool_running()
        else:
            self.transcript(self.LIMIT)
        read += [self.session_starts(source) for source in sources]
        with self.lease_expired():
            read += [*self.turn("다음 말"), *self.turn("그다음 말")]
        self.assertEqual(self.times_received(read), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_completion_whose_turn_died_is_not_shown_again_by_a_reopened_session(self):
        self.check_a_completion_in_the_conversation_is_not_shown_again("resume")

    def test_a_completion_whose_turn_died_is_not_shown_again_by_a_session_reopened_twice(self):
        self.check_a_completion_in_the_conversation_is_not_shown_again("resume", "resume")

    def test_a_completion_whose_turn_died_is_not_shown_again_by_a_compaction(self):
        self.check_a_completion_in_the_conversation_is_not_shown_again("compact")

    def test_a_completion_the_model_is_at_work_on_is_not_shown_again_by_a_compaction(self):
        self.check_a_completion_in_the_conversation_is_not_shown_again("compact", answering=True)

    def test_a_completion_in_a_prompt_that_still_waits_is_not_shown_again_by_a_compaction(self):
        """The conversation is compacted while a typed prompt waits: that prompt still brings the completion."""
        self.wait()
        self.transcript({"type": "assistant", "message": {"id": "m0", "content": [{"type": "text", "text": "기다립니다."}]}})
        context = self.prompt("기다리는 입력")
        self.assertIn(self.meta["delivery_id"], context)
        read = [self.session_starts("compact")]
        with self.lease_expired():
            self.transcript({"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
                            {"type": "user", "isCompactSummary": True, "message": {"content": "The summary so far."}})
            read += [*self.written("기다리는 입력", context), self.stop(), *self.turn("그다음 말")]
        self.assertEqual(self.times_received(read), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_completion_nobody_sent_is_shown_when_a_session_starts_again_and_the_next_prompt_carries_it(self):
        """What the start of a session shows of a record no carrier sent takes nothing from its delivery."""
        self.wait()
        self.transcript({"type": "assistant", "message": {"id": "m0", "content": [{"type": "text", "text": "기다립니다."}]}})
        for source in ("resume", "compact"):
            self.assertEqual((self.times_received([self.session_starts(source)]), self.records()[0]["state"]), (1, "pending"))
        self.assertEqual(self.times_received(self.turn("다음 말")), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    def test_a_person_who_goes_on_first_gets_the_completion_and_the_hook_stays_silent(self):
        self.transcript({"type": "assistant", "message": {"content": [{"type": "text", "text": "기다립니다."}]}})
        shown = []

        def person_types():
            if self.records() and not shown:
                shown.append("".join(self.turn("어떻게 됐어?")))

        code, body = self.carry(person_types)
        self.assertEqual(len(shown), 1)
        self.assertIn(self.meta["delivery_id"], shown[0])
        self.assertEqual((code, body), (0, ""))
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))

    # 2026-12-22: four hooks held four finished runs for up to six hours each (2.1GB) after the
    # parent had been told their settlement was refused, and none of those refusals ever passed.

    def check_a_refused_run_is_left_to_the_duty(self, why, last_notice):
        self.longest_step(1.0)   # reached by the very first refusal, the one that opens the notice
        put_right = self.refuse(why)
        notices = []
        while len(notices) < 5:
            code, body = self.carry(retained=True)
            if code != 2:
                break
            notices.append(body)
            self.turn(self.notification(body))
        self.assertEqual((code, body), (0, ""))
        self.assertIn(last_notice, notices[-1])          # told before the hook left, and
        self.assertEqual(len(notices), len(set(notices)))   # each notice once
        self.assertEqual((self.arm_state(self.owner), self.last_exit()), ("ended", "record-left-to-retained-duty"))
        self.assertEqual(rewake._settled_arm(rewake.arm_path(self.jobs, self.owner)).reason, "ended")
        self.assertEqual(self.records(), [])
        self.runner_resumes_the_duty()
        self.assertEqual((self.records(), self.duty()["state"]), ([], "unknown"))   # still asking
        put_right()
        self.runner_resumes_the_duty()
        self.assertEqual([record["state"] for record in self.records()], ["pending"])
        self.assert_the_completion_arrives_once()

    def test_a_run_whose_route_the_parent_closed_first_is_left_to_the_duty_after_its_notices(self):
        self.check_a_refused_run_is_left_to_the_duty("blocked", "can never complete")

    def test_a_run_whose_route_was_closed_first_over_its_own_result_is_brought_once(self):
        # Nothing is refused here: the settlement goes on over that closure. It does not say who
        # closed the route, so nobody is known to have the result and the hook's wake brings it.
        self.longest_step(1.0)
        closure = self.close_first()
        code, body = self.carry(retained=True)
        self.assertEqual((code, body.count("HEARTING_RECEIPT_V1")), (2, 1))
        self.assertIn(self.meta["delivery_id"], body)
        self.assertNotIn("can never complete", body)
        self.assertEqual(self.times_received(self.turn(self.notification(body))), 1)
        self.assertEqual((self.records()[0]["state"], self.records()[0]["attempts"]), ("acked", 1))
        named = json.loads(closure.read_text(encoding="utf-8"))
        self.assertEqual((named["summary"], named["terminal_owner_attempt_id"]),
                         ("paused by the parent", self.owner))

    def test_a_run_whose_parent_took_its_result_by_closing_the_route_wakes_nobody(self):
        self.longest_step(1.0)
        self.close_first(closed_by_session=SESSION)   # what the parent's own `close` command records
        self.assertEqual(self.carry(retained=True), (0, ""))
        self.assertEqual((self.records()[0]["state"], self.records()[0]["acked_by"]),
                         ("acked", "parent-read:" + SESSION))
        self.assertEqual(self.prompt("다음 말").count(self.meta["delivery_id"]), 0)

    def test_a_run_whose_marker_is_missing_is_left_to_the_duty_after_its_notice(self):
        self.check_a_refused_run_is_left_to_the_duty("needs-owner", "closure is pending")

    def test_a_refusal_that_passes_before_the_longest_step_still_ends_in_the_hooks_own_wake(self):
        contract = OWNER.T.dispatch_contract
        from dispatch_contract_process import ProcessQuiescence
        real, asked = contract.attempt_process_quiescence, []
        self.longest_step(8.0)   # refusals at 0 and 1 seconds, the answer at 3; the step is reached at 7

        def draining(*args, **kwargs):
            asked.append(len(self.records()))
            return (ProcessQuiescence("live", "attempt-process-group-live") if len(asked) <= 2
                    else real(*args, **kwargs))

        with mock.patch.object(contract, "attempt_process_quiescence", side_effect=draining):
            code, body = self.carry(retained=True)
        self.assertEqual(asked[:3], [0, 0, 0])
        self.assertEqual((code, body.count("HEARTING_RECEIPT_V1")), (2, 1))
        self.assertEqual(self.records()[0]["state"], "sent-ambiguous")

    def test_the_first_command_of_a_turn_a_notice_opened_arms_the_wait_again(self):
        """The notice's record closes on the model's reply, and that first command is the reply. The hook that settles
        records runs beside the one that arms, so arming waits for neither it nor the next command."""
        self.longest_step(1.0)
        self.refuse("needs-owner")
        code, body = self.carry(retained=True)
        self.assertEqual((code, self.arm_state(self.owner)), (2, "gate-wake-sent"))
        self.hook_process_gone(self.owner)
        self.taken(self.notification(body))
        rows = mock.patch.object(rewake, "_session_owner_states_in_child", return_value=[(self.owner, 5.0, "done")])
        rows.start()   # the fixture's row carries no launch marks for the registry scan
        self.addCleanup(rows.stop)
        self.tool_running()
        self.tool_returned()
        with mock.patch.object(rewake.peer_obligations, "ensure_normal_runner", return_value=True):
            launch, claim = rewake.registry_launch(self.payload(
                "PostToolUse", tool_name="Bash", tool_input={"command": "git status"}, tool_response={"stdout": "clean"}))
        self.assertEqual((launch.attempt_id, launch.armed, self.arm_state(self.owner)),
                         (self.owner, "registry-rearm", "waiting"))
        rewake.settle_arm(claim, "lapsed")

    LIMIT = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "apiErrorStatus": 429, "message": {
        "id": "err", "model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your limit"}]}}

    def test_a_session_reopened_after_a_notices_turn_died_is_woken_by_a_completion_due_by_then(self):
        self.check_a_reopened_session_is_woken_without_input(due_at_look=0)

    def test_a_session_reopened_after_a_notices_turn_died_is_woken_by_a_completion_due_later(self):
        self.check_a_reopened_session_is_woken_without_input(due_at_look=4)

    def check_a_reopened_session_is_woken_without_input(self, *, due_at_look):
        """A notice woke the window, that turn met the usage limit, and the machine was restarted. The reopened session
        waits for the completion again at once and is woken by it; the notice, in its conversation already, is neither
        announced again nor a reason not to wait."""
        self.longest_step(1.0)
        put_right = self.refuse("needs-owner")
        code, notice = self.carry(retained=True)
        self.assertEqual((code, self.arm_state(self.owner)), (2, "gate-wake-sent"))
        marker = next(line for line in notice.splitlines() if line.startswith("HEARTING_RECEIPT_V1 "))
        self.hook_process_gone(self.owner)
        self.taken(self.notification(notice))
        self.transcript(self.LIMIT)
        rows = mock.patch.object(rewake, "_session_owner_states_in_child", return_value=[(self.owner, 5.0, "done")])
        rows.start()
        self.addCleanup(rows.stop)
        looks = []

        def meanwhile():
            looks.append(1)
            if len(looks) == due_at_look:
                put_right()   # the run can be settled only now, while the window rests

        self.assertNotIn(marker, self.session_starts("resume"))
        self.longest_step(60.0)   # the new process asks for the record from its first step again
        if not due_at_look:
            put_right()
        with mock.patch.object(rewake.peer_obligations, "ensure_normal_runner", return_value=True):
            armed = rewake.registry_launch(self.payload("SessionStart", source="resume"))
        self.assertIsInstance(armed, tuple, getattr(armed, "reason", ""))
        self.launch, claim = armed

        claims = mock.Mock(wraps=pending.claim)
        with mock.patch.object(pending, "claim", claims):
            code, woke = self.carry_claimed(claim, meanwhile, retained=True)
        self.assertGreaterEqual(len(looks), due_at_look)
        self.assertEqual((code, self.times_received([woke]), marker in woke), (2, 1, False))
        self.assertEqual([call.args[2] for call in claims.call_args_list if call.args[2] in marker], [],
                         "the wait leaves the unread notice alone at every look")
        read = [woke, *self.turn(self.notification(woke))[1:], *self.turn("다음 말")]
        self.assertEqual((self.times_received(read), sum(marker in text for text in read)), (1, 0))
        self.assertEqual({record["state"] for record in self.session_records()}, {"acked"})
        self.assertEqual(self.runner_types_into_the_resting_window(), [])   # in a Hearting shell too: once

    def test_a_reopened_window_resting_in_a_shell_is_woken_by_the_runners_next_pass(self):
        """The same window with no hook left to wait for it: the resident runner types the completion in, in one pass."""
        self.longest_step(1.0)
        put_right = self.refuse("needs-owner")
        _code, notice = self.carry(retained=True)
        marker = next(line for line in notice.splitlines() if line.startswith("HEARTING_RECEIPT_V1 "))
        self.hook_process_gone(self.owner)
        self.taken(self.notification(notice))
        self.transcript(self.LIMIT)
        self.assertEqual(self.runner_types_into_the_resting_window(), [])   # nothing is due yet, the notice is there
        put_right()
        (recipient, body), = self.runner_types_into_the_resting_window()
        self.assertEqual((recipient, self.times_received([body]), marker in body), (("claude", SESSION), 1, False))

    def session_records(self):
        folder = pending.record_directory(self.state, SESSION)
        return [pending.read(self.state, SESSION, path.stem) for path in folder.glob("delivery-*.json")]

    def test_a_hook_that_could_not_retain_the_duty_does_not_leave_the_run_to_it(self):
        self.longest_step(1.0)
        self.refuse("needs-owner")
        with mock.patch.object(rewake.peer_obligations, "retain_registered_completion", side_effect=OSError):
            code, body = self.carry(retained=True)
            self.assertEqual(code, 2)
            self.turn(self.notification(body))
            with mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_MAX_SECONDS": "3"}):
                self.assertEqual(self.carry(retained=True), (0, ""))
        self.assertEqual(self.arm_state(self.owner), "lapsed")   # the next call watches it again

    OTHER = "att-still-open"

    def hold_both(self):
        """The arms one turn-end hook takes: this closed run and another that is still open."""
        if self.OTHER not in self.jobs.read_text(encoding="utf-8"):
            fields = JOIN.current_attempt_row(self.jobs, self.owner).raw.split("\t")
            kept = {key: value for key, value in self.meta.items() if key.startswith("parent_") or key in {
                "attempt_schema_version", "execution_surface", "transport", "fallback_hop", "harness"}}
            kept.update(attempt_id=self.OTHER, worker_type="owner", dispatch_depth="1",
                        launch_claimed="1", launch_started="1")
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write("\t".join([fields[0], "open", *fields[2:4], "still-open",
                                        ",".join(f"{key}={value}" for key, value in kept.items())]) + "\n")
        return [(rewake.Launch(attempt_id, self.jobs, SESSION), self.arm(attempt_id))
                for attempt_id in (self.OTHER, self.owner)]

    def test_a_hook_holding_several_runs_makes_the_closed_ones_record(self):
        claims = self.hold_both()
        with self.runner(retained=True):
            chosen = rewake._first_due(claims)
        self.assertEqual((chosen[0].attempt_id, len(self.records())), (self.owner, 1))
        self.assertEqual((self.arm_state(self.owner), self.arm_state(self.OTHER)), ("waiting", "lapsed"))
        self.assertEqual(self.carry_claimed(chosen[1], retained=True)[0], 2)

    def test_a_hook_holding_several_runs_leaves_the_refused_one_to_the_duty_and_waits_on(self):
        self.longest_step(1.0)
        put_right = self.refuse("needs-owner")
        with self.runner(retained=True):
            chosen = rewake._first_due(self.hold_both())
        self.assertEqual(chosen[0].attempt_id, self.owner)   # its open notice first
        code, body = self.carry_claimed(chosen[1], retained=True)
        self.assertEqual(code, 2)
        self.turn(self.notification(body))
        seen = []

        def meanwhile():
            # The hook lives on for the open run; the duty does not wait for it to die.
            if self.arm_state(self.owner) == "ended" and not seen:
                seen.append(self.arm_state(self.OTHER))
                put_right()
                self.runner_resumes_the_duty()
                seen.append([record["state"] for record in self.records()])

        claims = self.hold_both()
        with mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_MAX_SECONDS": "10"}), \
             self.runner(meanwhile, retained=True):
            self.assertIsNone(rewake._first_due(claims))
        self.assertEqual(seen, ["waiting", ["pending"]])
        self.assertEqual((self.arm_state(self.owner), self.arm_state(self.OTHER)), ("ended", "lapsed"))
        self.assert_the_completion_arrives_once()


if __name__ == "__main__":
    unittest.main()
