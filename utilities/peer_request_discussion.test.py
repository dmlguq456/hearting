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
A, B, D = fixture.A, fixture.B, fixture.D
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


if __name__ == "__main__":
    unittest.main()
