#!/usr/bin/env python3
"""Order shell deliveries across the immediate sender and the obligation runner."""
import contextlib
import importlib.util
import io
import json
import multiprocessing
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = Path(__file__).resolve().parents[1] / "tools/run-tests.py"
    os.execv(sys.executable, [sys.executable, str(runner), "--direct-run", sys.executable, *sys.orig_argv[1:]])

spec = importlib.util.spec_from_file_location(
    "peer_steward_test_fixture", Path(__file__).resolve().with_name("peer_steward.test.py"))
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
peer_steward = fixture.peer_steward


class ShellPeerOrderTest(fixture._TmpRootMixin, unittest.TestCase):
    """Exercise the real pending rows and claims from the sender and the runner."""

    def setUp(self):
        super().setUp()
        import session_shell

        self.shell = session_shell
        self.peer = peer_steward.peer_message
        self.store = peer_steward.peer_obligations.ObligationStore()
        self.sender = {"harness": "claude", "session_id": "ordering-sender"}
        self.recipient = {"harness": "claude", "session_id": "ordering-recipient"}
        self.binding = {"sid": self.recipient["session_id"]}
        self.busy = True
        self.wire = self.tmp_root / "injected-refs"
        self.wire.touch()
        self.before_inject = None
        self.transport_reply = {"ok": True}
        for module, name, replacement in (
            (peer_steward, "_current_shell_binding", {"return_value": (self.binding, "")}),
            (self.shell, "exact_binding", {"return_value": (self.binding, "")}),
            (self.shell, "control", {"side_effect": self.control}),
        ):
            patch = mock.patch.object(module, name, **replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def control(self, binding, operation, **args):
        self.assertEqual(binding, self.binding)
        if operation == "status":
            return {"ok": True, "state": "working" if self.busy else "idle",
                    "empty": not self.busy, "epoch": 1}
        self.assertEqual(operation, "inject")
        if self.before_inject:
            self.before_inject()
        ref = args["ref"]
        row = self.peer._read_pending(ref)
        self.assertEqual(row["rpc_claim"], args["claim"])
        self.assertIsNotNone(self.peer.begin_pending_write(row, recipient=self.recipient))
        with self.wire.open("a") as wire:
            wire.write(ref + "\n")
        return self.transport_reply

    def send(self, body, *, sender=None, request=None, refs=(), on_prepared=None):
        sender = sender or self.sender
        refs_sealed = []

        def prepared(ref):
            refs_sealed.append(ref)
            if on_prepared:
                on_prepared(ref)

        args = SimpleNamespace(target=self.recipient["session_id"], ref=list(refs), no_trailer=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = peer_steward._cmd_prompt_native(
                args, body, self.recipient["harness"], self.recipient["session_id"],
                from_identity=(sender["session_id"], sender["harness"], ""),
                from_name=None, binding=self.binding, on_prepared=prepared, request=request)
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(len(refs_sealed), 1)
        return refs_sealed[0]

    def row(self, ref):
        return self.peer._read_pending(ref)

    def retry(self, ref):
        duty = self.store.get("message-" + ref)
        self.assertIsNotNone(duty)
        peer_steward._resume_message_obligation(duty, self.store)

    def receive(self, ref):
        self.assertEqual(self.peer.receive_peer_message(self.row(ref)["text"], self.recipient), 0)
        self.assertEqual(self.row(ref)["state"], "received")
        self.assertEqual(self.store.get("message-" + ref)["delivery"], "acknowledged")

    def injected(self):
        return self.wire.read_text().splitlines()

    def pending(self, body, *, sender=None):
        return self.peer.prepare_peer_message(
            body, sender or self.sender, self.recipient, defer=True)[1]

    def hook_refs(self):
        shown = self.peer.emit_peer_context(
            self.recipient, "PostToolUse", native_delivery=True, stream=io.StringIO())
        return [entry["ref"] for entry in shown or ()]

    def reversed_refs(self):
        second, first = sorted([self.pending("first fixture"), self.pending("second fixture")])
        with self.peer.pending_lock(first):
            self.peer._save_pending(dict(self.row(first), created=self.row(second)["created"] - 1))
        return first, second

    def test_old_unconfirmed_rows_are_neither_replayed_nor_in_the_way(self):
        for state in ("unverified", "queued"):
            with self.subTest(state=state):
                first = self.pending("legacy " + state)
                with self.peer.pending_lock(first):
                    self.peer._pending_path(first).write_text(json.dumps(
                        dict(self.row(first), state=state, created=time.time() - 3600)))
                self.busy = False
                before = self.injected()
                second = self.send("live recipient after " + state)
                self.assertEqual(self.injected(), [*before, second])
                self.receive(second)
                self.assertEqual(self.row(first)["state"], state)
                self.assertEqual(self.hook_refs(), [])

    def test_unconfirmed_handover_stops_holding_after_its_receipt_window(self):
        self.busy = False
        first = self.send("submitted but never acknowledged")
        with self.peer.pending_lock(first):
            self.peer._save_pending(dict(self.row(first), handed_over_at=time.time() - 120))
        second = self.send("after expired handover")
        self.assertEqual(self.injected(), [first, second])
        self.receive(second)
        self.assertEqual(self.row(first)["state"], "queued")

    def test_one_hook_delivers_by_creation_even_in_reverse_ref_order(self):
        first, second = self.reversed_refs()
        self.assertEqual(self.hook_refs(), [first, second])
        self.assertEqual([self.row(ref)["state"] for ref in (first, second)], ["received"] * 2)

    def test_hook_waits_for_a_live_claim_in_another_process(self):
        ctx = multiprocessing.get_context("fork")
        ready, release = ctx.Event(), ctx.Event()
        first, second = self.reversed_refs()

        def reserve():
            self.assertIsNotNone(self.peer.reserve_pending_herdr(
                first, self.recipient, receipt="session-shell-inflight"))
            ready.set()
            self.assertTrue(release.wait(15))

        child = ctx.Process(target=reserve)
        child.start()
        try:
            self.assertTrue(ready.wait(10))
            other = self.pending("independent hook sender", sender=dict(self.sender, harness="codex"))
            self.assertEqual(self.hook_refs(), [other])
            self.assertEqual(self.row(second)["state"], "pending")
        finally:
            release.set()
            child.join(15)
            if child.is_alive():
                child.terminate()
                child.join(5)
        self.assertEqual(child.exitcode, 0)
        self.assertEqual(self.hook_refs(), [first, second])

    def test_live_write_outlasts_handover_window_for_shell_and_hook(self):
        first = self.pending("slow native write")
        reserved = self.peer.reserve_pending_herdr(first, self.recipient, receipt="session-shell-inflight")
        self.assertIsNotNone(self.peer.begin_pending_write(reserved, recipient=self.recipient))
        with self.peer.pending_lock(first):
            self.peer._save_pending(dict(self.row(first), handed_over_at=time.time() - 120))
        self.busy = False
        second = self.send("must wait for the writing process")
        self.assertEqual(self.injected(), [])
        self.assertEqual(self.hook_refs(), [])
        with self.peer.pending_lock(first):
            old_claim = self.row(first)["rpc_claim"]
            self.peer._save_pending(dict(self.row(first), rpc_claim=dict(old_claim, pid=999_999_999)))
        self.retry(second)
        self.assertEqual(self.injected(), [second])
        self.assertEqual(self.row(first)["state"], "unverified")

    def test_context_fit_releases_the_same_senders_suffix(self):
        third = self.pending("independent", sender=dict(self.sender, harness="codex"))
        first, second = self.pending("first"), self.pending("secret successor")
        claims = [self.peer.reserve_pending_herdr(ref, self.recipient) for ref in (third, first, second)]
        self.assertTrue(all(claims))
        context = ["other sender", "a" * 6100, "b" * 5100]
        for claim, shown in zip(claims, context):
            claim["shown_text"] = shown
        claims[2]["secret_answer"] = True
        self.peer._fit_claude_context(claims, context)
        self.assertEqual([row["ref"] for row in claims], [third])
        self.assertEqual(context, ["other sender"])
        for ref in (first, second):
            self.assertIsNone(self.row(ref).get("rpc_claim"))
        self.assertTrue(self.row(third).get("rpc_claim"))

    def test_publishing_needs_no_lock_file_timestamp(self):
        with mock.patch.object(os, "utime", side_effect=AssertionError("timestamp unavailable")):
            self.pending("published without a timestamp sidecar")

    def test_same_pair_publishes_while_an_earlier_publisher_is_stopped(self):
        ctx = multiprocessing.get_context("fork")
        stopped, hold, sent = ctx.Event(), ctx.Event(), ctx.Event()
        replace = os.replace

        def pause_at_publish(source, target, *args, **kwargs):
            if Path(target).parent.name == "pending" and Path(source).name.startswith(".pending-"):
                stopped.set()
                self.assertTrue(hold.wait(15))
            return replace(source, target, *args, **kwargs)

        def publish_first():
            with mock.patch.object(os, "replace", side_effect=pause_at_publish):
                self.pending("stopped before rename")

        def publish_second():
            self.send("another active publisher on the same pair")
            sent.set()

        first = ctx.Process(target=publish_first)
        self.busy = False
        first.start()
        second = None
        try:
            self.assertTrue(stopped.wait(10))
            second = ctx.Process(target=publish_second)
            second.start()
            self.assertTrue(sent.wait(4), "the stopped publisher blocked a different ref")
            self.assertTrue(first.is_alive())
            self.assertEqual(len(self.injected()), 1)
        finally:
            hold.set()
            for child in (first, second):
                if child is not None:
                    child.join(10)
                    if child.is_alive():
                        child.terminate()
                        child.join(5)

    def test_order_is_assigned_when_the_pending_row_is_published(self):
        ctx = multiprocessing.get_context("fork")
        ready, publish = ctx.Event(), ctx.Event()
        self.busy = False
        save = self.peer._save_pending

        def pause_before_save(row, **kwargs):
            if row["text"].startswith("first unpublished"):
                ready.set()
                self.assertTrue(publish.wait(15))
            return save(row, **kwargs)

        def slow_sender():
            with mock.patch.object(self.peer, "_save_pending", side_effect=pause_before_save):
                self.send("first unpublished")

        child = ctx.Process(target=slow_sender)
        child.start()
        try:
            self.assertTrue(ready.wait(10))
            second = self.send("published before the first sender unblocks")
            self.assertEqual(self.injected(), [second])
            self.receive(second)
        finally:
            publish.set()
            child.join(15)
            if child.is_alive():
                child.terminate()
                child.join(5)
        self.assertEqual(child.exitcode, 0)
        (_, first) = self.injected()
        self.assertLess(self.row(second)["created"], self.row(first)["created"])
        self.receive(first)

    def test_a_dead_publisher_leaves_no_ordering_barrier(self):
        ctx = multiprocessing.get_context("fork")
        ready, never_publish = ctx.Event(), ctx.Event()
        replace = os.replace

        def pause_at_publish(source, target, *args, **kwargs):
            if Path(target).parent.name == "pending" and Path(source).name.startswith(".pending-"):
                ready.set()
                self.assertTrue(never_publish.wait(15))
            return replace(source, target, *args, **kwargs)

        def send_without_finishing():
            with mock.patch.object(os, "replace", side_effect=pause_at_publish):
                self.pending("publisher stopped during the atomic save")

        child = ctx.Process(target=send_without_finishing)
        child.start()
        try:
            self.assertTrue(ready.wait(10))
        finally:
            child.terminate()
            child.join(10)
        self.assertFalse(child.is_alive())
        self.assertEqual(self.peer.pending_messages(self.recipient), [])
        self.busy = False
        second = self.send("after the dead publisher")
        self.assertEqual(self.injected(), [second])
        self.receive(second)

    def test_idle_second_send_uses_the_older_busy_ref_before_the_runner_retries(self):
        import shared_readiness

        first = self.send("first while working")
        self.assertEqual(self.row(first)["held"]["reason"], "busy")
        self.busy = False
        second = self.send("second after idle")
        self.assertEqual(self.injected(), [first])
        self.assertEqual((self.row(first)["state"], self.row(second)["state"]), ("queued", "pending"))
        self.retry(second)
        self.assertEqual(self.injected(), [first], "a socket acceptance cannot release the next ref")
        with mock.patch.object(shared_readiness, "wake_runner") as wake:
            self.receive(first)
        wake.assert_called_once_with(self.store.root)
        self.retry(second)
        self.receive(second)
        self.retry(first)
        self.retry(second)
        self.assertEqual(self.injected(), [first, second])

    def test_racing_immediate_senders_and_runner_share_the_oldest_claim(self):
        processes = multiprocessing.get_context("fork")
        claimed, release = processes.Event(), processes.Event()
        senders_ready = processes.Barrier(2, timeout=15)
        first = self.send("first, retained by the runner")
        self.busy = False

        def pause():
            claimed.set()
            self.assertTrue(release.wait(30))

        def finish(child):
            child.join(15)
            if child.is_alive():
                child.terminate()
                child.join(10)
                self.fail("fixture child did not finish")
            self.assertEqual(child.exitcode, 0)

        self.before_inject = pause
        runner = processes.Process(target=self.retry, args=(first,))
        runner.start()
        self.before_inject = None
        senders = []
        try:
            self.assertTrue(claimed.wait(15), "the runner did not reserve the first ref")
            for body in ("second send in its own process", "third send in its own process"):
                child = processes.Process(target=self.send, args=(body,),
                                          kwargs={"on_prepared": lambda _ref: senders_ready.wait()})
                child.start()
                senders.append(child)
            for child in senders:
                finish(child)
            self.assertEqual(self.injected(), [], "another sender process overtook the reserved ref")
        finally:
            release.set()
            for child in senders:
                if child.is_alive():
                    child.terminate()
                    child.join(10)
            finish(runner)
        self.receive(first)
        rest = sorted(self.peer.pending_messages(self.recipient), key=lambda row: (row["created"], row["ref"]))
        self.assertEqual(len(rest), 2)
        second, third = (row["ref"] for row in rest)
        self.retry(third)
        self.assertEqual(self.injected(), [first, second])
        self.receive(second)
        self.retry(third)
        self.receive(third)
        self.assertEqual(self.injected(), [first, second, third])

    def test_ambiguous_write_holds_its_pair_but_another_sender_proceeds(self):
        first = self.send("first with an ambiguous host reply")
        self.busy = False
        self.transport_reply = {"ok": False, "reason": "timeout"}
        self.retry(first)
        self.assertEqual(self.row(first)["state"], "unverified")
        self.transport_reply = {"ok": True}
        second = self.send("same sender is still waiting")
        self.retry(first)
        self.retry(second)
        self.assertEqual(self.injected(), [first])
        # The same SID on another harness is a distinct peer sender.
        other = self.send("another sender can go", sender=dict(self.sender, harness="codex"))
        self.receive(other)
        self.assertEqual(self.injected(), [first, other])
        self.receive(first)
        self.retry(second)
        self.receive(second)
        self.assertEqual(self.injected(), [first, other, second])

    def test_withdrawn_request_does_not_wait_for_its_delivery_duty_to_close(self):
        import peer_request

        record, reservation = peer_request.open_request(self.sender, self.recipient, title="withdrawn")
        request_id = record["id"]
        first = self.send("request cancelled before delivery", refs=[peer_request.ref_for(request_id, 1, "request")],
                          request={"seal": peer_request.request_seal(request_id, 1, "request"),
                                   "line": "request cancelled before delivery", "ref": reservation["ref"]},
                          on_prepared=lambda ref: peer_request.commit_open(request_id, ref))
        peer_request.cancel(request_id)
        self.assertTrue(self.peer._request_withdrawn(self.row(first)))
        self.assertEqual(self.store.get("message-" + first)["state"], "pending")
        self.busy = False
        second = self.send("after a withdrawn request")
        self.receive(second)
        self.assertEqual(self.injected(), [second])

    def test_cancelled_transport_releases_the_row_without_an_exact_receipt(self):
        import shared_readiness

        first = self.send("first, subsequently cancelled by transport")
        duty = self.store.get("message-" + first)
        with mock.patch.object(shared_readiness, "wake_runner") as wake:
            self.assertEqual(self.peer.cancel_message_obligation(
                first, duty_id=duty["id"], expected_revision=duty["revision"],
                identity=duty["intent"]["identity"], message=self.row(first),
                evidence={"kind": "recipient-session-absent", "server": "default",
                          "census_complete": True, "session_absent": True, "census_endpoint": "default",
                          **self.recipient}), "cancelled")
        wake.assert_called_once_with(self.store.root)
        self.assertEqual(self.row(first)["state"], "pending")
        self.busy = False
        second = self.send("after a cancelled delivery")
        self.receive(second)
        self.shell.deliver_pending(first, "claude", self.recipient["session_id"])
        self.assertEqual(self.injected(), [second])


class RunnerPassNameTest(fixture._TmpRootMixin, unittest.TestCase):
    """Names a message was sent to are looked up in the pass's one session table."""

    def setUp(self):
        super().setUp()
        import peer_address
        from peer_read_context import PeerReadContext

        self.peer = peer_steward.peer_message
        self.store = peer_steward.peer_obligations.ObligationStore()
        self.context = PeerReadContext(registry_append_only=True)
        self.live = []
        self.names = {}
        for name, replacement in (
            ("native_sessions", lambda: list(self.live)),
            ("_registry_name", lambda harness, sid: self.names.get((harness, sid))),
        ):
            patch = mock.patch.object(peer_address, name, side_effect=replacement)
            setattr(self, name.strip("_"), patch.start())
            self.addCleanup(patch.stop)
        patch = mock.patch.object(peer_steward, "_current_shell_binding", return_value=(None, "attachment-missing"))
        patch.start()
        self.addCleanup(patch.stop)

    def seat(self, sid, name):
        self.names[("claude", sid)] = name
        return {"harness": "claude", "sid": sid, "pid": 0, "env": {}, "binding": None}

    def send_to_name(self, name):
        _text, ref = self.peer.prepare_peer_message(
            "work for " + name, {"harness": "claude", "session_id": "name-sender"},
            {"harness": None, "session_id": None, "name": name}, defer=True)
        peer_steward._schedule_message_obligation(self.peer._read_pending(ref), name)
        return ref

    def run_pass(self, context):
        peer_steward._reconcile_obligations(
            self.store, self.store.list(kinds={"message"}), read_context=context)

    def reason(self, ref):
        return self.store.get("message-" + ref)["observation"]["reason"]

    def test_names_nobody_holds_share_one_session_reading(self):
        refs = [self.send_to_name("nobody-%d" % index) for index in range(4)]
        self.run_pass(self.context)
        self.assertEqual(self.native_sessions.call_count, 1)
        self.assertEqual([self.reason(ref) for ref in refs], ["target-name-not-found"] * 4)
        self.assertTrue(all(self.peer._read_pending(ref).get("bound_to") is None for ref in refs))

    def test_a_name_from_the_table_is_read_again_before_it_is_bound(self):
        self.live = [self.seat("sid-ended", "reviewer"), self.seat("sid-stays", "builder")]
        peer_steward._pass_native_sessions(self.context)
        self.live = self.live[1:]  # the reviewer ends after the pass read its table
        ended, stays = self.send_to_name("reviewer"), self.send_to_name("builder")
        self.run_pass(self.context)
        self.assertIsNone(self.peer._read_pending(ended).get("bound_to"))
        self.assertEqual(self.reason(ended), "target-name-not-found")
        self.assertEqual(self.peer._read_pending(stays)["bound_to"]["session_id"], "sid-stays")

    def test_a_name_that_moved_since_the_table_binds_to_its_present_session(self):
        self.live = [self.seat("sid-before", "reviewer")]
        peer_steward._pass_native_sessions(self.context)
        self.live = [self.seat("sid-now", "reviewer")]
        ref = self.send_to_name("reviewer")
        self.run_pass(self.context)
        self.assertEqual(self.peer._read_pending(ref)["bound_to"]["session_id"], "sid-now")

    def test_a_name_that_appears_during_a_pass_is_bound_on_the_next_one(self):
        from peer_read_context import PeerReadContext

        peer_steward._pass_native_sessions(self.context)
        self.live = [self.seat("sid-new", "newcomer")]
        ref = self.send_to_name("newcomer")
        self.run_pass(self.context)
        self.assertIsNone(self.peer._read_pending(ref).get("bound_to"))
        self.run_pass(PeerReadContext(registry_append_only=True))
        self.assertEqual(self.peer._read_pending(ref)["bound_to"]["session_id"], "sid-new")


class UndeliverableMessageTest(fixture._TmpRootMixin, unittest.TestCase):
    """After thirty days the runner closes a message nobody is left to take, once its sender knows."""

    SENDER = {"harness": "claude", "session_id": "waiting-sender", "name": "asker"}

    def setUp(self):
        super().setUp()
        import dispatch_seat_handover
        import peer_address
        import peer_steward_native
        from fleet.collectors import steward

        self.peer = peer_steward.peer_message
        self.store = peer_steward.peer_obligations.ObligationStore()
        self.address = peer_address
        self.table = []
        self.lifetimes, self.successors = {}, {}

        def lifetime(harness, sid, **_):
            return self.lifetimes.get(sid, "unknown")

        for target, name, replacement in (
            (peer_address, "native_sessions", lambda: self.table),
            (peer_address, "_registry_name", lambda _harness, sid: sid.removeprefix("sid-")),
            (peer_steward, "_current_shell_binding", lambda *_a, **_k: (None, "attachment-missing")),
            (peer_steward_native, "native_lifetime", lifetime),
            (steward, "session_liveness", lifetime),
            (dispatch_seat_handover, "_chain_end", lambda _graph, _harness, sid, **_: (
                (self.successors[sid], "successor") if sid in self.successors else (sid, "self"))),
        ):
            patch = mock.patch.object(target, name, side_effect=replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def send(self, body, to, *, days=30, sender=None, **row):
        """One message accepted ``days`` ago; ``row`` is what its record carries besides."""
        sender = self.SENDER if sender is None else sender
        address = to if isinstance(to, str) else None
        if address:
            to = {"harness": None, "session_id": None, "name": address}
        _text, ref = self.peer.prepare_peer_message(body, sender, to, defer=True, original_target=address)
        if row:
            self.update(ref, **row)
        if self.store.get("message-" + ref) is None:
            peer_steward._schedule_message_obligation(
                self.peer._read_pending(ref), to.get("name") or to["session_id"])
            self.age(ref, days)
        return ref

    def update(self, ref, **changes):
        with self.peer.pending_lock(ref):
            self.peer._save_pending(dict(self.peer._read_pending(ref), **changes))

    def age(self, ref, days):
        self.update(ref, created=self.peer._read_pending(ref)["created"] - days * 86400)
        record = self.store.get("message-" + ref)
        record["accepted_at"] -= days * 86400
        self.store._write_record(self.store._record_path(record["id"]), record)

    def run_pass(self, refs=None):
        """One runner pass; with ``refs``, the part of one that a wake brings: only these messages."""
        from peer_read_context import PeerReadContext

        peer_steward._reconcile_obligations(
            self.store, [duty for duty in self.store.list(kinds={"message"})
                         if duty["state"] not in {"complete", "cancelled"}
                         and (refs is None or duty["intent"].get("ref") in refs)],
            read_context=PeerReadContext(registry_append_only=True))

    def outcome(self, ref):
        duty = self.store.get("message-" + ref)
        return duty["state"], duty["delivery"], duty["observation"]["reason"]

    def assert_open(self, ref):
        self.assertIn(self.store.get("message-" + ref)["state"], {"pending", "unknown"})

    def notices(self):
        return [self.store.get(path.stem) for path in sorted(self.store.root.glob("delay-*.json"))]

    def boundary(self, session):
        """What the session's own next hook shows it."""
        out = io.StringIO()
        self.peer.emit_peer_context(session, "PostToolUse", stream=out, native_delivery=True)
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"] if out.getvalue() else ""

    CLOSED = ("cancelled", "failed", "recipient-never-found")

    def test_an_address_that_never_became_a_session_closes_after_thirty_days(self):
        window = {"harness": "codex", "session_id": None, "name": "w1:p1", "pane_id": "w1:p1"}
        for number, (to, row) in enumerate((
                ("nobody", {}), ("w9:p9", {}), ("moved", {"receipt": "target-identity-changed"}),
                ("twins", {"receipt": "target-name-ambiguous"}), (window, {}))):
            with self.subTest(to=to, **row):
                young = self.send("young %d" % number, to, days=29.9, **row)
                old = self.send("old %d" % number, to, **row)
                kept = self.peer._read_pending(old)["text"]
                self.run_pass()
                self.assert_open(young)
                self.assertEqual(self.outcome(old), self.CLOSED)
                # Closing is not receiving: the message and its state stay as they were.
                after = self.peer._read_pending(old)
                self.assertEqual((after["text"], after.get("bound_to")), (kept, None))
                self.assertNotEqual(after["state"], "received")
                self.assertIsNone(self.store.get("message-" + old)["result"])

    def test_a_message_to_an_ended_session_with_a_successor_closes_and_is_not_sent_on(self):
        ended = {"harness": "claude", "session_id": "sid-ended", "name": "worker"}
        successor = {"harness": "claude", "session_id": "sid-next", "name": "worker"}
        self.lifetimes.update({"sid-ended": "ended", "sid-next": "live"})
        self.successors["sid-ended"] = "sid-next"
        young, old = self.send("young work", ended, days=29.9), self.send("old work", ended)
        self.run_pass()
        self.assertEqual(self.outcome(young), ("pending", "pending", "recipient-end-unsettled"))
        self.assertEqual(self.outcome(old), ("cancelled", "failed", "recipient-ended-with-successor"))
        self.assertEqual(self.peer.pending_messages(successor), [])
        self.assertEqual(self.boundary(successor), "")
        # The ended session itself, opened again, is not handed what was closed either.
        shown = self.boundary(ended)
        self.assertIn("young work", shown)
        self.assertNotIn("old work", shown)

    def test_what_may_still_be_taken_stays_open(self):
        def session(sid):
            return {"harness": "claude", "session_id": sid, "name": None}

        class Unread(list):
            unread = frozenset({"claude"})

        self.lifetimes.update({"sid-unknown": "unknown", "sid-live": "live"})
        unknown = self.send("its end is not confirmed", session("sid-unknown"), days=60)
        live = self.send("it is alive", session("sid-live"), days=60)
        self.table = Unread()
        unread = self.send("nobody could be asked", "nobody", days=60)
        self.run_pass()
        for ref in (unknown, live, unread):
            self.assert_open(ref)
        # A name somebody holds by now is delivered to that session, however old it is.
        self.table = [{"harness": "claude", "sid": "sid-nobody", "pid": 0, "env": {}, "binding": None}]
        self.lifetimes["sid-nobody"] = "live"
        self.run_pass()
        self.assert_open(unread)
        self.assertEqual(self.peer._read_pending(unread)["bound_to"]["session_id"], "sid-nobody")
        self.assertEqual([duty for duty in self.notices() if duty["intent"].get("closing")], [])

    def test_listing_a_sessions_messages_opens_no_duty_store_for_the_check(self):
        import peer_obligations

        ended = {"harness": "codex", "session_id": "sid-ended", "name": None}
        self.lifetimes["sid-ended"], self.successors["sid-ended"] = "ended", "sid-next"
        closed = [self.send("closed %d" % number, ended) for number in range(3)]
        self.run_pass()
        self.lifetimes["sid-ended"] = "live"
        young = [self.send("young %d" % number, ended, days=29) for number in range(5)]
        read, looked_up = peer_obligations._read_record, []

        def read_record(path):
            looked_up.append(path.stem)
            return read(path)

        with mock.patch.object(peer_obligations, "ObligationStore", side_effect=AssertionError("a store")), \
             mock.patch.object(peer_obligations, "_read_record", side_effect=read_record):
            for _reading in ("every row, which publishes this session's index", "that index"):
                self.assertEqual({row["ref"] for row in self.peer.pending_messages(ended)}, set(young))
            # Only a message old enough to have closed is looked up, by one read of its duty.
            self.assertEqual(sorted(looked_up), sorted(["message-" + ref for ref in closed] * 2))
            looked_up.clear()
            self.assertFalse(self.peer._delivery_over(self.peer._read_pending(young[0])))
            self.assertEqual(looked_up, [])
            self.assertTrue(self.peer._delivery_over(self.peer._read_pending(closed[0])))

    def test_a_name_somebody_takes_before_the_closing_is_delivered(self):
        late = {"harness": "claude", "sid": "sid-nobody", "pid": 0, "env": {}, "binding": None}
        taken, free = self.send("work", "nobody"), self.send("other work", "no-one")
        real = peer_steward._close_undeliverable

        def close(*args, **options):
            self.table = [late]  # it starts after this pass read its table
            return real(*args, **options)

        with mock.patch.object(peer_steward, "_close_undeliverable", side_effect=close):
            self.run_pass()
        self.assert_open(taken)
        self.assertEqual(self.outcome(free), self.CLOSED)
        self.run_pass()
        self.assertIn("work", self.boundary({"harness": "claude", "session_id": "sid-nobody"}))

    def test_a_window_whose_process_still_runs_keeps_its_first_input(self):
        import dispatch_contract_process as process
        from dispatch_contract import process_namespace_identity

        to = {"harness": "codex", "session_id": None, "name": "w1:p1", "pane_id": "w1:p1"}
        _visibility, start, _state = process._proc_observation(os.getpid())
        proof = {"schema": "peer-first-input-process-v1", "harness": "codex", "pane_id": "w1:p1",
                 "pid_namespace": process_namespace_identity()}
        live = self.send("live window", to, first_input_process={**proof, "pid": os.getpid(), "start": str(start)})
        dead = self.send("closed window", to, first_input_process={**proof, "pid": 999999999, "start": "1"})
        self.run_pass()
        self.assert_open(live)
        self.assertEqual(self.outcome(dead), self.CLOSED)
        told = self.boundary(self.SENDER)
        self.assertIn("- ref " + dead, told)
        self.assertNotIn("- ref " + live, told)

    def test_an_untold_sender_receives_one_notice_naming_every_message_that_closed(self):
        import notice_text

        self.lifetimes["waiting-sender"] = "live"
        other_sender = {"harness": "claude", "session_id": "other-sender", "name": None}
        ended = {"harness": "claude", "session_id": "sid-ended", "name": "worker"}
        self.lifetimes["sid-ended"], self.successors["sid-ended"] = "ended", "sid-next"
        mine = [self.send("first", "nobody"), self.send("second", "no-one"), self.send("third", ended)]
        other = self.send("another sender's", "nobody", sender=other_sender)
        with mock.patch.object(notice_text, "language", return_value="ko"):
            self.run_pass()
        self.assertEqual([self.outcome(ref)[0] for ref in (*mine, other)], ["cancelled"] * 4)
        told = self.boundary(self.SENDER)
        self.assertIn("30일 안에 전하지 못해 닫았습니다", told)
        lines = {ref: [line for line in told.splitlines() if line.startswith("- ref " + ref)] for ref in mine}
        self.assertEqual([len(found) for found in lines.values()], [1, 1, 1])
        # Each says what happened to it: nobody was found, or a session ended and its successor was not sent it.
        self.assertIn("받을 세션을 찾지 못했습니다", lines[mine[0]][0])
        self.assertIn("뒤를 이은 세션에는 보내지 않았습니다", lines[mine[2]][0])
        self.assertNotIn(other, told)
        self.assertIn("- ref " + other, self.boundary(other_sender))
        self.assertEqual(len(self.notices()), 2)
        # Received once, it is not repeated by the next pass or by the sender's own hook.
        self.run_pass()
        self.assertEqual({duty["state"] for duty in self.notices()}, {"complete"})
        self.assertEqual(self.boundary(self.SENDER), "")

    def test_a_message_whose_closing_is_refused_is_not_reported_closed(self):
        ended = {"harness": "claude", "session_id": "sid-ended", "name": "worker"}
        self.lifetimes["sid-ended"], self.successors["sid-ended"] = "ended", "sid-next"
        closes, refused = self.send("closes", "nobody"), self.send("refused", ended)
        real = self.peer.cancel_message_obligation

        def cancel(ref, **proof):
            if ref == refused:
                self.lifetimes["sid-ended"] = "unknown"  # the end cannot be confirmed at this moment
            return real(ref, **proof)

        with mock.patch.object(self.peer, "cancel_message_obligation", side_effect=cancel):
            self.run_pass()
        self.assertEqual(self.outcome(closes), self.CLOSED)
        self.assert_open(refused)
        told = self.boundary(self.SENDER)
        self.assertIn(closes, told)
        self.assertNotIn("- ref " + refused, told)
        # It is told when it does close.
        self.update(refused, sender_notice_at=None)
        self.lifetimes["sid-ended"] = "ended"
        self.run_pass()
        self.assertEqual(self.outcome(refused)[2], "recipient-ended-with-successor")

    def test_a_runner_that_dies_while_telling_a_sender_tells_it_once(self):
        class Died(BaseException):
            pass

        for moment, target, name in (
                ("before the messages are marked", self.peer, "_save_pending"),
                ("before the notice is written", self.peer, "prepare_peer_message"),
                ("before its delivery is scheduled", peer_steward, "_schedule_message_obligation")):
            with self.subTest(moment):
                sender = {"harness": "claude", "session_id": "sender-" + name.strip("_"), "name": None}
                refs = [self.send("%s %d" % (moment, number), "nobody", sender=sender) for number in range(3)]
                with mock.patch.object(target, name, side_effect=Died), self.assertRaises(Died):
                    self.run_pass()
                told = self.boundary(sender)  # The sender's own hook runs before the next pass does.
                for _pass in range(2):
                    self.run_pass()
                self.assertEqual([self.outcome(ref) for ref in refs], [self.CLOSED] * 3)
                told += self.boundary(sender) + self.boundary(sender)
                self.assertEqual([told.count("- ref " + ref) for ref in refs], [1, 1, 1])
                self.assertNotIn("전달 미확인", told)
                self.assertEqual(self.boundary(sender), "")
        with self.subTest("before the notice is made"):
            sender = {"harness": "claude", "session_id": "sender-early", "name": None}
            refs = [self.send("early %d" % number, "nobody", sender=sender) for number in range(3)]
            with mock.patch.object(peer_steward, "_ensure_sender_delay_notice", side_effect=Died), \
                 self.assertRaises(Died):
                self.run_pass()
            # The runner owes this sender its notice: the sender's own hook adds no warning of its own.
            self.assertEqual(self.boundary(sender), "")
            self.assert_told_once(refs, sender)
        with self.subTest("between two closings"):
            sender = {"harness": "claude", "session_id": "sender-between", "name": None}
            refs = [self.send("between %d" % number, "nobody", sender=sender) for number in range(3)]
            real, seen = self.peer.cancel_message_obligation, []

            def cancel(ref, **proof):
                seen.append(ref)
                if len(seen) == 2:
                    raise Died
                return real(ref, **proof)

            with mock.patch.object(self.peer, "cancel_message_obligation", side_effect=cancel), \
                 self.assertRaises(Died):
                self.run_pass()
            self.assert_told_once(refs, sender)

    def assert_told_once(self, refs, sender):
        """However often the runner goes on from here, one notice names each of ``refs`` once."""
        before = len(self.notices())
        for _pass in range(3):
            self.run_pass()
        self.assertEqual([self.outcome(ref) for ref in refs], [self.CLOSED] * len(refs))
        self.assertEqual(len(self.notices()) - before, 1)
        told = self.boundary(sender)
        self.assertEqual([told.count("- ref " + ref) for ref in refs], [1] * len(refs))
        self.assertNotIn("전달 미확인", told)
        self.run_pass()
        self.assertEqual((self.boundary(sender), len(self.notices()) - before), ("", 1))

    def while_the_notice_is_made(self, before):
        """Run one pass in which ``before(row)`` happens right before the sender's notice is made."""
        real = peer_steward._ensure_sender_delay_notice

        def tell(row, *args, **options):
            before(row)
            return real(row, *args, **options)

        with mock.patch.object(peer_steward, "_ensure_sender_delay_notice", side_effect=tell):
            self.run_pass()

    def test_a_notice_that_cannot_be_made_now_is_made_by_a_later_pass(self):
        real, busy = self.peer.pending_lock, []

        def pending_lock(key, *args, **options):
            if key in busy:  # Another writer holds this row for a moment.
                busy.remove(key)
                raise BlockingIOError(key)
            return real(key, *args, **options)

        ended = {"harness": "claude", "session_id": "sid-ended", "name": "worker"}
        window = {"harness": "claude", "session_id": None, "name": "w1:p7", "pane_id": "w1:p7"}
        self.successors["sid-ended"] = "sid-next"
        for sender in ({"harness": "claude", "session_id": "sender-busy", "name": None}, window):
            with self.subTest(sender=sender["session_id"]), \
                 mock.patch.object(self.peer, "pending_lock", side_effect=pending_lock):
                self.lifetimes["sid-ended"] = "ended"
                refs = [self.send("work %s %d" % (sender["session_id"], number), to, sender=sender)
                        for number, to in enumerate(("nobody", "no-one", ended))]
                before = len(self.notices())
                self.while_the_notice_is_made(lambda row: busy.append(row["ref"]))
                self.assertEqual((busy, len(self.notices()) - before), ([], 0))
                # They are closed all the same: no session takes them while the sender is still to be told.
                self.lifetimes["sid-ended"] = "live"
                self.assertEqual([bool(self.peer._delivery_over(self.peer._read_pending(ref))) for ref in refs],
                                 [True] * 3)
                self.assertNotIn("work", self.boundary(ended))
                if sender is not window:
                    self.assertEqual(self.boundary(sender), "")
                for _pass in range(3):
                    self.run_pass()
                self.assertEqual([self.outcome(ref)[0] for ref in refs], ["cancelled"] * 3)
                notice, = [duty for duty in self.notices() if set(duty["intent"].get("closing") or ()) & set(refs)]
                self.assertEqual(sorted(notice["intent"]["closing"]), sorted(refs))
                self.assertEqual(len(self.notices()) - before, 1)
                if sender is not window:
                    told = self.boundary(sender)
                    self.assertEqual([told.count("- ref " + ref) for ref in refs], [1, 1, 1])
                    self.assertNotIn("전달 미확인", told)

    def test_a_message_its_sender_was_just_warned_about_leaves_the_others_their_notice(self):
        refs = [self.send("work %d" % number, "nobody") for number in range(3)]
        warned = []

        def hook(row):
            if not warned:
                warned.append(row["ref"])
                self.update(row["ref"], sender_notice_at=time.time(), sender_notice_receipt="context-emitted")

        self.while_the_notice_is_made(hook)
        self.assert_told_once([ref for ref in refs if ref not in warned], self.SENDER)
        self.assertEqual(self.outcome(warned[0]), self.CLOSED)

    def test_a_message_that_cannot_be_marked_keeps_the_notice_single(self):
        refs = [self.send("work %d" % number, "nobody") for number in range(3)]
        with mock.patch.object(peer_steward, "_mark_senders_told", return_value=False):
            for _pass in range(2):
                self.run_pass()
        self.assertEqual((len(self.notices()), {self.outcome(ref)[0] for ref in refs}), (1, {"cleanup-pending"}))
        self.run_pass()
        self.assertEqual([self.outcome(ref) for ref in refs], [self.CLOSED] * 3)
        told = self.boundary(self.SENDER)
        self.assertEqual([told.count("- ref " + ref) for ref in refs], [1, 1, 1])
        self.assertNotIn("전달 미확인", told)
        self.assertEqual((self.boundary(self.SENDER), len(self.notices())), ("", 1))

    def test_a_message_its_notice_is_not_kept_under_finds_that_notice(self):
        refs = [self.send("work %d" % number, "nobody") for number in range(3)]
        with mock.patch.object(peer_steward, "_mark_senders_told", return_value=False):
            self.run_pass()  # The notice is made, and a held row keeps its messages from being marked.
        notice, = self.notices()
        for ref in refs:
            if ref != notice["intent"]["delay_notice_for"]:
                self.run_pass([ref])
        self.assertEqual([duty["id"] for duty in self.notices()], [notice["id"]])
        for _pass in range(2):
            self.run_pass()
        self.assertEqual([self.outcome(ref) for ref in refs], [self.CLOSED] * 3)
        told = self.boundary(self.SENDER)
        self.assertEqual([told.count("- ref " + ref) for ref in refs], [1, 1, 1])
        self.assertNotIn("전달 미확인", told)
        self.assertEqual((self.boundary(self.SENDER), len(self.notices())), ("", 1))

    def closed_and_untold(self, *senders):
        """One message of each sender, closed by a pass that could not make any notice."""
        refs = [self.send("work of " + sender["session_id"], "nobody", sender=sender) for sender in senders]
        with mock.patch.object(peer_steward, "_ensure_sender_delay_notice", return_value=None):
            self.run_pass()
        self.assertEqual({self.outcome(ref)[0] for ref in refs}, {"cleanup-pending"})
        return refs

    def test_a_damaged_closed_duty_keeps_no_sender_from_its_notice(self):
        def session(sid):
            return {"harness": "claude", "session_id": sid, "name": None}

        def no_ref(duty):
            del duty["observation"]["ref"]

        def no_ref_at_all(duty):
            del duty["observation"]["ref"], duty["intent"]["ref"]

        def unreadable(duty):
            (self.peer._pending_dir() / (duty["intent"]["ref"] + ".json")).unlink()
            duty["intent"]["refs"] = 5

        # Nobody can be told of the second, so it ends. The third raises, and harms only itself.
        for damage, told, state in ((no_ref, True, "cancelled"), (no_ref_at_all, False, "cancelled"),
                                    (unreadable, False, "cleanup-pending")):
            with self.subTest(damage.__name__):
                damaged_sender, other_sender = session(damage.__name__ + "-a"), session(damage.__name__ + "-b")
                damaged, other = self.closed_and_untold(damaged_sender, other_sender)
                duty = self.store.get("message-" + damaged)
                damage(duty)
                self.store._write_record(self.store._record_path(duty["id"]), duty)
                for _pass in range(2):
                    self.run_pass()
                self.assertEqual(self.boundary(other_sender).count("- ref " + other), 1)
                self.assertEqual(self.boundary(damaged_sender).count("- ref " + damaged), int(told))
                self.assertEqual([self.outcome(ref)[0] for ref in (damaged, other)], [state, "cancelled"])

    def test_a_closing_that_fails_leaves_the_others_theirs(self):
        refs = [self.send("work %d" % number, "nobody") for number in range(3)]
        real, failed = self.peer.cancel_message_obligation, []

        def cancel(ref, **proof):
            if not failed:
                failed.append(ref)
                raise RuntimeError("a record nobody foresaw")
            return real(ref, **proof)

        with mock.patch.object(self.peer, "cancel_message_obligation", side_effect=cancel):
            self.run_pass()
        told = self.boundary(self.SENDER)
        self.assertEqual([told.count("- ref " + ref) for ref in refs], [int(ref not in failed) for ref in refs])
        self.assert_open(failed[0])

    def test_one_senders_failing_notice_leaves_the_others_theirs(self):
        senders = [{"harness": "claude", "session_id": sid, "name": None} for sid in ("s-one", "s-two")]
        refs = self.closed_and_untold(*senders)
        real, failed = peer_steward._ensure_sender_delay_notice, []

        def tell(row, *args, **options):
            if not failed:  # Whichever sender comes first.
                failed.append(row["ref"])
                raise RuntimeError("a record nobody foresaw")
            return real(row, *args, **options)

        with mock.patch.object(peer_steward, "_ensure_sender_delay_notice", side_effect=tell):
            self.run_pass()
        self.assertEqual([self.outcome(ref)[0] for ref in refs],
                         ["cleanup-pending" if ref in failed else "cancelled" for ref in refs])
        self.run_pass()
        self.assertEqual([self.boundary(sender).count("- ref " + ref) for sender, ref in zip(senders, refs)], [1, 1])
        self.assertEqual(len(self.notices()), 2)

    def test_a_damaged_duty_does_not_empty_its_sessions_list(self):
        ended = {"harness": "codex", "session_id": "sid-reader", "name": None}
        refs = [self.send("work %d" % number, ended) for number in range(3)]
        for ref, observation in zip(refs, ("damaged", ["recipient-never-found"], {"reason": ["damaged"]})):
            record = self.store.get("message-" + ref)
            record["observation"] = observation
            self.store._write_record(self.store._record_path(record["id"]), record)
        self.assertEqual({row["ref"] for row in self.peer.pending_messages(ended)}, set(refs))

    def test_a_closed_message_never_reaches_a_reopened_session_of_any_harness(self):
        import codex_queue_delivery
        import session_shell

        window_sender = {"harness": "claude", "session_id": None, "name": "w1:p7", "pane_id": "w1:p7"}
        for harness, sender in (("codex", None), ("opencode", None), ("claude", None), ("claude", window_sender)):
            with self.subTest(harness=harness, sender=(sender or self.SENDER)["session_id"]):
                sid = "ses_%s_%s" % (harness, "window" if sender else "session")
                ended = {"harness": harness, "session_id": sid, "name": None}
                self.lifetimes[sid], self.successors[sid] = "ended", sid + "_next"
                closed = self.send("the work", ended, sender=sender)
                self.run_pass()
                self.assertEqual(self.outcome(closed)[2], "recipient-ended-with-successor")
                # The person opens the old session again, and the same words are sent again.
                self.lifetimes[sid] = "live"
                again = self.send("the work", ended, sender=sender, days=0)
                self.assertNotEqual(again, closed)
                for _reading in ("every row, which publishes this session's index", "that index"):
                    self.assertEqual([row["ref"] for row in self.peer.pending_messages(ended)], [again])
                self.assertIsNone(self.peer.reserve_pending_herdr(closed, ended))
                if harness == "codex":
                    submitted = []
                    with mock.patch.object(codex_queue_delivery, "send_at_least_once",
                                           side_effect=lambda *_a, client_message_id, before_add=None, **_k: (
                                               submitted.append(client_message_id), {"status": "queued"})[1]):
                        self.peer.retry_pending_codex(ended)
                        self.peer.deliver_pending_codex(closed)
                    self.assertEqual(submitted, ["delivery-peer-" + again])
                else:
                    self.assertEqual(self.boundary(ended).count("the work"), 1)
                    self.assertFalse(session_shell.deliver_pending(closed, harness, sid)["ok"])

    def test_a_sender_already_told_or_ended_or_without_address_gets_no_notice(self):
        gone = {"harness": "claude", "session_id": "gone-sender", "name": None}
        self.lifetimes["gone-sender"] = "ended"
        refs = [self.send("told", "nobody", sender_notice_at=time.time()),
                self.send("sender ended", "nobody", sender=gone),
                self.send("no address", "nobody", sender={"harness": "unknown", "session_id": None, "name": "unknown"})]
        self.run_pass()
        self.assertEqual([self.outcome(ref) for ref in refs], [self.CLOSED] * 3)
        self.assertEqual(self.notices(), [])

    def test_a_notice_still_on_its_way_reaches_the_sender_after_the_message_closed(self):
        ref = self.send("work", "nobody", days=0.1)
        self.run_pass()  # The ordinary one-hour notice, which the sender has not taken yet.
        self.assertEqual(len(self.notices()), 1)
        self.age(ref, 30)
        for _pass in range(2):
            self.run_pass()
        self.assertEqual(self.outcome(ref), self.CLOSED)
        self.assertEqual([duty["state"] for duty in self.notices()], ["pending"])
        self.assertIn(ref, self.boundary(self.SENDER))
        self.assertEqual([duty["state"] for duty in self.notices()], ["complete"])

    def test_the_same_words_sent_again_after_closing_are_a_new_message(self):
        ref = self.send("work", "nobody")
        self.assertEqual(self.send("work", "nobody", days=0), ref)  # A retry while it is open.
        self.run_pass()
        self.assertEqual(self.outcome(ref), self.CLOSED)
        again = self.send("work", "nobody", days=0)
        self.assertNotEqual(again, ref)
        self.table = [{"harness": "claude", "sid": "sid-nobody", "pid": 0, "env": {}, "binding": None}]
        self.run_pass()
        self.assertIn("work", self.boundary({"harness": "claude", "session_id": "sid-nobody"}))


class GoneConversationTest(UndeliverableMessageTest):
    """A recipient no process holds and whose conversation is not on this server any more.

    Its end can no longer be proved, so after thirty days that absence closes the message. The
    inherited tests are not run again: here the lifetime is read for real."""

    OLD = ("cancelled", "failed", "recipient-conversation-gone")

    def setUp(self):
        fixture._TmpRootMixin.setUp(self)
        import claude_process_identity
        import peer_address
        from fleet.collectors import codex

        self.peer = peer_steward.peer_message
        self.store = peer_steward.peer_obligations.ObligationStore()
        self.table = []
        self.complete, self.held, self.codex_open = True, {self.SENDER["session_id"]}, set()
        home = Path(os.environ["HOME"])
        self.projects = home / ".claude" / "projects" / "-repo"
        self.rollouts = home / ".codex" / "sessions" / "2026" / "11" / "01"
        self.worker = (Path(os.environ["HOME"]) / ".local" / "state" / "hearting" / "dispatch"
                       / "homes" / "workers" / "w1" / "projects" / "-repo")
        for folder in (self.projects, self.rollouts, self.worker):
            folder.mkdir(parents=True)
        for target, name, replacement in (
            (peer_address, "native_sessions", lambda: self.table),
            (peer_address, "_registry_name", lambda _harness, sid: sid),
            (peer_steward, "_current_shell_binding", lambda *_a, **_k: (None, "attachment-missing")),
            (claude_process_identity, "claude_session_census",
             lambda: (self.complete, set(self.held), set())),
            (codex, "open_rollout_sessions",
             lambda: {"complete": self.complete, "open": frozenset(self.codex_open)}),
        ):
            patch = mock.patch.object(target, name, side_effect=replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def session(self, sid, harness="claude"):
        return {"harness": harness, "session_id": sid, "name": None}

    def test_a_message_to_a_session_gone_from_this_server_closes_after_thirty_days(self):
        codex_sid = "0199aaaa-0000-7000-8000-000000000001"
        for number, (harness, sid) in enumerate((("claude", "sid-gone"), ("codex", codex_sid))):
            with self.subTest(harness=harness):
                young = self.send("young %d" % number, self.session(sid, harness), days=29)
                old = self.send("old %d" % number, self.session(sid, harness), days=31)
                self.run_pass()
                self.assert_open(young)
                self.assertEqual(self.outcome(old), self.OLD)
                self.assertNotEqual(self.peer._read_pending(old)["state"], "received")
                (notice,) = [duty for duty in self.notices() if old in duty["intent"].get("closing", [])]
                self.assertIn("no longer on this server", notice["intent"]["body"])
        self.run_pass()
        self.assertEqual(len([duty for duty in self.notices() if duty["intent"].get("closing")]), 2)

    def test_a_sender_who_is_gone_too_is_told_nothing(self):
        self.held.clear()
        old = self.send("nobody left on either side", self.session("sid-gone"), days=31)
        self.run_pass()
        self.assertEqual(self.outcome(old), self.OLD)
        self.assertEqual(self.store.get("message-" + old)["cleanup"], "complete")
        self.assertEqual(self.notices(), [])

    def test_what_is_still_here_stays_open(self):
        moved, worker, held = "sid-moved", "sid-worker", "sid-held"
        (self.projects / (moved + ".jsonl.moved-cnn-w1.t2.p3.1700000000")).touch()
        (self.worker / (worker + ".jsonl")).touch()
        self.held.add(held)
        codex_held = "0199aaaa-0000-7000-8000-000000000002"
        codex_moved = "0199aaaa-0000-7000-8000-000000000003"
        self.codex_open.add(codex_held)
        (self.rollouts / ("rollout-2026-11-01T00-00-00-%s.jsonl.moved-cnn-w1.t2.p3.1700000000"
                          % codex_moved)).touch()
        refs = [self.send("work for " + sid, self.session(sid), days=60) for sid in (moved, worker, held)]
        refs += [self.send("work for " + sid, self.session(sid, "codex"), days=60)
                 for sid in (codex_held, codex_moved)]
        self.run_pass()
        for ref in refs:
            self.assert_open(ref)
        self.complete = False
        unread = self.send("the processes could not all be read", self.session("sid-gone"), days=60)
        self.run_pass()
        self.assert_open(unread)

    def test_an_opencode_session_gone_from_its_database_closes_after_thirty_days(self):
        import sqlite3
        from fleet.collectors import opencode

        database = self.tmp_root / "opencode.db"
        os.environ["OPENCODE_DB"] = str(database)
        visible = {"complete": True, "visible": set(), "earliest_start_ms": None, "boot_ms": None}
        with mock.patch.object(opencode, "session_visibility", side_effect=lambda: visible):
            old = self.send("old work", self.session("ses_gone0001", "opencode"), days=31)
            self.run_pass()
            self.assert_open(old)  # no database was read, so nothing says it is not there
            with sqlite3.connect(database) as con:
                con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, time_updated INTEGER)")
            self.run_pass()
        self.assertEqual(self.outcome(old), self.OLD)

    def test_a_duty_with_no_message_row_closes_after_thirty_days(self):
        refs = [self.send("row %d" % days, self.session("sid-gone"), days=days) for days in (29, 31)]
        for ref in refs:
            self.peer._pending_path(ref).unlink()
        self.run_pass()
        young, old = refs
        duty = self.store.get("message-" + young)
        self.assertEqual((duty["state"], duty["observation"]["reason"]), ("unknown", "pending-row-missing"))
        self.assertEqual(self.outcome(old), ("cancelled", "failed", "pending-row-missing"))
        self.assertEqual(self.notices(), [])

    def test_an_old_duty_whose_row_is_gone_but_was_received_closes_as_received(self):
        recipient = self.session("sid-taker", "codex")
        ref = self.send("taken before its row went", recipient, days=31)
        text = self.peer._read_pending(ref)["text"]
        self.peer._pending_path(ref).unlink()
        with mock.patch.object(peer_steward.peer_obligations.ObligationStore,
                               "acknowledge_message_receipt", return_value=True) as acknowledged, \
             mock.patch.object(self.peer, "recover_missing_pending_receipt",
                               return_value=({"ref": ref, "text": text}, recipient)):
            self.run_pass()
        acknowledged.assert_called_once()
        self.assertNotEqual(self.store.get("message-" + ref)["state"], "cancelled")


for _name in [name for name in vars(UndeliverableMessageTest) if name.startswith("test_")]:
    setattr(GoneConversationTest, _name, None)


if __name__ == "__main__":
    unittest.main()
