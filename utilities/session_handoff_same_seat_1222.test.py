#!/usr/bin/env python3
"""One ``handoff`` hands a session's own seat on: same cell, name, role and routes, then its window closes.

The person asked for this on 12-22 (and in October): "인계" means passing the place on and closing the
old window. Built on the supervised-handoff fixture (synthetic windows, no Herdr, no model); the real
CLIs in a private Herdr are the task's own end-to-end run.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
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

    def accept(self, new="claude", *, waits=""):
        row, = self._pending_handoffs()
        with mock.patch.object(self.steward, "retire_waits_on", return_value=waits):
            line, code = self.runner.accept_handoff(row["ref"], (self.tidy._pane_seat_of("w1:p2"), new, "successor"))
        self.assertEqual(code, 0, line)
        return line, peer_message._read_pending(row["ref"])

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
        with mock.patch.object(self.steward, "hand_over_role") as role:
            code, lines, err = self._run(["handoff", "w1:p2"])
            self.assertEqual((code, self.start_calls), (0, []), (lines, err))
            line, row = self.accept("codex")
        self.assertNotIn("same_seat", row["handoff"])
        self.assertNotIn("say=", line)
        role.assert_not_called()


class SupervisorRoleTest(OwnSeatBase):

    def role(self, harness, sid):
        return [{(t.get("harness"), t.get("session_id"), t.get("ts")) for t in row["targets"]}
                for row in self.handover.resolved_steward_relations(harness, sid)]

    def role_goes_on(self, old, new, seated=True):
        seat = self.tidy._pane_seat_of("w1:p1").as_dict() if seated else None
        with mock.patch.object(peer_message, "_check_on", return_value=True), \
             mock.patch.object(peer_message, "_steward_check") as check, \
             mock.patch.object(self.steward, "cmd_watch", return_value=0) as armed:
            for to in ({"harness": "codex", "session_id": "child"}, {"harness": new, "session_id": "successor"}):
                self.assertTrue(peer_message.grant_steward(old, "predecessor", to, "watch", TS, source="watch",
                                                           steward_seat=seat)["written"])
            root = self.steward._watch_root(); root.mkdir(parents=True, exist_ok=True)
            for watch_id, sid in (("a" * 16, "child"), ("b" * 16, "successor")):
                self.steward._watch_paths(watch_id, root).arm.write_text(json.dumps({
                    "schema_version": 1, "watch_id": watch_id, "target": sid, "server": "default", "armed_ts": TS,
                    "refs": ["r1"], "until": ["idle"], "timeout": 60, "wake": "hook", "wake_requested": "auto",
                    "steward": {"harness": old, "session_id": "predecessor", "project": "p"},
                    "agent": {"harness": "codex" if sid == "child" else new, "session_id": sid, "name": sid, "pane": "%9"}}))
            self.assertEqual(self.hand_off(old, new)[0], 0)
            self.assertEqual(len(self.role(old, "predecessor")), 1, "the role stays until the successor accepts")
            _line, row = self.accept(new)
            # The successor is no target of its own; the child keeps the time it was chosen.
            self.assertEqual(self.role(new, "successor"), [{("codex", "child", TS)}])
            self.assertEqual(self.role(old, "predecessor"), [])
            self.assertFalse(peer_message.steward_marker_path(old, "predecessor").exists())
            if seated:  # a seatless role's own check ends at its next due look instead
                self.assertIn(mock.call("settle_session", old, "predecessor", reason="handed-over"), check.call_args_list)
            follow, = [call.args[0] for call in armed.call_args_list]
            self.assertEqual((follow.target, follow.until, follow.ref, follow.wake, follow.wake_requested, follow.steward_identity),
                             ("codex:child", ["idle"], ["r1"], "none", "auto", ("successor", new, "p")))
            self.assertEqual(follow.steward_seat["key"], self.tidy._pane_seat_of("w1:p2").key)
            for watch_id in ("a" * 16, "b" * 16):
                paths = self.steward._watch_paths(watch_id, root)
                self.assertEqual(json.loads(paths.receipt.read_text())["state"], "released")
            # A replayed acceptance finds nothing left to carry and arms no second watch.
            self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
            self.assertEqual((armed.call_count, self.role(new, "successor")), (1, [{("codex", "child", TS)}]))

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


for _old, _new in PAIRS:  # one case each: every one needs its own state root
    setattr(OneCommandTest, f"test_{_old}_hands_its_own_seat_to_{_new}_with_one_command",
            lambda self, old=_old, new=_new: self.one_command(old, new))
for _old, _new, _seated in (("claude", "claude", True), ("codex", "claude", True), ("claude", "opencode", False)):
    setattr(SupervisorRoleTest, f"test_the_role_and_watches_of_{_old}_go_on_in_{_new}",
            lambda self, old=_old, new=_new, seated=_seated: self.role_goes_on(old, new, seated))
for _harness in ("claude", "codex", "opencode"):
    _name = f"RunningRoute{_harness.title()}Test"
    globals()[_name] = type(_name, (RunningRoute, unittest.TestCase), {"harness": _harness})


if __name__ == "__main__":
    unittest.main()
