#!/usr/bin/env python3
"""Shared supervisor, refusal and retained manifest behavior."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
import sys
import time
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))


import dispatch_completion_join as JOIN  # noqa: E402
import dispatch_contract as CONTRACT  # noqa: E402
from stage_session_contract import (  # noqa: E402
    StageSessionError,
    load_manifest,
)


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "utilities" / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


CLAUDE_HARNESS = _load("subsession_claude_harness", "claude_session_supervisor.test.py")
CODEX_HARNESS = _load("subsession_codex_harness", "codex_app_server_supervisor.test.py")


class SupervisorEdgeAcceptanceTest(unittest.TestCase):
    def _harness(self, runtime: str):
        module = CLAUDE_HARNESS if runtime == "claude" else CODEX_HARNESS
        cls = module.ClaudeSessionSupervisorTest if runtime == "claude" else module.CodexAppServerSupervisorTest
        name = (
            "test_resume_uses_same_session_once_after_join"
            if runtime == "claude"
            else "test_runtime_wait_has_no_model_activity_until_exact_join_is_ready"
        )
        harness = cls(name)
        harness.setUp()
        return harness

    @staticmethod
    def _refusal_row(parent_attempt_id):
        return (
            "2026-09-10T00:00:01Z\tdone\t/repo\t/wt\trefused\t"
            "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,launch_claimed=0,"
            "launch_outcome=never-launched,launch_started=0,"
            "classifier_source=subsession-chain-refusal-v1,failure_class=cancelled,"
            "note=subsession-batch-registration-incomplete,attempt_id=att-refused,"
            f"parent_attempt_id={parent_attempt_id}\n"
        )

    def test_refusal_settled_only_with_and_without_runtime_wait_never_joins(self):
        for runtime in ("claude", "codex"):
            for waits in (False, True):
                with self.subTest(runtime=runtime, waits=waits):
                    harness = self._harness(runtime)
                    try:
                        owner = (
                            CLAUDE_HARNESS.owner_row(harness.lease)
                            if runtime == "claude" else CODEX_HARNESS.owner_row(harness.lease)
                        )
                        module = CLAUDE_HARNESS if runtime == "claude" else CODEX_HARNESS
                        harness.jobs.write_text(owner + self._refusal_row(module.PARENT), encoding="utf-8")
                        result = harness.run_supervisor(**({} if waits else {"FAKE_NO_CHILD": "1"}))
                        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                        trace = [
                            json.loads(line)
                            for line in harness.trace.read_text(encoding="utf-8").splitlines()
                        ]
                        self.assertFalse(any(row["event"] == "join-start" for row in trace))
                        if waits:
                            self.assertEqual(
                                len([row for row in trace if row["event"] == "turn-start"]), 2
                            )
                    finally:
                        harness.doCleanups()

    def test_owner_is_told_which_parallel_slice_did_not_pass(self):
        for runtime, module in (("claude", CLAUDE_HARNESS), ("codex", CODEX_HARNESS)):
            for passes in (False, True):
                with self.subTest(runtime=runtime, passes=passes):
                    harness = self._harness(runtime)
                    try:
                        child = module.child_row().rstrip("\n") + (
                            ",session_chain_id=ssc-fixture,subsession_mode=parallel,"
                            "subsession_index=1,subsession_count=2\n")
                        harness.jobs.write_text(module.owner_row(harness.lease) + child, encoding="utf-8")
                        if not passes:
                            script = harness.join.read_text(encoding="utf-8")
                            settled = "failure_class=pass,note=completed-supervisor"
                            self.assertIn(settled, script)
                            harness.join.write_text(script.replace(
                                settled, "failure_class=fail,note=dead-worker-fail"), encoding="utf-8")
                        result = harness.run_supervisor()
                        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                        turns = [row for row in map(json.loads, harness.trace.read_text().splitlines())
                                 if row["event"] == "turn-start"]
                        self.assertEqual(len(turns), 2, turns)
                        line = "Slices of ssc-fixture that did not pass: att-child=dead-worker-fail."
                        self.assertEqual(turns[1]["prompt"].count(line), 0 if passes else 1)
                    finally:
                        harness.doCleanups()

    def test_repeated_deadlines_preserve_both_supervisors(self):
        verdicts = {}
        for runtime in ("claude", "codex"):
            harness = self._harness(runtime)
            try:
                owner = (
                    CLAUDE_HARNESS.owner_row(harness.lease)
                    if runtime == "claude" else CODEX_HARNESS.owner_row(harness.lease)
                )
                child = CLAUDE_HARNESS.child_row() if runtime == "claude" else CODEX_HARNESS.child_row()
                harness.jobs.write_text(owner + child, encoding="utf-8")
                timeout_join = harness.base / "always_timeout.py"
                timeout_join.write_text(textwrap.dedent("""
                    import json, sys
                    parent = sys.argv[sys.argv.index('--parent-attempt-id') + 1]
                    attempts = [sys.argv[i + 1] for i, value in enumerate(sys.argv) if value == '--attempt-id']
                    print(json.dumps({'schema_version': 2, 'state': 'timeout', 'parent_attempt_id': parent,
                        'children': [{'attempt_id': attempt, 'status': 'open', 'readiness': 'pending',
                                      'reason': 'process-alive', 'required_action': 'complete-open'}
                                     for attempt in attempts]}))
                """), encoding="utf-8")
                command = harness.command_with_join(timeout_join) + [
                    "--max-join-reparks", "1", "--join-timeout", "0.25",
                ]
                env = (
                    harness.child_env(FAKE_TRACE=str(harness.trace))
                    if runtime == "claude" else {
                        **os.environ, "FAKE_TRACE": str(harness.trace),
                        "AGENT_ARTIFACT_ROOT": str(harness.artifact_root),
                    }
                )
                log_path = harness.base / "repark-events.jsonl"
                with log_path.open("w", encoding="utf-8") as log:
                    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=log,
                                               stderr=subprocess.PIPE, text=True, env=env)
                    try:
                        process.stdin.write("initial assignment")
                        process.stdin.close()
                        process.stdin = None
                        deadline = time.monotonic() + 12
                        while process.poll() is None and time.monotonic() < deadline:
                            if log_path.read_text().count("dispatch.supervisor.reparked") >= 2:
                                break
                            time.sleep(0.05)
                        self.assertIsNone(process.poll(), runtime)
                    finally:
                        process.terminate()
                        _, err = process.communicate(timeout=5)
                out = log_path.read_text()
                verdicts[runtime] = out + err
                self.assertGreaterEqual(out.count("dispatch.supervisor.reparked"), 2)
                self.assertNotIn("join-timeout-repark-exceeded", verdicts[runtime])
            finally:
                harness.doCleanups()
        self.assertEqual(
            ["join-timeout-repark-exceeded" in verdicts[name] for name in ("claude", "codex")],
            [False, False],
        )


class RefusedChainCloseTest(unittest.TestCase):
    def _fields(self, attempt: str, **values):
        metadata = {"attempt_id": attempt, "launch_started": "0", "launch_claimed": "0"}
        metadata.update(values)
        encoded = ",".join(f"{key}={value}" for key, value in metadata.items())
        return ["ts", "open", "/repo", "/wt", "slice", encoded]

    def test_reaped_claimed_pid_and_started_rows_are_not_never_started(self):
        self.assertTrue(CONTRACT.attempt_row_never_started(self._fields("att-open")))
        self.assertFalse(CONTRACT.attempt_row_never_started(
            self._fields("att-reaped", launch_outcome="reaped-before-publish")
        ))
        self.assertFalse(CONTRACT.attempt_row_never_started(
            self._fields("att-claimed", launch_claimed="1", launch_outcome="never-launched")
        ))
        self.assertFalse(CONTRACT.attempt_row_never_started(
            self._fields("att-pid", pid="123", launch_outcome="never-launched")
        ))
        self.assertFalse(CONTRACT.attempt_row_never_started(
            self._fields("att-started", launch_started="1")
        ))


class SubsessionDeliveryClassificationTest(unittest.TestCase):
    def test_completed_subsession_classification_is_additive(self):
        state = JOIN.CurrentDeliveryState(
            marker=None, marker_digest="", row_revision="r", row_digest="d",
            status="done", verdict="PASS", quiescent=True, owned_children=0,
            advanced=False, completion_proven=True,
        )
        self.assertEqual(JOIN.delivery_classification(state), "success")


class RuntimeWaitPartitionTest(unittest.TestCase):
    def _row(self, attempt: str, *, refusal: bool = False, claimed: str = "0"):
        metadata = {
            "attempt_id": attempt, "launch_started": "0",
            "launch_claimed": claimed,
        }
        if refusal:
            metadata.update({
                "classifier_source": "subsession-chain-refusal-v1",
                "launch_outcome": "never-launched",
            })
        raw = "\t".join([
            "ts", "done", "/repo", "/wt", attempt,
            ",".join(f"{key}={value}" for key, value in metadata.items()),
        ])
        return JOIN.ChildRow(1, "done", attempt, attempt, raw, metadata)

    def test_only_refusal_settled_is_not_joinable_and_claimed_refusal_is_retained(self):
        rows = [self._row("att-refused", refusal=True), self._row("att-claimed", refusal=True, claimed="1")]
        partition = JOIN.partition_runtime_wait_children(
            Path("/unused/jobs.log"), "att-owner", rows, {"att-refused", "att-claimed"},
        )
        self.assertEqual(partition.refusal_settled, frozenset({"att-refused"}))
        self.assertEqual(partition.joinable, frozenset({"att-claimed"}))


class SubsessionManifestLengthTest(unittest.TestCase):
    def _manifest(self, base: Path, mode: str, count: int) -> Path:
        worktree = base / "worktree"
        (worktree / "source").mkdir(parents=True)
        route = {
            "route_id": "rt-length", "route_hash": "sha256:" + "1" * 64,
            "cwd": str(worktree),
            "nodes": [{"id": "execute", "completion_gate": "code-execute",
                        "write_scope": ["source/**"],
                        "subdivision": {"max_slices": 4, "disjointness": "exact-fixed-files"}}],
        }
        route_path = base / "route.json"
        route_path.write_text(json.dumps(route), encoding="utf-8")
        sessions = []
        for index in range(1, count + 1):
            brief = base / f"brief-{index}.md"
            brief.write_text("brief\n", encoding="utf-8")
            file = worktree / "source" / f"slice-{index}.py"
            file.write_text("# slice\n", encoding="utf-8")
            sessions.append({
                "subsession_id": f"ss-length-{index}", "attempt_id": f"att-length-{index}",
                "adapter": "claude", "slug": f"slice-{index}",
                "phase_brief": str(brief), "narrow_verify": "true",
                "expected_round_trips": 1, "fixed_files": [str(file)],
            })
        path = base / f"{mode}-{count}.json"
        path.write_text(json.dumps({
            "schema_version": 1, "kind": "stage-session-chain", "chain_id": f"ssc-length-{mode}",
            "mode": mode, "worktree": str(worktree), "route_file": str(route_path),
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "route_node": "execute", "completion_gate": "code-execute", "sessions": sessions,
        }), encoding="utf-8")
        return path

    def test_serial_1_through_16_are_valid_and_parallel_cap_remains_4(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for count in range(1, 17):
                path = self._manifest(base / f"s{count}", "serial", count)
                route = json.loads((path.parent / "route.json").read_text())
                route["_route_file"] = str(path.parent / "route.json")
                node = route["nodes"][0]
                self.assertEqual(len(load_manifest(path, route=route, node=node)["sessions"]), count)
            path = self._manifest(base / "parallel", "parallel", 5)
            route = json.loads((path.parent / "route.json").read_text())
            route["_route_file"] = str(path.parent / "route.json")
            node = route["nodes"][0]
            with self.assertRaisesRegex(StageSessionError, "parallel-session-count-invalid"):
                load_manifest(path, route=route, node=node)


if __name__ == "__main__":
    unittest.main()
