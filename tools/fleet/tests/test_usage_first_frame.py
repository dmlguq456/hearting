"""First explorer frame waits briefly for usage, then publishes known or unknown data."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import unittest
import time
from types import SimpleNamespace
from unittest import mock

from tools.fleet.collectors import FIRST_FRAME_USAGE_WAIT
from tools.fleet.explorer.runtime import ExplorerRuntime
from tools.fleet.explorer.live import build_view_model
from tools.fleet.explorer.view_model import ExplorerViewModel


class UsageFirstFrameTests(unittest.TestCase):
    def setUp(self):
        self.runtime = ExplorerRuntime()
        self.vm = ExplorerViewModel()

    @mock.patch.dict("os.environ", {"FLEET_NOW_LANG": "Korean"})
    def test_pending_usage_keeps_first_frame_loading(self):
        _, readiness = self.runtime.prepare(
            {"observations": {"usage:claude": {"state": "pending"}}}, None,
            vm=self.vm, generation=0, now=1.0)
        self.assertFalse(readiness["ready"])
        frame = self.runtime.loading_frame(40, 10)
        self.assertIn("불러오는 중", frame.text_rows()[5])

    def test_usage_read_completes_frame_with_the_reading(self):
        _, readiness = self.runtime.prepare(
            {"observations": {"usage:claude": {"state": "ok"}}}, None,
            vm=self.vm, generation=0, now=1.0)
        self.assertTrue(readiness["ready"])
        snapshot = SimpleNamespace(usage_snapshots={"claude": {
            "payload": {"rl_5h": 63}, "freshness": "fresh", "observed_at": time.time()}}, sessions=())
        usage = build_view_model(vars(snapshot), cached_config={}).usage[0]
        self.assertEqual(usage["windows"][0][:2], ("5h", 63))

    def test_wait_is_capped_and_timeout_completes_with_unknown_usage(self):
        self.assertEqual(FIRST_FRAME_USAGE_WAIT, 5.0)
        _, readiness = self.runtime.prepare(
            {"observations": {"usage:claude": {
                "state": "unavailable", "reason": "first-frame-usage-timeout"}}},
            None, vm=self.vm, generation=0, now=6.0)
        self.assertTrue(readiness["ready"])
        vm = build_view_model({"usage_snapshots": {}, "sessions": ()}, cached_config={})
        self.assertFalse(any(window for row in vm.usage for window in row["windows"]))


if __name__ == "__main__":
    unittest.main()
