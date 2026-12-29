#!/usr/bin/env python3
"""A handoff hands the old window's running work on when the new window accepts its card, and not before.

12-22, the person: "내가 말하는 인계는 그 자리까지 넘기고 기존것은 닫는거야". A card that was refused, never arrived or
is not accepted yet has handed nothing on: the old window stays as it was, and its work reports to it. Real
``handoff``, ``handoff accept``, ledgers, registry and completion delivery; the windows are the fixture's stand-ins.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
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


class NamedHandoffTest(same_seat.without_its_tests(same_seat.base.SupervisedHandoffTest)):
    def setUp(self):
        super().setUp()
        import peer_steward_base
        # Drive the retire observer with the fixture's process table, including
        # the distinction between unreadable and gone.
        self.foregrounds = {11: "101", 22: "202"}
        self.processes = set(self.foregrounds)
        for name, effect in (
                ("_retire_process_record", lambda _pid: None),
                ("_proc_start_ticks", self.foregrounds.get),
                ("_process_there", self.processes.__contains__),
                ("_retire_zombie_matches", lambda *_args: False)):
            patch = mock.patch.object(peer_steward_base, name, side_effect=effect)
            patch.start()
            self.addCleanup(patch.stop)

        patch = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
        patch.start()
        self.addCleanup(patch.stop)

    def source(self, sid, successor, *, pane="w1:p1"):
        self.identities[pane]["session_id"] = sid
        self.identities["w1:p2"]["session_id"] = self.successor_sid = successor
        self.p_seat = self.tidy.session_seat(self.tidy._pane_seat_of(pane), "claude", sid)
        self.history = self.tmp_root / f"{sid}.jsonl"
        self.tidy.record_event(self.p_seat, "claude", sid, "start", source="startup",
                               cwd=str(self.tmp_root), transcript=str(self.history))

    def issue(self, args, *, ref=None, stdin="", outcome="true", reason="exact-peer-ref"):
        old = self.identities["w1:p1"]
        caller = (self.p_seat, "claude", old["session_id"])
        prepare = peer_message.prepare_peer_message

        def seal(*args, **kwargs):
            return prepare(*args, **kwargs, transfer_ref=ref)

        def carrier(args, *, sender=None, **kwargs):
            with contextlib.redirect_stdout(io.StringIO()):
                self._fake_prompt(args, sender=sender or old, **kwargs)
            print(f"prompted={outcome} reason={reason}")
            return 0

        with mock.patch.object(sys, "stdin", io.StringIO(stdin) if isinstance(stdin, str) else stdin), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=carrier), \
             mock.patch.object(self.tidy, "resolve_caller", return_value=caller), \
             mock.patch.object(peer_message, "prepare_peer_message", side_effect=seal):
            return self._run(args)

    def frontier(self, seq):
        harness, sid = self.tidy.session_identity(self.p_seat)
        self.tidy.atomic_write_json(self.tidy._prompt_seq_path(self.p_seat), {
            "harness": harness, "sid": sid, "seq": seq, "last_human_seq": seq, "at": self.tidy.now_epoch()})

    def input(self, body, source, *, origin=None, now=None):
        tidy, seat = self.tidy, self.p_seat
        harness, sid = tidy.session_identity(seat)
        now = tidy.now_epoch() if now is None else now
        seq = tidy.bump_prompt_seq(seat, harness, sid, now)
        if origin:
            self.assertTrue(tidy.record_prompt_origin(seat, harness, sid, seq, origin))
        tidy.mark_prompt_source(seat, harness, sid, seq, source)
        tidy.record_prompt_display(seat, harness, sid, seq, body, now)
        with self.history.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "sessionId": sid, "timestamp": tidy.iso_utc(now),
                                     "message": {"role": "user", "content": body}}) + "\n")
        return seq

    def accept_ref(self, ref):
        row = peer_message._read_pending(ref)
        peer_message.receive_peer_message(row["text"], row["to"])
        seat = self.tidy._pane_seat_of("w1:p2")
        with mock.patch.object(self.tidy, "resolve_caller", return_value=(seat, "codex", self.successor_sid)), \
             mock.patch.object(self.steward, "retire_waits_on", return_value=""):
            code, lines, err = self._run(["handoff", "accept", ref])
        self.assertEqual(code, 0, (lines, err))
        return lines, peer_message._read_pending(ref)["acceptance"]

    def test_tidy_clear_off_says_what_happened_to_the_card(self):
        self.source(OLD, NEW)
        with mock.patch.object(self.tidy, "_enqueue_caller", return_value=("enqueue=q clear=off continue=off", None)):
            for address, outcome, reason, words in (
                ("w1:p2", "true", "exact-peer-ref", "카드가 도착해 수락을 기다립니다"),
                ("w1:p2", "queued", "awaiting-native-callback", "카드가 전송을 기다립니다"),
                ("w1:p2", "unverified", "native-send-unknown", "카드가 도착했는지 확인하지 못했습니다"),
                ("w1:p99", "false", "target-not-found", "카드는 보내지 않았습니다"),
            ):
                with self.subTest(outcome=outcome):
                    code, lines, err = self.issue(["tidy", "--no-clear", "--no-continue", "--handoff", address,
                                                   "--text", "card " + outcome], outcome=outcome, reason=reason)
                    self.assertEqual(code, 5 if outcome == "false" else 0, (lines, err))
                    self.assertIn("enqueue=q clear=off continue=off", lines)
                    self.assertEqual(len([line for line in lines if line.startswith("say=")]), 1)
                    self.assertIn(words, lines[-1])
                    self.assertNotIn("/compact", lines[-1])

    def test_native_addresses_use_the_same_window_proof_and_explain_a_previous_holder(self):
        import peer_address
        old_codex = "01a27287-bd19-7b92-967c-4661026823fe"
        current = "33050213-44f3-481b-8550-006e3e9be0a9"
        self.source(current, old_codex)
        self._write_source_card("card", prompt_seq=0, sid=current)
        proof = self.steward._prompt_current_candidate
        census = [{"harness": row["harness"], "sid": row["session_id"], "pid": row["foreground"]["pid"],
                   "binding": {}, "env": {**os.environ, "HERDR_PANE_ID": pane}}
                  for pane, row in self.identities.items()]
        with mock.patch.object(peer_address, "native_sessions", return_value=census):
            by_pane = self.steward._resolve_prompt_address("w1:p2")[0]
            by_sid = self.steward._resolve_prompt_address("codex:" + old_codex)[0]
            self.assertEqual(by_pane, by_sid)
            proof.assert_called_with("w1:p2", expected_harness="codex", expected_sid=old_codex,
                                     require_process_session=True)
            named = dict(self.identities["w1:p2"], names={"claude: focus", "one: two", "new"},
                         _native_session_id=old_codex)
            with mock.patch.object(self.steward, "_prompt_candidate_snapshot", return_value=([named], None, [])):
                for name in named["names"]:
                    self.assertEqual(self.steward._resolve_prompt_address(name)[0], by_pane)
            self._write_source_card("card from Codex", prompt_seq=0, harness="codex", sid=old_codex, pane="w1:p2")
            code, lines, err = self.issue(["handoff", "--from", "codex:" + old_codex, "w1:p1"])
            self.assertEqual(code, 0, (lines, err))
            self.assertIn("source=codex:01a27287", lines[-2])
            code, lines, err = self.issue(["handoff", "--from", "claude:" + current, "codex:" + old_codex])
            self.assertEqual(code, 0, (lines, err))
            sent, = (r for r in self._pending_handoffs() if r["from"]["session_id"] == current)
            self.assertEqual(sent["from"]["session_id"], current)
            self.assertEqual(sent["to"]["session_id"], old_codex)
            self.handover.record_retire_handover(old_codex, "codex", current, "claude", jobs=self.jobs_path,
                                                 successor_seat=self.p_seat)
            code, lines, err = self.issue(["handoff", "codex:" + old_codex])
            self.assertEqual(code, 5, (lines, err))
            self.assertIn("reason=handoff-source-not-holder", lines[-2])
            self.assertIn("대화의 사본을 새 세션 번호로 열어", lines[-1])
            self.assertEqual(len(self._pending_handoffs()), 2)
            self.identities["w1:p2"]["session_id"] = self.successor_sid = "new-session"
            _, reason, _ = self.steward._resolve_prompt_address("codex:" + old_codex)
            self.assertEqual(reason, "target-identity-changed")

    def test_3f238424_and_807593b3_reserve_with_the_observed_notification_order(self):
        self.source("522a8d46-5631-424e-99cd-fa275774b6a6", "01a2ba0d-2a9b-7b61-8d4a-d0d0697fc945")
        self.frontier(1199)
        first, second = "3f238424b364f5de36d1aed921f2e38c", "807593b371db22702247a46cadb5ee45"
        card = self.tmp_root / "card-at-1199.md"
        card.write_text("card")
        self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(card)], ref=first)[0], 0)
        for seq in (1200, 1201):
            body = f"<task-notification><summary>Notice {seq}</summary></task-notification>"
            self.assertEqual(self.input(body, "notification"), seq)
        lines, initial = self.accept_ref(first)
        self.assertIn("retire=reserved", lines[0])
        self.assertEqual(self.issue(["handoff", "w1:p2"], ref=second)[0], 0)
        self.assertEqual(self.input("<task-notification><summary>Notice 1202</summary></task-notification>",
                                    "notification"), 1202)
        lines, later = self.accept_ref(second)
        self.assertIn("retire=reserved", lines[0])
        self.assertEqual(later["retire_id"], initial["retire_id"])
        followups = [r for r in peer_message._pending_rows() if "handoff-context-followup" in r.get("refs", [])]
        self.assertEqual(len(followups), 2)
        for ref, acceptance, through in ((first, initial, 1201), (second, later, 1202)):
            row = peer_message._read_pending(ref)
            update = acceptance["captured_update"]
            directory = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
            manifest = directory / f"manifest-{update['digest']}.json"
            self.assertIn(str(manifest), peer_message._read_pending(update["ref"])["text"])
            items = json.loads(manifest.read_text())["inputs"]
            self.assertEqual([item["sequence"] for item in items], list(range(1200, through + 1)))
        duty = self.store.get(later["retire_id"])
        active = peer_message._read_pending(duty["intent"]["handoff_ref"])
        update = peer_message._read_pending(active["acceptance"]["captured_update"]["ref"])
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
        peer_message.receive_peer_message(update["text"], update["to"])
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
        self.assertEqual(self.history.read_text().count("<task-notification>"), 3)

    def test_5af6ce2c_at_45_and_757f0620_at_62_use_the_new_card_and_ignore_the_old_reply_at_63(self):
        self.source("7ff0d8e2-447a-428d-9af8-92a18d529217", "01a2ba15-ca14-7991-9ae3-4c46f9fdb668")
        old = "5af6ce2c96009abaeaadba1d70a75319"
        new = "757f06209d7d35b07b9ef9f3573eb49c"
        self._write_source_card("old card", prompt_seq=45, sid=self.identities["w1:p1"]["session_id"])
        self.frontier(45)
        for seq in range(46, 63):
            source = "notification" if seq in (54, 56, 62) else "peer" if seq in (50, 52, 53, 55, 57) else "real"
            self.assertEqual(self.input(f"Fixture {source} {seq}", source), seq)
        self.assertEqual(self.issue(["handoff", "w1:p2"], ref=old)[0], 0)
        card = self.tmp_root / "latest-card.md"
        card.write_text("explicit updated card", encoding="utf-8")
        self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(card)], ref=new)[0], 0)
        self.assertEqual(self.bodies, ["old card\n", "explicit updated card\n"])
        self.assertEqual(peer_message._read_pending(new)["handoff"]["prompt_seq"], 62)
        before, first = self.accept_ref(old)
        self.assertIn("retire=deferred", before[0])
        self.assertNotIn("retire_id", first)
        reply = peer_message._read_pending(first["reply_ref"])
        self.assertEqual(reply["ref"], "afcf23325689639a35fa3b5907f8f5ce")
        peer_message.receive_peer_message(reply["text"], reply["to"])
        origin = peer_message.prompt_origin(reply["text"], "claude", reply["to"]["session_id"])
        self.assertEqual(self.input(reply["text"], "peer", origin=origin), 63)
        after, second = self.accept_ref(new)
        self.assertIn("retire=reserved", after[0])
        self.assertEqual(self.store.get(second["retire_id"])["intent"]["handoff_ref"], new)
        self.assertEqual(len(self._lineage_rows("w1:p2")), 1)
        self.assertEqual(self.issue(["handoff", "w1:p2"], stdin="new card on stdin")[0], 0)
        self.assertEqual(self.tidy.read_latest_card(self.p_seat)["body"], "new card on stdin")
        self.assertEqual(self.bodies[-1], "new card on stdin\n")

    def test_handoff_records_inputs_between_the_card_write_and_send(self):
        self.source(OLD, NEW)
        self.frontier(1)
        self.input("already included", "real")
        path = self.tmp_root / "card-body.txt"
        path.write_text("already included")
        save = self.tidy.write_session_card

        def with_input(*args, **kwargs):
            card = save(*args, **kwargs)
            self.assertEqual(card["prompt_seq"], 2)
            self.assertEqual(self.input("arrived before carrier", "real"), 3)
            return card

        ref = "c" * 32
        with mock.patch.object(self.tidy, "write_session_card", side_effect=with_input):
            self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(path)], ref=ref)[0], 0)
        row = peer_message._read_pending(ref)
        folder = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
        self.assertEqual((folder / "3.txt").read_text(), "arrived before carrier")
        self.assertIn("retire=reserved", self.accept_ref(ref)[0][0])

    def test_card_file_read_before_writer_lock_cannot_cover_a_late_input(self):
        self.source(OLD, NEW)
        self.frontier(1)
        body = self.tmp_root / "card-body.txt"
        body.write_text("This card covers the first prompt")
        ref = "b" * 32
        save = self.tidy.write_session_card

        def before_lock(*args, **kwargs):
            self.assertEqual(self.input("AFTER-READ HOLD", "real"), 2)
            return save(*args, **kwargs)

        with mock.patch.object(self.tidy, "write_session_card", side_effect=before_lock):
            self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(body)], ref=ref)[0], 0)
        row = peer_message._read_pending(ref)
        folder = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
        self.assertEqual(row["handoff"]["prompt_seq"], 1)
        self.assertNotIn("AFTER-READ", row["text"])
        _, accepted = self.accept_ref(ref)
        duty = self.store.get(accepted["retire_id"])
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
        update = accepted["captured_update"]
        manifest = json.loads((folder / f"manifest-{update['digest']}.json").read_text())
        only, = manifest["inputs"]
        self.assertEqual(only["sequence"], 2)
        self.assertEqual(Path(only["path"]).read_text(), "AFTER-READ HOLD")
        notice = peer_message._read_pending(update["ref"])
        self.assertEqual(peer_message.receive_peer_message(notice["text"], notice["to"]), 0)
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")

    def test_file_handoff_carries_the_prompt_that_asked_for_it_before_capture_started(self):
        self.source(OLD, NEW)
        self.input("Included in the card", "real")
        body = self.tmp_root / "card-body.txt"
        body.write_text("old snapshot only")
        late = "Run the handoff\nKeep this line verbatim.  "
        self.input(late, "real")
        ref = "b" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(body)], ref=ref)[0], 0)
        row = peer_message._read_pending(ref)
        self.assertEqual(row["handoff"]["prompt_seq"], 1)
        lines, accepted = self.accept_ref(ref)
        self.assertIn("retire=reserved", lines[0])
        duty = self.store.get(accepted["retire_id"])
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
        update = accepted["captured_update"]
        folder = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
        manifest = json.loads((folder / f"manifest-{update['digest']}.json").read_text())
        only, = manifest["inputs"]
        self.assertEqual(only["sequence"], 2)
        self.assertEqual(Path(only["path"]).read_text(), late)
        self.assertEqual(only["sha256"], hashlib.sha256(late.encode()).hexdigest())
        notice = peer_message._read_pending(update["ref"])
        self.assertEqual(peer_message.receive_peer_message(notice["text"], notice["to"]), 0)
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")

    def test_expired_input_tells_both_windows_to_rewrite_and_send_a_fresh_card(self):
        self.source(OLD, NEW)
        self.input("Included in old card", "real")
        body = self.tmp_root / "card-body.txt"
        body.write_text("old card")
        for number in range(self.tidy._RECENT_HANDOFF_INPUTS + 1):
            self.input(f"Later input {number + 1}", "real")
        first, fresh = "a" * 32, "b" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(body)], ref=first)[0], 0)
        lines, accepted = self.accept_ref(first)
        self.assertIn("retire=deferred reason=handoff-context-history-expired", lines[0])
        self.assertNotIn("retire_id", accepted)
        waits = accepted["context_wait"]["handoff-context-history-expired"]
        self.assertEqual(set(waits), {"source", "successor"})
        for ref in waits.values():
            text = peer_message._read_pending(ref)["text"]
            self.assertIn("앞 창에서 지금 내용으로 카드를 다시 쓰고 인계를 한 번 더 실행하세요", text)
            self.assertNotIn("저절로 닫힙니다", text)
        self.assertEqual(self.store.list(kinds={"retire"}), [])

        body.write_text("new card covers all inputs")
        self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(body)], ref=fresh)[0], 0)
        self.assertIn("new card covers all inputs", peer_message._read_pending(fresh)["text"])
        lines, accepted = self.accept_ref(fresh)
        self.assertIn("retire=reserved", lines[0])
        duty = self.store.get(accepted["retire_id"])
        self.assertEqual(duty["intent"]["handoff_ref"], fresh)
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
        same_seat.OwnSeatBase.finish(self, peer_message._read_pending(fresh))
        self.assertEqual(self.store.get(duty["id"])["result"], "normal-exit")

    REDO = "앞 창에서 지금 내용으로 카드를 다시 쓰고 인계를 한 번 더 실행하세요"
    CLOSE = "앞 창을 직접 닫으세요"

    def assert_held(self, lines, accepted, reason, action):
        """No time clears ``reason``: neither window is promised an exit, both are told ``action``."""
        said = "\n".join(lines)
        self.assertIn(action, said)
        self.assertNotIn("저절로", said)
        waits = accepted["context_wait"][reason]
        self.assertEqual(set(waits), {"source", "successor"})
        for ref in waits.values():
            text = peer_message._read_pending(ref)["text"]
            self.assertIn(action, text)
            self.assertNotIn("저절로", text)

    def card_then_handoff(self, ref, body):
        card = self.tmp_root / f"card-{ref[:4]}.txt"
        card.write_text(body)
        code, lines, err = self.issue(["handoff", "w1:p2", "--file", str(card)], ref=ref)
        self.assertEqual(code, 0, (lines, err))

    def rewrite_the_card_and_close(self, fresh):
        self.card_then_handoff(fresh, "new card covers all inputs")
        lines, accepted = self.accept_ref(fresh)
        self.assertIn("retire=reserved", lines[0])
        duty = self.store.get(accepted["retire_id"])
        self.assertEqual(duty["intent"]["handoff_ref"], fresh)
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
        same_seat.OwnSeatBase.finish(self, peer_message._read_pending(fresh))
        self.assertEqual(self.store.get(duty["id"])["result"], "normal-exit")

    def close_the_old_window_by_hand(self, ref):
        self.foregrounds.pop(11)
        self.processes.remove(11)
        closed = self.runner.resume_handoff_acceptance(ref, steward=self.steward)
        self.assertTrue(closed["settled"], closed)
        self.assertEqual(closed["retire_result"], "target-already-gone")
        self.assertNotIn("retire_reason", closed)

    def test_an_input_whose_original_was_never_stored_is_cleared_by_a_fresh_card(self):
        self.source(OLD, NEW)
        self.card_then_handoff("a" * 32, "old card")
        self.frontier(1)  # Counted, but its original was never stored.
        reason = "handoff-context-history-pending"
        lines, accepted = self.accept_ref("a" * 32)
        self.assertIn("retire=deferred reason=" + reason, lines[0])
        self.assert_held(lines, accepted, reason, self.REDO)
        self.input("A later input does not bring the missing original back", "real")
        self.assertEqual(self.runner.resume_handoff_acceptance("a" * 32, steward=self.steward)["retire_reason"],
                         reason)
        self.rewrite_the_card_and_close("b" * 32)

    def test_a_changed_original_takes_back_the_promise_and_is_cleared_by_a_fresh_card(self):
        self.source(OLD, NEW)
        self.card_then_handoff("a" * 32, "old card")
        self.input("An instruction after the card", "real")
        lines, accepted = self.accept_ref("a" * 32)
        self.assertIn("저절로 닫힙니다", "\n".join(lines))  # carrying: still the courier's to finish
        row = peer_message._read_pending("a" * 32)
        capture = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
        (capture / "1.txt").write_text("other content")
        reason = "handoff-context-original-changed"
        lines, accepted = self.accept_ref("a" * 32)  # its retire is already reserved
        self.assertIn("retire=reserved", lines[0])
        self.assert_held(lines, accepted, reason, self.REDO)
        self.rewrite_the_card_and_close("b" * 32)

    def test_an_unrecorded_input_number_outlives_a_fresh_card_so_the_window_is_closed_by_hand(self):
        self.source(OLD, NEW)
        self.card_then_handoff("a" * 32, "old card")
        save = self.tidy.atomic_write_json

        def fail(path, value):
            if value.get("source") == "pending":
                raise OSError("no room for the input number")
            return save(path, value)

        with mock.patch.object(self.tidy, "atomic_write_json", side_effect=fail), self.assertRaises(OSError):
            self.input("This input gets no number", "real")
        reason = "handoff-context-input-unobserved"
        lines, accepted = self.accept_ref("a" * 32)
        self.assert_held(lines, accepted, reason, self.CLOSE)
        # A fresh card goes into the same capture, which still says an input was lost.
        self.card_then_handoff("b" * 32, "new card")
        lines, accepted = self.accept_ref("b" * 32)
        self.assertIn("retire=deferred reason=" + reason, lines[0])
        self.assert_held(lines, accepted, reason, self.CLOSE)
        self.close_the_old_window_by_hand("b" * 32)

    def test_unconfirmed_states_say_to_close_the_old_window_by_hand(self):
        reason = "handoff-context-unreadable"
        self.source("old-" + reason, "next-" + reason)
        self.card_then_handoff("c" * 32, "card")
        with mock.patch.object(self.runner.st, "_native_address_status", return_value="conflict"):
            lines, accepted = self.accept_ref("c" * 32)
        self.assert_held(lines, accepted, reason, self.CLOSE)
        self.close_the_old_window_by_hand("c" * 32)

    def test_only_waits_that_clear_by_themselves_promise_the_exit_in_both_languages(self):
        held = {"handoff-context-history-pending": "redo", "handoff-context-history-expired": "redo",
                "handoff-context-original-changed": "redo", "handoff-context-input-unobserved": "close",
                "handoff-context-unreadable": "close", "handoff-physical-endpoint-unavailable": "close"}
        self.assertEqual(set(held), self.runner._HANDOFF_HELD)
        for language, promise, actions in (
                ("Korean", "저절로", {"redo": self.REDO, "close": self.CLOSE}),
                ("English", "by itself", {
                    "redo": "Write an updated card in the old window and run the handoff again",
                    "close": "Close the old window yourself"})):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                for reason, action in held.items():
                    for state in ("waiting", "kept"):
                        with self.subTest(language=language, reason=reason, state=state):
                            line = self.runner._seat_taken_line(state, reason, self.steward)
                            self.assertIn(actions[action], line)
                            self.assertNotIn(promise, line)
                for reason in ("handoff-context-carrying", "handoff-context-transfer-pending", "draft",
                               "handoff-original-lifetime-unavailable"):  # read again on every later look
                    with self.subTest(language=language, reason=reason):
                        self.assertIn(promise, self.runner._seat_taken_line("waiting", reason, self.steward))

    def test_file_card_carries_every_original_at_the_recent_input_boundary(self):
        limit = self.tidy._RECENT_HANDOFF_INPUTS
        for count in (limit - 1, limit):
            with self.subTest(count=count):
                self.source(f"old-{count}", f"next-{count}")
                now = int(time.time()) - 1
                self.input("Included in the card", "real", now=now + .100)
                body = self.tmp_root / f"card-{count}.txt"
                body.write_text("first input")
                stamp = now * 10**9 + 205000000
                os.utime(body, ns=(stamp, stamp))
                originals = [f"Later input {number}\nExact second line  "
                             for number in range(2, count + 2)]
                for sequence, text in enumerate(originals, start=2):
                    self.input(text, "real", now=now + .210 + sequence / 100)
                ref = f"{count:032x}"
                self.assertEqual(self.issue(["handoff", "w1:p2", "--file", str(body)], ref=ref)[0], 0)
                row = peer_message._read_pending(ref)
                self.assertEqual(row["handoff"]["prompt_seq"], 1)
                _, accepted = self.accept_ref(ref)
                items, message = self._captured_manifest(row, accepted)
                self.assertEqual([item["sequence"] for item in items], list(range(2, count + 2)))
                self.assertEqual([Path(item["path"]).read_text() for item in items], originals)
                duty = self.store.get(accepted["retire_id"])
                self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
                self.assertEqual(peer_message.receive_peer_message(message["text"], message["to"]), 0)
                self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
                same_seat.OwnSeatBase.finish(self, peer_message._read_pending(ref))
                self.assertEqual(self.store.get(duty["id"])["result"], "normal-exit")

    def _captured_manifest(self, card, acceptance):
        update = acceptance["captured_update"]
        folder = self.tidy.handoff_capture_path(self.p_seat, card["handoff"]["capture"])
        manifest = (folder / f"manifest-{update['digest']}.json").read_bytes()
        self.assertEqual(hashlib.sha256(manifest).hexdigest(), update["digest"])
        return json.loads(manifest)["inputs"], peer_message._read_pending(update["ref"])

    def test_gone_or_reused_predecessor_leaves_the_published_list_pending(self):
        for mode in ("gone", "reused"):
            with self.subTest(mode=mode):
                self.foregrounds[11] = "101"
                self.processes.add(11)
                self.source("old-" + mode, "next-" + mode)
                ref = ("2" if mode == "gone" else "3") * 32
                self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "card"], ref=ref)[0], 0)
                self.input("An exact post-card instruction", "real")
                _, accepted = self.accept_ref(ref)
                card = peer_message._read_pending(ref)
                contents, message = self._captured_manifest(card, accepted)
                if mode == "gone":
                    self.foregrounds.pop(11)
                    self.processes.remove(11)
                else:
                    self.foregrounds[11] = "303"
                closed = self.runner.resume_handoff_acceptance(ref, steward=self.steward)
                self.assertTrue(closed["settled"])
                self.assertEqual(closed["retire_result"], "target-already-gone")
                self.assertEqual(closed["captured_update"], accepted["captured_update"])
                self.assertEqual(peer_message.pending_messages(message["to"]), [message])
                self.assertEqual(self.store.get("message-" + message["ref"])["state"], "pending")
                self.steward._prune_received_peer_history(now=time.time() + 8 * 86400)
                self.assertEqual(Path(contents[0]["path"]).read_text(), "An exact post-card instruction")
                self.assertEqual(peer_message.receive_peer_message(message["text"], message["to"]), 0)
                self.assertIsNotNone(peer_message._validated_pending_receiver_proof(
                    peer_message._read_pending(message["ref"])))

    def test_gone_predecessor_publishes_saved_originals_even_if_none_were_listed(self):
        self.source(OLD, NEW)
        ref = "4" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "card"], ref=ref)[0], 0)
        _, accepted = self.accept_ref(ref)
        self.assertNotIn("captured_update", accepted)
        self.input("Saved before external exit\nExact second line  ", "real")
        self.foregrounds.pop(11)
        self.processes.remove(11)
        closed = self.runner.resume_handoff_acceptance(ref, steward=self.steward)
        self.assertTrue(closed["settled"])
        card = peer_message._read_pending(ref)
        self.assertEqual(closed["retire_result"], "target-already-gone")
        items, message = self._captured_manifest(card, closed)
        self.assertEqual([Path(item["path"]).read_text() for item in items],
                         ["Saved before external exit\nExact second line  "])
        self.assertEqual(peer_message.pending_messages(message["to"]), [message])
        self.assertEqual(self.runner.resume_handoff_acceptance(ref, steward=self.steward), closed)

    def test_gone_predecessor_lists_further_originals_without_closing_the_first_list(self):
        self.source(OLD, NEW)
        ref = "5" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "card"], ref=ref)[0], 0)
        self.input("Already listed", "real")
        _, accepted = self.accept_ref(ref)
        card = peer_message._read_pending(ref)
        _, first = self._captured_manifest(card, accepted)
        self.frontier(2)  # Input 2 was counted but its original could not be stored.
        self.input("Still saved without a list", "real")
        self.foregrounds.pop(11)
        self.processes.remove(11)
        closed = self.runner.resume_handoff_acceptance(ref, steward=self.steward)
        self.assertTrue(closed["settled"])
        items, final = self._captured_manifest(card, closed)
        self.assertEqual([item["sequence"] for item in items], [1, 3])
        self.assertEqual([Path(item["path"]).read_text() for item in items],
                         ["Already listed", "Still saved without a list"])
        self.assertEqual({msg["ref"] for msg in peer_message.pending_messages(final["to"])},
                         {first["ref"], final["ref"]})
        self.assertEqual(peer_message.receive_peer_message(final["text"], final["to"]), 0)
        future = time.time() + 8 * 86400
        self.steward._prune_received_peer_history(now=future)
        self.assertTrue(Path(items[0]["path"]).is_file())
        self.assertEqual(peer_message.receive_peer_message(first["text"], first["to"]), 0)
        self.steward._prune_received_peer_history(now=future)
        self.assertFalse(Path(items[0]["path"]).exists())

    def test_two_accepted_cards_share_one_final_list_and_receiver_receipt(self):
        for saved in (False, True):
            with self.subTest(saved=saved):
                # Different fixture sessions and refs keep the two queue passes independent.
                self.source(f"old-{saved}", f"next-{saved}")
                self.foregrounds[11] = "101"
                self.processes.add(11)
                self.input("Included in both cards", "real")
                if saved:
                    self.tidy.write_session_card(self.p_seat, "claude", f"old-{saved}", "Saved card")
                refs = ("b" * 32, "c" * 32) if saved else ("6" * 32, "7" * 32)
                for number, ref in enumerate(refs, start=1):
                    args = [] if saved else ["--text", f"Card {number}"]
                    self.assertEqual(self.issue(["handoff", "w1:p2", *args], ref=ref)[0], 0)
                    _, acceptance = self.accept_ref(ref)
                    self.assertNotIn("captured_update", acceptance)
                self.assertEqual(self.input("Deliver this instruction once", "real"), 2)
                self.foregrounds.pop(11)
                self.processes.remove(11)
                duties = [self.store.get(f"message-{ref}-accept") for ref in refs]
                self.steward._reconcile_obligations(self.store, duties=duties)
                rows = [peer_message._read_pending(ref) for ref in refs]
                one, = peer_message.pending_messages(rows[0]["handoff"]["successor"])
                for row in rows:
                    accepted = row["acceptance"]
                    self.assertTrue(accepted["settled"])
                    self.assertEqual(accepted["retire_result"], "target-already-gone")
                    items, message = self._captured_manifest(row, accepted)
                    self.assertEqual(message["ref"], one["ref"])
                    self.assertEqual([Path(item["path"]).read_text() for item in items],
                                     ["Deliver this instruction once"])
                self.assertEqual(peer_message.receive_peer_message(one["text"], one["to"]), 0)
                receipt = peer_message._validated_pending_receiver_proof(peer_message._read_pending(one["ref"]))
                self.assertIsNotNone(receipt)
                self.assertEqual(peer_message.pending_messages(one["to"]), [])

    def test_distinct_final_lists_still_reach_the_same_successor(self):
        self.source(OLD, NEW)
        first, second = "6" * 32, "7" * 32
        self.input("Included in both cards", "real")
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "First card"], ref=first)[0], 0)
        self.accept_ref(first)
        self.input("First additional instruction", "real")
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "Card covering both inputs"], ref=second)[0], 0)
        self.accept_ref(second)
        self.input("Second additional instruction", "real")
        self.foregrounds.pop(11)
        self.processes.remove(11)
        accepted = [self.runner.resume_handoff_acceptance(ref, steward=self.steward) for ref in (first, second)]
        self.assertTrue(all(outcome["settled"] for outcome in accepted))
        row = peer_message._read_pending(first)
        messages = [message for message in peer_message.pending_messages(row["handoff"]["successor"])
                    if message["refs"][0] == "handoff-context-followup"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(len({message["source_sha256"] for message in messages}), 2)
        for ref, outcome, want in zip((first, second), accepted, ([2, 3], [3])):
            items, message = self._captured_manifest(peer_message._read_pending(ref), outcome)
            self.assertEqual([item["sequence"] for item in items], want)
            self.assertIn(message, messages)
        for message in messages:
            self.assertEqual(peer_message.receive_peer_message(message["text"], message["to"]), 0)
            self.assertIsNotNone(peer_message._validated_pending_receiver_proof(
                peer_message._read_pending(message["ref"])))

    def test_a_later_acceptance_reuses_the_first_manifest_receipt(self):
        self.source(OLD, NEW)
        first, second = "8" * 32, "9" * 32
        for ref in (first, second):
            self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "Original card"], ref=ref)[0], 0)
        self.input("Already delivered exact instruction", "real")
        _, accepted = self.accept_ref(first)
        _, message = self._captured_manifest(peer_message._read_pending(first), accepted)
        self.assertEqual(peer_message.receive_peer_message(message["text"], message["to"]), 0)
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
            _, later = self.accept_ref(second)
        self.assertEqual(later["captured_update"]["ref"], message["ref"])
        row = peer_message._read_pending(second)
        self.assertEqual(self.runner._handoff_context_deferral(row, row["handoff"]), "")
        self.assertFalse(any(item["refs"][0] == "handoff-context-followup"
                             for item in peer_message.pending_messages(message["to"])))

    def _load_legacy_named_handoffs(self, *, waits):
        fixture = Path(__file__).with_name("fixtures") / "named-handoff-gone-1228.json"
        rows = json.loads(fixture.read_text())
        cards, notices = rows[:2], rows[2:]
        for row in (cards + notices if waits else cards):
            ref = row["ref"]
            transfer = {"schema_version": 1, "message_id": ref,
                        **{name: row[name] for name in ("from", "to", "created", "body_sha256")}}
            if context := row.get("handoff"):
                transfer["handoff"] = context
            for path, data in ((peer_message._transfer_path(ref), transfer), (peer_message._pending_path(ref), row)):
                self.assertTrue(path.is_relative_to(self.tmp_root))
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                path.write_text(json.dumps(data), encoding="utf-8")
                path.chmod(0o600)
            self.assertEqual(peer_message._read_pending(ref), row)
            self.assertIsNotNone(self.steward._schedule_message_obligation(
                row, row.get("original_target", ""), handoff_acceptance="handoff" in row))
        predecessor = cards[0]["handoff"]["predecessor"]
        self.tidy.atomic_write_json(self.tidy._prompt_seq_path(self.tidy.seat_from_dict(cards[0]["handoff"]["source_seat"])),
                                    {"seq": 1202, "harness": predecessor["harness"], "sid": predecessor["session_id"]})
        return cards, notices

    def _assert_quiet_reconcile(self):
        pending = peer_message._pending_dir()
        self.assertTrue(pending.is_relative_to(self.tmp_root))
        before = set(pending.glob("*.json"))
        with mock.patch.object(peer_message, "prepare_peer_message") as prepare, \
                mock.patch.object(peer_message, "schedule_acceptance_reply") as reply, \
                mock.patch.object(self.steward, "_retain_retire_result") as notice:
            self.steward._reconcile_obligations(self.store)
        self.assertEqual(set(pending.glob("*.json")), before)
        prepare.assert_not_called()
        reply.assert_not_called()
        notice.assert_not_called()
        self.assertEqual(list(peer_message._pending_rows()), [])

    def test_old_accepted_rows_with_no_capture_or_retire_settle_without_new_messages(self):
        cards, _notices = self._load_legacy_named_handoffs(waits=False)
        self._assert_quiet_reconcile()
        for card in cards:
            accepted = peer_message._read_pending(card["ref"])["acceptance"]
            self.assertTrue(accepted["settled"])
            self.assertEqual(accepted["retire_result"], "target-already-gone")
            self.assertNotIn("retire_id", accepted)
        self.assertEqual(self.store.list(kinds={"retire"}), [])

    def test_pending_waits_from_the_old_rows_disappear_in_one_reconcile(self):
        cards, notices = self._load_legacy_named_handoffs(waits=True)
        source, successor = cards[0]["from"], cards[1]["to"]
        waiting = {row["ref"] for row in notices}
        cancelled = "message-" + notices[1]["ref"]
        self.store.update(cancelled, state="cancelled", delivery="failed", cleanup="complete",
                          observation={"reason": "recipient-session-ended"})
        self.assertEqual({r["ref"] for r in peer_message._pending_rows(sender=successor)}, waiting)
        self.assertEqual({r["ref"] for r in peer_message.pending_messages(source)}, waiting)
        original = notices[0]["ref"]
        _, warning = peer_message.prepare_peer_message(
            "This wait has not been delivered", source, successor,
            refs=["delay-notice:" + original, original], defer=True, receipt="sender-delay-notice")
        self.assertIsNotNone(self.steward._schedule_message_obligation(
            peer_message._read_pending(warning), "legacy-successor", delay_notice_for=original))
        self._assert_quiet_reconcile()
        self.assertEqual(list(peer_message._pending_rows(sender=successor)), [])
        self.assertEqual(peer_message.pending_messages(source), [])
        for ref in waiting:
            self.assertNotIn("exact_receiver_receipt", peer_message._read_pending(ref))
        self.assertEqual(self.store.get(cancelled)["state"], "cancelled")
        self.assertEqual(self.store.get("message-" + original)["delivery"], "not-required")
        self.assertEqual(self.store.get("message-" + warning)["delivery"], "not-required")

    def test_new_named_handoff_settles_after_the_predecessor_closes_by_another_path(self):
        for close in ("manual", "other-requester"):
            with self.subTest(close=close):
                self.foregrounds[11] = "101"
                self.processes.add(11)
                self.source("old-" + close, "next-" + close)
                ref = ("1" if close == "manual" else "2") * 32
                self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "card " + close], ref=ref)[0], 0)
                row = peer_message._read_pending(ref)
                context = row["handoff"]
                folder = self.tidy.handoff_capture_path(self.p_seat, context["capture"])
                if close == "other-requester":
                    # The old card is waiting for an unrecorded input. The other
                    # requester owns its own close, so there is nothing to bind.
                    self.frontier(1)
                _, acceptance = self.accept_ref(ref)
                if close == "other-requester":
                    self.assertNotIn("retire_id", acceptance)
                    requester = dict(context["requester"], session_id="another-requester", pane="w1:p3")
                    _, duty = self.steward._retire_request(context["target"], context["predecessor"], requester=requester)
                    self.store.update(duty["id"], state="complete", result="normal-exit", cleanup="complete")
                else:
                    self.assertIn("retire_id", acceptance)
                self.assertTrue(folder.is_dir())
                self.foregrounds.pop(11)
                self.processes.remove(11)
                self._assert_quiet_reconcile()
                settled = peer_message._read_pending(ref)["acceptance"]
                self.assertTrue(settled["settled"])
                self.assertEqual(settled["retire_result"], "target-already-gone")
                self.assertIsNone(self.tidy._active_handoff_capture(self.p_seat))

    def test_live_or_unreadable_window_keeps_one_wait_per_side_across_two_cards(self):
        self.source(OLD, NEW)
        self.tidy.write_session_card(self.p_seat, "claude", OLD, "card before a missing input")
        self.frontier(1)
        first, second = "d" * 32, "e" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2"], ref=first)[0], 0)
        _, one = self.accept_ref(first)
        self.assertFalse(one["settled"])
        why = "handoff-context-history-pending"
        self.assertEqual(one["retire_reason"], why)
        wait = one["context_wait"][why]
        self.assertEqual(set(wait), {"source", "successor"})
        notice = peer_message._read_pending(wait["successor"])
        self.assertEqual(peer_message.receive_peer_message(notice["text"], notice["to"]), 0)
        self.foregrounds.pop(11)  # The process still exists. Its birth is unreadable.
        self.assertEqual(self.issue(["handoff", "w1:p2"], ref=second)[0], 0)
        _, two = self.accept_ref(second)
        self.assertFalse(two["settled"])
        self.assertEqual(two["context_wait"][why], wait)
        self.assertEqual(len([path for path in peer_message._pending_dir().glob("*.json")
                              if "handoff-context-wait" in peer_message._read_pending(path.stem)["refs"]]), 2)

    def test_settling_a_gone_window_keeps_the_capture_for_a_reopened_source(self):
        self.source(OLD, NEW)
        first, fresh = "d" * 32, "e" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "old card"], ref=first)[0], 0)
        self.frontier(1)
        self.assertNotIn("retire_id", self.accept_ref(first)[1])
        self.foregrounds.pop(11)
        self.processes.remove(11)
        self.foregrounds[33] = "303"
        self.processes.add(33)
        self.identities["w1:p1"]["foreground"] = {"pid": 33, "start": "303"}
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "fresh card"], ref=fresh)[0], 0)
        new_duty = self.store.get(self.accept_ref(fresh)[1]["retire_id"])
        old_settlement = self.runner.resume_handoff_acceptance(first, steward=self.steward)
        self.assertEqual(old_settlement["retire_result"], "target-already-gone")
        context = peer_message._read_pending(fresh)["handoff"]
        self.assertEqual(self.tidy._active_handoff_capture(self.p_seat).name, context["capture"])
        self.assertEqual(self.steward._handoff_retire_deferral(new_duty), "")

    def handoff_card_form(self, form, *, late):
        self.source("source-" + form, "next-" + form)
        body = "This is the only input, already in the card."
        later = "Input after the handoff started"
        self.assertEqual(self.input(body, "real"), 1)
        ref = {"text": "a", "pipe": "b", "saved": "c"}[form] * 32
        args, stdin = ["handoff", "w1:p2"], io.StringIO(body if form == "pipe" else "")
        with contextlib.ExitStack() as stack:
            if form == "text":
                args += ["--text", body]
                if late:
                    save = self.tidy.write_session_card

                    def before_write(*args, **kwargs):
                        self.assertEqual(self.input(later, "real"), 2)
                        return save(*args, **kwargs)

                    stack.enter_context(mock.patch.object(self.tidy, "write_session_card", side_effect=before_write))
            elif form == "pipe" and late:
                read = stdin.read

                def after_read():
                    text = read()
                    self.assertEqual(self.input(later, "real"), 2)
                    return text

                stack.enter_context(mock.patch.object(stdin, "read", side_effect=after_read))
            elif form == "saved":
                card = self.tidy.write_session_card(self.p_seat, "claude", "source-saved", body)
                self.assertNotIn("handoff_prompt_seq", card)
                if late:
                    read = self.tidy.read_latest_card

                    def after_lookup(seat):
                        card = read(seat)
                        if self.tidy.read_prompt_seq(self.p_seat) == 1:
                            self.assertEqual(self.input(later, "real"), 2)
                        return card

                    stack.enter_context(mock.patch.object(self.tidy, "read_latest_card", side_effect=after_lookup))
            code, lines, err = self.issue(args, ref=ref, stdin=stdin)
        self.assertEqual(code, 0, (lines, err))
        row = peer_message._read_pending(ref)
        self.assertIn(body, row["text"])
        self.assertNotIn(later, row["text"])
        self.assertEqual(row["handoff"]["prompt_seq"], 1)
        self.assertEqual(self.tidy.read_prompt_seq(self.p_seat), 2 if late else 1)
        lines, accepted = self.accept_ref(ref)
        self.assertIn("retire=reserved", lines[0])
        duty = self.store.get(accepted["retire_id"])
        if not late:
            self.assertNotIn("captured_update", accepted)
            self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
            return
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
        update = accepted["captured_update"]
        directory = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
        manifest = json.loads((directory / f"manifest-{update['digest']}.json").read_text())
        item, = manifest["inputs"]
        self.assertEqual(item["sequence"], 2)
        self.assertEqual(Path(item["path"]).read_text(), later)
        notice = peer_message._read_pending(update["ref"])
        self.assertEqual(peer_message.receive_peer_message(notice["text"], notice["to"]), 0)
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
        same_seat.OwnSeatBase.finish(self, peer_message._read_pending(ref))
        self.assertEqual(self.store.get(duty["id"])["result"], "normal-exit")

    def test_named_text_pipe_and_legacy_saved_cards_reserve_exit_with_no_new_input(self):
        for form in ("text", "pipe", "saved"):
            with self.subTest(form=form):
                self.handoff_card_form(form, late=False)

    def test_named_text_pipe_and_saved_cards_carry_input_after_command_start_before_exit(self):
        for form in ("text", "pipe", "saved"):
            with self.subTest(form=form):
                self.handoff_card_form(form, late=True)

    def test_a_message_read_between_two_tools_is_told_from_the_card_by_when_its_words_were_written(self):
        # ``--file`` counts from when the file was written, ``--edit`` from the edit, a reused card from its writing.
        for form, listed in (("file", ["before the command"]), ("edit", []), ("saved", ["before the command"])):
            with self.subTest(form=form):
                self.source("old-" + form, "next-" + form)
                old = {"harness": "claude", "session_id": "old-" + form}

                def arrives(body):
                    text, _ = peer_message.prepare_peer_message(
                        body, {"harness": "codex", "session_id": "other"}, old, defer=True)
                    self.assertEqual(peer_message.receive_peer_message(text, old), 0)
                    return text
                arrives("before the card")
                if form != "file":
                    self.tidy.write_session_card(self.p_seat, "claude", "old-" + form, "원래 목표: 하나\n진행 중: 둘")
                body = self.tmp_root / f"card-{form}.txt"
                body.write_text("진행 중: 셋")
                texts = [arrives("before the command")] if listed else []
                if not listed:
                    arrives("before the edit")
                ref = {"file": "a", "edit": "b", "saved": "c"}[form] * 32
                args = {"file": ["--file", str(body)], "saved": []}.get(form)
                if form == "edit":
                    caller = (self.p_seat, "claude", "old-edit")
                    with mock.patch.object(self.tidy, "resolve_caller", return_value=caller), \
                         mock.patch.object(sys, "stdin", io.StringIO("진행 중: 셋")), contextlib.redirect_stdout(io.StringIO()):
                        self.tidy._write_caller_card(argparse.Namespace(
                            text="진행 중: 셋", file=None, edit=True, cwd=str(self.tmp_root), harness=None, session_id=None))
                    args = []
                self.assertEqual(self.issue(["handoff", "w1:p2", *args], ref=ref)[0], 0)
                self.assertEqual(self.tidy.read_prompt_seq(self.p_seat), 0)
                texts.append(arrives("after the command"))
                _, accepted = self.accept_ref(ref)
                items, _message = self._captured_manifest(peer_message._read_pending(ref), accepted)
                self.assertEqual([Path(item["path"]).read_text() for item in items], texts)
                self.assertFalse(any("sequence" in item for item in items))

    def test_saved_card_carries_new_input_before_the_handoff_command(self):
        self.source(OLD, NEW)
        self.input("Already in the saved card", "real")
        self.tidy.write_session_card(self.p_seat, "claude", OLD, "Already in the saved card")
        self.input("Arrived after the card was saved", "real")
        ref = "d" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2"], ref=ref)[0], 0)
        self.assertEqual(peer_message._read_pending(ref)["handoff"]["prompt_seq"], 1)
        _, accepted = self.accept_ref(ref)
        self.assertEqual(accepted["retire_reason"], "handoff-context-carrying")
        deposit = accepted["captured_update"]
        row = peer_message._read_pending(ref)
        folder = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
        only, = json.loads((folder / f"manifest-{deposit['digest']}.json").read_text())["inputs"]
        self.assertEqual(Path(only["path"]).read_text(), "Arrived after the card was saved")

    def test_handoff_keeps_the_request_payload_from_the_input_before_its_owner_changes(self):
        import peer_request as requests
        self.source("old-main", "new-main")
        ref = "8" * 32
        self.assertEqual(self.issue(["handoff", "w1:p2", "--text", "the card"], ref=ref)[0], 0)
        sender = {"harness": "codex", "session_id": "third-party", "name": "other"}
        source = {"harness": "claude", "session_id": "old-main", "name": "prior"}
        record, claim = requests.open_request(sender, source, title="fixture: work after card")
        rid = record["id"]
        message, msgref = peer_message.prepare_peer_message("New work after card", sender, source,
            refs=[requests.ref_for(rid, 1, "request")], defer=True, transfer_ref=claim["ref"],
            request={"seal": requests.request_seal(rid, 1, "request"), "line": "fixture request", "retry": None})
        requests.confirm(rid, claim["ref"], msgref)
        self.assertEqual(peer_message.receive_peer_message(message, source), 0)
        origin = peer_message.prompt_origin(message, "claude", "old-main")
        self.input(message, "peer", origin=origin)
        self.history.unlink()  # The request's own ledger must suffice.
        lines, acceptance = self.accept_ref(ref)
        self.assertIn("retire=reserved", lines[0])
        self.assertEqual(requests.current_recipient(requests.load(rid))["session_id"], "new-main")
        duty = self.store.get(acceptance["retire_id"])
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
        saved = acceptance["captured_update"]
        update = peer_message._read_pending(saved["ref"])
        directory = self.tidy.handoff_capture_path(self.p_seat, peer_message._read_pending(ref)["handoff"]["capture"])
        manifest = directory / f"manifest-{saved['digest']}.json"
        retained = json.loads(manifest.read_text())["inputs"][0]
        self.assertIn(str(manifest), update["text"])
        self.assertEqual(Path(retained["path"]).read_text(), message)
        self.assertEqual(Path(retained["payload"]["path"]).read_text(), "New work after card")
        peer_message.receive_peer_message(update["text"], update["to"])
        self.runner.resume_handoff_acceptance(ref, steward=self.steward)
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")


if __name__ == "__main__":
    unittest.main()
