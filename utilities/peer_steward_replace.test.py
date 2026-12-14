#!/usr/bin/env python3
"""replace_window: in-place release replacement without ever closing the pane.

Path A wakes the existing host succession; path B exits the native to the pane
shell and resumes the same session in the same pane. No duty is created.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import unittest
from types import SimpleNamespace
from unittest import mock

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))

spec = importlib.util.spec_from_file_location("peer_steward_replace_main", ROOT / "utilities" / "peer-steward.py")
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)

import session_shell  # noqa: E402

OLD = {"incarnation": "a" * 32, "host_pid": 111, "host_start": "h1",
       "native_pid": 222, "native_start": "n1", "harness": "claude", "sid": "sid-1"}
NEW = {**OLD, "incarnation": "b" * 32, "host_pid": 333}
IDENT = {"harness": "claude", "session_id": "sid-1", "name": "work", "pane": "w1:p1"}


class ReplaceWindowTest(unittest.TestCase):
    def _mock(self, obj, name, **kw):
        started = mock.patch.object(obj, name, **kw)
        mocked = started.start()
        self.patches.append(started)
        return mocked

    def setUp(self):
        self.patches = []
        self._mock(main, "_retire_target", return_value=("idle", dict(IDENT), 0, ""))
        self._mock(main, "_retire_foreground", return_value={
            "pid": 222, "shell_pid": 4242, "shell_start": "sh1",
            "attachment": dict(OLD)})
        self._mock(main, "_retire_seat", return_value={"schema": session_shell.SCHEMA, **OLD})
        self._mock(main, "_pane_readiness",
                   return_value=SimpleNamespace(state="ready", reason="", blockers=()))
        self._mock(main, "_read_screen", return_value=["❯"])
        self._mock(main, "_screen_ready", return_value=None)
        self._mock(main, "_native_trust_reason", return_value=None)
        self._mock(main, "_tmux_input_refusal", return_value="")
        self._mock(main, "_retire_input_arrived", return_value="")
        self._mock(main, "_retire_pane_info", return_value={"shell_pid": 4242})
        self._mock(main, "_retire_shell_returned", return_value=True)
        self._mock(main, "_close_pane", side_effect=AssertionError("pane must not close"))
        self._mock(session_shell, "release_behind", return_value=True)
        self._mock(session_shell, "succession_capable", return_value=False)
        self._mock(session_shell, "exact_binding", return_value=(dict(OLD), ""))
        self.sent = []
        self._mock(main, "_retire_first_key_via_host", return_value=("sent", None))
        self._mock(main, "_pane_send",
                   side_effect=lambda pane, op, val: self.sent.append((op, val)) or True)

    def tearDown(self):
        for started in self.patches:
            started.stop()

    def test_succession_path_wakes_the_host_and_never_sends_keys(self):
        self._mock(session_shell, "succession_capable", return_value=True)
        replace = self._mock(session_shell, "control",
                                    return_value={"ok": True, "requested": True})
        self._mock(session_shell, "exact_binding",
                          side_effect=[(dict(OLD), ""), (dict(OLD), ""), (dict(NEW), "")])
        self._mock(session_shell, "release_behind", side_effect=[True, False])
        result = main.replace_window("w1:p1", expected_sid="sid-1",
                                     expected_incarnation=OLD["incarnation"])
        replace.assert_called_once()
        self.assertEqual(replace.call_args.args[1], "replace")
        self.assertEqual(result["state"], "replaced")
        self.assertEqual(result["path"], "succession")
        self.assertEqual(self.sent, [])

    def test_unsupported_replace_op_excludes_as_succession_unavailable(self):
        self._mock(session_shell, "succession_capable", return_value=True)
        self._mock(session_shell, "control", return_value={
            "ok": False, "reason": "unsupported-operation", "not_started": True})
        result = main.replace_window("w1:p1")
        self.assertEqual(result["state"], "excluded")
        self.assertEqual(result["reason"], "succession-unavailable")
        self.assertEqual(self.sent, [])

    def test_incapable_or_unknown_succession_excludes_without_sending(self):
        for capable in (False, None):
            with self.subTest(capable=capable):
                self._mock(session_shell, "succession_capable", return_value=capable)
                control = self._mock(session_shell, "control",
                                     side_effect=AssertionError("no control call"))
                result = main.replace_window("w1:p1")
                self.assertEqual(result["state"], "excluded")
                self.assertEqual(result["reason"], "succession-unavailable")
                control.assert_not_called()
                self.assertEqual(self.sent, [])

    def test_native_change_during_succession_is_not_success(self):
        self._mock(session_shell, "succession_capable", return_value=True)
        self._mock(session_shell, "control", return_value={"ok": True, "requested": True})
        changed = {**NEW, "native_pid": 999}
        self._mock(session_shell, "exact_binding",
                   side_effect=[(dict(OLD), ""), (changed, "")])
        result = main.replace_window("w1:p1")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "native-changed")

    def test_unverified_release_after_succession_is_not_success(self):
        import itertools
        self._mock(session_shell, "succession_capable", return_value=True)
        self._mock(session_shell, "control", return_value={"ok": True, "requested": True})
        self._mock(session_shell, "exact_binding",
                   side_effect=[(dict(OLD), ""), (dict(NEW), ""), (dict(NEW), "")])
        self._mock(session_shell, "release_behind", side_effect=[True, None, None])
        clock = itertools.chain([0, 0], itertools.repeat(100.0))
        self._mock(main.time, "monotonic", side_effect=lambda: next(clock))
        result = main.replace_window("w1:p1")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "replace-timeout")

    def test_unreadable_steward_marker_excludes(self):
        import tempfile
        from pathlib import Path as _P
        with tempfile.TemporaryDirectory() as tmp:
            marker = _P(tmp) / "marker.json"
            marker.write_text("{broken")
            self._mock(main.peer_message, "steward_marker_path", return_value=str(marker))
            result = main.replace_window("w1:p1")
            self.assertEqual(result["state"], "excluded")
            self.assertEqual(result["reason"], "steward-unverified")
            self.assertEqual(self.sent, [])

    def test_not_ready_excludes_without_sending_anything(self):
        self._mock(main, "_pane_readiness",
                          return_value=SimpleNamespace(state="waiting", reason="draft", blockers=()))
        control = self._mock(session_shell, "control",
                                    side_effect=AssertionError("no control call"))
        result = main.replace_window("w1:p1")
        self.assertEqual(result["state"], "excluded")
        self.assertEqual(result["reason"], "draft")
        control.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_identity_mismatch_excludes_without_sending_anything(self):
        control = self._mock(session_shell, "control",
                                    side_effect=AssertionError("no control call"))
        result = main.replace_window("w1:p1", expected_incarnation="z" * 32)
        self.assertEqual(result["state"], "excluded")
        self.assertEqual(result["reason"], "target-changed")
        control.assert_not_called()
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
