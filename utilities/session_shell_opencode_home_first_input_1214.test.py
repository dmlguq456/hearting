#!/usr/bin/env python3
"""An OpenCode window on its home route takes its first input through a real host (12-14).

A row sealed for a home window and its native goes in through the host's own `inject` (its
backend's first-input claim), the native's own receipt binds it to the session that input made,
and nothing is typed twice. After `/new` (OpenCode back on its home route: the plugin's deselect)
the bytes up to the Enter that chose it were taken, so the home composer reads empty again; a
click after it still waits for the next submitted turn (a click can take OpenCode's focus off an
empty composer), which a window request outlives only until its expiry. A real host in a private
PTY with the rig's synthetic native (``fixtures.session_shell_rig``); the TUI identity record that
OpenCode's TUI plugin writes for its route is written by the test. No model, account, user pane or
queue is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
from pathlib import Path
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import session_shell
from fixtures import session_shell_rig as rig_module  # noqa: E402
from fixtures.session_shell_rig import AnswerReachesIdleShellTest, ShellRig, _peer_module  # noqa: E402

ENTRY = ROOT / "utilities/session-shell/entry.py"
HOME_SID = "ses_0a1b2c3d4e5f6a7b8c9d0e1f2c"  # an OpenCode session id, as its TUI record names it
PANE = "rig:p1"
QUIET = 2.0  # host.cjs KEY_QUIET_MS
CLICK = "\x1b[<0;6;3M\x1b[<0;6;3m"


class HomeWindowTest(AnswerReachesIdleShellTest):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(rig_module, "SID", HOME_SID)  # the rig's native takes this session
        patch.start()
        self.addCleanup(patch.stop)

    def home(self):
        # As OpenCode, the native turns on mouse reporting: a click reaches it.
        return ShellRig(self, ENTRY, "home", "opencode",
                        env={"ARI_NATIVE_UNSELECTED": "1", "ARI_NATIVE_MOUSE": "1"}).start(selected=False)

    def tui_selection(self, seat):
        """OpenCode's TUI identity record: the session its route shows, by the native's pid and birth."""
        directory = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "tui-identity"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("%d-%s.json" % (seat["native_pid"], seat["native_start"]))
        path.write_text(json.dumps({"schema": "hearting-tui-selection-v1", "sessionID": HOME_SID,
                                    "pid": seat["native_pid"], "start": seat["native_start"],
                                    "writtenAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        path.chmod(0o600)

    def seal(self, seat, body):
        """A row sealed for the home window and its native, as `peer-steward prompt <window>` seals it
        (with the home round the seat names, when it names one)."""
        proof = {"schema": "peer-first-input-process-v1", "harness": "opencode", "pid": seat["native_pid"],
                 "start": seat["native_start"], "pane_id": PANE,
                 "pid_namespace": os.readlink("/proc/%d/ns/pid" % seat["native_pid"])}
        if type(seat.get("round")) is int:
            proof["home_round"] = seat["round"]
        _text, ref = _peer_module().prepare_peer_message(
            body, {"harness": "codex", "session_id": "synthetic-sender"},
            {"harness": "opencode", "session_id": None, "name": PANE, "pane_id": PANE},
            defer=True, first_input_process=proof)
        return ref

    def row(self, ref):
        return _peer_module()._read_pending(ref) or {}

    def home_seat(self):
        return next((row for row in session_shell.bindings(harness="opencode") if row["sid"] == "-"), None)

    def entered(self, rig, body):
        return sum(body in row["prompt"] for row in rig.prompts())

    def home_status(self, courier=True):
        """The home seat's status as a courier reads it before a first input (or, ``courier=False``,
        as any other reader does: it asks nothing about input on a seat with no session)."""
        seat = next((row for row in session_shell.bindings(harness="opencode") if row["sid"] == "-"), None)
        return session_shell.control(seat, "status", **({"courier": True} if courier else {})) if seat else {}

    def test_the_first_input_goes_in_once_and_binds_the_session_it_makes(self):
        rig = self.home()
        seat = rig.binding
        self.tui_selection(seat)  # what the native's route will show once the input made it
        ref = self.seal(seat, "HOME-FIRST-INPUT")
        result = session_shell.deliver_pending(ref, "opencode", None)
        self.assertTrue(result.get("ok"), result)
        rig.wait(lambda: self.row(ref).get("state") == "received", "the native's own receipt never bound it")
        self.assertEqual(self.row(ref)["bound_to"], {"harness": "opencode", "session_id": HOME_SID, "pane_id": PANE})
        rig.wait(lambda: session_shell.exact_binding("opencode", HOME_SID)[0], "the seat never took its session")
        # Taken once, and a later pass types nothing again. The native notes a prompt after its receipt
        # and its session's start hook, so the seat can have its session a moment before the note.
        rig.wait(lambda: self.entered(rig, "HOME-FIRST-INPUT"), "the native never took the first input as a turn")
        self.assertFalse(session_shell.deliver_pending(ref, "opencode", None).get("ok"))
        time.sleep(0.5)
        self.assertEqual(self.entered(rig, "HOME-FIRST-INPUT"), 1)

    def test_new_leaves_the_home_composer_readable_and_so_does_a_click_that_leaves_it_the_caret(self):
        rig = self.home()
        rig.type("first\r")  # the person's own first prompt makes the session
        rig.wait(lambda: session_shell.exact_binding("opencode", HOME_SID)[0], "the seat never took its session")
        rig.wait(rig.idle_empty, "the window never became idle with an empty composer")
        rig.type("/new\r")
        rig.wait(lambda: self.home_status().get("ok"), "the native never went back to its home route")
        # The Enter that chose `/new` was taken: the home composer reads empty again, no turn needed.
        rig.wait(lambda: (lambda status: status.get("state") == "idle" and status.get("empty") is True)(
            self.home_status()), "the home composer never read empty after /new", timeout=12)
        # Any other reader of the seat (a retire, the host's own hand-over) still reads no input there.
        self.assertEqual(self.home_status(courier=False).get("empty"), False)
        rig.type(CLICK)
        # Through the terminal, so a status asked right after it can reach the host first.
        rig.wait(lambda: (lambda status: (status.get("empty"), status.get("hold")))(self.home_status()) == (False, "unsettled"),
                 "the click never left the home composer unsettled")
        rig.wait(lambda: self.home_status().get("empty") is True, "the clicked home composer never read empty", timeout=12)
        rig.type("draft")
        time.sleep(QUIET + 1.0)
        status = self.home_status()
        self.assertEqual((status.get("empty"), status.get("hold")), (False, "draft"))

    def test_the_host_names_each_home_round_and_an_earlier_rounds_row_never_enters(self):
        rig = self.home()
        first = self.home_seat()
        self.assertEqual(first.get("round"), 0)
        old = self.seal(first, "EARLIER-ROUND-ROW")  # sealed in round 0, then held by the person's own prompt
        rig.type("first\r")
        rig.wait(lambda: session_shell.exact_binding("opencode", HOME_SID)[0], "the seat never took its session")
        self.assertNotIn("round", session_shell.exact_binding("opencode", HOME_SID)[0])
        rig.wait(rig.idle_empty, "the window never became idle with an empty composer")
        rig.type("/new\r")
        second = rig.wait(lambda: (lambda seat: seat if seat and seat.get("round", -1) > first["round"] else None)(
            self.home_seat()), "the host never named a later home round after /new")
        rig.wait(lambda: self.home_status().get("empty") is True, "the home composer never read empty", timeout=12)
        self.assertEqual(session_shell.deliver_pending(old, "opencode", None).get("reason"),
                         session_shell.FIRST_INPUT_CLOSED)
        time.sleep(0.5)
        self.assertEqual(self.entered(rig, "EARLIER-ROUND-ROW"), 0)
        # That round's own row is its first input, once.
        self.tui_selection(second)
        new = self.seal(second, "THIS-ROUND-ROW")
        self.assertTrue(session_shell.deliver_pending(new, "opencode", None).get("ok"))
        rig.wait(lambda: self.row(new).get("state") == "received", "the native's own receipt never bound it")
        rig.wait(rig.idle_empty, "the window never became idle with an empty composer")
        rig.type("/new\r")
        rig.wait(lambda: (lambda seat: seat if seat and seat.get("round", -1) > second["round"] else None)(
            self.home_seat()), "the host never named the next home round")
        for ref in (old, new):
            session_shell.deliver_pending(ref, "opencode", None)
        time.sleep(0.5)
        self.assertEqual((self.entered(rig, "EARLIER-ROUND-ROW"), self.entered(rig, "THIS-ROUND-ROW")), (0, 1))

if __name__ == "__main__":
    unittest.main(verbosity=2)
