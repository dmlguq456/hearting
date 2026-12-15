"""12-14: the tidy stage line rides the existing reservation record — stage
texts by booking status, read-only, no new record; another session's booking
never paints here."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT))

import session_tidy  # noqa: E402
import session_tidy_clear  # noqa: E402

SEAT = SimpleNamespace(key="seat-test")


def stage_full(req, harness="claude", sid="sid-1"):
    with mock.patch.object(session_tidy_clear, "read_reservation", return_value=req):
        return session_tidy.stage_notice_display(SEAT, harness, sid)


def stage(req, harness="claude", sid="sid-1"):
    return stage_full(req, harness, sid)[0]


def word(key):
    return session_tidy._ui_translator()(key)


class TidyStageTests(unittest.TestCase):
    def test_reserved_card_saved(self):
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "not-applicable"}
        self.assertEqual(stage(req), word("tidy.stage_reserved"))
        # A deferred snapshot is a card not saved yet: no stage line.
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "deferred"}
        self.assertEqual(stage(req), "")

    def test_compact_typed_evidence_only(self):
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "not-applicable",
               "clear_claim": {"command": "compact", "state": "sent"}}
        self.assertEqual(stage(req), word("tidy.stage_compacting"))
        # R2 review: `sending` is the claim taken before the key goes out (the
        # send can still fail), so it is not typing evidence yet.
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "not-applicable",
               "clear_claim": {"command": "compact", "state": "sending"}}
        self.assertEqual(stage(req), word("tidy.stage_reserved"))
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "deferred",
               "clear_claim": {"command": "compact", "state": "sending"}}
        self.assertEqual(stage(req), "")
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "not-applicable",
               "compact_typed": {"transcript": "/tmp/t.jsonl", "offset": 12}}
        self.assertEqual(stage(req), word("tidy.stage_compacting"))
        # idle_request=preparing is the card work's preemption claim, not a
        # /compact typing: still only the reserved stage.
        req = {"status": "unverified", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "not-applicable", "idle_request": {"state": "preparing"}}
        self.assertEqual(stage(req), word("tidy.stage_reserved"))

    def test_compacted_and_cleared_pending_continue(self):
        req = {"status": "compacted", "harness": "claude", "sid": "sid-1"}
        self.assertEqual(stage(req), word("tidy.stage_compacted"))
        # An idle booking that compacted with continue_off is finished: no stage.
        req = {"status": "compacted", "harness": "claude", "sid": "sid-1",
               "origin": "idle", "continue_off": True}
        self.assertEqual(stage(req), "")
        req = {"status": "cleared", "harness": "codex", "new_session": "sid-2",
               "continued": {"state": "pending", "deadline": 4_102_444_800}}
        self.assertEqual(stage(req, harness="codex", sid="sid-2"), word("tidy.stage_compacted"))

    def test_expired_reservation_and_continue_stay_silent(self):
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "snapshot_state": "not-applicable", "deadline": 1}
        self.assertEqual(stage(req), "")
        req = {"status": "cleared", "harness": "claude", "sid": "sid-1",
               "continued": {"state": "pending", "deadline": 1}}
        self.assertEqual(stage(req), "")

    def test_reservation_path_returned_even_without_a_stage(self):
        for req in (None, {"status": "cancelled", "harness": "claude", "sid": "sid-1"}):
            text, paths = stage_full(req)
            self.assertEqual(text, "")
            self.assertEqual(len(paths), 1)
            self.assertTrue(paths[0].endswith(".json"))

    def test_terminal_or_foreign_booking_stays_silent(self):
        self.assertEqual(stage(None), "")
        self.assertEqual(stage({"status": "cancelled", "harness": "claude", "sid": "sid-1"}), "")
        self.assertEqual(stage({"status": "cleared", "harness": "claude", "sid": "sid-1",
                                "continued": {"state": "sent"}}), "")
        self.assertEqual(stage({"status": "reserved", "harness": "codex", "sid": "sid-1"}), "")
        self.assertEqual(stage({"status": "reserved", "harness": "claude", "sid": "other"}), "")


class ClaudeStatuslineWiringTests(unittest.TestCase):
    """R2 🔴4: the Claude statusline's own consumption path reaches the stage
    helper (the OpenCode path goes through human_wait_state, covered there)."""

    def snippet(self, text):
        at = text.index("from human_wait_state import statusline_tidy_notice")
        start = text.rindex("<<'PY'", 0, at)
        start = text.index("\n", start) + 1
        end = text.index("\nPY\n", start)
        return text[start:end]

    def test_statusline_snippet_falls_back_to_the_stage(self):
        import io
        import contextlib
        script = (ROOT / "adapters" / "claude" / "statusline.sh").read_text()
        code = self.snippet(script)
        calls = []

        def stage(*a, **kw):
            calls.append(a)
            return ("압축 확인됨 — 이어서해 전송 대기", [])

        out = io.StringIO()
        with mock.patch.object(session_tidy, "resolve_seat", return_value=SEAT), \
                mock.patch.object(session_tidy, "waiting_notice_display", return_value=("", [])), \
                mock.patch.object(session_tidy, "stage_notice_display", side_effect=stage), \
                mock.patch.object(sys, "argv", ["-", "/tmp", "sid-1"]), \
                contextlib.redirect_stdout(out):
            exec(compile(code, "statusline-snippet", "exec"), {})
        self.assertEqual(out.getvalue().strip(), "압축 확인됨 — 이어서해 전송 대기")
        self.assertEqual(len(calls), 1)

    def test_both_statusline_copies_carry_the_fallback(self):
        for rel in ("adapters/claude/statusline.sh", "claude_setting/statusline.sh"):
            self.assertIn("statusline_tidy_notice", (ROOT / rel).read_text(), rel)


class ReservationSeatTests(unittest.TestCase):
    """The reservation reader's pane seat: validated binding or process walk,
    never another session's booking, never a guess."""

    ROWS = {
        5000: {"pid": 5000, "parent": 4000, "start": "n5000", "tty": "/dev/pts/9", "tpgid": 3000, "uid": 1000, "state": "S"},
        4000: {"pid": 4000, "parent": 3000, "start": "h4000", "tty": "/dev/pts/9", "tpgid": 3000, "uid": 1000, "state": "S"},
        3000: {"pid": 3000, "parent": 1000, "start": "s3000", "tty": "/dev/pts/9", "tpgid": 3000, "uid": 1000, "state": "S"},
        1000: {"pid": 1000, "parent": 1, "start": "srv1", "tty": "", "tpgid": 1000, "uid": 1000, "state": "S"},
    }
    BINDING = {"schema": "hearting-session-shell-v1", "harness": "claude", "sid": "S1",
               "incarnation": "a" * 32, "socket": "/tmp/h.sock",
               "host_pid": 3000, "host_start": "s3000", "native_pid": 5000, "native_start": "n5000"}
    ENV = {"HERDR_PANE_ID": "wT:pT", "HERDR_SOCKET_PATH": "/tmp/h.sock"}

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import session_shell
        from fleet.collectors import procscan
        self.shell = session_shell
        self.procscan = procscan
        rows = {pid: dict(row) for pid, row in self.ROWS.items()}

        def fake_row(pid):
            return rows.get(pid)

        def fake_process(pid):
            row = rows.get(pid)
            if row is None or row["state"] in ("Z", "X"):
                return None
            return {"pid": pid, "start": row["start"], "parent": row["parent"], "uid": row["uid"]}

        self._patches = [
            mock.patch.object(session_shell.process_row, "row", fake_row),
            mock.patch.object(session_shell, "process", fake_process),
            mock.patch.object(session_shell, "bindings", return_value=[dict(self.BINDING)]),
            mock.patch.object(procscan, "_comm_of", lambda pid: "herdr-server" if pid == 1000 else "bash"),
            mock.patch.object(procscan, "read_environ", lambda pid: dict(self.ENV) if pid == 3000 else {}),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    def expected_key(self):
        return session_tidy._pane_seat_of(
            "wT:pT", endpoint=session_tidy._env_endpoint_scope(self.ENV)).key

    def test_binding_path_reaches_the_pane_seat_without_a_rescan(self):
        with mock.patch.object(self.shell, "bindings", side_effect=AssertionError("rescan")):
            seat = self.shell.reservation_pane_seat(
                "claude", "S1", binding=dict(self.BINDING), native_pid=5000, native_start="n5000")
        self.assertIsNotNone(seat)
        self.assertEqual(seat.kind, "pane")
        self.assertEqual(seat.key, self.expected_key())

    def test_supplied_binding_still_has_to_own_the_foreground_group(self):
        old_row = self.shell.process_row.row

        def other_foreground(pid):
            row = old_row(pid)
            return dict(row, tpgid=6000) if pid == 3000 else row

        with mock.patch.object(self.shell.process_row, "row", side_effect=other_foreground):
            self.assertIsNone(self.shell.reservation_pane_seat(
                "claude", "S1", binding=self.BINDING, native_pid=5000, native_start="n5000"))

    def test_fleet_reuses_the_bound_window_without_a_second_registry_scan(self):
        from fleet.collectors import shell_upgrade_view
        session = SimpleNamespace(harness="claude", session_id="S1", pid=5000, proc_start="n5000")
        with mock.patch.object(self.shell, "bindings", return_value=[self.BINDING]) as read, \
             mock.patch.object(self.shell, "release_behind", return_value=False), \
             mock.patch.object(session_tidy, "stage_notice_display", return_value=("stage", [])), \
             mock.patch.object(session_tidy, "waiting_notice_display", return_value=("", [], "")):
            shell_upgrade_view([session])
        self.assertEqual(session.tidy_stage, "stage")
        read.assert_called_once_with()

    def test_binding_mismatches_are_refused(self):
        for kw in ({"binding": {**self.BINDING, "sid": "OTHER"}},
                   {"binding": dict(self.BINDING), "native_pid": 9999},
                   {"binding": dict(self.BINDING), "native_start": "stale"}):
            with self.subTest(kw=kw.get("binding", {}).get("sid"), native_pid=kw.get("native_pid")):
                self.assertIsNone(self.shell.reservation_pane_seat("claude", "S1", **kw))

    def test_pid_path_joins_the_binding_and_checks_native_pid(self):
        seat = self.shell.reservation_pane_seat("claude", "S1", pid=5000, native_pid=5000)
        self.assertIsNotNone(seat)
        self.assertEqual(seat.key, self.expected_key())
        self.assertIsNone(self.shell.reservation_pane_seat("claude", "S1", pid=5000, native_pid=9999))
        self.assertIsNone(self.shell.reservation_pane_seat("claude", "OTHER", pid=5000))

    def test_stage_reads_the_pane_reservation_only_via_the_pane_seat(self):
        import tempfile, time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"; proj.mkdir()
            state = root / "state"
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state),
                                              "HEARTING_STATE_CONFINEMENT": str(root)}):
                seat = self.shell.reservation_pane_seat(
                    "claude", "S1", binding=dict(self.BINDING), native_pid=5000, native_start="n5000")
                self.assertIsNotNone(seat)
                now = time.time()
                session_tidy_clear.clear_dir().mkdir(parents=True, exist_ok=True)
                session_tidy_clear._write_reservation({
                    "schema": session_tidy_clear.SCHEMA, "nonce": "n1", "status": "reserved",
                    "created": now, "deadline": now + 3600,
                    "seat": session_tidy_clear._booking_seat_fields(seat, "claude", "S1"),
                    "harness": "claude", "sid": "S1", "cwd": str(proj),
                    "card_generation": 0, "prompt_seq": 0, "continue_off": False,
                    "clear_command": "compact", "snapshot_state": "not-applicable"})
                project_seat = session_tidy.resolve_seat("claude", cwd=str(proj), env={}, sid="S1")
                self.assertEqual(session_tidy.stage_notice_display(project_seat, "claude", "S1")[0], "")
                text, paths = session_tidy.stage_notice_display(seat, "claude", "S1")
                self.assertEqual(text, word("tidy.stage_reserved"))
                self.assertTrue(paths and paths[0].endswith(seat.key + ".json"))

    def test_tmux_seat_uses_the_socket_included_address(self):
        env = {"TMUX_PANE": "%3", "TMUX": "/tmp/tmux-1000/default,1,0"}
        with mock.patch.object(self.procscan, "_comm_of",
                               lambda pid: "tmux: server" if pid == 1000 else "bash"), \
             mock.patch.object(self.procscan, "read_environ",
                               lambda pid: dict(env) if pid == 3000 else {}):
            seat = self.shell.reservation_pane_seat("claude", "S1", pid=5000, native_pid=5000)
        self.assertIsNotNone(seat)
        full = session_tidy.terminal_tmux_pane(env)
        self.assertTrue(full.startswith("%3@"), full)
        self.assertEqual(seat.key, session_tidy._pane_seat_of(full, endpoint="").key)
        self.assertNotEqual(seat.key, session_tidy._pane_seat_of("%3", endpoint="").key)

    def test_tmux_seat_refuses_an_ambiguous_socket(self):
        env = {"TMUX_PANE": "%3"}  # no TMUX socket: short id alone proves nothing
        with mock.patch.object(self.procscan, "_comm_of",
                               lambda pid: "tmux: server" if pid == 1000 else "bash"), \
             mock.patch.object(self.procscan, "read_environ",
                               lambda pid: dict(env) if pid == 3000 else {}):
            self.assertIsNone(self.shell.reservation_pane_seat("claude", "S1", pid=5000, native_pid=5000))

    def test_inherited_result_on_the_pane_wins_over_a_new_reservation(self):
        import contextlib
        import io
        import tempfile
        import time
        import dispatch_seat_handover
        import human_wait_state
        from fleet import herdr_projection
        st, clear = session_tidy, session_tidy_clear
        sid, previous = "sid-B", "sid-A"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "XDG_STATE_HOME": tmp, "HEARTING_STATE_CONFINEMENT": tmp}):
            pane = st._pane_seat_of("wT:pExample", endpoint="fixture")
            old = st.session_seat(pane, "claude", previous)
            project = st.session_seat(st.Seat("project", "fake-project"), "claude", sid)
            dispatch_seat_handover._append_transition_row(pane, {
                "event": "handover", "ts": time.time(), "harness": "claude", "sid": sid,
                "from": {"harness": "claude", "sid": previous}, "source": "clear"})
            result = "Previous session needs attention"
            st.write_notice(old, result)
            clear._write_reservation({
                "schema": clear.SCHEMA, "nonce": "test", "status": "reserved",
                "seat": clear._booking_seat_fields(pane, "claude", sid), "harness": "claude",
                "sid": sid, "deadline": time.time() + 120})
            self.assertTrue(st.stage_notice_display(pane, "claude", sid)[0])
            self.assertEqual(st.waiting_notice_display(project, "claude", sid)[0], "")
            self.assertEqual(st.waiting_notice_display(pane, "claude", sid)[0], result)
            view = {"route_panels": {}, "items": [], "by_session": {}}
            with mock.patch.object(st, "resolve_seat", return_value=project), \
                    mock.patch.object(self.shell, "reservation_pane_seat", return_value=pane), \
                    mock.patch.object(herdr_projection, "project_panel"), \
                    mock.patch.object(human_wait_state, "cached_view", return_value=view), \
                    mock.patch.object(human_wait_state, "cached_statusline", return_value=((0, 0), "")):
                with self.subTest(surface="panel"):
                    projection = self.shell.panel_projection("claude", sid, pane_binding={"sid": sid})
                    self.assertEqual(projection["panel"]["tidy_notice"], result)
                    self.assertIn(str(st._notices_path(old)), projection["watch"])
                with self.subTest(surface="statusline"):
                    self.assertEqual(human_wait_state.statusline_tidy_notice("claude", sid), result)
                with self.subTest(surface="claude"):
                    script = (ROOT / "adapters/claude/statusline.sh").read_text()
                    code = ClaudeStatuslineWiringTests().snippet(script)
                    out = io.StringIO()
                    with mock.patch.object(sys, "argv", ["-", str(ROOT / "utilities"), sid]), \
                            contextlib.redirect_stdout(out):
                        exec(compile(code, "statusline-snippet", "exec"), {})
                    self.assertEqual(out.getvalue().strip(), result)

    def test_statusline_stage_uses_the_reservation_seat(self):
        import human_wait_state
        pane_seat = SimpleNamespace(kind="pane", key="pane-key")
        seen = {}

        def stage(seat_arg, harness, sid):
            seen["seat"] = seat_arg
            return ("stage-text", [])

        with mock.patch.object(session_tidy, "resolve_seat", return_value=SEAT), \
                mock.patch.object(session_tidy, "waiting_notice_display", return_value=("", [])), \
                mock.patch.object(session_tidy, "stage_notice_display", side_effect=stage), \
                mock.patch.object(self.shell, "reservation_pane_seat", return_value=pane_seat):
            self.assertEqual(human_wait_state.statusline_tidy_notice("claude", "S1"), "stage-text")
        self.assertIs(seen["seat"], pane_seat)


if __name__ == "__main__":
    unittest.main()
