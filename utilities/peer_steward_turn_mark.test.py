#!/usr/bin/env python3
"""A watch wakes its steward once for each turn its target ends, idle when armed or not (12-08, turn mark).

The 3rd live check (12-07): a target idle when its steward took it worked about four seconds and was idle again, and nothing
reached the steward. With no `until`, the runner pass woke only on an idle/done that differed from the state at arm, and no
native record says `done`, so an idle target that works stays the same `idle`. Asking whether a pass saw `working` would
miss a turn that falls between two passes. Each native record already says which turn it last ran, in the same read that
gives the state (`native_turn`): Claude's status change time, Codex's lifecycle turn id, OpenCode's deciding row. The watch
keeps that mark from its arm, and a pass that reads idle/done under another mark wakes the observer, once. Where a record
carries no mark (an older runtime, a watch armed before this), the rule stays as it was.

`NativeMarkTest` reads each harness's own record. `RunnerPassTest` arms from the real `native_agent` read and runs the real
runner pass over real records for all three harnesses (a census row is the only stand-in: no Codex or OpenCode process here).
`TurnMarkWatchTest` is the whole path for a Claude target: a real `watch` (the steward's own command, and the panel's SAVE),
its real observer and runner passes, the target's real registry record, and what reaches each steward (`_Panel`'s ends).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import sqlite3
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
        ready = SimpleNamespace(state="ready", reason="turn-mark-test")
        for patch in (mock.patch.object(peer_address, "native_sessions", lambda: list(self.census)),
                      mock.patch.object(session_shell, "exact_binding", return_value=(None, "attachment-unavailable")),
                      mock.patch.object(peer_steward, "_pane_readiness", return_value=ready),
                      mock.patch.object(peer_steward, "_wake_watch_observer",
                                        side_effect=lambda arm: self.wakes.append(arm["watch_id"]) or True)):
            patch.start()
            self.addCleanup(patch.stop)

    def target(self, harness, **kwargs):
        target = TARGETS[harness](self, **kwargs)
        self.census[:] = [{"harness": harness, "sid": target.sid, "pid": target.pid,
                           "env": {"HERDR_PANE_ID": "w1:p5"}, "binding": None}]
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
            self.passes(watch_id)
            self.assertEqual(self.observed(watch_id), "working")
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
                self.assertEqual((self.receipts(), self.observed(watch_id)), (before, "idle"))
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

    def test_8_the_turn_a_target_takes_to_read_its_save_notice_reaches_the_steward(self):
        """Measured (12-08): the panel's SAVE arms the watch, then tells the target it was taken. Read at once, as in the
        3rd live check, that notice is a turn of the target's, so one watch notice reaches the steward beside the panel's
        own; until the target takes it, SAVE alone sends none."""
        before = self.receipts()
        watch_id = self.panel_watch("claude")
        target = {"harness": "claude", "session_id": self.seat.sid}
        told = [row for row in peer_steward.peer_message._pending_rows(recipient=target)
                if "steward-panel" in (row.get("refs") or ())]
        self.assertEqual(len(told), 1)
        self._wait_for_lock(watch_id)
        self.passes(watch_id, 3)
        self.assertEqual(self.receipts(), before)  # SAVE alone: no watch notice
        self.turn(watch_id)  # the target takes the notice: a turn of its own
        self.assertEqual(self._wait_for_receipt(watch_id)["state"], "idle")
        self._wait_for_watcher_exit(watch_id)
        self.assertEqual((len(self.duties(watch_id)), len(self.rows("claude", PANEL.PANEL))), (1, 1))


if __name__ == "__main__":
    unittest.main()
