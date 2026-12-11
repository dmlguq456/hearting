#!/usr/bin/env python3
"""Exact native background tidy transport, with all state in isolated fixtures."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import base64
import contextlib
import importlib.util
import json
import os
import shutil
from pathlib import Path
import sys
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path[:0] = [str(HERE), str(ROOT / "utilities"), str(ROOT)]
from tidy_isolation import isolated_env
import session_tidy as st
import session_tidy_clear as clear
import session_tidy_native as native
import pane_ownership

spec = importlib.util.spec_from_file_location("native_test_steward", ROOT / "utilities/peer-steward.py")
peer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(peer)


class NativeCase(unittest.TestCase):
    def setUp(self):
        self.iso = isolated_env()
        self.addCleanup(self.iso.cleanup)
        import session_tidy_runner
        self.patch(session_tidy_runner, "_start_queued", side_effect=lambda item: item)
        self.env = self.iso.patched_environ()
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.own = pane_ownership._process(os.getpid())
        self.target = {"pid": self.own[0], "start": self.own[5], "job": "1234abcd",
                       "home": str(self.iso.claude_dir), "binary": os.readlink(f"/proc/{self.own[0]}/exe")}
        self.registry = self.iso.claude_dir / "sessions" / f"{self.own[0]}.json"
        self.registry.parent.mkdir()
        self.record = {"pid": self.own[0], "procStart": self.own[5], "jobId": "1234abcd",
                       "kind": "bg", "sessionId": "session-A", "status": "idle"}
        self.publish()
        self.seat = st.Seat("native", st._digest("native", "claude", self.target["home"],
                                               self.target["job"], self.target["start"]),
                            harness="claude", native=self.target)
        self.cwd = str(self.iso.home)
        self.patch(native, "_caller_runtime", return_value=(self.own, False))
        self.patch(pane_ownership, "verified_pane", return_value="")
        # Each session has its own transcript: the /compact claim records its end so the
        # helper can find the same session's compaction boundary after it.
        for sid in ("session-A", "session-B", "session-C"):
            transcript = self.iso.claude_dir / "projects" / "-fixture" / f"{sid}.jsonl"
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text(json.dumps({"type": "user", "sessionId": sid}) + "\n", encoding="utf-8")

    def patch(self, obj, name, **kwargs):
        p = mock.patch.object(obj, name, **kwargs)
        result = p.start()
        self.addCleanup(p.stop)
        return result

    def publish(self, **fields):
        self.record.update(fields)
        self.registry.write_text(json.dumps(self.record))

    def reset_tidy(self):
        root = st.state_root()
        self.assertIn(self.iso.root, root.parents)
        shutil.rmtree(root, ignore_errors=True)

    def book(self, *, continuing=False):
        st.record_event(self.seat, "claude", "session-A", "start", source="startup", cwd=self.cwd)
        st.write_card(self.seat, "claude", "session-A", "진행 중인 일: 임시 정리 시험")
        with mock.patch.object(clear, "_start_helper", return_value=os.getpid()), \
             mock.patch.object(clear, "herdr_command", return_value=None):
            self.assertEqual(clear.schedule_for_enqueue(self.seat, "claude", "session-A", self.cwd), "clear=scheduled")
        req = clear.read_reservation(self.seat.key)
        # A manual booking types /compact and takes no handover snapshot.
        self.assertEqual((req["clear_command"], req["snapshot_state"]), ("compact", "not-applicable"))
        path = clear.reservation_path(self.seat.key)
        if continuing:
            # The same session compacted (its PostCompact hook) and the helper confirmed it;
            # the continue goes to that same session, whose own prompt hook carries the card.
            clear._finish(self.seat.key, req["nonce"], "cleared", observed="session-A")
            self.assertEqual(st.run_hook("claude", "compact", "session-A", source="manual", cwd=self.cwd,
                                         render_context=False), "")
            req = clear.read_reservation(self.seat.key)
            self.assertEqual(req["new_session"], "session-A")
        return req, path

    def book_compact(self):
        transcript = self.iso.root / "session-A.jsonl"
        rows = [
            {"type": "assistant", "uuid": "a-tool", "message": {"stop_reason": "tool_use",
             "content": [{"type": "text", "text": "tool call"}]}},
            {"type": "user", "uuid": "u-tool", "message": {"content": [
             {"type": "tool_result", "tool_use_id": "t", "content": "result"}]}},
        ]
        transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        info = transcript.stat()
        context = {"trigger": "auto", "identity": "native-compact", "transcript": str(transcript),
                   "boundary_offset": info.st_size,
                   "transcript_identity": f"{info.st_dev}:{info.st_ino}"}
        with st.seat_lock(self.seat.key):
            st.write_card(self.seat, "claude", "session-A", "complete compact summary", cwd=self.cwd,
                          prompt_seq=st.read_prompt_seq(self.seat), origin="runtime-compact",
                          compact_context=context)
        with mock.patch.object(clear, "_start_helper", return_value=os.getpid()):
            clear.schedule_for_enqueue(self.seat, "claude", "session-A", self.cwd, compact_context=context)
        req = clear.read_reservation(self.seat.key)
        with st.seat_lock(self.seat.key):
            req["snapshot_state"] = "ready"  # these are peer-command checks after compact evidence is ready
            clear._write_reservation(req)
        return req, clear.reservation_path(self.seat.key), transcript


class NativeIdentityTest(NativeCase):
    def test_inherited_pane_does_not_borrow_its_card(self):
        os.environ["HERDR_PANE_ID"] = "another:pane"
        seat = st.resolve_seat("claude", self.cwd, sid="session-A")
        self.assertEqual(seat, self.seat)
        self.assertEqual(seat.sid, "")
        self.assertEqual(st.session_identity(seat), ("claude", "session-A"))
        self.assertEqual(seat.pane, "")
        self.assertNotEqual(seat.key, st._digest("pane", "another:pane"))

    def test_other_jobs_and_restart_have_distinct_seats(self):
        a = st.resolve_seat("claude", self.cwd)
        self.publish(jobId="8765abcd")
        b = st.resolve_seat("claude", self.cwd)
        self.assertNotEqual(a.key, b.key)
        self.publish(procStart="different-start")
        self.assertEqual(st.resolve_seat("claude", self.cwd).kind, "project")

    def test_shared_daemon_and_other_harnesses_stay_project(self):
        with mock.patch.object(native, "_caller_runtime", return_value=(self.own, True)):
            self.assertIsNone(native.caller_target("claude"))
        for harness in ("codex", "opencode"):
            self.assertIsNone(native.caller_target(harness))
            self.assertEqual(st.resolve_seat(harness, self.cwd).kind, "project")

    def test_promoted_spare_needs_a_live_exact_background_declaration(self):
        with mock.patch.object(native, "_caller_runtime", return_value=(self.own, True)), \
             mock.patch.object(Path, "read_bytes", return_value=b"claude bg-spare\0--bg-spare\0claim.sock\0"):
            self.assertEqual(native.caller_target("claude"), self.target)
            self.publish(kind="spare")
            self.assertIsNone(native.caller_target("claude"))

    def test_native_process_titles_are_services_not_physical_pane_owners(self):
        for title in (b"claude bg-spare", b"claude bg-pty-host"):
            with mock.patch.object(Path, "read_bytes", return_value=title + b"\0--internal\0"):
                self.assertEqual(pane_ownership._runtime(self.own[0]), ("claude", True))

    def test_live_requires_pid_start_job_kind_and_no_symlink(self):
        for fields in ({"pid": 0}, {"procStart": "wrong"}, {"jobId": "wrong"},
                       {"kind": "foreground"}, {"sessionId": ""}):
            original = dict(self.record)
            self.publish(**fields)
            self.assertIsNone(native.live(self.target), fields)
            self.record = original
            self.publish()
        other = self.registry.with_suffix(".other")
        self.registry.rename(other)
        self.registry.symlink_to(other)
        self.assertIsNone(native.live(self.target))

    def test_pid_identity_is_rechecked_after_registry_read(self):
        with mock.patch.object(native, "_process", side_effect=[self.own, None]):
            self.assertIsNone(native.live(self.target))

    def test_ambient_old_id_is_replaced_but_explicit_foreign_id_is_refused(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "old-id"
        self.assertEqual(st.resolve_caller("claude", None, self.cwd)[2], "session-A")
        self.assertIsNone(st.resolve_caller("claude", "other-session", self.cwd))

    def test_worker_hooks_still_write_nothing(self):
        os.environ["AGENT_DISPATCH_DEPTH"] = "1"
        self.assertEqual(st.run_hook("claude", "start", "session-A", cwd=self.cwd), "")
        self.assertFalse(st._ledger_path(self.seat).exists())

    def test_own_clear_during_compact_booking_gets_card_once_and_one_succession(self):
        # A person's own /clear while a /compact booking waits: the booking notes the new
        # session, its start records the one tidy succession edge, and the new conversation
        # receives the seat card once (no tidy typed the clear).
        req, _ = self.book()
        self.publish(sessionId="session-B")
        first = st.run_hook("claude", "start", "session-B", source="clear", cwd=self.cwd)
        self.assertEqual((clear.read_reservation(self.seat.key).get("observed") or {}).get("sid"), "session-B")
        self.assertEqual([row.get("from") for row in st._read_ledger_lines(
            st.session_seat(self.seat, "claude", "session-B")) if row.get("event") == "succession"], ["session-A"])
        self.assertIn("진행 중인 일", first)
        self.assertNotIn("진행 중인 일", st.run_hook("claude", "prompt", "session-A", cwd=self.cwd))
        self.assertEqual(st.resolve_seat("claude", self.cwd).key, self.seat.key)


class NativeScreenTest(unittest.TestCase):
    def screen(self, body):
        snap = native.Snapshot()
        snap.feed("\x1b[2J\x1b[H" + body + "\r\n────────────────\r\n")
        return snap.lines()

    def test_faint_placeholder_is_empty_but_rgb_text_is_a_draft(self):
        self.assertIsNone(peer._screen_ready("claude", self.screen("❯ \x1b[2mSuggestion\x1b[22m")))
        self.assertEqual(peer._screen_ready("claude", self.screen("❯ \x1b[38;2;2;136;136mTyped draft")), "draft")
        self.assertEqual(peer._screen_ready("claude", self.screen("❯ \x1b[38;5;2mTyped draft")), "draft")

    def test_cursor_repaints_and_multiline_draft(self):
        self.assertEqual(peer._screen_ready("claude", self.screen("❯\r\n  second line")), "draft")
        lines = self.screen("❯ stale\x1b[3G\x1b[K")
        self.assertIsNone(peer._screen_ready("claude", lines))

    def test_unknown_controls_or_missing_repaint_are_refused(self):
        snap = native.Snapshot(); snap.feed("❯ ")
        self.assertIsNone(snap.lines())
        self.assertIsNone(self.screen("❯ \x1b[2S"))
        self.assertIsNone(self.screen("❯ \x1b[38:2:1:2:3m"))

    def test_form_guard_remains_shared(self):
        self.assertEqual(peer._screen_ready("claude", self.screen("Enter to confirm\r\n❯")), "form-open")

    def test_incomplete_new_frame_is_not_certified_by_an_older_finished_frame(self):
        fd, writer = os.pipe()
        self.addCleanup(os.close, fd)
        self.addCleanup(os.close, writer)
        os.write(writer, "\x1b[2J\x1b[H\x1b[?2026hAttaching…\x1b[?2026l\x1b[?2026h\x1b[H❯".encode())
        self.assertIsNone(native.View(fd).read(timeout=0.3))

    def test_same_view_reads_a_draft_arriving_after_initial_repaint(self):
        fd, writer = os.pipe()
        self.addCleanup(os.close, fd)
        self.addCleanup(os.close, writer)
        os.write(writer, "\x1b[?2026h\x1b[2J\x1b[H❯ \r\n────────────────\x1b[?2026l".encode())
        view = native.View(fd)
        self.assertIsNone(peer._screen_ready("claude", view.read(timeout=1)))
        os.write(writer, b"\x1b[?2026h\x1b[1;3Htyped\x1b[?2026l")
        self.assertEqual(peer._screen_ready("claude", view.read(timeout=1)), "draft")


FIXTURES = HERE / "fixtures" / "native_attach"
REAL_VIEW_READ = native.View.read


def real_chunks(name):
    """`(seconds since attach, bytes)` of one screen captured from a real `claude attach`.

    Claude 2.1.327, isolated HOME and loopback model, private PTY of 40x120; only the
    loopback model's fake conversation is on these screens.
    """
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    return [(at, base64.b64decode(raw)) for at, raw in data["chunks"]]


def replay(test, name, *, scale=1.0, until=None):
    """A pipe fed the real chunks at their real pacing (times times ``scale``); it stays open after."""
    rfd, wfd = os.pipe()
    test.addCleanup(os.close, rfd)
    stop = threading.Event()

    def feed():
        start = time.monotonic()
        for at, part in real_chunks(name):
            if until is not None and at > until:
                break
            if stop.wait(max(0.0, start + at * scale - time.monotonic())):
                return
            os.write(wfd, part)
    thread = threading.Thread(target=feed, daemon=True)
    thread.start()

    def finish():
        stop.set(); thread.join(); os.close(wfd)
    test.addCleanup(finish)
    return rfd


class NativeRealAttachTest(unittest.TestCase):
    """The view must read what a real `claude attach` prints, not a hand-made frame."""

    def setUp(self):
        # The fixtures' repaints end within 0.15 s of the attach; the real quiet window is longer.
        p = mock.patch.object(native.View, "QUIET", 0.3)
        p.start()
        self.addCleanup(p.stop)

    def test_real_output_has_no_synchronized_update_marker_so_the_old_gate_never_opened(self):
        for name in ("idle", "draft", "working", "form"):
            raw = b"".join(part for _at, part in real_chunks(name))
            self.assertNotIn(b"?2026", raw, name)
            # The rule View.read applied before: the last `?2026l` after the last `?2026h`.
            self.assertFalse(raw.rfind(b"\x1b[?2026l") > raw.rfind(b"\x1b[?2026h"), name)
            self.assertIn(b"\x1b[2J", raw)

    def test_an_idle_screen_with_an_empty_input_line_is_read_and_ready(self):
        view = native.View(replay(self, "idle"))
        lines = view.read(timeout=5)
        self.assertIsNotNone(lines)
        self.assertEqual(view.why, "")
        self.assertIsNone(peer._screen_ready("claude", lines))

    def test_text_in_the_input_line_is_a_draft_and_is_not_ready(self):
        # A person's own window attached to the same session is typing.
        lines = native.View(replay(self, "draft")).read(timeout=5)
        self.assertIsNotNone(lines)
        self.assertEqual(peer._screen_ready("claude", lines), "draft")

    def test_an_open_selection_list_is_not_ready(self):
        lines = native.View(replay(self, "form")).read(timeout=5)
        self.assertIsNotNone(lines)
        self.assertEqual(peer._screen_ready("claude", lines), "form-open")

    def test_a_working_session_keeps_repainting_and_is_never_taken_as_finished(self):
        # Real pacing, 3 s of a held turn compressed to 1.2 s: the spinner's gaps stay under QUIET.
        with mock.patch.object(native.View, "QUIET", 0.3):
            view = native.View(replay(self, "working", scale=0.4, until=3.0))
            self.assertIsNone(view.read(timeout=1.0))
        self.assertEqual(view.why, "not-quiet")

    def test_what_a_read_was_waiting_for_is_named(self):
        rfd, wfd = os.pipe()
        self.addCleanup(os.close, rfd); self.addCleanup(os.close, wfd)
        view = native.View(rfd)
        self.assertIsNone(view.read(timeout=0.4))
        self.assertEqual(view.why, "no-output")
        os.write(wfd, b"\x1b[?2026h\x1b[2J\x1b[H\xe2\x9d\xaf")             # a frame opened, never closed
        self.assertIsNone(view.read(timeout=0.8))
        self.assertEqual(view.why, "frame-open")
        os.write(wfd, b"\x1b[?2026l")
        self.assertIsNotNone(view.read(timeout=0.8))
        self.assertEqual(view.why, "")
        for payload, why in ((b"Attaching...", "no-full-repaint"),
                             (b"\x1b[2J\x1b[HAttaching...", "no-input-line"),
                             (b"\x1b[2J\x1b[2S\xe2\x9d\xaf", "undecodable-control")):
            r, w = os.pipe()
            self.addCleanup(os.close, r); self.addCleanup(os.close, w)
            os.write(w, payload)
            v = native.View(r)
            self.assertIsNone(v.read(timeout=1.0), payload)
            self.assertEqual(v.why, why, payload)
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        os.write(w, b"\x1b[2J"); os.close(w)
        v = native.View(r)
        self.assertIsNone(v.read(timeout=1.0))
        self.assertEqual(v.why, "attach-closed")

    def test_the_attacher_is_held_until_the_session_answers_the_typed_line(self):
        # Measured on 2.1.327: closing the PTY right after the write ended the attacher before it
        # forwarded the keys, so the typed /compact never ran.
        fd, writer = os.pipe()
        self.addCleanup(os.close, fd); self.addCleanup(os.close, writer)
        # Read the clock before arming the answer: starting the timer's thread takes a few
        # hundred microseconds, and its 0.2 s already runs during them.
        started = time.monotonic()
        threading.Timer(0.2, os.write, (writer, b"\x1b[2J repaint")).start()
        native.keep_open_after_send(fd, limit=3.0)
        self.assertGreaterEqual(time.monotonic() - started, 0.2 + 0.3)      # the answer, then quiet
        self.assertLess(time.monotonic() - started, 2.0)
        started = time.monotonic()
        native.keep_open_after_send(fd, limit=0.5)                           # no answer: bounded
        self.assertGreaterEqual(time.monotonic() - started, 0.45)
        native.keep_open_after_send(99999, limit=0.5)                        # a closed PTY ends it at once

    def test_a_bracketed_repaint_still_needs_its_frame_closed(self):
        # Another terminal or version that brackets frames keeps the stricter rule.
        fd, writer = os.pipe()
        self.addCleanup(os.close, fd); self.addCleanup(os.close, writer)
        os.write(writer, "\x1b[?2026h\x1b[2J\x1b[H❯ \r\n────────────────".encode())
        view = native.View(fd)
        self.assertIsNone(view.read(timeout=1.2))                       # quiet, but the frame is open
        os.write(writer, b"\x1b[?2026l")
        self.assertIsNotNone(view.read(timeout=1.0))


class NativeCommandTest(NativeCase):
    def prepare_transport(self, screen=None):
        """`screen`: a captured fixture name (or raw bytes) the attachment prints; None mocks the read."""
        from tools.fleet import collectors
        from tools.fleet.model import Session
        from tools.fleet.refresh import LiveSnapshot
        # The Python fixture process represents this observed native session;
        # it is not itself a Claude process for the real census to discover.
        def observed_routes(**kwargs):
            return LiveSnapshot(sessions=[Session(harness="claude", session_id=self.record["sessionId"],
                pid=self.own[0], liveness=self.record["status"])],
                observations={"basic": {"state": "ok", "all_new": True,
                    "generation_identity": "native-fixture"},
                    "required-details": {"state": "ok", "all_new": True,
                        "generation_identity": "native-fixture"}})
        self.patch(collectors, "collect_all", side_effect=observed_routes)
        proc = mock.Mock(); proc.poll.return_value = None
        @contextlib.contextmanager
        def attached(_target):
            if screen is None:
                yield 99, proc
                return
            rfd, wfd = os.pipe()    # the real view over bytes a real attach printed; held open, so quiet
            os.write(wfd, screen if isinstance(screen, bytes) else b"".join(p for _at, p in real_chunks(screen)))
            try:
                yield rfd, proc
            finally:
                os.close(rfd); os.close(wfd)
        self.attach = self.patch(native, "attachment", side_effect=attached)
        if screen is None:
            self.view = self.patch(native.View, "read", return_value=[[("❯", False)], [("─", False)]])
        else:
            self.patch(native.View, "QUIET", new=0.1)
            # The real read, with its 10 s first look shortened so a screen that never comes stays quick.
            self.patch(native.View, "read", new=lambda view, timeout=10: REAL_VIEW_READ(view, timeout=min(timeout, 1.0)))
        proxy = SimpleNamespace(**vars(os))
        self.write = proxy.write = mock.Mock()
        self.patch(native, "os", new=proxy)
        self.patch(native, "idle_reason", return_value="")
        return proc

    def run_command(self, req, path, *, continuing=False, ready=None):
        return native.command(req, path, req["nonce"], continuing=continuing,
                              screen_ready=ready or (lambda *_: None))

    def book_idle_card(self):
        req, path = self.book()
        with st.seat_lock(self.seat.key):
            held = clear.read_reservation(self.seat.key)
            held.update(origin="idle", followup_kind="status-only", snapshot_state="ready",
                        idle={"identity": "idle-event", "due_at": time.time() - 1, "tokens": 200000,
                              "min_tokens": 200000,
                              "compaction": clear.compaction_position(self.seat, "claude", "session-A")})
            clear._write_reservation(held)
        return clear.read_reservation(self.seat.key), path

    def test_real_attach_bytes_type_compact_only_on_an_idle_empty_screen(self):
        # Screens a real `claude attach` printed, through the real view and the real readiness
        # judgement: only the idle, empty input line gets /compact, and exactly once.
        cases = (("idle", ("unverified", "compact-pending")),
                 ("draft", ("skipped", "draft")),
                 ("form", ("skipped", "form-open")))
        for name, expected in cases:
            with self.subTest(screen=name):
                self.reset_tidy(); self.publish(sessionId="session-A")
                req, path = self.book(); self.prepare_transport(screen=name)
                self.write.side_effect = lambda fd, text: len(text)
                with mock.patch.object(native, "keep_open_after_send") as held:
                    result = self.run_command(req, path, ready=peer._screen_ready)
                self.assertEqual((result["cleared"], result["reason"]), expected)
                if name == "idle":
                    self.write.assert_called_once()
                    self.assertEqual(self.write.call_args.args[1], b"/compact\r")
                    held.assert_called_once()     # the attacher stays up until the session answers
                else:
                    self.write.assert_not_called()
                    self.assertNotIn("clear_claim", clear.read_reservation(self.seat.key))

    def test_a_working_session_is_held_by_its_state_even_though_its_screen_shows_an_empty_input_line(self):
        # The picture of a working session has an empty input line below the spinner; what
        # keeps /compact out is the session's own busy state, checked before and after the read.
        raw = b"".join(part for _at, part in real_chunks("working"))
        snap = native.Snapshot(); snap.feed(raw.decode("utf-8", "replace"))
        self.assertIsNone(peer._screen_ready("claude", snap.lines()))
        req, path = self.book(); self.prepare_transport(screen="working")
        self.patch(native, "idle_reason", return_value="not-idle-native")
        self.write.side_effect = lambda fd, text: len(text)
        result = self.run_command(req, path, ready=peer._screen_ready)
        self.assertEqual((result["cleared"], result["reason"]), ("skipped", "not-idle-native"))
        self.write.assert_not_called()
        # ...and a turn that starts between the read and the write is caught by the second look.
        self.reset_tidy(); self.publish(sessionId="session-A")
        req, path = self.book(); self.prepare_transport(screen="idle")
        states = iter(["", "", "not-idle-native"])
        self.patch(native, "idle_reason", side_effect=lambda *_a: next(states, "not-idle-native"))
        result = self.run_command(req, path, ready=peer._screen_ready)
        self.assertEqual((result["cleared"], result["reason"]), ("skipped", "not-idle-native"))
        self.write.assert_not_called()

    def test_screen_unknown_says_what_the_read_was_waiting_for(self):
        req, path = self.book(); self.prepare_transport(screen=b"")
        result = self.run_command(req, path, ready=peer._screen_ready)
        self.assertEqual((result["cleared"], result["reason"], result["detail"]),
                         ("skipped", "screen-unknown", "no-output"))
        self.write.assert_not_called()

    def test_idle_card_on_real_screens(self):
        for name, accepted, reason in (("draft", "queued", "draft"), ("form", "queued", "form-open"),
                                       ("idle", "true", "")):
            with self.subTest(screen=name):
                self.reset_tidy(); self.publish(sessionId="session-A")
                req, path = self.book_idle_card(); self.prepare_transport(screen=name)
                result = native.idle_card_request(req, path, req["nonce"], screen_ready=peer._screen_ready)
                self.assertEqual((result["accepted"], result["reason"]), (accepted, reason))
                self.write.assert_not_called()
        self.reset_tidy(); self.publish(sessionId="session-A")
        req, path = self.book_idle_card(); self.prepare_transport(screen=b"")
        result = native.idle_card_request(req, path, req["nonce"], screen_ready=peer._screen_ready)
        self.assertEqual(result, {"accepted": "queued", "reason": "screen-unknown", "detail": "no-output"})

    def test_deferred_snapshot_is_unsent_and_the_same_booking_compacts_after_recovery(self):
        req, path = self.book(); self.prepare_transport()
        held = clear.read_reservation(self.seat.key)
        held["snapshot_state"] = "deferred"
        clear._write_reservation(held)
        result = self.run_command(held, path)
        self.assertEqual((result["cleared"], result["reason"]), ("queued", "snapshot-pending"))
        self.write.assert_not_called()
        self.assertNotIn("clear_claim", clear.read_reservation(self.seat.key))
        held["snapshot_state"] = "not-applicable"
        clear._write_reservation(held)
        self.write.side_effect = lambda fd, text: len(text)
        result = self.run_command(held, path)
        self.assertEqual((result["cleared"], result["reason"]), ("unverified", "compact-pending"))
        self.write.assert_called_once_with(99, b"/compact\r")

    def test_compact_once_in_the_same_session_and_leave_confirmation_to_the_helper(self):
        req, path = self.book(); self.prepare_transport()
        transcript = self.iso.claude_dir / "projects" / "-fixture" / "session-A.jsonl"
        def sent(fd, text):
            self.assertEqual(text, b"/compact\r")
            claim = clear.read_reservation(self.seat.key)["clear_claim"]
            self.assertEqual((claim["command"], claim["transcript"], claim["offset"]),
                             ("compact", str(transcript), transcript.stat().st_size))
            return len(text)
        self.write.side_effect = sent
        result = self.run_command(req, path)
        self.assertEqual((result["cleared"], result["reason"]), ("unverified", "compact-pending"))
        self.assertFalse(result.get("new_session"))
        self.write.assert_called_once()
        self.assertEqual(native.live(self.target)["sessionId"], "session-A")
        held = clear.read_reservation(self.seat.key)
        self.assertFalse(clear.compact_confirmed(held))
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "system", "subtype": "compact_boundary",
                                     "sessionId": "session-A"}) + "\n")
        self.assertTrue(clear.compact_confirmed(held))

    def test_unreadable_source_after_clear_claim_keeps_claim_and_rechecks_screen_before_one_write(self):
        for source in ("card", "frontier"):
            with self.subTest(source=source):
                self.publish(sessionId="session-A")
                req, path = self.book(); self.prepare_transport()
                logical = st.session_seat(self.seat, "claude", "session-A")
                source_path = st.card_json_path(logical) if source == "card" else st._prompt_seq_path(logical)
                original = source_path.read_bytes() if source_path.exists() else None
                source_path.parent.mkdir(parents=True, exist_ok=True)
                reads, claims = [], []
                lines = [[("❯", False)], [("─", False)]]
                def read(*_args, **_kwargs):
                    reads.append(1)
                    if len(reads) == 2:
                        claims.append(clear.read_reservation(self.seat.key)["clear_claim"])
                        source_path.write_bytes(b'\xff')
                    return lines
                def restore(_delay):
                    self.write.assert_not_called()
                    held = clear.read_reservation(self.seat.key)
                    self.assertEqual(held["clear_claim"], claims[0])
                    self.assertEqual(held["nonce"], req["nonce"])
                    if original is None:
                        source_path.unlink()
                    else:
                        source_path.write_bytes(original)
                self.view.side_effect = read
                self.write.side_effect = lambda fd, text: len(text)
                with mock.patch.object(native.time, "sleep", side_effect=restore):
                    result = self.run_command(req, path)
                self.assertEqual((result["cleared"], result["reason"]), ("unverified", "compact-pending"))
                self.write.assert_called_once_with(99, b"/compact\r")
                self.assertEqual(len(reads), 3)
                self.assertEqual(clear.read_reservation(self.seat.key)["clear_claim"], claims[0])

    def test_unreadable_card_after_continue_claim_retains_it_until_one_native_write(self):
        req, path = self.book(continuing=True); self.prepare_transport()
        logical = st.session_seat(self.seat, "claude", "session-A")
        card_path = st.card_json_path(logical)
        original = card_path.read_bytes()
        lines = [[("❯", False)], [("─", False)]]
        reads, claims = [], []
        def read(*_args, **_kwargs):
            reads.append(1)
            if len(reads) == 2:
                claims.append(clear.read_reservation(self.seat.key)["continued"])
                card_path.write_bytes(b'\xff')
            return lines
        def restore(_delay):
            self.write.assert_not_called()
            self.assertEqual(clear.read_reservation(self.seat.key)["continued"], claims[0])
            card_path.write_bytes(original)
        def sent(fd, text):
            st.run_hook("claude", "prompt", "session-A", cwd=self.cwd)
            return len(text)
        self.view.side_effect = read
        self.write.side_effect = sent
        with mock.patch.object(native.time, "sleep", side_effect=restore):
            result = self.run_command(req, path, continuing=True)
        self.assertEqual(result["continued"], "true")
        self.write.assert_called_once_with(99, (clear.CONTINUE_TEXT + "\r").encode())
        self.assertEqual(len(reads), 3)
        self.assertEqual(clear.read_reservation(self.seat.key)["continued"]["claim_id"], claims[0]["claim_id"])

    def test_continue_uses_one_strict_card_observation_and_recovers_before_or_after_claim(self):
        for boundary in ("before-claim", "after-claim"):
            with self.subTest(boundary=boundary):
                self.reset_tidy()
                self.publish(sessionId="session-A")
                req, path = self.book(continuing=True)
                self.prepare_transport()
                card_path = st.card_json_path(st.session_seat(self.seat, "claude", "session-A"))
                original = card_path.read_bytes()
                real_read = st.read_latest_card
                lost, waits, claims = [], [], []
                def read(seat):
                    card = real_read(seat)
                    held = clear.read_reservation(self.seat.key)
                    sending = (held.get("continued") or {}).get("state") == "sending"
                    if card and not lost and sending == (boundary == "after-claim"):
                        lost.append(1)
                        claims.append(held.get("continued"))
                        card_path.write_bytes(b'\xff')
                    return card
                def restore(_delay):
                    waits.append(1)
                    self.write.assert_not_called()
                    self.assertEqual(clear.read_reservation(self.seat.key)["nonce"], req["nonce"])
                    if boundary == "after-claim":
                        self.assertEqual(clear.read_reservation(self.seat.key)["continued"], claims[0])
                    card_path.write_bytes(original)
                def sent(_fd, data):
                    st.run_hook("claude", "prompt", "session-A", cwd=self.cwd)
                    return len(data)
                self.write.side_effect = sent
                def continuer(path, nonce, _pane):
                    held, reason = clear.validate_continue(path, nonce)
                    if not held:
                        return {"continued": "skipped", "reason": reason}
                    return native.command(held, path, nonce, continuing=True, screen_ready=lambda *_: None)
                with mock.patch.object(st, "read_latest_card", side_effect=read), \
                     mock.patch.object(native.time, "sleep", side_effect=restore):
                    self.assertEqual(clear._continue(self.seat.key, req["nonce"], continuer, sleep=restore), "continued")
                self.assertEqual(len(waits), 1)
                self.write.assert_called_once()
                held = clear.read_reservation(self.seat.key)
                self.assertEqual(held["continued"]["state"], "sent")
                if boundary == "after-claim":
                    self.assertEqual(held["continued"]["claim_id"], claims[0]["claim_id"])
                self.assertEqual(held["nonce"], req["nonce"])

    def test_continue_strict_observation_preserves_absence_replacement_handoff_and_input_protections(self):
        for change in ("absent", "replaced", "handed-off", "new-input", "unreadable-expiry"):
            with self.subTest(change=change):
                self.reset_tidy()
                self.publish(sessionId="session-A")
                req, path = self.book(continuing=True)
                self.prepare_transport()
                booked = clear._booked_seat(req, self.seat.key)
                card_path = st.card_json_path(booked)
                if change == "absent":
                    card_path.unlink()
                    reason = "card-changed"
                elif change in {"replaced", "handed-off"}:
                    card = st.read_latest_card(booked)
                    if change == "replaced": card["generation"] += 1
                    else: card["handed_off"] = True
                    st.atomic_write_json(card_path, card)
                    reason = "card-changed" if change == "replaced" else "handed-off"
                elif change == "new-input":
                    st.bump_prompt_seq(booked, "claude", "session-A", st.now_epoch())
                    reason = "new-input"
                else:
                    card_path.write_bytes(b'\xff')
                    reason = "expired"
                now = st.now_epoch()
                clock = [now]
                def advance(delay): clock[0] += delay
                with mock.patch.object(st, "now_epoch", side_effect=lambda: clock[0]):
                    self.assertEqual(clear._continue(self.seat.key, req["nonce"], mock.Mock(), sleep=advance), "cleared")
                held = clear.read_reservation(self.seat.key)
                self.assertEqual((held["continued"]["state"], held["continued"]["reason"]), ("skipped", reason))
                self.assertEqual(held["continued"]["deadline"], req["continued"]["deadline"])
                self.write.assert_not_called()

    def test_continue_verified_absence_is_no_card_when_no_generation_was_booked(self):
        req, path = self.book(continuing=True)
        card_path = st.card_json_path(clear._booked_seat(req, self.seat.key))
        card_path.unlink()
        req["card_generation"] = 0
        clear._write_reservation(req)
        self.assertEqual(clear.validate_continue(path, req["nonce"])[1], "no-card")

    def test_unavailable_zero_frontier_and_io_errors_never_authorize_clear(self):
        req, path = self.book()
        logical = st.session_seat(self.seat, "claude", "session-A")
        frontier = st._prompt_seq_path(logical)
        frontier.parent.mkdir(parents=True, exist_ok=True)
        frontier.symlink_to(frontier.parent / "unavailable-target")
        self.assertEqual(clear.validate_request(path, req["nonce"])[1], "idle-card-observation-unavailable")
        frontier.unlink()
        with mock.patch.object(st, "read_latest_card", side_effect=PermissionError("unreadable")):
            self.assertEqual(clear.validate_request(path, req["nonce"])[1], "idle-card-observation-unavailable")
        self.assertIsNotNone(clear.validate_request(path, req["nonce"])[0])
        self.assertEqual(clear.read_reservation(self.seat.key)["status"], "reserved")

    def test_idle_card_request_queues_one_offscreen_card_for_the_exact_attachment(self):
        req, path = self.book()
        now = time.time()
        with st.seat_lock(self.seat.key):
            held = clear.read_reservation(self.seat.key)
            held.update(origin="idle", followup_kind="status-only", snapshot_state="ready",
                        idle={"identity": "idle-event", "due_at": now - 1, "tokens": 200000,
                              "min_tokens": 200000,
                              "compaction": clear.compaction_position(self.seat, "claude", "session-A")})
            clear._write_reservation(held)
        req = clear.read_reservation(self.seat.key)
        self.prepare_transport()

        result = native.idle_card_request(req, path, req["nonce"], screen_ready=lambda *_: None)
        self.assertEqual(result["accepted"], "true")
        self.write.assert_not_called()
        held = clear.read_reservation(self.seat.key)
        self.assertEqual(held["idle_request"]["state"], "preparing")
        self.assertEqual(held["idle_request"]["source"], "memory-helper")
        import session_tidy_runner
        item = session_tidy_runner.read_item(held["queue_id"])
        self.assertEqual(item["seat"]["native"]["job"], self.target["job"])
        self.assertNotIn("arrival", held["idle_request"])
        again = native.idle_card_request(req, path, req["nonce"], screen_ready=lambda *_: None)
        self.assertEqual(again["accepted"], "skipped")
        self.assertEqual(clear.read_reservation(self.seat.key)["queue_id"], item["id"])
        self.write.assert_not_called()

    def test_idle_card_request_native_transport_uses_the_bound_job_once(self):
        req, path = self.book()
        now = time.time()
        with st.seat_lock(self.seat.key):
            held = clear.read_reservation(self.seat.key)
            held.update(origin="compact", compact={"identity": "compact-native",
                        "card_request_required": True, "turn_end_observed": True}, followup_kind="status-only", snapshot_state="ready",
                        idle={"identity": "idle-native", "due_at": now - 1, "tokens": 200000,
                              "min_tokens": 200000,
                              "compaction": clear.compaction_position(self.seat, "claude", "session-A")})
            clear._write_reservation(held)
        req = clear.read_reservation(self.seat.key)
        self.prepare_transport()

        def submitted(fd, data):
            self.assertEqual(fd, 99)
            self.assertIn(st.reply_card_markers(req["nonce"])[0].encode("utf-8"), data)
            current = clear.read_reservation(self.seat.key)
            with st.seat_lock(self.seat.key):
                current["idle_request"] = {**current["idle_request"], "state": "arrived",
                                           "arrival": {"harness": "claude", "sid": "session-A",
                                                       "at": time.time(), "prompt_seq": 0}}
                clear._write_reservation(current)
            return len(data)

        self.write.side_effect = submitted
        result = native.idle_card_request(req, path, req["nonce"], screen_ready=lambda *_: None)
        self.assertEqual(result["accepted"], "true")
        self.write.assert_called_once()
        self.assertEqual(clear.read_reservation(self.seat.key)["idle_request"]["state"], "sent")

    def test_draft_and_form_never_send(self):
        req, path = self.book(); self.prepare_transport()
        for reason in ("draft", "form-open", "draft-unknown"):
            self.assertEqual(self.run_command(req, path, ready=lambda *_, r=reason: r)["reason"], reason)
        self.write.assert_not_called()

    def test_new_prompt_or_superseded_card_never_sends(self):
        req, path = self.book(); self.prepare_transport()
        st.run_hook("claude", "prompt", "session-A", cwd=self.cwd)
        self.assertEqual(self.run_command(req, path)["reason"], "new-input")
        self.write.assert_not_called()

    def test_native_compact_never_sends_on_tool_result_then_sends_after_end_turn(self):
        req, path, transcript = self.book_compact()
        self.prepare_transport()
        pending = self.run_command(req, path)
        self.assertEqual(pending["reason"], "compact-pending")
        self.write.assert_not_called()
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "uuid": "a-final",
                                     "message": {"stop_reason": "end_turn", "content": [
                                         {"type": "text", "text": "최종 응답"}]}}) + "\n")
        self.write.side_effect = lambda fd, text: len(text)
        result = self.run_command(req, path)
        self.assertEqual((result["cleared"], result["reason"]), ("unverified", "compact-pending"))
        self.write.assert_called_once_with(99, b"/compact\r")

    def test_native_compact_rechecks_transcript_after_claim_before_send(self):
        req, path, transcript = self.book_compact()
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "uuid": "a-final",
                                     "message": {"stop_reason": "end_turn", "content": [
                                         {"type": "text", "text": "완료"}]}}) + "\n")
        self.prepare_transport()
        reads = [0]

        def screen(*_args, **_kwargs):
            reads[0] += 1
            if reads[0] == 2:
                with transcript.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"type": "user", "uuid": "u-late", "message": {
                        "content": [{"type": "text", "text": "새 입력"}]}}) + "\n")
            return [[("❯", False)], [("─", False)]]

        self.view.side_effect = screen
        result = self.run_command(req, path)
        self.assertEqual(result["reason"], "compact-pending")
        self.write.assert_not_called()

    def test_changed_target_is_refused_before_attach(self):
        req, path = self.book()
        self.publish(jobId="another-job")
        with mock.patch.object(native, "attachment") as attach:
            self.assertEqual(self.run_command(req, path)["reason"], "target-changed")
            attach.assert_not_called()

    def test_partial_send_is_unverified_and_never_retried(self):
        req, path = self.book(); self.prepare_transport()
        self.write.return_value = 1
        self.assertEqual(self.run_command(req, path)["cleared"], "unverified")
        self.write.assert_called_once()

    def test_continue_once_after_real_card_receipt(self):
        # 2026-11-10: the continue goes to the same compacted session; its own prompt
        # hook carries the card.
        req, path = self.book(continuing=True); self.prepare_transport()
        delivered = []
        def sent(fd, text):
            self.assertEqual(text, (clear.CONTINUE_TEXT + "\r").encode())
            delivered.append(st.run_hook("claude", "prompt", "session-A", cwd=self.cwd,
                                         prompt_text=clear.CONTINUE_TEXT))
            return len(text)
        self.write.side_effect = sent
        self.assertEqual(self.run_command(req, path, continuing=True)["continued"], "true")
        self.assertEqual(self.run_command(req, path, continuing=True)["reason"], "superseded")
        self.write.assert_called_once()
        self.assertIn("진행 중인 일", delivered[0])

    def test_continue_is_not_typed_when_a_prompt_already_took_the_card(self):
        req, path = self.book(continuing=True); self.prepare_transport()
        self.assertIn("진행 중인 일", st.run_hook("claude", "prompt", "session-A", cwd=self.cwd))
        result = self.run_command(req, path, continuing=True)
        self.assertEqual(result["continued"], "skipped")
        self.write.assert_not_called()

    def test_draft_after_continue_claim_releases_only_unsent_claim(self):
        req, path = self.book(continuing=True); self.prepare_transport()
        ready = mock.Mock(side_effect=[None, "draft"])
        result = self.run_command(req, path, continuing=True, ready=ready)
        # As on the pane path (RV-PR1931 (4)): it waits unbound and the helper asks again.
        self.assertEqual((result["continued"], result["reason"]), ("queued", "draft"))
        held = clear.read_reservation(self.seat.key)["continued"]
        self.assertEqual(held["state"], "pending")
        self.assertNotIn("transfer_ref", held)
        self.write.assert_not_called()

    def test_a_draft_on_the_private_connection_holds_the_continue_and_it_is_typed_once_cleared(self):
        # RV-PR1931 (4): Claude's private connection answered `skipped` for writing already in the
        # box, and the helper asks again only for `queued`: the continue never came after the
        # person cleared the box. It now waits like the pane path, then is typed once.
        req, path = self.book(continuing=True); self.prepare_transport()
        ready = mock.Mock(side_effect=["draft", None, None])

        def sent(fd, text):
            st.run_hook("claude", "prompt", "session-A", cwd=self.cwd, prompt_text=clear.CONTINUE_TEXT)
            return len(text)
        self.write.side_effect = sent
        results, slept = [], []

        def continuer(request, nonce, _pane):
            held, why = clear.validate_continue(request, nonce)
            if not held:
                return {"continued": "skipped", "reason": why}
            results.append(native.command(held, request, nonce, continuing=True, screen_ready=ready))
            return results[-1]
        self.assertEqual(clear._continue(self.seat.key, req["nonce"], continuer, sleep=slept.append,
                                         ask_again=True), "continued")
        self.assertEqual((results[0]["continued"], results[0]["reason"]), ("queued", "draft"))
        self.assertNotIn("claim_id", results[0])                 # no claim was taken for it
        self.assertEqual(slept, [clear.CONTINUE_INPUT_RETRY_SEC])
        self.write.assert_called_once_with(99, (clear.CONTINUE_TEXT + "\r").encode())
        self.assertEqual(clear.read_reservation(self.seat.key)["continued"]["state"], "sent")

    def held_claim_on_the_private_connection(self, second_look):
        """The private connection claims the continue, then its second look answers ``second_look()``.
        Returns (the command's result, the continuing session's seat)."""
        req, path = self.book(continuing=True); self.prepare_transport()
        looks = []

        def ready(*_a):
            looks.append(1)
            return None if len(looks) == 1 else second_look()
        result = self.run_command(req, path, continuing=True, ready=ready)
        self.write.assert_not_called()
        return result, st.session_seat(self.seat, "claude", "session-A")

    def test_a_held_claim_stays_released_when_the_booking_then_ends(self):
        # Scene 9 (round 4, yellow 1): the private connection let its claim go for a draft
        # (`released`), and the continue was then settled (its window ended); the settle wrote
        # `unverified` over the claim, so the person's own `이어서해` read as the tidy's claim.
        result, caller = self.held_claim_on_the_private_connection(lambda: "draft")
        self.assertEqual((result["continued"], result["reason"]), ("queued", "draft"))
        claim_id = result["claim_id"]
        self.assertEqual(st.tidy_claim_by_id(caller, claim_id)["state"], "released")
        with st.seat_lock(self.seat.key):
            held = clear.read_reservation(self.seat.key)
            held["continued"]["deadline"] = time.time() - 1
            clear._write_reservation(held)
        self.assertEqual(clear.settle_unsent_continue("claude", "session-A"), 1)
        self.assertEqual(clear.read_reservation(self.seat.key)["continued"]["state"], "skipped")
        self.assertEqual(st.tidy_claim_by_id(caller, claim_id)["state"], "released")
        st.run_hook("claude", "prompt", "session-A", cwd=self.cwd, prompt_text=clear.CONTINUE_TEXT)
        self.assertEqual(st.prompt_state(caller)["source"], "real")

    def test_a_claim_let_go_after_a_newer_booking_was_written_ends_released(self):
        # Scene 9 (round 4, yellow 2): after the private connection's claim, a newer booking of the
        # same session was written before its second look; the release stopped before the ledger,
        # so the claim stayed `sending` and the person's own `이어서해` read as the tidy's claim.
        def newer_booking_then_draft():
            with st.seat_lock(self.seat.key):
                old = clear.read_reservation(self.seat.key)
                clear._write_reservation({**{key: old[key] for key in ("schema", "seat", "harness", "sid", "cwd")},
                                          "nonce": "n3wer", "status": "reserved", "created": time.time(),
                                          "deadline": time.time() + 600, "prompt_seq": old["prompt_seq"],
                                          "card_generation": old["card_generation"], "continue_off": False})
            return "draft"
        result, caller = self.held_claim_on_the_private_connection(newer_booking_then_draft)
        self.assertEqual((result["continued"], result["reason"]), ("skipped", "superseded"))
        self.assertEqual(clear.read_reservation(self.seat.key)["nonce"], "n3wer")    # left as it is
        self.assertEqual(st.tidy_claim_by_id(caller, result["claim_id"])["state"], "released")
        st.run_hook("claude", "prompt", "session-A", cwd=self.cwd, prompt_text=clear.CONTINUE_TEXT)
        self.assertEqual(st.prompt_state(caller)["source"], "real")

    def test_another_session_after_send_cannot_confirm_the_continue_prompt(self):
        req, path = self.book(continuing=True); self.prepare_transport()
        def sent(fd, text):
            self.publish(sessionId="session-C")
            st.run_hook("claude", "prompt", "session-C", cwd=self.cwd)
            return len(text)
        self.write.side_effect = sent
        self.assertEqual(self.run_command(req, path, continuing=True)["continued"], "unverified")
        self.write.assert_called_once()

    def test_prompt_during_final_screen_read_cancels_clear_and_continue(self):
        for continuing in (False, True):
            with self.subTest(continuing=continuing):
                req, path = self.book(continuing=continuing)
                self.prepare_transport()
                lines = [[("❯", False)], [("─", False)]]
                count = 0
                def read(*args, **kwargs):
                    nonlocal count
                    count += 1
                    if count == 2:
                        st.run_hook("claude", "prompt", "session-A", cwd=self.cwd)
                    return lines
                self.view.side_effect = read
                result = self.run_command(req, path, continuing=continuing)
                self.assertEqual(result["reason"], "new-input")
                self.write.assert_not_called()
                if continuing:
                    self.assertEqual(clear.read_reservation(self.seat.key)["continued"]["state"], "pending")

    def test_native_logical_handoff_does_not_acquire_physical_authority(self):
        import dispatch_seat_handover as handover
        with mock.patch.object(native, "attachment") as physical:
            row = handover.record_retire_handover("before", "claude", "session-A", "claude")
        self.assertEqual((st._handover_origin(row), row["sid"], row["bindings"]), (("claude", "before"), "session-A", []))
        physical.assert_not_called()


class NativeRPCWaitTest(NativeCase):
    """Actual helper -> subprocess -> steward -> native command, with private I/O."""

    CHILD = r'''
import contextlib, importlib.util, json, os, signal, sys, time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import session_tidy as st
import session_tidy_clear as clear
import session_tidy_native as native
config = json.loads(Path(__file__).with_suffix('.json').read_text())
spec = importlib.util.spec_from_file_location('rpc_steward', config['steward'])
peer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(peer)
args = peer.build_parser().parse_args(sys.argv[1:])
req, seat, reason = clear._booking_at(Path(args.request))
assert req is not None, reason
continuing = sys.argv[1] == 'continue'
source = st.card_json_path(seat)
original = source.read_bytes()
events = Path(config['events'])
def emit(kind, **data):
    with events.open('a') as stream:
        stream.write(json.dumps({'event': kind, 'pid': os.getpid(), **data}) + '\n')
claim = None
reads = 0
started = None
restored = False
real_sleep = time.sleep
def held_claim():
    held = clear.read_reservation(req['seat']['key'])
    return held.get('continued' if continuing else 'clear_claim')
@contextlib.contextmanager
def attached(_target):
    try: yield 99, SimpleNamespace(poll=lambda: None)
    finally: emit('attachment-closed')
def read(*_args, **_kwargs):
    global reads, claim, started
    reads += 1
    if reads == 2:
        claim = held_claim()
        assert claim['state'] == 'sending'
        emit('claim', claim=claim, nonce=req['nonce'])
        source.write_bytes(b'\xff')
        started = time.monotonic()
    emit('screen', count=reads)
    if reads > 2 and config['scenario'] == 'draft':
        return [[('❯', False), ('x', False)], [('─', False)] * 16]
    if reads > 2 and config['scenario'] == 'form':
        return [[(c, False) for c in 'Enter to confirm'], [('❯', False)], [('─', False)] * 16]
    return [[('❯', False)], [('─', False)] * 16]
def sleep(delay):
    global restored
    assert held_claim() == claim
    real_sleep(min(delay, .04))
    if not restored and time.monotonic() - started >= config['outage_sec']:
        restored = True
        scenario = config['scenario']
        emit('wait-passed-fixed-timeout', seconds=time.monotonic()-started)
        if scenario == 'expiry': return
        source.write_bytes(original)
        if scenario == 'new-input':
            st.bump_prompt_seq(seat, 'claude', req.get('new_session') or req['sid'], st.now_epoch())
        elif scenario == 'supersede':
            held = clear.read_reservation(req['seat']['key'])
            held['nonce'] = 'replacement-nonce'
            clear._write_reservation(held)
        elif scenario == 'death-unsent':
            os.kill(os.getpid(), signal.SIGTERM)
        elif scenario in {'target-changed', 'process-changed'}:
            registry = Path(config['registry'])
            record = json.loads(registry.read_text())
            record['sessionId' if scenario == 'target-changed' else 'procStart'] = 'actual-other'
            registry.write_text(json.dumps(record))
        emit('restored', claim=held_claim())
def write(fd, data):
    assert held_claim() == claim
    emit('write', text=data.decode(), claim=claim)
    scenario = config['scenario']
    if scenario == 'death-after-write': os.kill(os.getpid(), signal.SIGTERM)
    if scenario == 'timeout-after-write': real_sleep(10)
    if scenario == 'partial': return len(data)-1
    if scenario == 'write-error': raise OSError('ambiguous-write')
    if continuing:
        st.bump_prompt_seq(st.seat_from_dict(req['seat']), 'claude', req['new_session'], st.now_epoch())
    else:
        # The same session compacts: its boundary lands after the claim's transcript end.
        assert data == b'/compact\r', data
        with open(claim['transcript'], 'a') as handle:
            handle.write(json.dumps({'type': 'system', 'subtype': 'compact_boundary',
                                     'sessionId': req['sid']}) + '\n')
    return len(data)
proxy = SimpleNamespace(**vars(os)); proxy.write = write
with mock.patch.object(native, 'attachment', side_effect=attached), \
     mock.patch.object(native.View, 'read', side_effect=read), \
     mock.patch.object(native.time, 'sleep', side_effect=sleep), \
     mock.patch.object(native, 'os', proxy), \
     mock.patch.object(peer, '_record'), mock.patch.object(peer, '_project_of', return_value='fixture'):
    code = peer.cmd_continue(args) if continuing else peer.cmd_clear(args)
emit('finished', claim=held_claim())
raise SystemExit(code)
'''

    def probe(self, *, mode="ordinary", scenario="recovery"):
        continuing = mode == "continue"
        self.reset_tidy()
        self.publish(sessionId="session-A")
        req, path = self.book(continuing=continuing)
        if mode == "compact":
            req, path, transcript = self.book_compact()
            with transcript.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "assistant", "uuid": "a-final",
                    "message": {"stop_reason": "end_turn", "content": [
                        {"type": "text", "text": "complete"}]}}) + "\n")
        # Use the actual original reservation/window, scaled to keep the probe short.
        deadline = st.now_epoch() + 3.0
        if continuing:
            req["deadline"] = st.now_epoch() - 10  # Only continuation's own window applies.
            req["continued"]["deadline"] = deadline
        else:
            req["deadline"] = deadline
            req["continue_off"] = True
        clear._write_reservation(req)
        tag = mode + "-" + scenario
        script = self.iso.root / (tag + ".py")
        events_path = self.iso.root / (tag + ".jsonl")
        script.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT / 'utilities')!r})\n"
                          + textwrap.dedent(self.CHILD))
        compile(script.read_text(), str(script), "exec")
        script.chmod(0o700)
        script.with_suffix(".json").write_text(json.dumps({"scenario": scenario,
            "steward": str(ROOT / "utilities/peer-steward.py"), "events": str(events_path),
            "registry": str(self.registry), "outage_sec": 1.0}))
        runs = []
        real_run = clear.subprocess.run
        def capture(*args, **kwargs):
            try:
                done = real_run(*args, **kwargs)
            except clear.subprocess.TimeoutExpired:
                runs.append({"timeout": kwargs.get("timeout"), "timed_out": True})
                raise
            runs.append({"code": done.returncode, "stdout": done.stdout, "stderr": done.stderr,
                         "timeout": kwargs.get("timeout")})
            return done
        with mock.patch.dict(os.environ, {"HEARTING_TIDY_TEST_ROOT": str(self.iso.root),
                                         "HEARTING_TIDY_PEER_STEWARD": str(script),
                                         # bounds the helper's wait for a boundary that never comes
                                         "HEARTING_TIDY_COMPACT_CONFIRM": "1.5",
                                         "HEARTING_TIDY_CONTINUE_WINDOW": "600"}), \
             mock.patch.object(clear, "STEWARD_TIMEOUT_SEC", .75), \
             mock.patch.object(clear.subprocess, "run", side_effect=capture), \
             mock.patch.object(native, "wait_idle", return_value="idle"):
            if continuing:
                outcome = clear._continue(self.seat.key, req["nonce"], clear._run_continue)
            else:
                outcome = clear.run_helper(self.seat.key, req["nonce"])
        events = [json.loads(line) for line in events_path.read_text().splitlines()] if events_path.exists() else []
        self.assertEqual(len([e for e in events if e["event"] == "claim"]), 1, (events, runs, outcome, clear.read_reservation(self.seat.key)))
        self.assertEqual(len([e for e in events if e["event"] == "wait-passed-fixed-timeout"]), 1, events)
        for pid in {e["pid"] for e in events}:
            self.assertFalse(Path(f"/proc/{pid}").exists(), "RPC child must be reaped before fixture cleanup")
        held = clear.read_reservation(self.seat.key)
        window = held["continued"] if continuing else held
        self.assertEqual(window["deadline"], deadline)
        writes = [e for e in events if e["event"] == "write"]
        print("native-rpc-probe=" + json.dumps({"mode": mode, "scenario": scenario,
            "outcome": outcome, "nonce": req["nonce"], "deadline": deadline,
            "claim": next(e["claim"] for e in events if e["event"] == "claim"),
            "writes": writes, "events": [e["event"] for e in events], "rpc": runs,
            "owned_children_reaped": True}, ensure_ascii=False))
        return outcome, held, events, writes, req

    def test_rpc_outage_longer_than_fixed_timeout_recovers_on_original_clear_compact_and_continue_window(self):
        for mode in ("ordinary", "continue"):
            with self.subTest(mode=mode):
                outcome, held, events, writes, req = self.probe(mode=mode)
                self.assertEqual(outcome, "continued" if mode == "continue" else "cleared", events)
                self.assertEqual(len(writes), 1)
                self.assertEqual(held["nonce"], req["nonce"])
                claim = next(e["claim"] for e in events if e["event"] == "claim")
                final = held["continued"] if mode == "continue" else held["clear_claim"]
                self.assertEqual(final["token"], claim["token"])
                self.assertEqual(final["state"], "sent")
                self.assertGreaterEqual(len([e for e in events if e["event"] == "screen"]), 3)
                self.assertEqual(events[-2]["event"], "attachment-closed")

    def test_rpc_original_deadline_expiry_supersession_input_and_recovered_draft_never_send(self):
        for mode in ("ordinary", "continue"):
            for scenario in ("expiry", "supersede", "new-input", "draft"):
                with self.subTest(mode=mode, scenario=scenario):
                    outcome, held, events, writes, req = self.probe(mode=mode, scenario=scenario)
                    self.assertFalse(writes)
                    if scenario == "supersede":
                        self.assertEqual(held["nonce"], "replacement-nonce")
                    else:
                        final = held["continued"] if mode == "continue" else held
                        self.assertEqual(final["reason"], {"expiry": "expired", "new-input": "new-input", "draft": "draft"}[scenario])

    def test_rpc_process_death_and_ambiguous_writes_never_authorize_a_second_send(self):
        for mode in ("ordinary", "continue"):
            for scenario in ("death-unsent", "death-after-write", "timeout-after-write", "partial", "write-error"):
                with self.subTest(mode=mode, scenario=scenario):
                    outcome, held, events, writes, req = self.probe(mode=mode, scenario=scenario)
                    self.assertEqual(len(writes), 0 if scenario == "death-unsent" else 1)
                    final = held["continued"] if mode == "continue" else held
                    if scenario in ("partial", "write-error"):
                        self.assertEqual((final["state"] if mode == "continue" else final["status"], final["reason"]),
                                         ("unverified", "partial-send"))
                    with mock.patch.object(clear, "_ask_steward") as again:
                        if mode == "continue": clear._continue(self.seat.key, req["nonce"], clear._run_continue)
                        else: clear.run_helper(self.seat.key, req["nonce"])
                    again.assert_not_called()

    def test_rpc_recovery_rechecks_native_session_process_and_form_before_write(self):
        for mode in ("ordinary", "continue"):
            for scenario in ("target-changed", "process-changed", "form"):
                with self.subTest(mode=mode, scenario=scenario):
                    # Each case starts with the same exact private PID/start record.
                    self.publish(procStart=self.own[5])
                    outcome, held, events, writes, req = self.probe(mode=mode, scenario=scenario)
                    self.assertFalse(writes)
                    final = held["continued"] if mode == "continue" else held
                    self.assertEqual(final["reason"], "form-open" if scenario == "form" else "target-changed")
                    self.assertGreaterEqual(len([e for e in events if e["event"] == "screen"]), 3)


if __name__ == "__main__":
    unittest.main()
