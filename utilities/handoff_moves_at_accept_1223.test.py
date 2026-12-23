#!/usr/bin/env python3
"""A handoff hands the old window's running work on when the new window accepts its card, and not before.

12-22, the person: "내가 말하는 인계는 그 자리까지 넘기고 기존것은 닫는거야". A card that was refused, never arrived or
is not accepted yet has handed nothing on: the old window stays as it was, and its work reports to it. Real
``handoff``, ``handoff accept``, ledgers, registry and completion delivery; the windows are the fixture's stand-ins.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
from pathlib import Path
import threading
import time
import unittest
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("at_accept_same_seat_fixture",
                                               Path(__file__).with_name("session_handoff_same_seat_1222.test.py"))
same_seat = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = same_seat
_SPEC.loader.exec_module(same_seat)
peer_message = same_seat.peer_message
import dispatch_pending_delivery as pending  # noqa: E402
import peer_steward_duties as duties  # noqa: E402
OLD, NEW = "predecessor", "successor"


def refused(*_args, **_kwargs):
    print("prompted=false reason=draft target=w1:p2")
    return 5


class MovesAtAccept(same_seat.without_its_tests(same_seat.WatchBase)):
    harness = "claude"

    def setUp(self):
        super().setUp()
        self.seat(self.harness, self.harness)
        self.desk = same_seat.RouteDesk(self)

    def hand(self, text="진행 중: 카드", *how):
        code, lines, _err = self._run(["handoff", *how, "--text", text])
        return code, lines[-1]

    def received(self):
        """Every card sent so far reached its window, which has not accepted it."""
        for row in self._pending_handoffs():
            with peer_message.pending_lock(row["ref"]):
                peer_message._save_pending(dict(peer_message._read_pending(row["ref"]), state="received"))

    def went_to(self):
        """How many windows the handoffs opened, and the window of the newest card."""
        return len(self.start_calls), self.newest()["handoff"]["successor"]["pane"]

    def next_window(self, harness, sid, pane="w1:p3"):
        """The window the next started session gets."""
        self.identities[pane] = dict(self.identities["w1:p2"], harness=harness, session_id=sid, pane=pane,
                                     name=f"{harness}-predeces", foreground={"pid": 33, "start": "303"})
        self.successor_sid, self.successor_pane = sid, pane

    def ends(self, *metas):
        """The jobs end and the runtime publishes their completions."""
        for meta in metas:
            self.desk.finish(meta["attempt_id"])
            self.desk.completion(meta)

    def given(self, sid, *, later=0):
        """One delivery pass of ``sid``'s window: what it is given, and its receipt."""
        found = self.desk.sweep(sid, later=later)
        for attempt in found:
            pending.ack(self.jobs_path.parent, OLD, "delivery-" + attempt, acked_by="fixture")
        return found

    def told(self, *, later=0):
        """The runner's look at both windows' notices, then a delivery pass of the old and one of the new."""
        for sid in (OLD, NEW):
            self.assertIsNotNone(duties._prefill_recipient_inbox(self.jobs_path.parent, self.harness, sid,
                                                                 deadline_ns=time.monotonic_ns() + 10 ** 10))
        return self.given(OLD, later=later), self.given(NEW, later=later)

    def newest(self):
        return max(self._pending_handoffs(), key=lambda row: row["created"])

    def caller(self):
        return self.tidy.session_seat(self.tidy._pane_seat_of("w1:p2"), self.harness, NEW), self.harness, NEW

    def goes_nowhere(self, send):
        mine = self.desk.running("mine", OLD)
        with mock.patch.object(self.steward, "cmd_prompt", side_effect=send):
            _code, said = self.hand()
        self.assertTrue(said.startswith("say=새 세션에 카드를 넘기지 못했습니다. 이 창은 닫히지 않습니다"), said)
        later = self.desk.running("later", OLD)
        self.assertEqual((self.holders(mine, later), self._lineage_rows("w1:p2")), ([OLD] * 2, []))
        self.ends(mine, later)
        self.assertEqual((self.told(), self.told()), ((["att-later", "att-mine"], []), ([], [])))

    def test_a_refused_card_leaves_the_work_and_its_completion_with_the_old_window(self):
        self.goes_nowhere(refused)

    def test_a_send_that_fails_leaves_the_work_and_its_completion_with_the_old_window(self):
        self.goes_nowhere(OSError("the carrier is gone"))

    def test_the_completion_goes_to_whoever_holds_the_seat_when_the_work_ends(self):
        waiting, unread, running = (self.desk.running(name, OLD) for name in ("waiting", "unread", "running"))
        self.assertEqual(self.hand()[0], 0)
        started = self.desk.running("started", OLD)            # while the card waits: this window's own until then
        self.assertEqual(self.holders(waiting, unread, running, started), [OLD] * 4)
        self.ends(waiting)
        self.assertEqual(self.told(), (["att-waiting"], []))
        self.ends(unread)                                      # published, and the old window has not taken it yet
        self.accept(self.harness)
        self.assertEqual(self.holders(running, started), [NEW] * 2)
        self.assertEqual(self.told(), ([], ["att-unread"]))
        after = self.desk.running("after", OLD)                # what the old window starts now is its own
        self.ends(running, started, after)
        self.assertEqual((self.told(), self.told()), ((["att-after"], ["att-running", "att-started"]), ([], [])))
        self.assertFalse(self.handover.lineage_graph().binding_conflicts)

    def test_a_delivery_pass_that_meets_the_acceptance_tells_one_window(self):
        jobs = [self.desk.running(f"job{n}", OLD) for n in range(4)]
        self.assertEqual(self.hand()[0], 0)
        self.ends(*jobs)
        ref, together, failed, given = self.newest()["ref"], threading.Barrier(2), [], []

        def accepts():
            together.wait(10)
            try:
                self.runner.accept_handoff(ref, self.caller(), steward=self.steward)
            except Exception as exc:  # noqa: BLE001 - reported below
                failed.append(exc)
        thread = threading.Thread(target=accepts)
        thread.start()
        together.wait(10)
        given += self.given(OLD)
        thread.join(60)
        self.assertEqual((thread.is_alive(), failed), (False, []))
        self.assertEqual(self.holders(*jobs), [NEW] * 4)
        old, new = self.told(later=600)      # a claim the acceptance overtook has run out by then
        self.assertEqual((old, self.told(later=600)), ([], ([], [])))
        given += new
        self.assertEqual(sorted(given), [f"att-job{n}" for n in range(4)])

    def test_a_replay_for_the_role_moves_no_work_again(self):
        self.assertEqual(self.hand()[0], 0)
        self.accept(self.harness)
        since = self.desk.running("since", OLD)
        self._advance(1, harness=self.harness)
        self.assertEqual(self.hand("진행 중: 다시 넘기는 카드")[0], 0)
        self.assertEqual((len(self.start_calls), self.holders(since)), (1, [OLD]), "sent, not accepted yet")
        ref = self.newest()["ref"]
        with mock.patch.object(self.steward, "hand_over_role", side_effect=OSError("busy")), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.runner.accept_handoff(ref, self.caller(), steward=self.steward)
        after = self.desk.running("after", OLD)
        for _ in range(2):
            self.runner.resume_handoff_acceptance(ref, steward=self.steward)
            self.assertEqual(self.holders(since, after), [NEW, OLD])

    def test_an_acceptance_that_cannot_read_the_registry_moves_the_work_once_it_can(self):
        self.assertEqual(self.hand()[0], 0)
        self.accept(self.harness)
        since = self.desk.running("since", OLD)
        self._advance(1, harness=self.harness)
        self.assertEqual(self.hand("진행 중: 다시 넘기는 카드")[0], 0)
        ref, whole = self.newest()["ref"], self.jobs_path.read_bytes()
        self.jobs_path.write_bytes(whole + b"a torn row")
        with self.assertRaisesRegex(ValueError, "handoff-registry-unreadable"):
            self.runner.accept_handoff(ref, self.caller(), steward=self.steward)
        self.jobs_path.write_bytes(whole)
        self.runner.resume_handoff_acceptance(ref, steward=self.steward)
        self.assertEqual(self.holders(since), [NEW])

    def test_a_second_handoff_before_the_acceptance_goes_to_the_same_window(self):
        for text, sid in (("첫 카드", NEW), ("두 번째 카드", NEW), ("받은 뒤의 카드", NEW), ("/clear 뒤의 카드", "cleared")):
            if sid == "cleared":        # the new window cleared itself: the session that got the cards is over
                self.tidy._append_ledger_entry(self.tidy._pane_seat_of("w1:p2"), {
                    "event": "succession", "source": "tidy-clear", "harness": self.harness, "from": NEW, "sid": sid,
                    "ts": time.time()})
                self.over, self.successor_sid = {NEW}, sid
                self.identities["w1:p2"]["session_id"] = sid
            with self.subTest(text=text):
                self.assertEqual((self.hand(text)[0], self.went_to()), (0, (1, "w1:p2")))
                self.assertEqual((self.newest()["to"]["session_id"], text in self.bodies[-1]), (sid, True))
            self.received()
            self._advance(1, harness=self.harness)

    def test_a_window_that_has_no_session_yet_is_the_same_window_while_its_process_lives(self):
        self.successor_sid = None
        self.hand("첫 카드"), self.hand("두 번째 카드")
        self.assertEqual(self.went_to(), (1, "w1:p2"))
        self.next_window(self.harness, "second")
        with same_seat.base.patch_split(self.steward, "_pid_identity_ok", side_effect=lambda pid, _start: pid != 22):
            self.hand("세 번째 카드")
        self.assertEqual(self.went_to(), (2, "w1:p3"))

    def test_a_waiting_window_that_was_closed_is_not_waited_for(self):
        self.hand()
        self.received()
        self.hand_off_to_a_second()                            # it opens a new one, as after an accepted handoff
        self.assertEqual(self.went_to(), (2, "w1:p3"))

    def two_cards_accepted(self, *, newest_first):
        mine = self.desk.running("mine", OLD)
        self.hand("첫 카드")
        self._advance(1, harness=self.harness)
        self.hand("두 번째 카드")
        self.received()
        first, second = (row["ref"] for row in sorted(self._pending_handoffs(), key=lambda row: row["created"],
                                                      reverse=newest_first))
        self.runner.accept_handoff(first, self.caller(), steward=self.steward)
        after = self.desk.running("after", OLD)                # started once the seat had gone on: the old window's own
        self.runner.accept_handoff(second, self.caller(), steward=self.steward)
        self.assertEqual((self.holders(mine, after), len(self._lineage_rows("w1:p2")),
                          len(self.store.list(kinds={"retire"}))), ([NEW, OLD], 1, 1))
        self.ends(mine, after)
        self.assertEqual((self.told(), self.told()), ((["att-after"], ["att-mine"]), ([], [])))

    def test_two_cards_in_one_window_hand_the_work_on_once(self):
        self.two_cards_accepted(newest_first=False)

    def test_two_cards_in_one_window_hand_the_work_on_once_the_newest_first(self):
        self.two_cards_accepted(newest_first=True)

    def test_a_named_window_or_harness_gets_the_card_while_another_window_waits(self):
        other = {"claude": "codex", "codex": "opencode", "opencode": "claude"}[self.harness]
        self.hand("첫 카드")
        self.received()
        self.next_window(other, "peer", pane="w1:p4")
        for named in (["w1:p4"], ["--from", "w1:p1", "w1:p4"]):
            with self.subTest(named=named):
                self.assertEqual((self._run(["handoff", *named])[0], self.went_to()), (0, (1, "w1:p4")))
        self.next_window(other, "second")
        for how, windows, pane in ((["--kind", other], 2, "w1:p3"), ([], 2, "w1:p3"),   # unnamed: the newest that waits
                                   (["--kind", self.harness], 2, "w1:p2"), (["--kind", other], 2, "w1:p3")):
            with self.subTest(how=how):
                self._advance(1, harness=self.harness)
                self.assertEqual((self.hand(f"카드 {how}", *how)[0], self.went_to()), (0, (windows, pane)))
                self.received()

    def test_what_cannot_be_handed_on_is_refused_before_a_card_is_made_and_writes_nothing(self):
        mine = self.desk.running("mine", OLD)
        ledgers = lambda: {p.name: p.read_bytes() for p in (self.tidy.state_root() / "sessions").glob("*")}  # noqa: E731
        row = {"harness": self.harness, "session_id": NEW, "pane": "w1:p2"}
        self._write_source_card("진행 중: 카드", prompt_seq=0, harness=self.harness)
        seat, _harness, _sid = self.tidy.resolve_caller()

        def send():
            before = ledgers()
            line, code, lineage = self.runner._handoff_send(
                seat, "w1:p2", caller=(seat, self.harness, OLD), steward=self.steward,
                successor_candidate=dict(row, _identity=dict(row, server="default")))
            self.assertEqual((code, lineage, self.bodies, ledgers()), (5, "none", [], before))
            return line
        whole = self.jobs_path.read_bytes()
        self.jobs_path.write_bytes(whole + b"a torn row")
        self.assertEqual(send(), "prompted=unverified reason=handoff-registry-unreadable")
        self.jobs_path.write_bytes(whole)
        self.handover.record_retire_handover(OLD, self.harness, "other", self.harness, jobs=self.jobs_path,
                                             successor_seat=self.tidy._pane_seat_of("w1:p9"))
        self.assertEqual(send(), "prompted=false reason=handoff-source-not-holder")
        self.assertEqual(self.holders(mine), ["other"])


for _harness in ("claude", "codex", "opencode"):
    _name = f"MovesAtAccept{_harness.title()}Test"
    globals()[_name] = type(_name, (MovesAtAccept,), {"harness": _harness})
del MovesAtAccept       # only the per-harness classes run


if __name__ == "__main__":
    unittest.main()
