#!/usr/bin/env python3
"""The common wrapped foreground follows native lifetime through existing controllers."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import pane_ownership as po
import peer_steward_base as base
import session_shell
import session_tidy as tidy
import session_tidy_runner as tidy_runner

spec = importlib.util.spec_from_file_location("foreground_fixture",
    ROOT / "utilities/pane_ownership_wrapped_claude.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
peer = fixture.fixture.f.peer
REAL_LISTDIR = os.listdir
REAL_CONTROL = session_shell.control
REAL_SCHEDULE_MESSAGE = peer._schedule_message_obligation


class WrappedForegroundTest(unittest.TestCase):
    publish = fixture.WrappedClaudeSeatTest.publish
    close_children = fixture.WrappedClaudeSeatTest.close_children

    def setUp(self):
        fixture.WrappedClaudeSeatTest.setUp(self)
        # The native census is synthetic; the lineage reader must still see
        # the private ledger written by the first acceptance.
        mock.patch.object(os, "listdir", side_effect=lambda path=".":
                          [str(self.native["pid"])] if path == "/proc" else REAL_LISTDIR(path)).start()
        self.harness, self.gone, self.actions = "claude", False, []
        self.current_sid, self.screen_reason = self.sid, None
        self.before_ready = lambda: None
        self.after_text = lambda: None
        self.info["shell_pid"] = self.host["pid"]
        self.ident = {"pane": self.pane, "harness": self.harness,
                      "session_id": self.sid, "name": "private-target"}
        self.store = peer.peer_obligations.ObligationStore(Path(self.home.name) / "duties")
        self.store.ensure_directory()
        mock.patch.object(peer.peer_obligations, "ObligationStore", return_value=self.store).start()
        mock.patch.object(peer.peer_obligations, "ensure_normal_runner", return_value=False).start()
        mock.patch.object(peer, "_herdr_missing", return_value=False).start()
        mock.patch.object(peer, "_caller_pane", return_value="private:sender").start()
        mock.patch.object(peer, "_retire_target", side_effect=lambda *a, **k:
                          ("idle", self.ident, 0, None)).start()
        mock.patch.object(peer, "_retire_pane_info", side_effect=self.process_info).start()
        mock.patch.object(po, "_pane_process_info", side_effect=self.process_info).start()
        mock.patch.object(po, "_runtime", side_effect=lambda pid:
                          (self.harness, False) if pid == self.native["pid"] else ("", False)).start()
        mock.patch("fleet.collectors.codex.session_id_of_process",
                   side_effect=lambda *a, **k: self.current_sid).start()
        self.registry.side_effect = lambda *a, **k: {**self.native_row, "sessionId": self.current_sid}
        actual_start = base._proc_start_ticks
        for module in (peer, base):
            mock.patch.object(module, "_proc_start_ticks", side_effect=lambda pid:
                None if self.gone and pid == self.native["pid"] else actual_start(pid)).start()
            mock.patch.object(module, "_retire_process_record", side_effect=lambda pid:
                {"start": self.native["start"], "group": self.native["pid"], "argv": [self.harness]}
                if not self.gone and pid == self.native["pid"] else None).start()
        original_stat = os.stat
        def stat(path, *args, **kwargs):
            if self.gone and str(path) == f"/proc/{self.native['pid']}":
                raise FileNotFoundError(path)
            return original_stat(path, *args, **kwargs)
        mock.patch.object(os, "stat", side_effect=stat).start()
        mock.patch.object(peer, "_pane_readiness", side_effect=self.ready).start()
        # The seat's screen as its host sends it, with that screen's input count (`epoch`).
        self.screen, self.host_epoch = ["synthetic composer"], 7

        def read_screen(*_args, seen=None, **_kwargs):
            if seen is not None:
                seen["epoch"] = self.host_epoch
            return self.screen
        mock.patch.object(peer, "_read_screen", side_effect=read_screen).start()
        mock.patch.object(peer, "_screen_ready", side_effect=lambda *a, **k: self.screen_reason).start()
        mock.patch.object(peer, "_native_trust_reason", return_value=None).start()
        mock.patch.object(peer, "_tmux_input_refusal", return_value=None).start()
        mock.patch.object(peer, "_pane_send", side_effect=self.send).start()
        mock.patch.object(peer, "_close_pane", side_effect=lambda pane:
                          self.actions.append(("close", pane)) or True).start()
        mock.patch.object(peer, "_retire_handover", return_value=None).start()
        mock.patch.object(peer, "_mark_completed_retire_followup").start()
        mock.patch.object(peer, "_run_herdr_wait", return_value=None).start()
        mock.patch.object(peer.herdr_observation, "socket_path_for_endpoint", return_value=None).start()
        # The seat's shell host answers `status` (and `screen`, when a test gives one) only
        # for the attachment it holds now (host.cjs `exact`). A selection it took but has
        # not recorded yet is `host_sid`. Its `status` carries the input count (`epoch`), an
        # open shell editor (`focused`) and its own reading of the box (`empty`), which it
        # takes only for a selected seat (host.cjs `refreshReadiness`: no SID, `empty=false`).
        self.host_sid, self.host_state, self.host_screen = None, "idle", None
        self.host_empty, self.host_focused = True, False
        real_control = session_shell.control

        def host_control(binding, operation, **fields):
            if operation != "status" and not (operation == "screen" and self.host_screen is not None):
                return real_control(binding, operation, **fields)
            keys = ("harness", "sid", "incarnation", "host_pid", "host_start", "native_pid", "native_start")
            record = session_shell.read_binding(
                session_shell.binding_path(binding["harness"], binding["host_pid"])) or {}
            held = {**record, **({"sid": self.host_sid} if self.host_sid else {})}
            if not record or any(binding.get(key) != held.get(key) for key in keys):
                return {"ok": False, "reason": "attachment-changed", "not_started": True}
            if operation == "screen":
                return {**self.host_screen, **{key: held[key] for key in keys}}
            return {"ok": True, "state": self.host_state, "epoch": self.host_epoch, "retire_deadline": True,
                    "empty": self.host_empty and held["sid"] != "-", "focused": self.host_focused,
                    **{key: held[key] for key in keys}}
        mock.patch.object(session_shell, "control", side_effect=host_control).start()

    def select(self, harness):
        self.harness = harness
        self.ident["harness"] = harness
        self.publish(harness)
        self.actions, self.gone = [], False
        for path in self.store.root.glob("retire-*.json"):
            path.unlink()  # This fixture's private store only.

    def process_info(self, *args, **kwargs):
        return {**self.info, "foreground_process_group_id": self.host["pid"],
                "foreground_processes": [{"pid": self.host["pid"], "argv": ["zsh"]}]} if self.gone else self.info

    def ready(self, *args, **kwargs):
        self.before_ready()
        return SimpleNamespace(state="ready", reason="")

    def send(self, pane, operation, value):
        self.actions.append((operation, value))
        if operation == "send-text":
            self.after_text()
        else:
            self.gone = True
        return True

    def install_an_update(self):
        """A release was installed: another host draws the window, around the same agent, shell and session."""
        child = subprocess.Popen([sys.executable, "-c", "import sys;sys.stdin.buffer.read()"], stdin=subprocess.PIPE)
        self.children.append(child)
        host = session_shell.process(child.pid)
        session_shell.binding_path(self.harness, self.host["pid"]).unlink()
        self.publish(self.harness, incarnation="b" * 32, host_pid=host["pid"], host_start=host["start"])

    def retire(self, request=None, *, target=None):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            rc = peer.cmd_retire(SimpleNamespace(target=target or self.pane, _resume_request_id=request))
        return rc, output.getvalue()

    def test_public_retire_exits_the_native_and_closes_only_its_returned_shell(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.select(harness)
                rc, output = self.retire()
                self.assertEqual(rc, 0)
                self.assertIn("retired=true reason=normal-exit", output)
                expected = ([("send-text", "/exit"), ("send-keys", "enter")] if harness == "claude"
                            else [("send-keys", "ctrl+d")])
                self.assertEqual(self.actions, expected + [("close", self.pane)])
                duty = self.store.list()[0]
                self.assertEqual(duty["intent"]["identity"]["foreground"]["pid"], self.native["pid"])
                prior = list(self.actions)
                self.retire(duty["id"])
                self.assertEqual(self.actions, prior)

    def test_public_retire_refuses_a_service_worker_or_other_harness_behind_the_seat(self):
        # The seat join proves birth and foreground, not the native's role: a service,
        # a registered worker, or another harness's TUI is no requested user seat.
        native = self.native["pid"]
        cases = {
            "service": (lambda pid: (self.harness, pid == native), lambda pid: False),
            "registered-worker": (lambda pid: (self.harness, False) if pid == native
                                  else ("", False), lambda pid: pid == native),
            "other-harness": (lambda pid: ("opencode", False) if pid == native
                              else ("", False), lambda pid: False),
        }
        for harness in ("claude", "codex"):
            for name, (runtime, worker) in cases.items():
                with self.subTest(harness=harness, case=name), \
                     mock.patch.object(po, "_runtime", side_effect=runtime), \
                     mock.patch.object(po, "_registered_worker", side_effect=worker):
                    self.select(harness)
                    _rc, output = self.retire()
                    self.assertEqual(self.actions, [])
                    self.assertNotIn("retired=true", output)
                    self.assertIsNone(peer._prompt_foreground_proof(self.pane, harness, self.sid))

    def test_prompt_and_handoff_share_the_inner_native_lifetime(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.select(harness)
                proof = peer._prompt_foreground_proof(self.pane, harness, self.sid)
                self.assertIsNotNone(proof)
                self.assertEqual(proof["pid"], self.native["pid"])
                foreground = peer._retire_foreground(self.pane, harness, strict=False)
                successor = peer._retire_request_identity(self.ident, foreground)
                row = {"to": {"harness": harness, "session_id": self.sid}}
                seat = tidy.Seat("pane", "fixture-seat", self.pane, harness, "")
                with mock.patch.object(tidy_runner, "_handoff_context",
                        return_value=({}, {}, successor, {}, {})):
                    _context, found = tidy_runner.validate_handoff_receiver(
                        row, (seat, harness, self.sid), steward=peer)
                self.assertEqual(found, successor)
                self.assertEqual(self.actions, [])

    def test_a_window_waiting_to_close_still_closes_after_an_update(self):
        # 12-29: a release was installed while an old window waited to close; its new host read as another window for good.
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.select(harness)
                self.screen_reason = "draft"
                _rc, output = self.retire()
                self.assertIn("reason=draft", output)
                self.install_an_update()
                self.screen_reason = None
                duty, = self.store.list()
                _rc, output = self.retire(duty["id"])
                self.assertIn("retired=true reason=normal-exit", output)
                self.assertEqual(self.actions[-1], ("close", self.pane))

    def test_another_session_in_the_window_after_an_update_is_not_closed(self):
        self.select("claude")
        self.screen_reason = "draft"
        self.retire()
        self.install_an_update()
        self.screen_reason = None
        duty, = self.store.list()
        booked = duty["intent"]["identity"]["foreground"]
        moved = {**booked, "attachment": {**booked["attachment"], "sid": "another-session"}}
        with mock.patch.object(peer, "_retire_foreground", return_value=moved):
            _rc, output = self.retire(duty["id"])
        self.assertIn("reason=foreground-changed", output)
        self.assertEqual(self.actions, [])

    def test_a_receiver_accepts_after_an_update(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.select(harness)
                foreground = peer._retire_foreground(self.pane, harness, strict=False)
                successor = peer._retire_request_identity(self.ident, foreground)
                self.install_an_update()
                row = {"to": {"harness": harness, "session_id": self.sid}}
                seat = tidy.Seat("pane", "fixture-seat", self.pane, harness, "")
                with mock.patch.object(tidy_runner, "_handoff_context",
                        return_value=({}, {}, successor, {}, {})):
                    _context, found = tidy_runner.validate_handoff_receiver(
                        row, (seat, harness, self.sid), steward=peer)
                self.assertEqual(found, successor)

    def test_current_sid_change_after_booking_prevents_exit(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.select(harness)
                self.current_sid = self.sid
                self.before_ready = lambda: setattr(self, "current_sid", "different-native-session")
                _rc, output = self.retire()
                self.assertEqual(self.current_sid, "different-native-session")
                self.assertEqual(self.actions, [])
                self.assertIn("foreground-unverified", output)

    def test_prompt_effect_keeps_the_same_attachment_when_native_pid_and_sid_stay_equal(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.select(harness)
                proof = peer._prompt_foreground_proof(self.pane, harness, self.sid)
                self.assertIsNotNone(proof)
                self.publish(harness, incarnation="b" * 32)
                with mock.patch.object(peer, "_agent_state", return_value=("idle", self.pane)):
                    reason, _proof = peer._native_idle_prompt_guard(
                        self.pane, harness, self.sid, self.pane, expected_foreground=proof)
                self.assertEqual(reason, "target-process-changed")
                self.assertEqual(self.actions, [])

    def test_known_metadata_conflict_is_not_booked_as_the_current_native(self):
        self.select("claude")
        self.ident["session_id"] = "another-native-session"
        _rc, output = self.retire()
        self.assertEqual(self.actions, [])
        self.assertIn("foreground-unverified", output)
        self.assertIsNone(self.store.list()[0]["intent"]["identity"]["foreground"])

    def test_attachment_replacement_between_exit_text_and_enter_is_not_followed(self):
        self.select("claude")
        self.after_text = lambda: self.publish("claude", incarnation="b" * 32)
        _rc, output = self.retire()
        self.assertEqual(self.actions, [("send-text", "/exit")])
        self.assertIn("foreground-changed", output)

    def test_a_draft_still_withholds_every_exit_action(self):
        self.select("claude")
        self.screen_reason = "draft"
        _rc, output = self.retire()
        self.assertEqual(self.actions, [])
        self.assertIn("reason=draft", output)

    def accept_card(self, body, *, named=False):
        messages = peer.peer_message
        source = tidy.session_seat(tidy._pane_seat_of(self.pane), "claude", self.sid)
        with contextlib.ExitStack() as scope:
            card = tidy.write_session_card(source, "claude", self.sid, body, capture=scope)
            foreground = peer._retire_foreground(self.pane, "claude", strict=False)
            predecessor = peer._retire_request_identity(self.ident, foreground)
            successor = {"harness": "codex", "session_id": "next-session", "pane": "w2:pNext",
                         "server": predecessor["server"], "name": "next"}
            next_foreground = {"pid": self.host["pid"], "start": self.host["start"]}
            next_seat = tidy._pane_seat_of(successor["pane"])
            text, ref = messages.prepare_peer_message(card["body"], predecessor, successor, defer=True,
                handoff={"target": self.pane, "predecessor": predecessor,
                         "successor": dict(successor, foreground=next_foreground),
                         "same_seat": not named, "capture": card["_handoff_capture"],
                         "card_at": tidy.card_covers_until(card),
                         "requester": {key: successor[key] for key in ("harness", "session_id", "pane", "server")},
                         "source_seat": dict(source.as_dict(), session={"harness": "claude", "sid": self.sid}),
                         "prompt_seq": card["prompt_seq"]})
            tidy.retain_handoff_capture(source, card["_handoff_capture"], ref)
        messages.receive_peer_message(text, successor)
        with mock.patch.object(peer, "_prompt_current_candidate", return_value=(
                 {"_pane_info": {}, "_identity": successor, "session_id": "next-session"}, None)), \
             mock.patch.object(peer, "_retire_foreground", return_value=next_foreground):
            line, rc = tidy_runner.accept_handoff(ref, (next_seat, "codex", "next-session"), steward=peer)
        self.assertEqual(rc, 0, line)
        self.assertIn("retire=reserved", line)
        self.assertNotIn("retired=true", line)
        return messages._read_pending(ref), source

    def test_accepted_handoff_restarts_retire_and_waits_for_the_draft_to_clear(self):
        row, source = self.accept_card("card before exit")
        messages = peer.peer_message
        reply = messages._read_pending(row["acceptance"]["reply_ref"])
        messages.receive_peer_message(reply["text"], row["from"])
        now = tidy.now_epoch()
        seq = tidy.bump_prompt_seq(source, "claude", self.sid, now)
        origin = messages.prompt_origin(reply["text"], "claude", self.sid)
        self.assertTrue(tidy.record_prompt_origin(source, "claude", self.sid, seq, origin))
        tidy.mark_prompt_source(source, "claude", self.sid, seq, "peer")
        tidy.record_prompt_display(source, "claude", self.sid, seq, reply["text"], now)
        duty_id = row["acceptance"]["retire_id"]
        self.screen_reason = "draft"
        with contextlib.redirect_stdout(io.StringIO()) as first:
            peer._resume_retire_obligation(self.store.get(duty_id), self.store)
        self.assertIn("retired=false reason=draft", first.getvalue())
        self.assertEqual(self.actions, [])
        self.assertEqual(self.store.get(duty_id)["state"], "pending")

        self.screen_reason = None
        with contextlib.redirect_stdout(io.StringIO()) as after_restart:
            peer._resume_retire_obligation(self.store.get(duty_id), self.store)
        self.assertIn("retired=true reason=normal-exit", after_restart.getvalue())
        self.assertEqual(self.actions, [("send-text", "/exit"), ("send-keys", "enter"), ("close", self.pane)])
        duty, = self.store.list(kinds={"retire"}, states={"pending", "complete"})
        self.assertEqual((duty["id"], duty["state"], duty["result"]), (duty_id, "complete", "normal-exit"))

    def told_by(self, source, sender, words, *, mid_turn=False):
        """A message of another session's after this window's card: its prompt, or read between two of its tools."""
        messages = peer.peer_message
        text, _ref = messages.prepare_peer_message(words, sender, {"harness": "claude", "session_id": self.sid}, defer=True)
        messages.receive_peer_message(text, {"harness": "claude", "session_id": self.sid})
        if not mid_turn:
            self.prompt_from_peer(source, text)
        return text

    def prompt_from_peer(self, source, text):
        now = tidy.now_epoch()
        seq = tidy.bump_prompt_seq(source, "claude", self.sid, now)
        origin = peer.peer_message.prompt_origin(text, "claude", self.sid)
        self.assertTrue(tidy.record_prompt_origin(source, "claude", self.sid, seq, origin))
        tidy.mark_prompt_source(source, "claude", self.sid, seq, "peer")
        tidy.record_prompt_display(source, "claude", self.sid, seq, text, now)

    def test_what_the_successor_wrote_to_the_old_window_does_not_keep_it_open(self):
        # 12-29: a successor answered "taken over" beside the reply its acceptance sends; the old window never closed.
        row, source = self.accept_card("card before exit")
        successor = {"harness": "codex", "session_id": "next-session"}
        self.told_by(source, successor, "taken over")
        reply = peer.peer_message._read_pending(row["acceptance"]["reply_ref"])
        peer.peer_message.receive_peer_message(reply["text"], row["from"])
        self.prompt_from_peer(source, reply["text"])
        self.told_by(source, successor, "which branch was it?")
        _rc, output = self.retire(row["acceptance"]["retire_id"])
        self.assertIn("retired=true reason=normal-exit", output)

    def test_an_update_after_the_card_does_not_keep_the_old_window_open(self):
        row, _source = self.accept_card("card before exit")
        self.install_an_update()
        _rc, output = self.retire(row["acceptance"]["retire_id"])
        self.assertIn("retired=true reason=normal-exit", output)

    SUCCESSOR = {"harness": "codex", "session_id": "next-session"}
    THIRD = {"harness": "codex", "session_id": "third-session"}

    def closes_after_the_list(self, row, wanted):
        """The successor gets exactly the ``wanted`` originals; the old window closes once it has them, not before."""
        duty_id = row["acceptance"]["retire_id"]
        self.assertIn("retired=false reason=handoff-context-carrying", self.retire(duty_id)[1])
        self.assertEqual(self.actions, [])
        accepted = self.observe_acceptance(row)
        self.assertEqual((accepted["retire_reason"], accepted["settled"]), ("handoff-context-carrying", False))
        update = accepted["captured_update"]
        message = peer.peer_message._read_pending(update["ref"])
        self.assertEqual(message["to"]["session_id"], "next-session")
        directory = tidy.handoff_capture_path(tidy.seat_from_dict(row["handoff"]["source_seat"]), row["handoff"]["capture"])
        listed = json.loads((directory / f"manifest-{update['digest']}.json").read_text())["inputs"]
        self.assertEqual([Path(item["path"]).read_text() for item in listed], wanted)
        self.receive_capture(message)
        self.assertNotIn("retire_reason", self.observe_acceptance(row))
        return duty_id

    def closed(self, row, duty_id):
        self.assertIn("retired=true reason=normal-exit", self.retire(duty_id)[1])
        self.assertEqual(self.actions.count(("close", self.pane)), 1)
        self.gone = True
        self.assertTrue(self.observe_acceptance(row)["settled"])

    def test_what_other_sessions_wrote_after_the_card_goes_to_the_successor_and_the_old_window_closes(self):
        # As prompts of its own, and read between two tools: neither handoff may lose one or stay open for it.
        for named in (False, True):
            for mid_turn in (False, True):
                with self.subTest(named=named, mid_turn=mid_turn):
                    self.select("claude")
                    mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
                    row, source = self.accept_card(f"card {named} {mid_turn}", named=named)
                    before = tidy.read_prompt_seq(source)
                    self.told_by(source, self.SUCCESSOR, "taken over", mid_turn=mid_turn)
                    same_id = {"harness": "claude", "session_id": "next-session"}  # another harness: not the successor
                    wanted = [self.told_by(source, sender, words + "\nits second line", mid_turn=mid_turn)
                              for sender, words in ((self.THIRD, "please also stop the export"), (same_id, "done here"))]
                    self.assertEqual(tidy.read_prompt_seq(source), before + (0 if mid_turn else 3))
                    self.closed(row, self.closes_after_the_list(row, wanted))

    def test_a_message_that_arrives_just_before_the_exit_gets_a_list_of_its_own(self):
        for named in (False, True):
            with self.subTest(named=named):
                self.select("claude")
                mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
                row, source = self.accept_card(f"card {named}", named=named)
                first = self.told_by(source, self.THIRD, "first")
                duty_id = self.closes_after_the_list(row, [first])
                late = []

                def arrives():
                    self.before_ready = lambda: None
                    late.append(self.told_by(source, self.THIRD, "second", mid_turn=True))
                self.before_ready = arrives
                self.assertIn("retired=false reason=handoff-context-carrying", self.retire(duty_id)[1])
                self.assertEqual(self.actions, [])
                self.closed(row, self.closes_after_the_list(row, [first, *late]))

    def test_more_messages_than_the_recent_ones_kept_all_go_on_in_the_order_they_came(self):
        mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
        row, source = self.accept_card("card of a session that leads many")
        note = "<task-notification><summary>notice</summary>its details</task-notification>"
        wanted = []
        for number in range(12):
            wanted.append(self.told_by(source, self.THIRD, f"report {number}", mid_turn=number % 3 != 0))
            if number % 4 == 0:
                self.prompt_hook(source, note)
                wanted.append(note)
        self.closed(row, self.closes_after_the_list(row, wanted))

    def test_a_message_the_card_already_knew_is_not_listed(self):
        source = tidy.session_seat(tidy._pane_seat_of(self.pane), "claude", self.sid)
        self.told_by(source, self.THIRD, "known", mid_turn=True)
        row, _source = self.accept_card("card written after it")
        self.assertIn("retired=true reason=normal-exit", self.retire(row["acceptance"]["retire_id"])[1])

    def test_a_runtime_notice_read_between_two_tools_goes_on_too(self):
        mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
        row, _source = self.accept_card("card")
        notice = "[notice] the export route finished"
        tidy.keep_received_original("claude", self.sid, notice, {"kind": "runtime-completion", "transfer_ref": "a" * 32},
                                    tidy.now_epoch(), read_payload=lambda _ref: None)
        self.closed(row, self.closes_after_the_list(row, [notice]))

    def test_an_original_that_could_not_be_saved_or_is_gone_keeps_the_old_window_open_and_says_so(self):
        for named in (False, True):
            for lost, reason in (("unsaved", "handoff-context-input-unobserved"),
                                 ("deleted", "handoff-context-history-pending"),
                                 ("changed", "handoff-context-original-changed")):
                with self.subTest(named=named, lost=lost):
                    self.select("claude")
                    mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
                    row, source = self.accept_card(f"card {named} {lost}", named=named)
                    with (mock.patch.object(tidy, "_publish_handoff_original", side_effect=OSError("disk full"))
                          if lost == "unsaved" else contextlib.nullcontext()):
                        self.told_by(source, self.THIRD, f"words {named} {lost}", mid_turn=True)
                    directory = tidy.handoff_capture_path(source, row["handoff"]["capture"])
                    original = next((path for path in directory.glob("received-*.txt")
                                     if f"words {named} {lost}" in path.read_text()), None)
                    self.assertEqual(original is None, lost == "unsaved")
                    if lost == "deleted":
                        original.unlink()
                    elif lost == "changed":
                        original.write_text("other words")
                    current = self.observe_acceptance(row)
                    self.assertEqual(current.get("retire_reason"), reason, current)
                    self.assertEqual((current["retire_reason"], set(current["context_wait"][reason])),
                                     (reason, {"source", "successor"}))
                    self.assertIn(f"retired=false reason={reason}", self.retire(row["acceptance"]["retire_id"])[1])
                    self.assertEqual(self.actions, [])
                    tidy._stop_handoff_capture(source, directory)  # the next case is another handoff

    def as_the_last_version_left_it(self, row, source):
        """Accepted, its exit booked and its acceptance over: no capture, no card time, settled at once."""
        tidy._stop_handoff_capture(source, tidy.handoff_capture_path(source, row["handoff"].pop("capture")))
        row["handoff"].pop("card_at")
        row["acceptance"]["settled"] = True
        transfer = peer.peer_message._transfer_path(row["ref"])
        sealed = json.loads(transfer.read_text())
        if "handoff" in sealed:
            transfer.write_text(json.dumps(dict(sealed, handoff=row["handoff"])))
        peer.peer_message._save_pending(row)
        self.store.update(peer._message_obligation_id(row["ref"] + "-accept"), state="complete", result="accepted",
                          delivery="scheduled", cleanup="complete")

    def runner_started(self):
        """The first pass of a new runner process over the acceptances that were over already."""
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(sys.modules, {peer.__name__: peer}):
            for duty in peer._settled_handoff_acceptance_duties(self.store):
                peer._resume_message_obligation(duty, self.store)

    def test_an_exit_the_last_version_booked_closes_after_what_its_window_got_meanwhile(self):
        for case in ("nothing", "successor", "successor mid-turn", "others", "others mid-turn"):
            for restarts in (0, 1, 2):
                with self.subTest(case=case, restarts=restarts):
                    self.select("claude")
                    mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
                    row, source = self.accept_card(f"card {case} {restarts}")
                    self.as_the_last_version_left_it(row, source)
                    duty_id, mid_turn = row["acceptance"]["retire_id"], case.endswith("mid-turn")
                    for _ in range(restarts):
                        self.runner_started()
                    if case.startswith("successor"):
                        self.told_by(source, self.SUCCESSOR, "taken over", mid_turn=mid_turn)
                    if case.startswith("others"):
                        text = self.told_by(source, self.THIRD, "please also stop the export", mid_turn=mid_turn)
                        self.assertIn("retired=false reason=handoff-context-carrying", self.retire(duty_id)[1])
                        self.assertEqual(self.actions, [])
                        self.runner_started()
                        accepted = peer.peer_message._read_pending(row["ref"])["acceptance"]
                        message = peer.peer_message._read_pending(accepted["captured_update"]["ref"])
                        manifest = tidy.handoff_capture_path(source, accepted["capture"]) \
                            / f"manifest-{accepted['captured_update']['digest']}.json"
                        listed = json.loads(manifest.read_text())["inputs"]
                        self.assertEqual([Path(item["path"]).read_text() for item in listed], [text])
                        self.receive_capture(message)
                    self.assertIn("retired=true reason=normal-exit", self.retire(duty_id)[1])
                    self.gone = True
                    self.runner_started()
                    self.assertTrue(peer.peer_message._read_pending(row["ref"])["acceptance"]["settled"])

    def test_the_person_typing_after_the_last_version_booked_the_exit_still_keeps_the_window_open(self):
        mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
        row, source = self.accept_card("card")
        self.as_the_last_version_left_it(row, source)
        self.record_new_source_input(source)
        for _ in range(2):
            self.runner_started()
            self.assertIn("retired=false reason=handoff-context-new-input", self.retire(row["acceptance"]["retire_id"])[1])
        self.assertEqual(self.actions, [])

    def test_a_same_seat_card_sent_before_captures_uses_what_its_session_still_has(self):
        for words in ([], ["please also stop the export"]):
            with self.subTest(words=words):
                self.select("claude")
                mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
                row, source = self.accept_card(f"card of the last version {len(words)}")
                tidy._stop_handoff_capture(source, tidy.handoff_capture_path(source, row["handoff"].pop("capture")))
                row["handoff"].pop("card_at")
                transfer = peer.peer_message._transfer_path(row["ref"])
                sealed = json.loads(transfer.read_text())
                if "handoff" in sealed:
                    transfer.write_text(json.dumps(dict(sealed, handoff=row["handoff"])))
                peer.peer_message._save_pending(row)
                self.told_by(source, self.SUCCESSOR, "taken over")
                wanted = [self.told_by(source, self.THIRD, text) for text in words]
                accepted = self.observe_acceptance(row)
                self.assertEqual(accepted.get("capture"), row["ref"] if wanted else None)
                if wanted:
                    row["handoff"]["capture"] = accepted["capture"]
                    self.closes_after_the_list(row, wanted)
                self.assertIn("retired=true reason=normal-exit", self.retire(row["acceptance"]["retire_id"])[1])

    def test_new_source_input_after_acceptance_requires_a_current_card_before_exit(self):
        row, source = self.accept_card("first card")
        duty_id = row["acceptance"]["retire_id"]

        def human_arrived():
            # A new prompt reaches the source after the first readiness read.
            self.before_ready = lambda: None
            now = tidy.now_epoch()
            seq = tidy.bump_prompt_seq(source, "claude", self.sid, now)
            tidy.mark_prompt_source(source, "claude", self.sid, seq, "real")
            tidy.record_prompt_display(source, "claude", self.sid, seq, "new instruction", now)

        self.before_ready = human_arrived
        _rc, output = self.retire(duty_id)
        self.assertIn("retired=false reason=handoff-context-new-input", output)
        self.assertEqual(self.actions, [])
        self.assertEqual(tidy.prompt_state(source)["last_human_prompt"]["text"], "new instruction")

        updated, _source = self.accept_card("updated card includes the new instruction")
        next_duty = updated["acceptance"]["retire_id"]
        self.assertEqual(next_duty, duty_id)
        self.assertEqual(self.store.get(duty_id)["intent"]["handoff_ref"], updated["ref"])
        _rc, output = self.retire(next_duty)
        self.assertIn("retired=true reason=normal-exit", output)
        self.assertEqual(self.actions.count(("close", self.pane)), 1)

    def observe_acceptance(self, row):
        duty = self.store.get(peer._message_obligation_id(row["ref"] + "-accept"))
        self.assertIsNotNone(duty)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(sys.modules, {peer.__name__: peer}):
            peer._resume_message_obligation(duty, self.store)
        return peer.peer_message._read_pending(row["ref"])["acceptance"]

    def named_replay(self):
        mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
        row, source = self.accept_card("old snapshot", named=True)
        self.history = Path(self.home.name) / f"{self.sid}.jsonl"
        tidy.record_event(source, "claude", self.sid, "start", source="fixture", transcript=str(self.history))
        return row, source

    def late_input(self, seat, body, *, saved=True, captured=True, source="real", at=None,
                   native_at=None, queued=False, origin=None, attachments=False):
        now = at if at is not None else tidy.now_epoch()
        seq = tidy.bump_prompt_seq(seat, "claude", self.sid, now)
        if origin:
            self.assertTrue(tidy.record_prompt_origin(seat, "claude", self.sid, seq, origin))
        tidy.mark_prompt_source(seat, "claude", self.sid, seq, source)
        if captured:
            tidy.record_prompt_display(seat, "claude", self.sid, seq, body, now,
                                       prompt_meta={"attachments": attachments})
        if saved:
            entry = {"sessionId": self.sid, "timestamp": tidy.iso_utc(native_at if native_at is not None else now)}
            if queued:
                entry.update(type="attachment", attachment={"type": "queued_command", "commandMode": "prompt",
                                                            "prompt": body, "origin": {"kind": "human"}})
            else:
                entry.update(type="user", message={"role": "user", "content": body})
            with self.history.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry) + "\n")
        return seq

    def assert_named_wait(self, row, reason):
        current = self.observe_acceptance(row)
        self.assertEqual(current["retire_reason"], reason, current)
        self.assertEqual(set(current["context_wait"][reason]), {"source", "successor"})
        self.assertIn("retired=false", self.retire(row["acceptance"]["retire_id"])[1])
        self.assertEqual(self.actions, [])
        return current

    def prompt_hook(self, seat, body):
        with mock.patch.object(tidy, "resolve_seat", return_value=seat), \
             mock.patch("session_tidy_clear.observe_prompt_locked", return_value=False), \
             mock.patch("session_tidy_clear.note_real_prompt_locked"):
            tidy.run_hook("claude", "prompt", self.sid, cwd=self.home.name, env={},
                          prompt_text=body, render_context=False)

    def test_failed_prompt_number_write_keeps_both_windows_waiting_even_after_later_success(self):
        row, source = self.named_replay()
        self.late_input(source, "First, known")
        newer, _ = self.accept_card("First, known", named=True)
        notice = "second user input: HOLD"
        self.history.write_text(json.dumps({"type": "user", "message": {"content": notice}}) + "\n")
        counter = tidy._prompt_seq_path(source)
        save = tidy.atomic_write_json

        def fail(path, value):
            if path == counter and value.get("source") == "pending":
                raise OSError("synthetic write error before sequence publication")
            return save(path, value)

        before = counter.read_bytes()
        with mock.patch.object(tidy, "atomic_write_json", side_effect=fail), self.assertRaises(OSError):
            self.prompt_hook(source, notice)
        self.assertEqual(counter.read_bytes(), before)
        self.assertEqual(newer["handoff"]["prompt_seq"], 1)
        self.assert_named_wait(newer, "handoff-context-input-unobserved")
        self.prompt_hook(source, "A later successful input does not explain the missing one")
        self.assertEqual(tidy.read_prompt_seq(source), 2)
        self.assert_named_wait(newer, "handoff-context-input-unobserved")

    def test_failed_read_of_the_existing_prompt_number_does_not_reuse_a_number(self):
        row, source = self.named_replay()
        for text in ("first", "item TWO", "item THREE"):
            self.late_input(source, text)
        counter = tidy._prompt_seq_path(source)
        old = counter.read_bytes()
        real_open = os.open

        def unreadable(path, *args, **kwargs):
            if path == counter:
                raise PermissionError("transient prompt-seq read failure")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=unreadable), self.assertRaises(PermissionError):
            self.prompt_hook(source, "item FOUR")
        self.assertEqual(counter.read_bytes(), old)
        self.assertEqual(tidy.read_prompt_seq(source), 3)
        directory = tidy.handoff_capture_path(source, row["handoff"]["capture"])
        self.assertEqual([(directory / f"{n}.txt").read_text() for n in (1, 2, 3)],
                         ["first", "item TWO", "item THREE"])
        self.assertFalse((directory / "4.txt").exists())
        self.assert_named_wait(row, "handoff-context-input-unobserved")

    def test_a_number_file_that_disappears_during_capture_cannot_be_reinitialized(self):
        row, source = self.named_replay()
        counter = tidy._prompt_seq_path(source)
        self.assertTrue(counter.is_file(), "capture opens with a durable zero")
        self.late_input(source, "already recorded")
        counter.unlink()
        with self.assertRaisesRegex(ValueError, "prompt-frontier-missing-during-handoff"):
            self.prompt_hook(source, "later input must not become number one")
        self.assertFalse(counter.exists())
        self.assert_named_wait(row, "handoff-context-input-unobserved")

    def captured_message(self, row):
        current = self.assert_named_wait(row, "handoff-context-carrying")
        update = current["captured_update"]
        directory = tidy.handoff_capture_path(tidy.seat_from_dict(row["handoff"]["source_seat"]),
                                              row["handoff"]["capture"])
        manifest = directory / f"manifest-{update['digest']}.json"
        message = peer.peer_message._read_pending(update["ref"])
        self.assertIn(str(manifest), message["text"])
        self.assertIn(update["digest"], message["text"])
        self.assertEqual(tidy_runner._handoff_file_hash(manifest), update["digest"])
        originals = json.loads(manifest.read_text())["inputs"]
        self.assertEqual(list(directory.glob("manifest-*.json")), [manifest])
        self.assertTrue(all(tidy_runner._handoff_file_hash(Path(o["path"])) == o["sha256"] for o in originals))
        return message, originals

    def receive_capture(self, message):
        self.assertEqual(peer.peer_message.receive_peer_message(message["text"], message["to"]), 0)

    def assert_named_finish(self, row, message):
        self.receive_capture(message)
        self.assertNotIn("retire_reason", self.observe_acceptance(row))
        self.assertIn("retired=true reason=normal-exit", self.retire(row["acceptance"]["retire_id"])[1])
        self.assertEqual(self.actions.count(("close", self.pane)), 1)

    def older_input_cannot_stand_for_a_missed_capture(self, old_head):
        row, source = self.named_replay()
        stamp = tidy.now_epoch()
        with self.history.open("w", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "sessionId": self.sid, "timestamp": tidy.iso_utc(stamp - 6),
                "message": {"role": "user", "content": old_head + "\nPROCEED-A"}}) + "\n")
        self.late_input(source, "Change of plan\nSTOP-B", at=stamp, saved=False, captured=False)
        self.assertNotIn("captured_update", self.assert_named_wait(row, "handoff-context-history-pending"))

    def test_named_handoff_cannot_substitute_an_older_prompt_with_the_same_first_line(self):
        self.older_input_cannot_stand_for_a_missed_capture("Change of plan")

    def test_named_handoff_waits_when_the_distinct_new_prompt_is_missing(self):
        self.older_input_cannot_stand_for_a_missed_capture("Initial request")

    def test_named_handoff_waits_if_only_the_later_of_two_inputs_was_captured(self):
        row, source = self.named_replay()
        self.late_input(source, "FIRST-MISSING\nHold publication", captured=False)
        self.late_input(source, "SECOND available in the native record")
        self.assertNotIn("captured_update", self.assert_named_wait(row, "handoff-context-history-pending"))

    def test_named_handoff_does_not_skip_the_first_of_nine_inputs(self):
        row, source = self.named_replay()
        for n in range(9):
            self.late_input(source, f"<task-notification><summary>notice {n}</summary>payload-{n}</task-notification>",
                            source="notification", saved=n != 0, captured=n != 0)
        self.assertEqual(len(tidy.prompt_state(source)["received_inputs"]), 8)
        self.assertNotIn("captured_update", self.assert_named_wait(row, "handoff-context-history-pending"))

    def test_two_notices_with_the_same_summary_keep_their_own_details_and_wait_for_delivery(self):
        row, source = self.named_replay()
        bodies = [f"<task-notification><summary>job finished</summary>{word} details</task-notification>"
                  for word in ("old", "new")]
        for i, body in enumerate(bodies):
            self.late_input(source, body, saved=i == 0, source="notification")
        message, originals = self.captured_message(row)
        self.assertEqual([Path(o["path"]).read_text() for o in originals], bodies)
        self.assert_named_finish(row, message)

    def test_the_original_list_discloses_that_only_the_attachment_prompt_text_was_captured(self):
        row, source = self.named_replay()
        self.late_input(source, "Inspect the attached image", saved=False, attachments=True)
        message, originals = self.captured_message(row)
        entry, = originals
        self.assertEqual(Path(entry["path"]).read_text(), "Inspect the attached image")
        self.assertIs(entry["attachments_omitted"], True)
        self.assert_named_finish(row, message)

    def test_named_handoff_combines_a_native_human_prompt_and_a_retained_notice(self):
        row, source = self.named_replay()
        human = "New instruction\nThis is fully persisted."
        note = "<task-notification><summary>fixture notice</summary>all details</task-notification>"
        self.late_input(source, human)
        self.late_input(source, note, saved=False, source="notification")
        message, originals = self.captured_message(row)
        self.assertEqual([Path(o["path"]).read_text() for o in originals], [human, note])
        self.assert_named_finish(row, message)

    def test_named_handoff_sends_one_list_for_three_notices_over_one_message_limit(self):
        row, source = self.named_replay()
        bodies = [f"<task-notification><summary>notice{n}</summary>" + "글" * 1850 + "</task-notification>"
                  for n in range(3)]
        for body in bodies:
            self.late_input(source, body, saved=False, source="notification")
        message, originals = self.captured_message(row)
        self.assertGreater(sum(len(body.encode()) for body in bodies), peer.peer_message._PENDING_BYTES)
        self.assertEqual([Path(o["path"]).read_text() for o in originals], bodies)
        self.assert_named_finish(row, message)

    def test_named_handoff_carries_a_claude_queued_command_from_its_hook(self):
        row, source = self.named_replay()
        body = "Stop the next operation"
        self.late_input(source, body, queued=True)
        message, originals = self.captured_message(row)
        self.assertEqual(Path(originals[0]["path"]).read_text(), body)
        self.assert_named_finish(row, message)

    def test_named_handoff_keeps_both_occurrences_when_transcript_time_runs_ahead_of_the_hook(self):
        row, source = self.named_replay()
        body = "Repeated exact instruction"
        stamp = tidy.now_epoch()
        self.late_input(source, body, at=stamp)
        first, originals = self.captured_message(row)
        self.receive_capture(first)
        self.assertNotIn("retire_reason", self.observe_acceptance(row))
        self.late_input(source, body, at=stamp + 4, native_at=stamp + 3.875)
        self.assert_named_wait(row, "handoff-context-carrying")
        current = self.observe_acceptance(row)["captured_update"]
        self.assertNotEqual(current["ref"], first["ref"])
        later = peer.peer_message._read_pending(current["ref"])
        self.assertIn("manifest-" + current["digest"], later["text"])
        digest_dir = Path(originals[0]["path"]).parent
        latest = json.loads((digest_dir / f"manifest-{current['digest']}.json").read_text())
        self.assertEqual([item["sequence"] for item in latest["inputs"]], [1, 2])
        self.assertEqual([Path(item["path"]).read_text() for item in latest["inputs"]], [body, body])
        self.assert_named_finish(row, later)

    def capture_large_mixed_input(self):
        row, source = self.named_replay()
        body = "Plan\nDO-NOT-PUBLISH-B"
        self.late_input(source, body)
        for n in range(3):
            self.late_input(source, f"<task-notification>notice{n} " + "글" * 1850 + "</task-notification>",
                            saved=False, source="notification")
        message, originals = self.captured_message(row)
        self.assertEqual(len(originals), 4)
        self.assertEqual(Path(originals[0]["path"]).read_text(), body)
        return row, message, originals

    def test_named_handoff_originals_survive_replacing_the_native_transcript(self):
        row, message, originals = self.capture_large_mixed_input()
        self.history.write_text('{"type": "user", "message": {"content": "OTHER-CONTENT"}}\n')
        self.assertEqual(Path(originals[0]["path"]).read_text(), "Plan\nDO-NOT-PUBLISH-B")
        self.assert_named_finish(row, message)

    def test_named_handoff_waits_for_a_new_list_when_more_input_arrives_during_delivery(self):
        row, message, originals = self.capture_large_mixed_input()
        seat = tidy.seat_from_dict(row["handoff"]["source_seat"])
        later = "Second plan\nHOLD"
        self.late_input(seat, later, saved=False)
        extra = "<task-notification><summary>n4</summary>BEGIN-4-END-4</task-notification>"
        self.late_input(seat, extra, saved=False, source="notification")
        waiting = self.assert_named_wait(row, "handoff-context-carrying")
        self.assertEqual(waiting["captured_update"]["ref"], message["ref"])
        self.receive_capture(message)
        waiting = self.assert_named_wait(row, "handoff-context-carrying")
        update = waiting["captured_update"]
        self.assertNotEqual(update["ref"], message["ref"])
        directory = Path(originals[0]["path"]).parent
        latest = json.loads((directory / f"manifest-{update['digest']}.json").read_text())["inputs"]
        self.assertEqual([Path(o["path"]).read_text() for o in latest[-2:]], [later, extra])
        self.assert_named_finish(row, peer.peer_message._read_pending(update["ref"]))

    def changed_captured_file(self, *, replace=False, after_receipt=False):
        row, message, originals = self.capture_large_mixed_input()
        original = Path(originals[0]["path"])
        if after_receipt:
            self.receive_capture(message)
            self.assertNotIn("retire_reason", self.observe_acceptance(row))
        if replace:
            newer = original.with_suffix(".swap")
            newer.write_text("Plan\nOTHER-CONTENT")
            newer.chmod(0o600)
            newer.replace(original)
        else:
            original.write_text("Plan\nOTHER-CONTENT")
        if not after_receipt:
            self.receive_capture(message)
        self.assertIn("reason=handoff-context-original-changed", self.retire(row["acceptance"]["retire_id"])[1])
        self.assert_named_wait(row, "handoff-context-original-changed")

    def test_named_handoff_does_not_close_when_an_original_is_replaced_before_receipt(self):
        self.changed_captured_file(replace=True)

    def test_named_handoff_does_not_close_when_an_original_is_rewritten_in_place(self):
        self.changed_captured_file()

    def test_named_handoff_rechecks_saved_bytes_at_the_first_exit_after_receipt(self):
        self.changed_captured_file(replace=True, after_receipt=True)

    def test_named_handoff_waits_when_a_received_file_list_changes(self):
        row, message, originals = self.capture_large_mixed_input()
        self.receive_capture(message)
        current = self.observe_acceptance(row)
        directory = Path(originals[0]["path"]).parent
        (directory / f"manifest-{current['captured_update']['digest']}.json").write_text("{}")
        self.assert_named_wait(row, "handoff-context-original-changed")

    def test_named_handoff_waits_when_an_original_disappears_after_receipt(self):
        row, message, originals = self.capture_large_mixed_input()
        self.receive_capture(message)
        self.observe_acceptance(row)
        Path(originals[0]["path"]).unlink()
        self.assert_named_wait(row, "handoff-context-history-pending")

    def test_named_capture_is_pruned_with_the_closed_handoff_history(self):
        row, source = self.named_replay()
        self.late_input(source, "Fixture original")
        message, originals = self.captured_message(row)
        directory = Path(originals[0]["path"]).parent
        self.assertTrue(directory.is_relative_to(Path(self.home.name)))
        future = time.time() + 8 * 86400
        peer._prune_received_peer_history(now=future)
        self.assertTrue(directory.is_dir(), "a waiting handoff retains its originals")
        self.assert_named_finish(row, message)
        self.assertTrue(self.observe_acceptance(row)["settled"])
        self.assertTrue(directory.is_dir(), "the successor can still read after exit")
        self.assertIsNone(tidy._active_handoff_capture(source))
        peer._prune_received_peer_history(now=future)
        self.assertFalse(directory.exists())

    def test_named_capture_stops_when_the_successor_ends_without_an_exit(self):
        row, source = self.named_replay()
        self.late_input(source, "Already recorded")
        _message, originals = self.captured_message(row)
        with mock.patch.object(peer, "_session_ended", side_effect=lambda _kind, sid: sid == "next-session"):
            self.assertIn("reason=handoff-successor-ended", self.retire(row["acceptance"]["retire_id"])[1])
            self.assertTrue(self.observe_acceptance(row)["settled"])
        self.assertEqual(self.actions, [])
        self.assertIsNone(tidy._active_handoff_capture(source))
        self.late_input(source, "Unrelated later work")
        folder = Path(originals[0]["path"]).parent
        self.assertEqual(sorted(f.name for f in folder.glob("*.txt")), ["1.txt"])
        peer._prune_received_peer_history(now=time.time() + 8 * 86400)
        self.assertFalse(folder.exists())

    def replay_peer_inputs(self, count, width):
        row, source = self.named_replay()
        messages = peer.peer_message
        recipient = {"harness": "claude", "session_id": self.sid, "name": "prior"}
        sender = {"harness": "codex", "session_id": "other-model", "name": "peer"}
        wires = []
        for n in range(count):
            body = f"Synthetic item {n}. ".ljust(width - 8, "a") + "LASTLINE"
            self.assertEqual(len(body.encode()), width)
            text, _ = messages.prepare_peer_message(body, sender, recipient, defer=True)
            self.assertEqual(messages.receive_peer_message(text, recipient), 0)
            self.late_input(source, text, source="peer", origin=messages.prompt_origin(text, "claude", self.sid))
            wires.append(text)
        message, originals = self.captured_message(row)
        self.assertEqual([Path(o["path"]).read_text() for o in originals], wires)
        self.assert_named_finish(row, message)

    def test_named_handoff_captures_inline_peer_text_with_the_trailer_below_2048(self):
        self.replay_peer_inputs(1, 1900)

    def test_named_handoff_captures_inline_peer_text_with_the_trailer_above_2048(self):
        self.replay_peer_inputs(1, 2048)

    def test_named_handoff_captures_eight_inline_peer_inputs(self):
        self.replay_peer_inputs(8, 100)

    def test_named_handoff_captures_nine_inline_peer_inputs(self):
        self.replay_peer_inputs(9, 100)

    def test_named_retire_still_waits_for_work_a_draft_and_an_open_question(self):
        mock.patch.object(peer, "_schedule_message_obligation", REAL_SCHEDULE_MESSAGE).start()
        row, _source = self.accept_card("named handoff card", named=True)
        duty_id = row["acceptance"]["retire_id"]
        work = SimpleNamespace(state="pending", reason="bound-registered-work-pending", blockers=())
        with mock.patch.object(peer, "_pane_readiness", return_value=work), \
             contextlib.redirect_stdout(io.StringIO()):
            peer._resume_retire_obligation(self.store.get(duty_id), self.store)
        waits = self.observe_acceptance(row)["context_wait"]["bound-registered-work-pending"]
        self.assertEqual(set(waits), {"source", "successor"})
        for reason in ("draft", "form-open"):
            self.screen_reason = reason
            with contextlib.redirect_stdout(io.StringIO()) as output:
                peer._resume_retire_obligation(self.store.get(duty_id), self.store)
            self.assertIn(f"reason={reason}", output.getvalue())
            self.assertEqual(self.actions, [])
        self.screen_reason = None
        with contextlib.redirect_stdout(io.StringIO()) as output:
            peer._resume_retire_obligation(self.store.get(duty_id), self.store)
        self.assertIn("retired=true reason=normal-exit", output.getvalue())
        self.assertEqual(self.actions.count(("close", self.pane)), 1)

    def test_a_booked_retire_on_a_stale_card_tells_its_requester_once_and_keeps_waiting(self):
        # 2026-12-18: a late completion reached the predecessor after acceptance,
        # so the booked retire waited for days on a card that could not turn current.
        row, source = self.accept_card("first card")
        duty_id = row["acceptance"]["retire_id"]
        self.record_new_source_input(source)

        def held_rows():
            messages = peer.peer_message
            rows = [messages._read_pending(path.stem) for path in messages._pending_dir().glob("*.json")]
            return [r for r in rows if r and any(
                str(ref).startswith("peer-retire-held:" + duty_id) for ref in r.get("refs") or ())]

        def runner_pass():
            with mock.patch.object(peer, "_session_ended", return_value=False), \
                 mock.patch.object(peer, "_schedule_message_obligation"), \
                 contextlib.redirect_stdout(io.StringIO()):
                peer._resume_retire_obligation(self.store.get(duty_id), self.store)
            return self.store.get(duty_id)

        duty = runner_pass()
        self.assertEqual((duty["state"], duty["observation"]["reason"]),
                         ("pending", "handoff-context-new-input"))
        told, = held_rows()
        self.assertEqual(told["to"]["session_id"], "next-session")
        again = runner_pass()
        self.assertEqual(again["revision"], duty["revision"])  # An unchanged wait is not rewritten.
        self.assertEqual(len(held_rows()), 1)
        # Another wait in between does not report the card again.
        with mock.patch.object(peer, "_pane_readiness", return_value=SimpleNamespace(
                state="pending", reason="agent-working", blockers=())):
            self.assertEqual(runner_pass()["observation"]["reason"], "agent-working")
        self.assertEqual(runner_pass()["observation"]["reason"], "handoff-context-new-input")
        self.assertEqual(len(held_rows()), 1)
        self.assertEqual(self.actions, [])

        self.accept_card("updated card includes the new instruction")
        self.assertEqual(runner_pass()["state"], "complete")
        self.assertEqual(self.actions.count(("close", self.pane)), 1)

    def book_ordinary_retire(self, *, target=None):
        self.screen_reason = "draft"
        with mock.patch.object(peer, "_current_session_identity", return_value=("next-session", "codex")), \
             mock.patch.object(peer, "_caller_pane", return_value="w2:pNext"):
            _rc, output = self.retire(target=target)
        self.assertIn("retired=false reason=draft", output)
        self.screen_reason = None
        duty, = self.store.list(kinds={"retire"})
        self.assertNotIn("handoff_ref", duty["intent"])
        return duty["id"]

    def record_new_source_input(self, source, text="new instruction"):
        with tidy.session_state_lock(source):
            now = tidy.now_epoch()
            seq = tidy.bump_prompt_seq(source, "claude", self.sid, now)
            tidy.mark_prompt_source(source, "claude", self.sid, seq, "real")
            tidy.record_prompt_display(source, "claude", self.sid, seq, text, now)

    def test_ordinary_retire_then_acceptance_then_new_input_preserves_the_window(self):
        duty_id = self.book_ordinary_retire(target="private-target-alias")
        row, source = self.accept_card("first handoff after a normal retire")
        replayed = tidy_runner.resume_handoff_acceptance(row["ref"], steward=peer)
        self.assertEqual(row["acceptance"]["retire_id"], duty_id)
        self.assertEqual(replayed["retire_id"], duty_id)
        self.record_new_source_input(source)
        _rc, output = self.retire(duty_id)
        self.assertEqual(self.actions, [])
        self.assertIn("retired=false reason=handoff-context-new-input", output)
        retry, = self.store.list(kinds={"retire"}, states={"pending", "complete"})
        self.assertEqual(retry["id"], duty_id)
        env = peer._herdr_env_for_server("default")
        successor = tidy._pane_seat_of("w2:pNext", endpoint=tidy._endpoint_scope(env))
        edges = [entry for entry in tidy._read_ledger_lines(successor)
                 if entry.get("event") == "handover" and entry.get("source") == "retire"]
        self.assertEqual(len(edges), 1)

    def test_acceptance_after_exit_phase_claim_blocks_the_stale_ordinary_runner(self):
        duty_id = self.book_ordinary_retire()
        accepted = []

        def after_claim():
            duty = self.store.get(duty_id)
            if (duty.get("observation") or {}).get("phase") != "exit-requested":
                return
            self.before_ready = lambda: None
            row, source = self.accept_card("handoff racing a claimed exit")
            accepted.append(row["acceptance"]["retire_id"])
            self.record_new_source_input(source)

        self.before_ready = after_claim
        _rc, output = self.retire(duty_id)
        self.assertEqual(accepted, [duty_id])
        self.assertEqual(self.actions, [])
        self.assertIn("retired=false reason=handoff-context-new-input", output)
        self.assertEqual(self.store.get(duty_id)["observation"]["phase"], "waiting")

    def test_card_change_after_the_last_readiness_check_holds_host_and_bare_exit(self):
        for wrapped in (True, False):
            with self.subTest(wrapped=wrapped):
                self.select("claude")
                row, source = self.accept_card("card tested at the input boundary")
                seen = []
                original = peer._handoff_retire_deferral

                def replace_after_check(duty):
                    reason = original(duty)
                    seen.append(reason)
                    if len(seen) == 2:
                        tidy.write_session_card(source, "claude", self.sid, "new source card")
                    return reason

                original_seat = peer._retire_seat
                with mock.patch.object(peer, "_handoff_retire_deferral", side_effect=replace_after_check), \
                     mock.patch.object(peer, "_retire_seat", side_effect=lambda identity:
                                       original_seat(identity) if wrapped else None), \
                     mock.patch.object(peer, "_retire_first_key_via_host", return_value=("fallback", None)) as host:
                    _rc, output = self.retire(row["acceptance"]["retire_id"])
                self.assertEqual(seen[:2], ["", ""])
                host.assert_not_called()
                self.assertEqual(self.actions, [])
                self.assertIn("retired=false reason=handoff-context-carrying", output)

    def test_both_exit_transports_hold_the_existing_card_writer_lock(self):
        for wrapped in (True, False):
            with self.subTest(wrapped=wrapped):
                self.select("claude")
                row, source = self.accept_card("card held through the exit write")
                calls = []

                def guarded_send(operation, value):
                    with self.assertRaises(BlockingIOError), tidy.session_state_lock(source, wait=0):
                        self.fail("the competing card writer acquired the source lock during a key send")
                    calls.append(operation)
                    return self.send(self.pane, operation, value)

                def host(_seat, _duty_id, operation, value, _epoch):
                    guarded_send(operation, value)
                    return "sent", None

                original_seat = peer._retire_seat
                with mock.patch.object(peer, "_retire_seat", side_effect=lambda identity:
                                       original_seat(identity) if wrapped else None), \
                     mock.patch.object(peer, "_retire_first_key_via_host", side_effect=host) as host_send, \
                     mock.patch.object(peer, "_pane_send", side_effect=lambda _pane, op, value: guarded_send(op, value)):
                    _rc, output = self.retire(row["acceptance"]["retire_id"])
                self.assertEqual(host_send.call_count, int(wrapped))
                self.assertEqual(calls, ["send-text", "send-keys"])
                self.assertIn("retired=true reason=normal-exit", output)

    def test_legacy_host_cannot_deliver_retire_keys_after_its_caller_times_out(self):
        row, source = self.accept_card("accepted before attempting the exit")
        duty_id = row["acceptance"]["retire_id"]
        status_control = session_shell.control
        readiness = threading.Event()
        requests, late_keys, workers = [], [], []

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(self.binding["socket"])
            os.chmod(self.binding["socket"], 0o600)
            listener.listen()
            listener.settimeout(4)

            def legacy_host():
                with listener.accept()[0] as connection, connection.makefile("rb") as stream:
                    connection.settimeout(4)
                    request = json.loads(stream.readline())
                    requests.append(request["op"])
                    start = time.monotonic()
                    # This old process ignores deadline_ms. It is allowed to
                    # finish readiness only after the client returned and the
                    # card writer acquired the lock and published a new card.
                    if readiness.wait(6):
                        late_keys.extend((key["op"], key["value"], time.monotonic() - start)
                                         for key in request["keys"])

            def control(binding, operation, **fields):
                if operation == "status":
                    answer = status_control(binding, operation, **fields)
                    answer.pop("retire_deadline", None)
                    return answer
                if operation == "retire-keys":
                    worker = threading.Thread(target=legacy_host)
                    worker.start()
                    workers.append(worker)
                    return REAL_CONTROL(binding, operation, **fields)
                return status_control(binding, operation, **fields)

            try:
                with mock.patch.object(session_shell, "control", side_effect=control), \
                     mock.patch.object(session_shell, "_peer", return_value=(self.host["pid"], os.getuid())):
                    _rc, output = self.retire(duty_id)
                tidy.write_session_card(source, "claude", self.sid, "updated card awaiting acceptance")
            finally:
                readiness.set()
                for worker in workers:
                    worker.join(7)
                    self.assertFalse(worker.is_alive())

        self.assertEqual(late_keys, [], output)
        self.assertEqual(requests, [])
        self.assertEqual(self.actions, [])
        self.assertIn("retired=false reason=retire-host-outdated", output)
        self.assertEqual(self.store.get(duty_id)["observation"]["phase"], "waiting")

    def unbound_request(self):
        self.select("claude")
        self.current_sid = ""
        with mock.patch.object(peer, "_caller_pane", return_value=""):
            self.retire()
        duty = self.store.list()[0]
        self.assertIsNone(duty["intent"]["identity"]["foreground"])
        self.assertEqual(self.actions, [])
        return duty

    def missing_target(self):
        return mock.patch.object(peer, "_retire_target", return_value=("agent-not-found",
            {"pane": "-", "harness": "-", "session_id": "-", "name": self.pane}, 1, "pane-unverified"))

    def test_closed_unbound_request_settles_without_inventing_native_exit_or_a_new_binding(self):
        duty = self.unbound_request()
        census = peer.herdr_observation.PaneCensus("default", (), 1.0)
        with self.missing_target(), mock.patch.object(peer.herdr_observation, "pane_census", return_value=census):
            rc, output = self.retire()
            self.assertEqual(rc, 0)
            self.assertIn("retired=false reason=target-closed-unproven", output)
            settled = self.store.get(duty["id"])
            self.assertEqual((settled["state"], settled["result"]), ("cancelled", "target-closed-unproven"))
            self.assertEqual(settled["intent"], duty["intent"])
            self.retire()
            self.assertEqual(self.store.get(duty["id"]), settled)
        self.assertEqual(self.actions, [])

    def test_unproven_settlement_needs_original_endpoint_absence_and_the_same_native_requester(self):
        duty = self.unbound_request()
        good = peer.herdr_observation.PaneCensus("default", (), 1.0)
        for census in (None, peer.herdr_observation.PaneCensus("default", (), 1.0, complete=False),
                       peer.herdr_observation.PaneCensus("other", (), 1.0),
                       peer.herdr_observation.PaneCensus("default", ({"pane_id": self.pane},), 1.0)):
            with self.subTest(census=census), self.missing_target(), \
                 mock.patch.object(peer.herdr_observation, "pane_census", return_value=census):
                self.retire()
            self.assertNotEqual(self.store.get(duty["id"])["state"], "cancelled")
        with self.missing_target(), mock.patch.object(peer.herdr_observation, "pane_census", return_value=good), \
             mock.patch.object(peer, "_current_session_identity", return_value=("someone-else", "codex")):
            self.retire()
        self.assertNotEqual(self.store.get(duty["id"])["state"], "cancelled")
        self.assertEqual(self.actions, [])

    def test_existing_retire_runner_settles_its_unsent_closed_request_without_operator_retry(self):
        duty = self.unbound_request()
        census = peer.herdr_observation.PaneCensus("default", (), 1.0)
        with mock.patch.object(peer.herdr_observation, "pane_census", return_value=census), \
             contextlib.redirect_stdout(io.StringIO()):
            peer._resume_retire_obligation(duty, self.store)
        settled = self.store.get(duty["id"])
        self.assertEqual((settled["state"], settled["result"]), ("cancelled", "target-closed-unproven"))
        self.assertEqual(settled["intent"], duty["intent"])
        self.assertEqual(self.actions, [])

    def test_settled_history_does_not_shadow_a_normal_retry_or_the_all_settled_result(self):
        old = self.unbound_request()
        census = peer.herdr_observation.PaneCensus("default", (), 1.0)
        with self.missing_target(), mock.patch.object(peer.herdr_observation, "pane_census", return_value=census):
            self.assertEqual(self.retire()[0], 0)
        old = self.store.get(old["id"])
        self.retire()  # A visible but still unbound target creates the existing normal retry.
        current = self.store.list()[0]
        self.assertEqual(current["intent"]["retry_of"], old["id"])
        with self.missing_target(), mock.patch.object(peer.herdr_observation, "pane_census", return_value=census):
            code, _out = self.retire()
            with self.subTest(stage="current-unsent"):
                self.assertEqual(code, 0)
                self.assertEqual(self.store.get(current["id"])["state"], "cancelled")
            with contextlib.redirect_stdout(io.StringIO()):
                peer._resume_retire_obligation(self.store.get(current["id"]), self.store)
            self.assertEqual(self.store.get(current["id"])["state"], "cancelled")
            with self.subTest(stage="all-settled"):
                code, out = self.retire()
                self.assertEqual(code, 0)
                self.assertIn("retired=false reason=target-closed-unproven", out)
        self.assertEqual(self.store.get(old["id"]), old)
        self.assertEqual(self.store.get(current["id"])["intent"], current["intent"])
        self.assertEqual(self.actions, [])


if __name__ == "__main__":
    unittest.main()
