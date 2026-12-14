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


def stage(req, harness="claude", sid="sid-1"):
    with mock.patch.object(session_tidy_clear, "read_reservation", return_value=req):
        text, _paths = session_tidy.stage_notice_display(SEAT, harness, sid)
    return text


def word(key):
    return session_tidy._ui_translator()(key)


class TidyStageTests(unittest.TestCase):
    def test_reserved_card_saved(self):
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1"}
        self.assertEqual(stage(req), word("tidy.stage_reserved"))

    def test_compact_sending_is_compacting(self):
        req = {"status": "reserved", "harness": "claude", "sid": "sid-1",
               "clear_claim": {"command": "compact", "state": "sending"}}
        self.assertEqual(stage(req), word("tidy.stage_compacting"))
        req = {"status": "unverified", "harness": "claude", "sid": "sid-1",
               "idle_request": {"state": "preparing"}}
        self.assertEqual(stage(req), word("tidy.stage_compacting"))

    def test_compacted_and_cleared_pending_continue(self):
        req = {"status": "compacted", "harness": "claude", "sid": "sid-1"}
        self.assertEqual(stage(req), word("tidy.stage_compacted"))
        req = {"status": "cleared", "harness": "codex", "new_session": "sid-2",
               "continued": {"state": "pending"}}
        self.assertEqual(stage(req, harness="codex", sid="sid-2"), word("tidy.stage_compacted"))

    def test_terminal_or_foreign_booking_stays_silent(self):
        self.assertEqual(stage(None), "")
        self.assertEqual(stage({"status": "cancelled", "harness": "claude", "sid": "sid-1"}), "")
        self.assertEqual(stage({"status": "cleared", "harness": "claude", "sid": "sid-1",
                                "continued": {"state": "sent"}}), "")
        self.assertEqual(stage({"status": "reserved", "harness": "codex", "sid": "sid-1"}), "")
        self.assertEqual(stage({"status": "reserved", "harness": "claude", "sid": "other"}), "")


if __name__ == "__main__":
    unittest.main()
