#!/usr/bin/env python3
"""Repository cutover, lineage and transaction tests in an isolated runner."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
              "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import errno
import hashlib
import importlib.util
import io
import multiprocessing
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "selection_fixture", Path(__file__).with_name("steward_selection_save.test.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
pm, ps, fs = fixture.pm, fixture.ps, fixture.fs
from steward_assignments import grant_lock  # noqa: E402


class AssignmentTest(fixture.SelectionFixture):
    def fork(self, action):
        context = multiprocessing.get_context("fork")
        incoming, outgoing = context.Pipe(duplex=False)

        def child():
            incoming.close()
            with outgoing:
                outgoing.send(action())

        process = context.Process(target=child)
        process.start()
        outgoing.close()
        self.addCleanup(incoming.close)
        self.addCleanup(self.stop, process)
        return process, incoming

    def stop(self, process):
        if process.is_alive():
            process.terminate()
        process.join(5)
        self.assertFalse(process.is_alive())

    def receive(self, process, incoming):
        self.assertTrue(incoming.poll(12), "child did not return")
        result = incoming.recv()
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        return result

    def test_only_explicit_save_switches_one_repository(self):
        a, b = self.add("alpha-task", cwd=self.linked), self.add("beta-task", cwd=self.other)
        self.add("alpha-stew")
        self.add("beta-stew", cwd=self.other)
        with mock.patch.object(ps, "_record"), mock.patch.object(
                ps, "_current_session_identity", return_value=("alpha-stew", "claude")):
            ps._mark_started(SimpleNamespace(kind="claude", name="alpha-task", pane="test:p1",
                                             cwd=str(self.linked)), "alpha-task", "native")
        ps._mark_observed("claude", "beta-task", "beta-task", from_identity=("beta-stew", "claude"),
                          target_cwd=str(self.other), steward_seat=None)
        self.assertEqual(self.targets("alpha-stew"), [("claude", "alpha-task")])
        self.assertEqual(self.observed("beta-stew"), [("claude", "beta-task")])
        self.assertTrue(self.enriched()["alpha-stew"].steward)
        self.assertEqual(self.peers(self.enriched())["alpha-task"]["supervisors"], [["ew", "claude"]])
        self.assertEqual(fs.repo_supervision(cwd=str(self.linked), agents=())["counted"], 1)
        self.assertEqual(pm.steward_candidates("claude", "alpha-stew")["current"][0]["session_id"], a["session_id"])
        self.assertEqual(pm.release_steward("claude", "beta-stew")["status"], "released")
        self.evidence("beta-stew", b)
        self.assertFalse(self.assignment().path.exists())
        for malformed in (None, {}, [{"session_id": "alpha-task"}], [{"harness": "claude"}]):
            self.assertEqual(pm.save_steward_selection("claude", "alpha-stew", malformed)["reason"],
                             "invalid-target")
        self.assertFalse(self.assignment().path.exists())
        marker = pm.steward_marker_path("claude", "alpha-stew")
        before = marker.read_bytes()
        self.assertTrue(self.save("alpha-stew", [a])["ok"])
        self.assertEqual(set(self.assignment().repositories), {fs._repository_key(str(self.primary))})
        self.evidence("beta-stew", b, source="start")
        self.assertEqual(self.observed("beta-stew"), [("claude", "beta-task")])
        self.assertEqual(marker.read_bytes(), before)
        self.assertEqual(self.targets("alpha-stew"), [("claude", "alpha-task")])

    def test_save_rechecks_both_scope_and_panel_binding(self):
        x = self.add("target-x")
        row = self.rows[-1]
        self.add("owner-a")
        with self.view_then(lambda _: setattr(row, "cwd", str(self.other))):
            result = self.save("owner-a", [x])
        self.assertEqual(result["skipped"], [dict(x, reason="other-repository")])
        self.assertFalse(self.assignment().roles["claude:owner-a"]["empty"])
        row.cwd = str(self.primary)

        import session_shell
        binding = {"harness": "claude", "sid": "owner-a", "host_pid": os.getppid()}
        with (mock.patch.object(session_shell, "_peer_message", return_value=pm),
              mock.patch.object(session_shell, "valid_binding", side_effect=[True, False])):
            before = self.assignment().path.read_bytes()
            rejected = session_shell._backend_operation({"op": "steward-save", "binding": binding, "targets": [x]})
            self.assertEqual(rejected["status"], "unavailable")
            self.assertEqual(self.assignment().path.read_bytes(), before)
        with (mock.patch.object(session_shell, "_peer_message", return_value=pm),
              mock.patch.object(session_shell, "valid_binding", return_value=True)):
            self.assertTrue(session_shell._backend_operation(
                {"op": "steward-save", "binding": binding, "targets": [x]})["ok"])
        row.cwd = str(self.other)
        self.assertEqual(self.observed("owner-a"), [("claude", "target-x")])
        self.assertEqual(self.targets("owner-a"), [("claude", "target-x")])

    def test_takeover_survives_missing_registry_and_successor_release(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        x = self.add("target-x")
        self.add("owner-a")
        self.add("owner-b")
        self.evidence("owner-a", x, source="start")
        self.assertTrue(self.save("owner-b", [x])["ok"])
        self.evidence("owner-b", x)
        self.rows = [row for row in self.rows if row.session_id != "owner-b"]
        self.assertEqual(self.observed("owner-b"), [("claude", "target-x")])
        self.assertEqual(self.peers(self.enriched())["target-x"]["supervisors"], [[self.tags["owner-b"], "claude"]])
        self.assertEqual(self.enriched()["target-x"].steward_parents[0]["session_id"], "owner-b")
        seat = tidy.Seat("pane", "assignee-clear", pane="test:clear", harness="claude")
        with tidy.seat_lock(seat.key):
            tidy.record_event(seat, "claude", "owner-b", "start", source="startup", now=100)
            tidy.record_event(seat, "claude", "owner-c", "start", source="clear", now=200)
            handover.record_steward_succession(seat, "claude", "owner-c", "start", "clear", 200)
        self.add("owner-c")
        pm._write_steward_lifetime("claude", "owner-b", ended="late-end")
        self.assertEqual(self.observed("owner-c"), [("claude", "target-x")])
        self.assertEqual(pm.release_steward("claude", "owner-c")["removed"], [x])
        self.assertEqual(self.targets("owner-a"), [])
        self.assertTrue(self.enriched()["owner-a"].steward)
        self.assertIsNone(self.enriched()["target-x"].steward_parents)

    def test_reverse_wait_keeps_the_launchers_assignment(self):
        owner = self.add("launcher")
        child = self.add("launched")
        self.assertTrue(self.save("launcher", [])["ok"])
        self.evidence("launcher", child, source="start")
        ps._mark_observed("claude", "launcher", "launcher", from_identity=("launched", "claude"),
                          steward_seat=None, target_cwd=str(self.primary))
        self.assertEqual(self.targets("launcher"), [("claude", "launched")])
        self.assertFalse(self.enriched()["launched"].steward)
        self.assertEqual(self.save("launcher", [owner])["skipped"], [dict(owner, reason="self")])

    def test_two_processes_serialize_first_save_and_match_its_retry(self):
        x = self.add("target-x")
        self.add("owner-a")
        context = multiprocessing.get_context("fork")
        ready, resume = context.Event(), context.Event()

        def save_from_other_dispatch():
            os.environ["AGENT_DISPATCH_JOBS"] = str(self.base / "other-runtime" / "jobs.log")

            def pause(_):
                ready.set()
                if not resume.wait(10):
                    raise TimeoutError("no release")

            with self.view_then(pause):
                return self.save("owner-a", [x])

        proc, result = self.fork(save_from_other_dispatch)
        self.assertTrue(ready.wait(10))
        first = self.save("owner-a", [x])
        path = self.assignment().path
        self.assertEqual(self.assignment().sequence, 1)
        stamp = path.stat().st_mtime_ns
        resume.set()
        self.assertEqual(self.receive(proc, result), first)
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        self.assertFalse((self.base / "other-runtime" / "peer-steward").exists())

    def test_overlap_replaces_saves_and_keeps_only_fresh_observations(self):
        x, y, z = [self.add("target-" + letter) for letter in "xyz"]
        self.add("owner-a")
        self.save("owner-a", [x])
        context = multiprocessing.get_context("fork")
        ready, resume, waiting_for_lock = context.Event(), context.Event(), context.Event()

        def save_later():
            lock = pm._steward_grant_lock

            @contextmanager
            def child_lock(*args, **kwargs):
                waiting_for_lock.set()
                with lock(*args, **kwargs):
                    yield

            def pause(_):
                ready.set()
                if not resume.wait(10):
                    raise TimeoutError("no release")

            with self.view_then(pause), mock.patch.object(pm, "_steward_grant_lock", side_effect=child_lock):
                return self.save("owner-a", [x])

        proc, outcome = self.fork(save_later)
        self.assertTrue(ready.wait(10))
        self.assertTrue(self.save("owner-a", [y])["ok"])
        root = pm.peer_state_root()
        with grant_lock(root):
            resume.set()
            self.assertTrue(waiting_for_lock.wait(10))
            self.assertFalse(outcome.poll(0.3))
            # The parent already holds the same lock the child's save is waiting on.
            with mock.patch.object(pm, "_steward_grant_lock", side_effect=lambda **_: nullcontext()):
                self.evidence("owner-a", z, source="start", ts=fixture.OLD)
            self.assertEqual(self.targets("owner-a"), [("claude", "target-y"), ("claude", "target-z")])
        last = self.receive(proc, outcome)
        self.assertEqual([t["session_id"] for t in last["added"]], ["target-x"])
        self.assertEqual([t["session_id"] for t in last["removed"]], ["target-y"])
        self.assertEqual(self.targets("owner-a"), [("claude", "target-x"), ("claude", "target-z")])

    def test_kill_before_and_after_replace_and_recover_duty(self):
        import peer_obligations
        x, y = [self.add("target-" + letter) for letter in "xy"]
        self.add("owner-a")
        self.assertTrue(self.save("owner-a", [x])["ok"])
        path = self.assignment().path
        original = hashlib.sha256(path.read_bytes()).hexdigest()
        context = multiprocessing.get_context("fork")
        replace = os.replace

        for after in (False, True):
            with self.subTest(after=after):
                paused, release = context.Event(), context.Event()

                def put(source, destination):
                    if Path(destination) != path:
                        return replace(source, destination)
                    if after:
                        replace(source, destination)
                    paused.set()
                    if not release.wait(10):
                        raise TimeoutError("replace was never completed")
                    if not after:
                        replace(source, destination)

                def save():
                    with mock.patch("dispatch_recipient_inbox.os.replace", side_effect=put):
                        return self.save("owner-a", [y])

                process, _ = self.fork(save)
                self.assertTrue(paused.wait(10))
                expected = [("claude", "target-y" if after else "target-x")]
                self.assertEqual(self.targets("owner-a"), expected)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest() == original, not after)
                self.stop(process)

        self.assertEqual(self.targets("owner-a"), [("claude", "target-y")])
        committed = path.read_bytes()
        st = peer_obligations.ObligationStore(pm.peer_state_root())
        check = fixture._real_check()
        duty_id = check.duty_id("claude", "owner-a")
        self.assertIsNone(st.get(duty_id))
        with mock.patch.object(check, "_ensure_runner"):
            check.reconcile_assignment_generation(st, None)
        self.assertIsNotNone(st.get(duty_id))
        self.assertTrue(self.save("owner-a", [y])["ok"])
        self.assertEqual(path.read_bytes(), committed)
        self.assertTrue(any(name == "register" for name, _, _ in self.check.calls))

    def test_permission_and_corrupt_file_keep_prior_generation(self):
        x, y = [self.add("target-" + letter) for letter in "xy"]
        self.add("owner-a")
        self.save("owner-a", [x])
        path = self.assignment().path
        original = path.read_bytes()
        with mock.patch("dispatch_recipient_inbox.os.replace", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertEqual(self.save("owner-a", [y])["status"], "unavailable")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.targets("owner-a"), [("claude", "target-x")])
        path.write_text("{partial", encoding="utf-8")
        self.assertEqual(self.save("owner-a", [y])["status"], "unavailable")
        self.assertEqual(path.read_text(encoding="utf-8"), "{partial")

    def test_late_native_binding_preserves_an_exact_assignment_or_removal(self):
        import pane_ownership
        import peer_address
        self.add("owner-a")
        self.add("owner-b")
        self.save("owner-a", [])

        def start(pid, suffix):
            target = dict(harness="codex", name="same-name", pane="a:" + suffix, server="fixture",
                          namespace="/tmp/fixture.sock", start_process=[pid, str(pid * 2)])
            result = pm.grant_steward("claude", "owner-a", target, "start", fixture.OLD, source="start",
                                      target_cwd=str(self.primary), steward_seat=None)
            self.assertTrue(result["written"], result)

        def bind(pid, target):
            with (mock.patch.object(peer_address, "pane_sessions", return_value=[
                    dict(pid=pid, harness="codex", sid=target["session_id"])]),
                  mock.patch.object(pane_ownership, "_process", return_value=[0, 0, 0, 0, 0, pid * 2])):
                pm.reconcile_assignment_addresses()

        start(101, "a")
        x = self.add("target-x", "codex")
        self.assertEqual(self.targets("owner-a"), [])
        self.assertEqual(len(self.assignment().entries("claude:owner-a", unresolved=True)), 1)
        bind(101, x)
        self.assertEqual(self.targets("owner-a"), [("codex", "target-x")])
        start(102, "b")
        y = self.add("target-y", "codex")
        self.assertTrue(self.save("owner-b", [y])["ok"])
        bind(102, y)
        self.assertEqual(self.targets("owner-b"), [("codex", "target-y")])
        start(103, "c")
        z = self.add("target-z", "codex")
        self.assertTrue(self.save("owner-b", [z])["ok"])
        self.assertTrue(self.save("owner-b", [])["ok"])
        bind(103, z)
        self.assertEqual(self.targets("owner-a"), [("codex", "target-x")])
        self.assertEqual(self.targets("owner-b"), [])
        start(104, "d")
        self.assertTrue(self.save("owner-a", [])["ok"])
        bind(104, self.add("target-w", "codex"))
        self.assertEqual(self.targets("owner-a"), [])

    def test_clear_from_native_start_reservation_and_first_prompt(self):
        import session_tidy as tidy
        import session_tidy_clear as clear

        for harness, event, source in (("claude", "start", "clear"), ("codex", "start", "resume"),
                                       ("opencode", "prompt", "")):
            with self.subTest(harness=harness):
                owner = f"{harness}-owner"
                seat = tidy.Seat("pane", f"seat-{harness}", pane=f"p:{harness}", harness=harness)
                self.add(owner, harness)
                target = self.add(harness + "-target")
                self.assertTrue(self.save(owner, [target], harness=harness)["ok"])
                with (mock.patch.object(tidy, "resolve_seat", return_value=seat),
                      mock.patch("session_shell.lifecycle"), mock.patch("session_tidy_runner.reconcile_queued"),
                      mock.patch("session_tidy_runner.reconcile_reservation_queue"),
                      mock.patch.object(tidy, "emit_idle_notice")):
                    now = time.time()
                    tidy.run_hook(harness, "start", owner, source="startup", cwd=str(self.primary),
                                  now=now, render_context=False)
                    for i in range(3):
                        successor = f"{harness}-next-{i}"
                        self.add(successor, harness)
                        booking = dict(harness=harness, sid=owner, new_session=successor,
                                       observed=dict(harness=harness, sid=successor))
                        with mock.patch.object(clear, "read_reservation", return_value=booking if harness == "codex" else None):
                            tidy.run_hook(harness, event, successor, source=source, cwd=str(self.primary),
                                          now=now + (i + 1) * 100, render_context=False)
                        self.assertEqual(self.targets(successor, harness), [("claude", target["session_id"])])
                        self.assertEqual(self.targets(owner, harness), [])
                        owner = successor
                    fork = f"{harness}-fork"
                    self.add(fork, harness)
                    tidy.run_hook(harness, "start", fork, source="fork", cwd=str(self.primary),
                                  now=now + 400, render_context=False)
                    self.assertEqual(self.targets(owner, harness), [("claude", target["session_id"])])
                    self.assertEqual(self.targets(fork, harness), [])
                self.assertEqual(pm.release_steward(harness, owner)["status"], "released")
                self.assertFalse(self.assignment().project())

    def test_empty_intent_waits_quietly_but_confirmed_last_target_end_notifies(self):
        import peer_obligations
        x = self.add("target-x")
        self.add("owner-a")
        self.save("owner-a", [])
        check = fixture._real_check()
        store = peer_obligations.ObligationStore(pm.peer_state_root())
        duty = check.register("claude", "owner-a", store=store, now=100, ensure_runner=False)
        observation = duty["observation"]
        with (mock.patch.object(check, "_human_wait_open", return_value=False),
              mock.patch.object(check, "_open_work", return_value=([], [])),
              mock.patch.object(check, "_observe_lab", return_value={}),
              mock.patch.object(check, "_registry_view", return_value=None),
              mock.patch("session_notice.notify", return_value={"state": "pending"}) as notify):
            check._due(duty, store, observation, "claude", "owner-a", 10000)
            self.assertEqual(notify.call_count, 0)
            self.evidence("owner-a", x)
            self.unknown.add("target-x")
            self.assertEqual(self.targets("owner-a"), [("claude", "target-x")])
            pm._write_steward_lifetime("claude", "target-x", ended="session-ended")
            self.rows = [r for r in self.rows if r.session_id != "target-x"]
            self.assertEqual(self.targets("owner-a"), [])
            check._due(duty, store, observation, "claude", "owner-a", 10100)
            self.assertEqual(notify.call_count, 1)
            self.assertEqual(notify.call_args.kwargs["required_action"], "release-if-idle")


if __name__ == "__main__":
    unittest.main()
