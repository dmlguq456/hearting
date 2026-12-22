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


if __name__ == "__main__":
    unittest.main()
