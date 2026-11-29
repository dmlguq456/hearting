#!/usr/bin/env python3
"""Offline checks for the live idle-adopt scenarios (no TUI is launched)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_scenarios as hb  # noqa: E402
import harness_behavior_cases_idle_adopt as ia  # noqa: E402
import harness_behavior_cases_session_upgrade as su  # noqa: E402

NAMES = ("opencode-idle-adopt-rest", "opencode-idle-adopt-busy",
         "opencode-idle-adopt-permission", "opencode-idle-adopt-foreign")


class FakeTui:
    def __init__(self):
        self.sent = []

    def _tmux(self, *args, **_kwargs):
        self.sent.append(args)


class FakeRun:
    def __init__(self, harness):
        self.harness, self.evidence, self.notes, self.tui = harness, {}, [], FakeTui()

    def note(self, text):
        self.notes.append(text)


class RegistrationTest(unittest.TestCase):
    def test_every_scenario_is_registered_once_with_a_summary(self):
        self.assertEqual(tuple(cls.name for cls in ia.SCENARIOS), NAMES)
        hb._load_extra()
        for name in NAMES:
            self.assertIn(name, hb.SCENARIOS)
            self.assertTrue(hb.SCENARIOS[name].summary)
            self.assertTrue(issubclass(hb.SCENARIOS[name], su.SessionUpgradeScenario))
        self.assertEqual(len([cls for cls in hb.SCENARIOS.values() if cls.name in NAMES]), len(NAMES))

    def test_only_the_busy_and_form_scenarios_must_hold_the_message(self):
        held = {cls.name for cls in ia.SCENARIOS if cls.hold_first}
        self.assertEqual(held, {"opencode-idle-adopt-busy", "opencode-idle-adopt-permission",
                                "opencode-idle-adopt-foreign"})

    def test_another_harness_is_not_produced_without_touching_its_window(self):
        for harness in ("claude", "codex"):
            run = FakeRun(harness)
            self.assertEqual(ia.IdleAdoptRestScenario().drive(run), su.NOT_PRODUCED)
            self.assertEqual(run.tui.sent, [])
            self.assertTrue(run.notes)

    def test_the_click_is_one_sgr_press_and_release_at_the_cell(self):
        run = FakeRun("opencode")
        ia.click(run, 30, 10)
        self.assertEqual(run.tui.sent, [("send-keys", "-t", "scenario", "-l",
                                         "\x1b[<0;30;10M\x1b[<0;30;10m")])


if __name__ == "__main__":
    unittest.main()
