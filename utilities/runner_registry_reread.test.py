#!/usr/bin/env python3
"""Runner watch publication reuses the append-only registry across passes."""
import os
import sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import contextlib
import fcntl
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
spec = importlib.util.spec_from_file_location("runner_registry_reread_steward", ROOT / "utilities/peer-steward.py")
steward = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = steward
spec.loader.exec_module(steward)
import peer_session_fixture  # noqa: E402
peer_session_fixture.notices_in_thread(steward)
import dispatch_registry_cache as cache
from peer_read_context import PeerReadContext


class RunnerRegistryReadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"
        self.row = b"t\topen\t/repo\t/wt\towner\tnote=" + b"x" * 1900 + b"\n"
        with self.jobs.open("wb") as stream:
            for _ in range(12000):
                stream.write(self.row)
        self.watch = {"watch_root": self.root, "watches": (("watch-1", {
            "observer_protocol": 3, "server": "fixture", "initial_state": "working",
            "agent": {"harness": "claude", "session_id": "sid", "pane": "w1:p1",
                      "pid": 101, "pid_start": "1", "pid_namespace": "fixture"},
        }),)}
        self.agent = {"result": {"agent": {"agent": "claude", "agent_status": "working",
            "agent_session": {"value": "sid"}, "pane_id": "w1:p1", "pid": 101,
            "pid_start": "1", "pid_namespace": "fixture"}}}
        cache.clear_cache()
        cache.reset_metrics()
        self.addCleanup(cache.clear_cache)

    def publish(self):
        # This is the runner's watch-publish portion of one actual pass: the
        # native observation and filesystem side effects alone are replaced.
        scope = getattr(steward, "_runner_watch_registry_scope", lambda _snapshot: cache.registry_read_scope())
        with mock.patch.object(steward, "_watch_selected_jobs_path", return_value=self.jobs), \
             mock.patch.object(steward, "native_agent", return_value=self.agent), \
             mock.patch.object(steward, "_read_json", return_value={}), \
             mock.patch.object(steward, "_publish_observation"):
            with scope(self.watch):
                return steward._publish_watch_readiness(
                    SimpleNamespace(root=self.root), self.watch,
                    read_context=PeerReadContext(registry_append_only=True), incarnation="runner")

    def test_runner_pass_reads_only_appended_bytes(self):
        # The runner's discovery observes first; watch publication must not
        # re-read its whole generation merely to pin that same observation.
        PeerReadContext(registry_append_only=True).registry_view(self.jobs)
        for _ in range(3):
            with self.jobs.open("ab") as stream:
                stream.write(self.row)
            before = cache.metrics_snapshot()["bytes_read"]
            PeerReadContext(registry_append_only=True).registry_view(self.jobs)
            self.publish()
            consumed = cache.metrics_snapshot()["bytes_read"] - before
            self.assertEqual(consumed, len(self.row))
        before = cache.metrics_snapshot()["bytes_read"]
        self.publish()
        self.assertEqual(cache.metrics_snapshot()["bytes_read"] - before, 0)

    def test_full_runner_round_reuses_discovery_generation(self):
        class StopAfterRound(Exception):
            pass

        store = steward.peer_obligations.ObligationStore(self.root)
        store.ensure_directory()
        lock_path = store.root / steward.peer_obligations.RUNNER_LOCK_NAME
        PeerReadContext(registry_append_only=True).registry_view(self.jobs)
        append_next = [True]

        def discover(_store, *, read_context):
            if append_next[0]:
                with self.jobs.open("ab") as stream:
                    stream.write(self.row)
            read_context.registry_view(self.jobs)
            return False  # Keep this fixture's runner alive until its bounded wait.

        settlement = mock.Mock()
        settlement.owner_scan_unfinished.return_value = ("fixture",)
        with lock_path.open("w") as lock, contextlib.ExitStack() as stack:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for item in (
                mock.patch.object(steward, "_trust_unchanged_ledgers"),
                mock.patch.object(steward, "_runner_lock_current", return_value=True),
                mock.patch.object(steward, "_runner_readiness_loop"),
                mock.patch.object(steward, "_runner_settlement_context", return_value=settlement),
                mock.patch.object(steward, "_steward_check_module"),
                mock.patch.object(steward, "_discover_session_notice_duties", side_effect=discover),
                mock.patch.object(steward, "_reconcile_obligations"),
                mock.patch.object(steward, "_external_obligation_snapshot", return_value=self.watch),
                mock.patch.object(steward, "_reconcile_external_obligations"),
                mock.patch.object(steward, "_external_obligation_signature", return_value=("fixture",)),
                mock.patch.object(steward, "_runner_readiness_fds", return_value=[]),
                mock.patch.object(steward, "_watch_readiness_pending", return_value=False),
                mock.patch.object(steward, "_watch_selected_jobs_path", return_value=self.jobs),
                mock.patch.object(steward, "native_agent", return_value=self.agent),
                mock.patch.object(steward, "_read_json", return_value={}),
                mock.patch.object(steward, "_publish_observation"),
                mock.patch.object(steward.shared_readiness, "publish_runner_incarnation"),
                mock.patch.object(steward.time, "sleep", side_effect=StopAfterRound),
            ):
                stack.enter_context(item)
            for append in (True, True, False):
                append_next[0] = append
                before = cache.metrics_snapshot()["bytes_read"]
                with self.assertRaises(StopAfterRound):
                    steward.cmd_obligation_runner(SimpleNamespace(
                        state_root=self.root, lock_fd=lock.fileno(), service_current=None))
                consumed = cache.metrics_snapshot()["bytes_read"] - before
                self.assertEqual(consumed, len(self.row) if append else 0)

    def test_replaced_registry_during_publish_is_not_current_authority(self):
        from shared_readiness import registry_generation
        PeerReadContext(registry_append_only=True).registry_view(self.jobs)
        duplicate = os.dup
        duplicates = []

        def pin(fd):
            result = duplicate(fd)
            duplicates.append(result)
            return result

        with mock.patch.object(steward, "_watch_selected_jobs_path", return_value=self.jobs), \
             mock.patch.object(steward.os, "dup", side_effect=pin):
            with steward._runner_watch_registry_scope(self.watch):
                pin_fd = duplicates[-1]
                # The cache can evict the view while the pass still holds it.
                # Its duplicate keeps the inode pinned until the pass ends.
                cache.clear_cache()
                os.fstat(pin_fd)
                replacement = self.root / "new.log"
                replacement.write_bytes(self.row)
                os.replace(replacement, self.jobs)
                pinned = PeerReadContext(registry_append_only=True).registry_view(self.jobs)
                self.assertIsNone(registry_generation(self.jobs, pinned, selected=True))
            with self.assertRaises(OSError):
                os.fstat(pin_fd)
        current = PeerReadContext(registry_append_only=True).registry_view(self.jobs)
        self.assertEqual(current.lines, (self.row.decode().rstrip("\n"),))

    def test_partial_tail_is_still_unknown_without_a_full_reread(self):
        PeerReadContext(registry_append_only=True).registry_view(self.jobs)
        tail = b"incomplete"
        with self.jobs.open("ab") as stream:
            stream.write(tail)
        before = cache.metrics_snapshot()["bytes_read"]
        with mock.patch.object(steward, "_watch_selected_jobs_path", return_value=self.jobs):
            with steward._runner_watch_registry_scope(self.watch):
                view = PeerReadContext(registry_append_only=True).registry_view(self.jobs)
                self.assertEqual(view.completeness_reason, "registry-partial-tail")
        self.assertEqual(cache.metrics_snapshot()["bytes_read"] - before, len(tail))


if __name__ == "__main__":
    unittest.main()
