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
3. `session_shell.answer_attachment_current` collapsed every failure to one false, so a
   window that had really changed and a window that merely could not be read once
   looked alike: a changed-window panel answer stayed "answer sent" forever, holding
   its bundle slot. It now answers True (current), False (proved changed) or None
   (could not read). Changed refuses through the existing keep_claim (the question
   stands again); unknown only defers.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import errno
import io
import json
import threading
import unittest
from unittest import mock

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import dispatch_notice_state  # noqa: E402
import dispatch_pending_delivery as pending  # noqa: E402
import human_wait_state as waits  # noqa: E402
import session_notice  # noqa: E402
import session_shell  # noqa: E402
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

    def test_a_torn_ledger_elsewhere_only_defers_this_answer(self):
        # One torn line in another session's ledger makes the common lineage
        # observation unreadable. That is a failed read, not a proved end: the
        # pre-send check defers (OSError, the pending record stays current)
        # instead of refusing the answer as no-longer-current.
        self.assertTrue(session_notice.notice_is_current(self.record))
        other = self.f.seat("claude", "other-session")
        path = __import__("session_tidy")._native_ledger_path(other)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken\n", encoding="utf-8")
        with self.assertRaises(OSError):
            waits.message_answer_body(self.binding, current=True)
        self.assertTrue(session_notice.notice_is_current(self.record),
                        "an unreadable lineage defers; it does not end the answer")

    def test_an_unterminated_torn_tail_elsewhere_does_not_block_this_answer(self):
        # The same torn line WITHOUT its terminating newline is a writer that
        # died mid-append: that record was never completed, so the ledger
        # reads as its completed lines and this answer proceeds (no defer).
        self.assertTrue(waits._message_incarnation_current(self.signal))
        other = self.f.seat("claude", "other-session")
        path = __import__("session_tidy")._native_ledger_path(other)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")  # no trailing newline
        self.assertTrue(waits._message_incarnation_current(self.signal),
                        "an unterminated torn tail is not a completed record")
        waits.message_answer_body(self.binding, current=True)  # must not raise
        self.assertTrue(session_notice.notice_is_current(self.record))

    def test_a_broken_line_in_the_middle_still_defers_this_answer(self):
        # A broken line with completed lines after it was never a torn tail:
        # the ledger stays unreadable and the answer defers, as before.
        other = self.f.seat("claude", "other-session")
        path = __import__("session_tidy")._native_ledger_path(other)
        path.parent.mkdir(parents=True, exist_ok=True)
        good = '{"event": "start", "harness": "claude", "sid": "other-session", "ts": 1}'
        path.write_text(good + "\n{broken\n" + good + "\n", encoding="utf-8")
        self.assertFalse(waits._message_incarnation_current(self.signal))
        with self.assertRaises(OSError):
            waits.message_answer_body(self.binding, current=True)
        self.assertTrue(session_notice.notice_is_current(self.record))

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


class TornTailParseTest(unittest.TestCase):
    """_parse_ledger_lines: only an unterminated, unreadable final line is torn."""

    def parse(self, raw):
        return __import__("session_tidy")._parse_ledger_lines(raw)

    def test_shapes(self):
        good = b'{"event": "start", "harness": "claude", "sid": "s1", "ts": 1}\n'
        self.assertTrue(self.parse(good + b"{broken").usable)
        self.assertFalse(self.parse(good + b"{broken\n").usable)
        self.assertFalse(self.parse(good + b"{broken\n" + good).usable)
        kept = self.parse(good + b'{"event": "start", "harness": "claude", "sid": "s2", "ts": 2}')
        self.assertTrue(kept.usable)
        self.assertEqual(len(kept), 2)
        torn_utf8 = '{"event": "x", "sid": "\ud55c'.encode("utf-8")[:-1]
        self.assertTrue(self.parse(good + torn_utf8).usable)


class BrokenQuestionFileTest(unittest.TestCase):
    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)
        self.signal, self.envelope = self.f.ask()
        self.path = waits._questions_path(self.signal["harness"], self.signal["session_id"])

    def aside(self):
        return sorted(self.path.parent.glob(self.path.name + ".broken-*"))

    def no_hard_links(self):
        # Simulate a state root on a filesystem without hard links (sshfs/FUSE,
        # FAT, some NAS/CIFS): os.link fails for this file, other links still work.
        real_link = os.link
        target = os.fspath(self.path)

        def refuse(src, dst, *args, **kwargs):
            if os.fspath(src) == target:
                raise OSError(errno.EOPNOTSUPP, "Operation not supported")
            return real_link(src, dst, *args, **kwargs)

        return mock.patch.object(os, "link", side_effect=refuse)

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

    def test_quarantine_leaves_a_file_repaired_mid_check_alone(self):
        # A concurrent writer completes between the quarantine's reads and its move:
        # the judgement is stale, and the now-valid store must stay at its address.
        valid = self.path.read_bytes()
        self.path.write_text("{broken")
        real_datetime = waits.datetime

        class RepairedDateTime:
            @staticmethod
            def now(*args, **kwargs):
                incoming = self.path.with_name(self.path.name + ".incoming")
                incoming.write_bytes(valid)
                os.replace(incoming, self.path)
                return real_datetime.now(*args, **kwargs)

        with mock.patch.object(waits, "datetime", RepairedDateTime):
            with waits._cache_write_lock():
                kept = waits._quarantine_broken_questions_file(self.path)
        self.assertIsNone(kept)
        self.assertEqual(self.path.read_bytes(), valid)
        self.assertEqual(self.aside(), [])

    def test_quarantine_never_overwrites_an_existing_kept_file(self):
        moment = waits.datetime.now()
        stamp = moment.strftime("%Y%m%d-%H%M%S")
        existing = self.path.with_name(self.path.name + ".broken-" + stamp)
        existing.write_text("first kept")
        self.path.write_text("{broken again")

        class FixedDateTime:
            @staticmethod
            def now(*args, **kwargs):
                return moment

        with mock.patch.object(waits, "datetime", FixedDateTime):
            with waits._cache_write_lock():
                kept = waits._quarantine_broken_questions_file(self.path)
        self.assertEqual(existing.read_text(), "first kept")
        self.assertIsNotNone(kept)
        self.assertNotEqual(kept, existing)
        self.assertEqual(kept.read_text(), "{broken again")

    def test_without_hard_links_a_broken_file_is_kept_aside_and_registration_continues(self):
        self.path.write_text("{broken")
        err = io.StringIO()
        with self.no_hard_links():
            with contextlib.redirect_stderr(err):
                added, _envelope = self.f.ask(text="Over the broken file without hard links?")
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, "the move is told in one line: %r" % err.getvalue())
        self.assertIn(self.path.name, lines[0])
        kept = self.aside()
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(), "{broken", "kept aside, never deleted or rewritten")
        rows = waits._read_questions_file(self.path)
        self.assertEqual(sorted(rows), [added["id"]], "a fresh store holds only the new question")
        self.assertEqual(waits.message_questions("claude", self.signal["session_id"])[1], "ok")

    def test_without_hard_links_quarantine_never_overwrites_an_existing_kept_file(self):
        moment = waits.datetime.now()
        stamp = moment.strftime("%Y%m%d-%H%M%S")
        existing = self.path.with_name(self.path.name + ".broken-" + stamp)
        existing.write_text("first kept")
        self.path.write_text("{broken again")

        class FixedDateTime:
            @staticmethod
            def now(*args, **kwargs):
                return moment

        with self.no_hard_links():
            with mock.patch.object(waits, "datetime", FixedDateTime):
                with waits._cache_write_lock():
                    kept = waits._quarantine_broken_questions_file(self.path)
        self.assertEqual(existing.read_text(), "first kept")
        self.assertIsNotNone(kept)
        self.assertNotEqual(kept, existing)
        self.assertEqual(kept.read_text(), "{broken again")
        self.assertFalse(self.path.exists())

    def test_without_hard_links_quarantine_leaves_a_file_repaired_mid_check_alone(self):
        # The file is repaired between the claim and the re-proof: the fallback
        # replace must not overwrite the now-valid store, and no placeholder stays.
        valid = self.path.read_bytes()
        self.path.write_text("{broken")
        real_read = waits._read_questions_file
        reads = []

        def repairing_read(path):
            reads.append(path)
            if len(reads) == 2:  # the re-proof read, after the candidate is claimed
                incoming = self.path.with_name(self.path.name + ".incoming")
                incoming.write_bytes(valid)
                os.replace(incoming, self.path)
            return real_read(path)

        with self.no_hard_links():
            with mock.patch.object(waits, "_read_questions_file", side_effect=repairing_read):
                with waits._cache_write_lock():
                    kept = waits._quarantine_broken_questions_file(self.path)
        self.assertIsNone(kept)
        self.assertEqual(self.path.read_bytes(), valid)
        self.assertEqual(self.aside(), [])

    def test_a_foreign_file_over_two_mib_is_never_moved(self):
        other, _ = self.f.ask(sid="another-session", text="Theirs?")
        foreign_obj = json.loads(waits._questions_path("claude", "another-session").read_text())
        foreign_obj["pad"] = "x" * (3 * 1024 * 1024)
        foreign = json.dumps(foreign_obj, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertGreater(len(foreign), 2 * 1024 * 1024)
        self.path.write_bytes(foreign)
        self.path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "question-storage-unreadable"):
            self.f.ask(text="Over a large foreign file?")
        self.assertEqual(self.path.read_bytes(), foreign)
        self.assertEqual(self.aside(), [])
        self.assertEqual(waits._read(waits._signal_path(other))["lifecycle"], "open")

    def test_an_oversized_own_broken_file_is_kept_aside(self):
        own_obj = json.loads(self.path.read_text())
        own_obj["pad"] = "x" * (3 * 1024 * 1024)
        raw = json.dumps(own_obj, ensure_ascii=False, separators=(",", ":")).encode()[:-1]
        self.assertGreater(len(raw), 2 * 1024 * 1024)
        self.path.write_bytes(raw)
        self.path.chmod(0o600)
        with contextlib.redirect_stderr(io.StringIO()):
            added, _envelope = self.f.ask(text="Over the large broken file?")
        self.assertEqual([p.read_bytes() for p in self.aside()], [raw])
        self.assertEqual(sorted(waits._read_questions_file(self.path)), [added["id"]])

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


class ChangedWindowTest(unittest.TestCase):
    """A panel (Codex) answer whose window proof is current / changed / unknown."""

    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)
        self.signal, self.envelope = self.f.ask(harness="codex", sid="00000000-0000-4000-8000-000000000052")
        me = session_shell.process(__import__("os").getpid())
        self.binding = dict(schema=session_shell.SCHEMA, harness="codex",
                            sid="00000000-0000-4000-8000-000000000052", incarnation="a" * 48,
                            host_pid=me["pid"], host_start=me["start"],
                            native_pid=me["pid"], native_start=me["start"],
                            socket=str(self.f.root / "control.sock"))
        # native==host pid would fail shape-adjacent checks elsewhere; submission stores
        # the attachment after its own shape check, which this binding passes.
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=True):
            result = waits.submit_selected_response(
                self.envelope, {"answers": {"message-response": ["Owned answer"]}},
                action_id="window-action", answer_attachment=self.binding)
        self.assertEqual(result["state"], "submitted", result)
        self.record = self.f.record(self.signal)
        self.assertIsNotNone(self.record)

    def test_proved_changed_window_refuses_and_unknown_only_defers(self):
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=True):
            self.assertTrue(session_notice.notice_is_current(self.record))
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=False):
            self.assertFalse(session_notice.notice_is_current(self.record),
                             "a proved-changed window ends the answer through keep_claim")
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=None):
            self.assertTrue(session_notice.notice_is_current(self.record),
                            "one unread window only defers; the pending record is preserved")

    def _reject_pending(self):
        claimed = pending.claim(self.f.root, self.signal["session_id"], self.record["delivery_id"],
                                claim_owner="window-test", lease_seconds=30,
                                require_generation_proof=False, jobs=self.f.jobs)
        pending.reject_claimed(self.f.root, self.signal["session_id"], self.record["delivery_id"],
                               claim_owner="window-test", reason="notice-obligation-resolved")
        return claimed

    def test_proved_changed_window_releases_the_claim_and_the_new_answer_goes_once(self):
        self._reject_pending()
        answers = iter([False, True, True])
        with mock.patch.object(session_shell, "answer_attachment_current",
                               side_effect=lambda _attachment: next(answers)):
            result = waits.submit_selected_response(
                self.envelope, {"answers": {"message-response": ["Second answer"]}},
                action_id="window-action-2", answer_attachment=self.binding)
        self.assertEqual(result["state"], "submitted", result)
        entry = waits._selected_entry(self.envelope)
        self.assertEqual(entry["action_id"], "window-action-2")
        # The old action's delivery stays ended-undelivered; exactly the new
        # action carries a live pending record.
        directory = pending.record_directory(self.f.root, self.signal["session_id"])
        records = [pending.read(self.f.root, self.signal["session_id"], path.name[:-len(".json")])
                   for path in sorted(directory.glob("*.json"))]
        by_action = {(r["receipt"]["answer_binding"]["action_id"]): r["state"] for r in records
                     if isinstance(r.get("receipt"), dict) and "answer_binding" in r["receipt"]}
        self.assertEqual(by_action["window-action"], "rejected")
        self.assertIn(by_action["window-action-2"], pending.OPEN_STATES)

    def test_unknown_window_read_keeps_the_submitted_claim(self):
        self._reject_pending()
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=None):
            result = waits.submit_selected_response(
                self.envelope, {"answers": {"message-response": ["Second answer"]}},
                action_id="window-action-2", answer_attachment=self.binding)
        self.assertEqual(result["state"], "submitted", result)
        self.assertEqual(waits._selected_entry(self.envelope)["action_id"], "window-action")

    def test_a_delivery_that_may_still_arrive_keeps_the_claim(self):
        # Proved change alone is not enough while the pending record is still
        # open: it may still arrive, so the claim is not released.
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=False):
            result = waits.submit_selected_response(
                self.envelope, {"answers": {"message-response": ["Second answer"]}},
                action_id="window-action-2", answer_attachment=self.binding)
        self.assertEqual(result["state"], "submitted", result)
        self.assertEqual(waits._selected_entry(self.envelope)["action_id"], "window-action")

    def test_two_panels_releasing_the_same_claim_release_it_once(self):
        self._reject_pending()
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=False):
            self.assertTrue(waits._release_proved_changed_claim(self.envelope))
            self.assertFalse(waits._release_proved_changed_claim(self.envelope))
        entry = waits._selected_entry(self.envelope)
        self.assertEqual(entry["state"], "open")
        self.assertNotIn("message_binding", entry)
        key = waits._selected_entry_key(waits._selected_identity(self.envelope))
        self.assertEqual(waits._answers_in_transit({key: entry}), set())

    def test_two_panels_racing_the_release_release_it_once(self):
        # Both proofs are in flight together (barrier inside the proof read);
        # the cache lock then admits exactly one release.
        self._reject_pending()
        real_proof = waits._pending_action_rejected
        barrier = threading.Barrier(2)

        def gated(envelope, entry):
            result = real_proof(envelope, entry)
            barrier.wait(timeout=10)
            return result

        results = []
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=False), \
             mock.patch.object(waits, "_pending_action_rejected", gated):
            threads = [threading.Thread(
                target=lambda: results.append(waits._release_proved_changed_claim(self.envelope)))
                for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
        self.assertEqual(sorted(results), [False, True])
        entry = waits._selected_entry(self.envelope)
        self.assertEqual(entry["state"], "open")
        self.assertNotIn("action_id", entry)
        self.assertNotIn("message_binding", entry)
        key = waits._selected_entry_key(waits._selected_identity(self.envelope))
        self.assertEqual(waits._answers_in_transit({key: entry}), set())

    def _codex_managed_release_attempt(self, *, ref_epoch=7, gateway_state="open", response_epoch=None):
        entry = waits._selected_entry(self.envelope)
        self.assertEqual(entry["state"], "submitted", entry)
        ref = {"session_id": self.envelope["session_id"],
               "request_id": self.envelope["request_id"],
               "turn_id": self.envelope.get("turn_id"), "epoch": ref_epoch}
        envelope = {**self.envelope, "native_ref": {
            "transport": "codex-managed-control", "pid": 4242, "proc_start": "1",
            "control_path": "/nonexistent.sock", "epoch": 7, "request": ref}}
        self.assertTrue(waits._store_selected_entry(envelope, entry))
        request = {"v": 1, "harness": "codex", "session_id": ref["session_id"],
                   "request_id": ref["request_id"], "turn_id": ref["turn_id"],
                   "kind": "question", "detail": {}, "state": gateway_state,
                   "support": {}, "actions": ["answer"]}
        if response_epoch is not None:
            request["epoch"] = response_epoch
        with mock.patch.object(session_shell, "answer_attachment_current", return_value=False), \
             mock.patch.object(waits, "_codex_control_request",
                               return_value={"request": request}):
            released = waits._release_proved_changed_claim(envelope)
        return released, waits._selected_entry(envelope)

    def test_codex_managed_gateway_open_without_epoch_keys_releases(self):
        # The real gateway open envelope carries no epoch keys: the saved ref
        # epoch is the comparison (an expired envelope is what a stale ref gets).
        released, entry = self._codex_managed_release_attempt()
        self.assertTrue(released)
        self.assertEqual(entry["state"], "open")
        self.assertNotIn("action_id", entry)
        self.assertNotIn("message_binding", entry)
        key = waits._selected_entry_key(waits._selected_identity(self.envelope))
        self.assertEqual(waits._answers_in_transit({key: entry}), set())

    def test_codex_managed_stale_saved_ref_or_expired_envelope_keeps_claim(self):
        for kwargs in ({"ref_epoch": 6}, {"gateway_state": "expired"},
                       {"response_epoch": 99}):
            with self.subTest(**kwargs):
                released, entry = self._codex_managed_release_attempt(**kwargs)
                self.assertFalse(released)
                self.assertEqual(entry["state"], "submitted")
                self.assertIn("action_id", entry)

    def test_submission_permission_is_false_for_both_changed_and_unknown(self):
        binding = self.record["receipt"]["answer_binding"]
        for state in (False, None):
            with mock.patch.object(session_shell, "answer_attachment_current", return_value=state):
                self.assertFalse(waits.message_answer_submission_current(binding))


if __name__ == "__main__":
    unittest.main()
