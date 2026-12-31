#!/usr/bin/env python3
"""Offline checks for the watch-list scenario's model script (no TUI is launched)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_cases_d as cd  # noqa: E402

LISTED = ("state=listed agent=claude session_id=0a1b2c3d-0000-4000-8000-000000000001 name=second pane=%1 "
          "ignored=--until,--timeout (nothing waits for a turn to end any more)")


def record(text, last, kind="user"):
    return {"text": text, "last_text": last, "last_kind": kind}


class SharedScriptTest(unittest.TestCase):
    """The steward's window and the second window answer from one script, interleaved."""

    def setUp(self):
        self.scenario = cd.WatchListScenario()
        self.scenario.target_address = "%1@/tmp/hbt-x/s"
        self.run = SimpleNamespace(evidence={"target": "claude:sid-second"})
        self.answer = self.scenario.script(self.run)

    def ask(self, text, last, kind="user"):
        return self.answer(record(text, last, kind), [])

    def test_the_second_window_only_says_it_is_there(self):
        self.assertEqual(self.ask("SCENARIO-WATCH-TARGET INIT", "SCENARIO-WATCH-TARGET INIT").text, "target initialized")

    def test_the_steward_lists_checks_reads_the_notice_and_lets_go(self):
        take = "SCENARIO-LIST take the second window as a target"
        listed = self.ask(take, take)
        self.assertIn(" watch %1@/tmp/hbt-x/s ", listed.shell)
        self.assertTrue(self.ask(take + LISTED, LISTED, "tool").shell.endswith("steward check"))
        closed = "[hearting] Window [5a] has closed. (claude:sid-second)"
        reply = self.ask(take + closed, closed)
        self.assertEqual((reply.text, reply.shell), ("Noted.", None))
        self.assertIn("unwatch claude:sid-second", self.ask(take, "SCENARIO-LIST let go of it").shell)

    def test_the_notice_is_known_in_both_languages(self):
        for text in ("Window [5a] has closed. (claude:sid)", "[5a] 창이 닫혔습니다. (claude:sid)"):
            self.assertTrue(self.scenario.CLOSED.search(text), text)


if __name__ == "__main__":
    unittest.main()
