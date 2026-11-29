#!/usr/bin/env python3
"""11-29 fix 1 of the address change: one case per finding of the first independent review.

Same rules as ``peer_request_address_1129.test.py`` (rule 1: the written address never moves; rule 2:
``peer_address.holder`` resolves, once per pass; rule 3: whoever claimed a row finishes it), applied
to the places that review found still deciding twice. Each case builds the review's scene with real
request records, pending rows and ledgers under a private root.

Scope of the "byte for byte" claim of that file: it holds for flows with no handover at all. A
confirmed handover already changes what a request to the old address prints (it is accepted as
queued, ``0``, where main printed ``5``): that is the address change itself, not a difference to hide.
A name or a number that resolves while a split is live reaches the background session, so the
request it opens is written to that address (``test_a_name_found_during_a_split_is_written_as_found``).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import io
import json
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent / "tools")]
_SPEC = importlib.util.spec_from_file_location("peer_request_address_base_1129", str(_HERE / "peer_request_address_1129.test.py"))
base = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = base
_SPEC.loader.exec_module(base)
pr, pm, steward, peer_address = base.pr, base.pm, base.steward, base.peer_address
W, BG, P, CX, OC, A = base.W, base.BG, base.P, base.CX, base.OC, base.A


def _ids(rows):
    return [row["ref"] for row in rows]


class Claimed(base.Base):
    """1: what a session claimed stays with it until the receipt (rule 3)."""

    def test_a_shell_input_then_a_split_is_received_by_the_window_that_took_it(self):
        request_id, _ = self.ask()
        row = self.row(request_id)
        me = {"harness": W[0], "session_id": W[1]}
        reserved = pm.reserve_pending_herdr(row["ref"], me, receipt="session-shell-inflight")
        self.assertIsNotNone(pm.begin_pending_write(reserved, recipient=me, receipt="session-shell-inflight"))
        self.assertTrue(pm.mark_pending_prompt_queued(row["ref"], reserved["rpc_claim"]))
        self.split()                                         # the window leaves right after the input
        self.assertEqual(pm.receive_peer_message(row["text"], me), 0)
        received = self.row(request_id)
        self.assertEqual(received["state"], "received")
        self.assertEqual(received["exact_receiver_receipt"]["effective_recipient"]["session_id"], W[1])
        self.assertEqual((self.hook(W), self.hook(BG)), ("", ""))

    def test_a_broken_pipe_on_a_small_output_gives_the_row_back_and_a_large_one_keeps_its_claim(self):
        for padding, state in ((0, "pending"), (6000, "unverified")):
            with self.subTest(padding=padding):
                self.reset_world()
                self.split()
                request_id, _ = self.ask()
                read_end, write_end = os.pipe()
                os.close(read_end)
                stream = os.fdopen(write_end, "w")
                try:
                    pm.emit_peer_context({"harness": BG[0], "session_id": BG[1]}, "UserPromptSubmit",
                                         stream=stream, native_delivery=True, extra_context="x" * padding)
                except BrokenPipeError:
                    pass                                     # the hook process still fails, as it did
                finally:
                    try:
                        stream.close()
                    except OSError:
                        pass
                row = self.row(request_id)
                self.assertEqual(row["state"], state)
                self.assertEqual(bool(row.get("rpc_claim")), bool(padding))
                if not padding:
                    self.take_back()                         # the window comes back and takes it once
                    self.assertIn("[요청 %s]" % request_id, self.hook(W))
                    self.assertEqual(self.hook(W), "")

    def reset_world(self):
        self._reap()
        for path in (self.root / "home" / ".claude" / "sessions").iterdir():
            path.unlink()
        for path in pm._pending_dir().glob("*.json"):
            path.unlink()


class OpenCodeClaim(base.Base):
    """1 (OpenCode): its reserve, begin-write, queued and received steps keep to the one claim, so a
    clear between two of them does not strand the request."""

    def pending(self, ref, **fields):
        import argparse
        import contextlib
        from dispatch_contract import process_start_ticks
        args = dict(to_harness=OC[0], to_session_id=OC[1], received=None, claim=None, queued=None,
                    resuming=None, reserve=None, begin_write=None, release_reservation=None,
                    claim_pid=os.getpid(), claim_start=process_start_ticks(os.getpid()),
                    claim_token=None, message_id=None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = pm.cmd_pending(argparse.Namespace(**{**args, **fields}))
        return rc, out.getvalue()

    def test_a_clear_between_reserve_and_begin_write_or_release_does_not_strand_the_request(self):
        for step in ("begin_write", "release_reservation"):
            with self.subTest(step=step):
                self.successors.clear()
                request_id, _ = self.ask("oc")
                ref = self.row(request_id)["ref"]
                rc, out = self.pending(ref, reserve=ref)
                self.assertEqual(rc, 0, out)
                token = json.loads(out)["rpc_claim"]["token"]
                self.successors[OC] = ("sid-oc-0009", "opencode")        # the session is cleared
                rc, out = self.pending(ref, claim_token=token, **{step: ref})
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.row(request_id)["state"], "unverified" if step == "begin_write" else "pending")

    def test_a_clear_between_queued_and_received_still_gives_the_receipt_to_the_taker(self):
        request_id, _ = self.ask("oc")
        ref = self.row(request_id)["ref"]
        rc, out = self.pending(ref, reserve=ref)
        token = json.loads(out)["rpc_claim"]["token"]
        self.assertEqual(self.pending(ref, claim_token=token, begin_write=ref)[0], 0)
        self.assertEqual(self.pending(ref, queued=ref, message_id="msg-1")[0], 0)
        self.successors[OC] = ("sid-oc-0009", "opencode")
        self.assertEqual(pm.pending_delivery_recipient(self.row(request_id))["session_id"], OC[1])
        self.assertEqual(self.bound(self.row(request_id)), OC[1])


class Receipts(base.Base):
    """2: a received row the retention pass removed is told by the ledger's receipt."""

    def received_then_pruned(self):
        self.split()
        request_id, _ = self.ask()
        row = self.row(request_id)
        self.hook(BG)
        self.take_back()
        text = row["text"]
        pm._pending_path(row["ref"]).unlink()
        return request_id, row, text

    def test_the_session_that_took_it_is_recovered_without_the_pending_row(self):
        request_id, row, text = self.received_then_pruned()
        transfer = pm._read_transfer_record(row["ref"])
        intent = {"ref": row["ref"], "body_digest": transfer["body_sha256"], "refs": transfer["refs"],
                  "producer_binding": transfer.get("producer_binding"), "to": transfer["to"], "from": transfer["from"]}
        recovered, effective = pm.recover_missing_pending_receipt(row["ref"], intent)
        self.assertEqual(effective["session_id"], BG[1])
        self.assertEqual(recovered["request"], transfer["request"])
        self.assertEqual(pm.parse_peer_trailer(text, {"harness": BG[0], "session_id": BG[1]})["session_id"], A[1])
        self.assertIsNone(pm.parse_peer_trailer(text, {"harness": W[0], "session_id": W[1]})["session_id"])
        self.assertFalse(pm._exact_alias_body_is_unreadable(text, {"harness": W[0], "session_id": W[1]}))

    def test_the_session_that_took_it_may_still_answer_and_the_window_may_not_double_receive_it(self):
        request_id, row, text = self.received_then_pruned()
        rc, out = self.report(BG, request_id, partial=True, result="half", rev=1, received=False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(pm.receive_peer_message(text, {"harness": W[0], "session_id": W[1]}), 0)
        notices = [r for r in pm._iter_records() if r.get("transfer_ref") == row["ref"] and r.get("kind") == "notice"]
        self.assertEqual([(r["to"]["session_id"]) for r in notices], [BG[1]])


class Revision(base.Base):
    """3: the revision a session answers is the one it received."""

    def test_the_window_answers_the_revision_it_received_not_the_one_the_background_took(self):
        request_id, _ = self.ask()
        self.hook(W)                                          # W receives revision 1
        self.split()
        rc, out = self.request(A, request_id, "second", rev="판2")
        self.assertEqual(rc, 0, out)
        self.assertIn("[요청 %s]" % request_id, self.hook(BG))   # BG receives revision 2
        self.take_back()
        rc, out = self.report(W, request_id, result="done", received=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=1 late=true", out)


class Show(base.Base):
    """4: whoever received a revision may open it, and the notice it gets names that request."""

    def test_the_taker_opens_the_request_after_the_window_took_the_address_back(self):
        self.split()
        request_id, _ = self.ask()
        row = self.row(request_id)
        self.hook(BG)
        self.take_back()
        rc, out = self.show(BG, request_id)
        self.assertEqual(rc, 0, out)
        self.assertIn("please review", out)
        self.assertIn("report-final:", out)
        rc, out = self.show(("claude", "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"), request_id)
        self.assertEqual((rc, out.strip()), (1, "request=%s reason=not-a-party" % request_id))
        # while a split is live, the notice of a request names the session that holds it
        self.record(self.win, sessionId=W[1], kind="interactive", startedAt=1, parkedJobId=base.JOB)
        other, _ = self.ask(text="second one")
        text = self.row(other)["text"]
        self.assertEqual(pm._request_receiver_guidance(text, {"harness": BG[0], "session_id": BG[1]}) != "", True)


class Retired(base.Base):
    """5: forward and backward read the same lineage; a request's answer is found by its row."""

    def test_a_retired_session_of_another_harness_is_answered_for(self):
        rc, out = self.request(CX, "oc", "from codex")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        self.ack(self.row(request_id)["ref"], OC)
        self.successors[CX] = (W[1], W[0])                     # codex retired into the claude window
        self.hold = True                                       # the codex queue has not taken the answer
        self.report(OC, request_id, result="done", received=False)
        reply = pm._read_pending(pr.load(request_id)["reports"][0]["transfer_ref"])
        self.assertEqual(reply["to"]["session_id"], CX[1])      # written address untouched
        self.assertEqual(_ids(pm.pending_messages({"harness": W[0], "session_id": W[1]})), [reply["ref"]])
        self.assertIn("[요청 답 %s]" % request_id, self.hook(W))
        self.assertEqual(self.hook(W), "")

    def test_a_closed_request_stays_while_a_message_of_it_is_still_undelivered(self):
        rc, out = self.request(P, "cx", "from the old window")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        self.ack(self.row(request_id)["ref"], CX)
        self.report(CX, request_id, result="done", received=False)
        self.successors[P] = (W[1], W[0])
        later = time.time() + pr.RETENTION_SECONDS + 86400
        self.assertEqual(pr.prune(later, live=steward._request_message_live), [])
        self.assertEqual(len(pm.pending_messages({"harness": W[0], "session_id": W[1]})), 1)
        self.assertEqual(pr.prune(later), [request_id])         # without the guard it is gone, as before


class MixedIndex(base.Base):
    """6: both forms of the index find the row: under the address it was written to and under
    the session that holds it, which is where a reader of the older form looks."""

    def test_a_request_is_listed_under_its_written_address_and_its_holder(self):
        root = pm._recipient_index_write_root()
        request_id, _ = self.ask("pre")
        self.successors[P] = (W[1], W[0])
        ref = self.row(request_id)["ref"]
        pm.rebuild_recipient_index(root, time_budget_s=5.0)
        for who in (P, W):
            self.assertEqual([e["ref"] for e in pm.read_recipient_index(root, *who)], [ref], who)
        # a full scan by the holder publishes the same two lists
        for who in (P, W):
            pm.recipient_index_path(root, *who).unlink()
        pm.pending_messages({"harness": W[0], "session_id": W[1]})
        for who in (P, W):
            self.assertEqual([e["ref"] for e in pm.read_recipient_index(root, *who)], [ref], who)
        # the older reader trusts W's list and re-verifies the row against W: it holds the row
        self.assertEqual(self.bound(self.row(request_id)), W[1])


class OneObservation(base.Base):
    """7: a pass reads the lineage once, for the way forward, the way back and the checks."""

    def test_forward_and_backward_reads_of_one_view_share_one_observation(self):
        seen = []
        import dispatch_seat_handover as handover
        forward = self._successor
        self.patch(handover, "session_successor", lambda sid, *, harness=None, read_context=None:
                   (seen.append(read_context), forward(sid, harness=harness))[1])
        graph = handover.lineage_graph
        self.patch(handover, "lineage_graph", lambda **k: (seen.append(k.get("read_context")), graph(**k))[1])
        self.successors[P] = (W[1], W[0])
        self.successors[W] = (BG[1], BG[0])
        view = peer_address.View()
        peer_address.holder({"harness": P[0], "session_id": P[1]}, view)
        peer_address.answered_by({"harness": BG[0], "session_id": BG[1]}, view)
        self.assertTrue(seen and None not in seen)
        self.assertEqual(len({id(context) for context in seen}), 1)


class Ended(base.Base):
    """8: a handover whose end is confirmed is refused as before; one that is live or not
    observable is accepted as queued."""

    def request_to_old(self, lifetime):
        self.successors[P] = (W[1], W[0])
        with mock.patch("peer_steward_native.native_lifetime", return_value=lifetime):
            return self.request(A, "pre", "to the old id")

    def test_a_confirmed_end_exits_five_and_otherwise_the_request_is_queued(self):
        rc, out = self.request_to_old("ended")
        self.assertEqual(rc, 5, out)
        self.assertIn("target-identity-changed", out)
        for lifetime in ("live", "unknown"):
            with self.subTest(lifetime=lifetime):
                rc, out = self.request_to_old(lifetime)
                self.assertEqual(rc, 0, out)
                self.assertIn("delivery=queued-not-delivered", out)

    def test_a_name_found_during_a_split_is_written_as_found(self):
        """A name or a number resolves (``_follow_parked``) to the background session while the split
        is live, so the request it opens is written to that address; an exact id stays the window's."""
        self.split()
        found = peer_address._follow_parked({"harness": W[0], "session_id": W[1]})
        self.assertEqual(found["session_id"], BG[1])
        self.patch(peer_address, "resolve", lambda target, **kw: (
            (found, None) if target == "the-window-name" else base._resolve(target)))
        by_name, _ = self.ask("the-window-name")
        by_id, _ = self.ask(W[1])
        self.assertEqual([pr.load(i)["recipient"]["session_id"] for i in (by_name, by_id)], [BG[1], W[1]])
        self.take_back()
        self.assertEqual((self.holder(BG), self.holder(W)), (BG[1], W[1]))   # nothing is moved back


if __name__ == "__main__":
    unittest.main()
