#!/usr/bin/env python3
"""Steward takeover scenes split out of `peer_steward_unwatch.test.py`.

The three harness-pair classes below were declared in the unwatch file; they
live here so each file fits the per-suite CI timeout. The shared scene (the
plain `_Takeover` mixin, which is not a TestCase itself) and the cap fixture
are reused from the unwatch module by importlib, without importing its
TestCase subclasses into this module's namespace.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "peer_steward_unwatch_takeover_fixture", Path(__file__).with_name("peer_steward_unwatch.test.py"))
_unwatch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_unwatch)
_Takeover = _unwatch._Takeover
f = _unwatch.f


class ClaudeToCodexTakeoverTest(_Takeover, f.GrantFixture):
    harness, stewards = 'opencode', (('claude', 'sa'), ('codex', 'sb'))


class CodexToOpenCodeTakeoverTest(_Takeover, f.GrantFixture):
    harness, stewards = 'claude', (('codex', 'sa'), ('opencode', 'sb'))


class OpenCodeToClaudeTakeoverTest(_Takeover, f.GrantFixture):
    harness, stewards = 'codex', (('opencode', 'sa'), ('claude', 'sb'))


if __name__ == '__main__':
    unittest.main()
