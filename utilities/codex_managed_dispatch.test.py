#!/usr/bin/env python3

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "codex_managed_dispatch", HERE / "codex_managed_dispatch.py"
)
MANAGED = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = MANAGED
SPEC.loader.exec_module(MANAGED)


class ManagedDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        os.chmod(self.base, 0o700)

    def test_registered_delivery_is_the_one_stamped_on_the_exact_attempt(self) -> None:
        jobs = self.base / "jobs.log"
        jobs.write_text(
            "2026-07-27T00:00:00Z\topen\t/r\t/w\tchild\t"
            "attempt_id=att-a,parent_completion_delivery=codex-native-queue\n",
            encoding="utf-8",
        )
        self.assertEqual(
            MANAGED.registered_parent_delivery(jobs, "att-a"),
            "codex-native-queue",
        )
        with self.assertRaisesRegex(MANAGED.ManagedDispatchError, "managed-parent-delivery-missing"):
            MANAGED.registered_parent_delivery(jobs, "att-other")

    def test_both_child_wrappers_stamp_codex_parent_adapter_on_register(self) -> None:
        for adapter in ("codex", "claude"):
            with self.subTest(adapter=adapter):
                case = self.base / adapter
                repo = case / "repo"
                state = case / "state"
                reports = case / ".agent_reports"
                repo.mkdir(parents=True)
                state.mkdir()
                reports.mkdir()
                os.chmod(state, 0o700)
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                jobs = case / "jobs.log"
                logs = case / "logs"
                attempt = f"att-managed-{adapter}-fixture"
                command = [
                    sys.executable,
                    str(
                        HERE.parent
                        / "adapters"
                        / adapter
                        / "bin"
                        / "dispatch-headless.py"
                    ),
                    "--register",
                    "--worktree",
                    str(repo),
                    "--slug",
                    f"managed-{adapter}",
                    "--capability",
                    "autopilot-code",
                    "--capability-mode",
                    "dev",
                    "--intensity",
                    "standard",
                    "--dispatch-depth",
                    "1",
                    "--worker-type",
                    "owner",
                    "--attempt-id",
                    attempt,
                    "--jobs",
                    str(jobs),
                    "--log-dir",
                    str(logs),
                    "--completion-delivery",
                    "poll",
                ]
                if adapter == "codex":
                    command += ["--model", "gpt-5.6-sol", "--reasoning", "low"]
                else:
                    command += ["--model", "sonnet", "--effort", "low"]
                environment = {
                    **os.environ,
                    "CODEX_THREAD_ID": "thread-1",
                    "AGENT_HOME": str(HERE.parent),
                    "AGENT_ARTIFACT_ROOT": str(reports),
                    "AGENT_DISPATCH_JOBS": str(jobs),
                    "AGENT_DISPATCH_CHILD": "0",
                }
                result = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    env=environment,
                    timeout=20,
                )
                self.assertEqual(
                    result.returncode, 0, result.stderr + result.stdout
                )
                self.assertIn(
                    "parent_completion_delivery=codex-native-queue",
                    result.stdout,
                )
                registry = jobs.read_text(encoding="utf-8")
                self.assertIn(
                    "parent_completion_delivery=codex-native-queue",
                    registry,
                )
                self.assertIn(f"harness={adapter}", registry)
                self.assertIn("parent_sid=thread-1", registry)

    def test_both_child_wrappers_leave_claude_parent_on_claude_adapter(self) -> None:
        for adapter in ("codex", "claude"):
            with self.subTest(adapter=adapter):
                case = self.base / f"claude-parent-{adapter}"
                repo = case / "repo"
                reports = case / ".agent_reports"
                repo.mkdir(parents=True)
                reports.mkdir()
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                jobs = case / "jobs.log"
                attempt = f"att-claude-parent-{adapter}-fixture"
                command = [
                    sys.executable,
                    str(
                        HERE.parent
                        / "adapters"
                        / adapter
                        / "bin"
                        / "dispatch-headless.py"
                    ),
                    "--register",
                    "--worktree",
                    str(repo),
                    "--slug",
                    f"claude-parent-{adapter}",
                    "--capability",
                    "autopilot-code",
                    "--capability-mode",
                    "dev",
                    "--intensity",
                    "standard",
                    "--dispatch-depth",
                    "1",
                    "--worker-type",
                    "owner",
                    "--parent-harness",
                    "claude",
                    "--parent-session-id",
                    "claude-session-1",
                    "--attempt-id",
                    attempt,
                    "--jobs",
                    str(jobs),
                    "--log-dir",
                    str(case / "logs"),
                    "--completion-delivery",
                    "poll",
                ]
                if adapter == "codex":
                    command += ["--model", "gpt-5.6-sol", "--reasoning", "low"]
                else:
                    command += ["--model", "sonnet", "--effort", "low"]
                inherited = {
                    key: value
                    for key, value in os.environ.items()
                    if key not in {"CODEX_THREAD_ID", "CODEX_SESSION_ID"}
                }
                environment = {
                    **inherited,
                    "CLAUDE_CODE_SESSION_ID": "claude-session-1",
                    "AGENT_HOME": str(HERE.parent),
                    "AGENT_ARTIFACT_ROOT": str(reports),
                    "AGENT_DISPATCH_CHILD": "0",
                }
                result = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    env=environment,
                    timeout=20,
                )
                self.assertEqual(
                    result.returncode, 0, result.stderr + result.stdout
                )
                self.assertIn(
                    "parent_completion_delivery=claude-parent-runtime",
                    result.stdout,
                )
                registry = jobs.read_text(encoding="utf-8")
                self.assertIn(
                    "parent_completion_delivery=claude-parent-runtime",
                    registry,
                )
                self.assertIn(f"harness={adapter}", registry)


if __name__ == "__main__":
    unittest.main()
