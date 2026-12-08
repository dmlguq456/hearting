#!/usr/bin/env python3
"""A watch wakes its steward once for each turn its target ends, idle when armed or not (12-08, turn mark).

The 3rd live check (12-07): a target idle when its steward took it worked about four seconds and was idle again, and nothing
reached the steward. With no `until`, the runner pass woke only on an idle/done that differed from the state at arm, and no
native record says `done`, so an idle target that works stays the same `idle`. Asking whether a pass saw `working` would
miss a turn that falls between two passes. Each native record already says which turn it last ran, in the same read that
gives the state (`native_turn`): Claude's status change time, Codex's lifecycle turn id, OpenCode's deciding row. The watch
keeps that mark from its arm, and a pass that reads idle/done under another mark wakes the observer, once. Where a record
carries no mark (an older runtime, a watch armed before this), the rule stays as it was.

The panel's SAVE also tells the target it was taken, and a target that reads that notice at once runs a turn for it (the 3rd
check did). That turn is not the target's work: a notice that goes into the idle target's shell window as a turn of its
own, before any other turn since the arm, is noted on the watch with the window's input epoch (`_deliver_noting_turn`, by
`prompt` at SAVE or by the courier later). An idle a pass reads is taken as that turn's end, the watch's new mark instead
of its one wake, only when it can be nothing else (`_notice_turn_ended`): the target received the notice, no message
handed to it since has started a turn or went by a carrier whose receipt comes only after its turn has started (OpenCode's
plugin, a Codex steer, hook context, a plain-form message typed to OpenCode), and the window took no other input. Otherwise
it wakes (reviews A and r2: one more notice is better than none).

`NativeMarkTest` reads each harness's own record. `RunnerPassTest` arms from the real `native_agent` read and runs the real
runner pass over real records for all three harnesses (a census row is the only stand-in: no Codex or OpenCode process here).
`TurnMarkWatchTest` is the whole path for a Claude target: a real `watch` (the steward's own command, and the panel's SAVE),
its real observer and runner passes, the target's real registry record, and what reaches each steward (`_Panel`'s ends).
`NoticeTurnWatchTest` is the same path with the target's window in a shell too (`TargetShell`), so the panel's notice goes
into it through the real `prompt` and courier.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_PANEL_SPEC = importlib.util.spec_from_file_location(
    "peer_steward_panel_wake_fixture", Path(__file__).resolve().with_name("peer_steward_panel_wake.test.py"))
PANEL = importlib.util.module_from_spec(_PANEL_SPEC)
_PANEL_SPEC.loader.exec_module(PANEL)
FIXTURE, peer_steward = PANEL.FIXTURE, PANEL.peer_steward
import peer_address  # noqa: E402
import session_shell  # noqa: E402
import terminal_surface  # noqa: E402

HARNESSES = ("claude", "codex", "opencode")
QUESTION = ("assistant", {"time": {"created": 2}, "content": [
    {"type": "tool", "name": "question", "state": {"status": "running"}}]})
USER, ENDED, RUN_ENDED = (("user", {"text": "hello"}),
                          ("assistant", {"finish": "stop", "time": {"created": 2, "completed": 3}}),
                          ("idle", {"outcome": "succeeded", "time": {"created": 4}}))


def write_claude(seat, status, at):
    """Claude's own registry record for the seat's process: ``at`` is its status change time (None: a runtime that
    writes none)."""
    record = {"sessionId": seat.sid, "procStart": seat.birth, "status": seat.STATUS.get(status, status)}
    if at is not None:
        record["statusUpdatedAt"] = at
    temporary = seat.path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record), encoding="utf-8")
    os.replace(temporary, seat.path)


class ClaudeTarget:
    """A real process and its registry record, rewritten the way the runtime does: a status change moves its time."""

    harness, sid, blocks, fresh = "claude", "sid-mark", True, ()

    def __init__(self, test, *, marked=True):
        self.seat = FIXTURE._NativeSeat(test, sid=self.sid, pane="w1:p5")
        self.pid, self.marked, self.at, self.status = self.seat.pid, marked, 1_765_000_000_000, None
        self.idle()

    def write(self, status, moved=False):
        if moved or status != self.status:
            self.at += 1000
        self.status = status
        write_claude(self.seat, status, self.at if self.marked else None)

    def idle(self):
        self.write("idle")

    def working(self):
        self.write("working")

    def blocked(self):
        self.write("blocked")

    def unseen(self):
        """A whole turn between two passes: busy, then idle, both written before the next read."""
        self.write("idle", moved=True)

    def mark(self):
        return self.at if self.marked else None


class CodexTarget:
    """A thread's rollout in this test's Codex home: each turn a `task_started` and, once ended, its `task_complete`."""

    harness, sid, blocks, fresh = "codex", "01a1cfd2-25ba-7d01-abfb-69daf6961f99", False, ("no-rollout",)

    def __init__(self, test, *, fresh=None):
        home = test.tmp_root / "codex-home"
        os.environ["CODEX_HOME"] = str(home)
        folder = home / "sessions" / "2026" / "12" / "08"
        folder.mkdir(parents=True, exist_ok=True)
        self.rollout = folder / f"rollout-2026-12-08T00-00-00-{self.sid}.jsonl"
        self.rollout.unlink(missing_ok=True)
        self.pid, self.turns, self.open = os.getpid(), 0, False
        if not fresh:
            self.idle()

    def event(self, kind):
        with self.rollout.open("a") as handle:
            handle.write(json.dumps({"timestamp": "2026-12-08T00:00:00.000Z", "type": "event_msg",
                                     "payload": {"type": kind, "turn_id": f"turn-{self.turns}"}}) + "\n")

    def working(self):
        self.turns, self.open = self.turns + 1, True
        self.event("task_started")

    def idle(self):
        if not self.open:
            self.working()
        self.event("task_complete")
        self.open = False

    def unseen(self):
        self.working()
        self.idle()

    def mark(self):
        return f"turn-{self.turns}" if self.turns else ""


class OpenCodeTarget:
    """OpenCode 2's own session record (its run rows; each run ends with an `idle` row), for the session this process's
    TUI selection record names."""

    harness, sid, blocks, fresh = "opencode", "ses_turnMarkT1", True, ("missing", "empty")

    def __init__(self, test, *, fresh=None):
        import opencode_runtime
        self.pid, self.db = os.getpid(), opencode_runtime.opencode_db_path()
        start = Path(f"/proc/{self.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        folder = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "tui-identity"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{self.pid}-{start}.json").write_text(json.dumps(
            {"schema": "hearting-tui-selection-v1", "sessionID": self.sid, "pid": self.pid, "start": start}))
        self.stored, self.rows = fresh != "missing", []
        self.write() if fresh else self.idle()

    def write(self):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.db.unlink(missing_ok=True)
        con = sqlite3.connect(self.db)
        with con:
            con.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT, time_created INTEGER, "
                        "time_updated INTEGER, parent_id TEXT)")
            con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, "
                        "seq INTEGER, data TEXT, time_created INTEGER, time_updated INTEGER)")
            if self.stored:
                con.execute("INSERT INTO session_v2 VALUES (?, '/w', 1, 1, NULL)", (self.sid,))
            for seq, (kind, data) in enumerate(self.rows, 1):
                con.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (f"msg_{seq}", self.sid, kind, seq, json.dumps(data), seq, seq))
        con.close()

    def add(self, *rows):
        self.stored = True
        self.rows += rows
        self.write()

    def working(self):
        self.add(USER)

    def idle(self):
        self.add(*(() if self.rows and self.rows[-1] == USER else (USER,)), ENDED, RUN_ENDED)

    def blocked(self):
        self.add(USER, QUESTION)

    def unseen(self):
        self.add(USER, ENDED, RUN_ENDED)

    def mark(self):
        return f"msg_{len(self.rows)}" if self.rows else ""


TARGETS = {"claude": ClaudeTarget, "codex": CodexTarget, "opencode": OpenCodeTarget}


class NativeMarkTest(FIXTURE._TmpRootMixin, unittest.TestCase):
    """The mark comes from the one read that gives the state; "" is a record with no turn yet, None one that says none."""

    def read(self, target):
        marks = {}
        return terminal_surface.native_turn(target.harness, target.pid, target.sid, marks), marks["turn"]

    def test_each_record_marks_its_latest_turn(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                target = TARGETS[harness](self)
                first = self.read(target)
                self.assertEqual(first, ("idle", target.mark()))
                target.working()
                self.assertEqual(self.read(target), ("working", target.mark()))
                target.idle()
                self.assertEqual(self.read(target)[0], "idle")
                self.assertNotEqual(self.read(target)[1], first[1])
                again = self.read(target)
                self.assertEqual(self.read(target), again)  # read again with no turn: the same mark
                target.unseen()
                self.assertEqual(self.read(target), ("idle", target.mark()))
                self.assertNotEqual(target.mark(), again[1])

    def test_a_record_with_no_turn_yet_is_an_empty_mark(self):
        for harness in ("codex", "opencode"):
            for fresh in TARGETS[harness].fresh:
                with self.subTest(harness, fresh=fresh):
                    target = TARGETS[harness](self, fresh=fresh)
                    self.assertEqual(self.read(target), ("unknown", ""))
                    target.unseen()
                    self.assertEqual(self.read(target), ("idle", target.mark()))

    def test_a_record_that_cannot_tell_gives_no_mark(self):
        claude = ClaudeTarget(self, marked=False)  # a runtime that writes no status change time
        self.assertEqual(self.read(claude), ("idle", None))
        codex = CodexTarget(self)
        (codex.rollout.parent / f"rollout-2026-12-08T01-00-00-{codex.sid}.jsonl").write_text("")
        self.assertEqual(self.read(codex), ("unknown", None))  # two rollouts for one thread
        opencode = OpenCodeTarget(self)
        with mock.patch("fleet.collectors.opencode.session_of_process", return_value=("ses_other", "opencode-tui-selection")):
            self.assertEqual(self.read(opencode), ("unknown", None))  # the TUI shows another session
        self.assertEqual(terminal_surface._opencode_turn({"state": "unknown"}), ("unknown", None))
        self.assertEqual(terminal_surface._opencode_turn(
            {"state": "observed", "session": {"parent_id": "ses_parent"}, "messages": []}), ("unknown", None))


class RunnerPassTest(FIXTURE._TmpRootMixin, unittest.TestCase):
    """The real runner pass over each harness's real record, armed from the real `native_agent` read as `watch` arms."""

    def setUp(self):
        super().setUp()
        self.root = peer_steward.peer_message.peer_state_root() / "peer-watches"
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = peer_steward.peer_obligations.ObligationStore()
        self.wakes, self.census, self.count = [], [], 0
        # Each target's shell window, as its host answers for it: its input epoch (absent: a window outside a shell).
        self.windows = {}
        ready = SimpleNamespace(state="ready", reason="turn-mark-test")
        for patch in (mock.patch.object(peer_address, "native_sessions", lambda: list(self.census)),
                      mock.patch.object(peer_steward, "_window_epoch", lambda harness, sid: self.windows.get(sid)),
                      mock.patch.object(session_shell, "exact_binding", return_value=(None, "attachment-unavailable")),
                      mock.patch.object(peer_steward, "_pane_readiness", return_value=ready),
                      mock.patch.object(peer_steward, "_wake_watch_observer",
                                        side_effect=lambda arm: self.wakes.append(arm["watch_id"]) or True)):
            patch.start()
            self.addCleanup(patch.stop)

    def target(self, harness, **kwargs):
        for row in peer_steward.peer_message._pending_dir().glob("*.json"):   # each case's messages are its own
            row.unlink()
        target = TARGETS[harness](self, **kwargs)
        self.census[:] = [{"harness": harness, "sid": target.sid, "pid": target.pid,
                           "env": {"HERDR_PANE_ID": "w1:p5"}, "binding": None}]
        self.windows = {target.sid: 0}
        return target

    def arm(self, target, *, before_marks=False):
        """What `watch` records from its read of the target; ``before_marks``: a watch armed before marks existed."""
        agent = peer_steward.native_agent(target.harness, target.sid)["result"]["agent"]
        self.count += 1
        watch_id = "%016x" % self.count
        arm = {"schema_version": peer_steward._WATCH_SCHEMA, "watch_id": watch_id, "target": target.sid,
               "until": [], "server": "default", "observer_protocol": 3,
               "agent": {"harness": target.harness, "session_id": target.sid, "name": agent["name"],
                         "pane": agent["pane_id"], **{key: agent[key] for key in ("pid", "pid_start", "pid_namespace")}},
               "initial_state": agent["agent_status"], "initial_turn": agent["turn_mark"],
               "steward": {"harness": "claude", "session_id": "steward-1"}}
        self.assertEqual(arm["initial_turn"], target.mark())
        if before_marks:
            del arm["initial_turn"]
        peer_steward._write_json_atomic(peer_steward._watch_paths(watch_id, self.root).arm, arm)
        return watch_id, arm

    def passes(self, armed, count=1):
        """``count`` runner passes; returns the observer wakes so far, each one a result its observer turns into the
        receipt (no receipt is written here, so a second result would show as a second wake)."""
        for _ in range(count):
            peer_steward._publish_watch_readiness(self.store, {"watch_root": self.root, "watches": [armed]},
                                                  read_context=None, incarnation="turn-mark")
        return len(self.wakes)

    def result(self, armed):
        return (peer_steward._read_json(peer_steward._watch_paths(armed[0], self.root).observation) or {}).get(
            "native_wait", {}).get("agent_state")

    def test_1_an_idle_target_that_works_once_wakes_its_steward_once(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                self.wakes.clear()
                target = self.target(harness)
                armed = self.arm(target)
                self.assertEqual(armed[1]["initial_state"], "idle")
                self.assertEqual(self.passes(armed, 2), 0)
                target.working()
                self.assertEqual(self.passes(armed), 0)
                target.idle()
                self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))

    def test_2_an_idle_target_with_no_work_never_wakes_its_steward(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                self.wakes.clear()
                armed = self.arm(self.target(harness))
                self.assertEqual(self.passes(armed, 6), 0)
                observation = peer_steward._read_json(peer_steward._watch_paths(armed[0], self.root).observation)
                self.assertEqual((observation["reason"], observation["observed_status"]), ("native-state-no-notice", "idle"))

    def test_3_a_turn_no_pass_saw_working_still_wakes_once(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                self.wakes.clear()
                target = self.target(harness)
                armed = self.arm(target)
                self.passes(armed)
                target.unseen()  # its mark alone moved
                self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))

    def test_4_a_target_with_no_turn_yet_wakes_once_its_first_turn_ends(self):
        # First input not yet given: OpenCode's session not stored yet or stored empty, a Codex thread with no rollout.
        for harness in ("codex", "opencode"):
            for fresh in TARGETS[harness].fresh:
                for seen in (True, False):
                    with self.subTest(harness, fresh=fresh, seen=seen):
                        self.wakes.clear()
                        target = self.target(harness, fresh=fresh)
                        armed = self.arm(target)
                        self.assertEqual((armed[1]["initial_state"], armed[1]["initial_turn"]), ("unknown", ""))
                        self.assertEqual(self.passes(armed, 2), 0)
                        if seen:
                            target.working()
                            self.assertEqual(self.passes(armed), 0)
                            target.idle()
                        else:
                            target.unseen()
                        self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))

    def test_5_armed_mid_turn_wakes_once_and_blocked_as_before(self):
        for harness in HARNESSES:
            with self.subTest(harness, armed="working"):
                self.wakes.clear()
                target = self.target(harness)
                target.working()
                armed = self.arm(target)
                self.assertEqual(self.passes(armed, 2), 0)
                target.idle()
                self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))
            if not TARGETS[harness].blocks:
                continue  # Codex's record has no blocked turn
            for start in ("idle", "working"):
                with self.subTest(harness, armed=start, ends="blocked"):
                    self.wakes.clear()
                    target = self.target(harness)
                    if start == "working":
                        target.working()
                    armed = self.arm(target)
                    target.blocked()
                    self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "blocked"))

    def test_6_without_a_mark_the_rule_stays_as_it_was(self):
        cases = [(harness, {}, True) for harness in HARNESSES] + [("claude", {"marked": False}, False)]
        for harness, kwargs, before_marks in cases:
            with self.subTest(harness, before_marks=before_marks):
                self.wakes.clear()
                target = self.target(harness, **kwargs)
                armed = self.arm(target, before_marks=before_marks)
                target.working()
                self.passes(armed)
                target.idle()
                target.unseen()
                self.assertEqual(self.passes(armed, 3), 0)  # idle as armed: no wake, as before
                target.working()
                armed = self.arm(target, before_marks=before_marks)
                target.idle()
                self.assertEqual(self.passes(armed, 3), 1)  # a change from the state at arm still wakes

    # -- the panel's notice to the target -------------------------------------------------------------------------

    SHELL = {"ok": True, "state": "transport-accepted"}   # its window's shell host typed it in (Claude, OpenCode)
    QUEUE = {"status": "queued", "reason": "native-queue-accepted"}   # Codex's App Server queue took it, thread idle

    def save(self, ref, **fields):
        message = peer_steward.peer_message
        with message.pending_lock(ref):
            message._save_pending(dict(message._read_pending(ref), **fields))

    def message(self, target, body, refs):
        return peer_steward.peer_message.prepare_peer_message(
            body, {"harness": "claude", "session_id": "steward-1"}, {"harness": target.harness, "session_id": target.sid},
            defer=True, refs=refs)[1]

    def hand(self, target, ref, result):
        """``ref`` handed over through `_deliver_noting_turn`, its carrier answering ``result``: typed into the window
        (its epoch moves, receipt as the shell path records it) or taken by Codex's queue."""
        def deliver():
            typed = result is self.SHELL
            if typed and target.sid in self.windows:
                self.windows[target.sid] += 1
            self.save(ref, state="queued", receipt="claude-pty-prompt-submitted" if typed else result.get("reason"))
            return result
        row = peer_steward.peer_message._read_pending(ref)
        return peer_steward._deliver_noting_turn(row, target.harness, target.sid, deliver)

    def notice(self, target, result=None):
        """The steward panel's notice to the target, handed over with ``result`` as its carrier's answer (default: the
        one that puts it in as a turn of its own)."""
        ref = self.message(target, "[감독 지정] steward-1 세션이 이 세션을 맡았습니다(패널에서 지정).", ["steward-panel"])
        self.hand(target, ref, result or (self.QUEUE if target.harness == "codex" else self.SHELL))
        return ref

    # The carrier each harness has whose receipt comes only after the turn it opened or joined has started: OpenCode's
    # plugin sends at the run's end and receives at its next idle pass, a Codex steer joins the running turn and is
    # received at the next prompt, Claude's hook context rides the running turn.
    LATE = {"opencode": ("plugin", "context-api-accepted"), "codex": ("steer", "native-steer-accepted"),
            "claude": ("hook", "hook-context-emitted")}

    def instruct(self, target, late=False, display=False):
        """The steward's first instruction to the target. The courier hands it over (typed into the window, or Codex's
        queue: a turn of its own, received as that turn starts); ``late``: the harness's late-receipt carrier;
        ``display``: sealed in the display form (as to a session whose code reads it)."""
        recipient = {"harness": target.harness, "session_id": target.sid}
        if display:
            peer_steward.peer_message.note_display_ready(recipient)
        ref = self.message(target, "이 일을 해 주세요.", [])
        self.assertEqual(bool(peer_steward.peer_message._read_pending(ref).get("display")), display)
        if late:
            self.save(ref, state="queued", receipt=self.LATE[target.harness][1], actual_message_id="msg_late")
        else:
            self.hand(target, ref, self.QUEUE if target.harness == "codex" else self.SHELL)
        return ref

    def noted(self, armed):
        return peer_steward._read_json(peer_steward._watch_paths(armed[0], self.root).arm).get("turn_notice")

    def notice_in(self, harness, **kwargs):
        self.wakes.clear()
        target = self.target(harness, **kwargs)
        armed = self.arm(target)
        ref = self.notice(target)
        self.assertEqual({key: self.noted(armed)[key] for key in ("ref", "epoch")},
                         {"ref": ref, "epoch": self.windows[target.sid]})
        self.save(ref, state="received")   # the target takes it: its own turn starts
        return target, armed, ref

    def test_8_the_turn_reading_the_panels_notice_is_not_the_one_wake(self):
        cases = [(harness, None) for harness in HARNESSES] + [
            (harness, fresh) for harness in ("codex", "opencode") for fresh in TARGETS[harness].fresh]
        for harness, fresh in cases:
            for seen in (True, False):
                with self.subTest(harness, fresh=fresh, seen=seen):
                    target, armed, ref = self.notice_in(harness, **({"fresh": fresh} if fresh else {}))
                    if seen:
                        target.working()
                        self.assertEqual(self.passes(armed), 0)
                        target.idle()
                    else:
                        target.unseen()
                    self.assertEqual(self.passes(armed, 3), 0)
                    self.assertEqual(self.noted(armed)["mark"], target.mark())
                    target.working() if seen else target.unseen()
                    if seen:
                        self.assertEqual(self.passes(armed), 0)
                        target.idle()
                    self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))

    def test_9_a_notice_that_starts_no_turn_of_its_own_changes_nothing(self):
        held = {"ok": False, "reason": "not-idle-empty", "hold": "draft", "not_started": True}
        cases = [("claude", "work-first", None), ("opencode", "work-first", None), ("codex", "work-first", None),
                 ("claude", "held", held), ("claude", "next-callback", {"ok": False, "reason": "awaiting-native-callback"}),
                 ("codex", "steered", {"status": "queued", "reason": "native-steer-accepted"}),
                 ("codex", "behind-a-turn", {"status": "queued", "reason": "native-queue-behind-active-turn"}),
                 ("claude", "no-shell", None), ("codex", "no-shell", None), ("opencode", "no-shell", None)]
        for harness, case, result in cases:
            with self.subTest(harness, case=case):
                self.wakes.clear()
                target = self.target(harness)
                armed = self.arm(target)
                if case == "work-first":   # its own work ended before the notice went in: that end is the one wake
                    target.unseen()
                if case == "no-shell":   # a window outside a shell: nothing can show that no one typed there
                    self.windows.clear()
                ref = self.notice(target, result)
                self.assertIsNone(self.noted(armed))
                self.save(ref, state="received")   # taken in whatever turn comes next
                target.unseen()
                self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))
                target.unseen()
                self.assertEqual(self.passes(armed, 2), 1)

    def test_10_a_first_turn_that_did_not_take_the_notice_is_the_one_wake(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                self.wakes.clear()
                target = self.target(harness)
                armed = self.arm(target)
                ref = self.notice(target)
                target.unseen()   # the notice not received (yet): that turn was the target's own
                self.assertEqual((self.passes(armed, 3), self.noted(armed)["ref"]), (1, ref))
                self.assertNotIn("mark", self.noted(armed))

    def test_11_work_that_starts_before_a_pass_reads_the_notice_turns_end_is_the_one_wake(self):
        """Review A, RV-A: the notice turn ends and the next turn starts before any pass reads the idle between them.
        That idle is never read, so the end a pass does read cannot be told from the notice turn's: it wakes."""
        for harness in HARNESSES:
            for source in ("person", "steward", "late"):
                with self.subTest(harness, source=source):
                    target, armed, ref = self.notice_in(harness)
                    target.working()
                    self.assertEqual(self.passes(armed), 0)   # a pass reads the notice turn working
                    if source == "late" and harness != "opencode":   # a Codex steer, Claude hook context: joins it
                        self.instruct(target, late=True)
                    target.idle()   # the notice turn ends; no pass reads it
                    if source == "person":   # a key typed in the target's window
                        self.windows[target.sid] += 1
                    elif source == "steward":   # the steward's first instruction, taken as its turn starts
                        self.save(self.instruct(target), state="received")
                    elif harness == "opencode":   # OpenCode's plugin sends it as the run ends (review r2, E)
                        self.instruct(target, late=True)
                    target.working()
                    self.assertEqual(self.passes(armed), 0)   # a pass reads the real work working
                    target.idle()
                    self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))
                    self.assertEqual(self.passes(armed, 6), 1)
                    self.assertNotIn("mark", self.noted(armed))

    def test_12_the_stewards_first_instruction_going_in_in_the_same_pass(self):
        """The courier runs before the readiness read in one runner pass. It hands the target the steward's first
        instruction (held while the target read the notice) as the notice turn ends, so the read that follows sees that
        idle with the instruction already in. Not yet received by a carrier that receives as its turn starts, the
        instruction has started no turn: the idle is the notice turn's, and the instruction's own end is the one wake.
        Read after it was received, the idle wakes. OpenCode receives a typed message as its turn starts only in the
        display form (its plugin reads it then); a plain one it receives after the run, if at all: that read wakes, and
        so does one with OpenCode's plugin having sent it (review r2, E)."""
        cases = [(harness, "courier", read) for harness in HARNESSES for read in ("before-it-starts", "after-it-starts")]
        cases += [("opencode", "display", "before-it-starts"), ("opencode", "plugin", "before-it-starts")]
        for harness, carrier, read in cases:
            with self.subTest(harness, carrier=carrier, read=read):
                target, armed, ref = self.notice_in(harness)
                target.working()
                self.assertEqual(self.passes(armed), 0)
                target.idle()
                instruction = self.instruct(target, late=carrier == "plugin", display=carrier == "display")
                told = carrier == "display" or harness != "opencode" or read == "after-it-starts"
                if read == "before-it-starts":
                    self.assertEqual(self.passes(armed), 0 if told else 1)
                    if told:
                        self.assertEqual(self.noted(armed)["mark"], target.mark())
                self.save(instruction, state="received")
                target.working()
                self.passes(armed)
                target.idle()
                self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))

    def test_16_a_message_received_late_is_never_read_as_not_started(self):
        """Review r2: a message handed to the target after the notice by a carrier whose receipt comes only after its
        turn has started (OpenCode's plugin, a Codex steer, Claude's hook context) cannot show that it has not started
        a turn. Whatever idle a pass reads next wakes, and the receipt that comes later wakes nothing more (r2, D and E)."""
        for harness in HARNESSES:
            for shape in ("joins-the-notice-turn", "a-turn-of-its-own"):
                with self.subTest(harness, shape=shape):
                    target, armed, ref = self.notice_in(harness)
                    target.working()
                    self.assertEqual(self.passes(armed), 0)   # the notice turn, read working
                    if shape == "joins-the-notice-turn":   # steered into it, or riding it as hook context
                        instruction = self.instruct(target, late=True)
                        target.idle()   # the turn ends after doing the instruction too
                    else:   # sent as the notice turn ends; its own turn runs before any pass reads that idle
                        target.idle()
                        instruction = self.instruct(target, late=True)
                        target.working()
                        self.assertEqual(self.passes(armed), 0)
                        target.idle()
                    self.assertEqual((self.passes(armed, 3), self.result(armed)), (1, "idle"))
                    self.save(instruction, state="received")   # its receipt, later
                    self.assertEqual(self.passes(armed, 3), 1)
                    self.assertNotIn("mark", self.noted(armed))

    def test_13_a_watch_with_until_keeps_mains_rule(self):
        """Review A, RV-C: `--until blocked` armed on an idle target ends at blocked, not at an ordinary turn."""
        for harness in ("claude", "opencode"):
            with self.subTest(harness):
                self.wakes.clear()
                target = self.target(harness)
                watch_id, arm = self.arm(target)
                arm["until"] = ["blocked"]
                peer_steward._write_json_atomic(peer_steward._watch_paths(watch_id, self.root).arm, arm)
                target.working()
                self.passes((watch_id, arm))
                target.idle()
                self.assertEqual(self.passes((watch_id, arm), 3), 0)
                target.blocked()
                self.assertEqual((self.passes((watch_id, arm), 2), self.result((watch_id, arm))), (1, "blocked"))

    def test_14_an_unread_record_never_stops_the_pass_or_the_message(self):
        """Review B: a notice row that cannot be read is not received (the end wakes, the pass goes on); a target that
        cannot be read leaves the notice unnoted and the message still goes."""
        target, armed, ref = self.notice_in("claude")
        target.unseen()
        with mock.patch.object(peer_steward.peer_message, "_pending_dir", side_effect=ValueError("parent-symlink")):
            self.assertEqual(self.passes(armed, 2), 1)
        target = self.target("codex")
        armed = self.arm(target)
        ref = self.message(target, "notice", ["steward-panel"])
        sent = []
        with mock.patch.object(peer_steward, "native_agent", side_effect=RuntimeError("census")):
            result = peer_steward._deliver_noting_turn(peer_steward.peer_message._read_pending(ref), "codex", target.sid,
                                                       lambda: sent.append(ref) or self.QUEUE)
        self.assertEqual((sent, result, self.noted(armed)), ([ref], self.QUEUE, None))

    def test_15_the_note_goes_on_the_arm_as_it_is_now_and_never_on_a_settled_one(self):
        """Review A and B: the note is merged into the arm read again under its claim lock, so a field written meanwhile
        (a restarted observer's) stays; a watch that has its receipt gets no note."""
        target = self.target("claude")
        watch_id, stale = self.arm(target)
        paths = peer_steward._watch_paths(watch_id, self.root)
        peer_steward._write_json_atomic(paths.arm, dict(stale, watcher={"pid": 7, "pid_start": "1"}, observer_generation=2))
        peer_steward._merge_arm(paths, stale, lambda current: dict(current, turn_notice={"ref": "r"}))
        arm = peer_steward._read_json(paths.arm)
        self.assertEqual((arm["watcher"], arm["observer_generation"], arm["turn_notice"]),
                         ({"pid": 7, "pid_start": "1"}, 2, {"ref": "r"}))
        peer_steward._write_json_atomic(paths.receipt, {"state": "idle"})
        peer_steward._merge_arm(paths, stale, lambda current: dict(current, turn_notice={"ref": "later"}))
        self.assertEqual(peer_steward._read_json(paths.arm)["turn_notice"], {"ref": "r"})


class _Marked(PANEL._Panel):
    """The panel's world with the target's record written as Claude writes it, status change time and all. The fixture's
    commands leave that record alone (its `held` mode made the target work at every call): each test drives it."""

    def setUp(self):
        super().setUp()
        self.at, self.status = 1_765_000_000_000, None
        self.write("idle")
        self.passed = 0

    def _env(self, mode="idle", session_id="steward-1", with_herdr=True):
        with mock.patch.object(self.seat, "set", lambda status: None):
            return super()._env(mode, session_id, with_herdr)

    def write(self, status, moved=False):
        if moved or status != self.status:
            self.at += 1000
        self.status = status
        write_claude(self.seat, status, self.at)

    def passes(self, watch_id, count=1):
        """``count`` real runner passes over this watch, then the shared runner's own (it carries what follows)."""
        for _ in range(count):
            self.passed += 1
            peer_steward._publish_watch_readiness(
                peer_steward.peer_obligations.ObligationStore(),
                {"watch_root": self.watch_root, "watches": [(watch_id, self.arm(watch_id))]},
                read_context=None, incarnation="turn-mark-%d" % self.passed)
        self._wake_runner()

    def turn(self, watch_id, *, seen=True):
        """The target runs one turn and is idle again; ``seen=False``: no pass reads it working."""
        if seen:
            self.write("working")
            deadline = time.monotonic() + 10
            # Another writer (the observer starting, the shared runner's own pass) can land its older reading after this
            # pass's: pass again until a pass's reading of the work stands.
            while self.passes(watch_id) or self.observed(watch_id) != "working":
                self.assertLess(time.monotonic(), deadline, "no pass read the target working")
        self.write("idle", moved=not seen)
        self.passes(watch_id)

    def observed(self, watch_id):
        return (peer_steward._read_json(self.watch_root / f"{watch_id}.observation.json") or {}).get("observed_status")

    def receipts(self):
        return sorted(path.name.split(".")[0] for path in self.watch_root.glob("*.receipt.json"))

    def armed(self, path, harness):
        """One watch on the idle target, by the steward's own command or the panel's SAVE."""
        if path == "panel":
            return None, self.panel_watch(harness)
        return self.watch(harness)


class TurnMarkWatchTest(_Marked, unittest.TestCase):
    def test_1_an_idle_target_that_works_once_reaches_its_steward_once_by_one_carrier(self):
        # (path, steward) -> the one carrier: the courier's duty, Claude's hook, or OpenCode's plugin sweep.
        for path, harness in (("panel", "claude"), ("panel", "codex"), ("panel", "opencode"),
                              ("cli", "claude"), ("cli", "codex"), ("cli", "opencode")):
            with self.subTest(path, steward=harness):
                before = self.receipts()
                out, watch_id = self.armed(path, harness)
                arm = self.arm(watch_id)
                self.assertEqual((arm["initial_state"], arm["initial_turn"]), ("idle", self.at))
                started = self.hook(out) if (path, harness) == ("cli", "claude") else None
                self._wait_for_lock(watch_id)
                self.passes(watch_id, 2)
                self.assertEqual(self.receipts(), before)
                self.turn(watch_id)
                self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
                self._wait_for_watcher_exit(watch_id)
                self.passes(watch_id, 2)
                self.assertEqual(self.receipts(), sorted(before + [watch_id]))
                swept = [row["watch_id"] for row in self.undelivered(harness)]
                if started:
                    code, _stdout, stderr = self.hook_result(started)
                    self.assertEqual(code, 2, stderr)
                    self.assertIn(f"watch_id={watch_id} state=idle", stderr)
                    self.assertEqual((self.duties(watch_id), swept), ([], []))
                elif (path, harness) == ("cli", "opencode"):
                    self.assertEqual((self.duties(watch_id), swept), ([], [watch_id]))
                else:
                    self.assertEqual((len(self.duties(watch_id)), swept), (1, []))

    def test_2_an_idle_target_with_no_work_never_reaches_its_steward(self):
        for path in ("panel", "cli"):
            with self.subTest(path):
                before = self.receipts()
                watch_id = self.armed(path, "claude")[1]
                self._wait_for_lock(watch_id)
                self.passes(watch_id, 5)
                time.sleep(0.5)  # the shared runner's own passes too
                # No pass wrote a result (the observation's last reading may be the observer's own start, review B).
                observation = peer_steward._read_json(self.watch_root / f"{watch_id}.observation.json") or {}
                self.assertNotEqual((observation.get("native_wait") or {}).get("state"), "result")
                self.assertEqual(self.receipts(), before)
                self.assertTrue(peer_steward._lock_held(self.watch_root / f"{watch_id}.lock"))  # still watching
                self.assertEqual(self.duties(watch_id), [])

    def test_3_a_turn_no_pass_saw_working_reaches_its_steward_once(self):
        for path in ("panel", "cli"):
            with self.subTest(path):
                before = self.receipts()
                watch_id = self.armed(path, "codex")[1]
                self._wait_for_lock(watch_id)
                self.passes(watch_id)
                self.turn(watch_id, seen=False)
                self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
                self._wait_for_watcher_exit(watch_id)
                self.assertEqual((self.receipts(), len(self.duties(watch_id))), (sorted(before + [watch_id]), 1))

    def test_5_a_watch_armed_mid_turn_reaches_its_steward_once(self):
        self.write("working")
        before = self.receipts()
        watch_id = self.panel_watch("claude")
        self.assertEqual(self.arm(watch_id)["initial_state"], "working")
        self._wait_for_lock(watch_id)
        self.passes(watch_id, 2)
        self.write("idle")
        self.passes(watch_id, 3)
        self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
        self._wait_for_watcher_exit(watch_id)
        self.passes(watch_id, 2)
        self.assertEqual((self.receipts(), len(self.duties(watch_id))), (sorted(before + [watch_id]), 1))


REAL_BINDING, REAL_CONTROL = session_shell.exact_binding, session_shell.control


class TargetHost:
    """The target's shell window as its host answers for it. This test process is that host (the target's process is its
    child) and serves the window's socket, so every process -- the shared runner too -- reads the same window: its input
    epoch, its hold, whether it is idle, and a message typed in (`inject`, as the host does it)."""

    def __init__(self, test, seat, state):
        self.seat, self.state, self.epoch, self.hold, self.injected = seat, state, 0, "", []
        folder = tempfile.mkdtemp(prefix="th", dir="/tmp")   # short: a socket path has 107 bytes
        test.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "h.sock")
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(path)
        os.chmod(path, 0o600)
        self.server.listen(16)
        test.addCleanup(self.server.close)
        me, native = session_shell.process(os.getpid()), session_shell.process(seat.pid)
        binding = {"schema": session_shell.SCHEMA, "harness": "claude", "sid": seat.sid, "incarnation": "b" * 32,
                   "socket": path, "host_pid": me["pid"], "host_start": me["start"], "native_pid": native["pid"],
                   "native_start": native["start"]}
        file = session_shell.binding_path("claude", me["pid"])
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(binding))
        file.chmod(0o600)
        test.addCleanup(file.unlink, True)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                connection, _address = self.server.accept()
            except OSError:
                return
            with connection:
                request = json.loads(connection.makefile("rb").readline())
                identity = {key: request.get(key) for key in ("harness", "sid", "incarnation", "host_pid", "host_start",
                                                              "native_pid", "native_start")}
                connection.sendall((json.dumps({**self.answer(request), **identity}) + "\n").encode())

    def answer(self, request):
        idle = self.state() == "idle"
        if request["op"] == "status":
            return {"ok": True, "state": "idle" if idle else "working", "empty": not self.hold, "hold": self.hold,
                    "epoch": self.epoch}
        if request["op"] == "inject" and idle and not self.hold and request.get("epoch") == self.epoch:
            message = peer_steward.peer_message
            row = message._read_pending(request["ref"])
            begun = message.begin_pending_write(row, recipient={"harness": "claude", "session_id": self.seat.sid},
                                                receipt="session-shell-inflight", claimant=request["claim"])
            self.epoch += 1
            self.injected.append((request["ref"], message.pasted_text(row)))
            return {"ok": begun is not None, "state": "transport-accepted"}
        return {"ok": False, "reason": "not-idle-empty", "not_started": True}


class TargetShell(PANEL.Shell):
    """`_Panel`'s recorded ends for each steward window; the target's window is its real host (`TargetHost`)."""

    def __init__(self, sid):
        super().__init__()
        self.sid = sid

    def binding(self, harness, sid):
        return REAL_BINDING(harness, sid) if (harness, sid) == ("claude", self.sid) else super().binding(harness, sid)

    def control(self, binding, operation, **fields):
        if binding.get("sid") == self.sid:
            return REAL_CONTROL(binding, operation, **fields)
        return super().control(binding, operation, **fields)


class NoticeTurnWatchTest(_Marked, unittest.TestCase):
    """The panel's SAVE, then the target reads its notice (a turn), then the target's own work: the steward hears once, at
    the end of that work. Each branch, and what an idle a pass reads can and cannot be told to end."""

    def setUp(self):
        super().setUp()
        self.ends = TargetShell(self.seat.sid)
        self.host = TargetHost(self, self.seat, lambda: self.status)
        self.target = {"harness": "claude", "session_id": self.seat.sid}

    def told(self):
        """The panel's latest notice to the target (its row)."""
        return max((row for row in peer_steward.peer_message._pending_rows(recipient=self.target)
                    if "steward-panel" in (row.get("refs") or ())), key=lambda row: row.get("created") or 0)

    def release(self, steward):
        """The steward lets the target go from its panel, so its next SAVE takes it again (and tells it again)."""
        self.panel(steward, {"step": "save", "changes": [{"harness": "claude", "sid": self.seat.sid, "want": False}]})

    def take(self, ref):
        """The target's window took the message and the target receives it as its turn starts (the native callback)."""
        (text,) = [text for injected, text in self.host.injected if injected == ref]
        peer_steward.peer_message.receive_peer_message(text, self.target)
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "received")

    def hand_over(self, ref):
        """The courier's pass over a held message (the window idle and empty by now). The shared runner's courier may
        have put it in already; either way it is in when this returns."""
        self.run_duty(peer_steward.peer_obligations.ObligationStore().get("message-" + ref))
        deadline = time.monotonic() + 10
        while peer_steward.peer_message._read_pending(ref)["state"] == "pending" or not any(
                injected == ref for injected, _text in self.host.injected):
            self.assertLess(time.monotonic(), deadline, "the message never went in")
            time.sleep(0.05)

    def noted(self, watch_id, seconds=10):
        """The arm's note of the notice, once one is written (its hand-over may be the shared runner's)."""
        deadline = time.monotonic() + seconds
        while "turn_notice" not in self.arm(watch_id):
            self.assertLess(time.monotonic(), deadline, "the notice was never noted on the watch")
            time.sleep(0.05)
        return self.arm(watch_id)["turn_notice"]

    def instruct(self):
        """The steward's first instruction to the target, its own `prompt` command (held while the target works)."""
        out = subprocess.run([sys.executable, str(PANEL._HERE / "peer-steward.py"), "prompt", "claude:" + self.seat.sid,
                              "이 일을 해 주세요."], capture_output=True, text=True, env=self.steward_env("claude"),
                             timeout=60).stdout
        return out.split(" ref=", 1)[1].split()[0]

    def settled_once(self, watch_id, before, steward="claude"):
        self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
        self._wait_for_watcher_exit(watch_id)
        self.passes(watch_id, 2)
        self.assertEqual((self.receipts(), len(self.duties(watch_id)), self.undelivered(steward)),
                         (sorted(before + [watch_id]), 1, []))

    def quiet(self, watch_id, before):
        """The turn just ended is taken as the notice's: no result for the observer (the pass writes one before it
        wakes it), its end the watch's new mark, the watch still open."""
        observation = peer_steward._read_json(self.watch_root / f"{watch_id}.observation.json")
        self.assertNotEqual((observation.get("native_wait") or {}).get("state"), "result")
        self.assertEqual(self.arm(watch_id)["turn_notice"]["mark"], self.at)
        time.sleep(0.5)   # the shared runner's own passes too
        self.assertEqual(self.receipts(), before)
        self.assertTrue(peer_steward._lock_held(self.watch_root / f"{watch_id}.lock"))   # still watching

    def test_8_the_notice_turn_sends_nothing_and_the_work_after_it_sends_one(self):
        for steward in HARNESSES:
            for seen in (True, False):
                with self.subTest(steward=steward, seen=seen):
                    before = self.receipts()
                    watch_id = self.panel_watch(steward)
                    ref = self.told()["ref"]
                    self.assertEqual({key: self.noted(watch_id)[key] for key in ("ref", "epoch")},
                                     {"ref": ref, "epoch": self.host.epoch})   # typed in at SAVE
                    self._wait_for_lock(watch_id)
                    self.passes(watch_id, 2)
                    self.take(ref)
                    self.turn(watch_id, seen=seen)   # the target reads the notice
                    self.passes(watch_id, 2)
                    self.quiet(watch_id, before)
                    self.turn(watch_id, seen=seen)   # its own work
                    self.settled_once(watch_id, before, steward)
                    self.release(steward)

    def test_8a_work_that_ends_before_the_notice_goes_in_is_the_one_wake(self):
        # A person's draft in the target window holds the notice; the person sends it: the target's own work.
        self.host.hold = "draft"
        before = self.receipts()
        watch_id = self.panel_watch("claude")
        ref = self.told()["ref"]
        self.assertNotIn("turn_notice", self.arm(watch_id))
        self._wait_for_lock(watch_id)
        self.write("working")
        self.host.hold, self.host.epoch = "", self.host.epoch + 1
        self.passes(watch_id)
        self.write("idle")
        self.passes(watch_id)
        self.settled_once(watch_id, before)
        self.hand_over(ref)   # now it goes in, and the target reads it: the watch has ended
        self.take(ref)
        for status in ("working", "idle"):
            self.write(status)
            self.passes(watch_id)
        self.assertNotIn("turn_notice", self.arm(watch_id))
        self.assertEqual((self.receipts(), len(self.duties(watch_id))), (sorted(before + [watch_id]), 1))

    def test_8b_a_notice_held_then_taken_with_no_turn_between_is_still_not_the_wake(self):
        self.host.hold = "draft"   # the person clears the draft instead of sending it
        before = self.receipts()
        watch_id = self.panel_watch("claude")
        ref = self.told()["ref"]
        self._wait_for_lock(watch_id)
        self.passes(watch_id)
        self.host.hold, self.host.epoch = "", self.host.epoch + 3
        self.hand_over(ref)
        self.assertEqual({key: self.noted(watch_id)[key] for key in ("ref", "epoch")}, {"ref": ref, "epoch": self.host.epoch})
        self.take(ref)
        self.turn(watch_id)
        self.quiet(watch_id, before)
        self.turn(watch_id)
        self.settled_once(watch_id, before)

    def test_8c_a_notice_that_never_goes_in_leaves_the_first_work_as_the_wake(self):
        self.host.hold = "form"
        before = self.receipts()
        watch_id = self.panel_watch("claude")
        self._wait_for_lock(watch_id)
        self.run_duty(peer_steward.peer_obligations.ObligationStore().get("message-" + self.told()["ref"]))
        self.assertEqual(self.told()["state"], "pending")   # still held
        self.turn(watch_id, seen=False)
        self.settled_once(watch_id, before)

    def test_8d_a_person_typing_while_the_target_reads_the_notice(self):
        """The person types while the target reads the notice, and that input runs right after. Nothing the runner reads
        tells which turn an idle ends once the window took other input, so the first idle a pass reads wakes: at the
        notice turn's end when a pass reads the idle between the two, at the person's work's end when none does."""
        for between in (True, False):
            with self.subTest(between=between):
                before = self.receipts()
                watch_id = self.panel_watch("claude")
                ref = self.told()["ref"]
                self._wait_for_lock(watch_id)
                self.take(ref)
                self.write("working")
                self.passes(watch_id)
                self.host.epoch += 2   # the person's keys
                self.write("idle")
                if between:
                    self.passes(watch_id)
                    self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
                self.write("working")   # the person's input
                self.passes(watch_id)
                self.write("idle")
                self.passes(watch_id, 2)
                self.settled_once(watch_id, before)
                self.assertNotIn("mark", self.arm(watch_id)["turn_notice"])   # no idle was taken as the notice's
                self.release("claude")

    def test_8e_a_direct_watch_has_no_notice_turn(self):
        before = self.receipts()
        _out, watch_id = self.watch("codex")
        self.assertNotIn("turn_notice", self.arm(watch_id))
        self._wait_for_lock(watch_id)
        self.turn(watch_id)
        self.settled_once(watch_id, before, "codex")

    def test_8f_the_stewards_first_instruction_going_in_as_the_notice_turn_ends(self):
        """Review A: the steward's first instruction, held while the target reads the notice, goes in the moment that turn
        ends, ahead of the pass that reads its idle. Not yet received, it has started no turn: that idle is the notice
        turn's, and the instruction's own end is the one wake."""
        before = self.receipts()
        watch_id = self.panel_watch("claude")
        ref = self.told()["ref"]
        self._wait_for_lock(watch_id)
        self.take(ref)
        self.write("working")
        self.passes(watch_id)
        instruction = self.instruct()
        self.assertEqual(peer_steward.peer_message._read_pending(instruction)["state"], "pending")   # the target works
        self.write("idle")
        self.hand_over(instruction)   # the courier, ahead of the readiness read
        self.passes(watch_id)
        self.quiet(watch_id, before)
        self.take(instruction)
        self.turn(watch_id)   # the instruction's work
        self.settled_once(watch_id, before)


if __name__ == "__main__":
    unittest.main()
