#!/usr/bin/env python3
"""A Codex or Claude seat published as '-' at start claims no session in the window readers (12-14).

The host publishes every seat that starts with no session as '-' (PR #2406). Before that a new
Claude window had no seat until its start hook reached the host, and a new Codex window none
until its first message: the window readers saw nothing and fell back to the native's own record.
The seat must not turn that gap into a changed identity: a supervisor's handoff right after a
start, a watch on a new Codex window and a retire read it as they did with no seat. OpenCode's
'-' (its home route) keeps its own rule. Real live children and birth-bound attachments, as the
wrapped-pane fixture: the join runs on actual process births; only terminal, Herdr and native
session observations are synthetic. No user terminal, model or queue is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import session_shell

spec = importlib.util.spec_from_file_location("unselected_join_fixture", ROOT / "utilities/peer_shell_resolution.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
peer = fixture.peer
W = fixture.WrappedPaneResolutionTest
REAL_CANDIDATE = peer._prompt_current_candidate
REAL_RESOLVE = peer._resolve_prompt_target
# Native proof x Herdr's session for a window in the gap; the answer each gives with no seat.
GAPS = (("native-proves", "herdr-names"), ("native-proves", "herdr-none"),
        ("native-unproven", "herdr-names"), ("native-unproven", "herdr-none"))


class _Seat(unittest.TestCase):
    """The wrapped-pane fixture with a native whose own session proof the test sets."""
    close_children, publish, live = W.close_children, W.publish, W.live

    def setUp(self):
        W.setUp(self)
        self.native_proof = None
        mock.patch("fleet.process_identity.process_identity", side_effect=self.identity).start()

    def identity(self, pid, _harness, **_kwargs):
        if pid == self.native["pid"] and self.native_proof:
            return SimpleNamespace(confidence="proven", session_id=self.native_proof)
        return SimpleNamespace(confidence="unknown", session_id="")

    def gap(self, harness, native, herdr, seat=True):
        """One gap state: the seat published as '-' (or no seat, as before), the native's own
        proof and Herdr's view of the window."""
        for name in session_shell.HARNESSES:
            session_shell.binding_path(name, self.host["pid"]).unlink(missing_ok=True)
        if seat:
            self.publish(harness, sid="-")
        self.native_proof = self.sid if native == "native-proves" else None
        ident = {"harness": harness, "session_id": self.sid if herdr == "herdr-names" else "-",
                 "pane": self.pane, "name": "peer-name"}
        return mock.patch.object(peer, "_retire_target", return_value=("idle", ident, 0, None))

    def candidate(self, harness, native, herdr, seat=True):
        with self.gap(harness, native, herdr, seat):
            found, reason = REAL_CANDIDATE(self.pane)
        return (found and found["session_id"], found and found["harness"], reason)


class UnselectedSeatJoinTest(_Seat):

    def test_the_gap_reads_as_with_no_seat_for_codex_and_claude(self):
        expected = {("native-proves", "herdr-names"): (None, None, "target-identity-unverified"),
                    ("native-proves", "herdr-none"): (None, "{h}", None),
                    ("native-unproven", "herdr-names"): (None, None, "target-identity-unverified"),
                    ("native-unproven", "herdr-none"): (None, "{h}", None)}
        for harness in ("claude", "codex"):
            for native, herdr in GAPS:
                with self.subTest(harness=harness, native=native, herdr=herdr):
                    want = tuple(value.format(h=harness) if isinstance(value, str) and "{" in value
                                 else value for value in expected[native, herdr])
                    self.assertEqual(self.candidate(harness, native, herdr, seat=False), want)
                    self.assertEqual(self.candidate(harness, native, herdr), want)

    def test_opencodes_home_route_keeps_its_rule(self):
        # A native that proves a session behind OpenCode's '-' is still a changed identity.
        self.assertEqual(self.candidate("opencode", "native-proves", "herdr-none"),
                         (None, None, "target-identity-changed"))
        self.assertEqual(self.candidate("opencode", "native-unproven", "herdr-none"),
                         ("-", "opencode", None))

    def test_a_watch_on_a_new_window_observes_it_as_with_no_seat(self):
        for harness in ("codex", "claude"):
            for native, herdr in GAPS:
                agent = {"pane_id": self.pane, "agent": harness, "agent_status": "idle", "name": "peer-name"}
                if herdr == "herdr-names":
                    agent["agent_session"] = {"kind": "id", "value": self.sid}
                payload = {"result": {"agent": agent}}
                with self.subTest(harness=harness, native=native, herdr=herdr):
                    with self.gap(harness, native, herdr, seat=False):
                        before = peer._observe_target(payload, self.pane)
                    with self.gap(harness, native, herdr):
                        now = peer._observe_target(payload, self.pane)
                    self.assertEqual(now, before)
                    self.assertIsNone(now[3])

    def test_a_retire_reads_a_proving_native_as_with_no_seat_and_an_unproven_one_as_its_seat(self):
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness, native="native-proves"), \
                 self.gap(harness, "native-proves", "herdr-none"):
                self.assertEqual(peer._wrapped_foreground(self.pane, harness, self.info), (None, False))
            with self.subTest(harness=harness, native="native-unproven"), \
                 self.gap(harness, "native-unproven", "herdr-none"), \
                 mock.patch("pane_ownership._native_user_tui", return_value=True):
                found, observed = peer._wrapped_foreground(self.pane, harness, {**self.info, "shell_pid": os.getpid()})
                self.assertTrue(observed)
                self.assertEqual((found["pid"], found["session_id"]), (self.native["pid"], "-"))

    def handoff(self, kind, start_sid, *, select_after=None):
        """A supervisor's handoff from a source window to a new ``kind`` window in this pane.

        The start receipt names this pane; the new window is in the gap (its seat '-', its
        native proving its session) until ``select_after`` resolutions, when its start hook
        selects the session. Herdr's inventory stands in for one pane, read by the real
        current-candidate proof as the snapshot does."""
        import session_tidy_runner as runner
        source = "private:p0"
        sent, resolved = [], []

        def resolve(target):
            if target == source:
                return {"pane": source, "harness": "claude", "session_id": "src", "state": "idle",
                        "_identity": {}}, None, [source]
            resolved.append(target)
            if select_after is not None and len(resolved) > select_after:
                self.publish(kind)  # the start hook selects the session
            return REAL_RESOLVE(target)

        def candidate(pane, **kwargs):
            if pane == source:
                return {"pane": source, "harness": "claude", "session_id": "src", "state": "idle",
                        "_identity": {}}, None
            return REAL_CANDIDATE(pane, **kwargs)

        def snapshot(target, wanted_tag=None, allow_unselected=False):
            found, reason = REAL_CANDIDATE(target, expected_harness=kind, expected_sid=start_sid,
                                           require_process_session=True)
            if found is None:
                return [{"pane": target, "unknown": True}], reason, [target]
            return [{**found, "names": {target}}], None, []

        def start(args, retain_failure=False):
            print(f"started=true agent={kind} name={args.name} pane={self.pane} permission_mode=bypass "
                  f"session_id={start_sid or '-'} managed=-")
            return 0

        def send(_seat, pane, *, successor_candidate, **_kwargs):
            sent.append((pane, successor_candidate.get("_handoff_foreground")))
            return "prompted=true ref=fixture", 0, "none"

        with mock.patch.object(runner, "_handoff_steward", return_value=peer), \
             mock.patch.object(runner, "SUPERVISED_START_POLL", 0.01), \
             mock.patch.object(runner, "SUPERVISED_START_WAIT", 5.0), \
             mock.patch.object(runner, "_handoff_source_cwd", return_value=None), \
             mock.patch.object(runner, "_supervised_card_plan", return_value=(None, "current", "none", 1)), \
             mock.patch.object(runner, "_handoff_send", side_effect=send), \
             mock.patch.object(runner.st, "_endpoint_scope", return_value=""), \
             mock.patch.object(runner.st, "_pane_seat_of", return_value=None), \
             mock.patch.object(runner.st, "session_seat", return_value=None), \
             mock.patch.object(peer, "_resolve_prompt_target", side_effect=resolve), \
             mock.patch.object(peer, "_prompt_current_candidate", side_effect=candidate), \
             mock.patch.object(peer, "_prompt_candidate_snapshot", side_effect=snapshot), \
             mock.patch("pane_ownership._native_user_tui", return_value=True), \
             mock.patch.object(peer, "_effective_retire_state", return_value=("idle", "fixture")), \
             mock.patch.object(peer, "cmd_start", side_effect=start), \
             contextlib.redirect_stdout(io.StringIO()):
            line, code = runner.supervised_handoff(source, kind=kind)
        return line, code, sent, resolved

    def test_a_supervisors_handoff_to_a_new_claude_window_waits_for_its_session(self):
        # Claude's start receipt names its session; the window is in the gap at first.
        with self.gap("claude", "native-proves", "herdr-names"):
            line, code, sent, resolved = self.handoff("claude", self.sid, select_after=2)
        self.assertEqual(code, 0, line)
        self.assertIn(f"pane={self.pane} session_id={self.sid}", line)
        self.assertIn("prompted=true", line)
        self.assertEqual(sent, [(self.pane, None)])
        self.assertEqual(len(resolved), 3)  # two waits in the gap, then the selected session

    def test_a_supervisors_handoff_to_a_new_codex_window_reaches_it(self):
        # The shell has yet to select the native's SID. Its process is still observable.
        self.info["shell_pid"] = os.getpid()
        with self.gap("codex", "native-proves", "herdr-none"):
            line, code, sent, _resolved = self.handoff("codex", None)
        self.assertEqual(code, 0, line)
        self.assertIn("prompted=true", line)
        (pane, foreground), = sent
        self.assertEqual(pane, self.pane)
        self.assertEqual((foreground["pid"], foreground["start"], foreground["session_id"]),
                         (self.native["pid"], self.native["start"], "-"))

    def test_a_supervisors_handoff_uses_the_unselected_opencode_home_process(self):
        self.info["shell_pid"] = os.getpid()
        with self.gap("opencode", "native-unproven", "herdr-none"):
            line, code, sent, _resolved = self.handoff("opencode", None)
        self.assertEqual(code, 0, line)
        self.assertIn("session_id=-", line)
        (pane, foreground), = sent
        self.assertEqual(pane, self.pane)
        self.assertEqual((foreground["pid"], foreground["start"]),
                         (self.native["pid"], self.native["start"]))


class TmuxStartWaitsForItsSessionTest(_Seat):
    """A tmux start reads the new window through the real tmux agent and the real '-' seat."""
    PANE, BESIDE = "%1@/private/tmux", "%0@/private/tmux"

    def start(self, kind, *, record_after=None):
        """``peer-steward start`` in a tmux pane: the launch line makes the host publish the
        seat as '-'; the native's own record names its session after ``record_after`` reads."""
        import terminal_surface
        surface = terminal_surface.TmuxSurface(socket="/private/tmux")
        info = {**self.info, "pane_id": self.PANE}
        reads, marked = [], {}

        def process_info(_pane, **_kwargs):
            reads.append(1)
            if record_after is not None and len(reads) > record_after:
                self.native_proof = self.sid
            return info

        def launched(_pane, _line):
            self.publish(kind, sid="-")
            return 0, {}

        args = SimpleNamespace(kind=kind, name="fresh", pane=self.PANE, beside=self.BESIDE, cwd=None,
                               permission_mode="bypass", agent_args=[])
        patches = (
            mock.patch.object(surface, "_target", return_value="%1"),
            mock.patch.object(surface, "address", side_effect=lambda pane: pane),
            mock.patch.object(surface, "process_info", side_effect=process_info),
            mock.patch.object(surface, "read_visible", return_value="$ "),
            mock.patch.object(surface, "prompt", side_effect=launched),
            mock.patch.object(surface, "_started_name", return_value=None),
            mock.patch.object(surface, "name_started", return_value=True),
            mock.patch.object(terminal_surface, "pane_runtime", return_value=None),
            mock.patch.object(terminal_surface, "native_turn", return_value="unknown"),
            mock.patch.object(session_shell, "control", return_value={"ok": True, "state": "idle"}),
            mock.patch.object(peer, "_tmux_ready_shell", return_value=("shell", "$ ", None)),
            mock.patch.object(peer, "_tmux_launch_line", return_value=("launch", "bypass")),
            mock.patch.object(peer, "_tmux_shell_identity", return_value="shell"),
            mock.patch.object(peer, "_mark_started", side_effect=lambda _a, sid, _m: marked.update(started=sid)),
            mock.patch.object(peer, "_mark_seat_successor",
                              side_effect=lambda _p, _b, _k, sid: marked.update(successor=sid)),
            mock.patch.object(peer, "_read_screen", return_value=None),
            mock.patch.object(peer, "_native_trust_reason", return_value=None),
            mock.patch.object(peer, "_pane_is_managed", return_value=None),
            mock.patch.object(peer, "_tidy_after_start", return_value=""),
            mock.patch.object(peer, "_TMUX_START_SECONDS", 12),
        )
        out = io.StringIO()
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(out):
            for patch in patches:
                stack.enter_context(patch)
            code = peer._start_in_tmux(args, surface)
        return code, out.getvalue(), marked

    def test_a_new_claude_window_is_started_with_its_session(self):
        # Claude's seat is '-' until its start hook reaches the host; its own record names the
        # session first. The start waits for it past the 5 seconds a session-less runtime gets.
        code, receipt, marked = self.start("claude", record_after=30)
        self.assertEqual(code, 0, receipt)
        self.assertIn(f"session_id={self.sid}", receipt)
        self.assertEqual(marked, {"started": self.sid, "successor": self.sid})

    def test_the_tmux_agent_of_a_claude_seat_is_its_native_record_and_codex_keeps_its_own(self):
        import terminal_surface
        surface = terminal_surface.TmuxSurface(socket="/private/tmux")
        info = {**self.info, "pane_id": self.PANE}
        with mock.patch.object(surface, "_target", return_value="%1"), \
             mock.patch.object(surface, "process_info", return_value=info), \
             mock.patch.object(surface, "_started_name", return_value=None), \
             mock.patch.object(terminal_surface, "pane_runtime", return_value=None), \
             mock.patch.object(terminal_surface, "native_turn", return_value="unknown"), \
             mock.patch.object(session_shell, "control", return_value={"ok": True, "state": "idle"}):
            self.publish("claude", sid="-")
            self.assertEqual(surface.agent(self.PANE), {"error": {"code": "agent_not_found"}})
            self.native_proof = self.sid
            agent = surface.agent(self.PANE)["result"]["agent"]
            self.assertEqual((agent["agent"], agent["agent_session"]["value"]), ("claude", self.sid))
            session_shell.binding_path("claude", self.host["pid"]).unlink()
            # A new Codex is found at once with no thread to show, as since the seat is published.
            self.publish("codex", sid="-")
            agent = surface.agent(self.PANE)["result"]["agent"]
            self.assertEqual((agent["agent"], agent["pid"]), ("codex", self.native["pid"]))
            self.assertNotIn("agent_session", agent)


if __name__ == "__main__":
    unittest.main(verbosity=2)
