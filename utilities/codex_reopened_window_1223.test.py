#!/usr/bin/env python3
"""A Codex window reopened with `codex resume <id>` is known by that number before its first turn.

Codex runs its start hook at the first turn. Until then the window's shell seat stays '-', so the
save, `handoff --from` and `retire` read no number for it (12-22: after a reboot a window nobody had
typed into was missing from the recovery save). The command only proposes the number; Codex's own
answer confirms it, and a window that moved on, or never named one, stays unknown.
Real children and private attachments; only terminal and Codex observations are synthetic.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import pane_ownership as po
import process_row
import session_shell
from fleet import herdr_projection as projection
from fleet.collectors import codex, procscan

CURRENT_THREAD = po.current_codex_thread
spec = importlib.util.spec_from_file_location("reopened_fixture", ROOT / "utilities/peer_shell_resolution.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
peer = fixture.peer
OTHER = "01000000-0000-7000-8000-000000000002"


class ReopenedSeat(unittest.TestCase):
    close_children = fixture.WrappedPaneResolutionTest.close_children
    publish = fixture.WrappedPaneResolutionTest.publish

    def setUp(self):
        fixture.WrappedPaneResolutionTest.setUp(self)
        self.info["shell_pid"] = os.getpid()
        native = self.native["pid"]
        self.record = (native, self.broker["pid"], native, 123, native, self.native["start"])
        self.command = ["codex", "resume", self.sid]
        self.shown = self.sid          # the thread Codex says this TUI is on; None: more than one, or none
        self.footer = self.sid         # the thread the footer names; None: the footer cannot be read
        self.daemon = True             # the TUI is attached to the shared app-server
        self.socket = self.home.name + "/herdr.sock"
        self.codex_home = Path(self.home.name) / ".codex"
        self.save(self.sid)
        self.save(OTHER)
        environ = {"HERDR_PANE_ID": self.pane, "HERDR_SOCKET_PATH": self.socket, "CODEX_HOME": str(self.codex_home)}
        argv = process_row.argv

        def observed(sid):
            return SimpleNamespace(confidence="proven" if sid else "harness-only", session_id=sid or "")
        for target, name, value in (
                (po, "current_codex_thread", CURRENT_THREAD),
                (process_row, "argv", lambda pid: ([os.fsencode(word) for word in self.command]
                                                   if pid == native else argv(pid))),
                (po, "_process", lambda pid: self.record if pid == native else None),
                (po, "_runtime", lambda pid: ("codex", False) if pid == native else (None, False)),
                (po, "_registered_worker", lambda _pid: False),
                (po, "_pane_reader", lambda *_a: "/fixture/herdr"),
                (po, "_pane_process_info", lambda *_a, **_k: self.info),
                (procscan, "read_environ", lambda _pid: dict(environ)),
                (procscan, "_read_argv", lambda _pid: list(self.command)),
                (codex, "session_id_of_process", lambda *_a, **_k: self.shown),
                (codex, "process_for_thread", lambda sid, *_a, **_k: (
                    (native, self.native["start"]) if self.daemon and sid == self.shown else None)),
                (session_shell, "control", self.control)):
            mock.patch.object(target, name, value).start()
        mock.patch("fleet.process_identity.process_identity", side_effect=lambda *_a, **_k: observed(self.shown)).start()
        mock.patch.dict(sys.modules, {"_hearting_panel_peer_steward": peer}).start()
        mock.patch.dict(os.environ, environ).start()
        self.publish("codex", sid="-", round=0)

    def save(self, sid):
        day = self.codex_home / "sessions/2026/12/22"
        day.mkdir(parents=True, exist_ok=True)
        (day / f"rollout-2026-12-22T10-00-00-{sid}.jsonl").write_text("{}\n")

    def control(self, _binding, operation, **_fields):
        self.assertEqual(operation, "native-selection")
        if self.footer is None:
            return {"ok": False}
        return {"ok": True, "native_frame": {"revision": 3, "epoch": 0, "lines": [
            "›", f"{self.footer} · Context 1% used", "? for shortcuts"]}}


class ReopenedWindow(ReopenedSeat):
    def read(self):
        """The number each reader names: the pane reader, the handoff's source, and the retire's window."""
        ident = {"harness": "codex", "session_id": "-", "pane": self.pane, "name": "w"}
        candidate, _reason = peer._prompt_current_candidate(
            self.pane, expected_harness="codex", require_process_session=True,
            target_observation=("idle", ident))
        foreground = peer._retire_foreground(self.pane, "codex", strict=False)
        named = (foreground or {}).get("session_id")
        return (po.current_codex_thread(self.pane, executable="/fixture/herdr", socket_path=self.socket) or None,
                (candidate or {}).get("session_id"), None if named == "-" else named)

    def test_the_pane_the_handoff_and_the_retire_name_the_reopened_number(self):
        self.assertEqual(self.read(), (self.sid,) * 3)
        self.footer = None                          # a status line without a thread-id: the app-server answers
        self.assertEqual(self.read(), (self.sid,) * 3)
        self.command = ["codex", "--search", "resume", self.sid, "--model", "m"]
        self.assertEqual(self.read(), (self.sid,) * 3)

    def test_a_command_without_a_number_stays_unknown(self):
        for command in (["codex"], ["codex", "resume"], ["codex", "resume", "--last"], ["codex", "resume", "a name"],
                        ["codex", "fork", self.sid]):
            with self.subTest(command=command):
                self.command = command
                self.assertEqual(self.read(), (None,) * 3)

    def test_a_window_that_moved_on_before_its_first_turn_stays_unknown(self):
        # Measured on Codex 0.177.4 with app-server 0.177.4: right after /new, /clear, /fork and
        # /resume the app-server names both threads (so no single one), then only the new one.
        for shown, footer in ((None, OTHER), (OTHER, OTHER), (None, None), (OTHER, None), (self.sid, OTHER)):
            with self.subTest(shown=shown, footer=footer):
                self.shown, self.footer = shown, footer
                self.assertEqual(self.read(), (None,) * 3)

    def test_without_the_app_server_only_the_footer_confirms_the_number(self):
        # `--no-daemon` keeps the old conversation file open after /clear, so its own file proves nothing.
        self.daemon = False
        self.assertEqual(self.read(), (self.sid,) * 3)
        for footer in (OTHER, None):
            with self.subTest(footer=footer):
                self.footer = footer
                self.assertEqual(self.read(), (None,) * 3)

    def test_a_number_without_its_conversation_file_stays_unknown(self):
        next(self.codex_home.rglob(f"*{self.sid}.jsonl")).unlink()
        self.assertEqual(self.read(), (None,) * 3)

    def test_the_start_hook_then_decides_alone(self):
        self.publish("codex", sid=OTHER)            # the first turn ran in another conversation
        self.shown = self.footer = OTHER
        self.assertEqual(self.read(), (OTHER,) * 3)
        self.assertEqual(session_shell.codex_reopened_left({self.sid, OTHER}), set())

    def test_the_save_asks_which_registered_numbers_were_left(self):
        bindings = session_shell.bindings
        self.assertEqual(session_shell.codex_reopened_left({self.sid, OTHER}), set())
        self.shown = self.footer = OTHER
        self.assertEqual(session_shell.codex_reopened_left({self.sid, OTHER}), {self.sid})
        self.assertEqual(session_shell.codex_reopened_left({OTHER}), set())
        # Another window whose start hook named that conversation still holds it.
        with mock.patch.object(session_shell, "bindings", side_effect=lambda harness=None, sid=None: (
                [{"sid": sid}] if sid == self.sid else bindings(harness=harness, sid=sid))):
            self.assertEqual(session_shell.codex_reopened_left({self.sid}), set())
        self.command = ["codex"]
        self.assertEqual(session_shell.codex_reopened_left({self.sid}), set())

    def test_retire_books_the_number_only_when_herdr_has_it_too(self):
        foreground = peer._retire_foreground(self.pane, "codex", strict=False)
        ident = {"harness": "codex", "session_id": self.sid, "pane": self.pane, "name": "w"}
        booked = peer._retire_request_identity(ident, foreground)
        self.assertEqual(booked["foreground"], foreground)
        self.assertEqual((foreground["session_id"], foreground["attachment"]["sid"]), (self.sid, "-"))
        # No turn has run there, so Herdr's `unknown` is no turn; another number is not that seat.
        self.assertEqual(peer._retire_turn("unknown", ident, foreground), ("idle", "unselected-seat"))
        self.assertEqual(peer._retire_turn("unknown", {**ident, "session_id": OTHER}, foreground)[0], "unknown")
        # Its bound work is found by its number: with none in Herdr the retire does not go on.
        self.assertIsNone(peer._retire_request_identity({**ident, "session_id": "-"}, foreground)["foreground"])
        # A new window has no number at either side (a handoff's successor): it is booked as before.
        fresh = {**foreground, "session_id": "-"}
        for unnamed in ("-", None):
            self.assertEqual(peer._retire_request_identity({**ident, "session_id": unnamed}, fresh)["foreground"], fresh)


class ReopenedRegistration(ReopenedSeat):
    """What Herdr is told, and in which order of arrival the start hook's report stands."""

    def setUp(self):
        super().setUp()
        self.sent = []
        for name, value in (("_send_projection", lambda command, _seen: self.sent.append(command)),
                            ("_assign_observed_tag", lambda *_a: None),
                            ("_metadata_command", lambda *_a, **_k: ["herdr", "pane", "report-metadata"]),
                            ("_codex_tui_endpoint", lambda sid: ((self.pane, self.socket) if CURRENT_THREAD(
                                self.pane, executable="/fixture/herdr", socket_path=self.socket) == sid else None))):
            mock.patch.object(projection, name, value).start()
        mock.patch.object(projection.shutil, "which", return_value="herdr").start()
        clock = mock.Mock(wraps=projection.time)
        clock.sleep = mock.Mock(side_effect=TimeoutError)
        mock.patch.object(projection, "time", clock).start()
        mock.patch("tempfile.gettempdir", return_value=self.home.name).start()

    def sessions(self):
        return [command[3:] for command in self.sent if command[2] == "report-agent-session"]

    def base(self, sid):
        return [self.pane, "--source", "herdr:codex", "--agent", "codex", "--agent-session-id", sid]

    def test_the_reopened_number_is_reported_once_without_seq_or_start_word(self):
        self.command = ["/opt/codex", "resume", self.sid, "--search"]
        projection._await_tui_and_project(self.sid, True, reopened=True)
        # Herdr 0.9.5 takes such a report only while it holds no other number, and lets every
        # start hook's report replace it, whichever arrives last.
        self.assertEqual(self.sessions(), [[*self.base(self.sid), "--", "codex", "resume", self.sid, "--search"]])

    def test_a_window_that_moved_on_or_spoke_is_not_reported(self):
        self.shown = self.footer = OTHER
        with self.assertRaises(TimeoutError):       # it only waits on
            projection._await_tui_and_project(self.sid, True, reopened=True)
        self.shown = self.footer = self.sid
        self.publish("codex")                       # the start hook has reported it
        projection._await_tui_and_project(self.sid, True, reopened=True)
        self.assertEqual(self.sent, [])

    def test_the_first_turn_of_another_conversation_replaces_the_early_number(self):
        self.publish("codex", sid=OTHER)
        with mock.patch.object(codex, "_home", return_value=str(self.codex_home)):
            for given, told in ((None, "startup"), ("fork", "startup"), ("clear", "clear"), ("resume", "resume")):
                with self.subTest(given=given):
                    self.assertEqual(projection.codex_start_word(OTHER, given), told)
            projection._report("codex", OTHER, self.pane, True)
            self.assertEqual(self.sessions(), [[*self.base(OTHER), "--session-start-source", "startup"]])
            # A side conversation is in no file and never takes the pane over.
            next(self.codex_home.rglob(f"*{OTHER}.jsonl")).unlink()
            self.assertEqual(projection.codex_start_word(OTHER, "fork"), "fork")

    def test_every_other_window_keeps_the_word_it_was_given(self):
        for sid, command in ((self.sid, ["codex", "resume", self.sid]), (OTHER, ["codex"]), (OTHER, ["codex", "resume"])):
            self.command = command
            self.publish("codex", sid=sid)
            with self.subTest(command=command), mock.patch.object(codex, "_home", return_value=str(self.codex_home)):
                self.assertEqual([projection.codex_start_word(sid, word) for word in (None, "fork")], [None, "fork"])


if __name__ == "__main__":
    unittest.main()
