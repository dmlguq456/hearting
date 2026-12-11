"""12-11 answer-flow robustness, one defect at a time.

1. A single failed read in the pre-send answer check (`session_notice.notice_is_current`)
   ended as a definite refusal: the delivery was rejected and the person had to write the
   same answer again. A read failure only defers (the pre-send record stays `pending`);
   a proved end (the question closed, the body gone) still refuses.
2. A broken session question file blocked everything for that session: listing showed
   `?`, new registrations and native questions were refused, answers in flight ended
   "no question". Now a write that finds its own session's file unreadable moves it
   aside (timestamped name, kept, never deleted), says so in one line, and continues
   with a fresh empty store. Another session's file at this address is never moved.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import io
import unittest
from unittest import mock

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import dispatch_notice_state  # noqa: E402
import dispatch_pending_delivery as pending  # noqa: E402
import human_wait_state as waits  # noqa: E402
import session_notice  # noqa: E402
from fixtures.message_questions import MessageQuestionFixture  # noqa: E402


class PreSendReadFailureTest(unittest.TestCase):
    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)
        self.signal, self.envelope = self.f.ask()
        self.assertEqual(self.f.submit(self.envelope)["state"], "submitted")
        self.record = self.f.record(self.signal)
        self.assertIsNotNone(self.record)
        self.binding = self.record["receipt"]["answer_binding"]

    def test_a_read_failure_of_the_answer_record_only_defers(self):
        # The projection exists but cannot be read this once: not a proved end.
        self.assertTrue(waits._cache_path().exists())
        with mock.patch.object(waits, "_read_cache_file", return_value=None):
            with self.assertRaises(OSError):
                waits.message_answer_body(self.binding, current=True)
            self.assertTrue(session_notice.notice_is_current(self.record),
                            "one failed read defers; it does not refuse the answer")
        self.assertTrue(session_notice.notice_is_current(self.record))

    def test_a_read_failure_of_the_question_file_only_defers(self):
        path = waits._questions_path(self.signal["harness"], self.signal["session_id"])
        kept = path.read_bytes()
        path.write_text("{broken")
        try:
            with self.assertRaises(OSError):
                waits.message_answer_body(self.binding, current=True)
            self.assertTrue(session_notice.notice_is_current(self.record))
        finally:
            path.write_bytes(kept)
        self.assertTrue(session_notice.notice_is_current(self.record))

    def test_keep_claim_does_not_reject_on_one_failed_read(self):
        claim = pending.claim(self.f.root, self.signal["session_id"], self.record["delivery_id"],
                              claim_owner="robust-owner", lease_seconds=30,
                              require_generation_proof=False, jobs=self.f.jobs)
        with mock.patch.object(waits, "_read_cache_file", return_value=None):
            self.assertTrue(dispatch_notice_state.keep_claim(
                self.f.root, self.signal["session_id"], self.record["delivery_id"], claim,
                "robust-owner", jobs=self.f.jobs))
        held = pending.read(self.f.root, self.signal["session_id"], self.record["delivery_id"])
        self.assertEqual(held["state"], "claimed", "the pending delivery is preserved, not rejected")
        self.assertIsNone(held.get("expiry_reason"))

    def test_a_proved_end_still_refuses(self):
        # The question itself closed (proved, readable): the answer no longer stands.
        self.assertEqual(waits.close_message(self.signal["harness"], self.signal["session_id"],
                                             self.signal["seat_key"], self.signal["id"])["state"],
                         "submitted")  # an answer on its way keeps the question for its receipt
        # Close the source directly, as a proved end reads: lifecycle no longer open.
        signal = waits._read(waits._signal_path(self.signal))
        with __import__("session_tidy").seat_lock(signal["seat_key"]):
            waits._write_message(dict(signal, lifecycle="cancelled"))
        with self.assertRaises(ValueError):
            waits.message_answer_body(self.binding, current=True)
        self.assertFalse(session_notice.notice_is_current(self.record))


class BrokenQuestionFileTest(unittest.TestCase):
    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)
        self.signal, self.envelope = self.f.ask()
        self.path = waits._questions_path(self.signal["harness"], self.signal["session_id"])

    def aside(self):
        return sorted(self.path.parent.glob(self.path.name + ".broken-*"))

    def test_a_broken_file_is_kept_aside_and_registration_continues(self):
        self.path.write_text("{broken")
        health = []
        self.assertEqual(waits.message_questions("claude", self.signal["session_id"]), ({}, "unknown"))
        self.assertEqual([s for s in waits.read_signals(health=health)
                          if s["session_id"] == self.signal["session_id"]], [])
        self.assertIn({"source": "S4", "state": "unknown", "reason": "question-file-unreadable"}, health)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            added, _envelope = self.f.ask(text="Over the broken file?")
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, "the move is told in one line: %r" % err.getvalue())
        self.assertIn(self.path.name, lines[0])
        kept = self.aside()
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(), "{broken", "kept aside, never deleted or rewritten")
        rows = waits._read_questions_file(self.path)
        self.assertEqual(sorted(rows), [added["id"]], "a fresh store holds only the new question")
        self.assertNotIn(self.signal["id"], rows)
        self.assertEqual(waits.message_questions("claude", self.signal["session_id"])[1], "ok")

    def test_close_after_quarantine_says_not_in_this_session(self):
        self.path.write_text("{broken")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "question-not-in-this-session"):
                waits.close_message(self.signal["harness"], self.signal["session_id"],
                                    self.signal["seat_key"], self.signal["id"])
        self.assertEqual([p.read_text() for p in self.aside()], ["{broken"])

    def test_another_sessions_file_at_this_address_is_never_moved(self):
        other, _ = self.f.ask(sid="another-session", text="Theirs?")
        foreign = waits._questions_path("claude", "another-session").read_bytes()
        self.path.write_bytes(foreign)
        with self.assertRaisesRegex(ValueError, "question-storage-unreadable"):
            self.f.ask(text="Over a foreign file?")
        self.assertEqual(self.path.read_bytes(), foreign)
        self.assertEqual(self.aside(), [])
        self.assertEqual(waits._read(waits._signal_path(other))["lifecycle"], "open")

    def test_quarantine_helper_leaves_an_unreadable_file_alone(self):
        # A file that cannot even be read (not proved broken content) is not moved:
        # one failed read must not discard a session's store.
        self.path.write_text("{broken")
        self.path.chmod(0o000)
        try:
            with mock.patch.object(waits, "_read_questions_file", return_value=None):
                self.assertIsNone(waits._quarantine_broken_questions_file(self.path))
        finally:
            self.path.chmod(0o600)
        self.assertEqual(self.path.read_text(), "{broken")
        self.assertEqual(self.aside(), [])


if __name__ == "__main__":
    unittest.main()
