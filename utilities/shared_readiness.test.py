#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import os
import select
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import shared_readiness as READINESS  # noqa: E402
from dispatch_contract import process_start_ticks  # noqa: E402


class SharedReadinessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "peer-steward" / "obligations").mkdir(parents=True)
        self.start = str(process_start_ticks(os.getpid()))
        self.identity = READINESS.attempt_identity(
            self.root / "jobs.log", "att-one", parent="parent", slug="worker",
            consumer_pid=os.getpid(), consumer_start=self.start,
            request_token="test-request")
        READINESS.publish_runner_incarnation(
            self.root / "peer-steward" / "obligations", os.getpid(), self.start,
            "runner-test")

    def projection(self, *, result=None, now=None, producer_pid=None, producer_start=None):
        pid = os.getpid() if producer_pid is None else producer_pid
        start = self.start if producer_start is None else producer_start
        return READINESS.make_projection(
            self.identity, result or {"state": "ready", "children": []},
            producer_pid=pid, producer_start=start, incarnation="runner-test",
            generation=[1, 2, 3], now=now)

    def test_request_identity_separates_consumer_and_attempt_selection(self):
        other_consumer = READINESS.attempt_identity(
            self.root / "jobs.log", "att-one", parent="parent", slug="worker",
            consumer_pid=os.getpid(), consumer_start=self.start,
            request_token="other-request")
        other_attempt = READINESS.attempt_identity(
            self.root / "jobs.log", "att-two", consumer_pid=os.getpid(),
            consumer_start=self.start, request_token="test-request")
        self.assertNotEqual(READINESS.duty_id(self.identity), READINESS.duty_id(other_consumer))
        self.assertNotEqual(READINESS.duty_id(self.identity), READINESS.duty_id(other_attempt))

    def test_projection_is_small_and_requires_exact_fresh_live_bindings(self):
        value = self.projection(result={
            "state": "pending", "children": [{"attempt_id": "att-one", "readiness": "pending",
                "status": "running", "metadata": {"large": "private row"}}]})
        self.assertTrue(READINESS.projection_is_current(value, self.identity))
        self.assertNotIn("metadata", value["result"]["children"][0])
        self.assertFalse(READINESS.projection_is_current(value, {**self.identity, "request_token": "other"}))
        self.assertFalse(READINESS.projection_is_current(
            value, self.identity, now=value["observed_at"] + READINESS.MAX_AGE_SECONDS + 1))

    def test_runner_wake_is_an_event_on_the_existing_state_root(self):
        root = self.root / "peer-steward" / "obligations"
        before = sorted(os.listdir(root))
        self.assertFalse(READINESS.wake_runner(root))
        self.assertEqual(sorted(os.listdir(root)), before, "no runner: a producer leaves no pipe behind")
        wake_fd = READINESS.open_runner_wake(root)
        self.addCleanup(os.close, wake_fd)
        self.assertTrue(READINESS.wake_runner(root))
        readable, _, _ = select.select([wake_fd], [], [], 0.1)
        self.assertEqual(readable, [wake_fd])
        self.assertEqual(os.read(wake_fd, 4096), b"\0")

    def test_readiness_recovery_does_not_recreate_a_removed_state_root(self):
        state_root = self.root / "removed-state"
        obligations = state_root / "peer-steward" / "obligations"
        (obligations / "readiness-v1").mkdir(parents=True)
        state_root.rename(state_root.with_name("removed-state-held"))

        with self.assertRaises(OSError):
            READINESS.publish_runner_incarnation(obligations, os.getpid(), self.start,
                                                 "old-runner")
        with self.assertRaises(OSError):
            READINESS.open_runner_wake(obligations)
        self.assertFalse(state_root.exists())

    def test_unverifiable_producer_and_oversized_result_never_publish_ready(self):
        bad = self.projection(producer_start="1")
        self.assertFalse(READINESS.projection_is_current(bad, self.identity))
        large = self.projection(result={"state": "ready", "children": [
            {"attempt_id": str(index), "reason": "x" * 100_000} for index in range(20)
        ]})
        self.assertEqual(large["result"]["state"], "unknown")
        self.assertEqual(large["result"]["reason"], "readiness-projection-too-large")

if __name__ == "__main__":
    unittest.main()
