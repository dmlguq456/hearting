#!/usr/bin/env python3
"""Every seat that starts with no session is published as '-' at once; the start hook replaces it.

Seen on 12-13: a new Codex window inside the session shell could not take its first input.
Codex selects no thread before its first message, and the host published a seat at start
only for OpenCode, so the window had no seat for the first input to join. A private host in
a private PTY with the rig's synthetic native: no model, account, user pane or queue.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import session_shell
from fixtures.session_shell_rig import SID, AnswerReachesIdleShellTest, ShellRig  # noqa: E402

ENTRY = ROOT / "utilities/session-shell/entry.py"


class StartSeatTest(AnswerReachesIdleShellTest):
    def seats(self, harness):
        return [row["sid"] for row in session_shell.bindings(harness=harness)]

    def test_a_native_with_no_session_yet_has_its_seat_from_the_start_on_every_adapter(self):
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                rig = ShellRig(self, ENTRY, "unselected-" + harness, harness, env={"ARI_NATIVE_UNSELECTED": "1"})
                try:
                    rig.start(selected=False)
                    seat = rig.binding
                    self.assertEqual(self.seats(harness), ["-"])
                    self.assertEqual(session_shell.exact_binding(harness, SID), (None, "attachment-unavailable"))
                    status = session_shell.control(seat, "status")
                    # OpenCode's home route reads idle, as before; the others wait for their hook.
                    self.assertEqual((status["ok"], status["sid"], status["state"]),
                                     (True, "-", "idle" if harness == "opencode" else "unknown"))
                    # The first prompt's start hook replaces the seat with its session.
                    rig.type("first\r")
                    selected = rig.wait(lambda: session_shell.exact_binding(harness, SID)[0],
                                        "the start hook never replaced the seat")
                    self.assertEqual((selected["host_pid"], selected["native_pid"]),
                                     (seat["host_pid"], seat["native_pid"]))
                    self.assertEqual(self.seats(harness), [SID])
                    self.assertNotEqual(session_shell.control(seat, "status").get("ok"), True)
                finally:
                    rig.stop()

    def test_claudes_start_hook_still_selects_its_session_right_after_the_start(self):
        # Claude sends its start hook as it starts: the '-' published first never outlives it.
        rig = ShellRig(self, ENTRY, "claude", "claude")
        try:
            rig.start()  # its session attached, a warm-up turn taken and idle with an empty box
            self.assertEqual(self.seats("claude"), [SID])
            self.assertEqual(session_shell.read_binding(session_shell.binding_path(
                "claude", rig.binding["host_pid"]))["sid"], SID)
        finally:
            rig.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
