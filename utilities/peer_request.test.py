#!/usr/bin/env python3
"""Peer request tests (stage 2): record, revisions, late reports, cancel, handoff.

Real files under a private state root. Only the carrier's far end is replaced
(which session is calling, address resolution, shell attachment, native queue).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import time
import unittest
from multiprocessing import get_context
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import peer_request as pr  # noqa: E402
import peer_address  # noqa: E402
import peer_obligations  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("peer_steward_request_test", str(_HERE / "peer-steward.py"))
peer_steward = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = peer_steward
_SPEC.loader.exec_module(peer_steward)
peer_message = peer_steward.peer_message

A = ("claude", "sid-aaaa-1111")   # requester
B = ("codex", "sid-bbbb-2222")    # recipient
D = ("opencode", "sid-dddd-5555")  # an OpenCode receiver (same guidance string)
B2 = ("codex", "sid-bbbb-3333")   # a lineage-confirmed successor of B, or an unconfirmed namesake
C = ("claude", "sid-cccc-4444")   # requester's successor


class Fixture(unittest.TestCase):
    """A private state root and a switchable "who is calling"."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._environ = dict(os.environ)
        self.addCleanup(self._restore)
        for key in tuple(os.environ):
            if key.startswith(("AGENT_DISPATCH_", "AGENT_SESSION_", "AGENT_THREAD_", "HERDR_")):
                os.environ.pop(key, None)
        for key, value in {
                "AGENT_PEER_LEDGER_ROOT": "peer-state", "HOME": "home", "XDG_STATE_HOME": "xdg-state",
                "XDG_CONFIG_HOME": "xdg-config", "XDG_DATA_HOME": "xdg-data",
                "HARNESS_STATE_ROOT": "harness-state", "HARNESS_DATA_ROOT": "harness-data",
                "AGENT_RUNTIME_ROOT": "runtime", "CODEX_HOME": "home/.codex",
                "CLAUDE_CONFIG_DIR": "home/.claude", "AGENT_ARTIFACT_ROOT": "artifacts"}.items():
            os.environ[key] = str(self.root / value)
        (self.root / "jobs.log").touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.root / "jobs.log")
        self.caller = A
        self.successors = {}      # {(harness, sid): (new_sid, new_harness)} confirmed lineage
        self.sent = []            # transports reached (shell/codex/native)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.patch(peer_steward, "_current_session_identity", lambda: (self.caller[1], self.caller[0]))
        self._orig_binding = peer_steward._current_shell_binding
        self.patch(peer_steward, "_current_shell_binding", lambda h, s: (None, ""))
        self.patch(peer_steward, "_prompt_codex_native_owner", lambda sid: None)
        self.patch(peer_steward, "_prompt_codex_owner_conflict", lambda sid: False)
        self._orig_schedule = peer_steward._schedule_message_obligation
        self.patch(peer_steward, "_schedule_message_obligation", self._schedule)
        self.patch(peer_steward, "_prompt_carrier_note", lambda *a, **k: None)
        self.patch(peer_steward, "_record", lambda **k: self.records.append(k))
        self.records = []
        self.scheduled = []
        self.hold = False
        self.patch(peer_address, "resolve", self._resolve)
        self.patch(peer_message, "peer_alias", lambda h, s: "[%02x]" % (sum(map(ord, s)) % 256))
        self.patch(peer_message, "deliver_pending_codex", self._deliver_codex)
        import dispatch_seat_handover as handover
        self.patch(handover, "session_successor", self._successor)
        self.patch(handover, "lineage_graph", self._lineage_graph)

    def _restore(self):
        os.environ.clear()
        os.environ.update(self._environ)

    def patch(self, obj, name, value):
        patcher = mock.patch.object(obj, name, value)
        patcher.start()
        self.stack.callback(patcher.stop)

    def _schedule(self, row, target, *a, **k):
        self.scheduled.append(row["ref"])

    def _resolve(self, target, **kw):
        table = {"[bb]": B, "bee": B, "[aa]": A, "ay": A}
        for name, (harness, sid) in (("bee", B), ("ay", A), ("cee", C), ("bee2", B2), ("dee", D)):
            if target in (name, sid):
                return {"harness": harness, "session_id": sid}, None
        return None, "target-not-found"

    def _deliver_codex(self, ref, **kw):
        # The native queue's far end: the row is queued, not received.
        row = peer_message._read_pending(ref)
        if peer_request_withdrawn(row):
            return {"status": "not-required", "reason": "request-withdrawn"}
        if self.hold:
            return {"status": "unverified", "reason": "native-queue-held"}
        self.sent.append(ref)
        with peer_message.pending_lock(ref):
            current = peer_message._read_pending(ref)
            peer_message._save_pending(dict(current, state="queued", receipt="native-queue-accepted"))
        return {"status": "queued", "reason": "native-queue-accepted"}

    def _successor(self, sid, *, harness=None, read_context=None):
        return self.successors.get((harness, sid), ("", ""))

    def _lineage_graph(self, **_kwargs):
        return mock.Mock(
            edges=tuple((h, sid, new_sid) for (h, sid), (new_sid, new_h) in self.successors.items() if h == new_h),
            seat_edges=tuple((old, (new_h, new_sid)) for old, (new_sid, new_h) in self.successors.items()))

    # --- helpers
    def run_cmd(self, who, func, **fields):
        self.caller = who
        defaults = dict(target=None, text=None, body_file=None, body_stdin=False, title=None, rev=None,
                        cancel=False, reason=None, rq=None, partial=False, reject=None, result=None,
                        remaining=None, artifact=None, file=None, report=None, all=False)
        defaults.update(fields)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = func(argparse.Namespace(**defaults))
        return rc, out.getvalue()

    def request(self, who, target, text="please review", **kw):
        return self.run_cmd(who, peer_steward.cmd_request, target=target, text=text, **kw)

    def report(self, who, rq=None, received=True, **kw):
        """`received`: the receiver took the newest revision in first (a report answers a received revision)."""
        record = pr.load(rq) if rq else None
        if received and record and record["revisions"] and kw.get("rev") is None and not any(
                (peer_message._read_pending(r["transfer_ref"]) or {}).get("state") == "received"
                for r in record["revisions"]):
            self.ack(record["revisions"][-1]["transfer_ref"], who)
        return self.run_cmd(who, peer_steward.cmd_report, rq=rq, **kw)

    def show(self, who, rq=None, **kw):
        return self.run_cmd(who, peer_steward.cmd_show, rq=rq, **kw)

    def new_request(self, text="please review the change", **kw):
        rc, out = self.request(A, "bee", text, **kw)
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        return request_id, out

    def ack(self, ref, who=B):
        """The exact receiver's ACK (what the native receive path writes)."""
        with peer_message.pending_lock(ref):
            row = peer_message._read_pending(ref)
            transfer = peer_message._read_transfer_record(ref)
            evidence = peer_message._exact_receiver_evidence(
                ref, transfer, row, {"harness": who[0], "session_id": who[1]})
            if evidence is None:
                return False
            peer_message._save_pending(dict(row, state="received", receipt="exact-native-history",
                                            received_at=time.time(), text=""))
            return True


def peer_request_withdrawn(row):
    return peer_message._request_withdrawn(row)


class RecordAndFlowTest(Fixture):
    def test_a_delivery_complete_leaves_the_request_open_for_both_sides(self):
        request_id, out = self.new_request()
        self.assertIn("delivery=queued-not-delivered", out)
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.assertTrue(self.ack(ref))
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")
        self.assertEqual(pr.load(request_id)["state"], "open")
        self.assertEqual([r["id"] for r in pr.session_requests(*A)["out"]], [request_id])
        self.assertEqual([r["id"] for r in pr.session_requests(*B)["in"]], [request_id])

    def test_wire_is_one_line_and_the_body_is_only_in_the_sealed_payload(self):
        request_id, out = self.new_request("BODY-1-nonce\nsecond line", title="검토 TITLE-nonce")
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        row = peer_message._read_pending(ref)
        self.assertNotIn("BODY-1-nonce", row["text"])
        self.assertIn("[요청 %s]" % request_id, row["text"])
        self.assertIn("show %s" % request_id, row["text"])
        self.assertEqual(peer_message.read_peer_payload(ref)["body"], "BODY-1-nonce\nsecond line")
        rc, shown = self.show(B, request_id)
        self.assertEqual(rc, 0, shown)
        self.assertIn("BODY-1-nonce", shown)

    def test_b_partial_keeps_open_final_closes_reject_carries_reason(self):
        request_id, _ = self.new_request()
        rc, out = self.report(B, request_id, partial=True, result="half done")
        self.assertEqual(rc, 0, out)
        self.assertIn("state=partial", out)
        self.assertEqual(pr.load(request_id)["state"], "partial")
        rc, out = self.report(B, request_id, result="all done")
        self.assertIn("state=final", out)
        self.assertEqual(pr.load(request_id)["state"], "final")
        other, _ = self.new_request("second")
        rc, out = self.report(B, other, reject="out of scope")
        self.assertEqual(pr.load(other)["state"], "rejected")
        line = peer_message._read_pending(pr.load(other)["reports"][0]["transfer_ref"])["text"]
        self.assertIn("거절", line)
        self.assertIn("out of scope", line)

    def _delay_warning(self, ref, age, hook):
        row = peer_message._read_pending(ref)
        with mock.patch.object(time, "time", return_value=row["created"] + age):
            if hook:
                stream = io.StringIO()
                with mock.patch.object(peer_message, "_pending_rows", return_value=[row]):
                    peer_message.emit_peer_context({"harness": A[0], "session_id": A[1]}, stream=stream)
                return ref[:8] in stream.getvalue()
            return peer_steward._ensure_sender_delay_notice_if_due(row) is not None

    def test_cancelled_pending_messages_skip_only_their_own_delay_warning(self):
        self.patch(peer_obligations, "ensure_normal_runner", lambda *a, **k: None)
        for hook in (False, True):
            for case in ("original", "followup", "superseded", "unknown", "missing-cancel",
                         "wrong-original", "bad-followups", "unreadable"):
                with self.subTest(case=case, hook=hook):
                    rc, out = self.request(A, "dee", f"cancel {case} {hook}", rev="one")
                    self.assertEqual(rc, 0, out)
                    rid = out.split()[0].split("=")[1]
                    ref = pr.load(rid)["revisions"][0]["transfer_ref"]
                    if case in ("followup", "bad-followups"):
                        self.assertEqual(self.request(A, rid, "one more thing")[0], 0)
                        ref = pr.load(rid)["revisions"][0]["followups"][0]
                    if case == "superseded":
                        self.assertEqual(self.request(A, rid, "next", rev="two")[0], 0)
                    rc, out = self.run_cmd(A, peer_steward.cmd_request, target=rid, cancel=True)
                    self.assertEqual(rc, 0, out)
                    record = pr.load(rid)
                    if case == "unknown":
                        record["cancel"].update(deadline=True, notice_ref=" ")
                    elif case == "missing-cancel":
                        record.pop("cancel")
                    elif case == "wrong-original":
                        record["revisions"][0]["transfer_ref"] = "f" * 32
                    elif case == "bad-followups":
                        record["revisions"][0]["followups"] = "prefix-" + ref
                    if case == "unreadable":
                        pr._record_path(rid).write_bytes(b"{")
                    else:
                        pr._store(record)
                    before = peer_message._read_pending(ref)
                    self.assertEqual(before["state"], "pending")
                    self.assertFalse(self._delay_warning(ref, 3599, hook))
                    expected = case not in ("original", "followup")
                    self.assertEqual(self._delay_warning(ref, 3600, hook), expected)
                    if not expected:
                        self.assertEqual(peer_message._read_pending(ref), before)
                        self.assertIsNone(peer_obligations.ObligationStore().get("delay-" + ref))

    def test_delay_notice_checks_the_original_on_both_sender_paths(self):
        self.patch(peer_obligations, "ensure_normal_runner", lambda *a, **k: None)
        # "queued" was handed to the recipient's native I/O; the answered ones were replied to
        # while their row still read pending. Neither is "still pending delivery".
        # A follow-up that never arrived is not answered by a report on the original.
        silent = ("queued", "final", "partial", "late", "codex", "received")

        for hook in (False, True):
            for case in silent + ("unreported", "reserved", "unreadable", "followup",
                                  "answered-before-followup"):
                with self.subTest(hook=hook, case=case):
                    who = B if case == "codex" else D
                    dest = "bee" if who == B else "dee"
                    rc, out = self.request(A, dest, f"check {case} {hook}", rev="one")
                    self.assertEqual(rc, 0, out)
                    rid = out.split()[0].split("=")[1]
                    ref = pr.load(rid)["revisions"][0]["transfer_ref"]
                    if case == "answered-before-followup":
                        rc, out = self.report(who, rid, rev=1, received=False, result="so far", partial=True)
                        self.assertEqual(rc, 0, out)
                    if case in ("followup", "answered-before-followup"):
                        rc, out = self.request(A, rid, "one more thing")
                        self.assertEqual(rc, 0, out)
                        ref = pr.load(rid)["revisions"][0]["followups"][0]
                    if case == "received":
                        self.assertTrue(self.ack(ref, D))
                    elif case in ("queued", "unreadable"):
                        with contextlib.redirect_stdout(io.StringIO()):
                            rc = peer_message.main(["pending", "--to-harness", D[0],
                                "--to-session-id", D[1], "--queued", ref, "--message-id", "msg_" + ref])
                        self.assertEqual(rc, 0)
                    if case == "late":
                        self.assertEqual(self.request(A, rid, "new head", rev="two")[0], 0)
                    if case == "reserved":
                        pr.reserve_report(rid, kind="final", revision=1, result="pending seal",
                                          reporter={"harness": D[0], "session_id": D[1]})
                    elif case in ("final", "partial", "late", "followup", "codex"):
                        rc, out = self.report(who, rid, rev=1, received=False,
                                              result="review", partial=case == "partial")
                        self.assertEqual(rc, 0, out)
                        self.assertEqual(pr.load(rid)["reports"][0]["late"], case == "late")
                    if case == "unreadable":
                        pr._record_path(rid).write_bytes(b"{")
                    before = peer_message._read_pending(ref)
                    self.assertEqual(before["state"], "queued" if case in ("queued", "unreadable", "codex") else
                                     "received" if case == "received" else "pending")
                    # A handed-over row needs no readable request to stay quiet.
                    expected = case not in silent + ("unreadable",)
                    self.assertFalse(self._delay_warning(ref, 3599, hook))
                    self.assertEqual(self._delay_warning(ref, 3600, hook), expected)
                    after = peer_message._read_pending(ref)
                    for key in ("state", "receipt", "actual_message_id"):
                        self.assertEqual(after.get(key), before.get(key))
                    if not expected:
                        self.assertEqual(after, before)
                        self.assertFalse(self._delay_warning(ref, 3600, not hook))
                    duty = peer_obligations.ObligationStore().get("delay-" + ref)
                    self.assertEqual(bool(duty), expected and not hook)
                    if duty:
                        self.assertTrue(self._delay_warning(ref, 3601, False))
                        self.assertFalse(self._delay_warning(ref, 3601, True))

    def test_only_written_messages_are_reported_undelivered_after_the_recipient_ended(self):
        # The ledger's own re-ask and closure notice were written by nobody: neither side is told
        # that they did not arrive, by the cancel notice or by the one-hour warning.
        import peer_steward_native
        import dispatch_seat_handover as handover
        self.patch(sys, "path", [*sys.path, str(_HERE.parent / "tools")])
        from fleet.collectors import steward
        ended = set()

        def lifetime(harness, sid, *a, **k):
            return "ended" if sid in ended else "live"

        self.patch(peer_steward, "_schedule_message_obligation", self._orig_schedule)
        self.patch(peer_obligations, "ensure_normal_runner", lambda *a, **k: None)
        self.patch(peer_steward, "_current_shell_binding", lambda h, s: (None, "attachment-missing"))
        self.patch(peer_steward, "native_lifetime", lifetime)
        self.patch(peer_steward_native, "native_lifetime", lifetime)
        self.patch(steward, "session_liveness", lifetime)
        self.patch(handover, "_chain_end", lambda graph, h, s: (s, "self"))
        shown = []

        def runner():
            for _ in range(3):
                store = peer_obligations.ObligationStore()
                for duty in store.list():
                    if duty["state"] not in ("complete", "cancelled"):
                        peer_steward._resume_message_obligation(duty, store)

        def boundary():
            stream = io.StringIO()
            with mock.patch.object(time, "time", return_value=time.time() + 7200):
                peer_message.emit_peer_context({"harness": A[0], "session_id": A[1]}, "PostToolUse",
                                               stream=stream, native_delivery=True)
            shown.append(stream.getvalue())

        start = time.time()
        request_id, _ = self.new_request(title="t")
        original = pr.load(request_id)["revisions"][0]["transfer_ref"]
        ended.add(B[1])
        for days in (0, 4, 8):
            pr.maintain(now=start + days * 86400)
            runner()
            boundary()
        record = pr.load(request_id)
        self.assertEqual((record["state"], bool(record["reask"].get("ref"))), ("cancelled", True))
        seen = "".join(shown)
        self.assertEqual(seen.count("Your peer message ref"), 1, seen)
        self.assertEqual(seen.count("Your peer message ref %s " % original), 1, seen)
        self.assertEqual(seen.count("요청 %s 만료:" % request_id), 1, seen)
        self.assertNotIn("1시간 이상 전달 미확인", seen)

        # The requester ends before its closure notice arrives: the session named as that
        # notice's sender did not write it either.
        ended.clear()
        second, _ = self.new_request("second", title="t2")
        ended.add(B[1])
        for days in (0, 4, 8):
            pr.maintain(now=start + days * 86400)
            runner()
        closure = pr.load(second)["cancel"]["notice_ref"]
        self.assertEqual(peer_message._read_pending(closure)["state"], "pending")
        ended.add(A[1])
        runner()
        store = peer_obligations.ObligationStore()
        self.assertEqual(store.get("message-" + closure)["observation"]["reason"], "recipient-session-ended")
        self.assertIsNone(store.get("delay-" + closure))

    def test_report_reaches_the_requester_as_one_line_and_names_the_report(self):
        request_id, _ = self.new_request()
        self.report(B, request_id, result="수정 후 병합 - head 7403b0a")
        record = pr.load(request_id)
        row = peer_message._read_pending(record["reports"][0]["transfer_ref"])
        self.assertEqual((row["to"]["harness"], row["to"]["session_id"]), A)
        self.assertIn("[요청 답 %s]" % request_id, row["text"])
        self.assertEqual(record["reports"][0]["reporter"]["session_id"], B[1])
        kind = [r for r in self.records if r["kind"] == "report"]
        self.assertTrue(kind)


    def test_send_line_carries_recipient_load(self):
        import peer_steward_native
        self.patch(peer_steward_native, "native_lifetime", lambda *a, **k: "live")
        self.new_request()
        _second, out = self.new_request()
        self.assertIn('load="open 2 · live"', out)
        self.assertEqual(pr.recipient_load("codex", B[1]), 'load="open 2 · live"')

    def test_recipient_load_omits_token_when_unreadable(self):
        import peer_steward_native
        self.patch(peer_steward_native, "native_lifetime", lambda *a, **k: "unknown")
        self.assertEqual(pr.recipient_load("codex", B[1]), "")
        self.assertEqual(pr.recipient_load("codex", None), "")
        self.assertEqual(pr.recipient_load("", B[1]), "")


class RevisionAndCancelTest(Fixture):
    def test_c_late_report_stays_on_its_revision(self):
        request_id, _ = self.new_request(title="t", rev="판1")
        ref1 = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.ack(ref1)
        rc, out = self.request(A, request_id, "new head", rev="판2")
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=2 supersedes=1", out)
        # B received only revision 1, so its report answers revision 1.
        rc, out = self.report(B, request_id, result="old verdict")
        self.assertIn("late=true", out)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "open")
        self.assertEqual(record["revisions"][0]["state"], "superseded")
        self.assertTrue(record["reports"][0]["late"])
        line = peer_message._read_pending(record["reports"][0]["transfer_ref"])["text"]
        self.assertIn("판 1(대체됨)", line)
        rc, out = self.report(B, request_id, result="new verdict", rev=2)
        self.assertEqual(pr.load(request_id)["state"], "final")
        self.assertFalse(pr.load(request_id)["reports"][1]["late"])

    def test_c2_report_without_rev_answers_the_newest_received_revision(self):
        # Revision 1 received, revision 2 sent but only queued: the report is revision 1, late.
        request_id, _ = self.new_request(title="t", rev="판1")
        self.ack(pr.load(request_id)["revisions"][0]["transfer_ref"])
        self.request(A, request_id, "new head", rev="판2")
        ref2 = pr.load(request_id)["revisions"][1]["transfer_ref"]
        self.assertNotEqual(peer_message._read_pending(ref2)["state"], "received")
        rc, out = self.report(B, request_id, result="LATE-old", received=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=1 late=true", out)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "open")
        self.assertEqual(record["revisions"][1]["state"], "current")
        line = peer_message._read_pending(record["reports"][0]["transfer_ref"])["text"]
        self.assertIn("[요청 답 %s 판 1(대체됨)]" % request_id, line)
        # Revision 2 then reaches B: the next report answers it and closes the request.
        self.ack(ref2)
        rc, out = self.report(B, request_id, result="FINAL-new", received=False)
        self.assertIn("revision=2 late=false state=final", out)
        self.assertEqual(pr.load(request_id)["state"], "final")

    def test_c3_report_with_nothing_delivered_is_refused_and_names_rev(self):
        self.hold = True        # no revision reaches B's transport at all
        request_id, _ = self.new_request(title="t", rev="판1")
        self.request(A, request_id, "new head", rev="판2")
        rc, out = self.report(B, request_id, result="guess", received=False)
        self.assertEqual(rc, 1, out)
        self.assertIn("reason=report-revision-unreceived", out)
        self.assertIn("--rev N", out)
        self.assertEqual(pr.load(request_id)["reports"], [])
        # An explicit --rev is the person's choice and stands.
        rc, out = self.report(B, request_id, result="named", rev=2, received=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=2", out)

    def test_c4_explicit_rev_keeps_a_late_report_late_even_when_revision_2_is_received(self):
        # (가) The hook just delivered revision 2: "newest received" is 2, but the guidance's --rev 1 wins.
        request_id, _ = self.new_request(title="t", rev="판1")
        self.ack(pr.load(request_id)["revisions"][0]["transfer_ref"])
        self.request(A, request_id, "new head", rev="판2")
        self.ack(pr.load(request_id)["revisions"][1]["transfer_ref"])
        rc, out = self.report(B, request_id, result="LATE-old", rev=1, received=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=1 late=true state=open", out)
        self.assertEqual(pr.load(request_id)["state"], "open")

    def test_c5_a_successor_reports_a_queued_revision_of_its_predecessor(self):
        # (나) The predecessor's row is only queued (receipt lags a turn boundary): still accepted.
        request_id, _ = self.new_request(title="t", rev="판1")
        ref1 = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.assertEqual(peer_message._read_pending(ref1)["state"], "queued")
        self.successors[B] = (B2[1], B2[0])
        rc, out = self.report(B2, request_id, result="HANDOFF", received=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=1", out)

    def test_c6_report_commands_carry_the_revision_of_the_line_they_come_with(self):
        # (라) Guidance, `show <rq>` and the list all print the --rev N command; one string for every harness.
        texts = {}
        for name, who, target in (("codex", B, "bee"), ("claude", C, "cee"), ("opencode", D, "dee")):
            rc, out = self.request(A, target, "first", title="t", rev="판1")
            request_id = out.split()[0].split("=")[1]
            rc, out = self.request(A, request_id, "second", rev="판2")
            record = pr.load(request_id)
            guided = []
            for number in (1, 2):
                row = peer_message._read_pending(record["revisions"][number - 1]["transfer_ref"])
                guidance = peer_message.receiver_guidance(
                    row["text"], {"harness": who[0], "session_id": who[1]})
                self.assertIn("report %s --rev %d --result" % (request_id, number), guidance)
                self.assertIn("report %s --rev %d --partial --result" % (request_id, number), guidance)
                self.assertIn("report %s --rev %d --reject" % (request_id, number), guidance)
                self.assertNotIn("--rev %d" % (3 - number), guidance)
                guided.append(guidance.replace(request_id, "RQ"))
            texts[name] = guided
            rc, shown = self.show(who, request_id)
            self.assertIn("report %s --rev 2 --result" % request_id, shown)
            self.assertRegex(shown, r"(?m)^report-final: hearting run peer-steward report %s --rev 2 --result" % request_id)
            self.assertRegex(shown, r"(?m)^report-partial: .* --rev 2 --partial --result")
            rc, shown = self.show(who, request_id, rev=1)
            self.assertIn("report %s --rev 1 --partial --result" % request_id, shown)
            rc, listing = self.show(who)
            self.assertIn("report %s --rev 2 --result" % request_id, listing)
            rc, shown = self.show(A, request_id)
            self.assertNotIn("report %s --rev" % request_id, shown)
        self.assertEqual(len({tuple(v) for v in texts.values()}), 1, texts)

    def test_d_superseded_pending_revision_is_not_sent_anywhere(self):
        self.hold = True
        request_id, _ = self.new_request(title="t", rev="판1")
        ref1 = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.assertEqual(peer_message._read_pending(ref1)["state"], "pending")
        self.hold = False
        rc, out = self.request(A, request_id, "second", rev="판2")
        self.assertEqual(rc, 0, out)
        row1 = peer_message._read_pending(ref1)
        self.assertTrue(peer_message._request_withdrawn(row1))
        # The native-queue carrier and the hook/plugin claim both refuse it.
        self.assertEqual(peer_message.deliver_pending_codex.__name__, "_deliver_codex")
        self.assertIsNone(peer_message._reserve_pending_herdr(
            ref1, {"harness": B[0], "session_id": B[1]}, receipt="opencode-prompt-inflight"))
        self.assertEqual(peer_message._read_pending(ref1)["state"], "pending")
        ref2 = pr.load(request_id)["revisions"][1]["transfer_ref"]
        self.assertFalse(peer_message._request_withdrawn(peer_message._read_pending(ref2)))

    def test_d_claude_hook_context_shows_only_the_current_revision(self):
        rc, out = self.request(A, "cee", "first", title="t", rev="판1")
        request_id = out.split()[0].split("=")[1]
        rc, out = self.request(A, request_id, "second", rev="판2")
        stream = io.StringIO()
        with mock.patch.object(peer_message, "_NATIVE_BOUNDARY_EVENTS", frozenset()):
            peer_message.emit_peer_context({"harness": C[0], "session_id": C[1]}, "UserPromptSubmit",
                                           stream=stream)
        text = stream.getvalue()
        self.assertEqual(text.count("[요청 %s]" % request_id), 1, text)

    def test_runner_closes_a_withdrawn_revision_without_a_sender_notice(self):
        self.hold = True
        with mock.patch.object(peer_obligations, "ensure_normal_runner"):
            self.patch(peer_steward, "_schedule_message_obligation", self._real_schedule)
            request_id, _ = self.new_request(title="t", rev="판1")
            ref1 = pr.load(request_id)["revisions"][0]["transfer_ref"]
            self.hold = False
            self.request(A, request_id, "second", rev="판2")
            store = peer_obligations.ObligationStore()
            duty = store.get("message-" + ref1)
            self.assertIsNotNone(duty)
            with mock.patch.object(peer_steward, "_ensure_sender_delay_notice") as delay:
                peer_steward._resume_message_obligation_scoped(duty, store)
            delay.assert_not_called()
            closed = store.get("message-" + ref1)
            self.assertEqual(closed["state"], "cancelled")
            self.assertEqual(closed["observation"]["reason"], "request-withdrawn")
            self.assertEqual(peer_message._read_pending(ref1)["state"], "pending")

    def _real_schedule(self, row, target, *a, **k):
        return self._orig_schedule(row, target, *a, **k)

    def test_e_cancel_after_delivery_sends_a_read_only_notice_and_keeps_receipt(self):
        request_id, _ = self.new_request(title="t")
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.ack(ref)
        rc, out = self.request(A, request_id, cancel=True, reason="not needed")
        self.assertIn("state=cancelled", out)
        self.assertIn("notice=", out)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "cancelled")
        self.assertEqual(record["revisions"][0]["state"], "cancelled")
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")
        notice = peer_message._read_pending(record["cancel"]["notice_ref"])
        self.assertIn("[요청 취소 %s]" % request_id, notice["text"])
        self.assertNotIn("멈", notice["text"])
        self.assertEqual(peer_request_kind(notice), ("notice", True))

    def test_runner_closes_a_withdrawn_revision_that_followed_a_confirmed_successor(self):
        self.hold = True
        with mock.patch.object(peer_obligations, "ensure_normal_runner"):
            self.patch(peer_steward, "_schedule_message_obligation", self._real_schedule)
            request_id, _ = self.new_request(title="t", rev="판1")
            ref1 = pr.load(request_id)["revisions"][0]["transfer_ref"]
            self.successors[B] = (B2[1], B2[0])
            self.hold = False
            self.request(A, request_id, "second", rev="판2")
            store = peer_obligations.ObligationStore()
            duty = store.get("message-" + ref1)
            peer_steward._resume_message_obligation_scoped(duty, store)
            closed = store.get("message-" + ref1)
            self.assertEqual((closed["state"], closed["observation"].get("reason")),
                             ("cancelled", "request-withdrawn"))

    def test_the_session_shell_carrier_names_a_withdrawn_revision_before_anything_else(self):
        import session_shell
        rc, out = self.request(A, "cee", "first", title="t", rev="판1")
        request_id = out.split()[0].split("=")[1]
        ref1 = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.request(A, request_id, "second", rev="판2")
        result = session_shell.deliver_pending(ref1, C[0], C[1])
        self.assertEqual((result["ok"], result["reason"], result["not_started"]),
                         (False, "request-withdrawn", True))
        self.assertEqual(peer_message._read_pending(ref1)["state"], "pending")

    def test_cancel_before_delivery_needs_no_notice(self):
        self.hold = True
        request_id, _ = self.new_request(title="t")
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        rc, out = self.request(A, request_id, cancel=True)
        self.assertIn("notice=not-needed", out)
        self.assertTrue(peer_message._request_withdrawn(peer_message._read_pending(ref)))

    def _lifetime(self, ended):
        """Patch the runtime's ended/live judgment for exactly the `ended` sessions."""
        import peer_steward_native as native
        return mock.patch.object(native, "native_lifetime",
                                 lambda h, s: "ended" if (h, s) in ended else "live")

    def _cancel_rows(self, request_id):
        directory = pr.requests_dir().parent / "pending"
        rows = []
        for path in directory.glob("*.json"):
            row = json.loads(path.read_text())
            if (row.get("request") or {}).get("role") == "cancel" \
                    and row["request"].get("id") == request_id:
                rows.append(row)
        return rows

    def test_cancel_to_an_ended_session_queues_no_notice_and_says_why(self):
        request_id, _ = self.new_request(title="t")
        with self._lifetime({B}):
            rc, out = self.request(A, request_id, cancel=True, reason="receiver gone")
        self.assertEqual(rc, 0, out)
        self.assertIn("state=cancelled notice=no-receiver reason=recipient-session-ended", out)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "cancelled")
        self.assertIsNone(record["cancel"]["notice_ref"])
        self.assertEqual(record["cancel"]["notice_skipped"], "no-receiver")
        self.assertEqual(self._cancel_rows(request_id), [])

    def test_cancel_to_a_live_session_still_sends_its_notice(self):
        request_id, _ = self.new_request(title="t")
        with self._lifetime(set()):
            rc, out = self.request(A, request_id, cancel=True, reason="not needed")
        self.assertEqual(rc, 0, out)
        self.assertIn("state=cancelled notice=queued-not-delivered", out)
        self.assertEqual(len(self._cancel_rows(request_id)), 1)
        self.assertEqual(self._cancel_rows(request_id)[0]["to"]["session_id"], B[1])

    def test_cancel_whose_recipient_ended_but_successor_lives_notices_the_successor(self):
        request_id, _ = self.new_request(title="t")
        self.successors[B] = (B2[1], B2[0])
        with self._lifetime({B}):
            rc, out = self.request(A, request_id, cancel=True, reason="not needed")
        self.assertEqual(rc, 0, out)
        self.assertIn("state=cancelled notice=queued-not-delivered", out)
        rows = self._cancel_rows(request_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["to"]["session_id"], B2[1])

    def _successor_unreadable_for_b(self, sid, *, harness=None, read_context=None):
        """The lineage read fails exactly for B: unreadable, forked and unresolved
        all surface from `session_successor` as OSError, and `follow` then leaves
        the request on B. Every other session follows normally."""
        if (harness, sid) == B:
            raise OSError("handover-unreadable: fixture")
        return self.successors.get((harness, sid), ("", ""))

    def _patch_successor_unreadable_for_b(self):
        import dispatch_seat_handover as handover
        return mock.patch.object(handover, "session_successor", self._successor_unreadable_for_b)

    def test_pending_for_lineage_successor_shows_predecessor_row_once(self):
        # A sealed peer-request row addressed to B, moved to successor B2 by
        # lineage: `pending --to-session-id B2` shows it (the OpenCode plugin's
        # only path), B and an unrelated C do not, and the single pending claim
        # lets it be taken once.
        request_id, _ = self.new_request(title="t")
        record = pr.load(request_id)
        ref = record["revisions"][0]["transfer_ref"]
        self.successors[B] = (B2[1], B2[0])

        def pending_refs(who):
            return [row["ref"] for row in peer_message.pending_messages(
                {"harness": who[0], "session_id": who[1]})]

        self.assertIn(ref, pending_refs(B2))
        self.assertNotIn(ref, pending_refs(B))
        self.assertNotIn(ref, pending_refs(C))
        # The single pending claim arbitrates the two paths: back at the
        # pending state, B2's reserve takes the row's one claim and a second
        # reserve (the runner racing the pending read) gets nothing.
        row = peer_message._read_pending(ref)
        peer_message._save_pending(
            {k: v for k, v in row.items() if k != "rpc_claim"} | {"state": "pending"})
        first = peer_message.reserve_pending_herdr(
            ref, {"harness": B2[0], "session_id": B2[1]})
        self.assertIsNotNone(first)
        second = peer_message.reserve_pending_herdr(
            ref, {"harness": B2[0], "session_id": B2[1]})
        self.assertIsNone(second)
        self.assertTrue(peer_message.release_unsent_herdr_claim(first))

    def test_cancel_whose_successor_read_fails_queues_the_notice_despite_the_ended_original(self):
        # A live successor may stand behind B while the ledger is unreadable at
        # the cancel moment: the ended original alone must not drop the notice,
        # because delivery re-follows the lineage to that successor.
        request_id, _ = self.new_request(title="t")
        with self._lifetime({B}), self._patch_successor_unreadable_for_b():
            rc, out = self.request(A, request_id, cancel=True, reason="not needed")
        self.assertEqual(rc, 0, out)
        self.assertIn("state=cancelled notice=queued-not-delivered", out)
        self.assertNotIn("notice=no-receiver", out)
        record = pr.load(request_id)
        self.assertIsNotNone(record["cancel"]["notice_ref"])
        self.assertNotIn("notice_skipped", record["cancel"])
        rows = self._cancel_rows(request_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["to"]["session_id"], B[1])

    def test_cancel_is_the_requesters_alone_and_closed_requests_refuse(self):
        request_id, _ = self.new_request(title="t")
        rc, out = self.request(B, request_id, cancel=True)
        self.assertEqual(rc, 1)
        self.assertIn("not-the-requester", out)
        self.report(B, request_id, result="done")
        rc, out = self.request(A, request_id, cancel=True)
        self.assertIn("request-closed", out)


class HandoffAndAddressTest(Fixture):
    def test_f_confirmed_successor_inherits_the_open_work_and_unsent_revision(self):
        self.hold = True
        request_id, _ = self.new_request(title="t")
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.successors[B] = (B2[1], B2[0])
        self.assertEqual([r["id"] for r in pr.session_requests(*B2)["in"]], [request_id])
        self.assertEqual(pr.session_requests(*B)["in"], [])
        row = peer_message._read_pending(ref)
        self.assertEqual(peer_message.pending_delivery_recipient(row)["session_id"], B2[1])
        rc, out = self.report(B2, request_id, result="done by successor")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(request_id)["state"], "final")
        self.assertEqual(pr.load(request_id)["reports"][0]["reporter"]["session_id"], B2[1])

    def test_f_report_goes_to_the_requesters_confirmed_successor(self):
        request_id, _ = self.new_request(title="t")
        self.successors[A] = (C[1], C[0])
        self.report(B, request_id, result="done")
        row = peer_message._read_pending(pr.load(request_id)["reports"][0]["transfer_ref"])
        self.assertEqual(row["to"]["session_id"], C[1])
        self.assertEqual([r["id"] for r in pr.session_requests(*C)["out"]], [request_id])

    def test_g_an_unconfirmed_namesake_neither_inherits_nor_may_report(self):
        request_id, _ = self.new_request(title="t")
        self.assertEqual(pr.session_requests(*B2)["in"], [])
        rc, out = self.report(B2, request_id, result="x")
        self.assertEqual(rc, 1)
        self.assertIn("reporter-not-recipient", out)
        self.assertEqual(pr.load(request_id)["reports"], [])
        rc, out = self.show(B2, request_id)
        self.assertIn("not-a-party", out)

    def test_g_an_unreadable_lineage_leaves_the_request_on_its_session(self):
        request_id, _ = self.new_request(title="t")
        with mock.patch("dispatch_seat_handover.session_successor", side_effect=OSError("unreadable")):
            self.assertEqual([r["id"] for r in pr.session_requests(*B)["in"]], [request_id])
            self.assertEqual(pr.current_recipient(pr.load(request_id))["session_id"], B[1])

    def test_o_ack_after_a_lineage_change_is_refused_for_the_old_session(self):
        self.hold = True
        request_id, _ = self.new_request(title="t")
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        self.successors[B] = (B2[1], B2[0])
        self.assertFalse(self.ack(ref, B))
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        self.assertTrue(self.ack(ref, B2))

    def test_h_unresolved_or_ambiguous_address_makes_no_record(self):
        rc, out = self.request(A, "nobody-home", "x")
        self.assertEqual(rc, 5)
        self.assertIn("request=- delivery=refused reason=target-not-found", out)
        with mock.patch.object(peer_address, "resolve", return_value=(None, "target-ambiguous")):
            rc, out = self.request(A, "dup", "x")
        self.assertIn("target-ambiguous", out)
        self.assertFalse(list((self.root / "peer-state" / "peer-messages").glob("requests/rq-*.json")))
        self.assertFalse(list((self.root / "peer-state" / "peer-messages").glob("pending/*.json")))

    def test_request_to_self_and_empty_body_are_refused(self):
        rc, out = self.request(A, "ay", "x")
        self.assertIn("request-to-self", out)
        rc, out = self.request(A, "bee", "  ")
        self.assertIn("empty-body", out)

    def test_j_report_without_an_id(self):
        first, _ = self.new_request(title="one")
        self.ack(pr.load(first)["revisions"][0]["transfer_ref"])
        rc, out = self.report(B, result="done")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(first)["state"], "final")
        a, _ = self.new_request(title="two")
        b, _ = self.new_request(title="three")
        self.ack(pr.load(a)["revisions"][0]["transfer_ref"])
        rc, out = self.report(B, result="done")
        self.assertEqual(rc, 1)
        self.assertIn("request-ambiguous", out)
        self.assertIn(a, out)
        self.assertIn(b, out)
        rc, out = self.report(B, a, result="done")
        self.assertEqual(rc, 0, out)
        rc, out = self.report(B2, result="x")
        self.assertIn("no-open-request", out)


class SealedBodyTest(Fixture):
    def test_i_show_reads_the_sealed_revision_even_if_the_source_file_changes(self):
        source = self.root / "body.txt"
        source.write_text("BODY-file-v1\nline two\n", encoding="utf-8")
        rc, out = self.request(A, "bee", title="t", text=None, body_file=str(source))
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        source.write_text("CHANGED", encoding="utf-8")
        source.unlink()
        rc, shown = self.show(B, request_id)
        self.assertEqual(rc, 0, shown)
        self.assertIn("BODY-file-v1", shown)
        self.assertIn("line two", shown)
        self.assertEqual(pr.load(request_id)["state"], "open")

    def test_the_printed_commands_open_and_answer_the_request_without_agent_home(self):
        # 12-14: OpenCode's shell tool carries no AGENT_HOME, so the line's command failed there.
        rc, out = self.request(A, "dee", "BODY-no-env", title="t")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        line = pr.render_line(pr.load(request_id), "request", revision=1)
        command = line.split("열기: ", 1)[1].split(" │ ", 1)[0]
        self.assertTrue(self.ack(ref, D))
        launchers = self.root / "bin"
        launchers.mkdir()
        (launchers / "hearting").symlink_to(_HERE.parent / "tools/install/harness.sh")  # as install links it
        env = {key: os.environ[key] for key in (
            "AGENT_PEER_LEDGER_ROOT", "AGENT_DISPATCH_JOBS", "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME",
            "XDG_DATA_HOME", "HARNESS_STATE_ROOT", "HARNESS_DATA_ROOT", "AGENT_RUNTIME_ROOT")}
        env["PATH"] = os.pathsep.join((str(launchers), os.path.dirname(sys.executable), "/usr/bin", "/bin"))
        env["OPENCODE_SESSION_ID"] = D[1]
        # Left to itself the launcher keeps byte-code under this fixture's state root, and what a
        # command leaves running still writes it there while the fixture's folder is removed.
        if os.environ.get("PYTHONPYCACHEPREFIX"):
            env["PYTHONPYCACHEPREFIX"] = os.environ["PYTHONPYCACHEPREFIX"]
        else:
            env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.assertNotIn("AGENT_HOME", env)

        def shell(text):
            done = subprocess.run(["/bin/sh", "-c", text], cwd=self.root, env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return done.stdout

        shown = shell(command)
        self.assertIn("BODY-no-env", shown)
        final = next(row.split(": ", 1)[1] for row in shown.splitlines() if row.startswith("report-final: "))
        self.assertIn("kind=final", shell(final.replace("<one line>", "done")))
        self.assertEqual(pr.load(request_id)["state"], "final")

    def test_i_unreadable_body_is_named_and_recorded_once_and_the_request_stays_open(self):
        request_id, _ = self.new_request("sealed body", title="t")
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        payload = peer_message._payload_path(ref)
        payload.chmod(0o600)
        payload.write_text("tampered", encoding="utf-8")
        rc, shown = self.show(B, request_id)
        self.assertEqual(rc, 1)
        self.assertIn("body=unreadable", shown)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "open")
        self.assertEqual([e["event"] for e in record["events"]].count("body_unreadable"), 1)

    def test_show_without_an_id_lists_open_work_by_direction(self):
        request_id, _ = self.new_request(title="the title")
        rc, listing = self.show(B)
        self.assertIn("← %s open" % request_id, listing)
        rc, listing = self.show(A)
        self.assertIn("→ %s open" % request_id, listing)
        self.report(B, request_id, result="done")
        self.assertIn("requests=none", self.show(B)[1])

    def test_k_guidance_names_show_and_report_without_the_body_for_every_harness(self):
        texts = {}
        for name, who in (("codex", B), ("claude", C), ("opencode", D)):
            rc, out = self.request(A, {"codex": "bee", "claude": "cee", "opencode": "dee"}[name],
                                   "SECRET-BODY-nonce", title="t")
            request_id = out.split()[0].split("=")[1]
            record = pr.load(request_id)
            row = peer_message._read_pending(record["revisions"][0]["transfer_ref"])
            guidance = peer_message.receiver_guidance(
                row["text"], {"harness": who[0], "session_id": who[1]})
            self.assertIn("show %s" % request_id, guidance)
            self.assertIn("report %s" % request_id, guidance)
            self.assertNotIn("SECRET-BODY-nonce", guidance)
            self.assertNotIn("SECRET-BODY-nonce", row["text"])
            texts[name] = guidance.replace(request_id, "RQ")
        self.assertEqual(len(set(texts.values())), 1, texts)

    def test_k_reports_and_cancel_notices_are_read_only_guidance(self):
        request_id, _ = self.new_request(title="t")
        self.report(B, request_id, result="done")
        record = pr.load(request_id)
        row = peer_message._read_pending(record["reports"][0]["transfer_ref"])
        guidance = peer_message.receiver_guidance(row["text"], {"harness": A[0], "session_id": A[1]})
        self.assertIn("read only", guidance)
        self.assertNotIn("Reply once", guidance)

    def test_request_rows_have_no_inline_fallback_for_a_non_codex_receiver(self):
        rc, out = self.request(A, "cee", "NO-INLINE-nonce\n" * 400, title="t")
        request_id = out.split()[0].split("=")[1]
        row = peer_message._read_pending(pr.load(request_id)["revisions"][0]["transfer_ref"])
        guidance = peer_message.receiver_guidance(row["text"], {"harness": C[0], "session_id": C[1]})
        self.assertNotIn("NO-INLINE-nonce", guidance)
        self.assertLess(len(row["text"].encode()), 1500)


class KindAndRetentionTest(Fixture):
    CASES = (("[steer] go", "steer", False), ("[handoff] card", "handoff", False),
             ("[gate] ask", "gate-relay", False), ("[report] done", "report", True),
             ("[notice] fyi", "notice", True), ("plain words", "steer", False),
             ("[요청 rq-aaaaaa] x", "request", False), ("[요청 답 rq-aaaaaa] x", "report", True),
             ("[요청 취소 rq-aaaaaa] x", "notice", True))

    def test_m_one_table_gives_the_same_kind_to_ledger_carrier_and_hook(self):
        import codex_turn_carrier as carrier
        hook_spec = importlib.util.spec_from_file_location(
            "peer_message_record_hook", str(_HERE.parent / "hooks" / "peer-message-record.py"))
        hook = importlib.util.module_from_spec(hook_spec)
        hook_spec.loader.exec_module(hook)
        for text, kind, read_only in self.CASES:
            self.assertEqual(peer_steward._prompt_message_kind(text), kind, text)
            self.assertEqual(hook._kind_for_body(text, False), kind, text)
            self.assertEqual(pr.message_kind(text), (kind, read_only), text)
            item = carrier.peer_body_item(text)
            # Only a kind that asks for work owes the follow-through pass; an
            # ordinary message (steer) is the turn's prompt itself.
            self.assertEqual(item is None, read_only or kind == "steer", text)
        sealed = {"request": pr.request_seal("rq-aaaaaa", 1, "report")}
        self.assertEqual(pr.message_kind("plain words", sealed), ("report", True))
        sealed = {"request": pr.request_seal("rq-aaaaaa", 1, "request")}
        self.assertEqual(pr.message_kind("[report] looks like one", sealed), ("request", False))
        # A sealed handoff transfer is a handoff whatever its card's first line says.
        self.assertEqual(pr.message_kind("read this card", {"handoff": {"card_generation": 7}}),
                         ("handoff", False))

    def test_l_retention_removes_only_closed_records_older_than_fourteen_days(self):
        old_open, _ = self.new_request(title="open")
        closed, _ = self.new_request(title="closed")
        self.report(B, closed, result="done")
        for request_id in (old_open, closed):
            record = pr.load(request_id)
            record["updated"] = time.time() - 40 * 86400
            pr._atomic_write(pr._record_path(request_id), record)
        removed = pr.prune()
        self.assertEqual(removed, [closed])
        self.assertIsNotNone(pr.load(old_open))
        self.assertEqual([r["id"] for r in pr.session_requests(*A)["out"]], [old_open])
        recent, _ = self.new_request(title="recent")
        self.report(B, recent, result="done")
        self.assertEqual(pr.prune(), [])

    def test_l_index_and_record_disagree_the_record_wins(self):
        request_id, _ = self.new_request(title="t")
        # The index names the request for C and names an id with no record: the records win.
        pr._index_store({request_id: ["%s:%s" % A, "%s:%s" % C], "rq-ffffff": ["%s:%s" % C] * 2})
        self.assertEqual(pr.session_requests(*C)["in"], [])
        self.assertEqual([r["id"] for r in pr.session_requests(*B)["in"]], [request_id])
        self.assertEqual(pr._index_load(), {request_id: ["%s:%s" % A, "%s:%s" % B]})


class FailureBoundaryTest(Fixture):
    def _fail_seal(self):
        patch = mock.patch.object(peer_message, "_write_body_payload", side_effect=OSError("disk"))
        patch.start()
        self.addCleanup(patch.stop)
        return patch

    def test_n_a_failed_seal_leaves_no_record_and_no_index(self):
        patch = self._fail_seal()
        rc, out = self.request(A, "bee", "x", title="t")
        self.assertNotEqual(rc, 0)
        self.assertTrue(out.startswith("request=- delivery=refused"), out)
        self.assertEqual(list((self.root / "peer-state" / "peer-messages" / "requests").glob("rq-*.json")), [])
        self.assertEqual(pr.session_requests(*A)["out"], [])

    def test_n_a_failed_new_revision_seal_keeps_the_current_one(self):
        request_id, _ = self.new_request(title="t", rev="판1")
        patch = self._fail_seal()
        rc, out = self.request(A, request_id, "second", rev="판2")
        self.assertNotEqual(rc, 0)
        self.assertIn("delivery=refused", out)
        record = pr.load(request_id)
        self.assertEqual(len(record["revisions"]), 1)
        self.assertEqual(record["revisions"][0]["state"], "current")

    def test_n_a_failed_report_seal_leaves_the_state(self):
        request_id, _ = self.new_request(title="t")
        patch = self._fail_seal()
        rc, out = self.report(B, request_id, result="done")
        self.assertNotEqual(rc, 0)
        self.assertEqual(pr.load(request_id)["state"], "open")
        self.assertEqual(pr.load(request_id)["reports"], [])

    def test_n_a_queued_report_is_already_final_and_exit_zero(self):
        self.new_request(title="t")
        request_id = pr.session_requests(*B)["in"][0]["id"]
        self.hold = False
        rc, out = self.report(B, request_id, result="done")
        self.assertEqual(rc, 0)
        self.assertIn("state=final", out)
        self.assertIn("delivery=queued-not-delivered", out)

    def test_n_first_line_is_the_delivery_word_and_preparing_ids_are_incomplete(self):
        request_id, out = self.new_request(title="t")
        self.assertRegex(out.split()[1], r"^delivery=(delivered|queued-not-delivered)$")
        # A request whose first revision was never sealed (its writer died before the seal):
        # not readable, not reportable, and still listed on both sides as not confirmed.
        dangling = pr.reserve(pr.load(request_id)["requester"], pr.load(request_id)["recipient"], title="x")
        shown = self.show(B, dangling)[1]
        self.assertIn("request-incomplete", shown)
        self.assertIn("revision=1 state=unconfirmed", shown)
        self.assertIn("request-incomplete", self.report(B, dangling, result="x")[1])
        self.assertEqual({r["id"] for r in pr.session_requests(*B)["in"]}, {request_id, dangling})
        self.assertEqual({r["id"] for r in pr.session_requests(*A)["out"]}, {request_id, dangling})
        self.assertIn("%s unconfirmed" % dangling, self.show(A)[1])
        self.assertEqual(pr.load(dangling)["state"], "preparing")


class LockOrderTest(Fixture):
    def test_o_request_lock_is_outermost_and_never_held_across_a_send(self):
        held_when_sending, nested = [], []
        original_send = peer_steward._cmd_prompt_native
        original_lock = pr.request_lock

        def send(*a, **k):
            held_when_sending.append(list(pr._LOCKS_HELD))
            return original_send(*a, **k)

        @contextlib.contextmanager
        def pending_probe(key="prepare"):
            with original_pending(key):
                yield
        original_pending = peer_message.pending_lock

        def request_probe(key):
            # A request (or index) lock taken while a pending lock is held is the inversion.
            if getattr(self, "_pending_depth", 0):
                nested.append(key)
            return original_lock(key)

        @contextlib.contextmanager
        def counting_pending(key="prepare", **kwargs):
            self._pending_depth = getattr(self, "_pending_depth", 0) + 1
            try:
                with original_pending(key, **kwargs) as lock:
                    yield lock
            finally:
                self._pending_depth -= 1

        self.patch(peer_steward, "_cmd_prompt_native", send)
        self.patch(peer_message, "pending_lock", counting_pending)
        self.patch(pr, "request_lock", request_probe)
        request_id, _ = self.new_request(title="t", rev="판1")
        self.request(A, request_id, "second", rev="판2")
        self.report(B, request_id, result="old", rev=1)
        self.report(B, request_id, result="new", rev=2)
        other, _ = self.new_request(title="u")
        self.request(A, other, cancel=True)
        self.assertTrue(held_when_sending)
        self.assertEqual([held for held in held_when_sending if held], [])
        self.assertEqual(nested, [])


    # --- age contract (2026-12-14): re-ask once at 3d, expire after 2 more ---

    def _age_record(self, request_id, **fields):
        path = pr._record_path(request_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        record.update(fields)
        path.write_text(json.dumps(record), encoding="utf-8")
        return record

    def test_three_days_quiet_reasks_once_then_expires_with_sender_notice(self):
        request_id, _ = self.new_request()
        record = pr.load(request_id)
        base = record["updated"]
        self._age_record(request_id, updated=base - 4 * 86400)
        counts = pr.maintain(now=base)
        self.assertEqual(counts["reasked"], 1, counts)
        after = pr.load(request_id)
        self.assertEqual(after["state"], "open")
        self.assertIn("reask", after)
        notice_ref = after["reask"]["ref"]
        row = peer_message._read_pending(notice_ref)
        self.assertIsNotNone(row)
        self.assertEqual((row["to"] or {}).get("session_id"), B[1])
        # A second pass right away does not re-ask again.
        self.assertEqual(pr.maintain(now=base)["reasked"], 0)
        # Two more quiet days: expiry through the cancel path + sender notice.
        counts = pr.maintain(now=base + 2 * 86400 + 1)
        self.assertEqual(counts["expired"], 1, counts)
        expired = pr.load(request_id)
        self.assertEqual(expired["state"], "cancelled")
        self.assertTrue((expired.get("cancel") or {}).get("deadline"))
        self.assertIn("만료", expired["cancel"]["reason"])
        notice = expired["cancel"].get("notice_ref")
        self.assertTrue(notice)
        notice_row = peer_message._read_pending(notice)
        self.assertEqual((notice_row["to"] or {}).get("session_id"), A[1])
        # The re-ask row (still pending) is withdrawn for every writer.
        self.assertTrue(peer_request_withdrawn(
            peer_message._read_pending(notice_ref)))

    def test_reply_resets_reask_without_moving_the_activity_time(self):
        request_id, _ = self.new_request()
        base = pr.load(request_id)["updated"]
        self._age_record(request_id, updated=base - 3 * 86400)
        self.assertEqual(pr.maintain(now=base)["reasked"], 1)
        rc, out = self.report(B, request_id, result="half done", partial=True)
        self.assertEqual(rc, 0, out)
        replied = pr.load(request_id)["updated"]
        self.assertEqual(pr.maintain(now=replied + 2 * 86400)["expired"], 0)
        fresh = pr.load(request_id)
        self.assertEqual((fresh["state"], fresh["updated"]), ("partial", replied))
        self.assertNotIn("reask", fresh)
        self.assertEqual(pr.maintain(now=replied + 3 * 86400)["reasked"], 1)

    def test_delayed_maintenance_reasks_from_the_revision_time(self):
        request_id, _ = self.new_request()
        base = pr.load(request_id)["updated"]
        self.assertEqual(pr.maintain(now=base + 3 * 86400)["reasked"], 1)
        rc, out = self.request(A, request_id, "revised", rev="v2")
        self.assertEqual(rc, 0, out)
        revised = pr.load(request_id)["updated"]
        self.assertEqual(pr.maintain(now=revised + 4 * 86400)["reasked"], 1)
        self.assertEqual(pr.load(request_id)["reask"]["revisions"], 2)

    def test_ended_recipient_uses_the_same_clock(self):
        request_id, _ = self.new_request()
        base = pr.load(request_id)["updated"]
        with mock.patch("peer_steward_native.native_lifetime", return_value="ended") as lifetime:
            self.assertEqual(pr.maintain(now=base + 1)["expired"], 0)
            lifetime.assert_not_called()
            self.successors[B] = (B2[1], B2[0])
            self.assertEqual(pr.maintain(now=base + 3 * 86400)["reasked"], 1)
        ref = pr.load(request_id)["reask"]["ref"]
        self.assertEqual(peer_message._read_pending(ref)["to"]["session_id"], B2[1])

    def test_claim_survives_crash_and_is_never_sent_again(self):
        request_id, _ = self.new_request()
        base = pr.load(request_id)["updated"]
        record = self._age_record(request_id, updated=base - 4 * 86400)
        with mock.patch.object(pr, "_age_send", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                pr._age_pass(record, base)
        self.assertNotIn("ref", pr.load(request_id)["reask"])
        with mock.patch.object(pr, "_age_send") as send:
            self.assertIsNone(pr._age_pass(record, base + 1))
            send.assert_not_called()

    def test_expiry_skips_notice_to_ended_requester(self):
        request_id, _ = self.new_request()
        base = pr.load(request_id)["updated"]
        self.assertEqual(pr.maintain(now=base + 3 * 86400)["reasked"], 1)
        with mock.patch("peer_request_cmd._recipient_ended", return_value=True), \
             mock.patch.object(pr, "_age_send") as send:
            self.assertEqual(pr.maintain(now=base + 5 * 86400)["expired"], 1)
            send.assert_not_called()
        self.assertEqual(pr.load(request_id)["cancel"]["notice_skipped"], "no-receiver")


class RealLineage(Fixture):
    """Hearting's own lineage rows, not a replaced reader."""

    def setUp(self):
        super().setUp()
        self.stack.close()  # undo the Fixture's lineage replacements; keep the carrier ones
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (("_current_session_identity", lambda: (self.caller[1], self.caller[0])),
                            ("_current_shell_binding", lambda h, s: (None, "")),
                            ("_prompt_codex_native_owner", lambda sid: None),
                            ("_prompt_codex_owner_conflict", lambda sid: False),
                            ("_schedule_message_obligation", self._schedule),
                            ("_prompt_carrier_note", lambda *a, **k: None),
                            ("_record", lambda **k: self.records.append(k))):
            self.patch(peer_steward, name, value)
        self.patch(peer_address, "resolve", self._resolve)
        self.patch(peer_message, "peer_alias", lambda h, s: "[%02x]" % (sum(map(ord, s)) % 256))
        self.patch(peer_message, "deliver_pending_codex", self._deliver_codex)
        self.hold = True

class RealLineageTest(RealLineage):
    """The confirmed-successor rule against Hearting's own lineage rows."""

    def write_succession(self, harness, old, new):
        directory = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "session-tidy" / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        with open(directory / "seat-1.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "succession", "source": "tidy-clear", "harness": harness,
                                     "from": old, "sid": new, "ts": 1}) + "\n")

    def test_a_session_tidy_succession_row_moves_the_request_and_nothing_else_does(self):
        request_id, _ = self.new_request(title="t")
        self.assertEqual(pr.session_requests(*B2)["in"], [])
        self.write_succession(B[0], B[1], B2[1])
        self.assertEqual([r["id"] for r in pr.session_requests(*B2)["in"]], [request_id])
        rc, out = self.report(B2, request_id, result="from the successor")
        self.assertEqual(rc, 0, out)
        stranger = ("codex", "sid-bbbb-9999")
        rc, out = self.report(stranger, request_id, result="x")
        self.assertIn("reporter-not-recipient", out)

    def handover_to_codex(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy

        row = handover.record_retire_handover(
            C[1], C[0], B[1], B[0], successor_seat=tidy.Seat("pane", "codex-handoff"))
        self.assertEqual(row["from"], {"harness": C[0], "sid": C[1]})

    def receive_revision(self, ref, who):
        row = peer_message._read_pending(ref)
        receiver = {"harness": who[0], "session_id": who[1]}
        self.assertEqual(peer_message.receive_peer_message(row["text"], receiver), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual(received["state"], "received")
        self.assertEqual(received["exact_receiver_receipt"]["effective_recipient"]["harness"], who[0])
        self.assertEqual(received["exact_receiver_receipt"]["effective_recipient"]["session_id"], who[1])
        return received

    def assert_report_cutover(self, *, successor_seals_first):
        import peer_request_cmd as report_cmd

        rc, out = self.request(A, "cee", title="handover during report")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        original = pr.load(request_id)
        self.receive_revision(pr.current_revision(original)["transfer_ref"], C)
        context = get_context("fork")
        ready, resume = (context.Barrier(2, timeout=20) for _ in range(2))
        answer = self.root / "former-reporter.json"
        reserve = pr.reserve_report

        def former_reporter():
            def pause_before_reservation(*args, **kwargs):
                ready.wait()
                resume.wait()
                return reserve(*args, **kwargs)

            with mock.patch.object(pr, "reserve_report", side_effect=pause_before_reservation):
                address = request_id if successor_seals_first else None
                rc, out = self.report(C, address, received=False, result="former receiver", rev=1)
                answer.write_text(json.dumps([rc, out]))

        former = context.Process(target=former_reporter)
        former.start()

        def finish_former():
            resume.wait()
            former.join(timeout=20)
            self.assertEqual(former.exitcode, 0)

        send = report_cmd._send

        def before_successor_seal(*args, **kwargs):
            # The new recipient's number is reserved, but the result is still open.
            record = pr.load(request_id)
            self.assertEqual(record["state"], "open")
            self.assertEqual([item["n"] for item in record["sending"]], [1])
            finish_former()
            return send(*args, **kwargs)

        try:
            ready.wait()
            self.handover_to_codex()
            with mock.patch.object(report_cmd, "_send", side_effect=(
                    send if successor_seals_first else before_successor_seal)):
                rc, out = self.report(B, request_id, received=False, result="current receiver", rev=1)
            self.assertEqual(rc, 0, out)
            if successor_seals_first:
                finish_former()
        finally:
            if former.is_alive():
                resume.abort()
                former.join(timeout=3)
            if former.is_alive():
                former.kill()
                former.join(timeout=5)
            former.close()

        record = pr.load(request_id)
        self.assertEqual([(item["n"], item["revision"], item["reporter"]["harness"],
                           item["reporter"]["session_id"]) for item in record["reports"]],
                         [(1, 1, *B)])
        self.assertEqual((record["seq"], record["state"], record["sending"]),
                         (original["seq"] + 1, "final", []))
        reports = [row for path in peer_message._pending_dir().glob("*.json")
                   if (row := peer_message._read_pending(path.stem))
                   and (row.get("request") or {}).get("id") == request_id
                   and (row.get("request") or {}).get("role") in ("report", "late-report")]
        self.assertEqual([row["ref"] for row in reports], [record["reports"][0]["transfer_ref"]])
        self.assertEqual(json.loads(answer.read_text()), [
            1, f"report={request_id} delivery=refused reason=recipient-handed-over recipient={B[0]}:{B[1]}\n"])

    def test_stale_explicit_report_cannot_reserve_after_successor_seals(self):
        self.assert_report_cutover(successor_seals_first=True)

    def test_stale_automatic_report_cannot_reserve_while_successor_seals(self):
        self.assert_report_cutover(successor_seals_first=False)

    def test_report_reserved_before_handover_can_still_seal(self):
        import peer_request_cmd as report_cmd

        rc, out = self.request(A, "cee", title="report already reserved")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        send = report_cmd._send
        reservations = []

        def handover_after_reservation(*args, **kwargs):
            (reservation,) = pr.load(request_id)["sending"]
            reservations.append(reservation["ref"])
            self.handover_to_codex()
            return send(*args, **kwargs)

        with mock.patch.object(report_cmd, "_send", side_effect=handover_after_reservation):
            rc, out = self.report(C, request_id, received=False, result="already reserved", rev=1)
        self.assertEqual(rc, 0, out)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "final")
        self.assertEqual([(row["n"], row["revision"], row["transfer_ref"]) for row in record["reports"]],
                         [(1, 1, reservations[0])])

    def test_cross_harness_handover_keeps_rev_one_and_its_partial_and_receipt(self):
        requests = []
        for mode in ("automatic", "explicit"):
            rc, out = self.request(A, "cee", title=mode)
            self.assertEqual(rc, 0, out)
            request_id = out.split()[0].split("=")[1]
            ref = pr.current_revision(pr.load(request_id))["transfer_ref"]
            received = self.receive_revision(ref, C)
            rc, out = self.report(C, request_id, partial=True, result="started by Claude")
            self.assertEqual(rc, 0, out)
            requests.append((request_id, received, pr.load(request_id)))

        self.handover_to_codex()
        for request_id, received, original in requests:
            rc, out = self.show(B)
            self.assertEqual(rc, 0, out)
            self.assertIn(request_id, out)
            self.assertEqual(pr.session_requests(*C)["in"], [])
            args = {"rev": 1} if original["title"] == "explicit" else {}
            rc, out = self.report(B, request_id, received=False, result="finished by Codex", **args)
            self.assertEqual(rc, 0, out)
            updated = pr.load(request_id)
            self.assertEqual(updated["state"], "final")
            self.assertEqual(updated["recipient"], original["recipient"])
            self.assertEqual(updated["reports"][0], original["reports"][0])
            self.assertEqual(updated["reports"][1]["revision"], 1)
            self.assertEqual(updated["reports"][1]["reporter"]["harness"], B[0])
            self.assertEqual(peer_message._read_pending(received["ref"]), received)

    def test_pending_revision_is_received_once_by_the_cross_harness_successor(self):
        rc, out = self.request(A, "cee", title="revision in transit")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        rev_one = pr.current_revision(pr.load(request_id))["transfer_ref"]
        self.receive_revision(rev_one, C)
        rc, out = self.request(A, request_id, text="updated assignment", rev="advance")
        self.assertEqual(rc, 0, out)
        revision = pr.current_revision(pr.load(request_id))
        self.assertEqual(revision["n"], 2)
        ref = revision["transfer_ref"]
        self.handover_to_codex()
        receiver = {"harness": B[0], "session_id": B[1]}
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(receiver)], [ref])
        self.assertIsNotNone(peer_message.reserve_pending_herdr(ref, receiver))
        self.assertIsNone(peer_message.reserve_pending_herdr(ref, receiver))
        delivered = self.receive_revision(ref, B)
        self.assertEqual(peer_message.pending_messages(receiver), [])
        self.assertEqual(peer_message._read_pending(ref), delivered)
        rc, out = self.report(B, received=False, result="answer to delivered revision")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pr.load(request_id)["reports"][0]["revision"], 2)

    def test_ambiguous_legacy_source_does_not_move_an_open_request(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy

        rc, out = self.request(A, "cee", title="ambiguous predecessor")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        for harness in (C[0], D[0]):
            self.write_succession(harness, f"prior-{harness}", C[1])
        handover._append_transition_row(tidy.Seat("pane", "legacy-handoff"), {
            "event": "handover", "source": "retire", "ts": 2, "bindings": [],
            "from": C[1], "harness": B[0], "sid": B[1],
        })
        self.assertEqual(pr.session_requests(*B)["in"], [])
        self.assertEqual([entry["id"] for entry in pr.session_requests(*C)["in"]], [request_id])
        rc, out = self.report(B, request_id, rev=1, result="unproven successor")
        self.assertEqual(rc, 1)
        self.assertIn("reporter-not-recipient", out)


class MovedSessionBoundaryTest(RealLineage):
    """A window that moves (/clear, hand-over, twice) or comes back from the background takes what
    was still waiting for it at its first boundary (review of #2816).

    The moves are recorded by the writers Hearting uses, and every question goes to a real
    boundary: the hook's ``emit_peer_context``, OpenCode's ``pending`` command, Codex's queue
    callback. A window's index is all a boundary reads, so the move has to reach it."""

    BOUNDARIES = {"claude": ("prompt", "tool"), "opencode": ("idle", "tool"), "codex": ("prompt", "tool")}

    # --- the moves, as their writers record them
    def clear(self, harness, old, new):
        """A /clear or /new that the session hook confirms against the seat's open tidy booking."""
        import session_tidy as tidy
        import session_tidy_clear

        seat = tidy.Seat("pane", "window-" + old)
        booking = {"harness": harness, "sid": old, "new_session": new}
        event, source = ("prompt", "") if harness == "opencode" else ("start", "clear")
        with mock.patch.object(tidy, "resolve_seat", lambda *a, **k: seat), \
                mock.patch.object(session_tidy_clear, "read_reservation", lambda key: booking):
            tidy.run_hook(harness, event, new, source=source, cwd=str(self.root))

    def hand_over(self, harness, old, new, to_harness=None):
        import dispatch_seat_handover as handover
        import session_tidy as tidy

        row = handover.record_retire_handover(
            old, harness, new, to_harness or harness, successor_seat=tidy.Seat("pane", "seat-" + new))
        self.assertIsNotNone(row)

    # --- what waits
    def pending_refs(self):
        return {path.stem for path in peer_message._pending_dir().glob("*.json")}

    def waiting_request(self, window):
        """A request another session asked of ``window``, not yet received."""
        self.patch(peer_address, "resolve",
                   lambda target, **kw: ({"harness": window[0], "session_id": window[1]}, None))
        asker = A if window[0] != "claude" else ("codex", "sid-asker")
        rc, out = self.request(asker, "window", "which option?")
        self.assertEqual(rc, 0, out)
        return pr.load(out.split()[0].split("=")[1])["revisions"][0]["transfer_ref"]

    def waiting_answer(self, window):
        """The answer to a request ``window`` asked, not yet received."""
        other = ("codex", "sid-answerer")
        self.patch(peer_address, "resolve",
                   lambda target, **kw: ({"harness": other[0], "session_id": other[1]}, None))
        rc, out = self.request(window, "other", "which option?")
        self.assertEqual(rc, 0, out)
        before = self.pending_refs()
        rc, out = self.report(other, out.split()[0].split("=")[1], result="the second one")
        self.assertEqual(rc, 0, out)
        (ref,) = self.pending_refs() - before
        return ref

    # --- the boundaries
    def boundary(self, me, kind):
        """The refs this real boundary of ``me`` takes or lists."""
        recipient = {"harness": me[0], "session_id": me[1]}
        if kind == "idle":
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                peer_message.cmd_pending(argparse.Namespace(to_harness=me[0], to_session_id=me[1]))
            return [row["ref"] for row in json.loads(out.getvalue())]
        before, self.hold = len(self.sent), False
        event = "UserPromptSubmit" if kind == "prompt" else "PostToolUse"
        if me[0] == "codex" and kind == "prompt":
            peer_message.retry_pending_codex(recipient)
            shown = []
        else:
            shown = peer_message.emit_peer_context(
                recipient, event, native_delivery=me[0] != "codex", stream=io.StringIO()) or []
        return [row["ref"] for row in shown] + self.sent[before:]

    def check_moves(self, moves):
        for harness, kinds in self.BOUNDARIES.items():
            for kind in kinds:
                for what in (self.waiting_request, self.waiting_answer):
                    with self.subTest(harness=harness, first_boundary=kind, waiting=what.__name__):
                        sids = ["sid-%s-%s-%s-%d" % (harness, kind, what.__name__[8:], n) for n in range(3)]
                        self.hold = True
                        ref = what((harness, sids[0]))
                        end = moves(harness, sids)
                        self.assertIn(ref, self.boundary(end, kind))

    def test_after_a_clear_the_first_boundary_takes_the_waiting_request_and_answer(self):
        def moves(harness, sids):
            self.clear(harness, sids[0], sids[1])
            return harness, sids[1]

        self.check_moves(moves)

    def test_after_a_hand_over_the_first_boundary_takes_them(self):
        def moves(harness, sids):
            self.hand_over(harness, sids[0], sids[1])
            return harness, sids[1]

        self.check_moves(moves)

    def test_after_two_moves_in_a_row_the_first_boundary_takes_them(self):
        def moves(harness, sids):
            self.clear(harness, sids[0], sids[1])
            self.hand_over(harness, sids[1], sids[2])
            return harness, sids[2]

        self.check_moves(moves)

    def test_a_hand_over_to_another_harness_takes_them_there(self):
        for harness, to_harness in (("claude", "codex"), ("codex", "opencode"), ("opencode", "claude")):
            for kind in self.BOUNDARIES[to_harness]:
                with self.subTest(harness=harness, to=to_harness, first_boundary=kind):
                    old, new = "sid-%s-%s-old" % (harness, kind), "sid-%s-%s-new" % (harness, kind)
                    self.hold = True
                    ref = self.waiting_request((harness, old))
                    self.hand_over(harness, old, new, to_harness)
                    self.assertIn(ref, self.boundary((to_harness, new), kind))

    def test_back_from_the_background_the_window_takes_what_arrived_meanwhile(self):
        for kind in self.BOUNDARIES["claude"]:
            with self.subTest(first_boundary=kind):
                window, held = ("claude", "sid-window-" + kind), "sid-background-" + kind
                links = {"successor": {window[1]: {"session_id": held, "started_at": 0}},
                         "origin": {held: {"viewer_sid": window[1]}}}
                with mock.patch.object(peer_message, "_parked_link",
                                       side_effect=lambda key, sid: links[key].get(sid)):
                    _text, ref = peer_message.prepare_peer_message(
                        "arrived while held " + kind, {"harness": "codex", "session_id": "someone"},
                        {"harness": "claude", "session_id": window[1]}, defer=True)
                self.assertIn(ref, self.boundary(window, kind))

    def test_a_watch_result_follows_the_stewards_seat_to_its_new_session(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy

        for harness, kinds in self.BOUNDARIES.items():
            for kind in kinds:
                with self.subTest(harness=harness, first_boundary=kind):
                    old, new = "sid-%s-%s-steward" % (harness, kind), "sid-%s-%s-next" % (harness, kind)
                    watch, seat = "watch-%s-%s" % (harness, kind), tidy.Seat("pane", "steward-" + new)
                    arm = {"watch_id": watch, "steward": {"harness": harness, "session_id": old},
                           "steward_seat": {"key": seat.key}, "server": "default", "target": "w1:p1",
                           "agent": {}, "until": ["idle"], "armed_ts": 1, "deadline": 2}
                    directory = peer_message.peer_state_root() / "peer-watches"
                    directory.mkdir(parents=True, exist_ok=True)
                    (directory / (watch + ".json")).write_text(json.dumps(arm))
                    self.hold = True
                    _text, ref = peer_message.prepare_peer_message(
                        "[watch] the target is idle " + watch, {"harness": "codex", "session_id": "watched"},
                        {"harness": harness, "session_id": old}, defer=True, refs=["peer-watch:" + watch])
                    relation = handover._watch_reference_from_arm(watch, peer_message.peer_state_root(), arm)
                    relation.update(holder={"harness": harness, "sid": new}, lineage=[{"from": old, "to": new}])
                    with tidy.seat_lock(seat.key):
                        handover._append_transition_row(seat, {
                            "ts": 3, "harness": harness, "sid": new, "event": "handover", "from": old,
                            "source": "reservation", "bindings": [],
                            "steward": {"schema": 1, "roles": [], "watches": [relation]}})
                    self.assertIn(ref, self.boundary((harness, new), kind))


class NoHerdrOnTheRequestPathTest(Fixture):
    """A request, a report or a redelivery that names an exact native session asks Herdr nothing.

    A fake ``herdr`` records every call; the caller has no TMUX and no Herdr variables."""

    def setUp(self):
        super().setUp()
        for key in tuple(os.environ):
            if key.startswith(("TMUX", "HERDR")):
                os.environ.pop(key, None)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "herdr-calls.log"
        fake = self.bin / "herdr"
        fake.write_text('#!/bin/sh\necho "$@" >> %s\nexit 1\n' % self.calls)
        fake.chmod(0o755)
        os.environ["PATH"] = str(self.bin) + os.pathsep + os.environ.get("PATH", "")

    def herdr_calls(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def test_request_and_report_by_native_identity_make_no_herdr_call(self):
        request_id, _ = self.new_request()
        rc, out = self.report(B, request_id, result="done")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.herdr_calls(), "")

    def test_a_tmux_socket_pane_is_resolved_by_that_socket_alone(self):
        import terminal_surface

        class Surface:
            def answers(self):
                return True

            def agents(self):
                return {"result": {"agents": []}}

        pane = "%0@/tmp/hbt-private/s"
        with mock.patch.object(terminal_surface, "pane_surface", return_value=Surface()), \
                mock.patch.object(peer_steward, "_tmux_inventory", return_value=None), \
                mock.patch.object(peer_steward, "_prompt_current_candidate",
                                  return_value=(None, "target-identity-unverified")):
            _candidate, error, _panes = peer_steward._resolve_prompt_target(pane)
        self.assertTrue(error)
        self.assertEqual(self.herdr_calls(), "")

    def test_the_shell_attachment_check_of_a_claude_native_makes_no_herdr_call(self):
        # The recipient's own process proof (`_current_shell_binding`) used to run
        # `herdr pane list` for every Claude, even one in a plain tmux or terminal.
        import session_shell
        link = self.bin / "claude"
        link.symlink_to(sys.executable)
        proc = subprocess.Popen([str(link), "-c", "import time; time.sleep(60)"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={k: v for k, v in os.environ.items()})
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.3)
        binding = {"harness": "claude", "sid": B[1], "native_pid": proc.pid}
        with mock.patch.object(peer_steward, "_current_shell_binding", self._orig_binding), \
                mock.patch.object(session_shell, "exact_binding", return_value=(binding, "")):
            found, reason = peer_steward._current_shell_binding("claude", B[1])
        self.assertEqual(self.herdr_calls(), "")


def peer_request_kind(row):
    transfer = peer_message._read_transfer_record(row["ref"])
    return pr.message_kind(row.get("text") or "", transfer)


if __name__ == "__main__":
    unittest.main()
