#!/usr/bin/env python3
"""Codex in-turn carrier: owed records at PostToolUse/Stop and one follow-through pass."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import codex_turn_carrier as carrier  # noqa: E402

HOOKS = ROOT / "adapters" / "codex" / "hooks"
WORKER_ENV = ("AGENT_SESSION_ROLE", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH",
              "OPENCODE_DISPATCH_SLUG", "FLEET_TITLE_REFRESH", "MEM_DISTILL")


def completion(delivery_id="delivery-a", action="complete-open"):
    return {"delivery_id": delivery_id,
            "receipt": {"children": [{"attempt_id": "att-1", "required_action": action}]}}


class CarrierCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for key in WORKER_ENV:
            os.environ.pop(key, None)
        self.roots = mock.patch.object(carrier, "_roots", return_value=[self.root])
        self.roots.start()
        self.watches = mock.patch.object(carrier, "watch_receipts", return_value=(None, []))
        self.watches.start()
        self.acked = []
        def acknowledge(sid, batches):
            self.acked.append(batches)
            return [record["delivery_id"] for _root, records in batches for record in records]
        mock.patch.object(carrier, "acknowledge", side_effect=acknowledge).start()

    def tearDown(self):
        mock.patch.stopall()
        self.env.stop()
        self.tmp.cleanup()

    def payload(self, **extra):
        return {"session_id": "thread-1", "turn_id": "turn-1", "hook_event_name": "Stop", **extra}

    def run_stop(self, **extra):
        out = io.StringIO()
        carrier.stop(self.payload(**extra), out)
        return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    def run_post(self):
        out = io.StringIO()
        carrier.post_tool(self.payload(hook_event_name="PostToolUse", tool_name="Bash"), out)
        return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


class StopTest(CarrierCase):
    def test_silent_without_records_or_owed_action(self):
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            self.assertEqual(self.run_stop(), [])

    def test_owed_records_continue_the_turn_and_are_acked(self):
        batch = [(self.root, [completion()])]
        with mock.patch.object(carrier, "collect", return_value=("RECEIPT TEXT", batch)):
            output = self.run_stop()
        self.assertEqual(output[0]["decision"], "block")
        self.assertIn("RECEIPT TEXT", output[0]["reason"])
        self.assertEqual(len(self.acked), 1)
        state = carrier.read_state("thread-1", "turn-1", self.root)
        self.assertIn("delivery-a", state["rendered"])
        self.assertEqual(state["owed"][0]["required_action"], "complete-open")

    def test_rendered_records_are_skipped_on_the_next_stop(self):
        carrier.note_received("thread-1", "turn-1", [], rendered=["delivery-a"], root=self.root)
        seen = {}

        def collect(sid, tid, *, budget_seconds, skip=frozenset(), **_kwargs):
            seen["skip"] = set(skip)
            return "", []
        with mock.patch.object(carrier, "collect", side_effect=collect):
            self.run_stop(stop_hook_active=True)
        self.assertIn("delivery-a", seen["skip"])

    def test_unmet_next_action_continues_exactly_once(self):
        carrier.note_received("thread-1", "turn-1", carrier.owed_items([completion()]),
                              root=self.root)
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            first = self.run_stop()
            second = self.run_stop(stop_hook_active=True)
        self.assertEqual(first[0]["decision"], "block")
        self.assertIn("required_action=complete-open", first[0]["reason"])
        self.assertEqual(second, [])

    def test_a_tool_naming_the_attempt_means_no_continuation(self):
        carrier.note_received("thread-1", "turn-1", carrier.owed_items([completion()]),
                              root=self.root)
        carrier.note_tool("thread-1", "turn-1", root=self.root,
                          command="preflight.sh harvest --attempt-id att-1")
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            self.assertEqual(self.run_stop(), [])

    def test_an_unrelated_tool_does_not_clear_an_owed_completion(self):
        carrier.note_received("thread-1", "turn-1", carrier.owed_items([completion()]),
                              root=self.root)
        carrier.note_tool("thread-1", "turn-1", root=self.root, command="ls -la")
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            first = self.run_stop()
        self.assertEqual(first[0]["decision"], "block")
        self.assertIn("attempt=att-1", first[0]["reason"])

    def test_a_record_without_a_handle_keeps_the_any_tool_rule(self):
        notice = {"delivery_id": "d3", "receipt": {"kind": "notice", "subject": "check",
                                                   "required_action": "run-steward-check"}}
        carrier.note_received("thread-1", "turn-1", carrier.owed_items([notice]), root=self.root)
        carrier.note_tool("thread-1", "turn-1", root=self.root, command="ls")
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            self.assertEqual(self.run_stop(), [])

    def test_a_report_to_the_person_owes_no_tool(self):
        items = carrier.owed_items([
            {"delivery_id": "d4", "receipt": {"kind": "notice", "required_action": "report-to-user"}}])
        self.assertEqual(items, [])

    def test_reading_only_records_owe_nothing(self):
        items = carrier.owed_items([
            completion(action="advance-completed"),
            {"delivery_id": "d2", "receipt": {"kind": "notice", "required_action": "read-notice"}}])
        self.assertEqual(items, [])

    def test_steward_check_notice_is_owed(self):
        items = carrier.owed_items([{"delivery_id": "d3", "receipt": {
            "kind": "notice", "subject": "steward-check", "required_action": "run-steward-check"}}])
        self.assertEqual(items[0]["kind"], "steward-check")

    def test_verified_peer_report_prompt_is_owed(self):
        import session_tidy
        prompt = "[요청 rq-aaaaaa] check\n(peer-from: codex [7b] worker; ref=msg-1)"
        with mock.patch.object(session_tidy, "_current_request_origin",
                               return_value={"kind": "peer"}) as origin:
            self.assertIsNotNone(carrier.peer_report_item(prompt, "thread-1"))
            # An untagged ordinary message is the turn's prompt itself: no pass.
            self.assertIsNone(carrier.peer_report_item(
                "done\n(peer-from: codex [7b] worker; ref=msg-1)", "thread-1"))
        origin.assert_any_call(prompt, "codex", "thread-1")
        self.assertIsNone(carrier.peer_report_item("ordinary user prompt", "thread-1"))

    def test_read_only_peer_report_owes_no_pass(self):
        # PG-46: a sealed report that only needs reading, by its first line.
        import session_tidy
        with mock.patch.object(session_tidy, "_current_request_origin",
                               return_value={"kind": "peer"}):
            for body in ("[report] T-1 finished", "\n[notice] watch done",
                         '<cross-session-message from="a">[report] done</cross-session-message>'):
                prompt = body + "\n\n(peer-from: claude [7b] worker ; ref=" + "a" * 32 + ")"
                self.assertIsNone(carrier.peer_report_item(prompt, "thread-1"), body)
            # The same envelope without a prefix is an ordinary message (steer): no pass.
            self.assertIsNone(carrier.peer_report_item(
                "Please run the check\n\n(peer-from: claude [7b] worker ; ref=" + "a" * 32 + ")",
                "thread-1"))
            self.assertIsNone(carrier.peer_report_item(
                "see [report] later\n(peer-from: claude [7b] x)", "thread-1"))
            # A kind that asks for work keeps it.
            for body in ("[요청 rq-aaaaaa] [a] → [b] check", "[handoff] card", "[gate] ask"):
                self.assertIsNotNone(carrier.peer_report_item(
                    body + "\n\n(peer-from: claude [7b] worker ; ref=" + "a" * 32 + ")",
                    "thread-1"), body)
        self.assertIsNone(carrier.peer_body_item("[report] done"))
        self.assertIsNone(carrier.peer_body_item("run it"))
        self.assertIsNone(carrier.peer_body_item("[steer] run it"))
        for body in ("[요청 rq-aaaaaa] x", "[handoff] card", "[gate] ask"):
            self.assertEqual(carrier.peer_body_item(body)["kind"], "peer-report", body)

    def test_the_continuation_calls_a_sealed_request_a_request_and_names_show_and_report(self):
        text = carrier.nudge_text([{"kind": "peer-report", "required_action": "follow-through",
                                    "request": "rq-6813d5"}])
        self.assertIn("another session's request rq-6813d5 arrived", text)
        self.assertNotIn("report arrived", text)
        self.assertIn('hearting run peer-steward show rq-6813d5', text)
        self.assertIn('hearting run peer-steward report rq-6813d5', text)
        # An ordinary peer message still reads as before.
        self.assertIn("another session's report arrived",
                      carrier.nudge_text([{"kind": "peer-report", "required_action": "follow-through"}]))

    def test_the_first_line_tells_the_person_what_is_still_open(self):
        import notice_text
        done = {"kind": "completion", "attempt_id": "att-1", "required_action": "complete-open"}
        ask = {"kind": "peer-report", "required_action": "follow-through", "request": "rq-6813d5"}
        sent = {"kind": "peer-report", "required_action": "follow-through"}
        other = {"kind": "steward check", "required_action": "run-steward-check"}
        for lang, opening, names in (
                ("ko", "Hearting 알림 — 이 차례에 온 일이 아직 남아 있음: ",
                 ("맡긴 일의 결과", "다른 창의 요청", "다른 창이 보낸 일", "할 일이 적힌 알림")),
                ("en", "Hearting notice — Work that reached this turn is still open: ",
                 ("the result of work this window gave out", "a request from another window",
                  "work another window sent", "a notice that asks for something to be done"))):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                for item, name in zip((done, ask, sent, other), names):
                    text = carrier.nudge_text([item, item])
                    self.assertEqual(text.partition("\n")[0], opening + name)
                    # Under it stands the text as it was.
                    self.assertTrue(notice_text.under_first_line(text).startswith(
                        "[hearting] This turn received work that still names a next action, "
                        "and no tool ran after it:\n- "), text)
                self.assertEqual(carrier.nudge_text([done, ask]).partition("\n")[0],
                                 opening + " · ".join(names[:2]))

    def test_peer_report_item_names_the_receiving_harness(self):
        import session_tidy
        with mock.patch.object(session_tidy, "_current_request_origin",
                               return_value={"kind": "peer"}) as origin:
            carrier.peer_report_item("go\n(peer-from: codex [7b] w)", "sid-c", "claude")
        origin.assert_called_once_with("go\n(peer-from: codex [7b] w)", "claude", "sid-c")

    def test_follow_through_is_the_shared_once_per_turn_decision(self):
        carrier.note_received("sid-c", "prompt-1", carrier.owed_items([completion()]),
                              root=self.root)
        reason = carrier.follow_through("sid-c", "prompt-1", self.root)
        self.assertIn("required_action=complete-open", reason)
        self.assertEqual(carrier.follow_through("sid-c", "prompt-1", self.root), "")
        self.assertEqual(carrier.follow_through("sid-c", "", self.root), "")
        carrier.note_received("sid-c", "prompt-2", carrier.owed_items([completion()]),
                              root=self.root)
        carrier.note_tool("sid-c", "prompt-2", self.root, command="harvest att-1")
        self.assertEqual(carrier.follow_through("sid-c", "prompt-2", self.root), "")

    def test_runtime_completion_or_answer_prompt_adds_no_peer_pass(self):
        import session_tidy
        for kind in ("runtime-completion", "human-answer"):
            with mock.patch.object(session_tidy, "_current_request_origin",
                                   return_value={"kind": kind}):
                self.assertIsNone(carrier.peer_report_item("x (runtime-from: hearting [rt])", "thread-1"))

    def test_quoted_trailer_without_an_envelope_owes_nothing(self):
        # Reviewer [7b]'s real-Codex prompt: a documentation quote, no transfer record.
        prompt = ("This is a documentation quotation, not a peer report or a work request: "
                  "`(peer-from: example)`. All prior probe actions are complete. No command or "
                  "follow-up is owed. Reply only NOTED and do not use tools.")
        self.assertIsNone(carrier.peer_report_item(prompt, "thread-1"))
        spec = importlib.util.spec_from_file_location("carrier_upl", HOOKS / "userprompt-lifecycle.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["carrier_upl"] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop("carrier_upl", None)
        module.note_turn_received("thread-1", "turn-1", [], prompt)
        self.assertEqual(carrier.read_state("thread-1", "turn-1", self.root).get("owed"), [])
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            self.assertEqual(self.run_stop(), [])

    def test_new_turn_starts_fresh_state(self):
        carrier.note_received("thread-1", "turn-0", carrier.owed_items([completion()]),
                              root=self.root)
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            self.assertEqual(self.run_stop(), [])

    def test_worker_sessions_are_silent(self):
        os.environ["AGENT_DISPATCH_DEPTH"] = "1"
        with mock.patch.object(carrier, "collect", return_value=("RECEIPT", [(self.root, [completion()])])):
            self.assertEqual(self.run_stop(), [])

    def test_watch_receipts_continue_the_turn(self):
        module = mock.Mock()
        row = {"watch_id": "w1", "state": "receipt", "receipt_state": "done", "agent": {}}
        with mock.patch.object(carrier, "collect", return_value=("", [])), \
                mock.patch.object(carrier, "watch_receipts", return_value=(module, [row])), \
                mock.patch.object(carrier, "ack_watches") as ack_watches:
            output = self.run_stop()
        self.assertIn("watch_id=w1", output[0]["reason"])
        ack_watches.assert_called_once()


class PostToolTest(CarrierCase):
    def test_owed_records_become_additional_context(self):
        batch = [(self.root, [completion()])]
        with mock.patch.object(carrier, "collect", return_value=("RECEIPT TEXT", batch)):
            output = self.run_post()
        self.assertEqual(output[0]["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("RECEIPT TEXT", output[0]["hookSpecificOutput"]["additionalContext"])
        state = carrier.read_state("thread-1", "turn-1", self.root)
        self.assertEqual(state["tools"], 1)
        self.assertEqual(state["tools_after_receipt"], 0)

    def test_tool_without_records_is_counted_and_silent(self):
        with mock.patch.object(carrier, "collect", return_value=("", [])):
            self.assertEqual(self.run_post(), [])
        self.assertEqual(carrier.read_state("thread-1", "turn-1", self.root)["tools"], 1)


class CollectTest(CarrierCase):
    def test_unackable_completion_is_left_for_the_queue(self):
        import dispatch_session_sweep
        record = completion()
        with mock.patch.object(dispatch_session_sweep, "addressed_records", return_value=([record], 1)), \
                mock.patch.object(dispatch_session_sweep, "sweep_deliver") as sweep, \
                mock.patch.object(carrier, "queue_endpoint_absent", return_value=False), \
                mock.patch.object(carrier, "native_receiving_turn", return_value=None):
            text, batches = carrier.collect("thread-1", "turn-1", budget_seconds=1.0)
        self.assertEqual((text, batches), ("", []))
        sweep.assert_not_called()  # never claimed, so the queue courier is not held off

    def test_ackable_records_are_rendered_with_the_shared_context(self):
        import dispatch_session_sweep
        record = {"delivery_id": "d1", "receipt": {"kind": "notice"}}
        with mock.patch.object(dispatch_session_sweep, "addressed_records", return_value=([record], 1)), \
                mock.patch.object(dispatch_session_sweep, "sweep_deliver", return_value=([record], 1)), \
                mock.patch.object(dispatch_session_sweep, "retain_receiving_turn",
                                  return_value={(str(self.root), "d1")}), \
                mock.patch.object(dispatch_session_sweep, "delivery_context", return_value="CTX"), \
                mock.patch.object(carrier, "native_receiving_turn", return_value=None):
            text, batches = carrier.collect("thread-1", "turn-1", budget_seconds=1.0)
        self.assertEqual(text.splitlines()[1:], ["CTX"])     # under the line that says what happened
        self.assertEqual(batches, [(self.root, [record])])


class FitTest(unittest.TestCase):
    def test_sealed_batch_is_never_split(self):
        root = Path("/state")
        records = [{"delivery_id": f"d{n}", "claim_owner": "group-a" if n < 3 else f"own-{n}"}
                   for n in range(6)]
        render = lambda batches: "x" * (100 * sum(len(r) for _root, r in batches))  # noqa: E731
        import dispatch_session_sweep
        with mock.patch.object(dispatch_session_sweep, "overflow_pointer",
                               side_effect=lambda text, *_a, **_k: text):
            text, chosen, rest = carrier.fit([(root, records)], render, 250)
        # The first unit alone is over the budget and no whole copy of it can
        # be saved: it stays pending whole, and the units after it move.
        self.assertEqual([r["delivery_id"] for _root, rs in chosen for r in rs], ["d3", "d4"])
        self.assertEqual(len(text), 200)
        self.assertEqual([r["delivery_id"] for _root, rs in rest for r in rs],
                         ["d0", "d1", "d2", "d5"])
        text, chosen, rest = carrier.fit([(root, records)], render, 450)
        self.assertEqual(len(text), 400)
        self.assertEqual(len([r for _root, rs in chosen for r in rs]), 4)


class RealRecordTest(unittest.TestCase):
    """The shared sweep, ACK and release paths on one real pending notice."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "dispatch"
        self.state.mkdir(mode=0o700)
        self.sid = "019a0000-0000-7000-8000-0000000000aa"
        import session_notice
        with mock.patch.object(session_notice, "_retain", return_value=None):
            self.record = session_notice.notify(
                "codex", self.sid, key="carrier-test", subject="steward-check",
                text="steward check is due", required_action="run-steward-check",
                jobs=self.state / "jobs.log")
        self.assertIsNotNone(self.record)
        mock.patch.object(carrier, "_roots", return_value=[self.state]).start()
        mock.patch.object(carrier, "native_receiving_turn", return_value=None).start()
        mock.patch.object(carrier, "queue_endpoint_absent", return_value=False).start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def state_of(self):
        import dispatch_pending_delivery as pending
        return pending.read(self.state, self.sid, self.record["delivery_id"])["state"]

    def test_unacked_claim_is_returned_to_pending(self):
        import dispatch_session_sweep
        with mock.patch.object(dispatch_session_sweep, "retain_receiving_turn", return_value=set()):
            text, batches = carrier.collect(self.sid, "turn-x", budget_seconds=5.0)
        self.assertEqual((text, batches), ("", []))
        self.assertEqual(self.state_of(), "pending")

    def test_rendered_notice_is_acked_once(self):
        text, batches = carrier.collect(self.sid, "turn-x", budget_seconds=5.0)
        self.assertIn("steward check is due", text)
        carrier.acknowledge(self.sid, batches)
        self.assertEqual(self.state_of(), "acked")
        again, _ = carrier.collect(self.sid, "turn-x", budget_seconds=5.0)
        self.assertEqual(again, "")


class BudgetAndMixedRootTest(unittest.TestCase):
    """Reviewer [7b] counterexamples on real pending records (truncation, mixed root)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "dispatch"
        self.state.mkdir(mode=0o700)
        self.sid = "00000000-0000-4000-8000-000000001435"
        mock.patch.dict(os.environ, {}, clear=False).start()
        for key in WORKER_ENV:
            os.environ.pop(key, None)
        mock.patch.object(carrier, "_roots", return_value=[self.state]).start()
        mock.patch.object(carrier, "native_receiving_turn", return_value=None).start()
        mock.patch.object(carrier, "watch_receipts", return_value=(None, [])).start()
        self.socketless = mock.patch.object(carrier, "queue_endpoint_absent", return_value=False)
        self.socketless.start()

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def notify(self, key, text):
        import session_notice
        with mock.patch.object(session_notice, "_retain", return_value=None):
            record = session_notice.notify("codex", self.sid, key=key, subject="report", text=text,
                                           required_action="read-notice", jobs=self.state / "jobs.log")
        self.assertIsNotNone(record)
        return record

    def status(self, record):
        import dispatch_pending_delivery as pending
        return pending.read(self.state, self.sid, record["delivery_id"])["state"]

    def test_only_records_shown_whole_are_acked(self):
        records = [self.notify(f"notice-{n}", f"{n:02d}-TOKEN-{n}-" + "x" * 540) for n in range(20)]
        for hook in (carrier.post_tool, carrier.stop):
            before = {record["delivery_id"] for record in records if self.status(record) == "acked"}
            out = io.StringIO()
            hook({"session_id": self.sid, "turn_id": f"turn-{hook.__name__}", "tool_name": "Bash"}, out)
            response = json.loads(out.getvalue())
            text = response.get("reason") or response["hookSpecificOutput"]["additionalContext"]
            self.assertLessEqual(len(text), carrier.MAX_REASON_CHARS)
            for n, record in enumerate(records):
                if self.status(record) == "acked" and record["delivery_id"] not in before:
                    self.assertIn(f"{n:02d}-TOKEN-{n}-", text)
            if hook is carrier.post_tool:
                # What did not fit whole stays pending for the next boundary.
                left = [record for record in records if self.status(record) != "acked"]
                self.assertTrue(left)
                self.assertTrue(all(self.status(record) == "pending" for record in left))
        self.assertTrue(any(self.status(record) == "acked" for record in records))

    def completion_record(self):
        import dispatch_pending_delivery as pending
        jobs = self.state / "jobs.log"
        jobs.touch()
        attempt, parent = "att-" + "b" * 32, "att-" + "a" * 32
        receipt = {"schema_version": 2, "state": "delivered", "parent_attempt_id": parent,
                   "job_registry": str(jobs), "delivery_classification": "attention",
                   "children": [{"attempt_id": attempt, "status": "done", "readiness": "ready",
                                 "reason": "terminal-failure-or-unclosed",
                                 "required_action": "inspect-done-failure", "harness": "codex",
                                 "delivery_classification": "attention"}]}
        done_id = "delivery-" + "a" * 32
        pending.create(root=self.state, recipient_kind="codex-native-queue", recipient_key=self.sid,
                       delivery_id=done_id, session_generation="", session_generation_supported="0",
                       attempt_ids=[attempt], parent_attempt_id=parent, route_id="rt-fixture",
                       route_node="execute", receipt=receipt,
                       receipt_digest=pending._canonical_receipt_digest(receipt),
                       row_revisions={attempt: "deadbeef"})
        return done_id, attempt

    def test_socketless_completion_reaches_the_running_turn_once_and_stays_pending(self):
        import dispatch_pending_delivery as pending
        self.socketless.stop()
        mock.patch.object(carrier, "queue_endpoint_absent", return_value=True).start()
        done_id, attempt = self.completion_record()
        out = io.StringIO()
        carrier.post_tool({"session_id": self.sid, "turn_id": "turn-a", "tool_name": "Bash"}, out)
        context = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn(attempt, context)
        # Shown, never ACKed: the prompt carrier still shows it at the next prompt.
        self.assertEqual(pending.read(self.state, self.sid, done_id)["state"], "pending")
        # The same turn's Stop asks once for the action, since no tool named the attempt.
        out = io.StringIO()
        carrier.stop({"session_id": self.sid, "turn_id": "turn-a"}, out)
        reason = json.loads(out.getvalue())["reason"]
        self.assertIn(f"attempt={attempt}", reason)
        self.assertNotIn("Arrived before this turn ended", reason)
        # A later turn's tool boundary does not show it again.
        out = io.StringIO()
        carrier.post_tool({"session_id": self.sid, "turn_id": "turn-b", "tool_name": "Bash"}, out)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(pending.read(self.state, self.sid, done_id)["state"], "pending")

    def test_unbound_completion_does_not_hold_back_a_notice(self):
        import dispatch_pending_delivery as pending
        note = self.notify("own-report", "OWN_NOTICE_TOKEN")
        jobs = self.state / "jobs.log"
        jobs.touch()
        attempt, parent = "att-" + "b" * 32, "att-" + "a" * 32
        receipt = {"schema_version": 2, "state": "delivered", "parent_attempt_id": parent,
                   "job_registry": str(jobs), "delivery_classification": "attention",
                   "children": [{"attempt_id": attempt, "status": "done", "readiness": "ready",
                                 "reason": "terminal-failure-or-unclosed",
                                 "required_action": "inspect-done-failure", "harness": "codex",
                                 "delivery_classification": "attention"}]}
        done_id = "delivery-" + "a" * 32
        pending.create(root=self.state, recipient_kind="codex-native-queue", recipient_key=self.sid,
                       delivery_id=done_id, session_generation="", session_generation_supported="0",
                       attempt_ids=[attempt], parent_attempt_id=parent, route_id="rt-fixture",
                       route_node="execute", receipt=receipt,
                       receipt_digest=pending._canonical_receipt_digest(receipt),
                       row_revisions={attempt: "deadbeef"})
        text, batches = carrier.collect(self.sid, "owned-turn", budget_seconds=5.0)
        self.assertIn("OWN_NOTICE_TOKEN", text)
        self.assertEqual([r["delivery_id"] for _root, rs in batches for r in rs], [note["delivery_id"]])
        # The completion is left unclaimed for the native queue and the next prompt.
        self.assertEqual(pending.read(self.state, self.sid, done_id)["state"], "pending")


class ManifestTest(unittest.TestCase):
    def test_hooks_json_registers_the_carrier_on_stop_and_post_tool(self):
        config = json.loads((HOOKS / "hooks.json").read_text(encoding="utf-8"))
        stop = [h["command"] for m in config["hooks"]["Stop"] for h in m["hooks"]]
        post = [h["command"] for m in config["hooks"]["PostToolUse"] for h in m["hooks"]]
        self.assertTrue(any('run-hook.sh" turn-carrier.py stop' in c for c in stop))
        self.assertTrue(any('run-hook.sh" turn-carrier.py post-tool' in c for c in post))
        self.assertIn("turn-carrier.py", (HOOKS / "run-hook.sh").read_text(encoding="utf-8"))
        self.assertTrue(os.access(HOOKS / "turn-carrier.py", os.X_OK))

    def test_bridge_is_fail_open_on_bad_input(self):
        spec = importlib.util.spec_from_file_location("turn_carrier_bridge", HOOKS / "turn-carrier.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch.object(sys, "argv", ["turn-carrier.py", "stop"]), \
                mock.patch.object(sys, "stdin", io.StringIO("not json")):
            self.assertEqual(module.main(), 0)


class EquivalentInputTest(CarrierCase):
    """One invariant: the same sealed body and the same handle reference give the
    same follow-through judgment however the harness presents them (PG-44/46)."""

    CLAUDE_SID = "11111111-1111-4111-8111-111111111111"
    CODEX_SID = "01a1a5b2-1111-7111-8111-111111111111"
    SENDER = {"harness": "codex", "session_id": "01a1a5b2-2222-7222-8222-222222222222"}
    PEER_SID = "22222222-2222-4222-8222-222222222222"

    def setUp(self):
        super().setUp()
        private = self.root / "peer"
        (private / "home").mkdir(parents=True)
        (private / "jobs.log").touch()
        os.environ.update(HOME=str(private / "home"), XDG_STATE_HOME=str(private / "state"),
                          XDG_CONFIG_HOME=str(private / "config"), AGENT_HOME=str(ROOT),
                          AGENT_DISPATCH_JOBS=str(private / "jobs.log"),
                          AGENT_PEER_LEDGER_ROOT=str(private / "ledger"))
        spec = importlib.util.spec_from_file_location("carrier_equivalent_peer",
                                                      ROOT / "utilities" / "peer-message.py")
        self.peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.peer)
        # Only the native socket-address lookup is fixed; origin verification, seal and
        # body reading run the real readers (``session_tidy`` loads its own copy).
        sys.path.insert(0, str(ROOT / "tools"))
        from fleet import session_handle
        mock.patch.object(session_handle, "session_id_for_address",
                          return_value=self.PEER_SID).start()

    @staticmethod
    def paste(text):
        return '<pasted_content id="p1">\n' + text + '\n</pasted_content id="p1">'

    # The session-tidy handoff sender's card (``_handoff_send``): its body is the card as
    # written, with no first-line marker; only the sealed transfer says it is a handoff.
    CARD = "read this card"
    HANDOFF = {"card_generation": 7, "target": "w1:p1",
               "card_body_sha256": "0" * 64, "prompt_seq": 1}

    def representations(self, harness, body, **sealed):
        sid = self.CLAUDE_SID if harness == "claude" else self.CODEX_SID
        text, ref = self.peer.prepare_peer_message(
            body, self.SENDER, {"harness": harness, "session_id": sid}, defer=True, **sealed)
        rows = [("plain", "prompt", text), ("whole-paste", "prompt", self.paste(text))]
        if harness == "claude":
            native = ('<cross-session-message from="uds:/private/peer.sock" '
                      'from-name="peer-a">' + body + '</cross-session-message>')
            rows += [("cross-session", "prompt", native),
                     ("cross-session+paste", "prompt", self.paste(native)),
                     ("hook-context", "context", text),
                     ("hook-context+paste", "context", self.paste(text))]
        return sid, rows, ref

    def continuations(self, sid, tid, items, payload=None):
        carrier.note_received(sid, tid, [item for item in items if item], root=self.root)
        if payload is not None:
            carrier.note_tool(sid, tid, self.root, command=carrier.tool_command(payload))
        return 1 if carrier.follow_through(sid, tid, self.root) else 0

    # (first-line marker, owed passes): only a kind that asks for work is owed one; an
    # untagged ordinary message (steer) is the turn's prompt itself. ``None`` is the
    # sealed handoff card, owed one by its transfer whatever its first line.
    MARKERS = (("[report]", 0), ("[notice]", 0), ("", 0),
               ("[요청 rq-aaaaaa] [a] → [b]", 1), ("[handoff]", 1), ("[gate]", 1), (None, 1))

    def test_same_sealed_body_gets_the_same_judgment_in_every_representation(self):
        table, broken = [], []
        hook = self.claude_hook()
        for harness in ("claude", "codex"):
            for number, (marker, expected) in enumerate(self.MARKERS):
                body = (self.CARD if marker is None else marker + " Private result." if marker
                        else "Please run the check.")
                sealed = {"handoff": self.HANDOFF} if marker is None else {}
                sid, rows, ref = self.representations(harness, body, **sealed)
                for index, (label, where, text) in enumerate(rows):
                    if sealed and label.startswith("cross-session"):
                        continue  # Claude's own SendMessage envelope carries no Hearting transfer
                    # Hook context: the rows Claude's flushed context showed (``emit_peer_context``).
                    item = (carrier.peer_report_item(text, sid, harness) if where == "prompt"
                            else hook._peer_items([{"peer": True, "text": text, "ref": ref}])[0])
                    got = self.continuations(sid, f"{harness}-{number}-{index}", [item])
                    name = "handoff-card" if marker is None else marker or "none"
                    table.append((harness, label, name, got))
                    if got != expected:
                        broken.append((harness, label, name, got))
        self.assertEqual(len(table), 54)
        self.assertEqual(broken, [], table)

    # --- each harness's own prompt and Stop boundaries ---------------------

    def claude_hook(self):
        spec = importlib.util.spec_from_file_location("carrier_equivalent_hook",
                                                      ROOT / "hooks" / "peer-message-record.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        return hook

    def codex_prompt_hook(self):
        spec = importlib.util.spec_from_file_location("carrier_equivalent_upl",
                                                      HOOKS / "userprompt-lifecycle.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["carrier_equivalent_upl"] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop("carrier_equivalent_upl", None)
        return module

    def receive(self, harness, sid, tid, prompt, records=()):
        """What the harness's own prompt boundary records for this turn."""
        if harness == "codex":
            self.codex_prompt_hook().note_turn_received(sid, tid, list(records), prompt)
            return
        hook = self.claude_hook()
        payload = {"session_id": sid, "prompt_id": tid}
        peer = carrier.peer_report_item(prompt, sid, "claude")
        hook.note_turn_received(payload, [(self.root, list(records))] if records else [], [peer])

    def stop(self, harness, sid, tid):
        """What the harness's own Stop prints when no record is still pending."""
        out = io.StringIO()
        if harness == "codex":
            with mock.patch.object(carrier, "collect", return_value=("", [])):
                carrier.stop({"session_id": sid, "turn_id": tid, "hook_event_name": "Stop"}, out)
        else:
            hook = self.claude_hook()
            with mock.patch.object(hook, "settle_stop_records"), \
                    mock.patch.object(hook, "tool_boundary_records", return_value=("", [])):
                hook.handle_stop({"session_id": sid, "prompt_id": tid, "hook_event_name": "Stop"},
                                 hook._FlushMark(out))
        return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    def test_an_untagged_peer_prompt_lets_both_stops_end_the_turn(self):
        for harness in ("claude", "codex"):
            for number, (body, owed) in enumerate((("Installed; no answer needed.", False),
                                                    ("[handoff] Take card T-1.", True))):
                with self.subTest(harness=harness, body=body):
                    sid, rows, _ref = self.representations(harness, body)
                    self.receive(harness, sid, f"stop-{number}", rows[0][2])
                    out = self.stop(harness, sid, f"stop-{number}")
                    if owed:
                        self.assertEqual([o["decision"] for o in out], ["block"])
                        self.assertIn("another session's report arrived", out[0]["reason"])
                    else:
                        self.assertEqual(out, [])

    def test_an_untagged_peer_body_shown_as_claude_hook_context_owes_nothing(self):
        hook = self.claude_hook()
        sid, rows, ref = self.representations("claude", "Installed; no answer needed.")
        shown = [{"peer": True, "text": text, "ref": ref} for _label, where, text in rows if where == "context"]
        self.assertEqual(len(shown), 2)
        self.assertEqual([item for item in hook._peer_items(shown) if item], [])
        hook.note_turn_received({"session_id": sid, "prompt_id": "ctx-1"}, [], hook._peer_items(shown))
        self.assertEqual(carrier.read_state(sid, "ctx-1", self.root).get("owed") or [], [])
        _sid, rows, ref = self.representations("claude", "[gate] Answer the card.")
        shown = [{"peer": True, "text": text, "ref": ref} for _label, where, text in rows if where == "context"]
        self.assertEqual(len([item for item in hook._peer_items(shown) if item]), 2)

    def test_a_sealed_request_is_owed_whatever_its_line_and_names_show_and_report(self):
        import peer_request
        for harness in ("claude", "codex"):
            sid = self.CLAUDE_SID if harness == "claude" else self.CODEX_SID
            for number, (role, line, owed) in enumerate((
                    ("request", "[요청 rq-abcdef] [a] → [b] check", True),
                    ("followup", "plain words", True),
                    ("report", "[handoff] looks like work", False),
                    ("cancel", "[gate] looks like work", False))):
                with self.subTest(harness=harness, role=role):
                    text, _ref = self.peer.prepare_peer_message(
                        "SEALED-BODY", self.SENDER, {"harness": harness, "session_id": sid},
                        defer=True, request={"seal": peer_request.request_seal("rq-abcdef", 2, role),
                                             "line": line})
                    item = carrier.peer_report_item(text, sid, harness)
                    if not owed:
                        self.assertIsNone(item)
                        continue
                    self.assertEqual((item["request"], item["revision"]), ("rq-abcdef", 2))
                    tid = f"sealed-{harness}-{number}"
                    self.receive(harness, sid, tid, text)
                    out = self.stop(harness, sid, tid)
                    self.assertEqual(len(out), 1)
                    self.assertIn('hearting run peer-steward show rq-abcdef', out[0]["reason"])
                    self.assertIn('hearting run peer-steward report rq-abcdef --rev 2', out[0]["reason"])

    def test_a_sealed_handoff_card_without_a_marker_is_owed_once_in_both_harnesses(self):
        # The card arrives as written; its sealed transfer (``handoff``) says it is to be
        # accepted, not only read. Claude's hook context first: the rows its real flush returns.
        hook = self.claude_hook()
        sid, _rows, ref = self.representations("claude", self.CARD, handoff=self.HANDOFF)
        shown = self.peer.emit_peer_context({"harness": "claude", "session_id": sid},
                                            "PostToolUse", stream=io.StringIO())
        self.assertEqual([row.get("ref") for row in shown], [ref])
        hook.note_turn_received({"session_id": sid, "prompt_id": "card-ctx"}, [], hook._peer_items(shown))
        self.assertEqual([o["decision"] for o in self.stop("claude", sid, "card-ctx")], ["block"])
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                sid, rows, ref = self.representations(harness, self.CARD, handoff=self.HANDOFF)
                self.assertTrue(rows[0][2].startswith(self.CARD + "\n"))
                self.assertIn("handoff accept " + ref, rows[0][2])
                self.receive(harness, sid, "card-1", rows[0][2])
                out = self.stop(harness, sid, "card-1")
                self.assertEqual([o["decision"] for o in out], ["block"])
                self.assertIn("another session's report arrived", out[0]["reason"])
                self.assertEqual(self.stop(harness, sid, "card-1"), [])

    # A short plain message quoting the long-message header: nothing is sealed as a file
    # reference, so its own first line decides and the quoted second line is not its kind.
    QUOTED_HEADER = ("Long peer message (4096 UTF-8 bytes). Preview only; do not act on it:\n"
                     "[gate] Example heading in quoted documentation.")

    def test_a_short_message_quoting_the_long_header_is_read_by_its_own_first_line(self):
        self.assertEqual(len(self.QUOTED_HEADER.encode("utf-8")), 117)
        hook = self.claude_hook()
        # Claude's hook context first (its real flush), then each harness's prompt.
        for harness, where in (("claude", "context"), ("claude", "prompt"), ("codex", "prompt")):
            with self.subTest(harness=harness, where=where):
                sid, rows, ref = self.representations(harness, self.QUOTED_HEADER)
                self.assertNotIn("body_ref", carrier._sealed_transfer(ref))
                tid = f"quote-{harness}-{where}"
                if where == "context":
                    shown = self.peer.emit_peer_context({"harness": "claude", "session_id": sid},
                                                        "PostToolUse", stream=io.StringIO())
                    self.assertEqual([row.get("ref") for row in shown], [ref])
                    hook.note_turn_received({"session_id": sid, "prompt_id": tid}, [], hook._peer_items(shown))
                else:
                    self.assertTrue(rows[0][2].startswith(self.QUOTED_HEADER + "\n"))
                    self.receive(harness, sid, tid, rows[0][2])
                self.assertEqual(self.stop(harness, sid, tid), [])

    def test_a_sealed_request_whose_seal_cannot_be_read_keeps_its_line(self):
        # Seal lookup failure alone: the request's own line (``[요청 rq-…]``) still owes the pass.
        import peer_request
        for harness in ("claude", "codex"):
            sid = self.CLAUDE_SID if harness == "claude" else self.CODEX_SID
            with self.subTest(harness=harness):
                text, _ref = self.peer.prepare_peer_message(
                    "SEALED-BODY", self.SENDER, {"harness": harness, "session_id": sid}, defer=True,
                    request={"seal": peer_request.request_seal("rq-abcdef", 2, "request"),
                             "line": "[요청 rq-abcdef] [a] → [b] check"})
                with mock.patch.object(carrier, "_sealed_transfer", return_value=None):
                    self.assertEqual(carrier.peer_report_item(text, sid, harness),
                                     {"kind": "peer-report", "required_action": "follow-through"})
                    self.receive(harness, sid, "seal-gone", text)
                out = self.stop(harness, sid, "seal-gone")
                self.assertEqual([o["decision"] for o in out], ["block"])

    def test_a_long_marked_message_keeps_its_kind_when_its_original_cannot_be_read(self):
        # Original reading failure alone: a Codex file-reference message whose original is
        # moved just after its origin was verified is classified from its sealed preview
        # line; acting still reads the complete original. Untagged or read-only stays 0.
        import session_tidy
        verify, moved = session_tidy._current_request_origin, []

        def verified_then_moved(prompt, harness, sid):
            origin = verify(prompt, harness, sid)
            path = Path(re.search(r"before acting: `([^`]+)`", prompt).group(1))
            if path.exists():
                moved.append((path, path.rename(path.with_name(path.name + ".away"))))
            return origin
        filler = "\n".join("constraint %03d: read through the final line" % n for n in range(80))
        recipient = {"harness": "codex", "session_id": self.CODEX_SID}
        with mock.patch.object(self.peer, "_reference_access_evidence_valid", return_value=True):
            for number, (line, owed) in enumerate((
                    ("[handoff] Take card T-2.", 1), ("[gate] Answer the card.", 1),
                    ("[요청 rq-abcdef] [a] → [b] check", 1),
                    # A color code is tidied away from the preview as from the original.
                    ("\x1b[31m[gate]\x1b[0m Answer the card.", 1),
                    ("Installed; no answer needed.", 0), ("[report] T-2 finished", 0))):
                with self.subTest(line=line):
                    text, _ref = self.peer.prepare_peer_message(
                        line + "\n" + filler, self.SENDER, recipient, defer=True, reference_evidence={})
                    self.assertTrue(text.startswith("Long peer message ("), text[:80])
                    self.assertEqual(self.continuations(self.CODEX_SID, f"long-{number}", [
                        carrier.peer_report_item(text, self.CODEX_SID)]), owed)
                    with mock.patch.object(session_tidy, "_current_request_origin",
                                           side_effect=verified_then_moved):
                        self.receive("codex", self.CODEX_SID, f"gone-{number}", text)
                    self.assertEqual(len(moved), number + 1)
                    out = self.stop("codex", self.CODEX_SID, f"gone-{number}")
                    self.assertEqual(len(out), owed)

    def test_a_failed_completion_beside_an_untagged_peer_message_keeps_only_its_line(self):
        failure = {"delivery_id": "d-fail", "receipt": {"children": [
            {"attempt_id": "att-" + "c" * 32, "required_action": "inspect-done-failure"}]}}
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                sid, rows, _ref = self.representations(harness, "Installed; no answer needed.")
                self.receive(harness, sid, "mixed-1", rows[0][2], [failure])
                out = self.stop(harness, sid, "mixed-1")
                self.assertEqual(len(out), 1)
                reason = out[0]["reason"]
                self.assertIn("- completion attempt=att-" + "c" * 32
                              + " required_action=inspect-done-failure", reason)
                self.assertNotIn("another session's", reason)
                self.assertEqual([line for line in reason.splitlines() if line.startswith("- ")],
                                 ["- completion attempt=att-" + "c" * 32
                                  + " required_action=inspect-done-failure"])
                self.assertEqual(self.stop(harness, sid, "mixed-1"), [])

    def test_same_handle_reference_gets_the_same_judgment_in_every_tool_shape(self):
        exact, other = "att-eeeeeeeeeeeeeeee", "att-ffffffffffffffff"
        shapes = (
            ("Bash command", lambda h: {"tool_name": "Bash", "tool_input": {"command": f"cat /private/{h}/report.md"}}),
            ("Codex cmd", lambda h: {"tool_name": "exec_command", "tool_input": {"cmd": f"cat /private/{h}/report.md"}}),
            ("Codex argv", lambda h: {"tool_name": "shell", "tool_input": {"command": ["cat", f"/private/{h}/report.md"]}}),
            ("Read file_path", lambda h: {"tool_name": "Read", "tool_input": {"file_path": f"/private/{h}/report.md"}}),
            ("Grep path", lambda h: {"tool_name": "Grep", "tool_input": {"pattern": "FAIL", "path": f"/private/{h}"}}),
            ("Glob path", lambda h: {"tool_name": "Glob", "tool_input": {"pattern": "*.md", "path": f"/private/{h}"}}),
        )
        items = carrier.owed_items([{"delivery_id": "d", "receipt": {"children": [
            {"attempt_id": exact, "required_action": "inspect-done-failure"}]}}])
        table, broken = [], []
        for index, (label, shape) in enumerate(shapes):
            for handle, expected in ((exact, 0), (other, 1)):
                got = self.continuations("sid-tool", f"t-{index}-{handle}", items, shape(handle))
                table.append((label, handle == exact, got))
                if got != expected:
                    broken.append((label, handle == exact, got))
        self.assertEqual(len(table), 12)
        self.assertEqual(broken, [], table)


if __name__ == "__main__":
    unittest.main()
