#!/usr/bin/env python3
"""Three-session discussions and the two route reservation regressions."""

import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py")
    os.execv(sys.executable, [sys.executable, runner, "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import importlib.util
import io
import json
import re
import shlex
import socketserver
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


def load_fixture(name):
    spec = importlib.util.spec_from_file_location("_three_" + name, Path(__file__).with_name(name + ".test.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


requests = load_fixture("peer_request")
routes = load_fixture("route_handover")
A, B, C = requests.A, requests.B, requests.D
pr, pm, steward = requests.pr, requests.peer_message, requests.peer_steward
session_notice = routes.session_notice
REAL_NOTIFY = session_notice.notify
import peer_request_cmd as pc  # noqa: E402
import session_shell  # noqa: E402


class ThreeSessionDiscussion(requests.Fixture):
    question = "How should a run recover?"
    result = "결론: One retry\n남은 이견: After interruption\n근거: 판 1 답 2"

    def setUp(self):
        super().setUp()
        os.environ["FLEET_NOW_LANG"] = "ko"    # the summaries below are read in Korean

    def cli(self, who, *argv):
        self.caller = who
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                rc = steward.main(argv)
            except SystemExit as exc:
                rc = exc.code
        return rc, output.getvalue()

    def open_pair(self, caller=A, first="bee", second="dee", extra=()):
        rc, out = self.cli(caller, "request", first, self.question, "--discuss-with", second, *extra)
        self.assertEqual(rc, 0, out)
        ids = tuple(dict.fromkeys(re.findall(r"\brequest=(rq-[0-9a-f]{6})\b", out)))
        self.assertEqual(len(ids), 2, out)
        return ids

    def transfer_roles(self):
        return [(seal["id"], seal["role"])
                for path in (pr.requests_dir().parent / "transfers").glob("*.json")
                if (seal := json.loads(path.read_text()).get("request"))]

    def open_with_failed_seal(self, recipient):
        send = pc._send

        def fail_one_opening(*args, **kwargs):
            if args[3]["session_id"] == recipient[1]:
                return 5, "false", "", "", "fixture-seal-failed"
            return send(*args, **kwargs)

        with mock.patch.object(pc, "_send", fail_one_opening):
            rc, out = self.cli(A, "request", "bee", self.question, "--discuss-with", "dee")
        self.assertEqual(rc, 5, out)
        self.assertIn("reason=fixture-seal-failed", out)
        left, right = (field.removeprefix("request=") for field in out.splitlines()[0].split())
        return left, right, out

    def partial(self, rq, recipient, caller=A, *, received=True, result="Keep one retry", remaining="Crash"):
        opening = pr.load(rq)["revisions"][0]["transfer_ref"]
        self.assertTrue(self.ack(opening, recipient))
        rc, out = self.report(recipient, rq, rev=1, partial=True, result=result, remaining=remaining)
        self.assertEqual(rc, 0, out)
        ref = pc._field(out, "ref")
        if received:
            self.assertTrue(self.ack(ref, caller))
        return ref

    def cross(self, rq, recipient, body, caller=A, *, received=True):
        rc, out = self.request(caller, rq, body)
        self.assertEqual(rc, 0, out)
        ref = pc._field(out, "ref")
        if received:
            self.assertTrue(self.ack(ref, recipient))
        return ref

    def final(self, rq, recipient, result="One retry"):
        rc, out = self.report(recipient, rq, rev=1, result=result, remaining="Timeout")
        self.assertEqual(rc, 0, out)

    def test_opencode_anchor_followup_reads_one_snapshot_per_transition(self):
        first, second = self.open_pair(first="dee", second="bee")
        self.partial(first, C)
        self.partial(second, B)
        ref = self.cross(first, C, "other evidence", received=False)
        self.assertEqual(pr.discussion_parent(pr.load(first)), first)
        recipient = {"harness": C[0], "session_id": C[1]}
        with mock.patch.object(pr, "load", wraps=pr.load) as reads:
            claim = pm.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
            self.assertIsNotNone(claim)
            reads.assert_called_once_with(first)
            reads.reset_mock()
            self.assertIsNotNone(pm.begin_pending_write(
                claim, recipient=recipient, receipt="opencode-prompt-inflight"))
            reads.assert_called_once_with(first)

    def test_eight_transfers_and_one_shared_synthesis(self):
        left, right = self.open_pair()
        for rq, recipient in ((left, B), (right, C)):
            rc, shown = self.show(recipient, rq)
            self.assertEqual(rc, 0, shown)
            self.assertIn(self.question, shown)
            self.assertTrue(self.ack(pr.load(rq)["revisions"][0]["transfer_ref"], recipient))
            _, shown = self.show(recipient, rq)
            self.assertIn("report-partial:", shown)
            self.assertNotIn("report-final:", shown)
            self.assertNotEqual(self.report(recipient, rq, rev=1, result="skip the first turn")[0], 0)
        self.partial(left, B, result="B agrees", remaining="B evidence")
        self.partial(right, C, result="C disagrees", remaining="C evidence")
        rc, early = self.cli(A, "request", left, self.result, "--synthesis")
        self.assertNotEqual(rc, 0, early)
        self.cross(left, B, "C disagrees. Evidence C.")
        self.final(left, B)
        self.cross(right, C, "B agrees. Evidence B.")
        self.final(right, C)
        rc, out = self.cli(A, "request", right, self.result, "--synthesis")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cli(A, "request", left, self.result, "--synthesis")[0], 0)
        self.assertNotEqual(self.cli(A, "request", left, "another synthesis", "--synthesis")[0], 0)
        for rq in (left, right):
            rc, shown = self.show(A, rq)
            self.assertEqual(rc, 0, shown)
            self.assertEqual(shown.count(self.result), 1)
            self.assertEqual(pr.load(rq)["state"], "final")
        self.assertCountEqual(self.transfer_roles(),
                              [(rq, role) for rq in (left, right)
                               for role in ("request", "report", "followup", "report")])

    def test_first_replies_need_exact_receipt_and_each_excerpt_is_once(self):
        left, right = self.open_pair(B, "ay", "dee")
        self.partial(left, A, B)
        queued = self.partial(right, C, B, received=False)
        self.assertEqual(pm._read_pending(queued)["state"], "queued")
        self.assertFalse(self.ack(queued, A))
        for rq in (left, right):
            self.assertNotIn("next=", self.show(B, rq)[1])
            self.assertNotEqual(self.request(B, rq, "compare now")[0], 0)
        self.assertFalse(any(role == "followup" for _, role in self.transfer_roles()))
        self.assertTrue(self.ack(queued, B))
        for rq, recipient in ((left, A), (right, C)):
            self.assertIn("next=", self.show(B, rq)[1])
            send = pc._send

            def replay_during_send(*args, **kwargs):
                rc, out = self.request(B, rq, "same excerpt")
                self.assertEqual(rc, 0, out)
                self.assertEqual(pc._field(out, "ref"), kwargs["ref"])
                return send(*args, **kwargs)

            with mock.patch.object(pc, "_send", side_effect=replay_during_send) as calls:
                first = self.cross(rq, recipient, "same excerpt", B)
                self.assertEqual(calls.call_count, 1)
            self.assertEqual(self.cross(rq, recipient, "same excerpt", B), first)
            self.assertNotEqual(self.request(B, rq, "different excerpt")[0], 0)
        self.assertCountEqual([rq for rq, role in self.transfer_roles() if role == "followup"], [left, right])

    def test_rejection_without_a_partial_offers_the_requester_a_stop(self):
        left, right = self.open_pair()
        self.partial(left, B, result="Answer before rejection")
        self.assertTrue(self.ack(pr.load(right)["revisions"][0]["transfer_ref"], C))
        rc, out = self.report(C, right, rev=1, reject="Out of scope")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.ack(pc._field(out, "ref"), A))
        self.assertIn("reason=discussion-partial-unreceived", self.request(A, left, "excerpt")[1])
        for rq in (left, right):
            with self.subTest(request=rq):
                rc, out = self.show(A, rq)
                self.assertEqual(rc, 0, out)
                self.assertEqual([line for line in out.splitlines() if line.startswith("next=")],
                                 [f"next={pr.REQUEST_COMMAND} {rq} --cancel"], out)

    def test_shared_deadline_uses_thirty_minutes_and_honors_an_earlier_cutoff(self):
        left, right = self.open_pair()
        first, second = pr.load(left), pr.load(right)
        self.assertEqual(first["discussion_deadline"] - first["created"], 1800)
        self.assertEqual(second["discussion_deadline"], first["discussion_deadline"])
        earlier = int(time.time()) + 40
        left, right = self.open_pair(extra=("--deadline", str(earlier)))
        for rq in (left, right):
            self.assertEqual(pr.load(rq)["discussion_deadline"], earlier)
        pr.maintain(earlier - 1)
        self.assertEqual([pr.load(rq)["state"] for rq in (left, right)], ["open", "open"])
        pr.maintain(earlier)
        self.assertEqual([pr.load(rq)["state"] for rq in (left, right)], ["cancelled", "cancelled"])

    def test_no_response_deadline_synthesizes_the_available_answer(self):
        left, right = self.open_pair()
        ref = self.partial(left, B, result="Retry only once")
        deadline = pr.load(left)["discussion_deadline"]
        pr.maintain(deadline)
        for rq in (left, right):
            _, shown = self.show(A, rq)
            self.assertIn("결론: Retry only once", shown)
            self.assertIn("최종 답", shown)
            self.assertIn(f"근거: {left} 판 1 답 1", shown)
            self.assertEqual(pr.load(rq)["state"], "cancelled")
        self.assertEqual(pr.load(left)["reports"][0]["transfer_ref"], ref)
        self.assertEqual(pr.load(right)["reports"], [])

    def test_deadline_synthesizes_even_if_both_requests_are_already_final(self):
        left, right = self.open_pair()
        self.partial(left, B)
        self.partial(right, C)
        self.cross(left, B, "C's excerpt")
        self.cross(right, C, "B's excerpt")
        self.final(left, B, "Retry")
        self.final(right, C, "Log")
        deadline = pr.load(left)["discussion_deadline"]
        pr.maintain(deadline)
        for rq in (left, right):
            _, shown = self.show(A, rq)
            self.assertIn("결론: Retry · Log", shown)
            self.assertEqual(pr.load(rq)["state"], "final")

    def test_a_cancels_both_from_the_second_id_and_keeps_the_answer(self):
        left, right = self.open_pair()
        ref = self.partial(left, B, result="Answer before stop")
        rc, out = self.cli(A, "request", right, "--cancel", "--reason", "여기까지")
        self.assertEqual(rc, 0, out)
        for rq in (left, right):
            record = pr.load(rq)
            self.assertEqual(record["state"], "cancelled")
            self.assertEqual(record["cancel"]["reason"], "여기까지")
            self.assertIn("결론: Answer before stop", self.show(A, rq)[1])
        self.assertEqual(pr.load(left)["reports"][0]["transfer_ref"], ref)

    def test_cancel_when_both_final_refuses_and_prints_new_summary_once(self):
        left, right = self.open_pair()
        for rq, recipient in ((left, B), (right, C)):
            self.partial(rq, recipient)
        for rq, recipient, result in ((left, B, "Retry"), (right, C, "Log")):
            self.cross(rq, recipient, "excerpt from the other reply")
            self.final(rq, recipient, result)
        self.assertNotIn("summary", pr.load(left)["discussion_pair"])
        rc, out = self.cli(A, "request", right, "--cancel")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"request={right} delivery=refused reason=request-closed", out.splitlines())
        summary = pr.discussion_summary_text(pr.load(left)["discussion_pair"]["summary"])
        self.assertIn("결론: Retry · Log", summary)
        self.assertIn(summary, out)
        self.assertEqual(self.cli(A, "request", left, "--cancel"),
                         (1, f"request={left} delivery=refused reason=request-closed\n"))

    def test_discussion_lock_contention_prints_a_single_refusal(self):
        left, right = self.open_pair()
        self.partial(left, B)
        self.partial(right, C)
        refusal = (1, f"request={left} delivery=refused reason=request-incomplete\n")
        with mock.patch.object(pr, "_LOCK_WAIT_S", 0.03), pr.discussion_lock(pr.load(left)):
            for args in (("excerpt",), ("--cancel",)):
                with self.subTest(args=args):
                    self.assertEqual(self.cli(A, "request", left, *args), refusal)

        lock = pr.discussion_lock

        @contextlib.contextmanager
        def contend_before_revision_send(record):
            with contextlib.ExitStack() as contender:
                if pr.unconfirmed(record):
                    contender.enter_context(lock(record))
                with lock(record):
                    yield

        with self.subTest(args=("new question", "--rev", "new")), \
                mock.patch.object(pr, "_LOCK_WAIT_S", 0.03), \
                mock.patch.object(pr, "discussion_lock", contend_before_revision_send):
            self.assertEqual(self.cli(A, "request", left, "new question", "--rev", "new"), refusal)
            self.assertEqual(pr.unconfirmed(pr.load(left)), [])

    def test_resuming_only_publishes_the_remaining_reserved_id(self):
        send = pc._send_handed_request
        remembered = []

        def first_and_stop(*args, **kwargs):
            root = args[3]
            other = root["discussion_pair"]["id"]
            remembered.extend((root["id"], other))
            self.assertEqual(pr.load(other)["discussion_parent"], root["id"])
            self.assertEqual(self.transfer_roles(), [])
            self.assertEqual(send(*args, **kwargs), 0)
            raise KeyboardInterrupt()

        with mock.patch.object(pc, "_send_handed_request", side_effect=first_and_stop):
            with self.assertRaises(KeyboardInterrupt):
                self.open_pair()
        left, right = remembered
        deadline = pr.load(left)["discussion_deadline"]
        self.assertEqual(self.transfer_roles(), [(left, "request")])
        with mock.patch.object(requests.peer_address, "resolve", side_effect=AssertionError("re-resolved")):
            rc, out = self.cli(A, "request", right, "changed question", "--discussion")
            self.assertNotEqual(rc, 0, out)
            self.assertEqual(self.transfer_roles(), [(left, "request")])
            for rq in (right, left):
                rc, out = self.cli(A, "request", rq, "--discussion")
                self.assertEqual(rc, 0, out)
                self.assertIn(f"request={left} request={right}", out)
        self.assertEqual(pr._record_ids(), {left, right})
        self.assertEqual(pr.load(right)["discussion_deadline"], deadline)
        self.assertCountEqual(self.transfer_roles(), [(left, "request"), (right, "request")])
        self.assertIn(self.question, self.show(C, right)[1])

    def test_failed_peer_seal_prints_a_resume_command_that_sends_only_the_peer(self):
        left, right, out = self.open_with_failed_seal(C)
        self.assertEqual(self.transfer_roles(), [(left, "request")])
        hint = f"request={left} delivery=refused next={pr.REQUEST_COMMAND} {left} --discussion"
        self.assertIn(hint, out.splitlines())
        argv = shlex.split(hint.partition(" next=")[2])[len(shlex.split(pr.REQUEST_COMMAND)) - 1:]
        rc, out = self.cli(A, *argv)
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr._record_ids(), {left, right})
        self.assertCountEqual(self.transfer_roles(), [(left, "request"), (right, "request")])

    def test_failed_root_seal_resumes_without_body_and_sends_only_the_root(self):
        left, right, _ = self.open_with_failed_seal(B)
        self.assertEqual(pr._record_ids(), {left, right})
        self.assertEqual(self.transfer_roles(), [(right, "request")])
        for rq in (left, right):
            rc, out = self.cli(A, "request", rq, "--discussion")
            self.assertEqual(rc, 0, out)
            self.assertCountEqual(self.transfer_roles(), [(left, "request"), (right, "request")])

    def test_new_revision_finishes_the_old_bundle_and_continues_as_ordinary(self):
        left, right = self.open_pair()
        self.partial(left, B, result="Old first answer")
        self.partial(right, C)
        self.cross(right, C, "already delivered before the new revision")
        rc, out = self.request(A, left, "A separate question", rev="new")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.current_revision(pr.load(left))["n"], 2)
        for rq in (left, right):
            self.assertIn("결론: Old first answer", self.show(A, rq)[1])
        self.assertNotEqual(self.request(A, right, "too late for the first bundle")[0], 0)
        self.final(right, C, "Late final after the new revision")
        self.assertTrue(pr.load(right)["reports"][-1]["late"])
        self.assertIn("결론: Old first answer · Keep one retry", self.show(A, right)[1])
        self.ack(pr.current_revision(pr.load(left))["transfer_ref"], B)
        self.assertEqual(self.report(B, left, rev=2, result="ordinary reply")[0], 0)

    def test_pending_excerpt_is_withdrawn_after_a_new_revision_on_the_other_side(self):
        left, right = self.open_pair()
        self.partial(left, B)
        self.partial(right, C)
        self.hold = True
        ref = self.cross(left, B, "excerpt from C", received=False)
        self.hold = False
        self.assertEqual(pm._read_pending(ref)["state"], "pending")
        rc, out = self.request(A, right, "Separate question", rev="new")
        self.assertEqual(rc, 0, out)
        record = pr.load(left)
        self.assertIn("summary", record["discussion_pair"])
        self.assertEqual(record["state"], "partial")
        self.assertEqual(pr.current_revision(record)["n"], 1)
        self.assertEqual(pm.deliver_pending_codex(ref),
                         {"status": "not-required", "reason": "request-withdrawn"})

    def test_crossing_raced_by_a_new_revision_never_lands_on_that_revision(self):
        left, right = self.open_pair()
        self.partial(left, B)
        self.partial(right, C)
        read = pc._read_body

        def open_new_revision_before_claim(args):
            if args.text == "excerpt for revision 1":
                rc, out = self.request(A, left, "new question", rev="new")
                self.assertEqual(rc, 0, out)
            return read(args)

        with mock.patch.object(pc, "_read_body", open_new_revision_before_claim):
            rc, out = self.request(A, left, "excerpt for revision 1")
        self.assertNotEqual(rc, 0, out)
        self.assertEqual(pr.revision_of(pr.load(left), 2)["followups"], [])
        self.assertFalse(any(role == "followup" for _, role in self.transfer_roles()))

    def test_resume_reconstructs_the_reserved_peer_before_any_send(self):
        publish = pr._publish_new

        def interrupted_publish(path, record):
            if "discussion_parent" in record:
                raise OSError("fixture: interrupted while writing the second record")
            return publish(path, record)

        with mock.patch.object(pr, "_publish_new", interrupted_publish):
            rc, out = self.cli(A, "request", "bee", self.question, "--discuss-with", "dee")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("delivery=refused reason=request-incomplete", out)
        (left,) = pr._record_ids()
        right = pr.load(left)["discussion_pair"]["id"]
        self.assertEqual(self.transfer_roles(), [])
        rc, out = self.cli(A, "request", left, self.question, "--discussion")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr._record_ids(), {left, right})
        self.assertCountEqual(self.transfer_roles(), [(left, "request"), (right, "request")])

    def test_other_recipient_cannot_read_or_act_on_its_neighbors_record(self):
        left, right = self.open_pair()
        self.partial(left, B, result="PRIVATE TO A")
        self.partial(right, C, result="OTHER PRIVATE TO A")
        self.cross(left, B, "shareable C excerpt")
        _, shown = self.show(B, left)
        self.assertIn("shareable C excerpt", shown)
        self.assertNotIn("OTHER PRIVATE TO A", shown)
        self.assertNotIn(right, shown)
        self.assertIn("not-a-party", self.show(B, right)[1])
        self.assertIn("not-a-party", self.show(C, left)[1])
        self.assertNotEqual(self.cli(B, "request", right, "--cancel")[0], 0)
        self.assertEqual(pr.load(right)["state"], "partial")
        self.assertEqual(self.cli(A, "request", right, "--cancel")[0], 0)
        self.assertNotIn("결론: PRIVATE TO A · OTHER PRIVATE TO A", self.show(B, left)[1])

    def test_busy_private_shell_does_not_take_an_excerpt(self):
        left, right = self.open_pair()
        self.partial(left, B)
        self.partial(right, C)
        operations = []

        class BusyShell(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                operations.append(request.pop("op"))
                reply = dict(request, ok=True, state="working", empty=True, hold="busy")
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        binding = dict(harness=C[0], sid=C[1], incarnation="test", host_pid=os.getpid(),
                       host_start="1", native_pid=os.getpid(), native_start="1",
                       socket=str(self.root / "busy.sock"))
        with socketserver.UnixStreamServer(binding["socket"], BusyShell) as server:
            os.chmod(binding["socket"], 0o600)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                self.patch(steward, "_current_shell_binding", lambda h, s: (
                    (binding, "") if (h, s) == C else (None, "")))
                self.patch(session_shell, "exact_binding", lambda *_: (binding, ""))
                self.patch(session_shell, "valid_binding", lambda *_: True)
                ref = self.cross(right, C, "respect the draft", received=False)
                self.assertEqual(pm._read_pending(ref)["state"], "pending")
                self.assertEqual(self.cross(right, C, "respect the draft", received=False), ref)
                # C is an OpenCode window: its row waits for the plugin callback, so the shell host is not
                # asked at all (nothing could be typed into the busy window, and none is even read).
                self.assertEqual(operations, [])
                self.assertNotEqual(self.report(C, right, rev=1, result="not yet received")[0], 0)
                self.assertFalse(pm._codex_steer_eligible(pm._read_pending(
                    self.cross(left, B, "Codex also uses its queue", received=False))))
            finally:
                server.shutdown()
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())

    def test_same_turns_with_each_harness_as_the_requester(self):
        for caller, recipients in ((A, ((B, "bee"), (C, "dee"))), (B, ((C, "dee"), (A, "ay"))),
                                   (C, ((A, "ay"), (B, "bee")))):
            with self.subTest(harness=caller[0]):
                (first, first_addr), (second, second_addr) = recipients
                left, right = self.open_pair(caller, first_addr, second_addr)
                for rq, recipient in ((left, first), (right, second)):
                    self.partial(rq, recipient, caller)
                for rq, recipient in ((left, first), (right, second)):
                    self.cross(rq, recipient, "excerpt", caller)
                    self.final(rq, recipient)
                    self.assertEqual([r["kind"] for r in pr.load(rq)["reports"]], ["partial", "final"])
                rc, out = self.cli(caller, "request", left, self.result, "--synthesis")
                self.assertEqual(rc, 0, out)
                self.assertIn(self.result, self.show(caller, right)[1])

    def test_codex_pane_address_reaches_prompt_in_either_opening_position(self):
        pane = "w1:p7"

        def resolve(target, **kwargs):
            if target == pane:
                return {"harness": B[0], "session_id": B[1], "pane": pane}, None
            return self._resolve(target, **kwargs)

        self.patch(requests.peer_address, "resolve", resolve)
        for position, addresses in enumerate(((pane, "dee"), ("dee", pane))):
            with self.subTest(position=position), \
                    mock.patch.object(steward, "cmd_prompt", wraps=steward.cmd_prompt) as prompt:
                ids = self.open_pair(first=addresses[0], second=addresses[1])
                self.assertEqual([call.kwargs["request"]["seal"]["id"] for call in prompt.call_args_list],
                                 list(ids))
                self.assertEqual(prompt.call_args_list[position].args[0].target, pane)

    def test_resolves_both_exact_distinct_recipients_before_writing(self):
        for other in (B[1], "playback-name", "ay"):
            rc, out = self.cli(A, "request", "bee", self.question, "--discuss-with", other)
            self.assertNotEqual(rc, 0, out)
            self.assertNotIn("unrecognized arguments", out)
            self.assertEqual(pr._record_ids(), set())
            self.assertEqual(self.transfer_roles(), [])


class RouteReservationRegressions(routes.Cases, unittest.TestCase):
    harness = "codex"

    def hint(self):
        inbox = routes.inbox
        edge = inbox._read_json(inbox.edge_generation_path(self.jobs.parent))
        return (edge or {}).get("reserved_requests", [])

    def test_r3_cancel_in_the_notice_window_notifies_the_receiver_once(self):
        rq, meta, _ = self.reserve_running()
        self.finish(meta["attempt_id"])
        send, handed, notify = pc._send_handed_request, pc._handed_over, pc._notify_handed_cancel
        recorded, notified = threading.Event(), threading.Event()
        outcome = []

        def hold_cancel(steward, record):
            if not recorded.is_set():
                recorded.set()
                self.assertTrue(notified.wait(5))
            return handed(steward, record)

        def check_notice(*args, **kwargs):
            try:
                return notify(*args, **kwargs)
            finally:
                notified.set()

        cancel = threading.Thread(target=lambda: outcome.append(self.hand(rq, cancel=True)))

        def send_and_interleave(*args, **kwargs):
            rc = send(*args, **kwargs)
            cancel.start()
            self.assertTrue(recorded.wait(5))
            return rc

        with mock.patch.object(pc, "_send_handed_request", send_and_interleave), \
                mock.patch.object(pc, "_handed_over", hold_cancel), \
                mock.patch.object(pc, "_notify_handed_cancel", check_notice), \
                mock.patch.object(pc, "_send", wraps=pc._send) as calls:
            try:
                self.maintenance()
            finally:
                notified.set()
                if cancel.ident is not None:
                    cancel.join(timeout=6)
        self.assertFalse(cancel.is_alive())
        self.assertEqual(len(outcome), 1)
        self.assertEqual(outcome[0][0], 0, outcome)
        targets = [call.args[3]["session_id"] for call in calls.call_args_list
                   if call.args[4]["role"] == "cancel"]
        self.assertEqual(targets, [routes.B])
        self.assertEqual(self.hint(), [])

    def test_r4_changed_alias_after_failed_clear_keeps_one_notice_and_drains_hint(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                rq, meta, _ = self.reserve_running(name=f"alias-{cancelled}")
                self.finish(meta["attempt_id"])
                store, send = pr._store, pc._send_handed_request
                failures, written = [], []
                self.alias_ready = True

                def fail_once(record):
                    if record["id"] == rq and "route" not in record and not failures:
                        failures.append(record["state"])
                        raise OSError("fixture: route deletion store fails")
                    return store(record)

                def send_then_cancel(*args, **kwargs):
                    rc = send(*args, **kwargs)
                    if cancelled:
                        pr.cancel(rq, reason="fixture: cancel after the seal")
                    return rc

                def notify(*args, **kwargs):
                    result = REAL_NOTIFY(*args, **kwargs)
                    written.append(result)
                    return result

                with mock.patch.object(session_notice, "notify", notify), \
                        mock.patch.object(pc, "_send_handed_request", send_then_cancel), \
                        mock.patch.object(pr, "_store", fail_once):
                    self.maintenance()
                    self.assertEqual(failures, ["cancelled" if cancelled else "open"])
                    self.assertIn(rq, self.hint())
                    self.alias_ready = False
                    self.maintenance()
                self.assertNotIn("route", pr.load(rq))
                self.assertNotIn(rq, self.hint())
                self.assertNotIn(rq, pr.maintain()["reserved"])
                self.assertEqual(len(written), 1)

    def test_r4_unexpected_notice_error_propagates_and_keeps_the_reservation(self):
        rq, meta, _ = self.reserve_running()
        self.finish(meta["attempt_id"])
        latest = routes.handover.latest_rows(self.jobs)
        reason = "notice-storage-lineage-conflict"
        with mock.patch.object(session_notice, "notify", side_effect=ValueError(reason)):
            with self.assertRaisesRegex(ValueError, f"^{reason}$"):
                pc.resolve_reservation(routes.peer_steward, self.jobs, latest, rq)
        self.assertTrue(pr.load(rq)["route"]["assigned_at"])
        self.assertIn(rq, self.hint())


def load_tests(loader, tests, pattern):
    suite = loader.loadTestsFromTestCase(ThreeSessionDiscussion)
    suite.addTests(RouteReservationRegressions(name) for name in (
        "test_r3_cancel_in_the_notice_window_notifies_the_receiver_once",
        "test_r4_changed_alias_after_failed_clear_keeps_one_notice_and_drains_hint",
        "test_r4_unexpected_notice_error_propagates_and_keeps_the_reservation",
    ))
    return suite


if __name__ == "__main__":
    unittest.main(verbosity=2)
