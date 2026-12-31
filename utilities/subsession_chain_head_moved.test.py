#!/usr/bin/env python3
"""A descendant HEAD remains valid for a route sub-session."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


ROUTE = _load("capability_route_for_head_moved_fixture", ROOT / "utilities" / "capability-route.py")
GUARD = _load("worker_route_guard_for_head_moved_fixture", ROOT / "utilities" / "worker-route-guard.py")

ALL = [
    "atomic-outcome", "known-scope", "no-shared-contract", "no-resource-run",
    "no-artifact-handoff", "no-independent-verifier", "focused-verification",
]


def _dispatch(worktree):
    return {
        "tuples": [{
            "parent_harness": "codex", "parent_transport": "headless",
            "parent_sandbox": "workspace-write", "child_harness": "codex",
            "launch_authority": "conductor", "status": "supported",
            "probe_source": "fixture", "probe_time": "2026-07-16T00:00:00Z",
            "failure_class": "", "checked_worktree": str(Path(worktree).resolve()),
            "failure_scope": "none", "codex_command": "ok", "retry_on_isolated_worktree": 0,
        }],
        "native_subagent": [],
    }


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "fixture@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Fixture"], check=True)
    (repo / "x").write_text("a")
    subprocess.run(["git", "-C", str(repo), "add", "x"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "a"], check=True)


def _compile_route(repo: Path) -> dict:
    gate = {
        "spec_read": {"satisfied": True, "source": "prd-sha256"},
        "drift_verdict": "within-spec", "workflow_mode": "tracked",
        "artifact_guard": {"satisfied": True, "source": "conductor"},
    }
    return ROUTE.compile_route(
        "autopilot-code", "dev", "strong", repo, repo, predicates=ALL,
        signals=["shared-contract"], transport="headless", tracking="tracked",
        tracked_gate_evidence=gate, dispatch_evidence=_dispatch(repo),
    )


def _write_registry_row(
    jobs_path: Path, *, status: str, route_id: str, node_id: str, attempt_id: str,
    session_chain_id: str, subsession_index: int, subsession_count: int,
    note: str = "", failure_class: str = "",
) -> None:
    fields = {
        "route_id": route_id, "route_node": node_id, "attempt_id": attempt_id,
        "subsession_id": f"ss-{subsession_index}",
        "subsession_purpose": "planned", "subsession_mode": "serial",
        "session_chain_id": session_chain_id, "stage_authority": "0",
        "subsession_index": str(subsession_index), "subsession_count": str(subsession_count),
    }
    if note:
        fields["note"] = note
    if failure_class:
        fields["failure_class"] = failure_class
    pipe = ",".join(f"{key}={value}" for key, value in fields.items())
    line = "\t".join(["2026-08-30T00:00:00Z", status, "repo", "worktree", "slug", pipe])
    with jobs_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


class ChainHeadMovedGuardAcceptanceTest(unittest.TestCase):
    """`worker-route-guard.py`'s `planned_subsession_ok` side: exact ci-green
    reproduction (plan.md §4.6 table)."""

    CHAIN_ID = "chain-head-moved-fixture"

    def _prep(self, td, *, prior_note="completed-supervisor"):
        repo = Path(td) / "repo"
        _init_repo(repo)
        route = _compile_route(repo)
        # Slice 1's own work: a commit that moves HEAD to a first-parent
        # descendant of route["source_commit"] -- exactly ci-green's defect.
        (repo / "x").write_text("b")
        subprocess.run(["git", "-C", str(repo), "commit", "-am", "b", "-q"], check=True)
        path = Path(td) / "route.json"
        path.write_text(json.dumps(route))
        jobs = Path(td) / "jobs.log"
        jobs.write_text("")
        _write_registry_row(
            jobs, status="done", route_id=route["route_id"], node_id="execute",
            attempt_id="att-slice-1", session_chain_id=self.CHAIN_ID,
            subsession_index=1, subsession_count=4,
            note=prior_note, failure_class="pass",
        )
        # Slice 2's own row: the pre-registration this whole mechanism rests
        # on -- it exists in the registry *before* slice 2's validate call,
        # exactly as WP5's all-or-nothing register loop guarantees.
        _write_registry_row(
            jobs, status="open", route_id=route["route_id"], node_id="execute",
            attempt_id="att-slice-2", session_chain_id=self.CHAIN_ID,
            subsession_index=2, subsession_count=4,
        )
        return repo, route, path, jobs

    def test_slice_2_validate_passes_via_descendant_lineage_despite_head_move(self):
        with tempfile.TemporaryDirectory() as td:
            repo, route, path, jobs = self._prep(td)
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs)}):
                _, node, _ = GUARD.validate_route_contract(
                    path, "execute", repo, repo, current_attempt="att-slice-2",
                )
            self.assertEqual(node["id"], "execute")

    def test_head_move_passes_with_no_registry_or_agent_dispatch_jobs_at_all(self):
        # SD-156: the registry rows this class used to write (slice 1's own
        # note, slice 2's pre-registration) are no longer read by the launch
        # guard at all -- a descendant HEAD passes even with an empty
        # registry and `AGENT_DISPATCH_JOBS` unset entirely. What the WP5/WP6
        # regression actually needs covered (a moved HEAD from an earlier
        # slice's commit does not stale the next slice) survives on the
        # lineage verdict alone.
        with tempfile.TemporaryDirectory() as td:
            repo, route, path, jobs = self._prep(td)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_DISPATCH_JOBS", None)
                _, node, _ = GUARD.validate_route_contract(
                    path, "execute", repo, repo, current_attempt="att-slice-2",
                )
            self.assertEqual(node["id"], "execute")


if __name__ == "__main__":
    unittest.main()
