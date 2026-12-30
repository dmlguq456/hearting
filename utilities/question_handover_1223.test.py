"""12-22 ("내가 말하는 인계는 그 자리까지 넘기고 기존것은 닫는거야"): a registered question goes on with the seat.

A window that hands its seat on almost always has a question open to the person. The question stays stored under
the session that asked it, and is that session's until it is proved ended: a handover is recorded when its card is
accepted, and the old window may go on working after it. Then it belongs to the first session its seat went on to
(``dispatch_seat_handover.seat_way``) that has not ended: the list says so, the person answers as before, and that
session gets the answer once, with the question it never saw.

Questions, handovers, answers and deliveries run through the real code in a private state root
(fixtures/message_questions.py); only native census, RPC and I/O are fixtures. No window, process or model is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import io
import json
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import dispatch_seat_handover as handover  # noqa: E402
import human_gate_observation as observation  # noqa: E402
import human_wait_state as waits  # noqa: E402
import questions  # noqa: E402
import session_shell as shell  # noqa: E402
import session_tidy as tidy  # noqa: E402

CHOICES = ["keep it", "drop it"]
PAIRS = (("claude", "claude"), ("codex", "codex"), ("opencode", "opencode"), ("claude", "codex"), ("codex", "opencode"))
NOT_MINE = (2, "questions: question-not-in-this-session")


class QuestionFollowsTheSeatTest(unittest.TestCase):

    @contextlib.contextmanager
    def fresh(self, **subtest):
        """One case in its own state root. ``self.over`` holds the sessions whose window is closed."""
        from fixtures.message_questions import MessageQuestionFixture
        self.over = set()
        with self.subTest(**subtest), MessageQuestionFixture() as self.f, \
             mock.patch.object(observation, "_codex_rollout_waits", return_value={"complete": True, "pending": {}}), \
             mock.patch.object(observation, "_session_liveness_probe",
                               return_value=lambda harness, sid: "ended" if sid in self.over else "live"):
            yield

    def ask(self, harness="claude", sid="A", text="Synthetic question?"):
        return self.f.ask(harness, sid, text, choices=CHOICES)[0]

    def hand_on(self, old, new, *, closes=True, **kwargs):
        """The row a handoff records when its card is accepted: ``old`` and ``new`` are ``(harness, sid)``.
        ``closes``: the old window is closed too, as after an accepted one."""
        row = handover.record_retire_handover(old[1], old[0], new[1], new[0], jobs=self.f.jobs,
            successor_seat=tidy.Seat("pane", "seat-of-" + new[1], "fixture:" + new[1]), **kwargs)
        self.assertIsNotNone(row)
        if closes:
            self.over.add(old[1])

    def clear(self, old, new):
        """The row a confirmed ``/clear`` (Codex ``/new``) leaves. The old conversation is not made ended here:
        Codex's shared service keeps it open, and it reads live, until it unloads."""
        tidy._append_ledger_entry(self.f.seat(old[0], old[1]), {
            "event": "succession", "source": "tidy-clear", "harness": old[0],
            "from": old[1], "sid": new, "ts": time.time()})

    def board(self, signal):
        """The published row, whose panel counts it, and the line ``hearting run questions`` prints."""
        self.assertTrue(waits._refresh_cache())
        view = waits.cached_view(request=False)
        row = next(item for item in view["items"] if item["id"] == signal["id"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            questions.main(["list", "--all"])
        line = next(text for text in out.getvalue().splitlines() if text.startswith(signal["id"]))
        return row, sorted(key for key, ids in view["by_session"].items() if signal["id"] in ids), line

    def panel(self, holder):
        return [row["id"] for row in shell.session_questions(*holder, view=waits.cached_view(request=False))
                if row.get("answerable") is True]

    def cli(self, *argv, me=("", "")):
        """``hearting run questions ...`` from the session ``me``, or from a person's own shell."""
        from fleet import process_identity
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("dispatch_parent_completion.interactive_parent_identity", return_value=me), \
             mock.patch.object(tidy, "resolve_seat", return_value=self.f.seat(*me) if me[1] else None), \
             mock.patch.object(process_identity, "current_launch_context", return_value=None), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = questions.main(list(argv))
        return code, (out.getvalue() + err.getvalue()).strip()

    def answer(self, signal, choice="1", **kwargs):
        return self.cli("answer", signal["id"], "--choice", choice, **kwargs)

    def source(self, signal):
        return waits._read(waits._signal_path(signal))

    def sent_to(self):
        """Every session any transfer was ever made for."""
        rows = [self.f.peer._read_pending(path.stem) for path in self.f.peer._pending_dir().glob("*.json")]
        return [(row["to"]["harness"], row["to"]["session_id"]) for row in rows]

    def arrives_once(self, signal, holder, earlier=()):
        """The courier's own passes carry the answer to ``holder`` alone, and its receipt ends the question.
        ``earlier``: a session a transfer was made for before the handover and never given to."""
        calls, _ref, row = self.f.courier(signal, to=holder)
        self.assertEqual((len(calls), sorted(self.sent_to())), (1, sorted([holder, *earlier])))
        self.assertIn(CHOICES[0], row["text"])
        asked_there = holder == (signal["harness"], signal["session_id"])
        # (The first line, for the person, names the question by its first words in either.)
        self.assertEqual(" ".join(signal["question"].split())[:1200] in row["text"].split("\n", 1)[1], not asked_there,
                         "the question comes along only for a session that did not ask it")
        self.assertEqual(self.f.courier(signal, to=holder)[0], [])
        self.f.consume(dict(signal, harness=holder[0]), row["text"], sid=holder[1])
        source = self.source(signal)
        self.assertEqual((source["lifecycle"], source["completion"]["answer"]), ("answered", CHOICES[0]))
        with contextlib.suppress(StopIteration):          # its duty may have left with the receipt
            self.assertEqual(self.f.courier(signal, to=holder)[0], [])

    # 1 ------------------------------------------------------------------------------------------

    def test_after_a_confirmed_handover_the_answer_reaches_the_new_window_once(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                signal = self.ask(old)
                self.hand_on((old, "A"), (new, "B"))
                row, counted, line = self.board(signal)
                self.assertEqual((row["owner"], row["owner_state"], row["registered_owner"]),
                                 ({"harness": new, "session_id": "B"}, "successor",
                                  {"harness": old, "session_id": "A"}))
                self.assertEqual(counted, [(new, "B")])
                self.assertIn("%s B (successor of A)" % new, line)
                self.assertEqual((self.panel((new, "B")), self.panel((old, "A"))), ([signal["id"]], []))
                import steward_check
                self.assertEqual([steward_check._human_wait_open(h, sid, time.time()) for h, sid in
                                  ((new, "B"), (old, "A"))], [True, False], "the periodic check waits for the answer")
                self.assertEqual(self.answer(signal), (0, "questions: %s submitted" % signal["id"]))
                self.arrives_once(signal, (new, "B"))

    def test_the_new_windows_own_panel_sends_the_answer(self):
        for new in ("claude", "codex"):
            with self.fresh(new=new):
                signal = self.ask()
                self.hand_on(("claude", "A"), (new, "B"))
                self.board(signal)
                (row,) = shell.session_questions(new, "B", view=waits.cached_view(request=False))
                window = {"schema": shell.SCHEMA, "harness": new, "sid": "B", "incarnation": "f" * 32,
                          "native_pid": 21, "native_start": "1", "host_pid": 22, "host_start": "2", "socket": "/x.sock"}
                with mock.patch.object(shell, "answer_attachment_current",
                                       side_effect=lambda binding: binding["sid"] == "B"):
                    sent = shell._block_answer(window, {"question_id": signal["id"], "revision": row["revision"],
                                                        "answers": {"message-response": [CHOICES[0]]}})
                self.assertEqual((sent["ok"], sent.get("state")), (True, "submitted"), sent)
                self.arrives_once(signal, (new, "B"))

    def test_an_answer_the_new_window_records_itself_is_not_sent_back_to_it(self):
        with self.fresh():
            signal = self.ask()
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.board(signal)
            self.assertEqual(self.answer(signal, me=("claude", "B")), (0, "questions: %s applied" % signal["id"]))
            self.assertEqual(self.source(signal)["completion"]["answer"], CHOICES[0])
            self.assertIsNone(self.f.record(signal))

    def test_a_question_of_an_earlier_release_handed_on_before_this_comes_back(self):
        """The shape of the real one (S4:828302ae…): one record in its seat's own slot, moved by a /clear."""
        with self.fresh():
            signal = self.ask()
            waits._write(waits._session_signal_path(signal), signal)
            waits._questions_path("claude", "A").unlink()
            self.clear(("claude", "A"), "B")
            row, _counted, line = self.board(signal)
            self.assertEqual(row["owner"], {"harness": "claude", "session_id": "B"})
            self.assertNotIn("owner ended", line)
            self.assertEqual(self.answer(signal)[0], 0)
            self.arrives_once(signal, ("claude", "B"))

    def test_a_replaced_conversation_still_open_leaves_the_answer_to_the_new_one(self):
        """After Codex's ``/new`` the old thread reads live for a while and has no window: no answer may go there."""
        for harness in ("codex", "claude", "opencode"):
            with self.fresh(harness=harness):
                signal, sent = self.ask(harness), self.ask(harness, text="Answered before the clear?")
                self.board(sent)
                self.assertEqual(self.answer(sent)[0], 0)
                self.clear((harness, "A"), "B")
                self.assertEqual(self.board(signal)[1], [(harness, "B")])
                self.assertEqual(self.cli("close", signal["id"], me=(harness, "B"))[0], 0)
                self.arrives_once(sent, (harness, "B"))

    def test_a_clear_and_a_handover_on_one_way_leave_it_to_the_first_not_ended(self):
        with self.fresh(way="clear, then handed on"):
            signal = self.ask("codex")
            self.clear(("codex", "A"), "B")
            self.hand_on(("codex", "B"), ("claude", "C"), closes=False)
            self.assertEqual(self.board(signal)[1], [("codex", "B")])     # a handover alone moves nothing
            self.over = {"B"}
            self.assertEqual(self.board(signal)[1], [("claude", "C")])
            self.assertEqual(self.answer(signal)[0], 0)
            self.arrives_once(signal, ("claude", "C"))
        with self.fresh(way="handed on, then cleared"):
            signal = self.ask("claude")
            self.hand_on(("claude", "A"), ("codex", "B"), closes=False)
            self.clear(("codex", "B"), "C")
            self.assertEqual(self.board(signal)[1], [("claude", "A")])
            self.over = {"A"}
            self.assertEqual(self.board(signal)[1], [("codex", "C")])
            self.assertEqual(self.answer(signal)[0], 0)
            self.arrives_once(signal, ("codex", "C"))

    # 2 ------------------------------------------------------------------------------------------

    def test_an_answer_on_its_way_at_the_handover_goes_to_one_window(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new, taken="no"):
                signal = self.ask(old)
                self.f.submit(waits.read_selected_request({"id": signal["id"]}), CHOICES[0])
                self.hand_on((old, "A"), (new, "B"))
                self.arrives_once(signal, (new, "B"))
            with self.fresh(old=old, new=new, taken="yes"):
                signal = self.ask(old)
                self.f.submit(waits.read_selected_request({"id": signal["id"]}), CHOICES[0])
                calls, _ref, row = self.f.courier(signal)
                self.assertEqual(len(calls), 1)
                self.hand_on((old, "A"), (new, "B"))
                self.assertEqual(self.f.courier(signal, to=(new, "B"))[0], [])
                self.assertEqual(self.sent_to(), [(old, "A")])
                self.f.consume(signal, row["text"])
                self.assertEqual(self.source(signal)["lifecycle"], "answered")

    def test_an_answer_the_old_window_took_goes_nowhere_else_when_its_receipt_is_late(self):
        """The old window has it; a pass that cannot write that receipt must not give it to the new one too."""
        import dispatch_pending_delivery as pending
        with self.fresh():
            signal = self.ask()
            self.f.submit(waits.read_selected_request({"id": signal["id"]}), CHOICES[0])
            _calls, _ref, row = self.f.courier(signal)
            late = time.monotonic_ns() + 60 * 10 ** 9
            with mock.patch.object(pending, "ack_received", side_effect=OSError("busy")):
                self.f.consume(signal, row["text"])
                self.hand_on(("claude", "A"), ("claude", "B"))
                with mock.patch("time.monotonic_ns", return_value=late):
                    self.assertEqual(self.f.courier(signal, to=("claude", "B"))[0], [])
            self.assertEqual(self.sent_to(), [("claude", "A")])
            with contextlib.suppress(StopIteration):
                self.f.courier(signal, to=("claude", "B"))
            self.assertEqual((self.sent_to(), self.source(signal)["lifecycle"]), ([("claude", "A")], "answered"))

    def test_an_answer_the_old_window_was_to_take_at_its_next_prompt_goes_to_the_new_one(self):
        with self.fresh():
            signal = self.ask()
            self.f.submit(waits.read_selected_request({"id": signal["id"]}), CHOICES[0])
            self.f.shell = False                           # outside the shell a window takes it by its own hook
            calls, _ref, row = self.f.courier(signal)
            self.assertEqual((calls, row["state"], self.sent_to()), ([], "pending", [("claude", "A")]))
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.assertNotIn(CHOICES[0], self.f.claude_boundary("A", mode="prompt"))
            self.f.shell = True
            later = time.monotonic_ns() + 60 * 10 ** 9     # the first pass's own lease has run out
            with mock.patch("time.monotonic_ns", return_value=later):
                self.arrives_once(signal, ("claude", "B"), earlier=[("claude", "A")])
            self.assertNotIn(CHOICES[0], self.f.claude_boundary("A", mode="prompt"))

    def test_an_answer_bound_to_the_old_codex_window_goes_on_with_the_seat(self):
        with self.fresh():
            signal = self.ask("codex")
            window = {"schema": shell.SCHEMA, "harness": "codex", "sid": "A", "incarnation": "f" * 32,
                      "native_pid": 21, "native_start": "1", "host_pid": 22, "host_start": "2", "socket": "/x.sock"}
            with mock.patch.object(shell, "answer_attachment_current", return_value=True):
                sent = waits.submit_selected_response(waits.read_selected_request({"id": signal["id"]}),
                    {"answers": {"message-response": [CHOICES[0]]}}, action_id="panel", answer_attachment=window)
            self.assertEqual(sent["state"], "submitted")
            self.hand_on(("codex", "A"), ("codex", "B"), closes=False)
            with mock.patch.object(shell, "answer_attachment_current", return_value=False):   # that window closed
                self.assertEqual(self.f.courier(signal, to=("codex", "A"))[0], [])             # its end not proved yet
                self.assertEqual(self.f.record(signal)["state"], "pending")
                self.over = {"A"}
                self.arrives_once(signal, ("codex", "B"))

    # 3 ------------------------------------------------------------------------------------------

    def test_only_the_window_that_holds_the_seat_closes_the_question(self):
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                signal = self.ask(old)
                self.hand_on((old, "A"), (new, "B"), closes=False)
                self.assertEqual(self.cli("close", signal["id"], me=(new, "B")), NOT_MINE)
                self.over = {"A"}
                for other in (("codex", "C"), (old, "A")):
                    self.assertEqual(self.cli("close", signal["id"], me=other), NOT_MINE)
                self.assertEqual(self.cli("close", signal["id"]), (2, "questions: question-caller-unknown"))
                self.assertEqual(self.source(signal)["lifecycle"], "open")
                self.assertEqual(self.cli("close", signal["id"], me=(new, "B")),
                                 (0, "questions: %s cancelled" % signal["id"]))

    def test_an_answer_on_its_way_to_the_new_window_is_not_closed_over(self):
        with self.fresh():
            signal = self.ask()
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.board(signal)
            self.assertEqual(self.answer(signal)[0], 0)
            self.assertEqual(self.cli("close", signal["id"], me=("claude", "B"))[0], 1)
            self.arrives_once(signal, ("claude", "B"))

    def test_with_every_holder_ended_anyone_closes_it_and_the_list_says_so(self):
        with self.fresh():
            signal = self.ask()
            self.hand_on(("claude", "A"), ("codex", "B"))
            self.over = {"A", "B"}
            row, _counted, _line = self.board(signal)
            self.assertEqual((row["owner_state"], row["fold"]), ("none", "ownerless"))
            self.assertEqual(self.cli("close", signal["id"], me=("codex", "C"))[0], 0)

    # 4 ------------------------------------------------------------------------------------------

    def test_a_seat_handed_on_twice_has_one_owner(self):
        with self.fresh():
            signal = self.ask()
            self.hand_on(("claude", "A"), ("codex", "B"))
            self.hand_on(("codex", "B"), ("claude", "C"))
            row, counted, _line = self.board(signal)
            self.assertEqual((row["owner"]["session_id"], counted), ("C", [("claude", "C")]))
            self.assertEqual(self.cli("close", signal["id"], me=("codex", "B")), NOT_MINE)
            self.assertEqual(self.answer(signal)[0], 0)
            self.arrives_once(signal, ("claude", "C"))

    def test_a_handover_taken_back_gives_the_question_back(self):
        with self.fresh():
            signal = self.ask()
            self.hand_on(("claude", "A"), ("codex", "B"), closes=False)
            self.over = {"B"}                              # the person closed the new window
            row, counted, _line = self.board(signal)
            self.assertEqual((row["owner"], row["owner_state"], counted),
                             ({"harness": "claude", "session_id": "A"}, "live", [("claude", "A")]))
            self.assertNotIn("registered_owner", row)
            self.assertEqual(self.panel(("claude", "A")), [signal["id"]])
            self.assertEqual(self.answer(signal)[0], 0)
            self.arrives_once(signal, ("claude", "A"))
            again = self.ask(text="Another question?")
            self.hand_on(("claude", "A"), ("claude", "C"), after=("codex", "B"))      # and handed on afresh
            self.assertEqual(self.board(again)[0]["owner"]["session_id"], "C")

    def test_until_the_old_window_has_ended_the_question_is_its_own(self):
        """The handover is recorded with the card's sending: not accepted, refused or accepted reads the same here."""
        for old, new in PAIRS:
            with self.fresh(old=old, new=new):
                signal = self.ask(old)
                self.hand_on((old, "A"), (new, "B"), closes=False)
                row, counted, _line = self.board(signal)
                self.assertEqual((row["owner"]["session_id"], row["owner_state"], counted), ("A", "live", [(old, "A")]))
                self.assertEqual((self.panel((old, "A")), self.panel((new, "B"))), ([signal["id"]], []))
                self.assertEqual(self.cli("close", signal["id"], me=(new, "B")), NOT_MINE)
                self.assertEqual(self.answer(signal)[0], 0)
                self.arrives_once(signal, (old, "A"))

    def test_what_the_old_window_asks_after_handing_on_is_its_own_while_it_works(self):
        with self.fresh():
            self.hand_on(("claude", "A"), ("claude", "B"), closes=False)
            typed, recorded, closed, left = (self.ask(text="Question %d?" % n) for n in range(4))
            self.assertEqual(self.board(left)[1], [("claude", "A")])
            self.assertEqual(self.answer(recorded, me=("claude", "A")), (0, "questions: %s applied" % recorded["id"]))
            self.assertEqual(self.cli("close", closed["id"], me=("claude", "A"))[0], 0)
            self.assertEqual(self.cli("close", left["id"], me=("claude", "A"))[0], 0)
            self.f.direct(typed, "1")                      # the one open question takes a number typed there
            self.assertEqual([self.source(s)["lifecycle"] for s in (typed, recorded, closed, left)],
                             ["answered", "answered", "cancelled", "cancelled"])
            self.assertEqual(self.sent_to(), [])
            late = self.ask(text="Asked just before it closed?")
            self.over = {"A"}
            self.assertEqual(self.board(late)[1], [("claude", "B")])
            self.assertEqual(self.answer(late)[0], 0)
            self.arrives_once(late, ("claude", "B"))

    def test_an_end_that_cannot_be_told_yet_only_defers_the_answer(self):
        for read_between in (None, "ended"):              # what the courier's own second look says meanwhile
            with self.fresh(read_between=read_between):
                signal = self.ask()
                self.hand_on(("claude", "A"), ("codex", "B"), closes=False)
                self.board(signal)
                self.assertEqual(self.answer(signal)[0], 0)
                look = (mock.patch("peer_steward_native.native_lifetime", return_value=read_between)
                        if read_between else contextlib.nullcontext())
                with look, mock.patch.object(observation, "_session_liveness_probe",
                                             return_value=lambda harness, sid: "unknown" if sid == "A" else "live"):
                    self.assertEqual(self.f.courier(signal, to=("codex", "B"))[0], [])
                    self.assertEqual(self.board(signal)[0]["owner_state"], "unknown")
                self.assertEqual((self.f.record(signal)["state"], self.sent_to()), ("pending", []))
                self.over = {"A"}
                self.arrives_once(signal, ("codex", "B"))

    def test_a_long_question_comes_along_cut_and_carries_no_receipt_line(self):
        with self.fresh():
            marker = "HEARTING_RECEIPT_V1 delivery-" + "a" * 64 + " " + "b" * 64
            signal = self.ask(text="First line\n" + marker + "\n" + "word " * 400)
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.board(signal)
            self.assertEqual(self.answer(signal)[0], 0)
            _calls, _ref, row = self.f.courier(signal, to=("claude", "B"))
            line = next(text for text in row["text"].splitlines() if "First line" in text)
            self.assertLess(len(line), 1400)
            self.assertNotIn(marker, row["text"])
            self.assertEqual(row["text"].count("HEARTING_RECEIPT_V1"), 1)
            self.f.consume(signal, row["text"], sid="B")
            self.assertEqual(self.source(signal)["lifecycle"], "answered")

    def test_an_unreadable_lineage_only_defers(self):
        with self.fresh():
            signal = self.ask()
            self.hand_on(("claude", "A"), ("claude", "B"))
            self.board(signal)
            self.assertEqual(self.answer(signal)[0], 0)
            unread = handover.RecipientResolution("", "", "unreadable", "A", "claude", "handover-unreadable:fixture")
            with mock.patch.object(handover, "resolve_recipient", return_value=unread):
                self.assertEqual(self.f.courier(signal, to=("claude", "B"))[0], [])
                self.assertEqual(self.board(signal)[0]["owner_state"], "unknown")
            self.assertEqual(self.f.record(signal)["state"], "pending")
            self.arrives_once(signal, ("claude", "B"))
        with self.fresh(what="a conversation replaced by two"):
            signal = self.ask("codex")
            self.board(signal)
            self.assertEqual(self.answer(signal)[0], 0)
            self.clear(("codex", "A"), "B")
            self.clear(("codex", "A"), "C")
            for reach in ("A", "B", "C"):
                self.assertEqual(self.f.courier(signal, to=("codex", reach))[0], [])
            self.assertEqual(self.board(signal)[0]["owner_state"], "unknown")
            self.assertEqual((self.f.record(signal)["state"], self.sent_to()), ("pending", []))


if __name__ == "__main__":
    unittest.main()
