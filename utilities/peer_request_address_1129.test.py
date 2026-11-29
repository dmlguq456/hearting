#!/usr/bin/env python3
"""11-29: a request keeps the address it was written to; who answers for it is read once per pass.

A request record, a row's ``to`` and an index key hold only the written address (rule 1). The
session that answers for it now is ``peer_address.holder`` — confirmed lineage, then a live
background split (both Claude facts agree), then lineage again — read once per pass and never
kept (rule 2). Once a session claimed a row, writing, output, its receipt and settling match that
claim only (rule 3). With no handover and no split at all nothing changes: those flows are byte
for byte what ``origin/main`` printed and wrote (``GOLDEN``, recorded from main ``050e393a1``).
That claim stops there: a confirmed handover already changes what a request to the old address
prints and where a new revision is written (see ``peer_request_address_fix1_1129.test.py``).

Real request records, pending rows, transfer records and indexes under a private root; only the
carrier's far end is replaced (``peer_request.test.Fixture``). Real child processes carry the
argv a background split leaves, and their Claude records are files under the private home.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import io
import json
import re
import select
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent / "tools")]
_SPEC = importlib.util.spec_from_file_location("peer_request_fixture_1129", str(_HERE / "peer_request.test.py"))
fixture = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fixture
_SPEC.loader.exec_module(fixture)
pr, pm, steward = fixture.pr, fixture.peer_message, fixture.peer_steward
A = fixture.A                                          # the requester (claude)
import peer_address  # noqa: E402

# Invented ids only. W is a window, BG the background session its conversation went to.
W = ("claude", "5c1e7a9b-2d3f-4b6a-8e1c-3f5a7b9d1e2f")
BG = ("claude", "8d2f4b6a-1c3e-4d5f-9a7b-2c4e6a8b0d1f")
BG2 = ("claude", "a3b5c7d9-4e6f-4a8b-9c1d-5e7f9a1b3c5d")
P = ("claude", "e6f8a0b2-7c9d-4e1f-8a3b-6c8e0a2b4d6f")    # W's predecessor (a confirmed clear)
CX = ("codex", "sid-cx-0001")
OC = ("opencode", "sid-oc-0001")
NAMES = {"win": W, "bg": BG, "pre": P, "cx": CX, "oc": OC, "ay": A}
HOLD = "import os; os.write(1, b'R'); os.read(0, 1)"
JOB, JOB2 = "4c6e8a0b", "7d9f1b3c"


def _resolve(target, **_kw):
    for name, (harness, sid) in NAMES.items():
        if target in (name, sid):
            return {"harness": harness, "session_id": sid}, None
    return None, "target-not-found"


class Base(fixture.Fixture):
    def setUp(self):
        super().setUp()
        self.patch(peer_address, "resolve", _resolve)
        self.children = []
        self.addCleanup(self._reap)
        (self.root / "home" / ".claude" / "sessions").mkdir(parents=True, exist_ok=True)

    # --- processes and their Claude records ------------------------------------------------
    def _reap(self):
        for child in self.children:
            if child.poll() is None:
                child.stdin.close()
                child.kill()
            child.wait(timeout=10)
        self.children.clear()

    def spawn(self, *argv):
        child = subprocess.Popen([sys.executable, "-c", HOLD, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.children.append(child)
        with child.stdout:
            self.assertTrue(select.select([child.stdout], [], [], 10)[0], "fixture child did not start")
            self.assertEqual(child.stdout.read(1), b"R", "fixture child exited before it was ready")
        return child

    def record(self, child, **fields):
        from fleet import session_registry as sr
        fields.setdefault("procStart", sr._proc_start(child.pid))
        path = self.root / "home" / ".claude" / "sessions" / ("%d.json" % child.pid)
        path.write_text(json.dumps({"pid": child.pid, **fields}))

    def window(self, job=JOB, sid=W[1]):
        child = self.spawn("--resume", sid)
        self.record(child, sessionId=sid, kind="interactive", startedAt=1, **({"parkedJobId": job} if job else {}))
        return child

    def background(self, sid=BG[1], job=JOB, resumes=W[1]):
        child = self.spawn("--session-id", sid, "--fork-session", "--resume", "/p/%s.jsonl" % resumes)
        self.record(child, sessionId=sid, kind="bg", jobId=job, startedAt=int((time.time() - 600) * 1000))
        return child

    def split(self):
        """W's conversation goes to BG: both Claude facts agree."""
        self.win, self.bg = self.window(), self.background()

    def take_back(self):
        self.record(self.win, sessionId=W[1], kind="interactive", startedAt=1)

    def end_background(self, child=None):
        child = child or self.bg
        child.stdin.close()
        child.kill()
        child.wait(timeout=10)

    # --- the request paths -------------------------------------------------------------------
    def holder(self, who):
        return pr.follow({"harness": who[0], "session_id": who[1]})["session_id"]

    def listed(self, who, side="in"):
        return [r["id"] for r in pr.session_requests(*who)[side]]

    def row(self, request_id, n=1):
        return pm._read_pending(pr.load(request_id)["revisions"][n - 1]["transfer_ref"])

    def bound(self, row):
        return pm.pending_delivery_recipient(row)["session_id"]

    def hook(self, who):
        """One native hook boundary of a Claude session; what it put in front of the model."""
        stream = io.StringIO()
        pm.emit_peer_context({"harness": who[0], "session_id": who[1]}, "UserPromptSubmit",
                             stream=stream, native_delivery=True)
        return (json.loads(stream.getvalue())["hookSpecificOutput"]["additionalContext"]
                if stream.getvalue() else "")

    def ask(self, target="win", text="please review", **kw):
        rc, out = self.request(A, target, text, **kw)
        self.assertEqual(rc, 0, out)
        return out.split()[0].split("=")[1], out


def _normal(value):
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    text = re.sub(r"rq-[0-9a-f]{6}", "rq-ID", text)
    text = re.sub(r"\b[0-9a-f]{32}\b", "REF", text)
    return re.sub(r'"(created|updated|at|received_at|generated_at)": [0-9.e+]+', r'"\1": 0', text)


class NoSplitIsMainByteForByte(Base):
    """Without a split the request flow prints and writes what main did, for each harness."""

    def observe(self, target, receiver):
        out = {}
        request_id, printed = self.ask(target, "body line one\nline two", title="t", rev="판1")
        record = pr.load(request_id)
        row = self.row(request_id)
        out["request"] = printed
        out["row"] = {k: row.get(k) for k in ("to", "from", "refs", "state", "receipt")}
        out["binding"] = pm.pending_delivery_binding(row)
        out["lists"] = [self.listed(A, "out"), self.listed(receiver, "in"), self.listed(A, "in")]
        out["record"] = {k: record.get(k) for k in ("requester", "recipient", "state", "address", "title")}
        self.assertTrue(self.ack(row["ref"], receiver))
        out["received_binding"] = pm.pending_delivery_binding(pm._read_pending(row["ref"]), include_acked=True)
        rc, printed = self.report(receiver, request_id, partial=True, result="half", received=False)
        out["partial"] = [rc, printed]
        rc, printed = self.request(A, request_id, "second", rev="판2")
        out["revise"] = [rc, printed]
        rc, printed = self.report(receiver, request_id, result="all", rev=2, received=False)
        out["final"] = [rc, printed]
        record = pr.load(request_id)
        out["reports"] = []
        for report in record["reports"]:
            reply = pm._read_pending(report["transfer_ref"])
            out["reports"].append({"to": reply["to"], "binding": pm.pending_delivery_binding(reply),
                                   "text": reply["text"], "kind": report["kind"], "late": report["late"]})
        rc, printed = self.show(receiver, all=True)
        out["show_receiver"] = [rc, printed]
        rc, printed = self.show(A, request_id)
        out["show_requester"] = [rc, printed.split("--- revision")[0]]
        other, _ = self.ask(target, "to cancel", title="c")
        rc, printed = self.request(A, other, cancel=True, reason="not needed")
        out["cancel"] = [rc, printed]
        rc, printed = self.report(("codex", "sid-stranger-9"), request_id, result="x")
        out["stranger"] = [rc, printed]
        return json.loads(_normal(out))

    def test_each_harness_matches_main(self):
        for name, receiver in (("claude", W), ("codex", CX), ("opencode", OC)):
            with self.subTest(harness=name):
                target = {"claude": "win", "codex": "cx", "opencode": "oc"}[name]
                self.assertEqual(_normal(self.observe(target, receiver)), GOLDEN[name])

    def test_a_claude_hook_delivers_once_and_its_receipt_names_the_receiver(self):
        request_id, _ = self.ask()
        text = self.hook(W)
        self.assertIn("[요청 %s]" % request_id, text)
        row = self.row(request_id)
        self.assertEqual(row["state"], "received")
        self.assertEqual(row["exact_receiver_receipt"]["effective_recipient"]["session_id"], W[1])
        self.assertEqual(self.hook(W), "")
        self.assertEqual(peer_address.answered_by({"harness": W[0], "session_id": W[1]},
                                                  peer_address.View()), [{"harness": W[0], "session_id": W[1]}])


class LineageWithoutSplit(Base):
    """A confirmed clear moves who answers; the written address stays (rule 1)."""

    def test_a_request_to_the_predecessor_reaches_the_successor_and_keeps_its_address(self):
        request_id, _ = self.ask("pre")
        self.successors[P] = (W[1], W[0])
        row = self.row(request_id)
        self.assertEqual(row["to"]["session_id"], P[1])
        self.assertEqual(self.bound(row), W[1])
        self.assertEqual(self.listed(W), [request_id])
        self.assertIn("[요청 %s]" % request_id, self.hook(W))
        self.assertEqual(self.row(request_id)["state"], "received")

    def test_a_reply_and_a_new_revision_keep_the_written_address(self):
        request_id, _ = self.ask("win")
        self.ack(self.row(request_id)["ref"], W)
        self.successors[A] = (fixture.C[1], fixture.C[0])          # the requester was cleared
        self.report(W, request_id, partial=True, result="half", received=False)
        reply = pm._read_pending(pr.load(request_id)["reports"][0]["transfer_ref"])
        self.assertEqual((reply["to"]["harness"], reply["to"]["session_id"]), A)
        self.assertEqual(self.bound(reply), fixture.C[1])
        self.successors[W] = (P[1], P[0])                          # and the receiver too
        rc, out = self.run_cmd(fixture.C, steward.cmd_request, target=request_id, text="again", rev="판2")
        self.assertEqual(rc, 0, out)
        row = self.row(request_id, 2)
        self.assertEqual(row["to"]["session_id"], W[1])
        self.assertEqual(self.bound(row), P[1])

    def test_an_address_sent_to_a_cleared_session_is_accepted_as_queued(self):
        self.successors[P] = (W[1], W[0])
        rc, out = self.request(A, "pre", "to the old id")
        self.assertEqual(rc, 0, out)
        self.assertIn("delivery=queued-not-delivered", out)
        request_id = out.split()[0].split("=")[1]
        self.assertIn("[요청 %s]" % request_id, self.hook(W))

    def test_the_index_lists_a_request_under_its_written_address_and_both_index_forms_are_read(self):
        root = pm._recipient_index_write_root()
        request_id, _ = self.ask("pre")
        self.successors[P] = (W[1], W[0])
        ref = self.row(request_id)["ref"]
        pm.rebuild_recipient_index(root, time_budget_s=5.0)
        self.assertEqual([e["ref"] for e in pm.read_recipient_index(root, *P)], [ref])
        self.assertEqual([e["ref"] for e in pm.read_recipient_index(root, *W)], [ref])   # and under its holder (older readers)
        self.assertEqual([r["ref"] for r in pm.pending_messages({"harness": W[0], "session_id": W[1]})], [ref])
        # An older release listed it under the session it resolved to then: still found from there.
        pending, names = pm._pending_dir(), pm._pending_names(pm._pending_dir())
        entry = {"ref": ref, "state": "pending", "mtime_ns": pm._pending_path(ref).lstat().st_mtime_ns}
        pm._publish_recipient_index(pending, {"harness": W[0], "session_id": W[1]}, [entry], names)
        pm._publish_recipient_index(pending, {"harness": P[0], "session_id": P[1]}, [], names)
        with mock.patch.object(pm, "_raw_pending_row", side_effect=AssertionError("full scan")):
            self.assertEqual([r["ref"] for r in pm.pending_messages({"harness": W[0], "session_id": W[1]})], [ref])

    def test_a_full_scan_reads_the_predecessor_rows_and_publishes_both_indexes(self):
        root = pm._recipient_index_write_root()
        request_id, _ = self.ask("pre")
        self.successors[P] = (W[1], W[0])
        ref = self.row(request_id)["ref"]
        self.assertEqual([r["ref"] for r in pm.pending_messages({"harness": W[0], "session_id": W[1]})], [ref])
        self.assertTrue(pm.read_recipient_index(root, *P).complete)
        self.assertTrue(pm.read_recipient_index(root, *W).complete)
        with mock.patch.object(pm, "_raw_pending_row", side_effect=AssertionError("full scan")):
            self.assertEqual([r["ref"] for r in pm.pending_messages({"harness": W[0], "session_id": W[1]})], [ref])

    def test_a_session_with_predecessors_but_no_request_naming_them_reads_only_its_own_index(self):
        root = pm._recipient_index_write_root()
        self.successors[P] = (W[1], W[0])
        self.ask("cx")
        pm.rebuild_recipient_index(root, time_budget_s=5.0)
        pm.pending_messages({"harness": W[0], "session_id": W[1]})       # publishes W's own
        with mock.patch.object(pm, "read_recipient_index", wraps=pm.read_recipient_index) as read:
            pm.pending_messages({"harness": W[0], "session_id": W[1]})
        self.assertEqual([c.args[1:3] for c in read.call_args_list], [W])


class SplitFollows(Base):
    """A request written to the window follows its conversation to the background session while
    both Claude facts agree, and returns when they stop (design 5.1)."""

    def reset(self):
        self._reap()
        for path in (self.root / "home" / ".claude" / "sessions").iterdir():
            path.unlink()

    def short_lived(self):
        child = self.spawn()
        from fleet import session_registry as sr
        start = sr._proc_start(child.pid)
        self.end_background(child)
        return {"pid": child.pid, "start": start}

    # --- the third review's eight scenes, and each fact alone ---------------------------------
    def test_the_eight_scenes_and_each_fact_alone(self):
        request_id, _ = self.ask()
        other = "f1a3c5e7-9b2d-4f6a-8c0e-2d4f6a8c0e1a"

        def normal():
            self.split()

        def fork_session():          # a deliberate --fork-session: the window holds no job
            self.window(job=None), self.background()

        def other_conversation():    # the job agrees, the background resumed another id
            self.window(), self.background(resumes=other)

        def resume_only():           # the background resumed the window, the job is another
            self.window(), self.background(job=JOB2)

        def reused_pid():            # same pid, another process start
            win = self.window()
            self.record(win, sessionId=W[1], kind="interactive", parkedJobId=JOB, procStart="1")
            self.background()

        def broken():
            win = self.window()
            (self.root / "home" / ".claude" / "sessions" / ("%d.json" % win.pid)).write_text("{broken")
            self.background()

        def taken_back():
            self.split()
            self.take_back()

        def ended():
            self.split()
            self.end_background()

        def second():                # a second background resumes the window directly
            self.window(job=JOB2)
            self.background()
            self.background(sid=BG2[1], job=JOB2)

        def same_id_twice():         # two live backgrounds answer to one id: no link at all
            self.split()
            self.background(job=JOB2, resumes=other)

        for scene, expected in ((normal, BG), (fork_session, W), (other_conversation, W),
                                (resume_only, W), (reused_pid, W), (broken, W), (taken_back, W),
                                (ended, W), (second, BG2), (same_id_twice, W)):
            with self.subTest(scene=scene.__name__):
                self.reset()
                scene()
                self.assertEqual(self.holder(W), expected[1])
                self.assertEqual(self.bound(self.row(request_id)), expected[1])
                self.assertEqual(self.listed(expected), [request_id])          # list = delivery = panel
                for elsewhere in {W, BG, BG2} - {expected}:
                    self.assertEqual(self.listed(elsewhere), [])

    # --- 1: no index (read before, published during, or after) loses the request -----------
    def test_an_index_read_before_the_split_does_not_hide_the_request(self):
        root = pm._recipient_index_write_root()
        request_id, _ = self.ask()
        pm.rebuild_recipient_index(root, time_budget_s=5.0)
        self.assertEqual(pm.pending_messages({"harness": BG[0], "session_id": BG[1]}), [])
        self.split()
        self.assertIn("[요청 %s]" % request_id, self.hook(BG))
        self.assertEqual(self.row(request_id)["exact_receiver_receipt"]["effective_recipient"]["session_id"], BG[1])
        self.take_back()
        self.assertEqual(self.hook(W), "")                                   # once

    def test_an_index_published_during_the_split_does_not_hide_it_after(self):
        root = pm._recipient_index_write_root()
        self.split()
        request_id, _ = self.ask()
        pm.rebuild_recipient_index(root, time_budget_s=5.0)
        pm.pending_messages({"harness": BG[0], "session_id": BG[1]})         # BG's scan publishes too
        self.take_back()
        self.assertIn("[요청 %s]" % request_id, self.hook(W))
        self.assertEqual(self.hook(W), "")
        self.assertEqual(self.hook(BG), "")

    # --- 2: claim once; write, output, receipt and settling follow the claim ----------------
    def test_a_claim_made_while_split_is_finished_by_its_taker(self):
        self.split()
        request_id, _ = self.ask()
        row = self.row(request_id)
        me = {"harness": BG[0], "session_id": BG[1]}
        claimed = pm.reserve_pending_herdr(row["ref"], me, receipt="hook-context-inflight")
        self.assertTrue(claimed)
        self.take_back()                                                     # just before the write
        writing = pm.begin_pending_write(claimed, recipient=me, receipt="hook-context-inflight")
        self.assertIsNotNone(writing)
        self.end_background()                                                # just before the receipt
        self.assertEqual(pm.receive_peer_message(writing["text"], me), 0)
        row = pm._read_pending(row["ref"])
        self.assertEqual(row["state"], "received")
        self.assertEqual(row["exact_receiver_receipt"]["effective_recipient"]["session_id"], BG[1])
        self.assertIsNotNone(pm._validated_pending_receiver_proof(row))      # just after the receipt
        self.assertEqual(self.hook(W), "")

    def test_a_claim_whose_process_died_before_writing_goes_to_whoever_holds_it(self):
        self.split()
        request_id, _ = self.ask()
        dead = self.short_lived()
        self.assertTrue(pm.reserve_pending_herdr(self.row(request_id)["ref"], {"harness": BG[0], "session_id": BG[1]},
                                                 receipt="hook-context-inflight", claimant=dead))
        self.take_back()
        self.assertIn("[요청 %s]" % request_id, self.hook(W))
        self.assertEqual(self.row(request_id)["exact_receiver_receipt"]["effective_recipient"]["session_id"], W[1])
        self.assertEqual(self.hook(W), "")

    def test_a_receipt_saved_by_the_background_stays_valid_after_the_split_ends(self):
        self.split()
        request_id, _ = self.ask()
        self.hook(BG)
        for change in (self.take_back, self.end_background):
            change()
            row = self.row(request_id)
            self.assertEqual(row["state"], "received")
            self.assertIsNotNone(pm._validated_pending_receiver_proof(row))
            self.assertEqual(self.bound(row), BG[1])
            self.assertEqual(self.hook(W), "")

    # --- 3: who may answer ---------------------------------------------------------------------
    def test_the_background_answers_what_it_received_during_and_after_the_split(self):
        self.split()
        request_id, _ = self.ask()
        self.hook(BG)
        rc, out = self.report(BG, request_id, partial=True, result="during", rev=1, received=False)
        self.assertEqual(rc, 0, out)
        self.take_back()
        rc, out = self.report(BG, request_id, partial=True, result="after, by its receipt", received=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("revision=1", out)
        rc, out = self.report(W, request_id, partial=True, result="the window holds it again", received=False)
        self.assertEqual(rc, 0, out)
        self.end_background()                                                # BG reopened later: same id
        rc, out = self.report(BG, request_id, result="final", rev=1, received=False)
        self.assertEqual(rc, 0, out)
        rc, out = self.report(("claude", "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"), request_id, result="x")
        self.assertIn("reporter-not-recipient", out)

    # --- 4: answers, new revisions and cancels are sealed to the written address -------------
    def test_an_answer_to_the_window_follows_the_split_and_comes_back(self):
        rc, out = self.request(W, "cx", "from the window")
        self.assertEqual(rc, 0, out)
        request_id = out.split()[0].split("=")[1]
        self.ack(self.row(request_id)["ref"], CX)
        self.split()
        self.assertEqual(self.listed(BG, "out"), [request_id])
        self.report(CX, request_id, result="done", received=False)
        reply = pm._read_pending(pr.load(request_id)["reports"][0]["transfer_ref"])
        self.assertEqual(reply["to"]["session_id"], W[1])
        self.assertEqual(self.bound(reply), BG[1])
        self.take_back()
        self.assertEqual(self.listed(W, "out"), [request_id])
        self.assertEqual(self.listed(BG, "out"), [])
        self.assertIn("[요청 답 %s]" % request_id, self.hook(W))
        self.assertEqual(self.hook(W), "")
        self.assertEqual(self.hook(BG), "")

    def test_a_new_revision_and_a_cancel_reach_whoever_holds_the_window_then(self):
        request_id, _ = self.ask()
        self.split()
        self.hook(BG)
        rc, out = self.request(A, request_id, "new head", rev="판2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.row(request_id, 2)["to"]["session_id"], W[1])
        self.take_back()
        self.assertIn("[요청 %s]" % request_id, self.hook(W))
        self.assertEqual(self.row(request_id, 2)["state"], "received")
        other, _ = self.ask(text="to be cancelled")
        self.record(self.win, sessionId=W[1], kind="interactive", startedAt=1, parkedJobId=JOB)   # split again
        self.hook(BG)
        rc, out = self.request(A, other, cancel=True, reason="no longer needed")
        self.assertIn("state=cancelled notice=", out)
        self.end_background()
        self.assertIn("[요청 취소 %s]" % other, self.hook(W))

    # --- 5: a request to the window while it is split is accepted as queued, once -----------
    def test_a_request_to_the_window_while_split_exits_zero_and_reaches_the_background_once(self):
        self.split()
        rc, out = self.request(A, "win", "while split")
        self.assertEqual(rc, 0, out)
        self.assertIn("delivery=queued-not-delivered", out)
        request_id = out.split()[0].split("=")[1]
        self.assertIn("[요청 %s]" % request_id, self.hook(BG))
        self.assertEqual(self.hook(BG), "")
        self.assertEqual(len(pr._record_ids()), 1)

    # --- 6: a clear, then a split: lineage, the link, then lineage again --------------------
    def test_a_request_to_the_window_before_its_clear_follows_the_next_split(self):
        first, _ = self.ask("pre")
        second, _ = self.ask("pre", "second")
        self.successors[P] = (W[1], W[0])
        self.split()
        self.assertEqual(self.holder(P), BG[1])
        self.assertEqual(set(self.listed(BG)), {first, second})
        self.assertEqual(self.listed(W), [])
        self.assertEqual(self.bound(self.row(first)), BG[1])
        self.take_back()
        self.assertEqual(set(self.listed(W)), {first, second})
        text = self.hook(W)
        self.assertIn("[요청 %s]" % first, text)
        self.assertIn("[요청 %s]" % second, text)
        self.successors[BG] = (BG2[1], BG2[0])                              # a clear inside the background
        self.record(self.win, sessionId=W[1], kind="interactive", startedAt=1, parkedJobId=JOB)
        self.assertEqual(self.holder(P), BG2[1])


# What main 050e393a1 printed and wrote for `NoSplitIsMainByteForByte.observe` (three harnesses in
# this order, one private root), normalized by `_normal`. Recorded by running the same method on main.
GOLDEN = {
    'claude': (
        '{"binding": {"recipient": {"harness": "claude", "name": "[35]", "session_id": "5c1e7a9b-2d3f-4b6'
        'a-8e1c-3f5a7b9d1e2f"}, "watches": []}, "cancel": [0, "request=rq-ID state=cancelled notice=not-n'
        'eeded\\n"], "final": [0, "report=rq-ID kind=final revision=2 late=false state=final delivery=queu'
        'ed-not-delivered via=claude-native reason=awaiting-native-callback next=claude-native number=2\\n'
        'report-again: running this command again sends report 3 (a new report, not a retry)\\n"], "lists"'
        ': [["rq-ID"], ["rq-ID"], []], "partial": [0, "report=rq-ID kind=partial revision=1 late=false st'
        'ate=partial delivery=queued-not-delivered via=claude-native reason=awaiting-native-callback next'
        '=claude-native number=1\\nreport-again: running this command again sends report 2 (a new report, '
        'not a retry)\\n"], "received_binding": {"recipient": {"harness": "claude", "name": "[35]", "sessi'
        'on_id": "5c1e7a9b-2d3f-4b6a-8e1c-3f5a7b9d1e2f"}, "watches": []}, "record": {"address": "win", "r'
        'ecipient": {"harness": "claude", "name": "35", "session_id": "5c1e7a9b-2d3f-4b6a-8e1c-3f5a7b9d1e'
        '2f"}, "requester": {"harness": "claude", "name": "e2", "session_id": "sid-aaaa-1111"}, "state": '
        '"open", "title": "t"}, "reports": [{"binding": {"recipient": {"harness": "claude", "name": "[e2]'
        '", "session_id": "sid-aaaa-1111"}, "watches": []}, "kind": "partial", "late": false, "text": "[요'
        '청 답 rq-ID] [35] │ t │ 일부 │ half │ 0s │ 본문: python3 \\"$AGENT_HOME/utilities/peer-steward.py\\" sho'
        'w rq-ID --report 1\\n\\n(peer-from: claude [35] ; ref=REF)", "to": {"harness": "claude", "name": "'
        '[e2]", "session_id": "sid-aaaa-1111"}}, {"binding": {"recipient": {"harness": "claude", "name": '
        '"[e2]", "session_id": "sid-aaaa-1111"}, "watches": []}, "kind": "final", "late": false, "text": '
        '"[요청 답 rq-ID] [35] │ t │ 최종 │ all │ 0s │ 본문: python3 \\"$AGENT_HOME/utilities/peer-steward.py\\" s'
        'how rq-ID --report 2\\n\\n(peer-from: claude [35] ; ref=REF)", "to": {"harness": "claude", "name":'
        ' "[e2]", "session_id": "sid-aaaa-1111"}}], "request": "request=rq-ID delivery=queued-not-deliver'
        'ed to=[35] harness=claude via=claude-native reason=awaiting-native-callback next=claude-native\\n'
        '", "revise": [0, "request=rq-ID delivery=queued-not-delivered revision=2 supersedes=1 to=[35] ha'
        'rness=claude via=claude-native reason=awaiting-native-callback next=claude-native\\n"], "row": {"'
        'from": {"harness": "claude", "name": null, "session_id": "sid-aaaa-1111"}, "receipt": "native-pe'
        'nding", "refs": ["peer-request:rq-ID:1:request"], "state": "pending", "to": {"harness": "claude"'
        ', "name": "[35]", "session_id": "5c1e7a9b-2d3f-4b6a-8e1c-3f5a7b9d1e2f"}}, "show_receiver": [0, "'
        '← rq-ID final e2 │ t\\n"], "show_requester": [0, "request=rq-ID state=final title=t\\nfrom=e2 to=3'
        '5\\nrevision=1 state=superseded label=판1 delivery=seen\\nrevision=2 state=current label=판2 deliver'
        'y=awaiting delivery\\nreport=1 kind=partial revision=1 late=false elapsed=0s result=half remainin'
        'g=\\nreport=2 kind=final revision=2 late=false elapsed=0s result=all remaining=\\nupdated=0s ago\\n'
        '"], "stranger": [1, "report=rq-ID delivery=refused reason=reporter-not-recipient\\n"]}'
    ),
    'codex': (
        '{"binding": {"recipient": {"harness": "codex", "name": "[36]", "session_id": "sid-cx-0001"}, "wa'
        'tches": []}, "cancel": [0, "request=rq-ID state=cancelled notice=queued-not-delivered\\n"], "fina'
        'l": [0, "report=rq-ID kind=final revision=2 late=false state=final delivery=queued-not-delivered'
        ' via=claude-native reason=awaiting-native-callback next=claude-native number=2\\nreport-again: ru'
        'nning this command again sends report 3 (a new report, not a retry)\\n"], "lists": [["rq-ID", "rq'
        '-ID", "rq-ID"], ["rq-ID"], []], "partial": [0, "report=rq-ID kind=partial revision=1 late=false '
        'state=partial delivery=queued-not-delivered via=claude-native reason=awaiting-native-callback ne'
        'xt=claude-native number=1\\nreport-again: running this command again sends report 2 (a new report'
        ', not a retry)\\n"], "received_binding": {"recipient": {"harness": "codex", "name": "[36]", "sess'
        'ion_id": "sid-cx-0001"}, "watches": []}, "record": {"address": "cx", "recipient": {"harness": "c'
        'odex", "name": "36", "session_id": "sid-cx-0001"}, "requester": {"harness": "claude", "name": "e'
        '2", "session_id": "sid-aaaa-1111"}, "state": "open", "title": "t"}, "reports": [{"binding": {"re'
        'cipient": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-1111"}, "watches": []}, '
        '"kind": "partial", "late": false, "text": "[요청 답 rq-ID] [36] │ t │ 일부 │ half │ 0s │ 본문: python3 '
        '\\"$AGENT_HOME/utilities/peer-steward.py\\" show rq-ID --report 1\\n\\n(peer-from: codex [36] ; ref='
        'REF)", "to": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-1111"}}, {"binding": '
        '{"recipient": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-1111"}, "watches": ['
        ']}, "kind": "final", "late": false, "text": "[요청 답 rq-ID] [36] │ t │ 최종 │ all │ 0s │ 본문: python3'
        ' \\"$AGENT_HOME/utilities/peer-steward.py\\" show rq-ID --report 2\\n\\n(peer-from: codex [36] ; ref'
        '=REF)", "to": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-1111"}}], "request":'
        ' "request=rq-ID delivery=queued-not-delivered to=[36] harness=codex via=codex-queue reason=nativ'
        'e-queue-accepted next=codex-queue\\n", "revise": [0, "request=rq-ID delivery=queued-not-delivered'
        ' revision=2 supersedes=1 to=[36] harness=codex via=codex-queue reason=native-queue-accepted next'
        '=codex-queue\\n"], "row": {"from": {"harness": "claude", "name": null, "session_id": "sid-aaaa-11'
        '11"}, "receipt": "native-queue-accepted", "refs": ["peer-request:rq-ID:1:request"], "state": "qu'
        'eued", "to": {"harness": "codex", "name": "[36]", "session_id": "sid-cx-0001"}}, "show_receiver"'
        ': [0, "← rq-ID final e2 │ t\\n"], "show_requester": [0, "request=rq-ID state=final title=t\\nfrom='
        'e2 to=36\\nrevision=1 state=superseded label=판1 delivery=seen\\nrevision=2 state=current label=판2 '
        'delivery=delivered\\nreport=1 kind=partial revision=1 late=false elapsed=0s result=half remaining'
        '=\\nreport=2 kind=final revision=2 late=false elapsed=0s result=all remaining=\\nupdated=0s ago\\n"'
        '], "stranger": [1, "report=rq-ID delivery=refused reason=reporter-not-recipient\\n"]}'
    ),
    'opencode': (
        '{"binding": {"recipient": {"harness": "opencode", "name": "[2d]", "session_id": "sid-oc-0001"}, '
        '"watches": []}, "cancel": [0, "request=rq-ID state=cancelled notice=not-needed\\n"], "final": [0,'
        ' "report=rq-ID kind=final revision=2 late=false state=final delivery=queued-not-delivered via=cl'
        'aude-native reason=awaiting-native-callback next=claude-native number=2\\nreport-again: running t'
        'his command again sends report 3 (a new report, not a retry)\\n"], "lists": [["rq-ID", "rq-ID", "'
        'rq-ID", "rq-ID", "rq-ID"], ["rq-ID"], []], "partial": [0, "report=rq-ID kind=partial revision=1 '
        'late=false state=partial delivery=queued-not-delivered via=claude-native reason=awaiting-native-'
        'callback next=claude-native number=1\\nreport-again: running this command again sends report 2 (a'
        ' new report, not a retry)\\n"], "received_binding": {"recipient": {"harness": "opencode", "name":'
        ' "[2d]", "session_id": "sid-oc-0001"}, "watches": []}, "record": {"address": "oc", "recipient": '
        '{"harness": "opencode", "name": "2d", "session_id": "sid-oc-0001"}, "requester": {"harness": "cl'
        'aude", "name": "e2", "session_id": "sid-aaaa-1111"}, "state": "open", "title": "t"}, "reports": '
        '[{"binding": {"recipient": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-1111"},'
        ' "watches": []}, "kind": "partial", "late": false, "text": "[요청 답 rq-ID] [2d] │ t │ 일부 │ half │ '
        '0s │ 본문: python3 \\"$AGENT_HOME/utilities/peer-steward.py\\" show rq-ID --report 1\\n\\n(peer-from: '
        'opencode [2d] ; ref=REF)", "to": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-1'
        '111"}}, {"binding": {"recipient": {"harness": "claude", "name": "[e2]", "session_id": "sid-aaaa-'
        '1111"}, "watches": []}, "kind": "final", "late": false, "text": "[요청 답 rq-ID] [2d] │ t │ 최종 │ al'
        'l │ 0s │ 본문: python3 \\"$AGENT_HOME/utilities/peer-steward.py\\" show rq-ID --report 2\\n\\n(peer-fr'
        'om: opencode [2d] ; ref=REF)", "to": {"harness": "claude", "name": "[e2]", "session_id": "sid-aa'
        'aa-1111"}}], "request": "request=rq-ID delivery=queued-not-delivered to=[2d] harness=opencode vi'
        'a=opencode-native reason=awaiting-native-callback next=opencode-native\\n", "revise": [0, "reques'
        't=rq-ID delivery=queued-not-delivered revision=2 supersedes=1 to=[2d] harness=opencode via=openc'
        'ode-native reason=awaiting-native-callback next=opencode-native\\n"], "row": {"from": {"harness":'
        ' "claude", "name": null, "session_id": "sid-aaaa-1111"}, "receipt": "native-pending", "refs": ["'
        'peer-request:rq-ID:1:request"], "state": "pending", "to": {"harness": "opencode", "name": "[2d]"'
        ', "session_id": "sid-oc-0001"}}, "show_receiver": [0, "← rq-ID final e2 │ t\\n"], "show_requester'
        '": [0, "request=rq-ID state=final title=t\\nfrom=e2 to=2d\\nrevision=1 state=superseded label=판1 d'
        'elivery=seen\\nrevision=2 state=current label=판2 delivery=awaiting delivery\\nreport=1 kind=partia'
        'l revision=1 late=false elapsed=0s result=half remaining=\\nreport=2 kind=final revision=2 late=f'
        'alse elapsed=0s result=all remaining=\\nupdated=0s ago\\n"], "stranger": [1, "report=rq-ID deliver'
        'y=refused reason=reporter-not-recipient\\n"]}'
    ),
}


if __name__ == "__main__":
    unittest.main()
