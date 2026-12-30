#!/usr/bin/env python3
"""One ``handoff`` hands a session's own seat on: same cell, name, role and routes, then its window closes.

The person asked for this on 12-22 (and in October): "인계" means passing the place on and closing the
old window. Built on the supervised-handoff fixture (synthetic windows, no Herdr, no model); the real
CLIs in a private Herdr are the task's own end-to-end run.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import re
import time
from types import SimpleNamespace
import unittest
from unittest import mock


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


base = load("same_seat_message_fixture", "peer_message.test.py")
routes = load("same_seat_route_fixture", "route_handover.test.py")
peer_message = base.peer_message
TS = "2026-12-22T01:00:00Z"
PAIRS = (("claude", "claude"), ("codex", "codex"), ("opencode", "opencode"), ("codex", "claude"), ("claude", "opencode"))


def without_its_tests(fixture):
    """``fixture`` as a base: its setup and helpers; its own cases run in their own file."""
    return type(fixture.__name__ + "Base", (fixture,), {n: None for n in dir(fixture) if n.startswith("test_")})


class OwnSeatBase(without_its_tests(base.SupervisedHandoffTest)):

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
        env.start(); self.addCleanup(env.stop)
        self.queued = []
        for target, name, value in (
                (self.steward, "_caller_pane", lambda: "w1:p1"),
                (self.steward, "_proven_pane", lambda harness, sid: "w1:p2"),
                (self.steward, "_prompt_carrier_note", lambda *a, **k: None),
                (self.steward, "cmd_prompt", self._fake_prompt),
                (self.tidy, "_lineage_transcript", lambda *a, **k: {"path": None, "status": "missing"}),
                (self.tidy, "_enqueue_caller", lambda *a, **k: (self.queued.append(k) or "enqueue=q", None))):
            patch = mock.patch.object(target, name, value)
            patch.start(); self.addCleanup(patch.stop)

    def _fake_prompt(self, args, *, sender=None, **kwargs):
        return super()._fake_prompt(args, sender=sender or {"harness": self.old, "session_id": "predecessor"}, **kwargs)

    def seat(self, old, new):
        """The calling session ``old`` in w1:p1 (name ``backlog``) and the window ``new`` will open."""
        self.old = old
        self.identities["w1:p1"].update(harness=old, name="backlog")
        self.identities["w1:p2"].update(harness=new, name=f"{new}-predeces")
        seat = self.tidy.session_seat(self.tidy._pane_seat_of("w1:p1"), old, "predecessor")
        self.tidy.record_event(seat, old, "predecessor", "start", source="startup", cwd=str(self.tmp_root))
        for target, name, value in (
                (self.steward, "_current_session_identity", lambda: ("predecessor", old)),
                (self.tidy, "resolve_caller", lambda *a, **k: (seat, old, "predecessor")),
                (self.tidy, "_hand_caller", lambda args: ((seat, old, "predecessor"), str(self.tmp_root)))):
            patch = mock.patch.object(target, name, value)
            patch.start(); self.addCleanup(patch.stop)

    def hand_off(self, old="claude", new="claude", *extra):
        self.seat(old, new)
        kind = [] if new == old else ["--kind", new]
        return self._run(["handoff", *kind, "--text", "원래 목표: 인계\n진행 중: 카드", *extra])

    def accept(self, new="claude", *, waits="", sid="successor", pane="w1:p2"):
        """The successor's own ``handoff accept <ref>``, as its card tells it to run."""
        row = max((r for r in self._pending_handoffs() if r["to"].get("session_id") in (sid, None)),
                  key=lambda r: r["created"])
        seat = self.tidy.session_seat(self.tidy._pane_seat_of(pane), new, sid)
        with mock.patch.object(self.steward, "retire_waits_on", return_value=waits), \
             mock.patch.object(self.tidy, "resolve_caller", return_value=(seat, new, sid)):
            code, lines, err = self._run(["handoff", "accept", row["ref"]])
        if code:
            raise ValueError(err.strip() or lines)
        return "\n".join(lines), peer_message._read_pending(row["ref"])

    def takes_up(self, name, parent="predecessor"):
        """A route ``parent`` starts, really running: this process stands in for its worker."""
        from dispatch_contract import process_start_ticks
        meta = {"attempt_id": "att-" + name, "dispatch_depth": "1", "worker_type": "owner", "parent_sid": parent,
                "parent_harness": self.old, "route_id": "rt-" + name, "route_hash": "sha256:" + name,
                "route_node": "owner", "pid": os.getpid(), "pid_start": process_start_ticks(os.getpid())}
        with self.jobs_path.open("a") as handle:
            handle.write("now\trunning\t0\tjob\tlog\t" + ",".join("%s=%s" % kv for kv in meta.items()) + "\n")
        return meta

    def assign(self, meta, giver, receiver):
        """The row ``request --route`` leaves once ``giver``'s route is ``receiver``'s."""
        self.handover._append_transition_row(self.handover._assignment_seat(self.old, receiver), {
            "ts": self.tidy.now_epoch(), "harness": self.old, "sid": receiver, "event": "handover", "source": "assign",
            "from": {"harness": self.old, "sid": giver}, "bindings": [self.handover.binding_of(self.jobs_path, meta)]})

    def holders(self, *metas):
        return [self.handover.effective_parent(meta, self.jobs_path) for meta in metas]

    def keeps_open(self):
        """What the retire's own look at the old window's work still waits for."""
        blockers, _status = self.steward.peer_obligations.bound_work_for_pane(
            "w1:p1", self.old, "predecessor", jobs=self.jobs_path, retiring=True)
        return [b.reason for b in blockers if type(b).__name__ == "RetireWorkBlocker"]

    def finish(self, row):
        """The booked retire's own close and follow-up, over a predecessor whose shell came back."""
        duty = self.store.get(row["acceptance"]["retire_id"])
        identity, ran = duty["intent"]["identity"], []

        def run(argv, **_kwargs):
            ran.append(argv[argv.index("herdr") + 1:] if "herdr" in argv else argv)
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        def agent(pane, **_kwargs):
            return {"result": {"agent": {"pane_id": pane, "agent": self.identities[pane]["harness"],
                                         "name": self.identities[pane]["name"]}}}
        s = self.steward
        info = {"pane_id": "w1:p1", "shell_pid": 101, "foreground_process_group_id": 101}
        with mock.patch.object(s, "_retire_pane_info", return_value=info), \
             mock.patch.object(s, "_retire_shell_returned", return_value=True), \
             base.patch_split(s, "_proc_start_ticks", return_value="700"), \
             mock.patch.object(s, "_close_pane", return_value=True) as closed, \
             mock.patch.object(s, "_run_herdr_get", side_effect=agent), \
             mock.patch.object(s, "_retain_retire_result"), \
             mock.patch.object(s.subprocess, "run", side_effect=run), \
             mock.patch.object(s.terminal_surface, "tidy_tab") as tidied:
            code = s._finish_retire_cleanup(self.store, duty, identity, {
                "pid": 11, "start": "101", "shell_pid": 101, "shell_start": "700"})
        self.assertEqual(code, 0)
        closed.assert_called_once_with("w1:p1")
        return [argv for argv in ran if "rename" in argv], tidied


class OneCommandTest(OwnSeatBase):

    def one_command(self, old, new):
        meta = self._register_job(parent_harness=old)
        with mock.patch.object(self.steward, "_start_request", wraps=self.steward._start_request) as start:
            code, lines, err = self.hand_off(old, new)
        self.assertEqual(code, 0, (lines, err))
        args = start.call_args.args[0]
        self.assertEqual((args.kind, args.beside, args.pane, args.same_cell, args.own_seat, args.name),
                         (new, "w1:p1", "w1:p2", True, True, f"{new}-predeces"))
        self.assertEqual(lines[-1], "say=새 세션이 이 자리를 이어받습니다. 카드를 받았다고 확인하면 "
                                    "이 창은 하던 차례를 마친 뒤 저절로 닫힙니다.")
        self.assertEqual(self.queued, [{"no_clear": True, "no_continue": True}])
        self.assertTrue(self.bodies[0].startswith("원래 목표: 인계"), self.bodies)  # no "still working" line
        line, row = self.accept(new)
        self.assertTrue(row["handoff"]["same_seat"])
        self.assertNotIn("relayed_by", row["handoff"])
        self.assertEqual(line.splitlines()[-1], "say=이 자리를 이어받았습니다. 앞 창은 곧 저절로 닫힙니다.")
        self.assertEqual((self.handover.effective_parent(meta, self.jobs_path),
                          self.handover.effective_parent_harness(meta, self.jobs_path)), ("successor", new))
        renamed, tidied = self.finish(row)
        self.assertEqual([argv[-3:] for argv in renamed], [["rename", "w1:p2", "backlog"]])
        tidied.assert_not_called()  # the close itself gives the cell back; arranging could move the seat
        self.assertEqual(self.store.get(row["acceptance"]["retire_id"])["result"], "normal-exit")

    def test_a_name_the_person_gave_stays(self):
        self.assertEqual(self.hand_off("claude", "claude", "--name", "새이름")[0], 0)
        _line, row = self.accept()
        self.identities["w1:p2"]["name"] = "새이름"
        self.assertEqual(self.finish(row)[0], [])

    def test_an_unnamed_seat_stays_unnamed(self):
        self.seat("claude", "claude")
        self.identities["w1:p1"]["name"] = "-"
        self.assertEqual(self._run(["handoff", "--text", "진행 중: 카드"])[0], 0)
        self.assertEqual([argv[-3:] for argv in self.finish(self.accept()[1])[0]], [["rename", "w1:p2", "--clear"]])

    def test_a_failed_start_leaves_the_session_as_it_was(self):
        self._register_job()
        self.start_failure = True
        code, lines, _err = self.hand_off()
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1], "say=새 세션을 열지 못해 인계하지 않았습니다. 이 창은 그대로입니다(herdr-start-error).")
        self.assertEqual((self.queued, self.bodies, self.store.list(), self._pending_count()), ([], [], [], 0))
        self.assertEqual(self._lineage_rows("w1:p2"), [])

    def test_a_claude_window_outside_the_session_shell_asks_for_its_first_input(self):
        answer = lambda *a, **k: print("prompted=queued target=w1:p2 to_harness=claude via=claude-native "  # noqa: E731
                                       "reason=awaiting-native-callback") or 0
        with mock.patch.object(self.steward, "cmd_prompt", side_effect=answer):
            code, lines, _err = self.hand_off()
        self.assertEqual((code, lines[-1]), (0, "say=이 자리에 새 세션을 열었습니다. 새 창에 한마디 입력하시면 "
                                                "카드를 이어받고, 이 창은 저절로 닫힙니다."))

    def test_a_card_that_was_never_made_is_not_called_sent(self):
        self.jobs_path.write_text("not a registry row\n")
        code, lines, _err = self.hand_off()
        self.assertEqual(code, 5, lines)
        self.assertIn("reason=handoff-registry-unreadable", lines[-2])
        self.assertEqual((self.bodies, lines[-1]), ([], "say=새 세션에 카드를 넘기지 못했습니다. "
                                                       "이 창은 닫히지 않습니다(handoff-registry-unreadable)."))

    def test_the_line_says_why_the_old_window_is_still_open(self):
        self.assertEqual(self.hand_off()[0], 0)
        for waits, why in (("draft", "입력창에 쓰던 글이 있습니다"), ("agent-working-herdr-corroboration", "앞 세션이 아직 일하는 중입니다"),
                           ("native-turn-active", "앞 세션이 아직 일하는 중입니다"), ("form-open", "열린 질문이나 확인 창이 있습니다"),
                           ("registered-process-live", "맡긴 일이 아직 정리되지 않았습니다"),
                           ("screen-unavailable", "상태를 아직 확인하지 못했습니다(screen-unavailable)")):
            with self.subTest(waits=waits):
                line, _row = self.accept(waits=waits)
                self.assertEqual(line.splitlines()[-1],
                                 f"say=이 자리를 이어받았습니다. 앞 창은 아직 열려 있습니다: {why}. 그것이 풀리면 저절로 닫힙니다.")

    def test_the_wait_is_read_by_the_retires_own_checks_and_types_nothing(self):
        self.assertEqual(self.hand_off()[0], 0)
        _line, row = self.accept()
        duty_id = row["acceptance"]["retire_id"]
        ready = lambda state, reason="": SimpleNamespace(state=state, reason=reason, blockers=())  # noqa: E731
        with mock.patch.object(self.steward, "_pane_send") as sent, \
             mock.patch.object(self.steward, "_retire_seat", return_value=None), \
             mock.patch.object(self.steward, "_read_screen", return_value=["a screen"]):
            for state, answer, screen, expected in (
                    ("working", ready("ready"), None, "agent-working-herdr-corroboration"),
                    ("idle", ready("blocked", "registered-process-live"), None, "registered-process-live"),
                    ("idle", ready("ready"), "draft", "draft"), ("idle", ready("ready"), None, "")):
                self.states["w1:p1"] = state
                with mock.patch.object(self.steward, "_pane_readiness", return_value=answer) as asked, \
                     mock.patch.object(self.steward, "_native_trust_reason", return_value=None), \
                     mock.patch.object(self.steward, "_screen_ready", return_value=screen):
                    self.assertEqual(self.steward.retire_waits_on(duty_id), expected)
                if state == "idle":
                    self.assertEqual(asked.call_args.kwargs["purpose"], "retire")
            self.identities["w1:p1"]["session_id"] = "someone-else"
            self.assertEqual(self.steward.retire_waits_on(duty_id), "target-identity-changed")
            self.assertEqual(self.steward.retire_waits_on(duty_id + "-none"), "agent-agent-not-found-herdr-corroboration")
        sent.assert_not_called()

    def received(self, body, sender, *, mid_turn):
        """The old window gets ``body``: as a prompt of its own, or read between two of its tools."""
        old = {"harness": self.old, "session_id": "predecessor"}
        seat = self.tidy.session_seat(self.tidy._pane_seat_of("w1:p1"), self.old, "predecessor")
        text, _ref = peer_message.prepare_peer_message(body, sender, old, defer=True)
        self.assertEqual(peer_message.receive_peer_message(text, old), 0)
        if not mid_turn:
            now = self.tidy.now_epoch()
            seq = self.tidy.bump_prompt_seq(seat, self.old, "predecessor", now)
            origin = peer_message.prompt_origin(text, self.old, "predecessor")
            self.assertTrue(self.tidy.record_prompt_origin(seat, self.old, "predecessor", seq, origin))
            self.tidy.mark_prompt_source(seat, self.old, "predecessor", seq, "peer")
            self.tidy.record_prompt_display(seat, self.old, "predecessor", seq, text, now)
        return text

    def test_what_others_wrote_while_the_successor_was_starting_goes_on_with_the_seat(self):
        # 12-29: a session that led others got five of their messages in the nine minutes to the acceptance.
        for old, new in PAIRS:
            with self.subTest(old=old, new=new):
                self.setUp()
                self.assertEqual(self.hand_off(old, new)[0], 0)
                other = {"harness": "codex", "session_id": "other"}
                wanted = [self.received(f"report {n}\nwith details", other, mid_turn=n % 2 == 1) for n in range(10)]
                self.received("taking over", {"harness": new, "session_id": "successor"}, mid_turn=False)
                line, row = self.accept(new)
                self.assertIn("accepted=true reply=scheduled retire=reserved request_id=", line)
                self.assertEqual(line.splitlines()[-1], "say=이 자리를 이어받았습니다. 앞 창은 아직 열려 있습니다: "
                                 "카드 뒤에 들어온 내용을 후임에게 넘기는 중입니다. 그것이 풀리면 저절로 닫힙니다.")
                duty = self.store.get(row["acceptance"]["retire_id"])
                self.assertEqual(self.steward._handoff_retire_deferral(duty), "handoff-context-carrying")
                notes = [r for r in peer_message._pending_rows() if r["refs"][:1] != [row["ref"]] and not r.get("handoff")]
                message, = [r for r in notes if r["to"]["session_id"] == "successor"]  # the list, and no other word
                self.assertEqual(message["ref"], row["acceptance"]["captured_update"]["ref"])
                self.assertEqual([r for r in notes if r["to"]["session_id"] == "predecessor"], [])
                manifest = re.search(r"\S+/manifest-[0-9a-f]{64}\.json", message["text"])[0]
                listed = json.loads(Path(manifest).read_text())["inputs"]
                self.assertEqual([Path(item["path"]).read_text() for item in listed], wanted)
                self.assertEqual(peer_message.receive_peer_message(message["text"], message["to"]), 0)
                self.assertEqual(self.steward._handoff_retire_deferral(duty), "")
                self.assertEqual([argv[-3:] for argv in self.finish(row)[0]], [["rename", "w1:p2", "backlog"]])
                self.assertTrue(self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)["settled"])
                self.doCleanups()

    def test_a_card_that_could_open_no_capture_still_loses_nothing(self):
        for mid_turn in (False, True):
            with self.subTest(mid_turn=mid_turn):
                self.setUp()
                with mock.patch.object(self.tidy, "handoff_capture_locked", side_effect=OSError("busy")):
                    self.assertEqual(self.hand_off()[0], 0)
                text = self.received("report", {"harness": "codex", "session_id": "other"}, mid_turn=mid_turn)
                with mock.patch.object(self.tidy, "keep_recent_handoff_inputs", return_value=None):  # still busy
                    _line, row = self.accept()
                self.assertNotIn("capture", row["handoff"])
                self.assertEqual(row["acceptance"]["retire_reason"], "handoff-context-transfer-pending")
                self.assertNotIn("context_wait", row["acceptance"])
                accepted = self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
                self.assertEqual(accepted["retire_reason"], "handoff-context-carrying")
                message = peer_message._read_pending(accepted["captured_update"]["ref"])
                manifest = re.search(r"\S+/manifest-[0-9a-f]{64}\.json", message["text"])[0]
                listed = json.loads(Path(manifest).read_text())["inputs"]
                self.assertEqual([Path(item["path"]).read_text() for item in listed], [text])
                self.doCleanups()

    def test_words_the_newer_card_has_are_not_listed_again_once_it_closed_the_window(self):
        self.assertEqual(self.hand_off()[0], 0)
        self._advance(1)  # the person typed after the first card, so its acceptance leaves the window open
        line, first = self.accept()
        self.assertIn("retire=deferred reason=handoff-context-new-input", line)
        self.assertIn("앞 창에서 한 번 더 인계하면 닫힙니다.", line)
        self.assertNotIn("context_wait", first["acceptance"])
        self.assertEqual(self._run(["handoff", "--text", "진행 중: 새 지시까지 담은 카드"])[0], 0)
        _line, newest = self.accept()
        self.finish(newest)
        settled = self.runner.resume_handoff_acceptance(first["ref"], steward=self.steward)
        self.assertEqual((settled["settled"], settled["retire_id"]), (True, newest["acceptance"]["retire_id"]))
        self.assertEqual([r for r in peer_message._pending_rows() if r["refs"][:1] == ["handoff-context-followup"]], [])

    def test_running_it_again_sends_the_newer_card_to_the_same_successor(self):
        self.assertEqual(self.hand_off()[0], 0)
        self.accept()
        self._advance(1)
        code, lines, err = self._run(["handoff", "--text", "진행 중: 새 지시까지 담은 카드"])
        self.assertEqual(code, 0, (lines, err))
        self.assertEqual(len(self.start_calls), 1)
        self.assertIn("started=existing pane=w1:p2", lines[-2])
        self.assertIn("새 지시까지", self.bodies[-1])
        newest = max(self._pending_handoffs(), key=lambda row: row["handoff"]["prompt_seq"])
        line, code = self.runner.accept_handoff(newest["ref"], (self.tidy._pane_seat_of("w1:p2"), "claude", "successor"))
        self.assertIn("retire=reserved", line)
        duty, = self.store.list(kinds={"retire"})
        self.assertEqual(duty["intent"]["handoff_ref"], newest["ref"])
        self.assertTrue(self.steward._same_seat_handoff(duty))

    def test_running_it_again_hands_on_what_was_started_since(self):
        self.assertEqual(self.hand_off()[0], 0)
        _line, row = self.accept()
        since, got = self.takes_up("since"), self.takes_up("got", parent="other")
        self.assign(got, "other", "predecessor")
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual((self.holders(since, got), self.keeps_open()),
                         (["predecessor"] * 2, ["registered-process-live"] * 2), "a replay moves nothing more")
        self._advance(1)
        self.assertEqual(self._run(["handoff", "--text", "진행 중: 그 뒤에 띄운 일까지"])[0], 0)
        self.assertEqual(len(self.start_calls), 1)
        newest = max(self._pending_handoffs(), key=lambda row: row["handoff"]["prompt_seq"])
        self.runner.accept_handoff(newest["ref"], (self.tidy._pane_seat_of("w1:p2"), "claude", "successor"))
        self.assertEqual((self.holders(since, got), self.keeps_open()), (["successor"] * 2, []))
        self.assertFalse(self.handover.lineage_graph().binding_conflicts)

    def test_a_successor_that_was_cleared_is_handed_the_newer_card(self):
        self.assertEqual(self.hand_off()[0], 0)
        self.accept()
        with mock.patch("pane_ownership.verified_pane", return_value="w1:p2"):  # the runtime's own start hook
            self.tidy.run_hook("claude", "start", "cleared", source="clear", cwd=str(self.tmp_root),
                               env={"HERDR_PANE_ID": "w1:p2"}, emit=lambda _text: None)
        self.assertEqual(self.handover.session_successor("predecessor", harness="claude"), ("cleared", "claude"))
        self.identities["w1:p2"]["session_id"] = self.successor_sid = "cleared"
        since = self.takes_up("since")
        self._advance(1)
        code, lines, err = self._run(["handoff", "--text", "진행 중: 새 카드"])
        self.assertEqual((code, len(self.start_calls)), (0, 1), (lines, err))
        line, row = self.accept(sid="cleared")
        self.assertIn("retire=reserved", line)
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual((self.holders(since), self.keeps_open()), (["cleared"], []))

    def test_a_new_codex_the_first_hook_could_not_bind_accepts_all_the_same(self):
        self.seat("codex", "codex")
        self.successor_sid = None
        self.assertEqual(self._run(["handoff", "--text", "진행 중: 카드"])[0], 0)
        row, = self._pending_handoffs()
        self.assertIsNone(peer_message.pending_delivery_recipient(row))
        self.successor_sid = "successor"
        caller = (self.tidy._pane_seat_of("w1:p2"), "codex", "successor")
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=False):
            with self.assertRaises(ValueError):  # without the window proof it is still nobody's card
                self.runner.accept_handoff(row["ref"], caller)
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=True):
            line, code = self.runner.accept_handoff(row["ref"], caller)
        self.assertEqual(code, 0, line)
        self.assertEqual(peer_message.pending_delivery_recipient(peer_message._read_pending(row["ref"]))["session_id"], "successor")

    def test_a_command_run_outside_its_window_accepts_by_the_window_its_session_is_in(self):
        # OpenCode runs a tool command in its shared service: the caller's seat is no pane there.
        self.assertEqual(self.hand_off("claude", "opencode")[0], 0)
        row, = self._pending_handoffs()
        caller = (self.tidy.Seat("project", "k", harness="opencode"), "opencode", "successor")
        for pane, accepted in ((None, False), ("w1:p7", False), ("w1:p2", True)):
            with self.subTest(pane=pane), mock.patch.object(self.steward, "_proven_pane", return_value=pane):
                if accepted:
                    self.assertEqual(self.runner.accept_handoff(row["ref"], caller)[1], 0)
                else:
                    with self.assertRaisesRegex(ValueError, "handoff-successor-seat-mismatch"):
                        self.runner.accept_handoff(row["ref"], caller)

    def test_a_card_for_a_running_peer_keeps_its_meaning(self):
        self.seat("claude", "codex")
        self._write_source_card("진행 중: 카드", prompt_seq=0)
        with mock.patch.object(self.steward, "_retire_subject_state", return_value="same"), \
                mock.patch.object(self.steward, "hand_over_role") as role:
            code, lines, err = self._run(["handoff", "w1:p2"])
            self.assertEqual((code, self.start_calls), (0, []), (lines, err))
            line, row = self.accept("codex")
        self.assertNotIn("same_seat", row["handoff"])
        self.assertIn("say=이 자리를 이어받았고 앞 창이 저절로 닫히도록 예약했습니다.", line)
        role.assert_called_once()  # it closes the old window too, so the supervision goes with it


class WatchBase(OwnSeatBase):
    """The real ``watch``, ``handoff`` and ``handoff accept``; only the look at the watched window and
    the detached observer process are stand-ins."""

    def setUp(self):
        super().setUp()
        s, self.child = self.steward, {"status": "working", "mark": "t1", "seen": True, "ended": False}
        real_popen, real_ended = s.subprocess.Popen, s._session_ended
        self.over = set()

        def resolve(target, **_kwargs):
            return ({"harness": "codex", "session_id": "child", "pane": "%9"}, None) if self.child["seen"] else (
                None, "target-observation-unavailable")

        def agent(harness, sid, **_kwargs):
            return {"result": {"agent": {
                "agent": harness, "agent_session": {"value": sid}, "pane_id": "%9", "name": "child",
                "agent_status": self.child["status"], "turn_mark": self.child["mark"], "pid": 999999,
                "pid_start": "1", "pid_namespace": "pid:[1]", "cwd": str(self.tmp_root)}}} if self.child["seen"] else None

        def popen(argv, *args, **kwargs):
            return (SimpleNamespace(pid=os.getpid()) if "__watch-run" in argv else real_popen(argv, *args, **kwargs))

        def lifetime(harness, sid, **_kwargs):
            return "ended" if self.child["ended"] and sid == "child" else "live"
        check = mock.patch.object(peer_message, "_steward_check")
        self.check = check.start(); self.addCleanup(check.stop)
        import peer_steward_native
        for patch in (mock.patch.object(s, "_resolve_address_name", resolve), mock.patch.object(s, "native_agent", agent),
                      mock.patch.object(s.subprocess, "Popen", popen), mock.patch.object(s, "end_with_test", lambda p: None),
                      mock.patch.object(peer_steward_native, "native_lifetime", lifetime),
                      base.patch_split(s, "_pid_identity_ok", side_effect=lambda pid, start: isinstance(pid, int)),
                      mock.patch.object(s, "_wake_watch_observer", return_value=True),  # it would signal this process
                      mock.patch.object(s, "_session_ended", lambda h, sid: sid in self.over or real_ended(h, sid)),
                      mock.patch.object(peer_message, "_check_on", return_value=True)):
            patch.start(); self.addCleanup(patch.stop)

    def watch(self, *argv, role=True):
        seat = self.tidy._pane_seat_of("w1:p1").as_dict()
        full = mock.patch.object(peer_message, "grant_steward", return_value={
            "status": "limited", "written": False, "repository": "r", "holders": [], "limit": 1, "reason": None})
        with mock.patch.object(self.steward, "_steward_seat", return_value=seat), contextlib.ExitStack() as stack:
            if not role:  # every supervisor place of the repository is taken: the watch stands without one
                stack.enter_context(full)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(self.steward.main(["watch", *argv]), 0, out.getvalue())

    def arms(self):
        root = self.steward._watch_root()
        return [json.loads(path.read_text()) for path in sorted(root.glob("*.json"))
                if not path.name.startswith(".") and path.name.count(".") == 1]

    def watches(self):
        rows = []
        for arm in self.arms():
            receipt = self.steward._watch_paths(arm["watch_id"]).receipt
            rows.append((arm["steward"]["session_id"], json.loads(receipt.read_text())["state"] if receipt.exists() else "-",
                         arm.get("initial_state"), arm.get("initial_turn")))
        return sorted(rows)

    def told(self):
        """Who a watch notice still goes to, one entry each."""
        rows = [peer_message._read_pending(path.stem) for path in peer_message._pending_dir().glob("*.json")]
        found = [peer_message.pending_delivery_recipient(row) for row in rows
                 if any(str(ref).startswith("peer-watch:") for ref in row.get("refs") or ()) and row["state"] != "received"]
        return sorted(who["session_id"] for who in found if who)

    def hand_off_to_a_second(self):
        """``handoff`` again once the first new window is closed: it opens ``second`` in w1:p3."""
        self.over = {"successor"}
        self.identities["w1:p3"] = dict(self.identities["w1:p2"], session_id="second", pane="w1:p3",
                                        foreground={"pid": 33, "start": "303"})
        self.successor_sid, self.successor_pane = "second", "w1:p3"
        self._advance(1)
        start = self.steward._start_request.side_effect

        def starting(args):  # a runtime just starting leaves the census without an answer
            self.over = set()
            return start(args)
        self.steward._start_request.side_effect = starting
        with mock.patch.object(self.steward, "_proven_pane", return_value=None):
            code, lines, err = self._run(["handoff", "--text", "진행 중: 다시 넘기는 카드"])
        self.assertEqual((code, len(self.start_calls)), (0, 2), (lines, err))

    def runner_pass(self):
        """The runner's look at every armed target: which watches get a result to tell."""
        root = self.steward._watch_root()
        entries = [(arm["watch_id"], arm) for arm in self.arms()]
        self.steward._publish_watch_readiness(self.store, {"watch_root": root, "watches": entries},
                                              read_context=None, incarnation="test")
        found = []
        for watch_id, arm in entries:
            seen = self.steward._read_json(self.steward._watch_paths(watch_id).observation) or {}
            if (seen.get("native_wait") or {}).get("state") == "result":
                found.append((arm["steward"]["session_id"], seen["native_wait"]["agent_state"]))
        return found


class WatchGoesOnTest(WatchBase):

    def test_a_target_that_cannot_be_seen_at_the_acceptance_loses_no_watch(self):
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle")
        self.assertEqual(self.hand_off()[0], 0)
        self.child["seen"] = False
        self.accept()
        self.assertEqual(self.watches(), [("predecessor", "released", "working", "t1"), ("successor", "-", "working", "t1")])

    def test_a_watch_that_cannot_be_written_stays_with_the_predecessor_until_a_replay(self):
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle")
        self.assertEqual(self.hand_off()[0], 0)
        write = self.steward._write_json_atomic

        def full(path, value):
            if (value.get("steward") or {}).get("session_id") == "successor":
                raise OSError("no space")
            return write(path, value)
        with mock.patch.object(self.steward, "_write_json_atomic", side_effect=full), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.accept()
        self.assertEqual(self.watches(), [("predecessor", "-", "working", "t1")])
        row, = self._pending_handoffs()
        for _ in range(2):
            self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
            self.assertEqual(self.watches(), [("predecessor", "released", "working", "t1"), ("successor", "-", "working", "t1")])

    def test_a_watch_of_a_session_without_a_role_goes_on_too(self):
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle", role=False)
        self.assertEqual(self.hand_off()[0], 0)
        self.accept()
        self.assertEqual([row[:2] for row in self.watches()], [("predecessor", "released"), ("successor", "-")])
        self.assertEqual(self.handover.resolved_steward_relations("claude", "successor"), [])

    def test_a_target_confirmed_over_is_told_to_the_successor_once(self):
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle")
        self.assertEqual(self.hand_off()[0], 0)
        self.child.update(seen=False, ended=True)
        _line, row = self.accept()
        self.assertEqual([r[:2] for r in self.watches()], [("predecessor", "released"), ("successor", "session-ended")])
        self.assertEqual(self.told(), ["successor"])
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual((len(self.watches()), self.told()), (2, ["successor"]))

    def test_a_turn_that_ended_just_before_the_acceptance_is_still_told(self):
        self.seat("claude", "claude")
        self.watch("codex:child")
        self.assertEqual(self.hand_off()[0], 0)
        self.child.update(status="idle", mark="t2")  # the runner has not looked yet
        self.accept()
        self.assertEqual(self.runner_pass(), [("successor", "idle")])

    def test_a_result_the_predecessor_has_not_read_goes_to_the_successor_alone(self):
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle")
        self.assertEqual(self.hand_off()[0], 0)
        self.child.update(status="idle", mark="t2")
        arm, = self.arms()
        receipt = {"watch_id": arm["watch_id"], "state": "idle", "agent": arm["agent"], "steward": arm["steward"]}
        self.steward._write_json_atomic(self.steward._watch_paths(arm["watch_id"]).receipt, receipt)
        self.steward._prepare_watch_notice(arm["watch_id"], arm, receipt)
        self.assertEqual(self.told(), ["predecessor"])
        self.accept()
        self.assertEqual((self.told(), self.runner_pass()), ([], [("successor", "idle")]))

    def test_what_a_predecessor_takes_up_after_the_acceptance_stays_its_own(self):
        self.assertEqual(self.hand_off()[0], 0)
        self._advance(1)
        line, row = self.accept()
        self.assertIn("reason=handoff-context-new-input", line)
        self.watch("codex:child", "--until", "idle")
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual([r[:2] for r in self.watches()], [("predecessor", "-")])


class TakenBackTest(WatchBase):
    """The person closes the new window: the old one stays usable, and a later handoff starts over."""

    def retire_pass(self, duty):
        sent, s = [], self.steward
        foreground = duty["intent"]["identity"]["foreground"]
        with mock.patch.object(s, "_retire_subject_state", return_value="live"), \
             mock.patch.object(s, "_pane_readiness", return_value=SimpleNamespace(state="ready", reason="", blockers=())), \
             mock.patch.object(s, "_retire_seat", return_value=None), \
             mock.patch.object(s, "_read_screen", return_value=["an empty box"]), \
             mock.patch.object(s, "_native_trust_reason", return_value=None), \
             mock.patch.object(s, "_screen_ready", return_value=None), \
             mock.patch.object(s, "_tmux_input_refusal", return_value=None), \
             mock.patch.object(s, "_retire_input_arrived", return_value=""), \
             mock.patch.object(s, "_retire_foreground", return_value=foreground), \
             mock.patch.object(s, "_send_retire_keys",
                               side_effect=lambda *args: (sent.append(args[2]) or (1, "stopped-by-the-test", False))), \
             contextlib.redirect_stdout(io.StringIO()):
            s._resume_retire_obligation(duty, self.store)
        return sent, self.store.get(duty["id"])

    def after_accepting(self, *, over, window_gone=False, new="claude"):
        self.assertEqual(self.hand_off(new, new)[0], 0)
        _line, row = self.accept(new, waits="draft")
        self.over = set(over)
        with base.patch_split(self.steward, "_pid_identity_ok", side_effect=lambda pid, start: not (window_gone and pid == 22)):
            return self.retire_pass(self.store.get(row["acceptance"]["retire_id"]))

    def test_an_ended_successor_keeps_the_old_window_and_ends_its_retire(self):
        sent, duty = self.after_accepting(over=["successor"])
        self.assertEqual((sent, duty["state"], duty["observation"]["reason"]), ([], "cancelled", "handoff-successor-ended"))

    def test_a_closed_window_counts_while_the_census_has_no_answer(self):
        sent, duty = self.after_accepting(over=[], window_gone=True)
        self.assertEqual((sent, duty["state"]), ([], "cancelled"))

    def test_a_successor_resumed_in_another_process_types_nothing_into_the_old_window(self):
        with mock.patch("fleet.collectors.steward.session_liveness", return_value="live"):
            sent, duty = self.after_accepting(over=[], window_gone=True)
        self.assertEqual((sent, duty["state"]), ([], "cancelled"))

    def test_a_closed_codex_window_counts_while_the_shared_service_still_holds_its_session(self):
        self.steward._session_ended("codex", "successor")  # puts the census's own folder on the path
        from fleet.collectors import codex, steward as census
        with mock.patch.object(codex, "open_rollout_sessions",
                               return_value={"complete": True, "open": frozenset({"successor"})}):
            self.assertEqual(census.session_liveness("codex", "successor", agents=()), "live")
            sent, duty = self.after_accepting(over=[], window_gone=True, new="codex")
        self.assertEqual((sent, duty["state"], duty["observation"]["reason"]), ([], "cancelled", "handoff-successor-ended"))

    def test_a_successor_not_confirmed_over_changes_nothing(self):
        self.assertEqual(self.after_accepting(over=[])[0], ["w1:p1"])

    def test_a_successor_that_handed_on_itself_has_not_ended(self):
        self.assertEqual(self.hand_off()[0], 0)
        _line, row = self.accept(waits="draft")
        self.handover.record_retire_handover("successor", "claude", "third", "claude", jobs=self.jobs_path,
                                             successor_seat=self.tidy._pane_seat_of("w1:p3"))
        self.over = {"successor"}
        self.assertEqual(self.retire_pass(self.store.get(row["acceptance"]["retire_id"]))[0], ["w1:p1"])

    def test_a_new_handoff_after_an_accepted_one_was_closed_starts_over(self):
        self.start_over(accepted=True)

    def test_a_new_handoff_after_one_closed_before_accepting_starts_over(self):
        self.start_over(accepted=False)

    def start_over(self, accepted):
        meta = self._register_job()
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle")
        self.assertEqual(self.hand_off()[0], 0)
        first = self.accept()[1]["acceptance"]["retire_id"] if accepted else None
        self.over = {"successor"}  # the new window is closed
        # The old window goes on: it starts a route, is given one, and gives one of its own away.
        later, got, gave = self.takes_up("later"), self.takes_up("got", parent="other"), self.takes_up("gave")
        self.assign(got, "other", "predecessor")
        self.assign(gave, "predecessor", "other")
        self.assertEqual(self.holders(meta), ["successor" if accepted else "predecessor"])
        self.assertEqual(sorted(self.keeps_open()), ["registered-process-live"] * 2
                         + ([] if accepted else ["registered-process-unknown"]))
        self.hand_off_to_a_second()
        line, row = self.accept(sid="second", pane="w1:p3")
        self.assertIn("retire=reserved", line)
        self.assertEqual((self.holders(meta, later, got, gave), self.keeps_open()), (["second"] * 3 + ["other"], []))
        self.assertEqual((len(self.handover.resolved_steward_relations("claude", "second")),
                          self.handover.resolved_steward_relations("claude", "predecessor")
                          + self.handover.resolved_steward_relations("claude", "successor")), (1, []))
        self.assertEqual([r[:2] for r in self.watches() if r[1] == "-"], [("second", "-")])
        if first:
            self.assertEqual(self.store.get(first)["state"], "cancelled")
        self.assertEqual(self.store.get(row["acceptance"]["retire_id"])["intent"]["requester"]["session_id"], "second")
        own = self.takes_up("own")
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual(self.holders(meta, later, got, gave, own), ["second"] * 3 + ["other", "predecessor"])
        self._advance(1)
        with mock.patch.object(self.steward, "_proven_pane", return_value="w1:p3"):  # once more, to the same one
            self.assertEqual(self._run(["handoff", "--text", "진행 중: 세 번째 카드"])[0], 0)
        _line, row = self.accept(sid="second", pane="w1:p3")
        self.assertEqual((self.holders(meta, later, got, gave, own), self.keeps_open()),
                         (["second"] * 3 + ["other", "second"], []))
        self.assertFalse(self.handover.lineage_graph().binding_conflicts)
        self.assertEqual([argv[-3:] for argv in self.finish(row)[0]], [["rename", "w1:p3", "backlog"]])


class OpenQuestionTest(TakenBackTest):
    """A question the old window has open through the real ``handoff``: its own until that window has ended (12-23)."""
    locals().update({n: None for n in dir(TakenBackTest) if n.startswith("test_")})

    def ask(self, text="Which one?"):
        import human_wait_state as waits
        seat = self.tidy.session_seat(self.tidy._pane_seat_of("w1:p1"), self.old, "predecessor")
        with mock.patch.object(waits, "_request_producer"):
            asked = waits.register_message(self.old, "predecessor", seat, text, choices=("this", "that"),
                                           sequence=self.tidy.read_prompt_seq(seat), cwd=str(self.tmp_root))
        self.assertTrue(str(waits._questions_path(self.old, "predecessor")).startswith(str(self.tmp_root)))
        return asked

    def holder(self, asked, over=()):
        import human_wait_state as waits
        return waits.message_holder(asked, liveness=lambda _h, sid: "ended" if sid in over else "live")[1]

    def test_a_card_sent_and_then_accepted_moves_it_when_the_window_closes(self):
        self.seat("claude", "claude")
        asked = self.ask()
        self.assertEqual(self.hand_off()[0], 0)
        self.assertEqual(self.holder(asked), "predecessor")                       # not accepted yet
        _line, row = self.accept(waits="draft")
        self.assertEqual([self.holder(q) for q in (asked, self.ask("A later one?"))], ["predecessor"] * 2)
        sent, _duty = self.retire_pass(self.store.get(row["acceptance"]["retire_id"]))
        self.assertEqual((sent, self.keeps_open()), (["w1:p1"], []))              # the question holds nothing open
        self.assertEqual(self.holder(asked, over={"predecessor"}), "successor")

    def test_a_refused_card_leaves_it_with_the_window_that_stays(self):
        self.seat("claude", "claude")
        asked = self.ask()
        refuse = lambda *a, **k: print("prompted=false reason=draft target=w1:p2") or 5  # noqa: E731
        with mock.patch.object(self.steward, "cmd_prompt", side_effect=refuse):
            self.assertEqual(self.hand_off()[0], 5)
        self.assertEqual(self.holder(asked), "predecessor")

    def test_a_handoff_with_no_card_hands_nothing_on(self):
        self.seat("claude", "codex")
        meta, asked = self._register_job(), self.ask()
        code, lines, _err = self._run(["handoff", "w1:p2"])
        self.assertEqual((code, "reason=no-card" in lines[-2], self._pending_handoffs()), (1, True, []), lines)
        self.assertIn("카드는 보내지 않았습니다.", lines[-1])
        self.assertEqual((self.holders(meta), self.holder(asked, over={"predecessor"})), (["predecessor"], "predecessor"))
        self._write_source_card("card", prompt_seq=0)                             # with one, all goes as before
        self.assertEqual(self._run(["handoff", "w1:p2"])[0], 0)
        self.assertEqual(self.holders(meta), ["predecessor"])                     # sent, not accepted yet
        self.accept("codex")
        self.assertEqual(self.holders(meta), ["successor"])

    def test_a_card_not_accepted_leaves_the_question_answerable_through_a_clear_and_a_close(self):
        import human_wait_state as waits
        self.seat("claude", "claude")
        asked = self.ask()
        refuse = lambda *a, **k: print("prompted=false reason=draft target=w1:p2") or 5  # noqa: E731
        for send in (refuse, self._fake_prompt):
            with self.subTest(refused=send is refuse), mock.patch.object(self.steward, "cmd_prompt", side_effect=send):
                self._run(["handoff", "--text", "진행 중: 카드"])
                self.assertEqual(self.holder(asked, over={"predecessor"}), "predecessor",
                                 "nobody took it, also once the old window is closed")
        self.assertEqual(len(self._pending_handoffs()), 1)
        self.tidy._append_ledger_entry(self.tidy._pane_seat_of("w1:p1"), {   # the row a confirmed /clear leaves
            "event": "succession", "source": "tidy-clear", "harness": "claude", "from": "predecessor",
            "sid": "cleared", "ts": time.time()})
        self.assertEqual((waits.message_way(asked), self.holder(asked)),
                         ((("claude", "predecessor"), ("claude", "cleared")), "cleared"))
        self.assertEqual(self.answered(asked), (0, "questions: %s submitted" % asked["id"]))

    def answered(self, asked):
        """The person's own ``hearting run questions answer``, from a shell."""
        import questions
        from fleet import process_identity
        out = io.StringIO()
        with mock.patch("dispatch_parent_completion.interactive_parent_identity", return_value=("", "")), \
             mock.patch.object(self.tidy, "resolve_seat", return_value=None), \
             mock.patch.object(process_identity, "current_launch_context", return_value=None), \
             contextlib.redirect_stdout(out):
            code = questions.main(["answer", asked["id"], "--choice", "1"])
        return code, out.getvalue().strip()


class RouteDesk(routes.Cases):
    """The route files, rows and real ``request --route`` of that command's own fixture, in this one's state."""

    def __init__(self, case):
        self.root, self.jobs, self.harness = case.tmp_root, case.jobs_path, case.old
        self.ids, self.notices, self.liveness, self.alias_ready = {}, [], {}, True
        self.sessions = dict.fromkeys(("predecessor", "successor", "second", "other"), case.old)
        self.caller = "predecessor"
        s = routes.peer_steward
        for target, name, value in (
                (s, "_current_session_identity", lambda: (self.caller, self.harness)),
                (s, "_current_shell_binding", lambda *_a: (None, "")), (s, "_prompt_codex_native_owner", lambda _sid: None),
                (s, "_prompt_codex_owner_conflict", lambda _sid: False), (s, "_schedule_message_obligation", lambda *a, **k: None),
                (s, "_prompt_carrier_note", lambda *a, **k: None), (s, "_record", lambda **k: None),
                (routes.peer_address, "resolve", self._resolve), (routes.peer_message, "peer_alias", lambda _h, sid: f"[{sid}]"),
                (routes.peer_message, "deliver_pending_codex", self._queue),
                (routes.session_notice, "notify", lambda *a, **k: None), (routes.steward_check, "_session_liveness", self._liveness)):
            patch = mock.patch.object(target, name, value)
            patch.start(); case.addCleanup(patch.stop)

    def running(self, name, parent):
        """A route ``parent`` started, really running: this process stands in for its worker."""
        from dispatch_contract import process_start_ticks
        doc, _path = self.route(name, closed=False)
        return self.row("att-" + name, "rt-" + name, doc=doc, parent=parent, status="running",
                        pid=os.getpid(), pid_start=process_start_ticks(os.getpid()))

    def give(self, name, giver, receiver):
        said = self.hand(receiver, "rt-" + name, who=giver)[1]
        assert f"route=rt-{name} holder=[{receiver}]" in said, said


class GivenBackTest(WatchBase):
    """A route the successor gave the old window, directly or through another session, goes on with the next handoff
    like the rest and has one holder. Through the real ``handoff``, ``handoff accept`` and ``request --route``."""

    def given_back(self, harness, *, closed):
        self.assertEqual(self.hand_off(harness, harness)[0], 0)
        self.accept(harness)
        desk = RouteDesk(self)
        back, round_, since = (desk.running(name, parent) for name, parent in (
            ("back", "successor"), ("round", "successor"), ("since", "predecessor")))
        desk.give("back", "successor", "predecessor")
        desk.give("round", "successor", "other"), desk.give("round", "other", "predecessor")
        self.assertEqual(self.holders(back, round_, since), ["predecessor"] * 3)
        if closed:
            self.hand_off_to_a_second()
            heir = ("second", "w1:p3")
        else:
            self._advance(1)
            self.assertEqual(self._run(["handoff", "--text", "진행 중: 다시 넘기는 카드"])[0], 0)
            heir = ("successor", "w1:p2")
        _line, row = self.accept(harness, sid=heir[0], pane=heir[1])
        for _ in range(2):  # and a replay changes nothing
            self.assertEqual((self.holders(back, round_, since), self.keeps_open()), ([heir[0]] * 3, []))
            self.assertFalse(self.handover.lineage_graph().binding_conflicts)
            self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        if closed:  # one the second successor gives back does not stop at the first, which has ended
            late = desk.running("late", "second")
            desk.give("late", "second", "predecessor")
            self._advance(1)
            with mock.patch.object(self.steward, "_proven_pane", return_value="w1:p3"):
                self.assertEqual(self._run(["handoff", "--text", "진행 중: 세 번째 카드"])[0], 0)
            self.accept(harness, sid="second", pane="w1:p3")
            self.assertEqual((self.holders(back, round_, since, late), self.keeps_open()), (["second"] * 4, []))
            self.assertFalse(self.handover.lineage_graph().binding_conflicts)

    def test_a_first_card_to_the_session_that_gave_the_route_takes_it_too(self):
        self.seat("claude", "claude")
        desk = RouteDesk(self)
        back, own = desk.running("back", "successor"), desk.running("own", "predecessor")
        desk.give("back", "successor", "predecessor")
        self._write_source_card("진행 중: 카드", prompt_seq=0)
        self.assertEqual(self._run(["handoff", "w1:p2"])[0], 0)
        self.accept()
        self.assertEqual((self.holders(back, own), self.keeps_open()), (["successor"] * 2, []))
        self.assertFalse(self.handover.lineage_graph().binding_conflicts)


class SupervisorRoleTest(WatchBase):

    def role(self, harness, sid):
        return [{(t.get("harness"), t.get("session_id"), t.get("ts")) for t in row["targets"]}
                for row in self.handover.resolved_steward_relations(harness, sid)]

    def role_goes_on(self, old, new):
        self.seat(old, new)
        self.watch("codex:child", "--until", "idle", "--ref", "r1")
        chosen, = self.role(old, "predecessor")
        self.assertEqual(self.hand_off(old, new)[0], 0)
        self.assertEqual(self.role(old, "predecessor"), [chosen], "the role stays until the successor accepts")
        _line, row = self.accept(new)
        self.assertEqual((self.role(new, "successor"), self.role(old, "predecessor")), ([chosen], []))
        self.assertFalse(peer_message.steward_marker_path(old, "predecessor").exists())
        self.assertIn(mock.call("settle_session", old, "predecessor", reason="handed-over"), self.check.call_args_list)
        self.assertEqual(self.watches(), [("predecessor", "released", "working", "t1"), ("successor", "-", "working", "t1")])
        mine, = [arm for arm in self.arms() if arm["steward"]["session_id"] == "successor"]
        self.assertEqual((mine["until"], mine["refs"], mine["wake"], mine["wake_requested"], mine["steward"]["harness"]),
                         (["idle"], ["r1"], "none", "auto", new))
        self.assertEqual(mine["steward_seat"]["key"], self.tidy._pane_seat_of("w1:p2").key)
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)  # a replay adds nothing
        self.assertEqual((len(self.watches()), self.role(new, "successor")), (2, [chosen]))

    def test_a_role_that_cannot_be_read_keeps_the_acceptance_pending(self):
        self.assertEqual(self.hand_off()[0], 0)
        with mock.patch.object(self.handover, "resolved_steward_relations", side_effect=OSError("busy")), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.accept()
        self.assertEqual(self.store.list(kinds={"retire"}), [])
        self.assertIn("retire=reserved", self.accept()[0])

    def test_starting_ones_own_successor_is_no_supervision(self):
        args = SimpleNamespace(kind="codex", name="codex-predeces", pane="w1:p2", own_seat=True)
        with mock.patch.object(self.steward, "_record") as recorded, \
             mock.patch.object(peer_message, "grant_steward") as granted:
            self.steward._mark_started(args, "successor", "bypass")
        recorded.assert_called_once()
        granted.assert_not_called()


class OpenWindowRoleTest(WatchBase):
    """12-29, the person: "인계할때 감독 관계는 인계 안하니?". A supervisor handed its work to a window already open;
    the old window closed like after any handoff and its supervision was let go with it."""

    def supervises(self, harness, sid, target, pane, ts="2026-12-28T01:36:07Z"):
        seat = self.tidy._pane_seat_of(pane).as_dict()
        self.assertTrue(peer_message.grant_steward(
            harness, sid, target, "watch", ts, "watch", steward_seat=seat)["written"])

    def supervised(self, harness, sid):
        return sorted(entry["session_id"] for row in self.handover.resolved_steward_relations(harness, sid)
                      for entry in row["targets"])

    def hand_to_the_open_window(self, old="claude", new="claude"):
        """``old`` supervises ``child`` (with a watch on it) and the window it then hands to, which has one
        target of its own."""
        self.seat(old, new)
        self.watch("codex:child", "--until", "idle", "--ref", "r1")
        self.supervises(old, "predecessor", {"harness": new, "session_id": "successor", "name": "new"}, "w1:p1")
        self.supervises(new, "successor", {"harness": "codex", "session_id": "its-own", "name": "own"}, "w1:p2")
        with mock.patch.object(self.steward, "_retire_subject_state", return_value="same"):
            code, lines, err = self._run(["handoff", "w1:p2", "--text", "원래 목표: 인계\n진행 중: 카드"])
        self.assertEqual((code, self.start_calls), (0, []), (lines, err))
        self.assertEqual(self.supervised(old, "predecessor"), ["child", "successor"], "not before it is accepted")

    def panel_peers(self, harness):
        """The PEERS line of the window that took over, from the steward records as Fleet reads them."""
        from fleet.explorer.live import session_peers
        import session_shell
        ends = [("1", harness, "successor"), ("2", "codex", "child")]
        sessions = [SimpleNamespace(harness=h, session_id=sid, cwd=str(self.tmp_root), slug=sid, runtime_name=sid)
                    for _tag, h, sid in ends]
        fleet = peer_message._fleet_steward()
        with mock.patch.object(fleet, "_repository_key", return_value="/repo/.git"):  # the two share a repository
            fleet.enrich(sessions, record_supervision=False)
        records = ([{"tag": tag, "harness": h} for tag, h, _sid in ends],
                   {tag: {"session": s, "ids": [s.session_id]} for (tag, _h, _sid), s in zip(ends, sessions)})
        found = session_peers({}, records=records).get(harness + "\0successor")
        return [[m["tag"] for m in group["members"]] for group in
                (session_shell.peer_groups(found, "1", harness) or {}).get("groups", ())]

    def checked(self, harness):
        import steward_check
        with mock.patch.object(steward_check, "register", return_value=None), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(steward_check.cmd_check(harness, "successor"), 0)
        return out.getvalue()

    def goes_to_the_open_window(self, old, new):
        self.hand_to_the_open_window(old, new)
        _line, row = self.accept(new)
        self.assertEqual((self.supervised(new, "successor"), self.supervised(old, "predecessor")),
                         (["child", "its-own"], []))  # it is no target of its own
        self.assertFalse(peer_message.steward_marker_path(old, "predecessor").exists())
        self.assertEqual(self.watches(), [("predecessor", "released", "working", "t1"), ("successor", "-", "working", "t1")])
        self.assertEqual(self.panel_peers(new), [["2"]])
        said = self.checked(new)
        self.assertIn("steward-check role=yes", said)
        self.assertIn("target name=child harness=codex", said)
        self.child.update(status="idle", mark="t2")
        self.assertEqual(self.runner_pass(), [("successor", "idle")])
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)  # a replay adds nothing
        self.assertEqual((len(self.watches()), self.supervised(new, "successor")), (2, ["child", "its-own"]))

    def test_a_handoff_stopped_while_the_watches_move_finishes_it_once(self):
        self.hand_to_the_open_window()
        write = self.steward._write_json_atomic

        def full(path, value):
            if (value.get("steward") or {}).get("session_id") == "successor":
                raise OSError("no space")
            return write(path, value)
        with mock.patch.object(self.steward, "_write_json_atomic", side_effect=full), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.accept()
        self.assertEqual(self.watches(), [("predecessor", "-", "working", "t1")])
        row, = self._pending_handoffs()
        for _ in range(2):
            self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
            self.assertEqual(self.watches(), [("predecessor", "released", "working", "t1"), ("successor", "-", "working", "t1")])
            self.assertEqual((self.supervised("claude", "successor"), self.supervised("claude", "predecessor")),
                             (["child", "its-own"], []))

    def test_a_handoff_stopped_after_the_move_moves_nothing_again(self):
        self.hand_to_the_open_window()
        with mock.patch.object(peer_message, "schedule_acceptance_reply", side_effect=OSError("busy")), \
             self.assertRaises((OSError, ValueError)):
            self.accept()
        self.assertEqual(self.supervised("claude", "successor"), ["child", "its-own"])
        self.watch("codex:child", "--until", "idle")  # the old window, still open, takes up one of its own
        row, = self._pending_handoffs()
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual(self.supervised("claude", "predecessor"), ["child"])

    def takes_up_after(self):
        """The old window, still open, supervises a new target (chosen in the same second as a moved one) and
        watches again."""
        self.supervises("claude", "predecessor", {"harness": "codex", "session_id": "since", "name": "since"},
                        "w1:p1")
        self.watch("codex:child", "--until", "blocked")
        return sorted(entry["session_id"] for row in
                      self.handover.resolved_steward_relations("claude", "predecessor") for entry in row["targets"])

    def open_watches(self):
        return sorted((arm["steward"]["session_id"], arm["until"]) for arm in self.arms()
                      if not self.steward._watch_paths(arm["watch_id"]).receipt.exists())

    def cut_off_then_taken_up(self, stopped, raised):
        """The acceptance stops at ``stopped``, the old window takes something up, and two replays finish it."""
        self.hand_to_the_open_window()
        with stopped, self.assertRaisesRegex(raised, "handoff-role-unsettled|interrupted"):
            self.accept()
        mine = self.takes_up_after()
        row, = self._pending_handoffs()
        for _ in range(2):
            self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual(self.supervised("claude", "successor"), ["child", "its-own"])
        self.assertEqual(self.open_watches(), [("predecessor", ["blocked"]), ("successor", ["idle"])])
        return mine, self.supervised("claude", "predecessor")

    def test_a_handoff_cut_off_before_it_said_it_moved_moves_nothing_taken_up_since(self):
        save = peer_message._save_pending

        def cut(row, *args, **kwargs):
            if (row.get("acceptance") or {}).get("supervision_moved") is True:
                raise OSError("interrupted")
            return save(row, *args, **kwargs)
        mine, kept = self.cut_off_then_taken_up(mock.patch.object(peer_message, "_save_pending", side_effect=cut),
                                                (OSError, ValueError))
        self.assertEqual(kept, mine)
        self.assertIn("since", kept)

    def test_a_handoff_stopped_midway_moves_nothing_taken_up_since(self):
        write = self.steward._write_json_atomic

        def full(path, value):
            if (value.get("steward") or {}).get("session_id") == "successor":
                raise OSError("no space")
            return write(path, value)
        _mine, kept = self.cut_off_then_taken_up(
            mock.patch.object(self.steward, "_write_json_atomic", side_effect=full), ValueError)
        self.assertIn("since", kept)
        self.assertNotIn("its-own", kept)
        self.assertNotIn("successor", kept)  # what did move is no longer the old window's

    def stopped_once_accepted(self):
        """The acceptance is recorded and nothing has moved yet."""
        self.hand_to_the_open_window()
        with mock.patch.object(self.steward, "hand_over_role", side_effect=OSError("busy")), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.accept()

    def replay(self):
        row, = self._pending_handoffs()
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)

    def test_what_is_taken_up_before_anything_moved_stays_with_the_old_window(self):
        self.stopped_once_accepted()
        self.takes_up_after()
        self.replay()
        self.assertEqual(self.supervised("claude", "successor"), ["child", "its-own"])
        self.assertEqual(self.supervised("claude", "predecessor"), ["since"])
        self.assertEqual(self.open_watches(), [("predecessor", ["blocked"]), ("successor", ["idle"])])

    def test_a_target_that_changes_its_id_before_the_move_still_goes(self):
        self.hand_to_the_open_window()
        self.supervises_launch()
        with mock.patch.object(self.steward, "hand_over_role", side_effect=OSError("busy")), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.accept()
        self.assertTrue(peer_message.complete_started_target(  # a launch gets its session ID
            "claude", "predecessor", target_harness="codex", anchor=[4321, "99"], target_session_id="launched"))
        self.tidy._append_ledger_entry(self.tidy._pane_seat_of("w1:p9"), {  # the watched child clears itself
            "event": "succession", "source": "tidy-clear", "harness": "codex", "from": "child", "sid": "child2",
            "ts": time.time()})
        seat = self.tidy._pane_seat_of("w1:p1").as_dict()
        self.assertTrue(peer_message.grant_steward(  # and its supervisor follows it
            "claude", "predecessor", {"harness": "codex", "session_id": "child2", "name": "child"}, "watch",
            "2026-12-29T09:00:00Z", "watch", steward_seat=seat, admit=lambda: ["child"])["written"])
        self.replay()
        self.assertEqual(self.supervised("claude", "successor"), ["child2", "its-own", "launched"])
        self.assertEqual(self.supervised("claude", "predecessor"), [])

    def supervises_launch(self):
        self.supervises("claude", "predecessor", {"harness": "codex", "session_id": None, "name": "launch",
                                                  "pane": "w1:p7",
                                                  "start_process": [4321, "99"]}, "w1:p1")

    def test_a_role_that_cannot_be_read_accepts_nothing_yet(self):
        self.hand_to_the_open_window()
        with mock.patch.object(self.steward, "supervision_scope", side_effect=OSError("busy")), \
             self.assertRaisesRegex(ValueError, "handoff-role-unsettled"):
            self.accept()
        row, = self._pending_handoffs()
        self.assertNotIn("acceptance", row)
        self.assertEqual((self.supervised("claude", "predecessor"), self.supervised("claude", "successor")),
                         (["child", "successor"], ["its-own"]))
        self.accept()
        self.assertEqual((self.supervised("claude", "predecessor"), self.supervised("claude", "successor")),
                         ([], ["child", "its-own"]))

    def test_a_request_moves_no_supervision(self):
        self.seat("claude", "claude")
        self.watch("codex:child", "--until", "idle")
        chosen = self.supervised("claude", "predecessor")

        def carrier(args, *, resolved_recipient=None, on_prepared=None, request=None, **_kwargs):
            _text, ref = peer_message.prepare_peer_message(
                args.text, {"harness": "claude", "session_id": "predecessor"},
                {key: resolved_recipient[key] for key in ("harness", "session_id")},
                defer=True, request=request, transfer_ref=request.get("ref"), refs=args.ref)
            on_prepared(ref)
            print("prompted=true ref=" + ref)
            return 0
        with mock.patch.object(self.steward, "cmd_prompt", side_effect=carrier), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = self.steward.main(["request", "w1:p2", "이 한 조각만 맡아 주세요"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("delivery=delivered", out.getvalue())
        self.assertEqual((self.supervised("claude", "predecessor"), self.supervised("claude", "successor")), (chosen, []))
        self.assertEqual(self.watches(), [("predecessor", "-", "working", "t1")])
        self.assertEqual(self.store.list(kinds={"retire"}), [])


class RunningRoute(without_its_tests(routes.Cases)):
    """A route still running at the handoff reports its completion to the successor, once."""

    def test_the_completion_reaches_the_successor_once(self):
        A, B, h = routes.A, routes.B, self.harness
        doc, _path = self.route("live", closed=False)
        meta = self.row("att-live", "rt-live", doc=doc, status="running")
        routes.handover.record_retire_handover(A, h, B, h, jobs=self.jobs,
                                               successor_seat=routes.st._pane_seat_of("w1:pB"))
        self.assertEqual(self.holder(meta), B)
        self.finish("att-live")
        self.completion(meta)
        self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B)), ([], ["att-live"], []))

    def test_what_a_taken_back_window_took_up_reports_to_the_next_successor_once(self):
        A, B, C, D, h = routes.A, routes.B, routes.C, routes.D, self.harness

        def retire(target, pane, **how):
            return routes.handover.record_retire_handover(A, h, target, h, jobs=self.jobs,
                                                          successor_seat=routes.st._pane_seat_of(pane), **how)
        mine = self.team("mine")
        retire(B, "w1:pB")
        later, got, gave, back = self.team("later"), self.team("got", parent=D), self.team("gave"), self.team("back", parent=B)
        self.hand(A, "rt-got", who=D), self.hand(D, "rt-gave"), self.hand(A, "rt-back", who=B)  # the real ``request --route``
        self.assertEqual([self.holder(meta) for meta in (mine, later, got, gave, back)], [B, A, A, D, A])
        for _ in range(2):  # the acceptance and its replay
            retire(C, "w1:pC", after=(h, B))
        self.assertEqual([self.holder(meta) for meta in (mine, later, got, gave, back)], [C, C, C, D, C])
        self.assertFalse(routes.handover.lineage_graph().binding_conflicts)
        for meta in (mine, later, got, gave, back):
            self.finish(meta["attempt_id"])
            self.completion(meta)
        self.assertEqual([sorted(self.sweep(sid)) for sid in (A, B, C, D, C)],
                         [[], [], ["att-back", "att-got", "att-later", "att-mine"], ["att-gave"], []])


for _old, _new in PAIRS:  # one case each: every one needs its own state root
    setattr(OneCommandTest, f"test_{_old}_hands_its_own_seat_to_{_new}_with_one_command",
            lambda self, old=_old, new=_new: self.one_command(old, new))
for _old, _new in PAIRS:
    setattr(SupervisorRoleTest, f"test_the_role_and_watches_of_{_old}_go_on_in_{_new}",
            lambda self, old=_old, new=_new: self.role_goes_on(old, new))
for _old, _new in PAIRS:
    setattr(OpenWindowRoleTest, f"test_the_role_and_watches_of_{_old}_go_to_an_open_{_new}_window",
            lambda self, old=_old, new=_new: self.goes_to_the_open_window(old, new))
for _harness in ("claude", "codex", "opencode"):
    for _closed in (False, True):
        setattr(GivenBackTest, f"test_a_{_harness}_route_given_back_goes_on_when_the_successor_is_{'closed' if _closed else 'there'}",
                lambda self, harness=_harness, closed=_closed: self.given_back(harness, closed=closed))
    _name = f"RunningRoute{_harness.title()}Test"
    globals()[_name] = type(_name, (RunningRoute, unittest.TestCase), {"harness": _harness})


if __name__ == "__main__":
    unittest.main()
