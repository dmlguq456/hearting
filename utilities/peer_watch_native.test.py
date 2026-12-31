#!/usr/bin/env python3
"""Native reads of one window: a wait needs no Herdr, and only exact process birth says a session ended."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import importlib.util
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import peer_address  # noqa: E402
import terminal_surface  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("peer_watch_native_steward", ROOT / "utilities" / "peer-steward.py")
peer_steward = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(peer_steward)


class NativeWatchTest(unittest.TestCase):
    def setUp(self):
        self.pid = os.getpid()
        from dispatch_contract import process_start_ticks
        self.pid_start = process_start_ticks(self.pid)
        self.pid_namespace = os.readlink(f"/proc/{self.pid}/ns/pid")

    def native_payload(self, state, **overrides):
        agent = {"agent": "claude", "agent_status": state,
                 "agent_session": {"value": "sid-native"}, "name": "native",
                 "pane_id": "w1:p9", "pid": self.pid, "pid_start": self.pid_start,
                 "pid_namespace": self.pid_namespace}
        agent.update(overrides)
        return {"result": {"type": "agent_info", "agent": agent}}

    def test_cmd_wait_resolves_and_waits_without_herdr(self):
        identity = {"harness": "claude", "session_id": "sid-native", "pane": "w1:p9"}
        result = self.native_payload("idle")
        args = SimpleNamespace(target="claude:sid-native", ref=[], until=["idle"], timeout=50)
        output = []
        with mock.patch.object(peer_address, "resolve", return_value=(identity, None)), \
             mock.patch.object(terminal_surface, "wait_native", return_value=result) as wait, \
             mock.patch.object(peer_steward, "_record"), \
             mock.patch.object(peer_steward, "_mark_observed"), \
             mock.patch.object(peer_steward, "_run_herdr_wait", side_effect=AssertionError("Herdr wait")), \
             mock.patch.object(peer_steward, "_resolve_target", side_effect=AssertionError("Herdr get")), \
             mock.patch.object(peer_steward, "_herdr_missing", side_effect=AssertionError("Herdr probe")), \
             contextlib.redirect_stdout(_ListWriter(output)):
            self.assertEqual(peer_steward.cmd_wait(args), 0)
        wait.assert_called_once_with("claude", "sid-native", ["idle"], 50,
                                     pane="w1:p9", server="default")
        self.assertIn("state=idle", "".join(output))

    def test_exact_process_birth_distinguishes_dead_live_and_namespace_unknown(self):
        from dispatch_contract import process_start_ticks
        import peer_steward_native
        start=process_start_ticks(os.getpid())
        namespace=os.readlink(f"/proc/{os.getpid()}/ns/pid")
        with mock.patch("dispatch_contract.process_identity_disposition",return_value="dead"):
            self.assertEqual(peer_steward_native.native_lifetime(
                "claude","sid",pid=os.getpid(),pid_start=start,pid_namespace=namespace),"ended")
        with mock.patch("dispatch_contract.process_identity_disposition",return_value="live"):
            self.assertEqual(peer_steward_native.native_lifetime(
                "claude","sid",pid=os.getpid(),pid_start=start,pid_namespace=namespace),"live")
        self.assertEqual(peer_steward_native.native_lifetime(
            "claude","sid",pid=os.getpid(),pid_start=start,pid_namespace="pid:[999999]"),"unknown")

    def test_one_runner_pass_reads_the_session_holders_once_for_many_recipients(self):
        """A pass that asks about N recipients scans the process table once, not N times
        (the per-message loss check ran one scan per message and slowed every pass)."""
        import peer_read_context
        import peer_steward_native
        from fleet.collectors import steward as fleet_steward
        readings = []
        real_fresh = fleet_steward.end_observation

        def counted():
            readings.append(1)
            return real_fresh()

        context = peer_read_context.PeerReadContext()
        seen = []

        def liveness(harness, sid, *, agents=None, observation=None):
            seen.append(observation)
            return "unknown"

        with mock.patch.object(fleet_steward, "end_observation", counted), \
                mock.patch.object(fleet_steward, "session_liveness", liveness):
            for index in range(25):
                self.assertEqual(peer_steward_native.native_lifetime(
                    "claude", f"sid-{index}", observation=context.end_observation(
                        peer_steward_native.end_observation)), "unknown")
        self.assertEqual(len(readings), 1)
        self.assertEqual(len({id(item) for item in seen}), 1)
        self.assertIsNotNone(seen[0])

class _ListWriter:
    def __init__(self, rows):
        self.rows = rows
    def write(self, value):
        self.rows.append(value)
    def flush(self):
        pass


if __name__ == "__main__":
    unittest.main()
