#!/usr/bin/env python3
"""Which Codex invocations the session shell wraps."""
from __future__ import annotations

import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import unittest

import codex_command


class CodexCommandTest(unittest.TestCase):
    def test_only_interactive_surfaces_are_wrapped(self) -> None:
        interactive = (
            [],
            ["hello"],
            ["resume", "--last"],
            ["fork"],
            ["--model", "gpt-test", "resume", "thread-id"],
            ["--cd=/work", "--", "exec the plan"],
        )
        others = (
            ["exec", "task"],
            ["--model", "gpt-test", "exec", "task"],
            ["plugin", "list"],
            # Non-interactive subcommands of codex 0.162.1/0.163.0.
            ["agents"],
            ["queue", "list"],
            ["migrate-rollouts"],
            ["app-server", "--help"],
            ["--help"],
            ["-V"],
            ["resume", "--help"],
            ["--remote", "unix:///tmp/codex.sock"],
            ["--remote=unix:///tmp/codex.sock"],
        )
        for args in interactive:
            with self.subTest(args=args):
                self.assertTrue(codex_command.interactive(list(args)))
        for args in others:
            with self.subTest(args=args):
                self.assertFalse(codex_command.interactive(list(args)))


if __name__ == "__main__":
    unittest.main()
