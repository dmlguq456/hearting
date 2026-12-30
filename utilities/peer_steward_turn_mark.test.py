#!/usr/bin/env python3
"""The latest turn each harness's own record names (`terminal_surface.native_turn`), for all three harnesses.

The mark comes from the one read that also gives the state: Claude's status change time, Codex's lifecycle turn id, OpenCode's
deciding row. The two-hour check compares it to tell a window that worked since the last look from one that did not.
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
from unittest import mock

_FIXTURE_SPEC = importlib.util.spec_from_file_location(
    "peer_steward_turn_mark_fixture", Path(__file__).resolve().with_name("peer_steward.test.py"))
FIXTURE = importlib.util.module_from_spec(_FIXTURE_SPEC)
_FIXTURE_SPEC.loader.exec_module(FIXTURE)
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


if __name__ == "__main__":
    unittest.main()
