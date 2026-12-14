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
        at = text.index("waiting_notice_display")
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
            self.assertIn("stage_notice_display", (ROOT / rel).read_text(), rel)


if __name__ == "__main__":
    unittest.main()
