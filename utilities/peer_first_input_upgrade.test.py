#!/usr/bin/env python3
"""A row left by the previous version on a named Herdr server is reused by the same resend."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py")
    os.execv(sys.executable, [sys.executable, runner, "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
from pathlib import Path
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "first_input_fixture", Path(__file__).with_name("peer_first_input.test.py"))
fi = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = fi
SPEC.loader.exec_module(fi)
pm, steward = fi.pm, fi.steward
CLAUDE_SID = "01000013-0000-7000-8000-000000000077"


class UpgradeRowTest(fi.Fixture):
    """`HERDR_SESSION` alone names the server (a person's own pane); the row the
    previous version kept records `_HERDR_SESSION or "default"`."""

    def named_server(self):
        env = self.enterContext(mock.patch.dict(os.environ, HERDR_SESSION="sandbox"))
        os.environ.pop("AGENT_HERDR_SESSION", None)
        return env

    def test_claude_resend_reuses_the_previous_version_row(self):
        self.named_server()
        body = "claude retry across the upgrade"
        ref = self.prompt(body, "claude:" + CLAUDE_SID)
        pm._save_pending(dict(pm._read_pending(ref), server="default"))
        self.assertEqual(self.prompt(body, "claude:" + CLAUDE_SID), ref)
        self.assertEqual(len(pm.pending_messages({"harness": "claude", "session_id": CLAUDE_SID})), 1)

    def test_codex_resend_to_an_empty_window_adds_once(self):
        self.named_server()
        body = "codex first request across the upgrade"
        self.screen = fi.fixture.CODEX_FORM
        ref = self.prompt(body)
        row = {key: value for key, value in pm._read_pending(ref).items() if key != "codex_first_input"}
        pm._save_pending(dict(row, server="default"))
        self.screen = fi.fixture.CODEX_EMPTY
        self.assertEqual(self.prompt(body), ref)
        self.retry_duty(ref)
        self.assert_adds(ref)


if __name__ == "__main__":
    unittest.main()
