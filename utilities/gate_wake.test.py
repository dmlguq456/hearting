#!/usr/bin/env python3
"""A human gate of a running route reaches the session that holds the route: once, though it rests.

The hook or the courier of the launching session tells it first; where they cannot, the obligation runner does. Real
gate records (`workflow-supervisor.py gate` and `release`), seat ledgers, native records and the runner's own send down to
the sealed message, on the fixture of `route_handover.test.py`. Every case runs once per launching harness.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("route_handover_fixture", str(Path(__file__).with_name("route_handover.test.py")))
t = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(t)
A, B, C, X, Y = t.A, t.B, t.C, t.X, t.Y
pending, peer_message, peer_obligations, peer_steward = t.pending, t.peer_message, t.peer_obligations, t.peer_steward
rewake = t._program("rewake_for_gate_wake_test", "hooks/dispatch-owner-rewake.py")


class Asked(t.Native, t.Cases):
    def setUp(self):
        super().setUp()
        self.at_work = set()                 # Codex threads in the middle of a turn
        self.native_setup()

    def _app_server(self, path, method, params, **kwargs):
        if method == "thread/turns/list" and params["threadId"] in self.at_work:
            return {"data": [{"id": "turn-now", "status": "inProgress"}]}
        return super()._app_server(path, method, params, **kwargs)

    def asking(self, name, *, holder=A, ask=True):
        """A running team route the runner has the launch's duty for, held by ``holder``; its owner asks the person."""
        meta = self.team(name, transport="headless", execution_surface="registered-headless", launch_claimed="1",
                         launch_started="1", unit="_kernel/owner", managed_sealed_batch_id="batch-" + name,
                         parent_cwd=str(self.root / "worktree"))
        peer_obligations.retain_registered_completion(self.jobs, meta["attempt_id"], A)
        if holder != A:
            self.assertEqual(self.hand(holder, "rt-" + name)[0], 0)
        return self.asks_again(meta) if ask else meta

    def asks_again(self, meta, round_=1):
        """The route's gate goes up; ``meta`` with the name of this question's record."""
        return dict(meta, delivery_id=Path(self.asks_person(meta, round_)["delivery"]).stem)

    def answers(self, meta, decision="revise"):
        """The person answers it."""
        self.supervise("release", "--decision", decision, "--gate", "frame-review", "--route", meta["owner_route_file"],
                       "--jobs", self.jobs)

    def ends_question(self, meta, how):
        """``closed``: its route closes while the owner still runs; ``cancelled``: that close stopped the owner too."""
        if how == "answered":
            self.answers(meta)
        if how in ("closed", "cancelled"):
            route = Path(meta["owner_route_file"])
            route.with_name(route.stem + ".outcome.json").write_text(json.dumps(
                {"route_id": meta["route_id"], "route_hash": meta["owner_route_hash"], "terminal_gate_proven": False}))
        if how in ("ended", "cancelled"):
            self.finish(meta["attempt_id"], "done" if how == "ended" else how)

    def sent(self, meta):
        """The windows the runner sent this question to, one entry per message."""
        rows = [json.loads(path.read_text()) for path in (self.root / "peer-state").rglob("*.json") if path.parent.name == "pending"]
        return [row["to"]["session_id"] for row in rows if (row.get("dispatch_notice") or {}).get("delivery_id") == meta["delivery_id"]]


    def windows(self):
        """The runner's messages as they are kept, by the window each is for."""
        rows = [json.loads(path.read_text()) for path in (self.root / "peer-state").rglob("*.json") if path.parent.name == "pending"]
        return [row for row in rows if row.get("dispatch_notice")]

    def reads(self, sid):
        """``sid`` takes the runner's messages for it: its prompt hook receives each one."""
        if self.sessions[sid] == "codex":
            self.codex_reads(sid)
        for row in self.windows():
            if row["to"]["session_id"] == sid and row["state"] != "received":
                self.assertEqual(peer_message.receive_peer_message(
                    peer_message.pasted_text(row, strict=True), {"harness": self.sessions[sid], "session_id": sid}), 0)

    def rounds(self, meta, count=3, **window):
        """The runner passes again and again, each time after every lease has ended."""
        for _round in range(count):
            self.lease_ends()
            self.runner_sends(meta, **window)
        return self.sent(meta)

    def arm(self, meta, sid=A):
        """The launch's own wait hook starts watching: a live process, this one."""
        launch = rewake.Launch(meta["attempt_id"], self.jobs, sid)
        return launch, rewake.claim_arm(self.jobs, meta["attempt_id"], sid, fresh=True)

    def hook_tells(self, armed):
        """That hook sees the gate, wakes its session with it and ends. What the session is woken with."""
        launch, claim = armed
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rewake._announce_gate(launch, claim, {}), 2)
        self.hook_ends(claim)
        return err.getvalue()

    def hook_ends(self, claim):
        arm = json.loads(claim.path.read_text())
        claim.path.write_text(json.dumps(dict(arm, holder=["999999999", *arm["holder"][1:]])))

    def courier_watch(self, meta):
        """The Codex courier of the launch, and its watch for notices."""
        import dispatch_batch_obligations as couriers
        args = argparse.Namespace(jobs=self.jobs, attempt_id=[meta["attempt_id"]], sealed_batch_id=meta["managed_sealed_batch_id"],
                                  parent_attempt_id=None, parent_session_id=A)
        duty, _record = couriers.create(args)
        watch = t.codex_completion.NoticeWatcher(argparse.Namespace(
            **vars(args), interval=0.05, queue_socket=self.socket, control_socket=None), {meta["attempt_id"]}, {"epoch": 1})

        def look():
            for record, storage in watch._candidate_paths():
                watch._one(record, storage_key=storage)
        return look, lambda: couriers.update(self.jobs, duty, state="complete")


class Gates(Asked):
    def test_a_resting_holder_is_woken_once(self):
        for to in (A, B, X, Y):
            with self.subTest(holder=self.sessions[to], launched_it=to == A):
                meta = self.asking("rest-" + to, holder=to)
                self.runner_sends(meta)
                self.assertEqual(self.sent(meta), [to])
                self.assertEqual(self.rounds(meta), [to], "its message is on the way")
                self.reads(to)
                self.assertEqual(self.kept(meta), "acked")
                self.assertEqual([self.next(sid) for sid in {A, to}], [""] * len({A, to}), "its mailbox does not show it again")
                self.assertEqual(self.rounds(meta), [to])

    def test_a_window_that_reads_its_mailbox_first(self):
        """Before the runner's pass, or with its message not yet taken by the window: the question is shown once.
        (A resting Codex thread takes what enters its queue at once, and one at work is sent nothing.)"""
        for to in (A, B, X, Y):
            for sent in (False, True) if self.sessions[to] != "codex" else (False,):
                with self.subTest(holder=self.sessions[to], launched_it=to == A, sent=sent):
                    meta = self.asking("first-%s-%s" % (to, sent), holder=to)
                    if sent:
                        self.runner_sends(meta)
                    self.lease_ends()
                    self.assertIn(meta["delivery_id"], self.next(to))
                    self.assertEqual((self.next(to), self.kept(meta)), ("", "acked"))
                    self.assertEqual(self.rounds(meta), [to] * sent)
                    for row in self.windows():
                        if row["dispatch_notice"]["delivery_id"] == meta["delivery_id"]:
                            self.assertTrue(peer_message._registered_delivery_settled(row), "what was on the way is dropped")

    def test_a_window_at_work_keeps_its_question_for_its_own_turn(self):
        """A Claude window that works or holds a draft and a Codex thread in a turn are sent nothing, and no claim keeps
        the question from their own next input. At rest again they are woken, unless it was answered meanwhile."""
        for to in (A, B, X, Y):
            harness = self.sessions[to]
            for case, window in {"turn": {"state": "busy"}, "draft": {"empty": False}}.items():
                if harness == "opencode" or (harness, case) == ("codex", "draft"):
                    continue
                for then in ("reads", "rests", "answered"):
                    with self.subTest(holder=harness, launched_it=to == A, case=case, then=then):
                        meta = self.asking("work-%s-%s-%s" % (to, case, then), holder=to)
                        self.at_work = {to}
                        self.assertEqual((self.rounds(meta, **window), self.kept(meta)), ([], "pending"))
                        if then == "reads":
                            self.assertIn(meta["delivery_id"], self.next(to))
                        elif then == "answered":
                            self.answers(meta)
                        self.at_work = set()
                        self.assertEqual(self.rounds(meta), [to] * (then == "rests"))

    def test_a_question_a_window_at_work_could_not_take_is_due_again_at_once(self):
        """The runner's next pass comes for it as soon as before, however long it may rest otherwise (12-30)."""
        from peer_read_context import PeerReadContext
        consumer = peer_steward._resume_registered_obligation
        for to in (A, X):
            if self.sessions[to] == "opencode":
                continue    # its plugin takes a question whatever its window does
            meta = self.asking("due-" + to, holder=to)
            for at_work in (True, False):
                with self.subTest(holder=self.sessions[to], at_work=at_work):
                    self.at_work = {to} if at_work else set()
                    said, retry = [], {}

                    def one_pass(duty, store):
                        with mock.patch.object(peer_steward, "_pass_native_sessions", return_value=[
                                {"harness": self.sessions[to], "sid": to}]), \
                             mock.patch.object(peer_steward, "_resume_registered_obligation", side_effect=lambda *a, **k: (
                                 said.append(consumer(*a, **k)) or said[-1])):
                            peer_steward._reconcile_obligations(
                                store, [duty], read_context=PeerReadContext(registry_append_only=True), retry_state=retry)

                    with mock.patch.object(peer_steward, "_resume_registered_obligation", side_effect=one_pass):
                        self.lease_ends()
                        self.runner_sends(meta, **({"state": "busy"} if at_work else {}))
                    held = [wait[1] for wait in retry.values() if wait[0] is None]
                    self.assertEqual((set(said), len(held)),
                                     ({peer_steward._HELD_HERE}, len(said)) if at_work else ({None}, 0))
                    self.assertTrue(all(due <= peer_steward.time.monotonic() for due in held))

    def test_a_question_the_launchs_own_carrier_told(self):
        """The hook, the courier or the plugin told it and is gone, and nothing has acknowledged it. What that window has
        read goes to nobody again, whoever holds the route by then. What it has not is the holder's, once; only a
        question the courier put into a Codex queue stays there, for that window to read."""
        for to in (A, B, X, Y):
            for read in (True, False):
                with self.subTest(then_held_by=self.sessions[to], launched_it=to == A, read=read):
                    self.queue.clear()
                    name = "told-%s-%s" % (to, read)
                    meta = self.asking(name, ask=False)
                    if self.harness == "claude":
                        armed = self.arm(meta)
                        meta = self.asks_again(meta)
                        text = self.hook_tells(armed)
                    elif self.harness == "codex":
                        look, ends = self.courier_watch(meta)
                        meta = self.asks_again(meta)
                        look()
                        ends()
                        self.assertEqual(len(self.queue[A]), 1)
                    else:
                        meta = self.asks_again(meta)
                        text = self.plugin(A)
                    self.assertIn(self.kept(meta), {"sent-ambiguous", "claimed"}, "only the window's own record can say it was read")
                    if read:
                        self.codex_reads(A) if self.harness == "codex" else self.shown(A, text)
                    if to != A:
                        self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    waits = self.harness == "codex" and not read
                    self.assertEqual(self.rounds(meta), [] if read or waits else [to])
                    self.assertEqual(len(self.queue.get(A, ())), int(waits or not read and self.sessions[to] == "codex" and to == A))
                    if read or waits:
                        self.assertFalse([sid for sid in {A, to} if meta["delivery_id"] in self.next(sid)])

    def test_the_runner_leaves_it_to_a_carrier_that_lives(self):
        """The hook still waits, or the courier's own duty is open; that one ends without a word and it is the runner's.
        A courier writes only to Codex threads, so another harness that holds the route is the runner's at once."""
        if self.harness == "opencode":
            self.skipTest("OpenCode has no carrier process of its own")
        for to in (A, B, X, Y):
            with self.subTest(holder=self.sessions[to], launched_it=to == A):
                meta = self.asking("alive-" + to, ask=False)
                if self.harness == "claude":
                    armed = self.arm(meta)
                    ends = lambda: self.hook_ends(armed[1])  # noqa: E731
                else:
                    _look, ends = self.courier_watch(meta)
                if to != A:
                    self.assertEqual(self.hand(to, "rt-alive-" + to)[0], 0)
                meta = self.asks_again(meta)
                if self.harness == "claude" or self.sessions[to] == "codex":
                    self.assertEqual((self.rounds(meta), self.kept(meta)), ([], "pending"))
                    ends()
                self.assertEqual(self.rounds(meta), [to])

    def test_a_question_that_is_over_is_not_sent(self):
        for to in (A, B, X, Y):
            for over in ("answered", "ended", "closed", "cancelled"):
                with self.subTest(holder=self.sessions[to], launched_it=to == A, over=over):
                    name = "over-%s-%s" % (to, over)
                    meta = self.asking(name, holder=to)
                    self.ends_question(meta, over)
                    self.assertEqual(self.rounds(meta), [])

    def test_a_question_that_is_over_leaves_the_message_not_yet_taken(self):
        """The runner sent it and the window has not taken it up (OpenCode at work, a Claude window that began to work
        just then) when it is answered, its route closes or its work is cancelled: the window never gets it."""
        for to in (A, B, X, Y):
            if self.sessions[to] == "codex":
                continue                     # sent at rest only, and taken at once
            for over in ("answered", "closed", "cancelled"):
                with self.subTest(holder=self.sessions[to], launched_it=to == A, over=over):
                    meta = self.asking("late-%s-%s" % (to, over), holder=to)
                    self.runner_sends(meta)
                    row = next(row for row in self.windows() if row["dispatch_notice"]["delivery_id"] == meta["delivery_id"])
                    self.assertFalse(peer_message._registered_delivery_settled(row))
                    self.ends_question(meta, over)
                    self.assertTrue(peer_message._registered_delivery_settled(row))
                    self.assertNotIn(row["ref"], [kept["ref"] for kept in peer_message.pending_messages(
                        {"harness": self.sessions[to], "session_id": to})])
                    self.assertEqual((self.rounds(meta), self.next(to)), ([to], ""))

    def test_a_second_question_goes_once_of_its_own(self):
        for to in (A, B, X, Y):
            for read in (True, False):
                with self.subTest(holder=self.sessions[to], launched_it=to == A, read=read):
                    first = self.asking("twice-%s-%s" % (to, read), holder=to)
                    self.runner_sends(first)
                    if read:
                        self.reads(to)
                    self.answers(first)
                    second = self.asks_again(first, 2)
                    self.assertNotEqual(first["delivery_id"], second["delivery_id"])
                    self.assertEqual((self.rounds(second), self.sent(first)), ([to], [to]))
                    self.reads(to)
                    self.assertEqual((self.kept(second), self.rounds(second), self.sent(first)), ("acked", [to], [to]))

    def test_the_end_of_the_work_still_goes_after_its_question(self):
        for to in (A, B, X, Y):
            with self.subTest(holder=self.sessions[to], launched_it=to == A):
                asked = self.asking("then-" + to, holder=to)
                self.runner_sends(asked)
                self.reads(to)
                self.answers(asked)
                done = dict(asked, delivery_id="delivery-" + asked["attempt_id"])
                self.ends(done)
                self.assertEqual((self.rounds(done), self.sent(asked)), ([to], [to]))

    def test_a_question_handed_on_after_the_runner_told_it(self):
        """A -> X -> C: read in X, C is not asked again; still unread there, it reaches C alone."""
        for x in (B, X, Y):
            for read in (True, False):
                with self.subTest(over=self.sessions[x], read=read):
                    name = "onward-%s-%s" % (x, read)
                    meta = self.asking(name, holder=x)
                    self.runner_sends(meta)
                    self.assertEqual(self.sent(meta), [x])
                    if read:
                        self.reads(x)
                    self.assertEqual(self.hand(C, "rt-" + name, who=x)[0], 0)
                    self.assertCountEqual(self.rounds(meta), [x] if read else [x, C])
                    if not read:
                        self.assertEqual(self.queue.get(x, []), [])
                        self.reads(C)
                        self.assertEqual((self.kept(meta), self.next(x), self.next(C)), ("acked", "", ""))

    def test_an_unreadable_native_record_does_not_keep_it_back(self):
        meta = self.asking("dark", holder=X)
        pending.claim(self.jobs.parent, A, meta["delivery_id"], claim_owner="hook", lease_seconds=30.0, jobs=self.jobs)
        pending.mark_sent_ambiguous(self.jobs.parent, A, meta["delivery_id"], claim_owner="hook")
        with mock.patch.object(peer_steward, "_has_completion", side_effect=OSError("store")):
            self.assertEqual(self.rounds(meta), [X])

    def test_another_notice_of_the_running_work_does_not_hold_the_question(self):
        """One the runner has no way to send for a running row, left open under any delivery id."""
        import dispatch_supervision as supervision
        for reason in ("process-unverifiable", "no-progress"):
            with self.subTest(reason=reason):
                meta = self.asking("beside-" + reason)
                with mock.patch.object(peer_obligations, "retain_registered_notice"), \
                        mock.patch.object(supervision, "notice_is_current", return_value=True):
                    self.assertEqual(len(supervision.materialize(self.jobs, {meta["attempt_id"]}, reason=reason)), 1)
                    self.assertEqual(self.rounds(meta), [A])


def load_tests(_loader, _tests, _pattern):
    suite = unittest.TestSuite()
    for harness in ("claude", "codex", "opencode"):
        case = type(harness.capitalize(), (Gates, unittest.TestCase), {"harness": harness})
        suite.addTests(case(name) for name in vars(Gates) if name.startswith("test_"))
    return suite


if __name__ == "__main__":
    unittest.main()
