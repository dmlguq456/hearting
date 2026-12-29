"""12-29 ("열려 있는 모든 창에 보이고, 답을 고른 창이 받기"): a question whose asking window closed with nobody to take
it on stands on every open window's panel until the person answers it, and the window that answers it gets the answer.

12-29, a steward's window: a window asked, closed, and its question was on no panel at all ("그리고 선택을 기다리는데 왜
패널에 안띄우는데?"). One whose seat went on, whose window is open, or whose end cannot be told is as before.

Questions, answers, deliveries and panels run through the real code in a private state root
(fixtures/message_questions.py); only native census, RPC and I/O are fixtures. No window, process or model is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT)]
import dispatch_seat_handover as handover  # noqa: E402
import human_gate_observation as observation  # noqa: E402
import human_wait_state as waits  # noqa: E402
import peer_steward_native as native  # noqa: E402
import questions  # noqa: E402
import session_notice as notice  # noqa: E402
import session_shell as shell  # noqa: E402
import session_tidy as tidy  # noqa: E402

HARNESSES = ("claude", "codex", "opencode")
CHOICES = ["keep it", "drop it"]
TEXT = "Which list should stand first?\n\nThe second line of it."
ELSEWHERE = "already answered elsewhere"
NOT_RECEIVED = "The answer you chose did not reach that session. Please choose again."
MINUTE, HOUR = 60, 3600


class ClosedWindowQuestionTest(unittest.TestCase):

    @contextlib.contextmanager
    def fresh(self, **subtest):
        """One case in its own state root. ``self.over``: the sessions whose window is closed; ``self.unsure``: those
        whose end cannot be told."""
        from fixtures.message_questions import MessageQuestionFixture
        self.over, self.unsure, self.ahead = set(), set(), 0.0
        now, now_ns, tick_ns = time.time, time.time_ns, time.monotonic_ns

        def look(_harness, sid, **_options):
            return "unknown" if sid in self.unsure else "ended" if sid in self.over else "live"
        with self.subTest(**subtest), MessageQuestionFixture() as self.f, \
             mock.patch.object(observation, "_codex_rollout_waits", return_value={"complete": True, "pending": {}}), \
             mock.patch.object(observation, "_session_liveness_probe", return_value=look), \
             mock.patch.object(native, "native_lifetime", side_effect=look), \
             mock.patch.object(shell, "answer_attachment_current", side_effect=lambda one: one["sid"] not in self.over), \
             mock.patch.object(time, "time", lambda: now() + self.ahead), \
             mock.patch.object(time, "time_ns", lambda: now_ns() + int(self.ahead * 1e9)), \
             mock.patch.object(time, "monotonic_ns", lambda: tick_ns() + int(self.ahead * 1e9)):
            yield

    # -- the windows -------------------------------------------------------------------------------

    def ask(self, harness="claude", sid="A", text=TEXT, number="42", **kwargs):
        """The window ``sid`` registers a question; ``number``: what the number table calls it then."""
        table = self.f.root / "state" / "agent-fleet" / "tag-assignments.json"
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text(json.dumps({"version": 1, "assignments": [
            {"harness": harness, "session_id": sid, "tag": number, "first_seen": 1.0, "started_at": 1.0}]}
            if number else {"version": 1, "assignments": []}), encoding="utf-8")
        signal = self.f.ask(harness, sid, text, choices=CHOICES, **kwargs)[0]
        table.write_text(json.dumps({"version": 1, "assignments": []}), encoding="utf-8")   # (its row leaves with the window)
        return signal

    def look_again(self):
        """The producer's next pass."""
        self.assertTrue(waits._refresh_cache())

    def board(self, harness, sid, retained=()):
        return shell.session_questions(harness, sid, view=waits.cached_view(request=False), retained=retained)

    def shown(self, harness, sid):
        return [row["id"] for row in self.board(harness, sid) if row.get("answerable") is True]

    def sent(self, harness, sid):
        return [(row["id"], row["sent"]) for row in self.board(harness, sid) if row.get("request_state") == "submitted"]

    def answer(self, harness, sid, signal, revision=None, value=CHOICES[0]):
        """The person picks ``value`` in this window's panel, on the question as that panel shows it."""
        if revision is None:
            (row,) = [row for row in self.board(harness, sid) if row["id"] == signal["id"]]
            revision = row["revision"]
        window = {"schema": shell.SCHEMA, "harness": harness, "sid": sid, "incarnation": "f" * 32, "native_pid": 21,
                  "native_start": "1", "host_pid": 22, "host_start": "2", "socket": "/x.sock"}
        return shell._block_answer(window, {"question_id": signal["id"], "revision": revision,
                                            "answers": {"message-response": [value]}})

    def source(self, signal):
        return waits._read(waits._signal_path(signal))

    def carry(self, signal, to):
        """One ordinary courier pass that can reach the window ``to``; what it typed there, and the transfer's row."""
        try:
            calls, _ref, row = self.f.courier(signal, to=to)
            return calls, row
        except StopIteration:                    # its duty ended in this very pass
            return list(self.f.bodies), None

    def transfers(self):
        rows = [self.f.peer._read_pending(path.stem) for path in self.f.peer._pending_dir().glob("*.json")]
        return [(row["to"]["harness"], row["to"]["session_id"]) for row in rows]

    # 1 ------------------------------------------------------------------------------------------

    def test_it_stands_on_every_open_window_and_the_one_that_answers_gets_it(self):
        for asked in HARNESSES:
            for took in HARNESSES:
                with self.fresh(asked=asked, took=took):
                    signal = self.ask(asked)
                    self.look_again()
                    self.assertEqual((self.shown(asked, "A"), self.shown(took, "B"), self.shown("claude", "C")),
                                     ([signal["id"]], [], []), "while its window is open it is that window's alone")
                    self.over.add("A")
                    self.look_again()
                    self.assertEqual((self.shown(took, "B"), self.shown("claude", "C")), ([signal["id"]],) * 2)
                    self.assertEqual(self.board(took, "B")[0]["asker"],
                                     {"harness": asked, "session_id": "A", "window": "42"})

                    out = self.answer(took, "B", signal)
                    self.assertEqual((out["ok"], out.get("state")), (True, "submitted"), out)
                    for _published in ("at once", "by the next pass"):
                        self.assertEqual((self.shown(took, "B"), self.board("claude", "C")), ([], []), _published)
                        self.assertEqual(self.sent(took, "B"), [(signal["id"], [CHOICES[0]])], _published)
                        self.look_again()

                    calls, row = self.carry(signal, to=(took, "B"))
                    self.assertEqual((len(calls), self.transfers()), (1, [(took, "B")]))
                    self.assertEqual(self.carry(signal, to=(took, "B"))[0], [])
                    for word in (*TEXT.splitlines(), "1) " + CHOICES[0], "2) " + CHOICES[1], "[42]",
                                 asked + " session A", str(self.f.root), "\n" + CHOICES[0] + "\n"):
                        self.assertIn(word, row["text"])
                    self.f.consume(dict(signal, harness=took), row["text"], sid="B")
                    source = self.source(signal)
                    self.assertEqual((source["lifecycle"], source["completion"]["answer"], source["completion"]["actor"]),
                                     ("answered", CHOICES[0], "fleet"))
                    self.look_again()
                    self.assertEqual((self.board(took, "B"), self.board("claude", "C")), ([], []))
                    with contextlib.suppress(StopIteration):
                        self.assertEqual(self.f.courier(signal, to=(took, "B"))[0], [])

    def elsewhere(self, signal):
        """The question as Fleet's row names it, and the call Fleet makes for one action on it."""
        from tools.fleet.explorer.runtime import ExplorerRuntime
        row = {"id": signal["id"], "harness": signal["harness"], "session_id": signal["session_id"]}
        return row, lambda *effect: ExplorerRuntime.execute_question_action(effect)

    def test_fleet_leaves_it_to_the_windows(self):
        """12-30: an answer picked in Fleet took it off every panel and reached no window."""
        from tools.fleet.session_block import unanswerable_state
        picked = {"answers": {"message-response": [CHOICES[0]]}}
        for asked in HARNESSES:
            with self.fresh(asked=asked):
                signal = self.ask(asked)
                self.look_again()
                row, fleet = self.elsewhere(signal)
                opened = fleet("questions.read", row)
                self.assertIs(opened["support"]["supported"], True, "its window is open: answered in Fleet as before")
                self.over.add("A")
                self.look_again()
                late = fleet("questions.submit", {**opened, **row}, picked)      # it closed while Fleet showed it
                for seen in (fleet("questions.read", row), late):
                    self.assertEqual((seen["state"], seen["support"]["supported"], seen["actions"],
                                      unanswerable_state(seen["support"]["reason"], own=False)),
                                     ("open", False, [], "answer_any_window"))
                self.look_again()
                self.assertEqual((self.shown("claude", "B"), self.shown("codex", "C")), ([signal["id"]],) * 2)
                self.assertTrue(self.answer("claude", "B", signal)["ok"])
                self.assertEqual(len(self.carry(signal, to=("claude", "B"))[0]), 1)
            with self.fresh(asked=asked, end="not told"):
                signal = self.ask(asked)
                self.unsure.add("A")
                self.look_again()
                row, fleet = self.elsewhere(signal)
                opened = fleet("questions.read", row)
                self.assertEqual(fleet("questions.submit", {**opened, **row}, picked)["state"], "submitted")

    def test_the_command_gives_the_answer_to_the_session_that_runs_it(self):
        def command(signal, recorder):
            said = io.StringIO()
            with mock.patch.object(questions, "_recorder", return_value=recorder), \
                 mock.patch.object(questions, "load_board", return_value=waits.cached_view(request=False)), \
                 contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                return questions.main(["answer", signal["id"], "--choice", "2"]), said.getvalue()
        for took in HARNESSES:
            with self.fresh(took=took):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                code, said = command(signal, None)                               # a plain shell is no window
                self.assertEqual(code, 2, said)
                self.assertIn("open window's panel", said)
                self.look_again()
                self.assertEqual(self.shown("claude", "C"), [signal["id"]])
                code, said = command(signal, (took, "B"))
                self.assertEqual(code, 0, said)
                self.look_again()
                self.assertEqual(self.shown("claude", "C"), [])
                calls, row = self.carry(signal, to=(took, "B"))
                self.assertEqual((len(calls), self.transfers()), (1, [(took, "B")]))
                self.f.consume(dict(signal, harness=took), row["text"], sid="B")
                self.assertEqual(self.source(signal)["completion"]["answer"], CHOICES[1])

    def test_a_windows_own_question_comes_first(self):
        with self.fresh():
            closed = self.ask()
            own = self.ask("codex", "B", text="Its own, asked later?")
            self.over.add("A")
            self.look_again()
            self.assertEqual(self.shown("codex", "B"), [own["id"], closed["id"]])
            self.assertEqual(self.shown("claude", "C"), [closed["id"]])
            view = waits.cached_view(request=False)
            self.assertEqual((view["by_session"], view["total"]), ({("codex", "B"): [own["id"]]}, 1),
                             "each window's own count stays what it was")

    def test_a_question_written_without_a_number_stands_too(self):
        with self.fresh():
            signal = self.ask(number="")
            self.assertNotIn("window", self.source(signal))
            self.over.add("A")
            self.look_again()
            (row,) = self.board("codex", "B")
            self.assertEqual(row["asker"], {"harness": "claude", "session_id": "A"})
            self.assertTrue(self.answer("codex", "B", signal)["ok"])
            _calls, row = self.carry(signal, to=("codex", "B"))
            self.assertIn("(claude session A, working in ", row["text"])

    # 2 ------------------------------------------------------------------------------------------

    def test_a_successor_a_live_window_and_an_end_not_told_are_as_before(self):
        for case in ("successor", "live", "unknown"):
            with self.fresh(case=case):
                signal = self.ask()
                if case == "successor":
                    handover.record_retire_handover("A", "claude", "S", "codex", jobs=self.f.jobs,
                        successor_seat=tidy.Seat("pane", "seat-of-S", "fixture:S"))
                    self.over.add("A")
                elif case == "unknown":
                    self.unsure.add("A")
                self.look_again()
                holder = ("codex", "S") if case == "successor" else ("claude", "A")
                self.assertEqual((self.shown(*holder), self.board("opencode", "C")), ([signal["id"]], []))
                (row,) = self.board(*holder)
                self.assertNotIn("asker", row)
                self.assertEqual(self.answer("opencode", "C", signal, revision=row["revision"]),
                                 {"ok": False, "reason": "question-changed"})
                self.assertTrue(self.answer(*holder, signal)["ok"])
                self.assertNotIn("taker", waits._selected_entry(waits._message_envelope(signal))["response"])

    def test_what_was_answered_withdrawn_or_folded_by_age_stands_nowhere(self):
        for case in ("answered", "withdrawn", "72 hours"):
            with self.fresh(case=case):
                signal = self.ask()
                if case == "answered":
                    self.f.direct(signal, "1")
                self.over.add("A")
                if case == "withdrawn":
                    waits.close_ownerless_message(signal["id"], {"actor": "person"})
                if case == "72 hours":
                    self.ahead = waits.OLDER_AFTER - MINUTE
                    self.look_again()
                    self.assertEqual(self.shown("codex", "B"), [signal["id"]])
                    self.ahead = waits.OLDER_AFTER + MINUTE
                self.look_again()
                self.assertEqual((self.board("codex", "B"), self.board("claude", "A")), ([], []))

    # 3 ------------------------------------------------------------------------------------------

    def test_two_windows_that_answer_at_once_send_one_answer(self):
        for moment in ("after the other", "between its reading and its answer"):
            with self.fresh(moment=moment):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                (row,) = self.board("claude", "B")
                if moment == "after the other":
                    first = self.answer("codex", "C", signal)
                    second = self.answer("claude", "B", signal, revision=row["revision"], value=CHOICES[1])
                else:
                    real, held = waits._claim_selected_action, []

                    def claim(*args, **kwargs):
                        if not held:
                            held.append(None)
                            held.append(self.answer("codex", "C", signal, revision=row["revision"]))
                        return real(*args, **kwargs)
                    # (the seat lock is one per seat: the other window's whole answer runs at the claim itself)
                    with mock.patch.object(tidy, "seat_lock", side_effect=lambda *_a, **_k: contextlib.nullcontext()), \
                            mock.patch.object(waits, "_claim_selected_action", side_effect=claim):
                        second = self.answer("claude", "B", signal, revision=row["revision"], value=CHOICES[1])
                    first = held[1]
                self.assertEqual((first["ok"], second), (True, {"ok": False, "reason": ELSEWHERE}))
                self.assertEqual((self.sent("codex", "C"), self.board("claude", "B")), ([(signal["id"], [CHOICES[0]])], []))
                self.assertEqual(self.carry(signal, to=("claude", "B"))[0], [])
                calls, sent = self.carry(signal, to=("codex", "C"))
                self.assertEqual((len(calls), self.transfers()), (1, [("codex", "C")]))
                self.f.consume(dict(signal, harness="codex"), sent["text"], sid="C")
                self.assertEqual(self.source(signal)["completion"]["answer"], CHOICES[0])
                self.look_again()
                self.assertEqual(self.answer("claude", "B", signal, revision=row["revision"]),
                                 {"ok": False, "reason": ELSEWHERE}, "and later too, once it was received")

    def test_a_window_still_reading_it_is_told_once_and_lets_it_go(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            (row,) = self.board("claude", "B")
            shown = {"id": row["id"], "revision": row["revision"], "asker": row["asker"]}
            self.assertTrue(self.answer("codex", "C", signal)["ok"])
            for _reading in ("on its way", "received"):
                (left,) = self.board("claude", "B", retained=[shown])
                self.assertEqual((left["left"], left["answerable"], left["reason"], left.get("request_state")),
                                 (True, False, "answered-elsewhere", None), _reading)
                (mine,) = self.board("codex", "C", retained=[shown])
                self.assertEqual((mine.get("left"), mine["request_state"]),
                                 (None, "submitted" if _reading == "on its way" else "applied"))
                if _reading == "on its way":
                    _calls, sent = self.carry(signal, to=("codex", "C"))
                    self.f.consume(dict(signal, harness="codex"), sent["text"], sid="C")
                    self.look_again()

    def test_one_withdrawn_while_it_is_read_says_cancelled(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            (row,) = self.board("claude", "B")
            waits.close_ownerless_message(signal["id"], {"actor": "person"})
            (left,) = self.board("claude", "B", retained=[{key: row[key] for key in ("id", "revision", "asker")}])
            self.assertEqual((left["left"], left["answerable"], left["request_state"]), (True, False, "cancelled"))

    def test_it_stays_while_nothing_observes_the_waits(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            (row,) = self.board("claude", "B")
            shown = {"id": row["id"], "revision": row["revision"], "asker": row["asker"]}
            (kept,) = shell.session_questions("claude", "B", view={}, retained=[shown])
            self.assertEqual((kept["answerable"], kept["asker"], kept.get("left")), (True, row["asker"], None))
            with mock.patch.object(questions, "load_board", return_value=None):
                self.assertEqual(self.answer("claude", "B", signal, revision=row["revision"]), {"ok": False, "reason":
                    "not sent · checking that the window that asked has closed · Enter again"})

    # 4 ------------------------------------------------------------------------------------------

    def test_a_window_that_closed_before_its_answer_arrived_gives_the_question_back(self):
        for took in HARNESSES:
            with self.fresh(took=took, handed="no"):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                self.assertTrue(self.answer(took, "B", signal)["ok"])
                self.over.add("B")
                self.carry(signal, to=("claude", "C"))
                self.back_on_the_open_windows(signal, took)
            with self.fresh(took=took, handed="its hook never took it"):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                self.assertTrue(self.answer(took, "B", signal)["ok"])
                self.f.shell = False
                calls, row = self.carry(signal, to=(took, "B"))
                self.f.shell = True
                if took != "codex":                         # (Codex has its queue, not the hook)
                    self.assertEqual((calls, row["state"]), ([], "pending"))
                    self.over.add("B")
                    self.ahead += 2 * MINUTE                # the lease of the pass that made it has run out
                    self.carry(signal, to=("claude", "C"))
                    self.back_on_the_open_windows(signal, took)

    def back_on_the_open_windows(self, signal, took):
        """The question stands again, says why, and the next window that answers it gets the answer once."""
        self.look_again()
        self.assertEqual((self.shown("claude", "C"), self.shown("codex", "D")), ([signal["id"]],) * 2)
        (row,) = self.board("claude", "C")
        self.assertTrue(row["questions"][0]["question"].startswith(NOT_RECEIVED + "\n\n" + TEXT), row["questions"])
        self.assertTrue(self.answer("claude", "C", signal, value=CHOICES[1])["ok"])
        self.assertEqual(self.board("codex", "D"), [])
        self.ahead += 2 * MINUTE
        calls, sent = self.carry(signal, to=("claude", "C"))
        self.assertEqual(len(calls), 1)
        self.assertEqual([pair for pair in self.transfers() if pair != (took, "B")], [("claude", "C")])
        self.f.consume(signal, sent["text"], sid="C")
        self.assertEqual(self.source(signal)["completion"]["answer"], CHOICES[1])

    def test_an_answer_that_could_not_be_written_leaves_the_question_on_every_window(self):
        for took in HARNESSES:
            with self.fresh(took=took):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                with mock.patch.object(notice, "notify", return_value=None):
                    said = self.answer(took, "B", signal)
                self.assertEqual((said["ok"], said["reason"]), (False, "not sent · Enter again"))
                for _look in range(2):                          # at once, and after the producer's next pass
                    self.assertEqual([self.shown(*window) for window in ((took, "B"), ("claude", "C"), ("codex", "D"))],
                                     [[signal["id"]]] * 3)
                    self.look_again()
                self.assertTrue(self.answer("claude", "C", signal, value=CHOICES[1])["ok"])
                self.assertEqual((self.board(took, "B"), self.board("codex", "D")), ([], []))
                calls, sent = self.carry(signal, to=("claude", "C"))
                self.assertEqual((len(calls), self.transfers()), (1, [("claude", "C")]))
                self.f.consume(signal, sent["text"], sid="C")
                self.assertEqual(self.source(signal)["completion"]["answer"], CHOICES[1])

    def test_an_answer_that_may_have_gone_is_not_sent_again_and_its_window_says_so(self):
        for took in HARNESSES:
            with self.fresh(took=took):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                with mock.patch.object(notice, "notify", side_effect=OSError("disk")):
                    self.assertFalse(self.answer(took, "B", signal)["ok"])
                for _look in range(2):
                    said = {}
                    for window in ((took, "B"), ("claude", "C"), ("codex", "D")):
                        elsewhere = []
                        self.assertEqual(shell.session_questions(*window, view=waits.cached_view(request=False),
                                                                 elsewhere=elsewhere), [])
                        said[window] = [(row["id"], row["request_state"]) for row in elsewhere]
                    self.assertEqual(said, {(took, "B"): [(signal["id"], "unknown")], ("claude", "C"): [], ("codex", "D"): []})
                    self.look_again()

    def test_an_answer_handed_to_a_window_that_then_closed_is_looked_for_there(self):
        """OpenCode's store, Claude's transcript and Codex's queue each say whether it was read."""
        import dispatch_recipient_receipt as receipts
        import peer_obligations as obligations
        # (the last: what was handed over names no window any more, so the one that took the question is looked at)
        for took in ("claude", "opencode"):
            for arrived, unread in ((True, False), (False, False), (None, False), (None, True)):
                with self.fresh(took=took, arrived=arrived, unread=unread):
                    signal = self.ask()
                    self.over.add("A")
                    self.look_again()
                    self.assertTrue(self.answer(took, "B", signal)["ok"])
                    calls, _row = self.carry(signal, to=(took, "B"))
                    self.assertEqual(len(calls), 1)
                    self.over.add("B")

                    def evidence(harness, sid, record, storage, **_options):
                        self.assertEqual((harness, sid), (took, "B"))
                        import dispatch_pending_delivery as pending
                        pair = (record["delivery_id"], receipts.identity_binding(
                            pending.received_ack_identity(record, storage, record["delivery_id"])))
                        return None if arrived is None else {
                            "harness": harness, "session_id": sid, "source": receipts.SOURCE_BY_HARNESS[harness],
                            "bindings": [pair] if arrived else [], "unanswered": [], "passed_at": "", "last_at": ""}
                    with mock.patch.object(receipts, "conversation_evidence", side_effect=evidence), \
                         mock.patch.object(obligations, "_handed_session", **(
                             {"return_value": {}} if unread else {"side_effect": obligations._handed_session})):
                        self.carry(signal, to=("claude", "C"))
                        if arrived:
                            self.assertEqual(self.source(signal)["lifecycle"], "answered")
                            continue
                        self.look_again()
                        self.assertEqual(self.board("claude", "C"), [], "not told yet")
                        self.ahead += 2 * MINUTE if arrived is False else 1.1 * HOUR
                        self.carry(signal, to=("claude", "C"))
                    self.back_on_the_open_windows(signal, took)

    def test_an_answer_set_aside_unconfirmed_comes_back_once_its_window_closes(self):
        """The window that took it went on to another prompt before any receipt, then closed without it (12-30)."""
        import codex_queue_delivery as queue
        import dispatch_recipient_receipt as receipts

        def evidence(harness, sid, record, storage, **_options):
            return {"harness": harness, "session_id": sid, "source": receipts.SOURCE_BY_HARNESS[harness],
                    "bindings": [], "unanswered": [], "passed_at": "", "last_at": ""}
        for took in HARNESSES:
            with self.fresh(took=took), \
                 mock.patch.object(receipts, "conversation_evidence", side_effect=evidence), \
                 mock.patch.object(queue, "received_texts", return_value=[]), \
                 mock.patch.object(queue, "take_back", return_value="item"):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                self.assertTrue(self.answer(took, "B", signal)["ok"])
                self.assertEqual(len(self.carry(signal, to=(took, "B"))[0]), 1)
                prompted = tidy.state_root() / "prompt-seq" / (tidy._native_session_key(took, "B") + ".json")
                prompted.parent.mkdir(parents=True, exist_ok=True)
                self.ahead += MINUTE
                prompted.write_text(json.dumps({"harness": took, "sid": "B", "at": time.time(), "sequence": 9}))
                self.ahead += MINUTE
                self.carry(signal, to=(took, "B"))
                self.look_again()
                self.assertEqual(self.board("claude", "C"), [], "it may still have it")
                self.over.add("B")
                for _pass in range(2):
                    self.ahead += 2 * MINUTE
                    self.carry(signal, to=("claude", "C"))
                self.back_on_the_open_windows(signal, took)

    def test_a_codex_window_that_closed_gives_up_what_its_queue_still_held(self):
        import codex_queue_delivery as queue
        for held in (True, False):
            with self.fresh(held=held):
                signal = self.ask()
                self.over.add("A")
                self.look_again()
                self.assertTrue(self.answer("codex", "B", signal)["ok"])
                calls, _row = self.carry(signal, to=("codex", "B"))
                self.assertEqual(len(calls), 1)
                self.over.add("B")
                with mock.patch.object(queue, "received_texts", return_value=[]), \
                        mock.patch.object(queue, "take_back", return_value="its-item" if held else None) as taken:
                    self.carry(signal, to=("claude", "C"))
                    self.assertEqual(taken.call_args.args[1], "B")
                    self.look_again()
                    if not held:                            # that queue tells nothing: an hour, as for any missed answer
                        self.assertEqual(self.board("claude", "C"), [])
                        self.ahead += 1.1 * HOUR
                        self.carry(signal, to=("claude", "C"))
                    self.back_on_the_open_windows(signal, "codex")

    def test_the_answer_goes_on_with_the_seat_of_the_window_that_took_it(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            self.assertTrue(self.answer("claude", "B", signal)["ok"])
            handover.record_retire_handover("B", "claude", "S", "codex", jobs=self.f.jobs,
                                            successor_seat=tidy.Seat("pane", "seat-of-S", "fixture:S"))
            self.over.add("B")
            calls, row = self.carry(signal, to=("codex", "S"))
            self.assertEqual((len(calls), self.transfers()), (1, [("codex", "S")]))
            self.f.consume(dict(signal, harness="codex"), row["text"], sid="S")
            self.assertEqual(self.source(signal)["lifecycle"], "answered")

    # 5 ------------------------------------------------------------------------------------------

    def test_the_window_that_asked_has_its_question_back_when_it_is_open_again(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            (row,) = self.board("codex", "B")
            shown = {"id": row["id"], "revision": row["revision"], "asker": row["asker"]}
            self.over.clear()
            self.assertEqual(self.answer("codex", "B", signal), {"ok": False, "reason":
                "not sent · the window that asked is open again · answer there"}, "before the next pass says so too")
            self.assertIsNone(self.f.record(signal))
            self.look_again()
            self.assertEqual((self.shown("claude", "A"), self.board("codex", "B")), ([signal["id"]], []))
            (left,) = self.board("codex", "B", retained=[shown])
            self.assertEqual((left["left"], left["answerable"], left["reason"]), (True, False, "asking-window-open"))
            self.assertTrue(self.answer("claude", "A", signal)["ok"])
            calls, sent = self.carry(signal, to=("claude", "A"))
            self.assertEqual((len(calls), self.transfers()), (1, [("claude", "A")]))
            self.f.consume(signal, sent["text"])
            self.assertEqual(self.source(signal)["lifecycle"], "answered")

    def test_an_end_once_told_stays_told_until_the_window_is_open_again(self):
        """12-30, v4.187.0 in real windows: another Claude starting up left the next census short, the end was not told
        any more, and the question took no answer and left every panel."""
        for asked, took in zip(HARNESSES, ("codex", "opencode", "claude")):
            with self.fresh(asked=asked, took=took):
                signal = self.ask(asked)
                self.over.add("A")
                self.look_again()
                self.unsure.add("A")
                (row,) = self.board(took, "B")
                for _pass in range(2):
                    self.look_again()
                    self.assertEqual((self.shown(took, "B"), self.shown("claude", "C")), ([signal["id"]],) * 2)
                self.assertEqual(self.board(took, "B")[0]["revision"], row["revision"], "the same question as shown")
                self.assertTrue(self.answer(took, "B", signal)["ok"])
                self.look_again()
                calls, sent = self.carry(signal, to=(took, "B"))
                self.assertEqual((len(calls), self.transfers()), (1, [(took, "B")]))
                self.f.consume(dict(signal, harness=took), sent["text"], sid="B")
                self.assertEqual(self.source(signal)["completion"]["answer"], CHOICES[0])
        with self.fresh(case="open again"):
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            self.over.clear()
            self.look_again()
            self.unsure.add("A")
            self.look_again()
            self.assertEqual((self.shown("claude", "A"), self.board("codex", "B")), ([signal["id"]], []))
        with self.fresh(case="its seat went on"):
            signal = self.ask()
            handover.record_retire_handover("A", "claude", "S", "codex", jobs=self.f.jobs,
                successor_seat=tidy.Seat("pane", "seat-of-S", "fixture:S"))
            self.over.add("A")
            self.look_again()
            self.unsure.add("A")
            self.look_again()
            self.assertEqual((self.shown("codex", "S"), self.board("claude", "A")), ([signal["id"]], []))
            self.assertTrue(self.answer("codex", "S", signal)["ok"])
            self.assertEqual((len(self.carry(signal, to=("codex", "S"))[0]), self.transfers()), (1, [("codex", "S")]))

    def test_an_answer_already_given_stays_with_the_window_that_gave_it(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            self.assertTrue(self.answer("codex", "B", signal)["ok"])
            self.over.clear()                               # the asking window is opened again meanwhile
            self.look_again()
            self.assertEqual((self.board("claude", "A"), self.sent("codex", "B")), ([], [(signal["id"], [CHOICES[0]])]))
            self.assertEqual(waits.close_message("claude", "A", signal["seat_key"], signal["id"])["state"], "submitted")
            self.assertEqual(self.carry(signal, to=("claude", "A"))[0], [])
            calls, _row = self.carry(signal, to=("codex", "B"))
            self.assertEqual((len(calls), self.transfers()), (1, [("codex", "B")]))

    def test_another_session_does_not_close_it_over_an_answer_on_its_way(self):
        with self.fresh():
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            self.assertTrue(self.answer("codex", "B", signal)["ok"])
            other = {"actor": "session", "harness": "claude", "session_id": "C"}
            self.assertIsNone(waits.close_ownerless_message(signal["id"], other))
            self.assertEqual(self.source(signal)["lifecycle"], "open")
            self.over.add("B")
            self.assertEqual(waits.close_ownerless_message(signal["id"], other)["state"], "cancelled")

    # 6 ------------------------------------------------------------------------------------------

    def test_the_whole_projection_draws_it_for_each_window(self):
        """``panel_projection`` as the host asks for it: the rows' words, the counts, and what the tab metadata is told."""
        from fleet import herdr_projection
        with self.fresh(), mock.patch.object(herdr_projection, "project_panel") as told, \
                mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
            signal = self.ask()
            self.over.add("A")
            self.look_again()
            table = self.f.root / "state" / "agent-fleet" / "tag-assignments.json"
            table.write_text(json.dumps({"version": 1, "assignments": [
                {"harness": "codex", "session_id": "B", "tag": "2c", "first_seen": 1.0, "started_at": 1.0}]}), encoding="utf-8")
            binding = {"harness": "codex", "sid": "B"}
            drawn = shell.panel_projection("codex", "B", columns=53, popup_columns=76, side=True, pane_binding=binding)
            (item,) = drawn["questions"]
            words = lambda parts: "".join(part["text"] for part in parts)  # noqa: E731
            view = item["questions"][0]["display"]
            self.assertEqual((item["id"], words(view["brief_word"]), words(view["note"][0])),
                             (signal["id"], "[42] 닫힘", "물은 창 [42]는 닫혔습니다. 고르신 답은 이 창 [2c]가 받아 이어 갑니다."))
            _binding, values, listed = told.call_args.args
            self.assertEqual(herdr_projection._panel_counts("codex", "B", values, listed), (0, 0),
                             "a tab's own question count stays its window's")

    def test_a_panel_reads_no_more_files_for_it_than_for_its_own(self):
        def reads(harness, sid):
            seen = []
            real = Path.read_text

            def read_text(path, *args, **kwargs):
                seen.append(path.name)
                return real(path, *args, **kwargs)
            view = waits.cached_view(request=False)
            from peer_read_context import PeerReadContext
            with mock.patch.object(Path, "read_text", read_text):
                rows = shell.session_questions(harness, sid, view=view,
                                               display_reads=waits.PanelQuestionReads(PeerReadContext()))
            return len(rows), sorted(name for name in seen if name.endswith(".json"))
        with self.fresh():
            self.assertEqual(reads("codex", "B")[0], 0)
            for number in range(3):
                self.ask(text="Question %d?" % number)
            self.look_again()
            own = reads("claude", "A")
            none = reads("codex", "B")
            self.over.add("A")
            self.look_again()
            other = reads("codex", "B")
            self.assertEqual((own[0], other), (3, own), "three questions of one closed window: its one file, as for its own")
            self.assertEqual(none, (0, []), "a window with nothing to show reads nothing")


SCRIPT = r"""
const assert=require('node:assert/strict'),[dir,raw]=process.argv.slice(1),view=require(dir+'/panel-view.cjs'),create=require(dir+'/block-input.cjs');
const {items,labels}=JSON.parse(raw),str=row=>row.map(part=>part.text).join('');
const cellWidth=s=>[...String(s)].reduce((n,c)=>n+(c.codePointAt(0)>=0x2e80?2:1),0);
const sent=[];let reply={ok:true,state:'submitted'};
const block=create({changed(){},answer:async request=>{sent.push(request);return reply;},action(){},cellWidth});
const show=(...rows)=>block.update(rows,'',{labels,styles:{g_blocked:{foreground:174},dim:{dim:true}}});
const panel=width=>{const wait=block.summary()?.waits.length||0;
  return view.render({width,height:30,side:true,fill:true,native:{},state:'idle',harness:'codex',configuration:{},frame:0,cellWidth,
    model:{tag:'[2c]',repo:[{text:'cairn'}],selected:[{text:'m'}],messages:[],memory_items:[],...(wait?{wait:'◑ 답 대기 '+wait}:{}),labels:{...labels,answer_action:'↵ 답하기 · Ctrl+]'}},
    brief:()=>block.summary(),sent:()=>block.sent()}).rows.map(str);};
const popup=(columns,budget=40)=>block.detail({budget,columns}).map(str);
"""


class ClosedWindowPanelTest(unittest.TestCase):
    """The row and the popup the person chose (12-29), drawn by the real presentation, editor and panel painter."""

    def item(self, ident="closed", text="물은 창이 닫힌 질문의 첫 줄입니다. 이렇게 둘까요?\n둘째 줄.", **fields):
        return {"id": "S4:" + ident, "revision": "a" * 64, "answerable": True, "questions": [
            {"id": "message-response", "question": text, "choices": ["그대로", "바꾸기"], "recommended": 0, "free_text": True}],
            **({"asker": {"harness": "claude", "session_id": "A", "window": "42"}} if ident == "closed" else {}), **fields}

    def draw(self, script, *items, popup=76, width=53, here="[2c]", lang="ko"):
        from fleet.session_block import question_presentations
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
            question_presentations(items, popup, brief_columns=width - 4, here=here)
            labels = shell.block_labels(popup)
        styled = lambda line: [{"text": text, "key": key} for text, key in line]  # noqa: E731
        for item in items:
            for question in item["questions"]:
                question["display"] = {key: styled(value) if key in ("head", "brief_line", "brief_word")
                                       else [styled(line) for line in value] for key, value in question["display"].items()}
        done = subprocess.run(["node", "-e", SCRIPT + "(async()=>{" + script + "})().catch(e=>{console.error(e);process.exit(1);});",
                               str(ROOT / "utilities/session-shell"), json.dumps({"items": items, "labels": labels}, ensure_ascii=False)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def test_the_row_leads_with_the_closed_window_after_this_windows_own(self):
        self.draw(r"""
show(items[0]);
assert.ok(panel(53).includes('│ │ ◑ [42] 닫힘 · 물은 창이 닫힌 질문의… ↵ 답하기 │ │'),panel(53).join('\n'));
for(const width of [30,36,40,60]){const row=panel(width).find(line=>line.includes('◑ [42] 닫힘 · 물은')&&line.includes('↵'));
  assert.ok(row,panel(width).join('\n'));assert.equal(cellWidth(row),width);}
assert.deepEqual(block.references(),[{id:'S4:closed',revision:'a'.repeat(64),asker:{harness:'claude',session_id:'A',window:'42'}}]);
show(items[1],items[0]);
const at=panel(53).findIndex(line=>line.includes('◑ 답 대기 · 이 창의 질문'));
assert.ok(at>0&&panel(53)[at+1].includes('◑ [42] 닫힘 · 물은 창이'),panel(53).join('\n'));
""", self.item(), self.item("own", "이 창의 질문입니다."))

    def test_the_popup_says_between_the_words_and_the_choices_who_takes_the_answer(self):
        self.draw(r"""
show(items[0]);block.enter();
const said='물은 창 [42]는 닫혔습니다. 고르신 답은 이 창 [2c]가 받아 이어 갑니다.',all=popup(72),at=all.indexOf(said);
assert.ok(at>0,all.join('\n'));
assert.ok(/^─+$/.test(all[at-1])&&!all[at+1].trim()&&all[at+2].startsWith('▶ 1  그대로'),all.join('\n'));
for(const budget of [6,8,10,12]){const rows=popup(72,budget);assert.ok(rows.length<=budget&&rows.some(line=>line.includes('1  그대로')),budget+'\n'+rows.join('\n'));}
block.input(Buffer.from('\r'));await new Promise(setImmediate);
assert.deepEqual(sent,[{question_id:'S4:closed',revision:'a'.repeat(64),answers:{'message-response':['그대로']}}]);
assert.equal(block.focused,false);assert.equal(block.summary(),null);assert.ok(panel(53).some(line=>line.includes('✓ 답 보냄 · 그대로')));
""", self.item())
        for here, number, said in (("[21]", "43", "물은 창 [43]은 닫혔습니다. 고르신 답은 이 창 [21]이 받아 이어 갑니다."),
                                   ("[?]", "", "물은 창은 닫혔습니다. 고르신 답은 이 창이 받아 이어 갑니다.")):
            asker = {"harness": "claude", "session_id": "A", **({"window": number} if number else {})}
            self.draw("show(items[0]);block.enter();assert.ok(popup(72).includes(%s),popup(72).join('\\n'));"
                      % json.dumps(said, ensure_ascii=False), self.item(asker=asker), here=here)
        self.draw(r"""
show(items[0]);block.enter();
assert.ok(popup(100).includes('The window that asked, [42], has closed. This window [2c] takes your answer and goes on from it.'),popup(100).join('\n'));
assert.ok(panel(60).some(line=>line.includes('◑ [42] closed · ')),panel(60).join('\n'));
""", self.item(), popup=104, lang="en")

    def test_one_answered_elsewhere_leaves_at_once_and_says_so_only_while_it_is_read(self):
        self.draw(r"""
show(items[0]);show(items[1]);
assert.equal(block.summary(),null);assert.deepEqual(block.references(),[]);
assert.ok(!panel(53).some(line=>line.includes('QUESTIONS')),panel(53).join('\n'));
show(items[0]);block.enter();show(items[1]);
assert.ok(popup(72)[0].includes('이미 다른 곳에서 답하셨습니다'),popup(72).join('\n'));
assert.deepEqual(block.summary().waits,[]);
block.input(Buffer.from('\r'));await new Promise(setImmediate);assert.deepEqual(sent,[]);
block.leave();assert.equal(block.summary(),null);assert.deepEqual(block.references(),[]);
show(items[0]);reply={ok:false,reason:'이미 다른 곳에서 답하셨습니다'};block.enter();
block.input(Buffer.from('\r'));await new Promise(setImmediate);
assert.equal(sent.length,1);assert.ok(block.focused&&popup(72).some(line=>line==='이미 다른 곳에서 답하셨습니다'),popup(72).join('\n'));
""", self.item(), self.item(answerable=False, left=True, reason="answered-elsewhere"))


if __name__ == "__main__":
    unittest.main()
