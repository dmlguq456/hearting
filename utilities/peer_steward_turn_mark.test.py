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
check did). Telling that turn from work failed review three times (a turn started by something the runner cannot see is
swallowed), so no rule tries (the user's choice, 12-08): a watch the panel arms notices twice -- when the target first
rests, most often after reading that notice, and when its next work ends (its observer arms it once more then,
`_follow_successor` with `again`). A watch the steward arms itself notices once.

`NativeMarkTest` reads each harness's own record. `RunnerPassTest` arms from the real `native_agent` read and runs the real
runner pass over real records for all three harnesses (a census row is the only stand-in: no Codex or OpenCode process here).
`TurnMarkWatchTest` is the whole path for a Claude target: a real `watch` (the steward's own command, and the panel's SAVE),
its real observer and runner passes, the target's real registry record, and what reaches each steward (`_Panel`'s ends).
`TwiceWatchTest` is the same path with the target's window in a shell too (`TargetHost`), so the panel's notice goes into
it at SAVE; `TwiceOutsideAShellTest` keeps that window outside one.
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
        # Each target's shell window input epoch, kept by the helpers below for the reviews' scenes that move it (no
        # rule reads it any more).
        self.windows = {}
        ready = SimpleNamespace(state="ready", reason="turn-mark-test")
        for patch in (mock.patch.object(peer_address, "native_sessions", lambda: list(self.census)),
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

    def arm(self, target, *, before_marks=False, told=None):
        """What `watch` records from its read of the target; ``before_marks``: a watch armed before marks existed;
        ``told``: a panel watch's second, armed as its first notice found the target (`cmd_watch` with `told`)."""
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
        if told:
            arm.update(initial_state=told["state"], initial_turn=told["turn"], told=True)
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

    # -- the panel's notice to the target, and its watch's second notice -------------------------------------------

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
        """``ref`` handed over, its carrier answering ``result``: typed into the window (its epoch moves, receipt as the
        shell path records it) or taken by Codex's queue."""
        typed = result is self.SHELL
        if typed and target.sid in self.windows:
            self.windows[target.sid] += 1
        self.save(ref, state="queued", receipt="claude-pty-prompt-submitted" if typed else result.get("reason"))
        return result

    def notice(self, target, result=None):
        """The steward panel's notice to the target, handed over at once (as to an idle target)."""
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
        queue); ``late``: the harness's late-receipt carrier; ``display``: sealed in the display form."""
        recipient = {"harness": target.harness, "session_id": target.sid}
        if display:
            peer_steward.peer_message.note_display_ready(recipient)
        ref = self.message(target, "이 일을 해 주세요.", [])
        if late:
            self.save(ref, state="queued", receipt=self.LATE[target.harness][1], actual_message_id="msg_late")
        else:
            self.hand(target, ref, self.QUEUE if target.harness == "codex" else self.SHELL)
        return ref

    def noted(self, armed):
        """(The note the removed notice-turn rule kept on the arm: none now. Kept for the reviews' scenes.)"""
        return peer_steward._read_json(peer_steward._watch_paths(armed[0], self.root).arm).get("turn_notice")

    def notice_in(self, harness, **kwargs):
        """A watch on an idle target, the panel's notice to it in and received: the target starts reading it."""
        self.wakes.clear()
        target = self.target(harness, **kwargs)
        armed = self.arm(target)
        ref = self.notice(target)
        self.save(ref, state="received")
        return target, armed, ref

    def told(self, armed):
        """What a watch's notice told: the state and the turn mark of the result that woke it (its receipt's)."""
        wait = peer_steward._read_json(peer_steward._watch_paths(armed[0], self.root).observation)["native_wait"]
        return {"state": wait["agent_state"], "turn": wait["agent"]["turn_mark"]}

    def notices(self, watches, target, count=1):
        """``count`` runner passes over a panel watch; once its first notice is out its observer arms one more on the
        same target, as that notice found it (`_follow_successor` with `again` and `told`). A watch that has woken has its
        receipt and no pass reads it again. Each watch's notices so far."""
        for _ in range(count):
            for armed in list(watches):
                if armed[0] not in self.wakes:
                    self.passes(armed)
            if len(watches) == 1 and watches[0][0] in self.wakes:
                watches.append(self.arm(target, told=self.told(watches[0])))
        return [self.wakes.count(armed[0]) for armed in watches]

    def test_8_a_panel_watch_on_an_idle_target_notices_its_notice_turn_then_its_next_work(self):
        """The user's choice (12-08): no rule tells the notice turn from work. A panel watch notices twice: when the
        target first rests (most often after reading the notice), then when its next work ends; no more after that."""
        cases = [(harness, None) for harness in HARNESSES] + [
            (harness, fresh) for harness in ("codex", "opencode") for fresh in TARGETS[harness].fresh]
        for harness, fresh in cases:
            for seen in (True, False):
                with self.subTest(harness, fresh=fresh, seen=seen):
                    target, armed, ref = self.notice_in(harness, **({"fresh": fresh} if fresh else {}))
                    watches = [armed]
                    if seen:
                        target.working()
                        self.assertEqual(self.notices(watches, target), [0])
                        target.idle()
                    else:
                        target.unseen()
                    self.assertEqual(self.notices(watches, target, 3), [1, 0])   # the notice turn
                    target.working() if seen else target.unseen()
                    if seen:
                        self.assertEqual(self.notices(watches, target), [1, 0])
                        target.idle()
                    self.assertEqual(self.notices(watches, target, 3), [1, 1])   # the work after it
                    target.unseen()
                    self.assertEqual(self.notices(watches, target, 3), [1, 1])   # and no more

    def test_9_a_panel_watch_on_a_working_target_notices_that_work_then_the_next(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                self.wakes.clear()
                target = self.target(harness)
                target.working()
                watches = [self.arm(target)]
                self.assertEqual(self.notices(watches, target, 2), [0])
                target.idle()
                self.assertEqual(self.notices(watches, target, 3), [1, 0])
                target.unseen()
                self.assertEqual(self.notices(watches, target, 3), [1, 1])
                target.unseen()
                self.assertEqual(self.notices(watches, target, 3), [1, 1])

    def test_10_a_watch_the_steward_armed_itself_notices_once(self):
        for harness in HARNESSES:
            with self.subTest(harness):
                target, armed, ref = self.notice_in(harness)
                target.unseen()
                self.assertEqual(self.passes(armed, 3), 1)
                target.unseen()
                self.assertEqual(self.passes(armed, 3), 1)

    def scene(self, harness, scene):
        """Review scenes (A RV-A; r2 B, D, E; r3 R3-4, R3-5) on a panel watch: the notice turn, then work that each
        scene starts its own way. Returns (notices before the work ended, notices after)."""
        target, armed, ref = self.notice_in(harness)
        watches = [armed]
        if scene in ("person", "steward", "late", "completion"):   # no pass reads the notice turn's idle
            target.working()
            self.notices(watches, target)
            if scene == "late" and harness != "opencode":   # a Codex steer, Claude hook context: joins it
                self.instruct(target, late=True)
            target.idle()
            if scene == "person":
                self.windows[target.sid] += 1
            elif scene == "steward":
                self.save(self.instruct(target), state="received")
            elif scene == "late" and harness == "opencode":
                self.instruct(target, late=True)
            target.working()   # a completion carrier opens it with no input (r3 R3-4)
            self.notices(watches, target)
        elif scene == "same-pass":   # the courier puts the instruction in ahead of the read of the notice turn's idle
            target.working()
            self.notices(watches, target)
            target.idle()
            instruction = self.instruct(target)
            self.notices(watches, target)
            self.save(instruction, state="received")
            target.working()
            self.notices(watches, target)
        elif scene == "completion-unseen":   # both turns whole between passes (r3 R3-4)
            target.unseen()
            target.working()
        elif scene == "codex-queued":   # r3 R3-5: the completion waits in the App Server queue at the notice turn's end
            target.working()
            self.notices(watches, target)
            with mock.patch.object(terminal_surface, "_codex_server_busy", return_value=True):
                target.idle()
                self.notices(watches, target, 2)
            target.working()
            self.notices(watches, target)
        before = sum(self.notices(watches, target))
        target.idle()   # the real work ends
        return before, sum(self.notices(watches, target, 3))

    def test_11_the_end_of_real_work_always_reaches_the_steward(self):
        """Reviews A, r2 and r3: every scene in which the target's real work started before any pass read the notice
        turn's idle, or in the same pass, by a person, the steward, a late-receipt carrier or a completion carrier with
        no input. The end of that work is always noticed (by the watch's first notice or by its second)."""
        scenes = ["person", "steward", "late", "completion", "same-pass", "completion-unseen"]
        for harness in HARNESSES:
            for scene in scenes + (["codex-queued"] if harness == "codex" else []):
                with self.subTest(harness, scene=scene):
                    before, after = self.scene(harness, scene)
                    self.assertEqual(after, before + 1)
                    self.assertLessEqual(after, 2)

    def test_12_a_first_notice_that_found_the_target_asking_leaves_the_second_for_the_work_after_the_answer(self):
        """Review r4: a panel watch's first notice can be `blocked` (the target asks: a question or a permission). Its
        second, armed as that notice found the target, does not tell the same question again; the work after the answer
        ends it. A question asked again after the answer is news (its mark moved). Codex's record has no blocked turn."""
        for harness in ("claude", "opencode"):
            for scene in ("notice-turn-asks", "taken-while-asking", "asks-mid-work"):
                for after in ("work", "asks-again"):
                    with self.subTest(harness, scene=scene, after=after):
                        if scene == "notice-turn-asks":
                            target, armed, ref = self.notice_in(harness)
                            target.working()
                        else:
                            self.wakes.clear()
                            target = self.target(harness)
                            target.working()
                            if scene == "taken-while-asking":
                                target.blocked()
                            armed = self.arm(target)
                        watches = [armed]
                        self.notices(watches, target, 2)
                        if scene != "taken-while-asking":
                            target.blocked()
                        self.assertEqual(self.notices(watches, target, 3), [1, 0])   # still asking: told already
                        self.assertEqual(watches[1][1]["initial_state"], "blocked")
                        target.working()   # answered
                        self.assertEqual(self.notices(watches, target), [1, 0])
                        if after == "asks-again":
                            target.blocked()
                        else:
                            target.idle()
                        self.assertEqual(self.notices(watches, target, 3), [1, 1])
                        target.unseen()
                        self.assertEqual(self.notices(watches, target, 3), [1, 1])

    def test_12a_the_second_stands_on_the_turn_its_first_notice_read(self):
        """Review r4: a whole turn between the read that woke the first notice and its observer's follow. The second
        stands on the mark that notice read (its receipt's), so that turn is the second notice, not lost."""
        for harness in HARNESSES:
            with self.subTest(harness):
                target, armed, ref = self.notice_in(harness)
                target.unseen()   # the notice turn
                self.assertEqual(self.passes(armed, 2), 1)
                target.unseen()   # a whole turn before the follow reads anything
                second = self.arm(target, told=self.told(armed))
                self.assertEqual(self.passes(second, 3), 2)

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
        # (A watch the steward arms itself first: a panel watch leaves its second one open behind it.)
        for path, harness in (("cli", "claude"), ("cli", "codex"), ("cli", "opencode"),
                              ("panel", "claude"), ("panel", "codex"), ("panel", "opencode")):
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
                swept = [row["watch_id"] for row in self.undelivered(harness) if row["watch_id"] == watch_id]
                if started:
                    code, _stdout, stderr = self.hook_result(started)
                    self.assertEqual(code, 2, stderr)
                    self.assertIn(f"watch_id={watch_id} state=idle", stderr)
                    self.assertEqual((self.duties(watch_id), swept), ([], []))
                elif (path, harness) == ("cli", "opencode"):
                    self.assertEqual((self.duties(watch_id), swept), ([], [watch_id]))
                else:
                    self.assertEqual((len(self.duties(watch_id)), swept), (1, []))
                if path == "panel":   # its second watch, armed meanwhile, ends released before the next steward's turn
                    (again,) = [path.stem for path in self._arm_records()
                                if self.arm(path.stem).get("followed_from") == watch_id]
                    self.panel(harness, {"step": "save", "changes": [
                        {"harness": "claude", "sid": self.seat.sid, "want": False}]})
                    self.assertEqual(self._wait_for_receipt(again)["state"], "released")
                    self._wait_for_watcher_exit(again)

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
        for path in ("cli", "panel"):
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


LINE = "The target may only have read its assignment notice; one more notice comes when its next work ends."
LAST = "No more notices come on their own; to keep watching the target, run `hearting run peer-steward watch {}`."


class _Twice(_Marked):
    """A panel watch's two notices through the real `watch`, observer, runner passes and the follow its observer arms."""

    def follows(self, watch_id):
        return [path.stem for path in self._arm_records() if self.arm(path.stem).get("followed_from") == watch_id]

    def notice_text(self, watch_id):
        """The text of this watch's one notice duty (the courier carries it to the steward)."""
        (duty,) = self.duties(watch_id) or [None]
        return peer_steward.peer_message._read_pending(duty["intent"]["ref"])["text"]

    def noticed(self, watch_id, steward, first, state="idle"):
        """The watch ended ``state`` with one notice duty; its first notice says one more comes, and only that one does;
        the second (its arm `told`), the last, says so and how to watch on (12-09); the watch it leaves behind (its
        observer's follow, armed before it exited, as that notice found the target: `told`). Returns that follow or None."""
        self.assertEqual(self._wait_for_receipt(watch_id)["state"], state)
        self._wait_for_watcher_exit(watch_id)   # its follow is armed before it exits
        self.assertEqual((len(self.duties(watch_id)), self.undelivered(steward)), (1, []))
        text = self.notice_text(watch_id)
        self.assertEqual((LINE in text, LAST.format(f"claude:{self.seat.sid}") in text),
                         (first, bool(self.arm(watch_id).get("told"))))
        follows = self.follows(watch_id)
        self.assertEqual(len(follows), 1 if first else 0)
        if not follows:
            return None
        again = self.arm(follows[0])
        self.assertEqual((again.get("again"), again.get("told"), again["initial_state"], again["initial_turn"],
                          again["until"], again["steward"]["session_id"], again["agent"]["session_id"]),
                         (None, True, state, self.at, [], self.arm(watch_id)["steward"]["session_id"], self.seat.sid))
        self._wait_for_lock(follows[0])
        return follows[0]

    def working(self, watch_id):
        """The target works and a pass's reading of it stands (`turn`'s first half)."""
        self.write("working")
        deadline = time.monotonic() + 10
        while self.passes(watch_id) or self.observed(watch_id) != "working":
            self.assertLess(time.monotonic(), deadline, "no pass read the target working")

    def still_asking(self, again):
        """The target still asks the question its first notice told: the second watch stays open, with no result."""
        self.passes(again, 3)
        time.sleep(0.5)   # the shared runner's own passes too
        observation = peer_steward._read_json(self.watch_root / f"{again}.observation.json") or {}
        self.assertNotEqual((observation.get("native_wait") or {}).get("state"), "result")
        self.assertFalse((self.watch_root / f"{again}.receipt.json").exists())
        self.assertTrue(peer_steward._lock_held(self.watch_root / f"{again}.lock"))

    def no_more(self, watch_id):
        """More work: nothing more reaches the steward and no third watch is armed."""
        before, armed = self.receipts(), {path.stem for path in self._arm_records()}
        self.write("working")
        self.passes(watch_id)
        self.write("idle")
        self.passes(watch_id, 2)
        time.sleep(0.5)   # the shared runner's own passes too
        self.assertEqual((self.receipts(), {path.stem for path in self._arm_records()}), (before, armed))

    def release(self, steward):
        self.panel(steward, {"step": "save", "changes": [{"harness": "claude", "sid": self.seat.sid, "want": False}]})


class LastNoticeTextTest(unittest.TestCase):
    """(12-09, the 4th live check) A panel watch notices twice; its second notice, the last, says no more come and the
    command that watches the target on. Its first notice and any other watch's read word for word as before."""

    def setUp(self):
        patched = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"})
        patched.start()
        self.addCleanup(patched.stop)

    def body(self, arm, state, more=False):
        """The notice text `_prepare_watch_notice` seals for a watch that ended ``state`` (sealed nowhere: read alone)."""
        import peer_steward_watch
        seen = []

        def prepare(body, *args, **kwargs):
            seen.append(body)
            raise RuntimeError("read only")
        with mock.patch.object(peer_steward_watch.peer_message, "prepare_peer_message", side_effect=prepare):
            self.assertIsNone(peer_steward_watch._prepare_watch_notice("w1", arm, {"state": state, "agent": arm["agent"]},
                                                                       more=more))
        return seen[0]

    def test_only_a_panel_watchs_second_notice_says_it_is_the_last(self):
        head = {"idle": "Window x-name finished its turn.", "done": "Window x-name finished its turn.",
                "blocked": "Window x-name is stopped, waiting for an answer.",
                "timeout": "Time ran out for watching window x-name.", "session-ended": "Window x-name has closed."}
        mark = "[peer-steward] watch_id=w1 state={} target=x-name"

        def text(state, *lines):
            return "\n".join([head[state], *lines, mark.format(state)])
        for steward in HARNESSES:
            for harness in HARNESSES:
                arm = {"steward": {"harness": steward, "session_id": "steward-1"}, "steward_seat": {"kind": "pane", "key": "k"},
                       "agent": {"harness": harness, "session_id": "x-sid", "name": "x-name"}, "target": f"{harness}:x-sid"}
                with self.subTest(steward=steward, target=harness):
                    for state in ("idle", "done", "blocked"):
                        self.assertEqual(self.body({**arm, "told": True}, state), text(state, LAST.format(f"{harness}:x-sid")))
                    self.assertEqual(self.body({**arm, "again": True}, "idle", more=True), text("idle", LINE))
                    for one, state in (({**arm, "again": True}, "idle"), (arm, "idle"), (arm, "done"),
                                       ({**arm, "told": True}, "timeout"), ({**arm, "told": True}, "session-ended")):
                        self.assertEqual(self.body(one, state), text(state))

    def test_an_opencode_stewards_sweep_row_carries_the_same_lines(self):
        """(12-10, rv-2240 🟡1) An OpenCode steward's notice is the plugin's sweep of its undelivered receipts, not a queued
        message: what a notice adds rides that sweep's row (`notice_lines`), the same lines the other harnesses' notices
        carry, for the first notice its observer wrote (`one more`) and the last; none for any other watch. A first
        receipt whose lines are not written yet waits a sweep (half a minute at most)."""
        import peer_steward_status
        import peer_steward_watch
        with tempfile.TemporaryDirectory(dir="/tmp") as root, \
                mock.patch.object(peer_steward_watch, "_watch_root", return_value=Path(root)):
            for n, (extra, state, more, lines) in enumerate((
                    ({"again": True}, "idle", True, [LINE]), ({"told": True}, "done", False, [LAST.format("claude:x-sid")]),
                    ({}, "idle", False, []), ({"told": True}, "timeout", False, []))):
                watch_id = f"{n:016x}"
                arm = {"watch_id": watch_id, "target": "claude:x-sid", "wake": "opencode", **extra,
                       "steward": {"harness": "opencode", "session_id": "ses-oc-steward"},
                       "agent": {"harness": "claude", "session_id": "x-sid", "name": "x-name", "pane": "w1:p1"}}
                paths = peer_steward_watch._watch_paths(watch_id, Path(root))
                peer_steward_watch._write_json_atomic(paths.arm, arm)
                receipt = {"watch_id": watch_id, "state": state, "agent": arm["agent"], "done_ts": peer_steward._utc_now()}
                peer_steward_watch._write_json_atomic(paths.receipt, receipt)
                if extra.get("again"):
                    self.assertTrue(peer_steward._notice_deciding(watch_id, peer_steward._read_json(paths.arm), Path(root)))
                self.assertIsNone(peer_steward_watch._prepare_watch_notice(watch_id, arm, receipt, more=more))
                written = peer_steward._read_json(paths.arm)
                with self.subTest(arm=extra, state=state):
                    self.assertEqual(peer_steward_status._status_entry(watch_id, written, Path(root)).get("notice_lines"), lines)
                    self.assertEqual(peer_steward_watch.watch_notice_lines(arm, receipt, more), lines)
                    self.assertFalse(peer_steward._notice_deciding(watch_id, written, Path(root)))


# Who did what, per receipt state: (Korean, English), ``{}`` being how the window is named.
HEADS = {
    "idle": ("{} 창의 차례가 끝났습니다.", "Window {} finished its turn."),
    "done": ("{} 창의 차례가 끝났습니다.", "Window {} finished its turn."),
    "blocked": ("{} 창이 답을 기다리며 멈춰 있습니다.", "Window {} is stopped, waiting for an answer."),
    "working": ("{} 창이 아직 일하는 중입니다.", "Window {} is still working."),
    "finalizing": ("{} 창이 아직 일하는 중입니다.", "Window {} is still working."),
    "unknown": ("{} 창의 상태를 알 수 없습니다.", "The state of window {} is unknown."),
    "timeout": ("{} 창을 지켜보는 시간이 다 됐습니다.", "Time ran out for watching window {}."),
    "agent-not-found": ("{} 창을 찾지 못해 지켜보기를 멈췄습니다.", "Stopped watching window {}: the window was not found."),
    "herdr-unavailable": ("{} 창의 상태를 읽지 못해 지켜보기를 멈췄습니다.",
                          "Stopped watching window {}: its state could not be read."),
    "pane-exited": ("{} 창이 닫혔습니다.", "Window {} has closed."),
    "session-ended": ("{} 창이 닫혔습니다.", "Window {} has closed."),
    "session-replaced": ("{} 창이 새 대화로 넘어갔습니다.", "Window {} moved on to a new conversation."),
    "steward-exited": ("지켜보던 쪽 창이 닫혀 {} 창 지켜보기를 멈췄습니다.",
                       "Stopped watching window {}: the watching window closed."),
    "superseded": ("{} 창 지켜보기를 새 지켜보기가 이어받았습니다.", "A newer watch on window {} took over this one."),
    "released": ("{} 창 지켜보기를 그만뒀습니다.", "Stopped watching window {}."),
}


class WatchHeadLineTest(unittest.TestCase):
    """(12-30) A watch's notice leads with words the person reading the window can act on: who (the window's Fleet
    number, else its name, else harness and session start) and what happened, in their language."""

    SID = "01a2c66d-9fe1-4f7c-9a53-6f0d1a2b3c4d"

    def setUp(self):
        import peer_steward_watch
        self.watch = peer_steward_watch
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        patched = mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary.name, "FLEET_NOW_LANG": "en"})
        patched.start()
        self.addCleanup(patched.stop)

    def head(self, state, lang="en", **agent):
        os.environ["FLEET_NOW_LANG"] = lang
        agent = {"harness": "claude", "session_id": self.SID, "name": "reviewer", "pane": "w1:p5", **agent}
        return self.watch.watch_head_line({"target": "reviewer", "agent": agent}, {"state": state, "agent": agent})

    def test_every_state_a_receipt_can_hold_reads_in_both_languages_with_and_without_a_number(self):
        self.assertEqual(set(HEADS), set(self.watch._WATCH_STATES))
        number = self.number()
        for state, (ko, en) in HEADS.items():
            for lang, words in (("ko", ko), ("en", en)):
                with self.subTest(state=state, lang=lang):
                    self.assertEqual(self.head(state, lang), words.format(number))
                    self.assertEqual(self.head(state, lang, session_id="no-number-sid"), words.format("reviewer"))

    def number(self):
        """The number Fleet really assigned this session, read back as every other surface reads it."""
        from fleet import session_tags
        tag = session_tags.assign_observed("claude", self.SID, pane_id="w1:p5")
        self.assertRegex(tag or "", r"^[0-9a-f]{2}$")
        return f"[{tag}]"

    def test_a_notice_ends_with_what_it_is_not_only_with_the_readers_own_number(self):
        messages, number = self.watch.peer_message, self.number()
        arm = {"steward": {"harness": "claude", "session_id": self.SID}, "steward_seat": {"kind": "pane", "key": "k"},
               "agent": {"harness": "codex", "session_id": "x-sid", "name": "x-name"}, "wake": "none"}
        for lang, what in (("ko", "지켜보기 알림"), ("en", "watch notice")):
            with self.subTest(lang=lang):
                os.environ["FLEET_NOW_LANG"] = lang
                row = messages._read_pending(self.watch._prepare_watch_notice("w1" + lang, arm, {"state": "idle"}))
                sender = row["from"]
                tail = messages.display_tail(sender["harness"], sender["session_id"], sender["name"])
                self.assertEqual(tail, f"— {number} {what}")
                self.assertTrue(messages.looks_like_display_text("x\n\n" + tail))   # and is still read as a notice
                self.assertTrue(messages._is_self_watch_notice(row))

    def test_a_name_that_only_repeats_the_session_or_pane_names_nobody(self):
        for name in ("", "-", self.SID, self.SID[:8], f"claude:{self.SID}", "w1:p5"):
            with self.subTest(name=name):
                self.assertEqual(self.head("idle", name=name), "Window claude 01a2c66d finished its turn.")
        self.assertEqual(self.head("idle", name="", session_id="-", harness="-"), "Window reviewer finished its turn.")

    def test_the_sweep_row_of_each_steward_carries_the_same_first_line(self):
        """The rows the OpenCode sweep, the Codex turn carrier and the Claude prompt sweep show carry `notice_head`;
        each carrier puts it above its machine line, which stays as it was."""
        import codex_turn_carrier
        with tempfile.TemporaryDirectory(dir="/tmp") as root, \
                mock.patch.object(self.watch, "_watch_root", return_value=Path(root)):
            watch_id = "0" * 16
            agent = {"harness": "claude", "session_id": "x-sid", "name": "x-name", "pane": "w1:p1"}
            arm = {"watch_id": watch_id, "target": "claude:x-sid", "wake": "opencode", "agent": agent,
                   "steward": {"harness": "opencode", "session_id": "ses-oc-steward"}}
            paths = self.watch._watch_paths(watch_id, Path(root))
            self.watch._write_json_atomic(paths.arm, arm)
            self.watch._write_json_atomic(paths.receipt, {
                "watch_id": watch_id, "state": "blocked", "agent": agent, "done_ts": peer_steward._utc_now()})
            with mock.patch.object(peer_steward, "_current_session_identity",
                                   return_value=("ses-oc-steward", "opencode")):
                (row,) = peer_steward.undelivered_watch_rows(root=Path(root))
        words = "Window x-name is stopped, waiting for an answer."
        self.assertEqual(row["notice_head"], words)
        first, machine = codex_turn_carrier._watch_line(row).split("\n")
        self.assertEqual(first, words)
        self.assertIn(f"watch_id={watch_id} receipt=", machine)
        spec = importlib.util.spec_from_file_location(
            "_head_prompt_sweep", Path(__file__).resolve().parents[1] / "hooks" / "peer-message-record.py")
        sweep = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sweep)
        self.assertEqual(sweep._typed_watch_line(row).split("\n")[0], words)


class TwiceWatchTest(_Twice, unittest.TestCase):
    """The user's choice (12-08, "대상에도 바로, 감시는 두 번까지"): the panel's SAVE tells the target at once, and its
    watch notices twice -- when the target first rests (most often after reading that notice), then when its next work
    ends. The target's window is in a shell (`TargetHost`), so the notice goes in at SAVE, as in the 3rd live check."""

    def setUp(self):
        super().setUp()
        self.ends = TargetShell(self.seat.sid)
        self.host = TargetHost(self, self.seat, lambda: self.status)
        self.target = {"harness": "claude", "session_id": self.seat.sid}

    def take(self):
        """The target reads the panel notices through its next turn, in send order."""
        peer = peer_steward.peer_message
        rows = sorted((row for row in peer.pending_messages(self.target) if "steward-panel" in row["refs"]),
                      key=lambda row: (row["created"], row["ref"]))
        self.assertTrue(rows)
        # A previous panel release can also have sent a notice to this target.
        for row in rows:
            self.receive_panel_notice(row)

    def receive_panel_notice(self, row):
        # SAVE may leave the window's delivery to the runner. The host appends the text
        # before it replies, then the courier records "queued" under the row lock.
        # The receiver takes that same lock nonblocking, so wait for the handoff.
        peer, ref = peer_steward.peer_message, row["ref"]
        lock = peer._pending_dir() / (".lock-" + ref)
        deadline = time.monotonic() + 10
        while row["state"] != "queued" or peer_steward._lock_held(lock):
            self.assertLess(time.monotonic(), deadline, f"notice {ref} still {row['state']}: {row.get('receipt')}")
            time.sleep(0.02)
            row = peer._read_pending(ref)
        texts = [text for injected, text in self.host.injected if injected == ref]
        if not texts:
            # The shared runner's own pass may have taken the hook-context
            # boundary instead of this window's host inject (queued without an
            # injected entry); the text it emitted is the row's pasted text.
            self.assertIn(row.get("receipt"), ("hook-context-emitted", "context-emitted"))
            texts = [peer.pasted_text(peer._read_pending(ref))]
        (text,) = texts
        self.assertEqual(peer.receive_peer_message(text, self.target), 0)
        self.assertEqual(peer._read_pending(ref)["state"], "received")

    def test_8_an_idle_target_notice_turn_then_its_next_work_then_nothing(self):
        for steward in HARNESSES:
            for seen in (True, False):
                with self.subTest(steward=steward, seen=seen):
                    watch_id = self.panel_watch(steward)
                    self.assertTrue(self.arm(watch_id)["again"])
                    self._wait_for_lock(watch_id)
                    self.passes(watch_id, 2)
                    self.take()
                    self.turn(watch_id, seen=seen)   # the target reads the notice
                    again = self.noticed(watch_id, steward, first=True)
                    self.turn(again, seen=seen)   # its next work
                    self.assertIsNone(self.noticed(again, steward, first=False))
                    self.no_more(again)
                    self.release(steward)

    def test_8a_letting_go_after_the_first_notice_arms_nothing_more(self):
        for step in ("save", "off"):
            with self.subTest(step=step):
                watch_id = self.panel_watch("claude")
                self._wait_for_lock(watch_id)
                self.take()
                self.turn(watch_id)
                again = self.noticed(watch_id, "claude", first=True)
                self.panel("claude", {"step": "save", "changes": [{"harness": "claude", "sid": self.seat.sid,
                                                                   "want": False}]} if step == "save" else {"step": "off"})
                self.assertEqual(self._wait_for_receipt(again)["state"], "released")
                self._wait_for_watcher_exit(again)
                self.assertEqual(self.duties(again), [])
                # The observer's follow asks its holder again: let go, nothing is armed.
                arms = {path.stem for path in self._arm_records()}
                peer_steward._follow_successor(watch_id, self.arm(watch_id), {
                    **self._wait_for_receipt(watch_id), "successor_session_id": self.seat.sid})
                self.assertEqual({path.stem for path in self._arm_records()}, arms)
                self.no_more(again)

    def test_8b_a_second_watch_is_never_armed_twice(self):
        watch_id = self.panel_watch("codex")
        self._wait_for_lock(watch_id)
        self.take()
        self.turn(watch_id)
        again = self.noticed(watch_id, "codex", first=True)
        receipt = self._wait_for_receipt(watch_id)
        with mock.patch.dict(os.environ, self.steward_env("codex"), clear=True):
            peer_steward._follow_successor(watch_id, self.arm(watch_id), {**receipt, "successor_session_id": self.seat.sid})
        self.assertEqual(self.follows(watch_id), [again])

    def test_8c_a_first_notice_that_found_the_target_asking_leaves_the_second_for_the_work_after_the_answer(self):
        """Review r4: the notice turn stops on a question or permission (or the target was asking when taken). The
        first notice says so; the second, armed as it found the target, does not tell that question again, and the work
        after the answer ends it."""
        for steward in HARNESSES:
            for scene in ("notice-turn-asks", "taken-while-asking"):
                with self.subTest(steward=steward, scene=scene):
                    completed = False
                    try:
                        if scene == "taken-while-asking":
                            self.write("working")
                            self.write("blocked")
                        watch_id = self.panel_watch(steward)
                        self._wait_for_lock(watch_id)
                        if scene == "notice-turn-asks":
                            self.passes(watch_id, 2)
                            self.take()
                            self.working(watch_id)
                            self.write("blocked")
                        self.passes(watch_id, 2)
                        again = self.noticed(watch_id, steward, first=True, state="blocked")
                        self.still_asking(again)
                        self.working(again)   # answered: the work goes on
                        self.write("idle")
                        self.passes(again, 2)
                        self.assertIsNone(self.noticed(again, steward, first=False))
                        self.no_more(again)
                        completed = True
                    finally:
                        # A failed subTest must not leave its watch standing:
                        # the next panel_watch would dedupe onto it and arm
                        # nothing new (the CI cascade behind the unpack error).
                        if completed:
                            self.release(steward)
                        else:
                            try:
                                self.release(steward)
                            except Exception:
                                pass

    def test_8d_no_promise_of_a_second_notice_that_does_not_stand(self):
        """Review r4: the first notice says one more comes only when its observer's follow armed it. Here an open watch
        of the same steward on the same target is already there, so the follow arms nothing and the notice says nothing
        more."""
        watch_id = self.panel_watch("claude")
        decoy = self.watch_root / "00000000decoy000.json"   # no observer protocol: the runner passes it by
        peer_steward._write_json_atomic(decoy, {"watch_id": decoy.stem, "until": [],
                                                 "agent": {"harness": "claude", "session_id": self.seat.sid},
                                                 "steward": {"harness": "claude", "session_id": "steward-1"}})
        self._wait_for_lock(watch_id)
        self.take()
        self.turn(watch_id)
        self.assertIsNone(self.noticed(watch_id, "claude", first=False))
        # The receipt carries the mark its notice read; a follow armed later stands on it (review r4): a whole turn
        # between that read and the follow is the second notice, not lost.
        receipt, first = self._wait_for_receipt(watch_id), self.at
        self.assertEqual(receipt["agent"]["turn_mark"], first)
        decoy.unlink()
        self.write("working")
        self.write("idle")   # a whole turn no pass read
        with mock.patch.dict(os.environ, self.steward_env("claude"), clear=True):
            self.assertEqual(peer_steward._follow_successor(watch_id, self.arm(watch_id), {
                **receipt, "successor_session_id": self.seat.sid}, told={"state": "idle", "turn": first}), 0)
        (again,) = self.follows(watch_id)
        self.assertEqual((self.arm(again)["initial_turn"], self.arm(again)["told"]), (first, True))
        self._wait_for_lock(again)
        self.passes(again, 2)
        self.assertEqual(self._wait_for_receipt(again)["state"], "idle")

    def test_8e_a_watch_the_steward_armed_itself_notices_once(self):
        for steward in ("codex", "opencode"):
            with self.subTest(steward):
                _out, watch_id = self.watch(steward)
                self.assertNotIn("again", self.arm(watch_id))
                self._wait_for_lock(watch_id)
                self.turn(watch_id)
                self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
                self._wait_for_watcher_exit(watch_id)
                self.assertEqual(self.follows(watch_id), [])
                self.assertNotIn(LINE, self.notice_text(watch_id) if steward == "codex" else "")
                self.no_more(watch_id)


class TwiceOutsideAShellTest(_Twice, unittest.TestCase):
    """The same watch with the target's window outside a shell: the panel's notice to it waits for the target's own next
    callback (no turn of its own), so a target busy at SAVE is noticed at that work's end and again at the next."""

    def test_9_a_working_target_that_work_then_the_next(self):
        for steward in HARNESSES:
            with self.subTest(steward):
                self.write("working")
                watch_id = self.panel_watch(steward)
                self.assertEqual(self.arm(watch_id)["initial_state"], "working")
                self._wait_for_lock(watch_id)
                self.passes(watch_id, 2)
                self.write("idle")
                self.passes(watch_id, 2)
                again = self.noticed(watch_id, steward, first=True)
                self.turn(again, seen=False)
                self.assertIsNone(self.noticed(again, steward, first=False))
                self.no_more(again)
                self.release(steward)

    def test_9b_a_target_that_asks_mid_work_then_ends_that_work(self):
        for steward in ("claude", "opencode"):
            with self.subTest(steward):
                self.write("working")
                watch_id = self.panel_watch(steward)
                self._wait_for_lock(watch_id)
                self.passes(watch_id, 2)
                self.write("blocked")   # a permission the work needs
                self.passes(watch_id, 2)
                again = self.noticed(watch_id, steward, first=True, state="blocked")
                self.still_asking(again)
                self.working(again)
                self.write("idle")
                self.passes(again, 2)
                self.assertIsNone(self.noticed(again, steward, first=False))
                self.no_more(again)
                self.release(steward)

    def test_9a_the_targets_clear_carries_both_notices_to_its_new_session(self):
        """#2205: a confirmed /clear ends the watch `session-replaced` and its observer follows the new session; a panel
        watch's follow keeps its second notice for that session."""
        import session_tidy
        watch_id = self.panel_watch("claude")
        self._wait_for_lock(watch_id)
        old = self.seat.sid
        self.seat.rebind(old + "-c")
        self.write("working")
        session_tidy._append_ledger_entry(session_tidy.Seat("pane", "e9" * 8), {
            "ts": time.time(), "harness": "claude", "sid": old + "-c", "event": "succession", "from": old,
            "source": "tidy-clear"})
        self.passes(watch_id)
        self.assertEqual(self._wait_for_receipt(watch_id)["successor_session_id"], old + "-c")
        self._wait_for_watcher_exit(watch_id)
        (moved,) = self.follows(watch_id)
        self.assertTrue(self.arm(moved)["again"])
        self._wait_for_lock(moved)
        self.write("idle")
        self.passes(moved, 2)
        again = self.noticed(moved, "claude", first=True)
        self.turn(again)
        self.assertIsNone(self.noticed(again, "claude", first=False))


if __name__ == "__main__":
    unittest.main()
