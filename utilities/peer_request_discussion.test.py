#!/usr/bin/env python3
"""Bounded peer discussions through the normal commands and isolated carriers."""

import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py")
    os.execv(sys.executable, [sys.executable, runner, "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import importlib.util
import io
import json
import socketserver
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "peer_request_fixture", Path(__file__).with_name("peer_request.test.py"))
fixture = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fixture
_SPEC.loader.exec_module(fixture)
pr, pm, steward = fixture.pr, fixture.peer_message, fixture.peer_steward
A, B, C, D = fixture.A, fixture.B, fixture.C, fixture.D
ROOT = Path(__file__).resolve().parents[1]
import peer_request_cmd as pc  # noqa: E402
import session_shell  # noqa: E402


class DiscussionTest(fixture.Fixture):
    def cli(self, who, *argv):
        self.caller = who
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                rc = steward.main(argv)
            except SystemExit as exc:
                rc = exc.code
        return rc, output.getvalue()

    def test_request_help_shows_two_session_discussion_options(self):
        rc, out = self.cli(A, "request", "--help")
        self.assertEqual(rc, 0, out)
        self.assertIn("--discussion", out)
        self.assertIn("--deadline", out)
        self.assertNotIn("--discuss-with", out)
        self.assertNotIn("--synthesis", out)

    def seed(self, requester=A, recipient=B, address="bee"):
        """Seed revision 1's opt-in field so each check exercises its own transition."""
        rc, out = self.request(requester, address, "opening question")
        self.assertEqual(rc, 0, out)
        rq = pc._field(out, "request")
        record = pr.load(rq)
        record["discussion_deadline"] = record["created"] + 1800
        pr._store(record)
        return rq

    def receive_open(self, rq, who=B):
        self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], who))

    def partial(self, rq, requester=A, recipient=B, *, acknowledge=True):
        self.receive_open(rq, recipient)
        rc, out = self.report(recipient, rq, rev=1, partial=True,
                              result="One retry passed", remaining="After interruption")
        self.assertEqual(rc, 0, out)
        report = pr.load(rq)["reports"][0]
        if acknowledge:
            self.assertTrue(self.ack(report["transfer_ref"], requester))
        return report["transfer_ref"]

    def check_turns(self, rq, expected):
        seals = []
        for path in (pr.requests_dir().parent / "transfers").glob("*.json"):
            transfer = json.loads(path.read_text())
            seal = transfer.get("request") or {}
            if seal.get("id") == rq:
                seals.append((seal["revision"], seal["role"]))
        self.assertCountEqual(seals, [(1, role) for role in expected])

    def test_opt_in_direct_answer_uses_two_messages_and_closes_the_turn(self):
        rc, out = self.cli(A, "request", "bee", "opening question", "--discussion")
        self.assertEqual(rc, 0, out)
        rq = pc._field(out, "request")
        record = pr.load(rq)
        self.assertEqual(record["discussion_deadline"] - record["created"], 1800)
        self.receive_open(rq)
        rc, out = self.report(B, rq, rev=1, result="direct answer")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(rq)["state"], "final")
        replay_rc, replay = self.report(B, rq, rev=1, result="direct answer")
        self.assertEqual(replay_rc, 0, replay)
        self.assertEqual(pc._field(replay, "ref"), pc._field(out, "ref"))
        self.assertNotEqual(self.report(B, rq, rev=1, result="second answer")[0], 0)
        self.check_turns(rq, ["request", "report"])

    def test_opt_in_honors_an_earlier_deadline_only(self):
        earlier = int(time.time()) + 25
        rc, out = self.cli(A, "request", "bee", "ask before cutoff", "--discussion", "--deadline", str(earlier))
        self.assertEqual(rc, 0, out)
        rq = pc._field(out, "request")
        self.assertEqual(pr.load(rq)["discussion_deadline"], earlier)
        pr.maintain(earlier)
        self.assertEqual(pr.load(rq)["state"], "cancelled")
        self.assertTrue(pm._request_withdrawn({"state": "pending", "refs": [pr.ref_for(rq, 1, "request")]}))

    def test_past_deadline_is_refused_before_a_request_opens(self):
        before = set(pr._record_ids())
        for value in ("0", str(int(time.time()) - 60)):
            rc, out = self.cli(A, "request", "bee", "too late", "--discussion", "--deadline", value)
            self.assertNotEqual(rc, 0, out)
            self.assertIn("reason=deadline-past", out)
        self.assertEqual(set(pr._record_ids()), before)

    def test_partial_followup_and_final_are_four_messages_in_one_revision(self):
        rq = self.seed()
        self.partial(rq)
        rc, shown = self.show(A, rq, report=1)
        self.assertEqual(rc, 0, shown)
        self.assertIn("next=", shown)
        premature, out = self.report(B, rq, rev=1, result="premature answer")
        self.assertNotEqual(premature, 0, out)
        rc, out = self.request(A, rq, "Check the interrupted case")
        self.assertEqual(rc, 0, out)
        followup = pr.load(rq)["revisions"][0]["followups"][0]
        self.assertTrue(self.ack(followup, B))
        rc, out = self.report(B, rq, rev=1, result="Use one retry", remaining="Only on safe errors")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(rq)["state"], "final")
        self.check_turns(rq, ["request", "report", "followup", "report"])
        rc, shown = self.show(A, rq)
        self.assertEqual(rc, 0, shown)
        self.assertLess(shown.index("--- report 1 "), shown.index("--- followup 1 "))
        self.assertLess(shown.index("--- followup 1 "), shown.index("--- report 2 "))

    def test_second_distinct_followup_is_refused(self):
        rq = self.seed()
        self.partial(rq)
        self.assertEqual(self.request(A, rq, "first addendum")[0], 0)
        rc, out = self.request(A, rq, "another addendum")
        self.assertNotEqual(rc, 0, out)
        self.check_turns(rq, ["request", "report", "followup"])

    def test_second_partial_is_refused(self):
        rq = self.seed()
        self.partial(rq)
        rc, out = self.report(B, rq, rev=1, partial=True, result="second partial")
        self.assertNotEqual(rc, 0, out)
        self.check_turns(rq, ["request", "report"])

    def test_existing_settlement_ends_unanswered_discussion_at_thirty_minutes(self):
        os.environ["FLEET_NOW_LANG"] = "ko"    # the summary below is read in Korean
        rq = self.seed()
        partial = self.partial(rq)
        deadline = pr.load(rq)["discussion_deadline"]
        pr.maintain(deadline - 1)
        self.assertEqual(pr.load(rq)["state"], "partial")
        pr.maintain(deadline)
        record = pr.load(rq)
        self.assertEqual(record["state"], "cancelled")
        self.assertEqual(record["reports"][0]["transfer_ref"], partial)
        rc, shown = self.show(A, rq)
        self.assertEqual(rc, 0, shown)
        for value in ("결론: One retry passed", "남은 이견: After interruption", f"근거: {rq} 판 1 답 1"):
            self.assertIn(value, shown)
        self.assertNotEqual(self.request(A, rq, "too late")[0], 0)
        self.check_turns(rq, ["request", "report"])

        other = self.seed()
        self.receive_open(other)
        with mock.patch.object(pr, "confirm", side_effect=ValueError("writer stopped after seal")):
            rc, out = self.report(B, other, rev=1, result="already sealed")
        self.assertNotEqual(rc, 0, out)
        pr.maintain(pr.load(other)["discussion_deadline"])
        self.assertEqual(pr.load(other)["state"], "final")

    def test_final_body_has_conclusion_remaining_disagreement_and_evidence(self):
        rq = self.seed()
        self.receive_open(rq)
        rc, out = self.report(B, rq, rev=1, result="Keep the retry", remaining="Queue restart",
                              artifact="receipts.md:23")
        self.assertEqual(rc, 0, out)
        ref = pr.load(rq)["reports"][0]["transfer_ref"]
        body = pm.read_peer_payload(ref)["body"]
        for value in ("결론: Keep the retry", "남은 이견: Queue restart", "근거: ", "receipts.md:23"):
            self.assertIn(value, body)
        self.assertIn(f"{rq} 판 1", body)

    def test_queue_acceptance_is_neither_a_report_nor_followup_receipt(self):
        rq = self.seed(requester=B, recipient=A, address="ay")
        rc, out = self.report(A, rq, rev=1, partial=True, result="before the original arrives")
        self.assertNotEqual(rc, 0, out)
        ref = self.partial(rq, B, A, acknowledge=False)
        self.assertEqual(pm._read_pending(ref)["state"], "queued")
        self.assertNotIn("next=", self.show(B, rq, report=1)[1])
        rc, out = self.request(B, rq, "wait for a receipt")
        self.assertNotEqual(rc, 0, out)
        self.assertTrue(self.ack(ref, B))
        with mock.patch.object(pm, "read_peer_payload", return_value=None):
            self.assertNotIn("next=", self.show(B, rq, report=1)[1])
        self.assertIn("next=", self.show(B, rq, report=1)[1])
        self.assertEqual(self.request(B, rq, "now ask")[0], 0)
        self.assertNotEqual(self.report(A, rq, rev=1, result="before followup arrives")[0], 0)

    def test_busy_private_shell_never_injects_and_replay_keeps_the_pending_ref(self):
        rq = self.seed(recipient=D, address="dee")
        self.partial(rq, recipient=D)
        ops = []

        class BusyShell(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                ops.append(request.pop("op"))
                reply = dict(request, ok=True, state="working", empty=True, hold="busy")
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        binding = dict(harness=D[0], sid=D[1], incarnation="test", host_pid=os.getpid(),
                       host_start="1", native_pid=os.getpid(), native_start="1",
                       socket=str(self.root / "shell.sock"))
        with socketserver.UnixStreamServer(binding["socket"], BusyShell) as server:
            os.chmod(binding["socket"], 0o600)
            helper = threading.Thread(target=server.serve_forever)
            helper.start()
            try:
                self.patch(steward, "_current_shell_binding", lambda *_: (binding, ""))
                self.patch(session_shell, "exact_binding", lambda *_: (binding, ""))
                self.patch(session_shell, "valid_binding", lambda *_: True)
                rc, out = self.request(A, rq, "wait while the draft is busy")
                self.assertEqual(rc, 0, out)
                self.assertIn("delivery=queued-not-delivered", out)
                ref = pr.load(rq)["revisions"][0]["followups"][0]
                self.assertEqual(pm._read_pending(ref)["state"], "pending")
                rc, out = self.request(A, rq, "wait while the draft is busy")
                self.assertEqual(rc, 0, out)
                self.assertEqual(pc._field(out, "ref"), ref)
                # D is an OpenCode window: its row waits for the plugin callback, so the shell host is not
                # asked at all (nothing could be typed into the busy window, and none is even read).
                self.assertEqual(ops, [])
            finally:
                server.shutdown()
                helper.join(timeout=2)

    def test_reentry_during_one_reserved_followup_returns_the_same_ref_and_sends_once(self):
        rq = self.seed()
        self.partial(rq)
        original = pc._send

        def send_once(*args, **kwargs):
            self.assertEqual(len(pr.unconfirmed(pr.load(rq))), 1)
            expected = kwargs["ref"]
            with mock.patch.object(pc, "_send", side_effect=AssertionError("duplicate send")):
                rc, out = self.request(A, rq, "same addendum")
            self.assertEqual(rc, 0, out)
            self.assertEqual(pc._field(out, "ref"), expected)
            return original(*args, **kwargs)

        with mock.patch.object(pc, "_send", side_effect=send_once) as send:
            rc, first = self.request(A, rq, "same addendum")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(rc, 0, first)
        ref = pr.load(rq)["revisions"][0]["followups"][0]
        rc, replay = self.request(A, rq, "same addendum")
        self.assertEqual(rc, 0, replay)
        self.assertEqual(pc._field(first, "ref"), ref)
        self.assertEqual(pc._field(replay, "ref"), ref)
        self.check_turns(rq, ["request", "report", "followup"])

    def test_same_transitions_and_final_result_on_claude_codex_and_opencode(self):
        for requester, recipient, address in ((D, A, "ay"), (A, B, "bee"), (B, D, "dee")):
            with self.subTest(harness=recipient[0]):
                rq = self.seed(requester, recipient, address)
                self.partial(rq, requester, recipient)
                rc, out = self.request(requester, rq, "check the boundary")
                self.assertEqual(rc, 0, out)
                ref = pr.load(rq)["revisions"][0]["followups"][0]
                if recipient == B:
                    self.assertFalse(pm._codex_steer_eligible(pm._read_pending(ref)))
                self.assertTrue(self.ack(ref, recipient))
                rc, out = self.report(recipient, rq, rev=1, result="one retry")
                self.assertEqual(rc, 0, out)
                record = pr.load(rq)
                self.assertEqual(record["state"], "final")
                self.assertEqual([report["kind"] for report in record["reports"]], ["partial", "final"])
                body = pm.read_peer_payload(record["reports"][-1]["transfer_ref"])["body"]
                self.assertIn("결론: one retry\n남은 이견: -\n근거: ", body)
                self.check_turns(rq, ["request", "report", "followup", "report"])

    def test_explicit_next_revision_is_ordinary_and_late_prior_answer_stays_prior(self):
        rq = self.seed()
        self.receive_open(rq)
        rc, out = self.request(A, rq, "new subject", rev="next")
        self.assertEqual(rc, 0, out)
        for text in ("ordinary first followup", "ordinary second followup"):
            self.assertEqual(self.request(A, rq, text)[0], 0)
        rc, out = self.report(B, rq, rev=1, result="old answer")
        self.assertEqual(rc, 0, out)
        rc, out = self.report(B, rq, rev=1, result="another old answer")
        self.assertNotEqual(rc, 0, out)
        record = pr.load(rq)
        self.assertTrue(record["reports"][0]["late"])
        pr.maintain(record["discussion_deadline"] + 1)
        self.assertEqual(pr.load(rq)["state"], "open")


class BusyRowReceiptTest(fixture.Fixture):
    """A Claude window's prompt hook receives while the sender still writes ``queued`` under the row lock."""

    def setUp(self):
        super().setUp()
        pm.note_display_ready({"harness": C[0], "session_id": C[1]})

    def steward(self, who, *argv):
        self.caller = who
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = steward.main(argv)
        self.assertEqual(rc, 0, output.getvalue())
        return output.getvalue()

    def open(self):
        rq = pc._field(self.steward(A, "request", "cee", "opening question", "--discussion"), "request")
        return rq, pr.load(rq)["revisions"][0]["transfer_ref"]

    def type_into_window(self, ref):
        """The window courier's steps up to its ``queued`` mark: the claimed row and the typed text."""
        who = {"harness": C[0], "session_id": C[1]}
        row = pm.reserve_pending_herdr(ref, who, receipt="session-shell-inflight")
        shown = pm.pasted_text(row)
        self.assertIsNotNone(pm.begin_pending_write(row, recipient=who, receipt="session-shell-inflight"))
        return row, shown

    def payload(self, prompt):
        return {"hook_event_name": "UserPromptSubmit", "prompt": prompt, "prompt_id": "p1",
                "session_id": C[1], "cwd": str(self.root)}

    def prompt_hook(self, prompt):
        """The hook's own ``main`` in this process, on this fixture's peer-message module."""
        path = ROOT / "hooks" / "peer-message-record.py"
        spec = importlib.util.spec_from_file_location("busy_row_prompt_hook", path)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        output = io.StringIO()
        with mock.patch.object(hook, "_read_stdin_json", return_value=self.payload(prompt)), \
                mock.patch.object(hook, "_peer_message_module", return_value=pm), \
                mock.patch.object(hook, "sweep_undelivered", return_value=[]), \
                mock.patch.object(sys, "argv", [str(path), "prompt"]), \
                contextlib.redirect_stdout(output):
            hook.main()
        return output.getvalue()

    def state_and_notices(self, ref):
        row = pm._read_pending(ref)
        notices = [record for record in pm._iter_records()
                   if record.get("transfer_ref") == ref and record.get("kind") == "notice"]
        return row["state"], row["receipt"], len(notices)

    def deliver_while_the_mark_holds_the_row(self, ref):
        row, shown = self.type_into_window(ref)
        holding, met, marked = threading.Event(), threading.Event(), []
        fsync, locked = os.fsync, pm._locked_pending_file

        def mark():
            marked.append(pm.mark_pending_prompt_queued(ref, row["rpc_claim"]))

        worker = threading.Thread(target=mark)

        def slow_fsync(fd):
            if threading.current_thread() is worker:
                holding.set()
                met.wait(20)  # the mark's own write lasts until the hook has met its lock
            return fsync(fd)

        def meet(path):
            try:
                return locked(path)
            except BlockingIOError:
                if path.name == ".lock-" + ref:
                    met.set()
                raise

        # The limit itself is checked below; here a loaded machine may finish the mark late.
        with mock.patch.object(os, "fsync", slow_fsync), \
                mock.patch.object(pm, "_locked_pending_file", meet), \
                mock.patch.object(pm, "_RECEIVE_LOCK_WAIT_S", 30.0):
            worker.start()
            try:
                self.assertTrue(holding.wait(20))
                output = self.prompt_hook(shown)
                self.assertTrue(met.is_set(), "the hook never met the held lock")
            finally:
                met.set()
                worker.join(20)
        self.assertEqual(marked, [True])
        self.assertIn(ref, output)
        self.assertEqual(self.state_and_notices(ref), ("received", "exact-peer-ref", 1))

    def answer(self, rq, **answer):
        rc, out = self.run_cmd(C, steward.cmd_report, rq=rq, rev=1, **answer)
        self.assertEqual(rc, 0, out)
        return pr.load(rq)

    def test_opening_received_under_a_held_lock_takes_each_answer(self):
        for kind, answer in (("final", {"result": "answer"}), ("partial", {"result": "half", "partial": True}),
                             ("reject", {"reject": "not mine"})):
            with self.subTest(kind=kind):
                rq, ref = self.open()
                self.deliver_while_the_mark_holds_the_row(ref)
                self.assertEqual([report["kind"] for report in self.answer(rq, **answer)["reports"]], [kind])

    def test_followup_received_under_a_held_lock_takes_the_last_answer(self):
        for kind, answer in (("final", {"result": "answer"}), ("reject", {"reject": "not mine"})):
            with self.subTest(kind=kind):
                rq, ref = self.open()
                self.assertTrue(self.ack(ref, C))
                partial = self.answer(rq, result="half", partial=True)["reports"][0]
                self.assertTrue(self.ack(partial["transfer_ref"], A))
                self.steward(A, "request", rq, "one more check")
                self.deliver_while_the_mark_holds_the_row(pr.load(rq)["revisions"][0]["followups"][0])
                self.assertEqual([report["kind"] for report in self.answer(rq, **answer)["reports"]],
                                 ["partial", kind])

    def test_lock_held_past_the_limit_ends_the_hook_inside_its_own_timeout(self):
        settings = json.loads((ROOT / "adapters/claude/settings.json").read_text(encoding="utf-8"))
        timeout = next(hook["timeout"] for group in settings["hooks"]["UserPromptSubmit"]
                       for hook in group["hooks"] if "peer-message-record.py prompt" in hook["command"])
        _rq, ref = self.open()
        row, shown = self.type_into_window(ref)
        self.assertTrue(pm.mark_pending_prompt_queued(ref, row["rpc_claim"]))
        with pm.pending_lock(ref):
            started = time.monotonic()
            run = subprocess.run([sys.executable, str(ROOT / "hooks/peer-message-record.py"), "prompt"],
                                 input=json.dumps(self.payload(shown)), text=True, capture_output=True,
                                 timeout=60, cwd=str(self.root))
            took = time.monotonic() - started
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(ref, run.stdout)
        self.assertGreaterEqual(took, pm._RECEIVE_LOCK_WAIT_S)
        self.assertLess(took, timeout)
        self.assertEqual(self.state_and_notices(ref), ("queued", "claude-pty-prompt-submitted", 0))


if __name__ == "__main__":
    unittest.main()
