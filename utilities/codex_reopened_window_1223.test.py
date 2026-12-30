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
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT / "tools/install")]
import herdr_recovery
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
        self.shown = self.sid          # what Codex names for this TUI: a thread, a pair, or None for no answer
        self.frame = None              # a footer reading given whole, instead of ``footer``
        self.asked = 0                 # readings of the app-server
        self.footer = self.sid         # the thread the footer names; None: the footer cannot be read
        self.daemon = True             # the TUI is attached to the shared app-server
        self.left = False              # Codex still names the window before this one, which is gone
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
                (codex, "session_id_of_process", lambda *_a, **_k: self.sole()),
                (codex, "_daemon_thread_origins", self.ask),
                (codex, "_daemon_threads_for_process", lambda *_a, **_k: (
                    None if self.shown is None or not self.daemon else set(self.shown) if self.sole() is None
                    else {self.shown})),
                (codex, "process_for_thread", lambda sid, *_a, **_k: (
                    (native, self.native["start"]) if self.daemon and sid == self.shown else None)),
                (codex, "thread_unclaimed", lambda sid, *_a, **_k: self.left and sid == self.sid),
                (session_shell, "control", self.control)):
            mock.patch.object(target, name, value).start()
        mock.patch("fleet.process_identity.process_identity", side_effect=lambda *_a, **_k: observed(self.sole())).start()
        mock.patch.dict(sys.modules, {"_hearting_panel_peer_steward": peer}).start()
        mock.patch.dict(os.environ, environ).start()
        self.publish("codex", sid="-", round=0)

    def ask(self, *_a, **_k):
        self.asked += 1
        return {"thread": "origin"} if self.daemon and self.shown is not None else None

    def sole(self):
        return self.shown if isinstance(self.shown, str) else None

    def save(self, sid):
        day = self.codex_home / "sessions/2026/12/22"
        day.mkdir(parents=True, exist_ok=True)
        (day / f"rollout-2026-12-22T10-00-00-{sid}.jsonl").write_text("{}\n")

    def control(self, _binding, operation, **_fields):
        self.assertEqual(operation, "native-selection")
        if self.frame is not None:
            return {"ok": True, "native_frame": self.frame}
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
        both = (self.sid, OTHER)
        for shown, footer in ((both, OTHER), (OTHER, OTHER), (both, None), (OTHER, None), (self.sid, OTHER), (None, None)):
            with self.subTest(shown=shown, footer=footer):
                self.shown, self.footer = shown, footer
                self.assertEqual(self.read(), (None,) * 3)

    def test_a_window_reopened_during_a_turn_is_named_by_its_footer(self):
        # Measured on Codex 0.180.0: a thread whose turn runs keeps the origin of the window before.
        self.shown, self.left = (), True
        self.assertEqual(self.read(), (self.sid,) * 3)
        for footer in (OTHER, None):
            with self.subTest(footer=footer):
                self.footer = footer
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


# A two-line draft and a slash menu under a window that still shows its thread, as Codex draws them.
FOOTER = ["", "  01000000-0000-7000-8000-000000000001 · Context 1% used", "  ? for shortcuts"]
SCREENS = {"two-line draft": ["› fix the loader", "  and keep the old path", *FOOTER],
           "slash menu": ["› /mo", "", "  /model   choose a model", "  /mention  mention a file", "  /mcp     list tools", ""]}
FRAMES = r"""
const src=require('fs').readFileSync(process.argv[1],'utf8'),out={};
const body=src.slice(src.indexOf('function nativeSelectionFrame() {'),src.indexOf('let checkingNativeSelection'));
for(const [name,rows] of Object.entries(JSON.parse(process.argv[2])))
  out[name]=new Function('terminal','screenRevision','epoch',body+'return nativeSelectionFrame();')(
    {rows:rows.length,buffer:{active:{viewportY:0,getLine:i=>({translateToString:()=>rows[i]})}}},1,0);
console.log(JSON.stringify(out));
"""


class ReopenedSave(ReopenedSeat):
    """The recovery save itself, over a saved Herdr state that already holds the reopened number."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.home.name)
        self.herdr = self.root / "xdg/herdr"
        self.herdr.mkdir(parents=True)
        (self.root / "backup").mkdir(mode=0o700)
        self.window = {"HERDR_PANE_ID": "wB:pDM", "HERDR_SOCKET_PATH": str(self.herdr / "herdr.sock"),
                       "CODEX_HOME": str(self.codex_home)}
        mock.patch.object(procscan, "read_environ", lambda _pid: dict(self.window)).start()

    def saved(self, *holders):
        """``{pane: number}`` after one save; ``holders`` are the panes Herdr holds the number for."""
        held = {"agent": "codex", "kind": "id", "source": "herdr:codex", "value": self.sid}
        cwd = self.home.name
        (self.herdr / "session.json").write_text(json.dumps({"version": 3, "workspaces": [{
            "id": "wB", "identity_cwd": cwd, "active_tab": 0, "public_pane_numbers": {"2": 436, "7": 450},
            "tabs": [{"zoomed": False, "focused": 2, "root_pane": 2,
                      "layout": {"Split": {"direction": "Vertical", "ratio": 0.5, "first": {"Pane": 2}, "second": {"Pane": 7}}},
                      "panes": {key: {"cwd": cwd, **({"agent_session": held} if key in holders else {})} for key in ("2", "7")}}]}]}))
        env = {"HOME": cwd, "XDG_CONFIG_HOME": str(self.root / "xdg"), "XDG_STATE_HOME": str(self.root / "state"),
               "PATH": "/nonexistent", "CODEX_HOME": str(self.codex_home), "HEARTING_RECOVERY_IDENTITY": "host-a"}
        done = herdr_recovery.snapshot(backup_root=str(self.root / "backup"), env=env, layout_only=True)
        mapping = json.loads((Path(done["backup_path"]) / "manifest.json").read_text())["mapping"]
        return {entry["pane"]: entry["native_id"] or entry["reason"] for entry in mapping}

    def test_a_number_stays_while_codex_or_the_footer_cannot_be_read(self):
        frames = json.loads(subprocess.run(
            ["node", "-e", FRAMES, str(ROOT / "utilities/session-shell/host.cjs"), json.dumps(SCREENS)],
            capture_output=True, text=True, timeout=30, check=True).stdout)
        self.assertEqual({name: (frame.get("invalid"), frame["lines"]) for name, frame in frames.items()},
                         dict.fromkeys(SCREENS, (None, [])))
        cases = {"quiet window": {}, "app-server does not answer": {"shown": None},
                 "nothing can be read": {"shown": None, "footer": None},
                 **{name: {"frame": frame} for name, frame in frames.items()}}
        for name, state in cases.items():
            self.shown = self.footer = self.sid
            self.frame = None
            vars(self).update(state)
            with self.subTest(name):
                self.assertEqual(self.saved("2"), {"2": self.sid})

    def test_a_number_goes_once_codex_names_another_conversation(self):
        for shown, footer in (((self.sid, OTHER), OTHER), ((self.sid, OTHER), None), (OTHER, OTHER), (OTHER, None), (None, OTHER)):
            self.shown, self.footer = shown, footer
            with self.subTest(shown=shown, footer=footer):
                self.assertEqual(self.saved("2"), {"2": "conversation-changed"})

    def test_without_the_app_server_the_file_the_window_holds_names_it(self):
        self.daemon, self.footer = False, None
        for held, saved in ((self.sid, self.sid), (OTHER, "conversation-changed"), (None, self.sid)):
            path = held and str(next(self.codex_home.rglob(f"*{held}.jsonl")))
            with self.subTest(held=held), mock.patch.object(codex, "_proc_rollout", return_value=path):
                self.assertEqual(self.saved("2"), {"2": saved})

    def test_a_save_asks_a_silent_app_server_once_for_all_its_windows(self):
        row, *_ = session_shell.bindings(harness="codex", sid="-")
        for shown, left in ((None, 0), ((self.sid, OTHER), 9)):
            self.shown, self.asked = shown, 0
            with self.subTest(shown=shown), mock.patch.object(session_shell, "bindings", return_value=[row] * 9):
                self.assertEqual(len(session_shell.codex_windows_left()), left)
                self.assertEqual(self.asked, 1)

    def test_only_the_window_that_left_loses_the_number(self):
        self.shown = self.footer = OTHER
        self.assertEqual(self.saved("2", "7"), {"2": "conversation-changed", "7": self.sid})
        self.assertEqual(self.saved("7"), {"7": self.sid})
        self.window["HERDR_SOCKET_PATH"] = str(self.root / "another/herdr.sock")  # the same pane id elsewhere
        self.assertEqual(self.saved("2"), {"2": self.sid})


class ReopenedRegistration(ReopenedSeat):
    """What Herdr is told, and in which order of arrival the start hook's report stands."""

    def setUp(self):
        super().setUp()
        self.sent = []
        for name, value in (("_send_projection", lambda command, _seen: self.sent.append(command)),
                            ("_assign_observed_tag", lambda *_a: None),
                            ("_metadata_command", lambda *_a, **_k: ["herdr", "pane", "report-metadata"]),
                            ("_codex_tui_endpoint", lambda sid, **_only: ((self.pane, self.socket) if CURRENT_THREAD(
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
        projection._await_reopened(self.sid)
        # Herdr 0.9.5 takes such a report only while it holds no other number, and lets every
        # start hook's report replace it, whichever arrives last.
        self.assertEqual(self.sessions(), [[*self.base(self.sid), "--", "codex", "resume", self.sid, "--search"]])

    def test_a_window_that_moved_on_or_spoke_is_not_reported(self):
        self.shown = self.footer = OTHER
        with self.assertRaises(TimeoutError):       # it only waits on
            projection._await_reopened(self.sid)
        self.shown = self.footer = self.sid
        self.publish("codex")                       # the start hook has reported it
        with self.assertRaises(TimeoutError):       # no window of its own to ask about
            projection._await_reopened(self.sid)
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

    def test_many_windows_reopened_together_each_read_only_their_own_pane(self):
        # Each window has its own reporter. When each read every Codex window, 30 windows cost 30 times 30.
        count = 30
        sids = {5000 + i: f"02000000-0000-7000-8000-{i:012d}" for i in range(count)}
        reads = []

        def observe(pane, **_kw):
            reads.append(pane)
            return {"pane_id": pane, "foreground_process_group_id": 1, "foreground_processes": [{"pid": 1}]}
        mock.patch.stopall()
        for target, name, value in (
                (process_row, "pids", lambda: list(sids)), (po, "_pane_process_info", observe),
                (po, "_runtime", lambda _pid: ("codex", False)), (po, "_registered_worker", lambda _pid: False),
                (po, "_process", lambda pid: (pid, 1, pid, 9, pid, "77")),
                (po, "_wrapped_codex_thread", lambda _pane, pid, _sid, **_kw: sids[pid]),
                (procscan, "read_environ", lambda pid: {"HERDR_PANE_ID": f"w1:p{pid}", "HERDR_SOCKET_PATH": "/x.sock"}),
                (procscan, "_read_argv", lambda pid: ["codex", "resume", sids[pid]]),
                (session_shell, "bindings", lambda harness=None, sid=None, **_kw: [
                    {"sid": "-", "native_pid": pid} for pid in sids] if sid in (None, "-") else []),
                (session_shell, "codex_reopened_thread", lambda row: sids[row["native_pid"]]),
                (projection, "_send_projection", lambda command, _seen: self.sent.append(command)),
                (projection, "_assign_observed_tag", lambda *_a: None),
                (projection, "_metadata_command", lambda *_a, **_k: ["herdr", "pane", "report-metadata"])):
            mock.patch.object(target, name, value).start()
        mock.patch.object(projection.shutil, "which", return_value="herdr").start()
        mock.patch("tempfile.gettempdir", return_value=self.home.name).start()
        for sid in sids.values():
            projection.main(["--harness", "codex", "--session-id", sid, "--await-codex-tui", "--reopened"])
        self.assertEqual([command[3] for command in self.sent if command[2] == "report-agent-session"],
                         [f"w1:p{pid}" for pid in sids])
        # One look finds the window and three more stand right before each effect.
        self.assertEqual(len(reads), 4 * count)


if __name__ == "__main__":
    unittest.main()
