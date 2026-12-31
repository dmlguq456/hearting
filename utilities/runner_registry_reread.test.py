#!/usr/bin/env python3
"""A runner round reads only what was appended to the registry since the last one."""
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
        cache.clear_cache()
        cache.reset_metrics()
        self.addCleanup(cache.clear_cache)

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
                mock.patch.object(steward, "_external_obligation_snapshot", return_value={"batches": {}}),
                mock.patch.object(steward, "_reconcile_external_obligations"),
                mock.patch.object(steward, "_external_obligation_signature", return_value=("fixture",)),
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

if __name__ == "__main__":
    unittest.main()
