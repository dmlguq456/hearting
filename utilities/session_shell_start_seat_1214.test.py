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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import session_shell
from fixtures.session_shell_rig import SID, AnswerReachesIdleShellTest, ShellRig, _peer_module  # noqa: E402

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

    def test_codex_host_admits_one_typed_card_at_its_unselected_native(self):
        peer = _peer_module()
        pane = "w1:pCodex"
        rig = ShellRig(self, ENTRY, "handoff", "codex", env={
            "ARI_NATIVE_UNSELECTED": "1", "ARI_CODEX_AGENTS": "1"}).start(selected=False)
        seat = rig.binding
        native = {"pid": seat["native_pid"], "start": seat["native_start"]}
        proof = dict(native, schema="peer-first-input-process-v1", harness="codex", pane_id=pane,
                     pid_namespace=os.readlink(f"/proc/{native['pid']}/ns/pid"), home_round=seat["round"])
        sender = {"harness": "claude", "session_id": "claude-predecessor"}
        successor = {"harness": "codex", "session_id": None, "pane": pane, "server": "default"}
        _text, ref = peer.prepare_peer_message("first card", sender,
            {"harness": "codex", "session_id": None, "pane_id": pane}, defer=True,
            handoff={"target": "w1:pOld", "predecessor": dict(sender, pane="w1:pOld"),
                     "successor": dict(successor, foreground=native), "requester": successor},
            first_input_process=proof, original_target=pane, server="default")
        rig.wait(lambda: session_shell.control(seat, "status", courier=True).get("empty"),
                 "the Codex startup composer did not admit the first card")
        session_shell.deliver_pending(ref, "codex", None)
        prompt = rig.wait(rig.prompts, "the proven native did not take the card")[0]["prompt"]
        # (the window's session is written a moment after its first prompt is taken)
        current = rig.wait(lambda: session_shell.exact_binding("codex", SID)[0], "the window that took the card has no session")
        self.assertEqual(current["native_pid"], native["pid"])
        with mock.patch("pane_ownership.codex_tui_process_bindings", return_value=[
            {"pid": native["pid"], "pid_start": native["start"], "pane": pane}
        ]):
            peer.receive_peer_message(prompt, {"harness": "codex", "session_id": SID})
        session_shell.deliver_pending(ref, "codex", None)
        self.assertEqual(len(rig.prompts()), 1)
        row = peer._read_pending(ref)
        self.assertEqual(row["state"], "received")
        self.assertEqual(row["handoff"]["successor"]["session_id"], SID)


    def test_a_retire_exits_a_codex_window_nobody_has_typed_into(self):
        # 12-23: the host read the composer of a seat with no session only for a courier, so a
        # reopened Codex before its first turn refused the exit key as not idle.
        # OpenCode's home screen refuses it as before.
        for harness, typed in (("codex", False), ("codex", True), ("opencode", False)):
            with self.subTest(harness=harness, typed=typed):
                rig = ShellRig(self, ENTRY, "unspoken-%s-%d" % (harness, typed), harness, env={
                    "ARI_NATIVE_UNSELECTED": "1", "ARI_CODEX_AGENTS": "1"}).start(selected=False)
                seat = rig.binding
                rig.wait(lambda: session_shell.control(seat, "status", courier=True).get("empty"),
                         "the startup composer never read empty")
                if typed:
                    rig.type("a draft")
                    rig.wait_for(b"a draft", "the draft never painted")
                answer = session_shell.control(seat, "retire-keys", ref="retire:unspoken",
                    epoch=session_shell.control(seat, "status")["epoch"],
                    keys=[{"op": "send-text", "value": "\x1b[5~"}])
                self.assertEqual((answer.get("ok"), answer.get("reason")),
                                 (True, None) if (harness, typed) == ("codex", False) else (False, "not-idle-empty"))
                rig.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
