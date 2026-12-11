"""12-11 answer-flow robustness, one defect at a time.

1. A single failed read in the pre-send answer check (`session_notice.notice_is_current`)
   ended as a definite refusal: the delivery was rejected and the person had to write the
   same answer again. A read failure only defers (the pre-send record stays `pending`);
   a proved end (the question closed, the body gone) still refuses.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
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


if __name__ == "__main__":
    unittest.main()
