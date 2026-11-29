#!/usr/bin/env python3
"""A conversation sent to the background has its own new number from the start (11-29).

Claude's `/bg` leaves the window's process as a viewer of the old session id while the
conversation (B) goes on as another session in another process. Before 11-29 Fleet wrote the
window's number onto B (a lineage edge from the parked link) and B kept it after the link ended,
while the window's list name still showed that number. Now B keeps the number it was drawn
(its own, never the window's), the window's number stays reserved for the window's next session,
and a message to the window's number still reaches B while linked (``peer_address``, unchanged).
A confirmed lineage edge (a tidy clear) still hands its number on. Real child processes stand in
for Claude; their records sit in an isolated Claude home. Made-up ids only.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import select
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _path in (_TOOLS_DIR, os.path.join(os.path.dirname(_TOOLS_DIR), "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import collectors, session_registry as sr, session_tags  # noqa: E402
from fleet.collectors import herdr as herdr_collector  # noqa: E402
from fleet.model import Session  # noqa: E402
import peer_address  # noqa: E402

A = "3f2e1d0c-9b8a-4766-8554-433221100fed"      # the window's session before the split
B = "7a9b8c6d-2e4f-4a1b-8c3d-5e6f7a8b9c0d"      # the conversation sent to the background
B2 = "5c4b3a29-8f7e-4d6c-9b5a-4f3e2d1c0b9a"     # the next one sent after a /clear
C = "11223344-5566-4778-8899-aabbccddeeff"      # the window's next session (new start or /clear)
C2 = "0e1d2c3b-4a59-4687-a5b4-c3d2e1f0a9b8"
PANE = "w1:p1"
NAME = "proj-82"
HOLD = "import os; os.write(1, b'R'); os.read(0, 1)"


class BgSplitNumber(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bgn-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config = root / "claude"
        (self.config / "sessions").mkdir(parents=True)
        env = {"CLAUDE_CONFIG_DIR": str(self.config), "XDG_STATE_HOME": str(root / "state"),
               "XDG_CONFIG_HOME": str(root / "config"), "FLEET_SESSION_REGISTRY_DIR": str(root / "registry")}
        for name in ("FLEET_TITLE_STATE_DIR", "HERDR_SESSION_METADATA_FORMATTER"):
            os.environ.pop(name, None)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for memory in (sr._STEADY, sr._STEADY_UNCONFIRMED):
            memory.clear()
            self.addCleanup(memory.clear)
        self.agents = []
        agents = mock.patch.object(herdr_collector, "list_agents", lambda *a, **k: self.agents)
        agents.start()
        self.addCleanup(agents.stop)
        self.children = {}
        self.addCleanup(self._reap)

    def _reap(self):
        for key in list(self.children):
            self.end(key)

    def spawn(self, key, *argv):
        child = subprocess.Popen([sys.executable, "-c", HOLD, *argv], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.children[key] = child
        with child.stdout:
            self.assertTrue(select.select([child.stdout], [], [], 10)[0], "fixture child did not start")
            self.assertEqual(child.stdout.read(1), b"R", "fixture child exited before it was ready")

    def end(self, key):
        child = self.children.pop(key)
        child.stdin.close()
        child.kill()
        child.wait(timeout=10)
        self.path(key, child).unlink(missing_ok=True)

    def path(self, key, child=None):
        return self.config / "sessions" / ("%d.json" % (child or self.children[key]).pid)

    def record(self, key, sid, **fields):
        """The process record Claude writes; the window registered the name once."""
        child = self.children[key]
        body = {"pid": child.pid, "procStart": sr._proc_start(child.pid), "sessionId": sid,
                "kind": "interactive", "startedAt": 1_700_000_000_000, **fields}
        if key == "window":
            body.update(name=NAME, nameSource="derived")
        self.path(key).write_text(json.dumps(body))

    def row(self, key, sid, kind="interactive"):
        child = self.children[key]
        return Session(harness="claude", pid=child.pid, session_id=sid, kind=kind,
                       proc_start=sr._proc_start(child.pid))

    def tag(self, sid):
        return session_tags.assigned_tag("claude", sid)

    def observe(self, sid):
        child = self.children["window"]
        session_tags.assign_observed("claude", sid, pane_id=PANE, pid=child.pid, proc_start=sr._proc_start(child.pid))

    def fleet_pass(self, *rows):
        """One Fleet pass: the row join (#1849 merge), then the number assignment."""
        rows = list(rows)
        collectors.apply_session_aliases(rows)
        session_tags.assign(rows)
        return rows

    def address(self, tag):
        found, _ = peer_address.resolve("[%s]" % tag)
        return found and found["session_id"]

    def assertNoSharedNumber(self):
        tags = [row["tag"] for row in session_tags._read(session_tags._path()).values()]
        self.assertEqual(len(tags), len(set(tags)), tags)

    def start_window(self):
        """The window shows ``[82]`` (its registered name) for session A."""
        self.spawn("window", "--resume", A)
        self.record("window", A)
        self.observe(A)
        self.fleet_pass(self.row("window", A))
        self.assertEqual(self.tag(A), "82")

    def send_to_background(self, held_key, held_sid, window_sid):
        """/bg: the held process starts (a row of its own), then the window's record names the job."""
        self.spawn(held_key, "--session-id", held_sid, "--fork-session", "--resume",
                   "/h/.claude/projects/p/%s.jsonl" % window_sid)
        self.record(held_key, held_sid, kind="bg", jobId=held_sid[:8], startedAt=1_700_000_500_000)
        rows = self.fleet_pass(self.row("window", window_sid), self.row(held_key, held_sid, "bg"))
        own = self.tag(held_sid)
        self.record("window", window_sid, parkedJobId=held_sid[:8])
        return own, self.fleet_pass(self.row("window", window_sid), self.row(held_key, held_sid, "bg")), rows

    # --- before, while linked, after ---------------------------------------------------------
    def test_before_linked_and_after(self):
        self.start_window()
        own, linked, before = self.send_to_background("held", B, A)
        self.assertEqual([s.session_id for s in before], [A, B])   # before the link: two rows
        self.assertNotEqual(own, "82")
        # Linked: one row, the conversation's own new number; the window's stays reserved.
        self.assertEqual([s.session_id for s in linked], [B])
        self.assertEqual((self.tag(B), self.tag(A)), (own, "82"))
        self.assertNoSharedNumber()
        # A message to the window's number still goes to the conversation, and so does its own.
        self.assertEqual((self.address("82"), self.address(own)), (B, B))
        # The link ends: the window starts a new session (same process, same name); the
        # conversation stays in the background with the same number.
        self.record("window", C)
        self.observe(C)
        rows = self.fleet_pass(self.row("window", C), self.row("held", B, "bg"))
        self.assertEqual([s.session_id for s in rows], [C, B])
        self.assertEqual((self.tag(C), self.tag(B)), ("82", own))
        self.assertIsNone(self.tag(A))
        self.assertNoSharedNumber()
        self.assertEqual((self.address("82"), self.address(own)), (C, B))

    def test_a_link_that_ends_without_a_new_window_session_gives_the_window_back_its_number(self):
        self.start_window()
        own, _, _ = self.send_to_background("held", B, A)
        self.record("window", A)                                  # the window holds no job again
        rows = self.fleet_pass(self.row("window", A), self.row("held", B, "bg"))
        self.assertEqual([s.session_id for s in rows], [A, B])
        self.assertEqual((self.tag(A), self.tag(B)), ("82", own))
        self.assertNoSharedNumber()

    def test_the_conversation_ending_in_the_background_leaves_the_window_number_alone(self):
        self.start_window()
        own, _, _ = self.send_to_background("held", B, A)
        self.end("held")
        self.record("window", A)
        self.fleet_pass(self.row("window", A))
        self.assertEqual(self.tag(A), "82")
        self.assertNoSharedNumber()

    def test_reopening_the_background_conversation_in_the_window_follows_the_window_name(self):
        # Unchanged since 11-28: a resume inside the window shows the window's name number.
        self.start_window()
        own, _, _ = self.send_to_background("held", B, A)
        self.end("held")
        self.record("window", B)                                  # /resume B in the window
        self.observe(B)
        self.fleet_pass(self.row("window", B))
        self.assertEqual(self.tag(B), "82")
        self.assertNoSharedNumber()

    def test_the_next_bg_after_a_clear_takes_another_new_number(self):
        self.start_window()
        first, _, _ = self.send_to_background("held", B, A)
        self.record("window", C)                                  # the link ends; the window /clear-s into C
        self.observe(C)
        self.fleet_pass(self.row("window", C), self.row("held", B, "bg"))
        self.assertEqual(self.tag(C), "82")
        second, linked, _ = self.send_to_background("held2", B2, C)
        self.assertEqual([s.session_id for s in linked], [B2])
        self.assertNotIn(second, ("82", first))
        self.assertEqual((self.tag(C), self.tag(B), self.tag(B2)), ("82", first, second))
        self.assertEqual(self.address("82"), B2)
        self.assertNoSharedNumber()

    def test_a_confirmed_lineage_hands_its_number_on(self):
        self.start_window()
        own, _, _ = self.send_to_background("held", B, A)
        # Session tidy confirmed the window's next session continues A: it takes A's number,
        # and the conversation keeps its own.
        self.record("window", C)
        self.observe(C)
        self.fleet_pass(self.row("window", C), self.row("held", B, "bg"))
        self.assertEqual(session_tags.inherit("claude", C, C2), "82")
        self.assertIn(self.tag(C2), ("82",))
        self.assertEqual(self.tag(B), own)
        self.assertNoSharedNumber()

    def test_a_read_that_fails_keeps_the_numbers(self):
        self.start_window()
        own, _, _ = self.send_to_background("held", B, A)
        settled = session_tags._path().read_bytes()
        with mock.patch.object(sr, "_live_claude_records", side_effect=OSError("not read")):
            for _ in range(3):
                rows = self.fleet_pass(self.row("window", A), self.row("held", B, "bg"))
                self.assertEqual([s.session_id for s in rows], [B])
        self.assertEqual(session_tags._path().read_bytes(), settled)


if __name__ == "__main__":
    unittest.main()
