"""12-29: an answer the person picked in the panel reaches the asking window once, or is theirs to give again.

12-28: an answer was typed into a Claude window whose turn was cut off at once. The window's next prompt ended the
delivery as handed over, nobody looked whether the answer had arrived, and the question read "answer sent" for good;
four more had arrived and never read so. Now the courier's ordinary pass reads the conversation the answer was handed
to, from the hand-over on (`peer_obligations.settle_handed_answer`): its receipt there closes the question; an answer
that never arrived goes once more within the hour, else the question stands in the panel again and says why.

The questions are registered, answered, carried and taken through the real code in a private state root
(fixtures/message_questions.py); only native census, RPC and I/O are fixtures, and the transcript is written here as
Claude Code writes it. No window, process or model is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import dataclasses
import importlib.util
import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import dispatch_pending_delivery as pending  # noqa: E402
import dispatch_recipient_receipt as receipts  # noqa: E402
import human_gate_observation as observation  # noqa: E402
import human_wait_state as waits  # noqa: E402
import peer_obligations as obligations  # noqa: E402
import questions  # noqa: E402
import session_notice  # noqa: E402
import session_shell as shell  # noqa: E402
import session_tidy as tidy  # noqa: E402

SID = "missed-answer-session"
WHY = "The answer you chose did not reach that session. Please choose again."
MINUTE, HOUR = 60, 3600


class MissedAnswerTest(unittest.TestCase):
    @contextlib.contextmanager
    def fresh(self, labels="A", **subtest):
        """One case: its own private state root, one Claude window, one question per label."""
        from fixtures.message_questions import MessageQuestionFixture
        with self.subTest(**subtest), MessageQuestionFixture() as self.f, mock.patch.object(
                observation, "_codex_rollout_waits", return_value={"complete": True, "pending": {}}), \
                mock.patch.object(observation, "_session_liveness_probe", return_value=lambda *_session: "live"), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.f.root / "claude")}):
            self.transcript = self.f.root / "claude" / "projects" / "-fixture" / (SID + ".jsonl")
            self.transcript.parent.mkdir(parents=True)
            self.ahead = 0.0
            self.write("assistant", "Asked.")
            self.signals = {label: self.f.ask("claude", SID, text="Question %s?" % label,
                                              choices=["answer-" + label, "other"])[0] for label in labels}
            now, now_ns, tick_ns = time.time, time.time_ns, time.monotonic_ns
            with mock.patch.object(time, "time", lambda: now() + self.ahead), \
                    mock.patch.object(time, "time_ns", lambda: now_ns() + int(self.ahead * 1e9)), \
                    mock.patch.object(time, "monotonic_ns", lambda: tick_ns() + int(self.ahead * 1e9)):
                yield

    # -- the window and its conversation ------------------------------------------------------------

    def write(self, kind, text="", **row):
        """One row of the window's own transcript, as Claude Code writes it, at this moment."""
        content = {"content": [{"type": "text", "text": text}]}
        event = {"type": kind, "sessionId": SID, "timestamp": receipts.utc_stamp(time.time()), **row}
        if kind != "attachment":
            event["message"] = {**content, "role": kind, **({"id": "msg-%d" % time.time_ns(), "model": "fixture"}
                                                          if kind == "assistant" else {})}
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")

    def prompt_taken(self):
        """The prompt hook's own boundary (``prompt-seq``)."""
        seat = self.f.seat("claude", SID)
        with tidy.seat_lock(seat.key):
            tidy.bump_prompt_seq(seat, "claude", SID, time.time())

    def cut(self):
        """The turn the typed answer began is cut off: its hook ran, and only a trace of the turn was written."""
        self.ahead += 1
        self.prompt_taken()
        self.write("attachment", attachment={"type": "model"})

    def turn(self, text="the person's own words"):
        self.ahead += 1
        self.prompt_taken()
        self.write("user", text)
        self.ahead += 1
        self.write("assistant", "Read.")

    def answer(self, label="A", values=None, action=None):
        signal = self.signals[label]
        envelope = waits.read_selected_request({"id": signal["id"], "harness": "claude", "session_id": SID})
        result = waits.submit_selected_response(envelope, {"answers": {"message-response": values or ["answer-" + label]}},
                                                action_id=action or "action-" + label)
        self.assertEqual(result["state"], "submitted", result)

    def carry(self):
        """One ordinary courier pass; what it typed into the window."""
        store = obligations.ObligationStore(self.f.root)
        real = type(self.f).record.__get__(self.f)
        live = {item["intent"]["delivery_id"] for item in store.list(kinds={"run-notice"})}
        shown = next((signal for signal in self.signals.values()
                      if (real(signal) or {}).get("delivery_id") in live), None)
        if shown is None:
            return []
        try:
            return self.f.courier(shown)[0]
        except StopIteration:   # the duty it reports on ended in this very pass; another answer may have gone
            return list(self.f.bodies)

    def states(self):
        """label -> delivery record / answer record / question."""
        out = {}
        for label, signal in self.signals.items():
            source = waits._read(waits._signal_path(signal)) or {}
            out[label] = "%s/%s/%s" % ((self.f.record(signal) or {}).get("state"), self.entry(label).get("state"),
                                       source.get("lifecycle"))
        return out

    def entry(self, label="A"):
        return waits._selected_entry(waits._message_envelope(self.signals[label])) or {}

    def duty(self, label="A"):
        store = obligations.ObligationStore(self.f.root)
        delivery = self.f.record(self.signals[label])["delivery_id"]
        return next(item for item in store.list(states={"pending", "unknown", "complete"}, kinds={"run-notice"})
                    if item["intent"]["delivery_id"] == delivery)

    def handed(self, labels="A"):
        """The answers typed into the resting window: the text it got."""
        for label in labels:
            self.answer(label)
        typed = self.carry()
        self.assertEqual(len(typed), 1)
        return typed[0]

    def take(self, text):
        """The window takes this text as a prompt: its hook receives it, and the model replies."""
        self.f.consume(self.signals["A"], text)
        self.turn(text)

    # -- what the person sees -----------------------------------------------------------------------

    def seen(self, label="A"):
        ahead, self.ahead = self.ahead, 0.0   # the published view's age is its file's own time
        try:
            self.assertTrue(waits._refresh_cache())
            view = waits.cached_view(request=False) or {}
            row = next((item for item in shell.session_questions("claude", SID, view=view)
                        if item["id"] == self.signals[label]["id"]), {})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                questions.main(["list"])
            return row, out.getvalue()
        finally:
            self.ahead = ahead

    def panel_after(self, *rows):
        """The panel's own question editor given each row in turn, the answer sent from this very panel first:
        how many questions it offers after each."""
        if not self.f.node:
            self.skipTest("Node is unavailable for the panel's editor")
        script = """const [,file,data]=process.argv,rows=JSON.parse(data);
const block=require(file)({changed(){},action(){},cellWidth:s=>[...String(s)].length,answer:async()=>({ok:true,state:'submitted'})});
console.log(JSON.stringify(rows.map(row=>{block.update([row]);return (block.summary()?.waits||[]).filter(w=>w.answerable).length;})));"""
        out = subprocess.run([self.f.node, "-e", script, str(ROOT / "utilities/session-shell/block-input.cjs"),
                              json.dumps(rows)], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def assert_back_in_the_panel(self, label="A"):
        from fleet.session_block import question_presentations
        row, listing = self.seen(label)
        self.assertTrue(row.get("answerable"), row)
        self.assertEqual(row["questions"][0]["question"].splitlines(), [WHY, "", "Question %s?" % label])
        self.assertIn(WHY, listing)
        shown = question_presentations([row], 80, brief_columns=60)[0]["questions"][0]["display"]
        self.assertIn(WHY, "".join(part[0] for part in shown["brief_line"]))
        self.assertEqual(self.states()[label], "rejected/open/open")

    # -- the scenes ----------------------------------------------------------------------------------

    def test_an_answer_whose_turn_was_cut_goes_once_more_and_is_received_once(self):
        for hook_ran in (True, False):
            with self.fresh(hook_ran=hook_ran):
                first = self.handed()
                if hook_ran:
                    self.cut()
                self.ahead += 20
                self.assertEqual(self.carry(), [], "a moment later nothing tells yet")
                self.assertEqual(self.duty()["state"], "pending", "the answer's duty stays until it is told")
                self.ahead += MINUTE
                again = self.carry()
                self.assertEqual(len(again), 1)
                self.assertIn("answer-A", again[0])
                self.assertIn(self.f.record(self.signals["A"])["delivery_id"], first)
                self.take(again[0])
                self.assertEqual(self.states(), {"A": "acked/applied/answered"})
                for _ in range(3):
                    self.ahead += 2 * MINUTE
                    self.assertEqual(self.carry(), [])
                self.assertEqual(self.transcript.read_text().count("Question answer (request="), 1)

    def test_a_receipt_in_the_conversation_closes_the_question_and_sends_nothing(self):
        for replied in (True, False):
            with self.fresh("AB", replied=replied):
                text = self.handed()   # its hook's own receipt is lost
                self.ahead += 1
                self.prompt_taken()
                self.answer("B")
                self.write("user", text)
                if replied:
                    self.write("assistant", "Read.")
                sent = self.carry()
                self.assertEqual(self.states()["A"], "acked/applied/answered")
                self.assertEqual(self.duty()["state"], "complete")
                sent += self.carry()
                self.assertEqual(len(sent), 1, "only B goes")
                self.assertNotIn("answer-A", sent[0])
                self.assertEqual((waits._read(waits._signal_path(self.signals["A"]))["completion"])["answer"], "answer-A")

    def test_a_question_whose_answer_was_acked_before_it_could_close_closes_on_the_next_pass(self):
        with self.fresh():
            text = self.handed()
            self.turn(text)
            with mock.patch.object(waits, "complete_message_answer", side_effect=OSError("storage")):
                self.assertEqual(self.carry(), [])
            self.assertEqual(self.states(), {"A": "acked/submitted/open"})
            self.assertEqual(self.carry(), [])
            self.assertEqual(self.states(), {"A": "acked/applied/answered"})

    def test_a_conversation_that_cannot_be_read_sends_and_ends_nothing(self):
        for case in ("gone", "not-read-to-the-end"):
            with self.fresh("AB", case=case):
                self.handed()
                self.cut()
                kept = self.transcript.read_bytes()
                bound = mock.patch.object(receipts, "MAX_CLAUDE_TRANSCRIPT_WINDOWS", 0 if case != "gone" else 8)
                if case == "gone":
                    self.transcript.unlink()
                with bound:
                    for wait in (2 * MINUTE, HOUR, 24 * HOUR):
                        self.ahead += wait
                        self.assertEqual(self.carry(), [])
                        self.assertEqual(self.states()["A"], "sent-ambiguous/submitted/open")
                    self.answer("B")
                    self.assertEqual(len(self.carry()), 1, "B is not held behind it")
                self.transcript.write_bytes(kept)
                self.assertEqual(self.carry(), [])
                self.assert_back_in_the_panel()   # read again a day later: too old to go by itself

    def test_text_back_in_the_input_box_is_never_typed_over_and_ends_with_one_receipt(self):
        with self.fresh():
            text = self.handed()
            self.cut()
            self.f.screen = {"state": "idle", "empty": False}
            for wait in (2 * MINUTE, 10 * MINUTE, 2 * HOUR):
                self.ahead += wait
                self.assertEqual(self.carry(), [])
                self.assertEqual(self.states(), {"A": "sent-ambiguous/submitted/open"})
            for _ in range(3):   # turns that leave the box alone (a background job's notification)
                self.turn("a background job ended")
                self.ahead += 2 * MINUTE
                self.assertEqual(self.carry(), [])
                self.assertEqual(self.states(), {"A": "sent-ambiguous/submitted/open"}, "it may still be sent")
            self.f.screen = {"state": "idle", "empty": True}
            self.take(text)   # the person sends it
            self.assertEqual(self.states(), {"A": "acked/applied/answered"})
            self.ahead += 2 * MINUTE
            self.assertEqual(self.carry(), [])

    def test_a_second_miss_or_an_hour_gives_the_question_back_with_the_reason(self):
        for case in ("second-miss", "an-hour"):
            with self.fresh(case=case):
                asked = self.seen()[0]
                self.handed()
                self.cut()
                sent = self.seen()[0]
                if case == "second-miss":
                    self.ahead += 2 * MINUTE
                    self.assertEqual(len(self.carry()), 1)
                    self.cut()
                    self.ahead += 2 * MINUTE
                else:
                    self.ahead += HOUR + MINUTE
                self.assertEqual(self.carry(), [], "nothing goes by itself any more")
                self.assert_back_in_the_panel()
                self.assertEqual(self.panel_after(asked, sent, self.seen()[0]), [1, 0, 1])
                self.assertEqual(self.duty()["state"], "complete")
                self.ahead += 2 * MINUTE
                self.assertEqual(self.carry(), [])
                self.answer(values=["other"], action="action-again")
                self.assertNotIn(WHY, self.seen()[1])
                typed = self.carry()
                self.assertEqual(len(typed), 1)
                self.assertIn("other", typed[0])
                self.take(typed[0])
                self.assertEqual(self.states(), {"A": "acked/applied/answered"})
                self.ahead += 2 * MINUTE
                self.assertEqual(self.carry(), [])

    def test_two_later_turns_without_it_tell_at_once_and_it_goes_when_the_window_rests(self):
        with self.fresh():
            self.handed()
            self.cut()
            self.f.screen = {"state": "working", "empty": True}
            self.turn()
            self.ahead += 40
            self.assertEqual(self.carry(), [], "one later turn may have passed it by")
            self.turn()
            self.assertEqual(self.carry(), [], "the window works")
            self.assertEqual(self.states(), {"A": "sent-ambiguous/submitted/open"})
            self.f.screen = {"state": "idle", "empty": True}
            typed = self.carry()
            self.assertEqual(len(typed), 1)
            self.take(typed[0])
            self.assertEqual(self.states(), {"A": "acked/applied/answered"})

    def test_a_resend_the_window_turned_away_is_not_typed_past_the_hour(self):
        reads = []

        class TurnsBusy:   # at rest when it is looked at, working when the text is to go in
            def keys(self):
                return ("state", "empty")

            def __getitem__(self, key):
                if key == "state":
                    reads.append(key)
                    return "idle" if len(reads) < 3 else "working"
                return True

        with self.fresh():
            self.handed()
            self.cut()
            self.ahead += 2 * MINUTE
            self.f.screen = TurnsBusy()
            self.assertEqual(self.carry(), [])
            ref = self.duty()["observation"]["transfer_ref"]
            self.assertEqual((len(self.duty()["observation"]["transfer_bindings"]),
                              self.f.peer._read_pending(ref)["state"]), (2, "pending"))
            self.ahead += HOUR
            self.assertEqual(self.carry(), [])
            self.assert_back_in_the_panel()
            self.f.screen = {"state": "idle", "empty": True}
            store = obligations.ObligationStore(self.f.root)
            self.assertEqual(store.get("message-" + ref)["state"], "complete")
            row = self.f.peer.reserve_pending_herdr(ref, {"harness": "claude", "session_id": SID},
                                                    receipt="session-shell-inflight")
            self.assertIsNone(row and self.f.peer.begin_pending_write(
                row, recipient={"harness": "claude", "session_id": SID}), "nothing types it any more")

    def test_what_a_hook_gave_is_left_to_the_next_hook_and_comes_back_after_the_hour(self):
        with self.fresh():
            self.handed()
            peer, ref = self.f.peer, self.duty()["observation"]["transfer_ref"]
            peer._save_pending(dict(peer._read_pending(ref), receipt="hook-context-emitted"))
            self.cut()
            self.ahead += 2 * MINUTE
            self.assertEqual(self.carry(), [], "that session's next hook gives it again")
            self.assertEqual(self.states(), {"A": "sent-ambiguous/submitted/open"})
            self.ahead += HOUR
            self.assertEqual(self.carry(), [])
            self.assert_back_in_the_panel()

    def test_later_answers_are_not_held_and_a_missed_bundle_goes_again_whole(self):
        with self.fresh("ABC"):
            self.handed("AB")
            self.cut()
            self.f.screen = {"state": "idle", "empty": True}
            self.answer("C")
            self.ahead += 31
            only = self.carry()
            self.assertEqual(len(only), 1)
            self.assertIn("answer-C", only[0])
            self.assertNotIn("answer-A", only[0])
            self.take(only[0])
            self.assertEqual(self.states()["C"], "acked/applied/answered")
            self.ahead += 2 * MINUTE
            both = self.carry()
            self.assertEqual(len(both), 1)
            self.assertLess(both[0].index("answer-A"), both[0].index("answer-B"))
            self.take(both[0])
            self.assertEqual(set(self.states().values()), {"acked/applied/answered"})

    def runner(self):
        spec = importlib.util.spec_from_file_location("missed_answer_runner", ROOT / "utilities" / "peer-steward.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        return module

    def discover(self, store, *session):
        """The runner's own search for open notices, as every full pass runs it."""
        import dispatch_seat_handover as handover
        graph = handover.lineage_graph()
        graph = dataclasses.replace(graph, ledger_keys={**graph.ledger_keys, session: ("fixture",)})
        with mock.patch.object(handover, "lineage_graph", return_value=graph):
            self.runner()._discover_session_notice_duties(store)

    def test_an_answer_set_aside_in_another_harness_stays_ended(self):
        # Review F1: the search reopened it on every pass, and the pass set it aside again.
        for harness in ("codex", "opencode"):
            with self.fresh(harness=harness):
                sid = SID + "-" + harness
                signal, envelope = self.f.ask(harness, sid, text="Elsewhere?")
                self.f.submit(envelope, "fixture-answer")
                self.assertEqual(len(self.f.courier(signal)[0]), 1)
                self.ahead += 1
                seat = self.f.seat(harness, sid)
                with tidy.seat_lock(seat.key):
                    tidy.bump_prompt_seq(seat, harness, sid, time.time())
                self.ahead += 2 * MINUTE
                with self.assertRaises(StopIteration):   # set aside: its duty ends
                    self.f.courier(signal)
                store = obligations.ObligationStore(self.f.root)
                [ended] = store.list(states={"complete"}, kinds={"run-notice"})
                self.assertEqual(ended["delivery"], "handed-over")
                for _ in range(3):
                    self.discover(store, harness, sid)
                    self.assertEqual(store.get(ended["id"])["revision"], ended["revision"])
                    self.assertEqual(store.list(kinds={"run-notice"}), [])

    def test_an_answer_an_earlier_release_left_unsettled_is_looked_for_too(self):
        for case in ("arrived", "missed"):
            with self.fresh(case=case):
                text = self.handed()
                self.turn(text) if case == "arrived" else self.cut()
                store = obligations.ObligationStore(self.f.root)
                store.update(self.duty()["id"], state="complete", delivery="handed-over", cleanup="complete")
                self.ahead += 25 * HOUR
                self.assertEqual(self.carry(), [])
                self.assertEqual(self.states(), {"A": "sent-ambiguous/submitted/open"})
                self.discover(store, "claude", SID)
                self.assertEqual(self.duty()["state"], "pending")
                self.assertEqual(self.carry(), [])
                if case == "arrived":
                    self.assertEqual(self.states(), {"A": "acked/applied/answered"})
                else:
                    self.assert_back_in_the_panel()
                self.assertEqual(self.duty()["state"], "complete")

    def test_what_is_no_answer_keeps_its_rule(self):
        with self.fresh():
            session_notice.notify("claude", SID, key="work-done:fixture", subject="Work finished", text="fixture work",
                                  required_action="report-to-user")
            store = obligations.ObligationStore(self.f.root)
            [notice] = store.list(kinds={"run-notice"})
            with mock.patch.object(obligations, "settle_handed_answer", side_effect=AssertionError("looked")):
                self.f.record = lambda _signal: pending.read(self.f.root, SID, notice["intent"]["delivery_id"])
                self.assertEqual(len(self.f.courier(self.signals["A"])[0]), 1)
                self.cut()
                self.ahead += 2 * MINUTE
                with self.assertRaises(StopIteration):   # set aside: its duty ends
                    self.f.courier(self.signals["A"])
                self.assertEqual(self.f.bodies, [])
            ended = store.get(notice["id"])
            self.assertEqual((ended["state"], ended["delivery"], ended["observation"]["reason"]),
                             ("complete", "handed-over", "transfer-awaiting-receipt"))
            self.assertEqual(self.f.record(None)["state"], "sent-ambiguous")

    def close(self):
        """`questions close` as the asking session runs it, from a turn of its own (its window works, its
        conversation was just written to): the exit code and what it prints."""
        out, seat = io.StringIO(), self.f.seat("claude", SID)
        self.ahead += 1
        self.prompt_taken()
        self.write("user", "Close it.")
        self.write("assistant", "Closing.")
        with mock.patch.object(questions, "_caller", return_value=("claude", SID, seat)), \
                mock.patch.object(shell, "exact_binding", return_value=({"harness": "claude", "sid": SID}, "")), \
                mock.patch.object(shell, "control", return_value={"ok": True, "state": "working", "empty": False}), \
                contextlib.redirect_stdout(out):
            code = questions.main(["close", self.signals["A"]["id"]])
        return code, out.getvalue()

    def test_the_asking_session_closes_what_arrived_or_never_did(self):
        with self.fresh(case="arrived"):
            self.write("user", self.handed())
            self.assertEqual(self.close(), (1, "questions: %s answered\n" % self.signals["A"]["id"]))
            self.assertEqual(self.states(), {"A": "acked/applied/answered"})
        for told_by in ("the courier's pass", "two later turns"):
            with self.fresh(case="missed", told_by=told_by):
                self.handed()
                self.cut()
                if told_by == "two later turns":
                    self.turn()
                else:
                    self.ahead += 2 * HOUR
                    self.assertEqual(self.carry(), [])
                code, said = self.close()
                self.assertEqual(code, 0, said)
                self.assertEqual(said.splitlines(), [
                    "questions: %s cancelled" % self.signals["A"]["id"],
                    "  The person's answer never reached this session: answer-A"])
                self.assertEqual(self.states(), {"A": "rejected/cancelled/cancelled"})
                self.ahead += 2 * MINUTE
                self.assertEqual(self.carry(), [], "nothing goes to a closed question")
        with self.fresh(case="not told yet"):   # the first turn since: the answer may still come behind it
            self.handed()
            self.cut()
            code, said = self.close()
            self.assertEqual((code, "its answer is on the way" in said), (1, True), said)
            self.assertEqual(self.states(), {"A": "sent-ambiguous/submitted/open"})

    def test_the_asking_session_closes_an_answer_set_aside_while_its_window_was_closed(self):
        # 12-10: the window was closed before the answer went, its duty ended with the answer kept, and the same
        # conversation was opened again. For 23 days the answer was neither sent nor could its question be closed.
        for case in ("set aside", "still to be sent"):
            with self.fresh(case=case):
                self.answer()
                if case == "set aside":
                    obligations.ObligationStore(self.f.root).update(
                        self.duty()["id"], state="complete", delivery="not-required", cleanup="complete",
                        observation={"reason": "recipient-session-ended-answer-preserved", "recipient_sid": SID})
                    self.assertEqual(self.carry(), [])
                self.assertEqual(self.states(), {"A": "pending/submitted/open"})
                code, said = self.close()
                if case == "set aside":
                    self.assertEqual((code, said.splitlines()), (0, [
                        "questions: %s cancelled" % self.signals["A"]["id"],
                        "  The person's answer never reached this session: answer-A"]))
                    self.assertEqual(self.states(), {"A": "rejected/cancelled/cancelled"})
                else:
                    self.assertEqual((code, "its answer is on the way" in said), (1, True), said)
                    self.assertEqual(self.states(), {"A": "pending/submitted/open"})
                    self.assertEqual(len(self.carry()), 1)

    def test_a_secret_answer_that_never_arrived_is_not_shown_at_the_close(self):
        with self.fresh():
            signal, envelope = self.f.ask("claude", SID, text="Secret?", secret=True)
            self.signals = {"A": signal}
            self.f.submit(envelope, "PRIVATE-WORD")
            self.assertEqual(len(self.carry()), 1)
            self.cut()
            self.turn()
            code, said = self.close()
            self.assertEqual(code, 0, said)
            self.assertIn("•••", said)
            self.assertNotIn("PRIVATE-WORD", said)

    def test_no_window_is_asked_once_the_runner_that_looks_has_ended(self):
        with self.fresh():
            self.handed()
            self.cut()
            self.ahead += 2 * MINUTE   # nothing more was written: the window is asked whether it rests
            store = obligations.ObligationStore(self.f.root)
            for ends_after, look in ((0, "waiting"), (1, "waiting"), (2, "again")):
                with self.subTest(ends_after=ends_after), \
                        mock.patch.object(obligations, "_window_rests", return_value=True) as asked:
                    self.assertEqual(obligations.settle_handed_answer(
                        store, self.duty(), self.f.record(self.signals["A"]), SID, holder=("claude", SID),
                        runner_gone=lambda: asked.call_count >= ends_after), look)
                    self.assertEqual(asked.call_count, ends_after)

    def test_the_seat_that_went_on_is_looked_at_before_anything_goes_again(self):
        with self.fresh():
            text = self.handed()
            self.cut()
            self.ahead += 2 * MINUTE
            later = SID + "-later"
            self.transcript.with_name(later + ".jsonl").write_text("".join(json.dumps({
                "type": kind, "sessionId": later, "timestamp": receipts.utc_stamp(time.time()),
                "message": {"id": "m", "content": [{"type": "text", "text": words}]}}) + "\n"
                for kind, words in (("user", text), ("assistant", "Read."))))
            store = obligations.ObligationStore(self.f.root)
            with mock.patch.object(waits, "message_way", return_value=(("claude", SID), ("claude", later))), \
                    mock.patch.object(obligations, "_window_rests", return_value=True):
                look = obligations.settle_handed_answer(store, self.duty(), self.f.record(self.signals["A"]), SID,
                                                        holder=("claude", later))
            self.assertEqual((look, self.states()), ("closed", {"A": "acked/applied/answered"}))


class TranscriptSinceTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="missed-answer-")))
        self.path = self.home / "projects" / "-fixture" / (SID + ".jsonl")
        self.path.parent.mkdir(parents=True)

    def read(self, since):
        return receipts.claude_transcript_evidence(transcript_path=self.path, session_id=SID,
                                                   runtime_home=str(self.home), since=since)

    def test_a_receipt_far_behind_the_tail_is_found_and_an_unread_end_says_nothing(self):
        marker = "HEARTING_RECEIPT_V1 delivery-fixture " + "a" * 64
        at = 1_797_000_000.0
        rows = []
        for index in range(400):   # a turn a minute, 200 turns before the hand-over and 200 after
            stamp = receipts.utc_stamp(at + (index - 200) * 60)
            rows.append({"type": "user", "sessionId": SID, "timestamp": stamp, "message": {"content": "words " * 30}})
            if index == 200:
                rows.append({"type": "attachment", "sessionId": SID, "timestamp": stamp, "attachment": {
                    "type": "hook_additional_context", "hookEvent": "UserPromptSubmit",
                    "content": [receipts._delivery_heads()[0] + "the answer\n" + marker]}})
            rows.append({"type": "assistant", "sessionId": SID, "timestamp": stamp,
                         "message": {"id": "m%d" % index, "content": [{"type": "text", "text": "reply"}]}})
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        found = [("delivery-fixture", "a" * 64)]
        with mock.patch.object(receipts, "MAX_CLAUDE_TRANSCRIPT_BYTES", 8192):
            self.assertEqual(receipts.claude_transcript_evidence(
                transcript_path=self.path, session_id=SID, runtime_home=str(self.home))["bindings"], [])
            self.assertEqual(self.read(at - 30)["bindings"], found)
            after = self.read(at + 30)
            self.assertEqual((after["bindings"], after["unanswered"]), ([], []))
            self.assertGreater(after["passed_at"], receipts.utc_stamp(at + 30))
            # One turn since the hand-over, longer than the reading's bound: not read to its end, so nothing is said.
            long_turn = [rows[0]] + [{"type": "assistant", "sessionId": SID, "timestamp": receipts.utc_stamp(at),
                                     "message": {"id": "n", "content": "x" * 4096}} for _ in range(40)]
            self.path.write_text("".join(json.dumps(row) + "\n" for row in long_turn))
            self.assertIsNone(self.read(at - 30))
        whole = self.read(at - 30)
        self.assertEqual((whole["passed_at"], whole["last_at"]), ("", receipts.utc_stamp(at)))


if __name__ == "__main__":
    unittest.main()
