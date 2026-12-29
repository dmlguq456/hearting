#!/usr/bin/env python3
"""A handoff whose window could not be read once is read again, and ends by itself either way.

12-29: a window handed its seat on while its process could not be read. The card was sealed without that
process, nothing said so, no later look filled it in, and the acceptance stayed pending after a person had
closed the window. Here the real ``handoff``, ``handoff accept``, retire booking and runner pass run over the
fixture's stand-in windows (no Herdr, no model): what each look reads is set by the test.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("identity_recovers_same_seat_fixture",
                                               Path(__file__).with_name("session_handoff_same_seat_1222.test.py"))
same_seat = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = same_seat
_SPEC.loader.exec_module(same_seat)
peer_message = same_seat.peer_message
OLD, NEW = "w1:p1", "w1:p2"
UNREAD = "handoff-original-lifetime-unavailable"
RETRYING = "지금은 인계에 쓰는 창의 프로세스를 확인하지 못했습니다. 저절로 다시 확인하고, 확인된 뒤에 앞 창을 닫습니다."


def started(offset):
    """The start token of a process that began ``offset`` seconds from now."""
    if sys.platform == "darwin":
        return str(int(time.time() + offset))
    return str(int((time.clock_gettime(time.CLOCK_BOOTTIME) + offset) * os.sysconf("SC_CLK_TCK")))


class Unread(same_seat.without_its_tests(same_seat.OwnSeatBase)):
    """One handoff from w1:p1 to w1:p2 whose first window has a process no look can read yet."""

    def setUp(self):
        super().setUp()
        import herdr_observation
        import peer_steward_base
        self.unread, self.listed, self.ended, self.looks = {OLD}, {OLD, NEW}, set(), 0
        self.processes = {11: "101", 22: "202"}  # the kernel's own table: pid -> start

        def census(*, session=None, **_kwargs):
            self.looks += 1
            return None if self.listed is None else herdr_observation.PaneCensus(
                "default", tuple({"pane_id": pane} for pane in sorted(self.listed)), time.monotonic())
        for target, name, value in (
                (peer_steward_base, "_retire_process_record", lambda _pid: None),
                (peer_steward_base, "_proc_start_ticks", self.processes.get),
                (peer_steward_base, "_process_there", self.processes.__contains__),
                (peer_steward_base, "_retire_zombie_matches", lambda *_args: False),
                (herdr_observation, "pane_census", census),
                (self.steward, "_session_ended", lambda _harness, sid: sid in self.ended),
                (self.steward, "_retire_foreground", self.foreground)):
            patch = mock.patch.object(target, name, value)
            patch.start(); self.addCleanup(patch.stop)

    def foreground(self, pane, *_args, **_kwargs):
        return None if pane in self.unread or pane not in self.identities \
            else dict(self.identities[pane]["foreground"])

    def said_later(self):
        """The originals the settled handoff listed for the successor, and that message's text."""
        accepted, folder = self.card()["acceptance"], self.capture()
        manifest = json.loads((folder / f"manifest-{accepted['captured_update']['digest']}.json").read_text())
        return ([Path(item["path"]).read_text() for item in manifest["inputs"]],
                peer_message._read_pending(accepted["captured_update"]["ref"])["text"])

    def capture(self):
        context = self.runner.handoff_as_read(self.card())
        return self.tidy.handoff_capture_path(self.tidy.seat_from_dict(context["source_seat"]), context["capture"])

    def sent_before_captures(self):
        """The card is one the last version sent: its handoff opened no capture."""
        row, folder = self.card(), self.capture()
        self.tidy._stop_handoff_capture(self.tidy.seat_from_dict(row["handoff"]["source_seat"]), folder)
        for key in ("capture", "card_at"):
            row["handoff"].pop(key)
        path = peer_message._transfer_path(row["ref"])
        sealed = json.loads(path.read_text())
        if "handoff" in sealed:
            path.write_text(json.dumps(dict(sealed, handoff=row["handoff"])))
        peer_message._save_pending(row)

    def leaves(self, occupant=None):
        """The old session's process ends; ``occupant`` is then in its window, or the window is closed."""
        del self.processes[11]
        if occupant is None:
            self.listed.discard(OLD)
            del self.identities[OLD]
        else:
            self.identities[OLD] = dict(self.identities[OLD], **occupant)
            self.processes[occupant["foreground"]["pid"]] = occupant["foreground"]["start"]

    def types(self, body):
        """The person says ``body`` in the old window."""
        seat = self.tidy.session_seat(self.tidy._pane_seat_of(OLD), self.old, "predecessor")
        now = self.tidy.now_epoch()
        seq = self.tidy.bump_prompt_seq(seat, self.old, "predecessor", now)
        self.tidy.mark_prompt_source(seat, self.old, "predecessor", seq, "real")
        self.tidy.record_prompt_display(seat, self.old, "predecessor", seq, body, now)

    def runs(self):
        """Two passes of the existing runner over this handoff (the second runs what the first
        booked): the windows it sent an exit to."""
        s, sent = self.steward, []
        with mock.patch.object(s, "_pane_readiness", return_value=SimpleNamespace(state="ready", reason="", blockers=())), \
             mock.patch.object(s, "_retire_seat", return_value=None), \
             mock.patch.object(s, "_read_screen", return_value=["an empty box"]), \
             mock.patch.object(s, "_native_trust_reason", return_value=None), \
             mock.patch.object(s, "_screen_ready", return_value=None), \
             mock.patch.object(s, "_tmux_input_refusal", return_value=None), \
             mock.patch.object(s, "_retire_input_arrived", return_value=""), \
             mock.patch.object(s, "_run_herdr_get", side_effect=self.agent), \
             mock.patch.object(s.subprocess, "run", side_effect=self.command), \
             mock.patch.object(s, "_send_retire_keys",
                               side_effect=lambda *args: (sent.append(args[2]) or (1, "stopped-by-the-test", False))), \
             contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                s._reconcile_obligations(self.store, duties=[
                    duty for duty in self.store.list(states=s.peer_obligations._PENDING_STATES)
                    if duty["intent"]["kind"] == "retire" or duty["intent"].get("handoff_acceptance")])
        return sent

    def agent(self, pane, **_kwargs):
        ident = self.identities.get(pane)
        return {"result": {"agent": {"pane_id": pane, "agent": ident["harness"], "name": ident["name"]}}} if ident else None

    commands = ()

    def command(self, argv, **_kwargs):
        self.commands = (*self.commands, argv[argv.index("herdr") + 1:] if "herdr" in argv else argv)
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    def card(self):
        row, = self._pending_handoffs()
        return row

    def retires(self):
        return self.store.list(states=self.steward.peer_obligations._PENDING_STATES | {"complete", "cancelled"},
                               kinds={"retire"})

    def messages(self, session):
        """What still waits to be put into ``session``'s input (the card itself aside)."""
        return [row for row in peer_message._pending_rows()
                if (row.get("to") or {}).get("session_id") == session and not row.get("handoff")]

    def closes(self, sent):
        """The exit went to the old window alone, on the process read later, and its window closes."""
        row = self.card()
        self.assertEqual(sent, [OLD])
        self.assertIsNone(row["handoff"]["predecessor"]["foreground"])  # the sealed card never changes
        duty = self.store.get(row["acceptance"]["retire_id"])
        self.assertEqual(duty["intent"]["identity"]["foreground"], {"pid": 11, "start": "101"})
        self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
        renamed, _tidied = self.finish(row)
        self.assertEqual(self.store.get(duty["id"])["result"], "normal-exit")
        return renamed

    def settled(self):
        """The handoff is over without a retire of its own, and nothing is left for the old window."""
        accepted = self.card()["acceptance"]
        self.assertEqual((accepted["settled"], accepted.get("retire_result"), accepted.get("retire_reason")),
                         (True, "target-already-gone", None))
        self.assertEqual(self.store.get(f"message-{self.card()['ref']}-accept")["state"], "complete")
        self.assertEqual(self.messages("predecessor"), [])
        return accepted


class SameSeatTest(Unread):
    def test_read_at_the_acceptance_it_closes(self):
        for old, new in (("codex", "claude"), ("claude", "codex"), ("opencode", "opencode")):
            with self.subTest(old=old, new=new):
                self.setUp()
                code, lines, _err = self.hand_off(old, new)
                self.assertEqual(code, 0, lines)
                self.assertIn("old_window=rechecking", lines[-2])
                self.assertTrue(lines[-1].startswith("say=새 세션이 이 자리를 이어받습니다.") and lines[-1].endswith(RETRYING))
                self.unread.clear()
                line, _row = self.accept(new)
                self.assertIn("accepted=true reply=scheduled retire=reserved request_id=", line)
                self.assertEqual(line.splitlines()[-1], "say=이 자리를 이어받았습니다. 앞 창은 곧 저절로 닫힙니다.")
                self.assertEqual([argv[-3:] for argv in self.closes(self.runs())], [["rename", NEW, "backlog"]])
                self.doCleanups()

    def test_read_only_later_the_runner_closes_it(self):
        self.hand_off("codex", "claude")
        line, _row = self.accept()
        self.assertEqual(line.splitlines(), [f"accepted=true reply=scheduled retire=deferred reason={UNREAD}",
                                             "say=이 자리를 이어받았습니다. " + RETRYING])
        self.assertEqual((self.runs(), self.retires()), ([], []))
        self.assertFalse(self.card()["acceptance"]["settled"])
        self.unread.clear()
        self.closes(self.runs())

    def test_closed_by_hand_the_late_words_go_on_first_and_it_ends(self):
        self.hand_off("codex", "claude")
        self.accept()
        self.types("카드 뒤에 한 말\n둘째 줄")
        self.assertEqual(self.runs(), [])
        self.leaves()
        saving, order = peer_message._save_pending, []

        def save(row, **kwargs):
            order.append("words" if row.get("refs", [""])[:1] == ["handoff-context-followup"] else
                         "end" if (row.get("acceptance") or {}).get("settled") else "")
            return saving(row, **kwargs)
        with mock.patch.object(peer_message, "_save_pending", side_effect=save):
            self.assertEqual(self.runs(), [])
        self.assertLess(order.index("words"), order.index("end"))
        accepted = self.settled()
        message, = self.messages("successor")
        self.assertEqual(message["refs"], ["handoff-context-followup", self.card()["ref"]])
        folder = self.capture()
        listed, text = self.said_later()
        self.assertEqual(listed, ["카드 뒤에 한 말\n둘째 줄"])
        self.assertNotIn("남아 있지 않아", text)
        self.assertEqual([argv[-3:] for argv in self.commands], [["rename", NEW, "backlog"]])
        before = (self.card(), self.store.list(), len(self.messages("successor")))
        self.assertEqual(self.runs(), [])
        self.assertEqual((self.card(), self.store.list(), len(self.messages("successor"))), before)
        # The saved words outlive the settlement until they are read, then leave with the card's record.
        future = time.time() + 8 * 86400
        for row in (self.card(), message):
            peer_message.receive_peer_message(row["text"], row["to"])
        self.assertTrue(folder.is_dir())
        self.steward._prune_received_peer_history(now=future)
        self.assertFalse(folder.exists())

    def test_closed_before_the_acceptance_moves_the_work_and_ends(self):
        meta = self._register_job(parent_harness="claude")
        self.hand_off()
        self.leaves()
        with mock.patch.object(self.steward, "_run_herdr_get", side_effect=self.agent), \
             mock.patch.object(self.steward.subprocess, "run", side_effect=self.command):
            line, _row = self.accept()
        self.assertEqual(line.splitlines(), ["accepted=true reply=not-required retire=complete reason=target-already-gone",
                                             "say=이 자리를 이어받았고 앞 창은 닫혔습니다."])
        self.assertEqual(self.holders(meta), ["successor"])
        self.runs()
        self.settled()
        self.assertEqual((self.retires(), self.messages("successor")), ([], []))

    def test_another_session_in_that_window_ends_it_and_is_not_closed(self):
        for occupant in ({"session_id": "somebody-else", "harness": "claude"}, {"session_id": "predecessor"}):
            with self.subTest(occupant=occupant):
                self.setUp()
                self.hand_off("codex", "claude")
                self.accept()
                self.unread.clear()
                self.leaves({**occupant, "foreground": {"pid": 33, "start": started(60)}})
                self.assertEqual((self.runs(), self.retires()), ([], []))
                self.settled()
                self.doCleanups()

    def test_another_conversation_in_the_old_process_waits_until_it_is_back(self):
        self.hand_off("codex", "claude")
        self.accept()
        self.unread.clear()
        self.identities[OLD]["session_id"] = "another-conversation"
        self.assertEqual((self.runs(), self.retires()), ([], []))
        self.assertEqual(self.card()["acceptance"]["retire_reason"], UNREAD)
        self.identities[OLD]["session_id"] = "predecessor"
        self.closes(self.runs())

    def test_a_wait_only_a_person_ends_is_not_followed_by_a_promise(self):
        self.hand_off("codex", "claude")
        with mock.patch.object(self.tidy, "_native_address_status", return_value="conflict"):
            line, _row = self.accept()
        self.assertIn("reason=handoff-context-unreadable", line)
        self.assertTrue(line.endswith("앞 창을 직접 닫으세요."), line)
        self.assertNotIn("저절로", line)

    def test_a_window_list_that_cannot_be_read_ends_nothing(self):
        self.hand_off("codex", "claude")
        self.accept()
        self.leaves()
        listed, self.listed, self.ended = self.listed, None, {"predecessor"}
        before = self.card()
        self.assertEqual((self.runs(), self.retires()), ([], []))
        self.assertEqual(self.card(), before)
        self.assertEqual(len(self.messages("predecessor")), 1)  # its reply is still on its way
        self.listed = listed
        self.runs()
        self.settled()

    def test_only_the_shell_left_ends_it_once_the_session_is_proven_over(self):
        self.hand_off("codex", "claude")
        self.accept()
        self.leaves()
        self.listed.add(OLD)  # the person typed /exit: the window stays, with its shell
        self.runs()
        self.assertFalse(self.card()["acceptance"]["settled"])
        self.ended = {"predecessor"}
        self.runs()
        self.settled()

    def test_a_close_asked_for_meanwhile_is_the_same_one(self):
        """The 12-29 record: accepted, then ``peer-steward retire`` twice, all without the process."""
        for ending in ("read", "closed"):
            with self.subTest(ending=ending):
                self.setUp()
                self.hand_off("codex", "claude")
                self.accept()
                context, _gone = self.card()["handoff"], None
                for _ in range(2):
                    _store, asked = self.steward._retire_request(OLD, context["predecessor"], requester=context["requester"])
                self.assertEqual([duty["id"] for duty in self.retires()], [asked["id"]])
                self.assertEqual(self.runs(), [])
                if ending == "read":
                    self.unread.clear()
                    self.closes(self.runs())
                    self.assertEqual(self.card()["acceptance"]["retire_id"], asked["id"])
                else:
                    self.leaves()
                    self.assertEqual(self.runs(), [])
                    self.settled()
                    self.assertEqual(self.store.get(asked["id"])["result"], "target-closed-unproven")
                self.assertEqual(len(self.retires()), 1)
                self.doCleanups()

    def test_the_successors_unread_process_is_read_again_too(self):
        self.unread = {NEW}
        self.hand_off("codex", "claude")
        line, _row = self.accept()
        self.assertIn(UNREAD, line)
        self.assertEqual(self.runs(), [])
        self.unread.clear()
        self.assertEqual(self.runs(), [OLD])

    def test_the_old_windows_end_settles_it_while_the_successor_stays_unread(self):
        for name, occupant, words in (("closed", None, []), ("closed after late words", None, ["카드 뒤에 한 말"]),
                                      ("taken", {"session_id": "somebody-else",
                                                 "foreground": {"pid": 33, "start": started(60)}}, [])):
            for read_later in (False, True):
                with self.subTest(name, read_later=read_later):
                    self.setUp()
                    self.unread = {NEW}
                    self.hand_off("codex", "claude")
                    self.accept()
                    for body in words:
                        self.types(body)
                    self.assertEqual((self.runs(), self.card()["acceptance"]["settled"]), ([], False))
                    self.leaves(occupant)
                    if read_later:
                        self.unread.clear()
                    self.assertEqual((self.runs(), self.retires()), ([], []))
                    self.settled()
                    self.assertEqual(self.said_later()[0] if words else self.messages("successor"), words)
                    self.doCleanups()

    def test_all_late_words_go_on_and_those_an_earlier_card_did_not_keep_are_said_to_be_missing(self):
        for earlier in (False, True):
            with self.subTest(earlier=earlier):
                self.setUp()
                self.hand_off("codex", "claude")
                if earlier:
                    self.sent_before_captures()
                self.accept()
                for number in range(1, 13):
                    self.types(f"말 {number}")
                self.leaves()
                self.runs()
                self.settled()
                listed, text = self.said_later()
                self.assertEqual(listed, [f"말 {number}" for number in range(5 if earlier else 1, 13)])
                self.assertEqual("입력 1부터 4까지의 원문은 보관 범위를 벗어나 남아 있지 않아 목록에 없습니다." in text, earlier)
                self.doCleanups()

    def test_a_known_window_is_not_looked_at_again(self):
        self.unread.clear()
        _code, lines, _err = self.hand_off("codex", "claude")
        self.assertNotIn("old_window=", lines[-2])
        line, row = self.accept()
        self.assertIn("retire=reserved", line)
        self.assertEqual(set(row["acceptance"]), {"read_and_accepted", "supervision_moved", "reply_ref", "retire_id", "settled"})
        self.assertEqual((self.runs(), self.looks), ([OLD], 0))


class NamedTest(Unread):
    """The same for a card handed to a running session (``handoff <target>``), which keeps a capture."""

    def hand_named(self, pane=OLD):
        self.seat("codex", "claude")
        seat = self.tidy.session_seat(self.tidy._pane_seat_of(OLD), "codex", "predecessor")
        if not pane:
            seat = self.tidy.session_seat(self.tidy.Seat("native", "", harness="codex", sid="predecessor"),
                                          "codex", "predecessor")
        caller = (seat, "codex", "predecessor")
        with mock.patch.object(self.tidy, "resolve_caller", return_value=caller), \
             mock.patch.object(self.tidy, "_hand_caller", return_value=(caller, str(self.tmp_root))):
            code, lines, err = self._run(["handoff", NEW, "--text", "진행 중: 카드"])
        self.assertEqual(code, 0, (lines, err))
        return lines

    def test_read_at_the_acceptance_or_later_it_closes(self):
        for later in (False, True):
            with self.subTest(later=later):
                self.setUp()
                lines = self.hand_named()
                self.assertTrue(lines[-1].startswith("say=카드가 도착해") and lines[-1].endswith(RETRYING), lines)
                if later:
                    line, _row = self.accept()
                    self.assertIn(f"retire=deferred reason={UNREAD}\nsay=이 자리를 이어받았습니다. {RETRYING}", line)
                    self.assertEqual(self.runs(), [])
                    self.unread.clear()
                else:
                    self.unread.clear()
                    self.assertIn("retire=reserved", self.accept()[0])
                self.closes(self.runs())
                self.doCleanups()

    def test_closed_by_hand_the_late_words_go_on_and_no_wait_is_left_to_say(self):
        self.hand_named()
        self.accept()
        self.assertEqual(len(self.messages("successor")), 1)  # that the old window is still being read
        self.types("카드 뒤에 한 말")
        self.leaves()
        self.assertEqual(self.runs(), [])
        accepted = self.settled()
        message, = self.messages("successor")
        self.assertEqual(message["ref"], accepted["captured_update"]["ref"])

    def test_a_session_whose_window_is_not_known_says_that_a_person_closes_it(self):
        lines = self.hand_named(pane=None)
        self.assertIn("old_window=by-hand", lines[-2])
        self.assertIn("저절로 닫히지 않습니다. 수락한 뒤 앞 창을 직접 닫으세요.", lines[-1])
        line, _row = self.accept()
        self.assertIn("retire=deferred reason=handoff-physical-endpoint-unavailable", line)
        self.assertIn("앞 창을 직접 닫으세요", line)
        self.assertNotIn("저절로 닫힙니다", line)
        for session in ("predecessor", "successor"):
            notice, = [row for row in self.messages(session) if row["refs"][0] == "handoff-context-wait"]
            self.assertIn("앞 창을 직접 닫으세요", notice["text"])
            self.assertNotIn("저절로", notice["text"])


if __name__ == "__main__":
    unittest.main()
