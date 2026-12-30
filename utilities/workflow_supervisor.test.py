#!/usr/bin/env python3
"""Acceptance suite for the portable tracked-workflow continuation contract.

Every test here maps to one clause of `core/WORKFLOW.md §0.6` / `OPERATIONS §5.12`,
and the resource continuation cases exercise a run that finished training
while nothing owned evaluation must now either be refused at compile or carried
forward by the supervisor.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import copy
import fcntl
import importlib.util
import io
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_pending_delivery as PENDING  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))

import workflow_state as WS  # noqa: E402
import capability_topology as TOPO  # noqa: E402
import dispatch_contract as DC  # noqa: E402
import fixture_processes  # noqa: E402
sys.path.insert(0, str(ROOT / "tools" / "memory" / "tests"))
from tidy_isolation import memory_fixture_env  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402


# Completing nodes here must not launch detached open-cycle checkpoints into
# fixture roots, including from CLI subprocesses this suite spawns.
os.environ.setdefault("AGENT_ARTIFACT_CHECKPOINT", "off")


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules, so register before exec.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


SUP = _load("workflow_supervisor", "utilities/workflow-supervisor.py")
ROUTE = _load("capability_route", "utilities/capability-route.py")
RUNNER_CLI = ROOT / "utilities" / "resource-runner.py"

GATE = {
    "spec_read": {"satisfied": True, "source": "fixture-prd-sha256"},
    "drift_verdict": "within-spec",
    "workflow_mode": "tracked",
    "artifact_guard": {"satisfied": True, "source": "fixture-prechecked"},
}


def nested_tuple(worktree, parent="claude", child="codex"):
    sandbox = ROUTE.WRAPPER_PARENT_SANDBOXES[parent][0]
    return {
        "parent_harness": parent, "parent_transport": "headless",
        "parent_sandbox": sandbox, "child_harness": child,
        "launch_authority": "conductor", "status": "supported",
        "probe_source": "fixture-probe", "probe_time": "2026-08-04T00:00:00Z",
        "failure_class": "",
        "checked_worktree": str(Path(worktree).resolve()), "failure_scope": "none",
        "codex_command": "ok" if child == "codex" else "not-applicable",
        "retry_on_isolated_worktree": 0,
    }


def dispatch_evidence(worktree):
    return {"tuples": [nested_tuple(worktree, "claude", "claude"), nested_tuple(worktree, "claude", "codex")],
            "native_subagent": []}


def compile_fixture(capability, capability_mode, cwd, signals):
    return ROUTE.compile_route(
        capability, capability_mode, "standard", cwd, cwd,
        predicates=[], signals=signals, transport="headless",
        transport_evidence="fixture", inline_reason=None, tracking="tracked",
        tracked_gate_evidence=copy.deepcopy(GATE),
        dispatch_evidence=dispatch_evidence(cwd),
    )


class WorkflowFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        # Both workflow-supervisor and work-start answer tests share this fixture.
        # A real release spawns tidy_decisions; never inherit the caller's store.
        memory_environment = mock.patch.dict(os.environ, memory_fixture_env(self.base))
        memory_environment.start()
        self.addCleanup(memory_environment.stop)
        self.workflow_root = self.base / "workflow"
        self._previous = os.environ.get("AGENT_WORKFLOW_ROOT")
        os.environ["AGENT_WORKFLOW_ROOT"] = str(self.workflow_root)
        # `terminal_gate_state()` now reads completion markers through
        # `capability-route.py`'s `resolve_agent_home()`; pin AGENT_HOME to an isolated
        # temp dir (with the fixture `core/CORE.md` `resolve_agent_home()` requires to
        # honor the override) so gate reads never touch the real installed home.
        self.agent_home = self.base / "agent-home"
        (self.agent_home / "core").mkdir(parents=True)
        (self.agent_home / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        self._previous_agent_home = os.environ.get("AGENT_HOME")
        os.environ["AGENT_HOME"] = str(self.agent_home)
        # `release_actor_kind()` reads the ambient dispatch env, so a test run
        # launched *from* a registered worker would otherwise classify every
        # fixture release as `headless-owner`. Tests opt in explicitly instead.
        self._previous_dispatch = {
            key: os.environ.get(key)
            for key in ("AGENT_DISPATCH_REGISTERED_WORKER", "AGENT_DISPATCH_ATTEMPT_ID",
                        "AGENT_OWNER_ROUTE_FILE", "AGENT_DISPATCH_JOBS")
        }
        for key in self._previous_dispatch:
            os.environ.pop(key, None)
        # A fixture run must never name the caller's own session, state root, or
        # terminal pane: a run started from a live session recorded that session as
        # its notice recipient, and fixture run h0-a2's `experiment final` notice
        # reached it (2026-10-28). tools/run-tests.py never passes these either.
        import session_identity
        inherited = [name for names in session_identity.session_env().values() for name in names]
        inherited += [*session_identity.HARNESS_ENV, "HARNESS_STATE_ROOT", "TMUX", "TMUX_PANE",
                      *(key for key in os.environ if key.startswith("HERDR_"))]
        self._previous_session = {key: os.environ.pop(key) for key in inherited if key in os.environ}
        self.addCleanup(self._restore)
        self.addCleanup(self.tmp.cleanup)
        # A detached successor (`arm --successor-command`) can still be writing its
        # marker into the fixture root when the temp dir is removed (Errno 39,
        # CI 2026-09-26). Registered after the temp-dir cleanup so it runs first.
        self.addCleanup(fixture_processes.reap, str(self.base))

    def _restore(self):
        if self._previous is None:
            os.environ.pop("AGENT_WORKFLOW_ROOT", None)
        else:
            os.environ["AGENT_WORKFLOW_ROOT"] = self._previous
        if self._previous_agent_home is None:
            os.environ.pop("AGENT_HOME", None)
        else:
            os.environ["AGENT_HOME"] = self._previous_agent_home
        for key, value in self._previous_dispatch.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        os.environ.update(self._previous_session)

    # -- fixtures -------------------------------------------------------------
    @contextlib.contextmanager
    def nested_base(self, *, retain=False):
        """A nested fixture root removed only after its own detached writers.

        A nested TemporaryDirectory is deleted while a writer the fixture
        started may still hold it as its state root (Errno 39 on CI). Reap by
        both the raw and the resolved path -- a producer records the resolved
        state root -- before the directory goes away. `retain=True` registers
        one reap+cleanup now, so cleanups a test body adds later (retiring its
        owner leases) run first, as `retained_subfixture()` documents.
        """
        directory = tempfile.TemporaryDirectory(dir=self.base)
        nested = Path(directory.name)

        def reap_and_remove():
            for marker in {str(nested), os.path.realpath(nested)}:
                fixture_processes.reap(marker)
            directory.cleanup()

        if retain:
            self.addCleanup(reap_and_remove)
            with mock.patch.object(self, "base", nested):
                yield nested
            return
        try:
            with mock.patch.object(self, "base", nested):
                yield nested
        finally:
            reap_and_remove()

    def write_route(self, nodes, route_id="rt-fixture0000000", route_hash="sha256:fixture"):
        route = {
            "schema_version": 2, "route_id": route_id, "route_hash": route_hash,
            "capability": "autopilot-lab", "capability_mode": "setup",
            "effective_intensity": "standard", "cwd": str(self.base),
            "human_gates": [], "human_gate_bindings": [], "nodes": nodes,
        }
        path = self.base / f"{route_id}.json"
        path.write_text(json.dumps(route, indent=2), encoding="utf-8")
        return route, path

    def _two_stage_nodes(self, continuation=None):
        return [
            {"id": "run", "kind": "resource-runner", "depends_on": [],
             "outputs": ["run.json"], "write_scope": ["run.json"],
             "completion_gate": "fixture-run",
             "continuation": continuation or {"kind": "supervised"}},
            {"id": "verify", "kind": "review-worker", "depends_on": ["run"],
             "outputs": ["reviews/verdict.json"], "write_scope": ["reviews/**"],
             "completion_gate": "fixture-verify", "dispatch_depth": 2,
             "terminal": True, "terminal_gate": "fixture-verify"},
        ]

    def two_stage_route(self, continuation=None, human_gate=None,
                        route_id="rt-fixture0000000", route_hash="sha256:fixture"):
        nodes = self._two_stage_nodes(continuation)
        route, path = self.write_route(nodes, route_id=route_id, route_hash=route_hash)
        if human_gate:
            route["human_gates"] = [human_gate]
            route["human_gate_bindings"] = [
                {"gate": human_gate, "node": "verify", "position": "entry"}]
            path.write_text(json.dumps(route, indent=2), encoding="utf-8")
        return route, path

    def owner_registry(self, route_id="rt-fixture0000000", *,
                       attempt_id="att-fixtureowner0001",
                       session_id="sess-fixture-depth0",
                       recipient_kind="claude-parent-runtime"):
        """A depth-1 owner row plus the dispatch state root the gate record lands in.

        SD-123 (8): the recipient of a gate is the depth-0 session that opened the
        route, and the only place naming it is the owner's registry row
        (`parent_sid`) -- the route record's `owner_attempt_id` is `-` for a
        standard+ route compiled by that session.
        """
        state_root = self.base / "dispatch"
        state_root.mkdir(parents=True, exist_ok=True)
        jobs = state_root / "jobs.log"
        metadata = ",".join([
            f"attempt_id={attempt_id}", f"parent_sid={session_id}",
            f"parent_completion_delivery={recipient_kind}", "dispatch_depth=1",
            "worker_type=owner", f"owner_route_id={route_id}", "harness=claude",
            "registered_worker=1", "execution_surface=registered-headless",
        ])
        jobs.write_text(
            "\t".join(["2026-09-03T00:00:00Z", "open", str(self.base), str(self.base),
                       "fixture-owner", metadata]) + "\n",
            encoding="utf-8",
        )
        return jobs, session_id, attempt_id

    def block_gate(self, path, gate, jobs=None, artifact="shards/frame/frame-summary.json",
                   route_id="rt-fixture0000000"):
        if jobs is None:
            jobs, _session, _attempt = self.owner_registry(route_id=route_id)
        result = SUP.main(["gate", "--route", str(path), "--gate", gate, "--block",
                           "--jobs", str(jobs), "--artifact", artifact])
        # Legacy no-`--jobs` test calls intentionally exercise the documented
        # AGENT_WORKFLOW_ROOT path after the explicit writer. Point that ambient
        # authority at the same hermetic fixture ledger; production actors must
        # pass `--jobs` to cross environments, covered separately below.
        os.environ["AGENT_WORKFLOW_ROOT"] = str(Path(jobs).parent / "workflow")
        return jobs, result

    def resource_registry(self, *, exit_code=0, pid=None, starttime=None,
                          command_hash=None, status="running", sentinel=True):
        """A registry row plus a real sentinel, so evidence is genuinely readable."""
        registry = self.base / "resource-runs.json"
        sentinel_path = self.base / "run.log.exit"
        if sentinel and exit_code is not None:
            sentinel_path.write_text(str(exit_code), encoding="utf-8")
        row = {
            "run_id": "fixture-run", "pid": pid if pid is not None else 999999999,
            "starttime": starttime or "1",
            "command_hash": command_hash or "0" * 64,
            "process_group": pid if pid is not None else 999999999,
            "cwd": str(self.base), "log": str(self.base / "run.log"),
            "sentinel": str(sentinel_path), "command": ["true"],
            "route": None, "node": "run", "status": status,
            "started_at": time.time() - 60,
        }
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": row}},
                                       indent=2), encoding="utf-8")
        return registry

    def arm(self, route_path, registry, *, node="run", command=None, extra=()):
        marker = self.base / "successor-started"
        # The successor is detached, so it can outlive the fixture teardown; a missing
        # temp dir then is teardown noise, not a defect.
        argv = command or [
            sys.executable, "-c",
            f"import contextlib\nwith contextlib.suppress(OSError):\n"
            f"    open({str(marker)!r},'a').write('x')",
        ]
        args = [
            "arm", "--route", str(route_path), "--node", node,
            "--predecessor-kind", "resource", "--predecessor-id", "fixture-run",
            "--resource-registry", str(registry),
            "--successor-command", json.dumps(argv),
            *extra,
        ]
        SUP.main(args)
        return marker

    def arm_external(self, route_path, registry, *, node="run", extra=()):
        """Arm a supervised watch with no way to start the successor -- the exact
        detached resource shape: another checked surface is declared to own the start, and
        nothing actually starts it."""
        SUP.main([
            "arm", "--route", str(route_path), "--node", node,
            "--predecessor-kind", "resource", "--predecessor-id", "fixture-run",
            "--resource-registry", str(registry), "--successor-external", *extra,
        ])

    class _SurveyArgs:
        def __init__(self, artifact_root, stale_after_seconds, json_output):
            self.artifact_root = str(artifact_root)
            self.stale_after_seconds = stale_after_seconds
            self.json = json_output

    def run_survey(self, artifact_root=None, *, stale_after_seconds=None):
        args = self._SurveyArgs(
            artifact_root if artifact_root is not None else self.base,
            stale_after_seconds if stale_after_seconds is not None else SUP.DEFAULT_STALE_AFTER_SECONDS,
            True,
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.cmd_survey(args)
        return code, json.loads(buf.getvalue())


# ---------------------------------------------------------------------------
# A. the portable state machine
# ---------------------------------------------------------------------------
class FixtureIsolationTest(unittest.TestCase):
    def test_fixture_hides_the_callers_session_and_pane_until_cleanup(self):
        caller = {"CLAUDE_CODE_SESSION_ID": "caller-session", "CODEX_THREAD_ID": "caller-thread",
                  "AGENT_DISPATCH_CALLER_HARNESS": "claude", "HERDR_PANE_ID": "caller-pane",
                  "HERDR_SOCKET_PATH": "/nonexistent/herdr.sock",
                  "HARNESS_STATE_ROOT": "/nonexistent/live-state", "TMUX_PANE": "%9"}
        with mock.patch.dict(os.environ, caller):
            fixture = WorkflowFixture("run")
            fixture.setUp()
            try:
                self.assertEqual({key: os.environ.get(key) for key in caller},
                                 dict.fromkeys(caller))
            finally:
                fixture.doCleanups()
            self.assertEqual({key: os.environ.get(key) for key in caller}, caller)


class TestStateMachine(WorkflowFixture):
    def test_complete_is_reachable_only_through_terminal_verify(self):
        self.assertTrue(WS.can_transition("TERMINAL_VERIFY", "COMPLETE"))
        for state in ("RUNNING", "STAGE_SUCCEEDED", "NEXT_REGISTERED", "NEXT_RUNNING",
                      "READY", "CREATED"):
            self.assertFalse(WS.can_transition(state, "COMPLETE"),
                             f"{state} must not reach COMPLETE directly")

    def test_human_gate_never_advances_automatically(self):
        for target in ("STAGE_SUCCEEDED", "NEXT_REGISTERED", "NEXT_RUNNING",
                       "TERMINAL_VERIFY", "COMPLETE"):
            self.assertFalse(WS.can_transition("BLOCKED_HUMAN_GATE", target))
        self.assertTrue(WS.can_transition("BLOCKED_HUMAN_GATE", "RUNNING"))

    def test_terminal_states_are_absorbing(self):
        for state in ("COMPLETE", "FAILED_TERMINAL", "CANCELLED"):
            self.assertEqual(WS.vocabulary()["transitions"][state], ())

    def test_journal_is_the_source_of_truth_after_a_crash(self):
        ledger = WS.WorkflowLedger("rt-crash0000000000", "sha256:x")
        ledger.record("a", "RUNNING")
        ledger.record("a", "STAGE_SUCCEEDED")
        ledger.state_path.unlink()
        recovered = ledger.state()
        self.assertEqual(recovered["nodes"]["a"]["state"], "STAGE_SUCCEEDED")
        self.assertTrue(ledger.state_path.is_file())

    def test_torn_journal_line_is_dropped_not_guessed(self):
        ledger = WS.WorkflowLedger("rt-torn00000000000", "sha256:x")
        ledger.record("a", "RUNNING")
        with ledger.journal_path.open("a", encoding="utf-8") as handle:
            handle.write('{"node": "b", "state": "STAGE_SUC')
        self.assertEqual(set(ledger.state()["nodes"]), {"a"})

    def test_illegal_node_transition_is_refused(self):
        ledger = WS.WorkflowLedger("rt-illegal00000000", "sha256:x")
        ledger.record("a", "FAILED_TERMINAL")
        with self.assertRaises(WS.WorkflowStateError):
            ledger.record("a", "STAGE_SUCCEEDED")


# ---------------------------------------------------------------------------
# B. supervisor advance semantics
# ---------------------------------------------------------------------------
class TestSupervisorAdvance(WorkflowFixture):
    def test_legacy_launching_without_identity_or_sentinel_settles_failure(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=None, sentinel=False, status="launching")
        data = json.loads(registry.read_text())
        for key in ("pid", "starttime", "command_hash"):
            data["runs"]["fixture-run"].pop(key)
        registry.write_text(json.dumps(data))
        self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        with mock.patch.object(SUP, "_start_successor") as launch:
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "halt-failed")
        self.assertTrue(result[0]["evidence"]["terminal"])
        self.assertFalse(result[0]["evidence"]["succeeded"])
        self.assertEqual(ledger.state()["workflow_state"], "FAILED_RETRYABLE")
        self.assertEqual(json.loads(registry.read_text())["runs"]["fixture-run"]["status"], "failed")
        self.assertEqual(launch.call_count, 0)
        self.assertEqual(ledger.claims(), {})

    def _resume_fixture(self, *, ordinary=False):
        router = SUP.route_module()
        candidates = {"candidates": [{"harness": "codex", "transport": "headless",
            "surface": "registered-headless", "status": "supported", "probe_source": "fixture",
            "probe_time": "2026-10-05T00:00:00Z"}]}
        if ordinary:
            route = compile_fixture("autopilot-lab", "setup", str(self.base), ["resource-run"])
            node = "full-run"
        else:
            route = router.compose_route(capability="autopilot-lab", capability_mode="setup", shape="direct",
                graph="resume-run,run-verify", slug="resume-fixture", cwd=self.base, artifact_root=self.base,
                registered_headless_evidence=candidates, unassigned=True)
            node = "resume-run"
        path = self.base / "resume-route.json"
        path.write_text(json.dumps(route))
        jobs = self.base / "jobs.log"
        jobs.write_text("")
        registry = self.resource_registry()
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        row.update(route=str(path), node=node, jobs=str(jobs),
                   resource_policy="supervised-owner" if ordinary else "verified-resume")
        if ordinary:
            row["owner_wait"] = {"parent_attempt_id": "att-parent", "session_id": "same-native"}
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": row}}))
        output = self.base / "artifacts"
        output.mkdir(exist_ok=True)
        (output / "run.json").write_bytes(b'{\n "payload": "fixture-resume", "count": 1, "sum": 10\n}\n')
        os.environ["AGENT_DISPATCH_JOBS"] = str(jobs)
        self.arm(path, registry, node=node, extra=("--jobs", str(jobs), "--artifact-base", str(output)))
        if ordinary:
            import dispatch_resource_wait as OWNER_RESOURCE
            ledger = SUP.ledger_for(route, jobs)
            arm_path = ledger.root / "armed/full-run.json"
            armed = json.loads(arm_path.read_bytes())
            armed.update(successor_command=None, successor_external=True,
                         resource_binding=OWNER_RESOURCE.resource_body_digest(row))
            arm_path.write_text(json.dumps(armed))
        return route, path, jobs, registry, output

    def _late_resource_artifacts_fixture(self):
        import dispatch_resource_wait as OWNER_RESOURCE
        route, path, jobs, registry, output = self._resume_fixture(ordinary=True)
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        row["parent_attempt_id"] = "att-parent"
        registry.write_text(json.dumps({"runs": {"fixture-run": row}}))
        ledger = SUP.ledger_for(route, jobs)
        arm_path = ledger.root / "armed/full-run.json"
        armed = json.loads(arm_path.read_text())
        armed["resource_binding"] = OWNER_RESOURCE.resource_body_digest(row)
        arm_path.write_text(json.dumps(armed))
        original = (output / "run.json").read_bytes()
        (output / "run.json").unlink()
        producer = output / "science.json"
        armed["declared_outputs"].append("science.json")
        arm_path.write_text(json.dumps(armed))
        waiting = SUP.poll_once(route, ledger)[0]
        self.assertEqual(waiting["action"], "wait-next-resource")
        # Historical observers recorded this exact missing-output failure. Keep
        # exercising settlement of those persisted records after the policy change.
        evidence = dict(waiting["evidence"])
        evidence.pop("awaiting_next_resource", None)
        ledger.record("full-run", "FAILED_RETRYABLE", evidence=evidence, actor="old-watch")
        ledger.set_workflow_state("FAILED_RETRYABLE", evidence={"node": "full-run"}, actor="old-watch")
        return route, path, jobs, registry, ledger, producer, original

    def _settle_resource_owner(self, route, path, jobs, *, passed=True):
        import dispatch_terminal_commit as terminal
        from types import SimpleNamespace
        request = terminal.TerminalCommitRequest(path, "att-parent", jobs, self.base)
        gates = {node: {"passed": passed} for node in WS.route_terminal_nodes(route)}
        with mock.patch.object(terminal, "_completion_request", return_value=request), \
                patch_split(terminal.dispatch_contract, "attempt_process_quiescence",
                                  return_value=terminal.dispatch_contract.ProcessQuiescence("quiescent", "fixture")), \
                patch_split(terminal, "_route_module", return_value=SimpleNamespace(
                    terminal_gate_observation=lambda *a, **kw: gates)), \
                mock.patch.object(terminal, "settle_terminal_commit",
                                  return_value=terminal.TerminalCommitResult("completed")) as commit, \
                mock.patch.object(SUP, "_start_successor") as launch:
            result = terminal.settle_owner_completion(jobs, "done", {"attempt_id": "att-parent"})
        self.assertEqual(launch.call_count, 0)
        return result, commit.call_count

    def test_owner_settlement_marker_receives_the_mapped_run_record(self):
        route, path = self.two_stage_route(route_id="rt-mapped-marker")
        mapped = "parts/autopilot-lab/full-run/run.json"
        route["nodes"][0].update(outputs=[mapped], write_scope=[mapped],
                                 part_io={"run.json": mapped})
        path.write_text(json.dumps(route))
        registry = self.resource_registry(exit_code=0)
        jobs = self.base / "jobs.log"
        jobs.write_text("")
        self.arm(path, registry, extra=["--artifact-base", str(self.base), "--jobs", str(jobs)])
        ledger = SUP.ledger_for(route, jobs)
        mapped_output = self.base / mapped
        mapped_output.parent.mkdir(parents=True, exist_ok=True)
        marker_calls = []
        route_module = SUP.route_module()

        def capture(*args, **kwargs):
            marker_calls.append(args[3])
            return None

        with mock.patch.object(SUP.RESOURCE_RESUME, "route_selected", return_value=True), \
                patch_split(route_module, "write_completion_marker", side_effect=capture):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "advanced")
        self.assertEqual(marker_calls, [mapped_output])
        self.assertFalse((self.base / "run.json").exists())

    def test_owner_settlement_resolves_late_resource_output_without_rerun(self):
        route, path, jobs, registry, ledger, producer, original = self._late_resource_artifacts_fixture()
        failure_journal = ledger.journal_path.read_bytes()
        registry_bytes = registry.read_bytes()
        producer.write_bytes(original)
        result, commits = self._settle_resource_owner(route, path, jobs)
        self.assertEqual(result.result, "completed", result)
        self.assertEqual(commits, 1)
        self.assertEqual(ledger.state()["workflow_state"], "COMPLETE")
        self.assertEqual(ledger.state()["nodes"]["full-run"]["state"], "STAGE_SUCCEEDED")
        self.assertTrue(ledger.journal_path.read_bytes().startswith(failure_journal))
        self.assertEqual(registry.read_bytes(), registry_bytes)
        self.assertEqual(producer.read_bytes(), original)
        self.assertEqual(ledger.claims(), {})
        journal = ledger.journal_path.read_bytes()
        self.assertEqual(self._settle_resource_owner(route, path, jobs)[0].result, "completed")
        self.assertEqual(ledger.journal_path.read_bytes(), journal)

    def test_owner_settlement_preserves_unresolved_resource_artifact_failure(self):
        route, path, jobs, registry, ledger, producer, original = self._late_resource_artifacts_fixture()
        journal = ledger.journal_path.read_bytes()
        result, commits = self._settle_resource_owner(route, path, jobs)
        self.assertEqual(result.result, "recoverable")
        self.assertEqual(commits, 0)
        self.assertEqual(ledger.journal_path.read_bytes(), journal)
        producer.write_bytes(original)
        self.assertEqual(self._settle_resource_owner(route, path, jobs, passed=False)[0].result, "needs-owner")
        self.assertEqual(ledger.journal_path.read_bytes(), journal)
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        Path(row["sentinel"]).write_text("7")
        self.assertEqual(self._settle_resource_owner(route, path, jobs)[0].result, "recoverable")
        self.assertEqual(ledger.journal_path.read_bytes(), journal)

    def test_owner_settlement_retries_interrupted_resource_artifact_resolution(self):
        for interrupted_state in ("READY", "RUNNING", "STAGE_SUCCEEDED"):
            with self.subTest(interrupted_state=interrupted_state), \
                    tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(self, "base", Path(directory)):
                route, path, jobs, registry, ledger, producer, original = self._late_resource_artifacts_fixture()
                failure_journal = ledger.journal_path.read_bytes()
                producer.write_bytes(original)
                record = WS.WorkflowLedger.record
                def interrupted_record(instance, node, state, **kwargs):
                    result = record(instance, node, state, **kwargs)
                    if node == "full-run" and state == interrupted_state:
                        raise OSError("fixture interruption after durable append")
                    return result
                with mock.patch.object(WS.WorkflowLedger, "record", interrupted_record):
                    self.assertEqual(self._settle_resource_owner(route, path, jobs)[0].result, "recoverable")
                self.assertEqual(self._settle_resource_owner(route, path, jobs)[0].result, "completed")
                self.assertEqual(ledger.state()["workflow_state"], "COMPLETE")
                self.assertTrue(ledger.journal_path.read_bytes().startswith(failure_journal))
                self.assertEqual(ledger.claims(), {})

    def test_owner_settlement_preserves_changed_resource_and_other_failures(self):
        route, path, jobs, registry, ledger, producer, original = self._late_resource_artifacts_fixture()
        producer.write_bytes(original)
        original_registry = registry.read_bytes()
        journal = ledger.journal_path.read_bytes()
        row = json.loads(original_registry)["runs"]["fixture-run"]
        row["parent_attempt_id"] = "att-other"
        registry.write_text(json.dumps({"runs": {"fixture-run": row}}))
        self.assertEqual(self._settle_resource_owner(route, path, jobs)[0].result, "recoverable")
        self.assertEqual(ledger.journal_path.read_bytes(), journal)
        registry.write_bytes(original_registry)
        ledger.record("run-verify", "FAILED_TERMINAL", evidence={"reason": "actual-verification-failure"})
        result, commits = self._settle_resource_owner(route, path, jobs)
        self.assertEqual(result.result, "recoverable")
        self.assertEqual(commits, 0)
        self.assertEqual(ledger.state()["workflow_state"], "FAILED_RETRYABLE")
        self.assertEqual(ledger.state()["nodes"]["run-verify"]["state"], "FAILED_TERMINAL")

    def test_resource_poll_keeps_correction_and_successor_decisions_with_owner(self):
        import dispatch_owner_input as INPUT
        route, path, jobs, registry, output = self._resume_fixture(ordinary=True)
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        row.update(resource_policy="supervised-owner", owner_wait={"parent_attempt_id":"att-parent","session_id":"same-native"})
        registry.write_text(json.dumps({"runs":{"fixture-run":row}}))
        ledger = SUP.ledger_for(route,jobs)
        arm_path = ledger.root / "armed/full-run.json"
        armed = json.loads(arm_path.read_text())
        import dispatch_resource_wait as OWNER_RESOURCE
        armed.update(successor_command=None,successor_external=True,
                     resource_binding=OWNER_RESOURCE.resource_body_digest(row))
        arm_path.write_text(json.dumps(armed))
        producer = output / "run.json"
        original = producer.read_bytes(), producer.stat().st_ino, producer.stat().st_mtime_ns
        marker_path = jobs.parent / "completion" / route["route_id"] / "full-run.json"
        self.assertFalse(SUP.RESOURCE_RESUME.route_selected(route))
        value = {"target":"exact-target","thread_id":"same-native","requests":[{"state":"queued"}]}
        with mock.patch.object(INPUT, "_locked", side_effect=AssertionError("poll must not claim owner intent")):
            result = SUP.poll_once(route,ledger)
        self.assertEqual(result[0]["action"], "wait-next-resource")
        self.assertEqual(ledger.claims(), {})
        self.assertFalse(marker_path.exists())
        self.assertEqual(ledger.state()["nodes"]["full-run"]["state"], "RUNNING")
        self.assertEqual((producer.read_bytes(), producer.stat().st_ino, producer.stat().st_mtime_ns), original)
        self.assertTrue(any(item["state"] == "queued" for item in value["requests"]))
        self.assertEqual((producer.read_bytes(), producer.stat().st_ino, producer.stat().st_mtime_ns), original)
        self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")

    def test_independent_watch_before_owned_reap_preserves_success_until_owner_start(self):
        import dispatch_resource_wait as OWNER_RESOURCE
        route, path, jobs, registry, output = self._resume_fixture()
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        sentinel = Path(row["sentinel"])
        sentinel.unlink()
        proc = subprocess.Popen(["/bin/sh", "-c",
            'cat >/dev/null; printf 0 > "$1"', "wrapper", str(sentinel)],
            stdin=subprocess.PIPE, start_new_session=True)
        try:
            identity = SUP.RR.proc_identity(proc.pid)
            identity_deadline = time.monotonic() + 5
            while identity is None:
                self.assertLess(time.monotonic(), identity_deadline, "wrapper identity unavailable")
                time.sleep(0.005)
                identity = SUP.RR.proc_identity(proc.pid)
            self.assertIsNotNone(identity)
            namespace = os.readlink("/proc/self/ns/pid")
            row.update(**identity, process_group=proc.pid, pid_namespace=namespace,
                resource_policy="supervised-owner", launch_state="started",
                owner_wait={"parent_attempt_id": "att-parent", "session_id": "same-native",
                            "launch_scope": "codex-owner-controller"},
                launch_controller={**SUP.RR.proc_identity(os.getpid()), "pid_namespace": namespace})
            registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": row}}))
            ledger = SUP.ledger_for(route, jobs)
            arm_path = ledger.root / "armed/resume-run.json"
            armed = json.loads(arm_path.read_text())
            armed.update(successor_command=None, successor_external=True,
                         resource_binding=OWNER_RESOURCE.resource_body_digest(row))
            arm_path.write_text(json.dumps(armed))
            producer = output / "run.json"
            original = producer.read_bytes(), producer.stat().st_ino, producer.stat().st_mtime_ns
            original_registry = registry.read_bytes()
            proc.stdin.close(); proc.stdin = None
            # Observe the actual unreaped kernel state, never poll/wait the child
            # before the independent observer. This fixes ordering deterministically.
            deadline = time.monotonic() + 5
            while Path(f"/proc/{proc.pid}/stat").read_text().rsplit(") ", 1)[1].split()[0] != "Z":
                self.assertLess(time.monotonic(), deadline, "wrapper did not complete")
                time.sleep(0.005)
            self.assertIsNone(proc.returncode)
            self.assertEqual(sentinel.read_text(), "0")
            self.assertEqual(Path(f"/proc/{proc.pid}/cmdline").read_bytes(), b"")
            # A real sibling watch cannot reap our owned wrapper. Keep the
            # wrapper unreaped for its entire finite observation window.
            observed = subprocess.run([sys.executable, str(HERE / "workflow-supervisor.py"),
                "watch", "--route", str(path), "--jobs", str(jobs), "--max", "1", "--interval", "1"],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(observed.returncode, 3, observed.stderr)
            observed_json = json.loads(observed.stdout)
            self.assertTrue(observed_json["timeout"])
            first = observed_json["results"][0]
            self.assertEqual(first["action"], "wait")
            self.assertEqual(first["evidence"]["reason"], "owned-wrapper-awaiting-reap")
            self.assertFalse(first["evidence"]["terminal"])
            self.assertEqual(registry.read_bytes(), original_registry)
            self.assertEqual(ledger.claims(), {})
            marker = jobs.parent / "completion" / route["route_id"] / "resume-run.json"
            self.assertFalse(marker.exists())
            self.assertEqual(proc.poll(), 0)  # Only the actual owning handle reaps.
            self.assertEqual(SUP.RR.classify_identity(row)[0], "exited")
            self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "wait-next-resource")
            self.assertEqual(json.loads(registry.read_text())["runs"]["fixture-run"]["status"], "succeeded")
            self.assertEqual(len(ledger.claims()), 0)
            self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")
            self.assertFalse(marker.exists())
            self.assertEqual((producer.read_bytes(), producer.stat().st_ino, producer.stat().st_mtime_ns), original)
            self.assertEqual(jobs.read_text(), "")
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=5)

    def test_payload_success_and_failed_gpu_probe_admit_verification_with_missing_sample(self):
        route, path, jobs, registry, output = self._resume_fixture()
        runner = _load("probe_fixture_runner", "utilities/resource-runner.py")
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        observation = output / "gpu-observation.json"
        script = self.base / "probe-bridge.py"
        script.write_text(f'''
import importlib.util, io, json, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
# The payload has finished and its output check passes before post-run monitoring.
assert json.loads(Path({str(output / 'run.json')!r}).read_text())["sum"] == 10
spec = importlib.util.spec_from_file_location("compute", {str(HERE / 'compute-hosts.py')!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
snapshot = io.StringIO()
config = {{"run_root": Path({str(self.base / 'compute')!r}), "hosts": {{"gpu": {{"ssh_host": "local"}}}}}}
with mock.patch.object(module, "load_config", return_value=config), \\
     mock.patch.object(module, "collect_ssh_session_bridges", return_value=[]), \\
     mock.patch.object(module, "remote", return_value=subprocess.CompletedProcess([], 1, "", "post-run GPU probe failed")), \\
     mock.patch("sys.stdout", snapshot):
    code = module.cmd_probe(SimpleNamespace(hosts=["gpu"], json=True))
Path({str(observation)!r}).write_text(snapshot.getvalue())
raise SystemExit(code)
''')
        env = {**os.environ, "AGENT_RESOURCE_SENTINEL": row["sentinel"]}
        with open(row["log"], "wb") as log:
            proc = subprocess.Popen(["/bin/sh", "-c", "read launch; " + runner.SENTINEL_SCRIPT,
                                     "probe-bridge", sys.executable, str(script)],
                                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, env=env)
            try:
                identity = runner.proc_identity(proc.pid)
                deadline = time.monotonic() + 5
                while identity is None:
                    self.assertLess(time.monotonic(), deadline, "wrapper identity unavailable")
                    time.sleep(0.005)
                    identity = runner.proc_identity(proc.pid)
                row.update(identity, status="running")
                registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": row}}))
                proc.communicate(b"start\n", timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
        ledger = SUP.ledger_for(route, jobs)
        with mock.patch.object(SUP, "_start_successor", return_value={"started": True}) as launch:
            result = SUP.poll_once(route, ledger)
            self.assertEqual(result[0]["action"], "advanced", result)
            self.assertEqual(result[0]["successors"][0]["successor"], "one-shot")
            self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "settled")
            self.assertEqual(launch.call_count, 1)
        settled = json.loads(registry.read_text())["runs"]["fixture-run"]
        self.assertEqual((settled["status"], settled["exit_code"]), ("succeeded", 0))
        self.assertFalse(json.loads(observation.read_text())[0]["reachable"])
        self.assertIn("observation unavailable", Path(row["log"]).read_text())
        import resource_resume
        self.assertEqual(resource_resume.observation(route, jobs)["state"], "resource-succeeded")
        self.assertIn("independent post-run verification", resource_resume.verification_prompt(route, jobs))
        # Admission is not verification PASS. A required sample can fail its existing check.
        ledger.record("one-shot", "FAILED_RETRYABLE", evidence={"reason": "required-gpu-sample-missing"})
        self.assertEqual(json.loads(registry.read_text())["runs"]["fixture-run"], settled)
        self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")

    def test_verified_resume_exit_marker_claim_and_replay_are_not_workflow_complete(self):
        route, path, jobs, registry, output = self._resume_fixture()
        ledger = SUP.ledger_for(route, jobs)
        producer = output / "run.json"
        original_bytes = producer.read_bytes()
        original_stat = producer.stat()
        with mock.patch.object(SUP, "_start_successor", return_value={"started": True, "surface": "fixture-CLI"}) as launch:
            result = SUP.poll_once(route, ledger)
            self.assertEqual(result[0]["action"], "advanced")
            self.assertEqual(result[0]["successors"][0]["successor"], "one-shot")
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "settled")
            self.assertEqual(launch.call_count, 1)
        self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")
        marker = jobs.parent / "completion" / route["route_id"] / "resume-run.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text())["node_id"], "resume-run")
        self.assertEqual(json.loads(marker.read_text())["evidence"],
                         {"path": str(producer), "sha256": hashlib.sha256(original_bytes).hexdigest()})
        self.assertEqual(producer.read_bytes(), original_bytes)
        self.assertEqual((producer.stat().st_ino, producer.stat().st_mtime_ns),
                         (original_stat.st_ino, original_stat.st_mtime_ns))
        import resource_resume
        self.assertEqual(resource_resume.observation(route, jobs)["state"], "resource-succeeded")
        row = json.loads(registry.read_text())["runs"]["fixture-run"]
        Path(row["sentinel"]).write_text("7")
        self.assertEqual(resource_resume.observation(route, jobs)["state"], "needs-attention")
        self.assertEqual(jobs.read_text(), "")

    def test_missing_run_record_is_runtime_authored_without_scientific_verification(self):
        for ordinary in (False, True):
            with self.subTest(ordinary=ordinary):
                node = "full-run" if ordinary else "resume-run"
                route, path, jobs, registry, output = self._resume_fixture(ordinary=ordinary)
                producer = output / "run.json"
                producer.unlink()
                ledger = SUP.ledger_for(route, jobs)
                with mock.patch.object(SUP, "_start_successor") as launch:
                    result = SUP.poll_once(route, ledger)
                    self.assertEqual(result[0]["action"], "wait-next-resource" if ordinary else "advanced")
                    self.assertEqual(result[0]["evidence"]["artifacts"]["missing"], [])
                    self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "wait-next-resource" if ordinary else "settled")
                    self.assertEqual(launch.call_count, 0 if ordinary else 1)
                self.assertTrue(producer.exists())
                runtime = json.loads(producer.read_text())["hearting_resource_runs"]
                self.assertEqual(runtime["runs"]["fixture-run"]["exit_code"], 0)
                self.assertFalse(producer.with_suffix(".json.tmp").exists())
                self.assertEqual((jobs.parent / "completion" / route["route_id"] / f"{node}.json").exists(), not ordinary)
                self.assertEqual(len(ledger.claims()), 0 if ordinary else 1)
                self.assertEqual(ledger.state()["nodes"][node]["state"], "RUNNING" if ordinary else "STAGE_SUCCEEDED")
                self.assertEqual(jobs.read_text(), "")

    def test_verified_resume_changed_runtime_evidence_preserves_producer_and_refuses_marker(self):
        for ordinary in (False, True):
            with self.subTest(ordinary=ordinary):
                node = "full-run" if ordinary else "resume-run"
                route, path, jobs, registry, output = self._resume_fixture(ordinary=ordinary)
                ledger = SUP.ledger_for(route, jobs)
                armed = SUP.read_armed(ledger)[node]
                evidence = SUP.resource_evidence(armed)
                original_registry = registry.read_bytes()
                original_producer = (output / "run.json").read_bytes()
                row = json.loads(original_registry)["runs"]["fixture-run"]
                with mock.patch.object(SUP, "_start_successor") as launch:
                    for change in ("row-digest", "sentinel", "identity"):
                        with self.subTest(change=change):
                            registry.write_bytes(original_registry)
                            Path(row["sentinel"]).write_text("0")
                            if change == "row-digest":
                                changed = {**row, "exit_code": 7}
                                registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": changed}}))
                            elif change == "sentinel":
                                Path(row["sentinel"]).write_text("7")
                            identity = "working" if change == "identity" else "exited"
                            with mock.patch.object(SUP, "resource_evidence", return_value=dict(evidence)), \
                                 mock.patch.object(SUP.RR, "classify_identity", return_value=(identity, None, "fixture")):
                                result = SUP.poll_once(route, ledger)
                            self.assertEqual(result[0]["reason"], "resource-evidence-changed")
                            self.assertEqual((output / "run.json").read_bytes(), original_producer)
                            self.assertEqual(ledger.claims(), {})
                            self.assertFalse((jobs.parent / "completion" / route["route_id"] / f"{node}.json").exists())
                    self.assertEqual(launch.call_count, 0)

    def test_verified_resume_launching_pid_reuse_missing_sentinel_and_foreign_bindings_never_verify(self):
        route, path, jobs, registry, output = self._resume_fixture()
        ledger = SUP.ledger_for(route, jobs)
        original = json.loads(registry.read_text())["runs"]["fixture-run"]
        armed = SUP.read_armed(ledger)["resume-run"]
        cases = [({"status": "launching"}, "resource-launching"),
                 ({"route": str(self.base / "foreign.json")}, "resource-binding-mismatch"),
                 ({"pid": os.getpid(), "starttime": "0"}, "process-identity-mismatch"),
                 ({"pid": None}, "recorded-identity-incomplete"),
                 ({"cancel_requested": True}, "cancelled"),
                 ({"sentinel": str(self.base / "missing.exit")}, "no-exit-sentinel")]
        with mock.patch.object(SUP, "_start_successor") as launch:
            for change, reason in cases:
                with self.subTest(change=change):
                    registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": {**original, **change}}}))
                    evidence = SUP.resource_evidence(armed)
                    self.assertFalse(evidence.get("succeeded", False))
                    self.assertEqual(evidence["reason"] if reason.startswith("resource-") else
                                     evidence.get("failure_class"), reason)
            self.assertEqual(launch.call_count, 0)
        self.assertEqual(ledger.claims(), {})

    def test_successful_stage_registers_the_next_stage_exactly_once(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        marker = self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        first = SUP.poll_once(route, ledger)
        second = SUP.poll_once(route, ledger)
        third = SUP.poll_once(route, ledger)
        self.assertEqual(first[0]["action"], "advanced")
        self.assertEqual([row["successor"] for row in first[0]["successors"]], ["verify"])
        self.assertTrue(first[0]["successors"][0]["created"])
        self.assertEqual(second[0]["action"], "settled")
        self.assertEqual(third[0]["action"], "settled")
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "the successor must actually start")
        self.assertEqual(marker.read_text(), "x", "the successor must start exactly once")
        self.assertEqual(len(ledger.claims()), 1)

    def test_failed_stage_does_not_run_downstream(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=1)
        marker = self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "halt-failed")
        self.assertEqual(ledger.state()["nodes"]["run"]["state"], "FAILED_RETRYABLE")
        self.assertEqual(ledger.claims(), {})
        time.sleep(0.2)
        self.assertFalse(marker.exists())
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "halted")

    def test_absent_exit_sentinel_is_never_read_as_success(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=None, sentinel=False)
        self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "halt-failed")
        self.assertEqual(ledger.claims(), {})

    def test_pid_reuse_is_distinguished_from_a_clean_exit(self):
        """A live PID whose start time differs is a different process, not our run."""
        route, path = self.two_stage_route()
        # os.getpid() is alive but its start time will not be "1".
        registry = self.resource_registry(exit_code=None, sentinel=False,
                                          pid=os.getpid(), starttime="1")
        self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        result = SUP.poll_once(route, ledger)
        evidence = result[0]["evidence"]
        self.assertEqual(evidence["liveness"], "stale")
        self.assertEqual(evidence["reason"], "process-identity-mismatch")
        self.assertEqual(result[0]["action"], "halt-failed")
        # The same row with an absent PID is `exited`, a materially different verdict.
        other = self.resource_registry(exit_code=0, pid=999999998, starttime="7")
        row = json.loads(other.read_text())["runs"]["fixture-run"]
        self.assertEqual(SUP.RR.classify_identity(row)[0], "exited")

    def test_concurrent_supervisors_start_one_successor(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        marker = self.arm(path, registry)

        # Four genuinely separate supervisor processes, racing on the same route.
        command = [sys.executable, str(ROOT / "utilities" / "workflow-supervisor.py"),
                   "poll", "--route", str(path)]
        environment = {**os.environ, "AGENT_WORKFLOW_ROOT": str(self.workflow_root)}
        workers = [subprocess.Popen(command, env=environment, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE) for _ in range(4)]
        outcomes = [worker.communicate() for worker in workers]
        for worker, (_out, err) in zip(workers, outcomes):
            self.assertEqual(worker.returncode, 0, err.decode())
        advanced = [json.loads(out)["results"][0]["action"] for out, _err in outcomes]
        self.assertEqual(advanced.count("advanced"), 1,
                         f"exactly one supervisor may advance, saw {advanced}")
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        ledger = SUP.ledger_for(route)
        self.assertEqual(len(ledger.claims()), 1)
        self.assertEqual(marker.read_text(), "x",
                         "four concurrent supervisors must create one downstream job")

    def test_restart_resumes_from_the_last_confirmed_stage(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        marker = self.arm(path, registry)
        SUP.poll_once(route, SUP.ledger_for(route))
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        # A restarted supervisor has no in-memory state: it must rebuild from disk.
        restarted = _load("workflow_supervisor_restart", "utilities/workflow-supervisor.py")
        fresh_route = restarted.load_route(path)
        result = restarted.poll_once(fresh_route, restarted.ledger_for(fresh_route))
        self.assertEqual(result[0]["action"], "settled")
        self.assertEqual(marker.read_text(), "x")
        self.assertEqual(len(restarted.ledger_for(fresh_route).claims()), 1)

    def test_a_human_gate_can_never_be_supervised_into_advancing(self):
        """No arming path exists for a human gate, and a blocked workflow stays blocked."""
        route, path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": "run-authorization"},
            human_gate="run-authorization")
        registry = self.resource_registry(exit_code=0)
        with self.assertRaisesRegex(SUP.SupervisorError, "supervisor governs only"):
            self.arm(path, registry, extra=["--successor-external"])
        self.block_gate(path, "run-authorization")
        ledger = SUP.ledger_for(route)
        self.assertEqual(ledger.state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(SUP.poll_once(route, ledger), [])
        self.assertEqual(ledger.claims(), {})
        self.assertEqual(ledger.state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        SUP.main(["gate", "--route", str(path), "--gate", "run-authorization",
                  "--release", "--by", "fixture-user"])
        self.assertEqual(ledger.state()["workflow_state"], "RUNNING")

    def test_monitor_continuation_waits_for_a_matched_condition(self):
        route, path = self.two_stage_route(
            continuation={"kind": "monitor", "monitor": "external-check"})
        registry = self.resource_registry(exit_code=0)
        evidence_path = self.base / "monitor.json"
        evidence_path.write_text(json.dumps({"condition": "pending"}), encoding="utf-8")
        marker = self.arm(path, registry,
                          extra=["--monitor-evidence", str(evidence_path)])
        ledger = SUP.ledger_for(route)
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "wait-monitor")
        self.assertEqual(ledger.claims(), {})
        evidence_path.write_text(json.dumps({"condition": "matched"}), encoding="utf-8")
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "advanced")
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists())

    def test_declared_artifact_absence_halts_the_advance(self):
        route, path = self.two_stage_route()
        route["nodes"][0]["outputs"].append("metrics.json")
        path.write_text(json.dumps(route))
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, extra=["--artifact-base", str(self.base)])
        ledger = SUP.ledger_for(route)
        result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "halt-missing-artifact")
        self.assertEqual(ledger.claims(), {})

    def test_arm_refuses_a_continuation_with_no_way_to_start_the_successor(self):
        _route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        with self.assertRaises(SUP.SupervisorError) as caught:
            SUP.main(["arm", "--route", str(path), "--node", "run",
                      "--predecessor-kind", "resource", "--predecessor-id", "fixture-run",
                      "--resource-registry", str(registry)])
        self.assertIn("successor-command", str(caught.exception))

    def test_arm_refuses_a_terminal_node(self):
        _route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        with self.assertRaises(SUP.SupervisorError):
            SUP.main(["arm", "--route", str(path), "--node", "verify",
                      "--predecessor-kind", "resource", "--predecessor-id", "fixture-run",
                      "--resource-registry", str(registry),
                      "--successor-command", '["true"]'])


# ---------------------------------------------------------------------------
# B2. A50-8 `release` closes the gap `gate --release` alone leaves open
# ---------------------------------------------------------------------------
class TestGateRelease(WorkflowFixture):
    def _blocked(self):
        route, path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": "frame-review"},
            human_gate="frame-review")
        self.jobs, _code = self.block_gate(path, "frame-review")
        return route, path

    def test_proceed_claims_and_reports_the_successor_exactly_once(self):
        route, path = self._blocked()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "proceed", "--actor", "fixture-user",
                             "--jobs", str(self.jobs)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["decision"], "proceed")
        self.assertEqual(payload["node"], "run")
        self.assertEqual(len(payload["successors"]), 1)
        self.assertEqual(payload["successors"][0]["successor"], "verify")
        self.assertTrue(payload["successors"][0]["created"])
        ledger = SUP.ledger_for(route, self.jobs)
        self.assertEqual(ledger.state()["workflow_state"], "RUNNING")
        self.assertEqual(len(ledger.claims()), 1)
        # A second release attempt is refused outright by the same state
        # guard cmd_gate's --release already uses -- the gate is no longer
        # BLOCKED_HUMAN_GATE, so "exactly once" never depends on re-deriving
        # the claim key twice.
        with self.assertRaisesRegex(SUP.SupervisorError, "not blocked"):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                     "--decision", "proceed", "--jobs", str(self.jobs)])
        self.assertEqual(len(ledger.claims()), 1)

    def test_proceed_requires_a_blocked_workflow(self):
        route, path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": "frame-review"},
            human_gate="frame-review")
        with self.assertRaisesRegex(SUP.SupervisorError, "not blocked"):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                     "--decision", "proceed"])

    def test_release_rejects_an_undeclared_gate(self):
        route, path = self._blocked()
        with self.assertRaisesRegex(SUP.SupervisorError, "no human gate"):
            SUP.main(["release", "--route", str(path), "--gate", "no-such-gate",
                     "--decision", "proceed", "--jobs", str(self.jobs)])

    def test_explicit_jobs_is_one_ledger_across_two_actor_environments(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"},
        )
        jobs, _session, _attempt = self.owner_registry(route_id=route["route_id"])
        with mock.patch.dict(
            os.environ, {"AGENT_WORKFLOW_ROOT": str(self.base / "raise-root")}
        ), contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--block", "--artifact", "a.json", "--jobs", str(jobs)])
        status_out = io.StringIO()
        with mock.patch.dict(
            os.environ, {"AGENT_WORKFLOW_ROOT": str(self.base / "release-root")}
        ), contextlib.redirect_stdout(status_out):
            SUP.main(["status", "--route", str(path), "--jobs", str(jobs), "--json"])
        status = json.loads(status_out.getvalue())
        self.assertEqual(status["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(status["ledger_root_source"], "explicit-jobs")
        self.assertEqual(Path(status["ledger_root"]),
                         jobs.parent / "workflow" / route["route_id"])
        self.assertFalse((self.base / "raise-root" / route["route_id"]).exists())
        self.assertFalse((self.base / "release-root" / route["route_id"]).exists())

    def test_the_status_line_of_a_unit_route_tells_no_intensity_and_the_record_keeps_it(self):
        # 11-20: a unit route has no intensity (one unit does one job and nothing checks it). Its status line names the
        # kind only; `effective_intensity` stays in the record and in `--json`. Every other route reads as it did.
        for capability, mode, intensity, line in (("unit", "default", "quick", "(unit)"),
                                                  ("autopilot-code", "dev", "quick", "(autopilot-code/dev quick)"),
                                                  ("autopilot-lab", "setup", "standard", "(autopilot-lab/setup standard)")):
            with self.subTest(capability=capability):
                route, path = self.two_stage_route()
                route.update(capability=capability, capability_mode=mode, effective_intensity=intensity)
                path.write_text(json.dumps(route, indent=2), encoding="utf-8")
                jobs, _session, _attempt = self.owner_registry(route_id=route["route_id"])
                text, machine = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(text):
                    SUP.main(["status", "--route", str(path), "--jobs", str(jobs)])
                with contextlib.redirect_stdout(machine):
                    SUP.main(["status", "--route", str(path), "--jobs", str(jobs), "--json"])
                first = text.getvalue().splitlines()[0]
                self.assertEqual(first, f"route      {route['route_id']} {line}")
                payload = json.loads(machine.getvalue())
                self.assertEqual((payload["capability"], payload["effective_intensity"]), (capability, intensity))

    def test_explicit_jobs_authority_rejects_missing_directory_and_symlink(self):
        missing = self.base / "missing-state" / "jobs.log"
        with self.assertRaisesRegex(
            WS.WorkflowStateError, "jobs-authority-invalid:explicit-jobs:missing"
        ):
            WS.ledger_root_for(missing, environ={})

        directory = self.base / "jobs-dir"
        directory.mkdir()
        with self.assertRaisesRegex(
            WS.WorkflowStateError, "jobs-authority-invalid:explicit-jobs:not-regular"
        ):
            WS.ledger_root_for(directory, environ={})

        registry = self.base / "real-jobs.log"
        registry.write_text("", encoding="utf-8")
        link = self.base / "jobs-link.log"
        link.symlink_to(registry)
        with self.assertRaisesRegex(
            WS.WorkflowStateError, "jobs-authority-invalid:explicit-jobs:symlink"
        ):
            WS.ledger_root_for(link, environ={})

    def test_explicit_jobs_authority_rejects_before_status_can_report_created(self):
        _route, path = self.two_stage_route()
        missing = self.base / "typo" / "jobs.log"
        with self.assertRaisesRegex(
            WS.WorkflowStateError, "jobs-authority-invalid:explicit-jobs:missing"
        ):
            SUP.main(["status", "--route", str(path), "--jobs", str(missing), "--json"])
        self.assertFalse((missing.parent / "workflow").exists())

    def test_workflow_root_metadata_does_not_claim_an_unrelated_jobs_path(self):
        route, _path = self.two_stage_route()
        inherited = self.base / "ambient" / "jobs.log"
        inherited.parent.mkdir()
        inherited.write_text("", encoding="utf-8")
        override = self.base / "operator-workflow"
        with mock.patch.dict(
            os.environ,
            {"AGENT_WORKFLOW_ROOT": str(override),
             "AGENT_DISPATCH_JOBS": str(inherited)},
        ):
            ledger = SUP.ledger_for(route)
            payload = SUP.ledger_metadata(None, ledger)
        self.assertEqual(payload["ledger_root_source"], "AGENT_WORKFLOW_ROOT")
        self.assertEqual(payload["workflow_root"], str(override))
        self.assertIsNone(payload["jobs_path"])

    def test_codex_gate_record_is_strictly_bound_to_live_gateway_and_owner_batch(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"},
        )
        artifact_root = self.base / "artifacts"
        artifact_root.mkdir()
        artifact = artifact_root / "frame.json"
        artifact.write_text("{}\n", encoding="utf-8")
        route["artifact_root"] = str(artifact_root)
        route["route_hash"] = ROUTE.route_hash(route)
        route["route_id"] = "rt-" + route["route_hash"].split(":", 1)[1][:16]
        path.write_text(json.dumps(route), encoding="utf-8")
        jobs = self.base / "codex-state" / "jobs.log"
        jobs.parent.mkdir()
        attempt = "att-codex-owner"
        session = "thread-codex-parent"
        batch = "batch-owner"
        metadata = ",".join([
            "attempt_schema_version=2", "dispatch_depth=1", "transport=headless",
            "execution_surface=registered-headless", "registered_worker=1",
            "worker_type=owner", "unit=_kernel/owner", "launch_claimed=1",
            "launch_started=1", f"attempt_id={attempt}", f"parent_sid={session}",
            "parent_completion_delivery=codex-managed-gateway", "harness=codex",
            f"owner_route_id={route['route_id']}",
            f"owner_route_hash={route['route_hash']}", f"owner_route_file={path}",
            f"managed_sealed_batch_id={batch}",
        ])
        jobs.write_text("\t".join([
            "2026-09-07T00:00:00Z", "running", str(self.base), str(self.base),
            "owner", metadata,
        ]) + "\n", encoding="utf-8")
        output = io.StringIO()
        env = {"AGENT_CODEX_MANAGED_CONTROL_SOCKET": str(self.base / "control.sock")}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(SUP.HUMAN_GATE, "probe_consumer", return_value={
                 "schema_version": 1, "thread_id": session, "epoch": 7,
                 "recipient_kind": "codex-managed-gateway",
             }), contextlib.redirect_stdout(output):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--block", "--artifact", str(artifact), "--jobs", str(jobs)])
        payload = json.loads(output.getvalue())
        record = PENDING.read(jobs.parent, session, Path(payload["delivery"]).stem)
        self.assertEqual(record["receipt"]["kind"], "human-gate")
        self.assertEqual(record["row_revisions"][attempt], "human-gate:frame-review:1")
        normalized = SUP.HUMAN_GATE.validate_pending_record(
            record, jobs=jobs, expected_thread_id=session, expected_epoch=7,
            expected_attempts={attempt}, expected_sealed_batch_id=batch,
        )
        self.assertEqual(normalized["receipt"]["pending_delivery_id"],
                         record["delivery_id"])

    def _recovery_fixture(self, *, sent_ambiguous=False):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"},
        )
        jobs, session, attempt = self.owner_registry(route_id=route["route_id"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--block", "--artifact", "a.json", "--jobs", str(jobs)])
        delivery_path = Path(json.loads(out.getvalue())["delivery"])
        record = json.loads(delivery_path.read_text(encoding="utf-8"))
        first = jobs.read_text(encoding="utf-8").rstrip("\n")
        fields = first.split("\t")
        fields[1] = "done"
        jobs.write_text(first + "\n" + "\t".join(fields) + "\n", encoding="utf-8")
        if sent_ambiguous:
            PENDING.claim(jobs.parent, session, record["delivery_id"],
                          claim_owner="fixture-carrier", lease_seconds=30)
            PENDING.mark_sent_ambiguous(jobs.parent, session, record["delivery_id"],
                                        claim_owner="fixture-carrier")
        argv = [
            "recover-gate-delivery", "--route", str(path),
            "--gate", "frame-review", "--delivery-id", record["delivery_id"],
            "--recipient", session, "--source-attempt-id", attempt,
            "--raise-epoch", "1", "--actor", "operator-fixture",
            "--reason", "owner terminated before gate could be released",
            "--jobs", str(jobs),
        ]
        return route, path, jobs, session, attempt, delivery_path, argv

    def test_recovery_preview_apply_and_replay_are_audited_and_idempotent(self):
        _route, _path, _jobs, _session, _attempt, delivery_path, argv = \
            self._recovery_fixture(sent_ambiguous=True)
        preview_out = io.StringIO()
        before = delivery_path.read_bytes()
        with contextlib.redirect_stdout(preview_out):
            SUP.main(argv)
        preview = json.loads(preview_out.getvalue())
        self.assertTrue(preview["eligible"])
        self.assertFalse(preview["apply"])
        self.assertEqual(delivery_path.read_bytes(), before)
        applied_out = io.StringIO()
        with contextlib.redirect_stdout(applied_out):
            SUP.main([*argv, "--apply"])
        applied = json.loads(applied_out.getvalue())
        self.assertEqual(applied["state"], "expired")
        self.assertEqual(applied["expiry_reason"], "operator-recovery")
        self.assertEqual(applied["expiry_actor"], "operator-fixture")
        replay_out = io.StringIO()
        with contextlib.redirect_stdout(replay_out):
            SUP.main([*argv, "--apply"])
        self.assertTrue(json.loads(replay_out.getvalue())["idempotent"])

    def test_recovery_rejects_claimed_foreign_and_live_owner_records(self):
        route, _path, jobs, session, _attempt, _delivery_path, argv = \
            self._recovery_fixture()
        delivery_id = argv[argv.index("--delivery-id") + 1]
        PENDING.claim(jobs.parent, session, delivery_id,
                      claim_owner="live-carrier", lease_seconds=30)
        with self.assertRaises(PENDING.PendingDeliveryError):
            SUP.main([*argv, "--apply"])
        PENDING.mark_sent_ambiguous(jobs.parent, session, delivery_id,
                                    claim_owner="live-carrier")
        foreign = list(argv)
        foreign[foreign.index("--recipient") + 1] = "foreign-session"
        with self.assertRaises(SUP.SupervisorError):
            SUP.main(foreign)
        metadata = ",".join([
            "attempt_id=att-new-owner", "parent_sid=sess-new",
            "parent_completion_delivery=claude-parent-runtime", "dispatch_depth=1",
            "worker_type=owner", f"owner_route_id={route['route_id']}",
            "harness=claude", "registered_worker=1",
            "execution_surface=registered-headless",
        ])
        with jobs.open("a", encoding="utf-8") as stream:
            stream.write("\t".join(["2026-09-07T00:00:02Z", "open", str(self.base),
                                     str(self.base), "new-owner", metadata]) + "\n")
        with self.assertRaisesRegex(SUP.SupervisorError, "route-owner-still-live"):
            SUP.main(argv)

    def test_recovery_write_failure_preserves_original_record(self):
        _route, _path, _jobs, _session, _attempt, delivery_path, argv = \
            self._recovery_fixture()
        before = delivery_path.read_bytes()
        with mock.patch.object(PENDING, "_write_unlocked", side_effect=OSError("fault")):
            with self.assertRaises(OSError):
                SUP.main([*argv, "--apply"])
        self.assertEqual(delivery_path.read_bytes(), before)

    def test_recovery_rejects_a_symlink_registry_before_read_or_write(self):
        _route, _path, jobs, _session, _attempt, delivery_path, argv = \
            self._recovery_fixture()
        link = jobs.with_name("jobs-link.log")
        link.symlink_to(jobs)
        linked = list(argv)
        linked[linked.index("--jobs") + 1] = str(link)
        before = delivery_path.read_bytes()
        with self.assertRaisesRegex(
            SUP.SupervisorError,
            "jobs-authority-invalid:explicit-jobs:symlink",
        ):
            SUP.main(linked)
        self.assertEqual(delivery_path.read_bytes(), before)

    def test_revise_reaches_failed_retryable_via_the_declared_two_hop_path(self):
        # BLOCKED_HUMAN_GATE has no direct transition to FAILED_RETRYABLE in the
        # topology registry -- only via RUNNING, both hops declared. Confirms
        # `release --decision revise` does not need a vocabulary widening.
        self.assertFalse(WS.can_transition("BLOCKED_HUMAN_GATE", "FAILED_RETRYABLE"))
        route, path = self._blocked()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "revise", "--actor", "fixture-user",
                             "--jobs", str(self.jobs)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["decision"], "revise")
        self.assertEqual(payload["retry_boundary"], "frame")
        ledger = SUP.ledger_for(route, self.jobs)
        self.assertEqual(ledger.state()["workflow_state"], "FAILED_RETRYABLE")
        self.assertEqual(ledger.claims(), {})

    def test_stop_sets_cancelled_with_operator_decision_evidence(self):
        route, path = self._blocked()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "stop", "--actor", "fixture-user",
                             "--jobs", str(self.jobs)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["decision"], "stop")
        ledger = SUP.ledger_for(route, self.jobs)
        self.assertEqual(ledger.state()["workflow_state"], "CANCELLED")
        journal = ledger.journal()
        last = journal[-1]
        self.assertEqual(last["evidence"]["abandon_reason"], "operator-decision")


# ---------------------------------------------------------------------------
# C. completion is terminal-node bound
# ---------------------------------------------------------------------------
class TestCompletion(WorkflowFixture):
    def complete(self, route, path, gates=None):
        args = type("Args", (), {"route": str(path), "jobs": None})()
        with mock.patch.object(SUP, "terminal_gate_state", return_value=(
                gates if gates is not None else {"verify": {"passed": True}})), \
                contextlib.redirect_stdout(io.StringIO()):
            return SUP.cmd_complete(args)

    def test_terminal_evidence_closes_legal_path_and_repeat_is_read_only(self):
        for initial in ("CREATED", "READY", "RUNNING", "STAGE_SUCCEEDED",
                        "NEXT_REGISTERED", "NEXT_RUNNING", "TERMINAL_VERIFY", "COMPLETE"):
            with self.subTest(initial=initial):
                route, path = self.two_stage_route(route_id="rt-complete-" + initial)
                ledger = SUP.ledger_for(route)
                with ledger.lock():
                    for step in WS.completion_transition_path("CREATED", initial):
                        ledger.set_workflow_state(step)
                    ledger.record("verify", "RUNNING")
                self.assertEqual(self.complete(route, path), 0)
                state = ledger.state()
                self.assertEqual(state["workflow_state"], "COMPLETE")
                self.assertEqual(state["nodes"]["verify"]["state"], "STAGE_SUCCEEDED")
                before = ledger.journal_path.read_bytes()
                self.assertEqual(self.complete(route, path), 0)
                self.assertEqual(ledger.journal_path.read_bytes(), before)
                states = [row["workflow_state"] for row in ledger.journal() if row["workflow_state"]]
                self.assertEqual(states[-3:], ["STAGE_SUCCEEDED", "TERMINAL_VERIFY", "COMPLETE"])

    def test_completion_refusal_prevalidates_nodes_and_preserves_obligations(self):
        failures = WS.vocabulary()["failure_states"]
        for failure in failures:
            for location in ("workflow", "terminal", "predecessor"):
                with self.subTest(failure=failure, location=location):
                    route, path = self.two_stage_route(route_id=f"rt-{failure}-{location}")
                    ledger = SUP.ledger_for(route)
                    with ledger.lock():
                        ledger.set_workflow_state("READY")
                        ledger.set_workflow_state("RUNNING")
                        ledger.record("verify", "RUNNING")
                        if location == "workflow":
                            ledger.set_workflow_state(failure)
                        else:
                            ledger.record("verify" if location == "terminal" else "run", failure)
                    before = ledger.journal_path.read_bytes()
                    with self.assertRaises(WS.WorkflowStateError):
                        self.complete(route, path)
                    self.assertEqual(ledger.journal_path.read_bytes(), before)

    def test_missing_or_unresolved_auxiliary_gate_does_not_close(self):
        route, path = self.two_stage_route()
        ledger = SUP.ledger_for(route)
        for gates in ({}, {"verify": {"passed": True}, "parallel_group:review": {"passed": False}}):
            self.assertEqual(self.complete(route, path, gates), 3)
            self.assertEqual(ledger.journal(), [])

    def test_interrupted_complete_resumes_after_each_durable_append(self):
        for cutoff in range(1, 6):
            with self.subTest(cutoff=cutoff):
                route, path = self.two_stage_route(route_id=f"rt-interrupted-{cutoff}")
                ledger = SUP.ledger_for(route)
                with ledger.lock():
                    ledger.set_workflow_state("READY")
                    ledger.set_workflow_state("RUNNING")
                    ledger.record("verify", "READY")
                append = type(ledger)._append
                count = 0
                def interrupted(instance, entry):
                    nonlocal count
                    append(instance, entry)
                    count += 1
                    if count == cutoff:
                        raise OSError("crash after durable append")
                with mock.patch.object(type(ledger), "_append", interrupted), self.assertRaises(OSError):
                    self.complete(route, path)
                self.assertEqual(self.complete(route, path), 0)
                self.assertEqual(ledger.state()["workflow_state"], "COMPLETE")
                closings = [row for row in ledger.journal() if row["actor"] == "complete"]
                self.assertEqual(len(closings), 5)

    def test_workflow_does_not_complete_before_its_terminal_node(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        SUP.poll_once(route, ledger)
        self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")

        class Args:
            route = str(path)

        self.assertEqual(SUP.cmd_complete(Args()), 3)
        self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")

    def test_derive_workflow_state_requires_verified_terminal_gates(self):
        nodes = {"run": {"state": "STAGE_SUCCEEDED"}, "verify": {"state": "STAGE_SUCCEEDED"}}
        self.assertEqual(
            WS.derive_workflow_state(nodes, ["verify"], terminal_gates_passed=False),
            "TERMINAL_VERIFY")
        self.assertEqual(
            WS.derive_workflow_state(nodes, ["verify"], terminal_gates_passed=True),
            "COMPLETE")

    def test_failure_outranks_downstream_success(self):
        nodes = {"run": {"state": "FAILED_RETRYABLE"}, "verify": {"state": "STAGE_SUCCEEDED"}}
        self.assertEqual(
            WS.derive_workflow_state(nodes, ["verify"], terminal_gates_passed=True),
            "FAILED_RETRYABLE")


# ---------------------------------------------------------------------------
# D. status projection and resource visibility
# ---------------------------------------------------------------------------
class TestStatusProjection(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.artifact_root = self.base / "artifacts"
        self.enterContext(mock.patch.dict(os.environ, {
            "AGENT_ARTIFACT_ROOT": str(self.artifact_root),
            "FLEET_ROUTE_CHAIN_DIR": str(self.base / "route-chain"),
        }))
        self.enterContext(mock.patch.object(SUP, "route_module", return_value=ROUTE))
        self.enterContext(patch_split(ROUTE, "_compose_artifact_root",
                                           return_value=str(self.artifact_root)))
        self.enterContext(patch_split(ROUTE, "_route_chain_module", return_value=None))

    def test_closed_exact_terminal_projects_complete_without_writing_journal_or_registry(self):
        route, path = self.two_stage_route(route_id="rt-0123456789abcdef")
        canonical = ROUTE.canonical_route_path(self.artifact_root, route["route_id"])
        canonical.parent.mkdir(parents=True)
        path = path.rename(canonical)
        jobs = self.base / "jobs.log"
        jobs.touch()
        ledger = SUP.ledger_for(route)
        ledger.root.mkdir(parents=True)
        ledger.claim("a" * 32, {"predecessor": "eval-run", "successor": "verify",
                                             "claimed_by_pid": 12345})
        gates = {"verify": {"passed": True}}
        outcome = {"route_id": route["route_id"], "route_hash": route["route_hash"],
                   "terminal_gate_proven": True}
        ROUTE.outcome_path(path).write_text(json.dumps(outcome), encoding="utf-8")
        def snapshot():
            return {str(p.relative_to(self.base)): p.read_bytes()
                    for p in self.base.rglob("*") if p.is_file()}

        before = snapshot()
        statuses = []
        for value in (str(path), route["route_id"]):
            status_out = io.StringIO()
            with mock.patch.object(SUP, "terminal_gate_state", return_value=gates), \
                 patch_split(ROUTE, "resolve_route_argument",
                                   wraps=ROUTE.resolve_route_argument) as resolve, \
                 contextlib.redirect_stdout(status_out):
                self.assertEqual(SUP.cmd_status(SimpleNamespace(
                    route=value, jobs=str(jobs), json=True)), 0)
            resolve.assert_called_once_with(value, str(jobs))
            statuses.append(json.loads(status_out.getvalue()))
            self.assertEqual(snapshot(), before)
        self.assertEqual(statuses[0], statuses[1])
        status = statuses[0]
        self.assertEqual(status["route_file"], str(path.resolve()))

        reader = type("GateReader", (), {
            "outcome_path": staticmethod(ROUTE.outcome_path),
            "terminal_gate_proven": staticmethod(ROUTE.terminal_gate_proven),
            "terminal_gate_observation": staticmethod(lambda *a, **k: gates),
        })
        route_row = {"route_file": str(path), "route_id": route["route_id"],
                     "location": "canonical", "read_only": True, "closed": True}
        with mock.patch.object(SUP, "route_module", return_value=reader):
            survey = SUP._survey_route_row(route_row, 86400, time.time())

        for projection in (status, survey):
            self.assertEqual(projection["workflow_state"], "COMPLETE")
            self.assertEqual(projection["derived_workflow_state"], "COMPLETE")
            self.assertEqual(projection["current_stage"], [])
            self.assertEqual(projection["next_stage"], [])
        self.assertEqual(status["journal_workflow_state"], "CREATED")
        self.assertTrue(status["claims"])
        self.assertEqual(snapshot(), before)

    def test_route_id_uses_explicit_jobs_lookup_and_ledger_over_ambient_state(self):
        route, path = self.two_stage_route(route_id="rt-abcdef0123456789")
        jobs = self.base / "explicit" / "jobs.log"
        jobs.parent.mkdir()
        ambient = self.base / "ambient" / "jobs.log"
        ambient.parent.mkdir()
        ambient.touch()
        for key in ("owner_route", "route"):
            with self.subTest(metadata=key):
                jobs.write_text(f"now\topen\t1\tp\tt\t{key}_id={route['route_id']},"
                                f"{key}_file={path}\n", encoding="utf-8")
                ledger = SUP.ledger_for(route, str(jobs))
                if not ledger.journal_path.exists():
                    ledger.record("run", "RUNNING")
                before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
                statuses = []
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(ambient),
                                                   "AGENT_WORKFLOW_ROOT": str(self.base / "wrong")}):
                    for value in (str(path), route["route_id"]):
                        output = io.StringIO()
                        with patch_split(ROUTE, "resolve_route_argument",
                                               wraps=ROUTE.resolve_route_argument) as resolve, \
                             contextlib.redirect_stdout(output):
                            self.assertEqual(SUP.cmd_status(SimpleNamespace(
                                route=value, jobs=str(jobs), json=True)), 0)
                        resolve.assert_called_once_with(value, str(jobs))
                        statuses.append(json.loads(output.getvalue()))
                self.assertEqual(statuses[0], statuses[1])
                self.assertEqual(statuses[0]["route_file"], str(path.resolve()))
                self.assertEqual(statuses[0]["current_stage"], ["run"])
                self.assertEqual(statuses[0]["ledger_root_source"], "explicit-jobs")
                self.assertEqual(statuses[0]["ledger_root"], str(ledger.root))
                self.assertEqual(before, {str(p): p.read_bytes()
                                         for p in self.base.rglob("*") if p.is_file()})

    def test_unresolved_route_id_is_a_cli_error_without_traceback(self):
        route_id = "rt-ffffffffffffffff"
        with self.assertRaisesRegex(SUP.SupervisorError, "route-id-unresolved:" + route_id):
            SUP.cmd_status(SimpleNamespace(route=route_id, jobs=None, json=True))
        for value, error in ((route_id, "route-id-unresolved:" + route_id),
                             (str(self.base / "missing.json"), "route unreadable:")):
            with self.subTest(route=value):
                captured = subprocess.run(
                    [sys.executable, str(HERE / "workflow-supervisor.py"),
                     "status", "--route", value, "--json"],
                    cwd=self.base, capture_output=True, text=True,
                    env={**os.environ, "AGENT_DISPATCH_JOBS": str(self.base / "jobs.log")})
                self.assertEqual(captured.returncode, 64, captured.stderr)
                self.assertIn("workflow-supervisor: " + error, captured.stderr)
                self.assertNotIn("Traceback", captured.stderr)
                self.assertEqual(captured.stdout, "")

    def test_status_exposes_workflow_stage_resource_and_failure(self):
        route, path = self.two_stage_route(route_id="rt-0123456789abcdef")
        canonical = ROUTE.canonical_route_path(self.artifact_root, route["route_id"])
        canonical.parent.mkdir(parents=True)
        path = path.rename(canonical)
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry)
        ledger = SUP.ledger_for(route)
        SUP.poll_once(route, ledger)
        payloads = []
        for value in (str(path), route["route_id"]):
            captured = subprocess.run(
                [sys.executable, str(HERE / "workflow-supervisor.py"),
                 "status", "--route", value, "--json"],
                cwd=self.base, capture_output=True, text=True,
                env={**os.environ, "AGENT_WORKFLOW_ROOT": str(self.workflow_root)})
            self.assertEqual(captured.returncode, 0, captured.stderr)
            payloads.append(json.loads(captured.stdout))
        self.assertEqual(payloads[0], payloads[1])
        payload = payloads[0]
        self.assertEqual(payload["route_file"], str(path.resolve()))
        for field in ("workflow_state", "current_stage", "next_stage", "terminal_nodes",
                      "terminal_gates", "resource_children", "failure_reason",
                      "updated_at", "human_gate_bindings", "claims"):
            self.assertIn(field, payload)
        self.assertEqual(payload["terminal_nodes"], ["verify"])
        self.assertEqual(payload["next_stage"], ["verify"])
        self.assertEqual([child["run_id"] for child in payload["resource_children"]],
                         ["fixture-run"])

    def test_status_shows_owner_completion_delivery_state_and_reason(self):
        # #1410: a completion left with no recipient after a plain `/clear` is visible in status,
        # and so is the reason its record was later settled.
        import dispatch_pending_delivery as pending

        route, path = self.two_stage_route(route_id="rt-0123456789abcdef")
        canonical = ROUTE.canonical_route_path(self.artifact_root, route["route_id"])
        canonical.parent.mkdir(parents=True)
        path = path.rename(canonical)
        self.base.chmod(0o700)
        jobs = self.base / "jobs.log"
        attempt, delivery_id = "att-" + "1" * 32, "delivery-" + "2" * 32
        jobs.write_text(
            f"now\tdone\t1\tp\towner\tattempt_id={attempt},dispatch_depth=1,worker_type=owner,"
            f"owner_route_id={route['route_id']},parent_sid=sess-before-clear,delivery_intent=1,"
            f"delivery_id={delivery_id}\n", encoding="utf-8")
        receipt = {"schema_version": 2, "state": "ready", "children": [{"attempt_id": attempt}]}
        pending.create(
            self.base, recipient_kind="claude-parent-runtime", recipient_key="sess-before-clear",
            delivery_id=delivery_id, session_generation="", session_generation_supported="0",
            attempt_ids=[attempt], parent_attempt_id="att-" + "3" * 32, route_id=route["route_id"],
            route_node="execute", receipt=receipt,
            receipt_digest=pending._canonical_receipt_digest(receipt),
            row_revisions={attempt: "revision-1"})

        def status(as_json=True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(SUP.cmd_status(SimpleNamespace(
                    route=str(path), jobs=str(jobs), json=as_json)), 0)
            return json.loads(out.getvalue()) if as_json else out.getvalue()

        # The route is still open: the record is pending and no reason is given.
        entry, = status()["owner_completion_delivery"]
        self.assertEqual((entry["attempt_id"], entry["state"], entry["reason"], entry["recipient"]),
                         (attempt, "pending", "-", "sess-bef"))
        # Closed with the record still open: undelivered, in both outputs.
        ROUTE.outcome_path(path).write_text(json.dumps({
            "route_id": route["route_id"], "route_hash": route["route_hash"]}), encoding="utf-8")
        entry, = status()["owner_completion_delivery"]
        self.assertEqual((entry["state"], entry["reason"]), ("pending", "undelivered"))
        self.assertIn(f"delivery   {attempt} pending undelivered", status(as_json=False))
        # Settled by the next session's notice: the reason says so.
        pending.expire_if_due(self.base, "sess-before-clear", delivery_id,
                              actor="dispatch-reconcile", reason="recipient-session-replaced")
        entry, = status()["owner_completion_delivery"]
        self.assertEqual((entry["state"], entry["reason"]), ("expired", "recipient-session-replaced"))
        self.assertIn(f"delivery   {attempt} expired recipient-session-replaced", status(as_json=False))
        # A route without a registered owner completion has nothing to show.
        jobs.write_text("", encoding="utf-8")
        self.assertEqual(status()["owner_completion_delivery"], [])
        text = status(as_json=False)
        self.assertNotIn("delivery   ", text)
        # An unreadable registry is a missing field, never a failed status.
        self.assertIsNone(SUP.owner_completion_delivery(route, path, self.base / "no-such.log"))

    def test_status_without_jobs_shows_owner_completion_delivery_from_one_registry_read(self):
        # A plain `workflow-supervisor status <route>` reads the default registry, the one the owner
        # projection uses, and reads it once for both.
        import dispatch_pending_delivery as pending

        route, path = self.two_stage_route(route_id="rt-0123456789abcdef")
        canonical = ROUTE.canonical_route_path(self.artifact_root, route["route_id"])
        canonical.parent.mkdir(parents=True)
        path = path.rename(canonical)
        self.base.chmod(0o700)
        jobs = self.base / "jobs.log"
        attempt, delivery_id = "att-" + "4" * 32, "delivery-" + "5" * 32
        jobs.write_text(
            f"now\tdone\t1\tp\towner\tattempt_id={attempt},dispatch_depth=1,worker_type=owner,"
            f"owner_route_id={route['route_id']},parent_sid=sess-before-clear,delivery_intent=1,"
            f"delivery_id={delivery_id}\n", encoding="utf-8")
        receipt = {"schema_version": 2, "state": "ready", "children": [{"attempt_id": attempt}]}
        pending.create(
            self.base, recipient_kind="claude-parent-runtime", recipient_key="sess-before-clear",
            delivery_id=delivery_id, session_generation="", session_generation_supported="0",
            attempt_ids=[attempt], parent_attempt_id="att-" + "6" * 32, route_id=route["route_id"],
            route_node="execute", receipt=receipt,
            receipt_digest=pending._canonical_receipt_digest(receipt),
            row_revisions={attempt: "revision-1"})
        reads = []
        real_rows = SUP._registry_rows

        def counted(jobs_path):
            reads.append(str(jobs_path))
            return real_rows(jobs_path)

        out = io.StringIO()
        with mock.patch.object(SUP, "default_jobs_path", return_value=jobs), \
             mock.patch.object(SUP, "_registry_rows", side_effect=counted), \
             contextlib.redirect_stdout(out):
            self.assertEqual(SUP.cmd_status(SimpleNamespace(route=str(path), jobs=None, json=True)), 0)
        payload = json.loads(out.getvalue())
        self.assertIsNone(payload["jobs_path"])
        self.assertEqual(payload["owner"]["attempt_id"], attempt)
        entry, = payload["owner_completion_delivery"]
        self.assertEqual((entry["attempt_id"], entry["state"], entry["recipient"]),
                         (attempt, "pending", "sess-bef"))
        self.assertEqual(reads, [str(jobs)])

    def test_status_text_notes_a_live_owner_closes_its_own_stage(self):
        # note2: a parent reading status while the owner is live still sees the
        # owner's own executable close line; the text adds one advisory line
        # saying the owner closes that stage. It is not a gate and it never
        # reaches the JSON payload.
        note = "owner is live — the owner closes its own stage"

        def build(route_id, *, running_parallel, extra_ready=False):
            nodes = [
                {"id": "prep", "kind": "dispatch-stage", "depends_on": [],
                 "outputs": ["prep.json"], "write_scope": ["prep.json"]},
                {"id": "execute", "kind": "capability-owner", "unit": "_kernel/owner",
                 "dispatch_depth": 1, "depends_on": ["prep"],
                 "outputs": ["execute.json"], "write_scope": ["execute.json"]},
                {"id": "parallel", "kind": "dispatch-stage", "depends_on": [],
                 "outputs": ["parallel.json"], "write_scope": ["parallel.json"]},
            ]
            if extra_ready:
                nodes.append({"id": "other", "kind": "dispatch-stage",
                              "depends_on": ["prep"], "outputs": ["other.json"],
                              "write_scope": ["other.json"]})
            route, path = self.write_route(nodes, route_id=route_id)
            canonical = ROUTE.canonical_route_path(self.artifact_root, route["route_id"])
            canonical.parent.mkdir(parents=True, exist_ok=True)
            path = path.rename(canonical)
            jobs = self.base / f"{route_id}-dispatch" / "jobs.log"
            jobs.parent.mkdir(parents=True, exist_ok=True)
            jobs.touch()
            ledger = SUP.ledger_for(route, str(jobs))
            with ledger.lock():
                ledger.set_workflow_state("READY")
                if running_parallel:
                    ledger.set_workflow_state("RUNNING")
                    ledger.record("parallel", "RUNNING")
                ledger.record("prep", "STAGE_SUCCEEDED")
            return route, path, jobs

        def write_owner(jobs, route_id, *, stage, status="open"):
            metadata = ",".join([
                "attempt_id=att-note2owner00001", "parent_sid=sess-note2",
                "dispatch_depth=1", "worker_type=owner",
                f"owner_route_id={route_id}", f"route_node={stage}",
                "harness=claude", "registered_worker=1",
                "execution_surface=registered-headless",
            ])
            jobs.write_text(
                "\t".join(["2026-09-03T00:00:00Z", status, str(self.base),
                           str(self.base), "fixture-owner", metadata]) + "\n",
                encoding="utf-8")

        def status_output(path, jobs, *, quiescence, as_json=False, steps=None):
            out = io.StringIO()
            patches = [patch_split(DC, "attempt_process_quiescence",
                                   return_value=DC.ProcessQuiescence(quiescence, "fixture"))]
            if steps is not None:
                patches.append(mock.patch(
                    "worker_bootstrap.human_run_step",
                    side_effect=lambda route, route_file, node, jobs=None, **kw:
                        steps.get(node.get("id"), "")))
            for patch in patches:
                patch.start()
            try:
                with contextlib.redirect_stdout(out):
                    self.assertEqual(SUP.cmd_status(SimpleNamespace(
                        route=str(path), jobs=str(jobs), json=as_json)), 0)
            finally:
                for patch in reversed(patches):
                    patch.stop()
            return out.getvalue()

        route, path, jobs = build("rt-note2-running", running_parallel=True)
        write_owner(jobs, route["route_id"], stage="execute")
        # Live owner, its row open, its stage still next with an executable
        # line: the advisory appears in text only.
        text = status_output(path, jobs, quiescence="live")
        self.assertIn("next step  ", text)
        self.assertIn(note, text)
        payload = json.loads(status_output(path, jobs, quiescence="live", as_json=True))
        self.assertEqual(payload["owner"]["liveness"], "live")
        self.assertIn("execute", payload["next_stage"])
        self.assertTrue(payload["next_steps"])
        self.assertNotIn(note, json.dumps(payload))
        # Ended or unverifiable owner: the close line stands alone, no note.
        for quiescence in ("quiescent", "unverifiable"):
            with self.subTest(quiescence=quiescence):
                text = status_output(path, jobs, quiescence=quiescence)
                self.assertIn("next step  ", text)
                self.assertNotIn(note, text)
        # Live owner whose row is already done: no note.
        write_owner(jobs, route["route_id"], stage="execute", status="done")
        self.assertNotIn(note, status_output(path, jobs, quiescence="live"))
        # Live owner on a stage that is not the next stage: no note, even
        # though another node's executable line is printed.
        write_owner(jobs, route["route_id"], stage="parallel")
        text = status_output(path, jobs, quiescence="live")
        self.assertIn("next step  ", text)
        self.assertNotIn(note, text)

        # Owner stage still next, but its own executable line is empty while
        # another next node's line is printed: no note (the advisory belongs
        # to the owner's own close line, not to any next_steps line).
        route, path, jobs = build("rt-note2-other-line", running_parallel=True,
                                   extra_ready=True)
        write_owner(jobs, route["route_id"], stage="execute")
        text = status_output(path, jobs, quiescence="live",
                             steps={"other": "complete other yourself: `fixture-other`"})
        self.assertIn("next step  ", text)
        self.assertIn("fixture-other", text)
        self.assertNotIn(note, text)

        # The live-owner projection itself: when it moves the owner stage to
        # running and out of next_stage, no advisory is added.
        route, path, jobs = build("rt-note2-ready", running_parallel=False)
        write_owner(jobs, route["route_id"], stage="execute")
        payload = json.loads(status_output(path, jobs, quiescence="live", as_json=True))
        self.assertEqual(payload["current_stage"], ["execute"])
        self.assertNotIn("execute", payload["next_stage"])
        self.assertNotIn(note, status_output(path, jobs, quiescence="live"))

    def test_resource_child_is_listed_even_when_the_global_index_misses_it(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry)
        children = SUP.resource_children(route, SUP.ledger_for(route))
        self.assertEqual([child["run_id"] for child in children], ["fixture-run"])

    def test_only_this_routes_runs_are_observed(self):
        """The index holds every run of the account; a status must not open the log and process of each."""
        route, path = self.two_stage_route()
        armed = self.resource_registry(exit_code=0)
        self.arm(path, armed)
        row = json.loads(armed.read_text(encoding="utf-8"))["runs"]["fixture-run"]
        # A sibling in the armed registry is this route's child even when it names no route.
        armed.write_text(json.dumps({"schema_version": 1, "runs": {
            "fixture-run": row, "sibling": {**row, "run_id": "sibling"}}}), encoding="utf-8")
        by_id, copied, other = (self.base / name for name in (
            f"{route['route_id']}.json", "copied-route.json", "rt-0123456789abcdef.json"))
        by_id.write_text(json.dumps(route), encoding="utf-8")
        copied.write_text(json.dumps(route), encoding="utf-8")
        other.write_text(json.dumps({**route, "route_id": "rt-0123456789abcdef"}), encoding="utf-8")
        shared = self.base / "shared-runs.json"
        shared.write_text(json.dumps({"schema_version": 1, "runs": {
            name: {**row, "run_id": name, "route": str(file)} for name, file in
            (("ours", by_id), ("ours-copied", copied), ("theirs", other))}}), encoding="utf-8")
        index = self.base / "index.json"
        index.write_text(json.dumps({"schema_version": 1, "registries": {
            str(n): {"path": str(file)} for n, file in enumerate((armed, shared))}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_RESOURCE_RUN_INDEX": str(index)}), \
             mock.patch.object(SUP.RR, "normalize_run", wraps=SUP.RR.normalize_run) as observed:
            children = SUP.resource_children(route, SUP.ledger_for(route))
        ours = ["fixture-run", "ours", "ours-copied", "sibling"]
        self.assertEqual(sorted(child["run_id"] for child in children), ours)
        self.assertEqual(sorted(call.args[0] for call in observed.call_args_list), ours)


# ---------------------------------------------------------------------------
# E. resource-runner lifecycle
# ---------------------------------------------------------------------------
class TestResourceLifecycle(WorkflowFixture):
    def run_registry(self):
        return self.base / "runs.json"

    def test_reap_persists_terminal_status_exit_code_and_ended_at(self):
        registry = self.run_registry()
        sentinel = self.base / "job.log.exit"
        sentinel.write_text("0", encoding="utf-8")
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"job": {
            "run_id": "job", "pid": 999999997, "starttime": "5",
            "command_hash": "a" * 64, "process_group": 999999997,
            "cwd": str(self.base), "log": str(self.base / "job.log"),
            "sentinel": str(sentinel), "command": ["true"], "status": "running",
        }}}), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(RUNNER_CLI), "--registry", str(registry),
             "reap", "--run-id", "job"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["workflow_state"], "STAGE_SUCCEEDED")
        self.assertIsNotNone(payload["ended_at"])
        stored = json.loads(registry.read_text())["runs"]["job"]
        self.assertEqual(stored["status"], "succeeded")

    def test_no_stale_running_survives_an_observation(self):
        registry = self.run_registry()
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"job": {
            "run_id": "job", "pid": 999999996, "starttime": "5",
            "command_hash": "b" * 64, "process_group": 999999996,
            "cwd": str(self.base), "log": str(self.base / "job.log"),
            "sentinel": str(self.base / "absent.exit"), "command": ["true"],
            "status": "running",
        }}}), encoding="utf-8")
        subprocess.run([sys.executable, str(RUNNER_CLI), "--registry", str(registry),
                        "status", "--run-id", "job"], capture_output=True, text=True, check=True)
        stored = json.loads(registry.read_text())["runs"]["job"]
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["failure_class"], "no-exit-sentinel")

    def test_sentinel_wrapper_persists_the_payload_exit_status(self):
        registry = self.run_registry()
        log = self.base / "direct.log"
        sentinel = Path(str(log) + ".exit")
        runner = _load("resource_runner_direct", "utilities/resource-runner.py")
        with open(log, "ab") as stream:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", runner.SENTINEL_SCRIPT, "resource-runner",
                 "sh", "-c", "read token; exit 7"],
                cwd=self.base, env={**os.environ, "AGENT_RESOURCE_SENTINEL": str(sentinel)},
                stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        self.addCleanup(cleanup)
        identity = None
        for _ in range(50):
            identity = SUP.RR.proc_identity(proc.pid)
            if identity:
                break
            time.sleep(0.01)
        self.assertIsNotNone(identity)
        # Observe the real live wrapper before permitting the payload to
        # exit; an immediate `exit 7` raced /proc observation under load.
        proc.communicate(b"release\n", timeout=30)
        for _ in range(100):
            if sentinel.is_file():
                break
            time.sleep(0.02)
        self.assertEqual(sentinel.read_text().strip(), "7",
                         "the wrapper must persist the payload exit status")
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"job": {
            **identity, "run_id": "job", "process_group": proc.pid,
            "cwd": str(self.base), "log": str(log), "sentinel": str(sentinel),
            "command": ["sh", "-c", "read token; exit 7"], "status": "running",
            "parent_attempt_id": "att-fixture", "workflow_state": "RUNNING",
        }}}), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(RUNNER_CLI), "--registry", str(registry),
             "reap", "--run-id", "job"], capture_output=True, text=True)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["exit_code"], 7)
        self.assertEqual(payload["failure_class"], "exit-7")
        self.assertEqual(payload["parent_attempt_id"], "att-fixture")


    def test_inherit_resource_watch_copies_source_bytes_once(self):
        source = {"route_id": "rt-inherit-source", "route_hash": "sha256:source",
                  "artifact_root": str(self.base), "nodes": [{"id": "full-run"}]}
        successor = {"route_id": "rt-inherit-successor", "route_hash": "sha256:successor",
                     "artifact_root": str(self.base),
                     "continuation_contract_version": 1,
                     "reason": "owner-pin-handoff:att-old:claude",
                     "source_route_id": source["route_id"],
                     "source_route_hash": source["route_hash"],
                     "nodes": [{"id": "full-run"}]}
        registry = self.base / "runs.json"
        registry.write_text(json.dumps({"schema_version": 1, "runs": {}}))
        jobs_path = self.base / "jobs.log"
        jobs_path.write_text("")
        armed = {"route_id": source["route_id"], "route_hash": source["route_hash"],
                 "route_file": str(self.base / "source-route.json"), "node": "full-run",
                 "predecessor_kind": "resource", "predecessor_id": "run-1",
                 "resource_registry": str(registry), "jobs": str(jobs_path),
                 "successor_external": True, "successors": ["run-verify"]}
        source_ledger = SUP.ledger_for(source, str(jobs_path))
        SUP.armed_dir(source_ledger).mkdir(parents=True, exist_ok=True)
        source_path = SUP.armed_dir(source_ledger) / "full-run.json"
        source_path.write_text(json.dumps(armed))
        source_bytes = source_path.read_bytes()
        holder = {"inherited": True, "route_id": successor["route_id"],
                  "route_hash": successor["route_hash"],
                  "route_file": str(self.base / "successor-route.json"),
                  "origin": {"route_file": armed["route_file"],
                             "route_id": source["route_id"],
                             "route_hash": source["route_hash"]},
                  "chain": [{"route_id": successor["route_id"],
                             "route_hash": successor["route_hash"],
                             "route_file": str(self.base / "successor-route.json"),
                             "owner_attempt_id": "att-old"}]}
        ledger = SUP.ledger_for(successor, str(jobs_path))
        self.assertTrue(SUP.inherit_resource_watch(successor, ledger, armed, holder))
        target = SUP.armed_dir(ledger) / "full-run.json"
        self.assertEqual(target.read_bytes(), source_bytes)
        self.assertEqual(source_path.read_bytes(), source_bytes)
        self.assertFalse(SUP.inherit_resource_watch(successor, ledger, armed, holder))
        arm_entries = [entry for entry in ledger.journal()
                       if entry.get("actor") == "arm" and entry.get("node") == "full-run"]
        self.assertEqual(len(arm_entries), 1, arm_entries)
        inherited = (arm_entries[0].get("evidence") or {}).get("inherited_watch") or {}
        self.assertEqual(inherited.get("source_route_id"), source["route_id"])
        self.assertEqual(inherited.get("source_owner_attempt_id"), "att-old")
        self.assertEqual(inherited.get("watch_sha256"),
                         hashlib.sha256(source_bytes).hexdigest())
        self.assertEqual(source_path.read_bytes(), source_bytes)

        conflict_route = {**successor, "route_id": "rt-inherit-conflict",
                          "route_hash": "sha256:conflict"}
        conflict_ledger = SUP.ledger_for(conflict_route, str(jobs_path))
        SUP.armed_dir(conflict_ledger).mkdir(parents=True, exist_ok=True)
        (SUP.armed_dir(conflict_ledger) / "full-run.json").write_text(
            json.dumps({**armed, "successor_external": False}))
        with self.assertRaisesRegex(SUP.SupervisorError, "resource-watch-binding-conflict"):
            SUP.inherit_resource_watch(conflict_route, conflict_ledger, armed, holder)

# ---------------------------------------------------------------------------
# F. the graph contract itself, and the detached-resource regression
# ---------------------------------------------------------------------------
class TestGraphContract(unittest.TestCase):
    def setUp(self):
        self.registry = TOPO.load_registry()

    def recipe(self, capability, mode):
        return TOPO.resolve_recipe(self.registry, capability, mode)

    def test_every_recipe_declares_a_terminal_and_full_continuations(self):
        for recipe in self.registry["recipes"]:
            nodes = recipe["standard_plus"]["nodes"]
            dependents = {node["id"]: [] for node in nodes}
            for node in nodes:
                for dep in node.get("depends_on", []):
                    dependents[dep].append(node["id"])
            sinks = [node for node in nodes if not dependents[node["id"]]]
            self.assertTrue(sinks, recipe["capability"])
            for node in sinks:
                self.assertTrue(node.get("terminal"), (recipe["capability"], node["id"]))
                self.assertNotEqual(node["kind"], "resource-runner")
            for node in nodes:
                if dependents[node["id"]]:
                    self.assertIn(node["continuation"]["kind"],
                                  self.registry["continuation_kinds"],
                                  (recipe["capability"], node["id"]))

    def test_detached_resource_shape_is_refused_at_registry_validation(self):
        """The original lab-setup graph — training as the last node — no longer compiles."""
        broken = copy.deepcopy(self.registry)
        recipe = next(r for r in broken["recipes"]
                      if r["capability"] == "autopilot-lab" and "setup" in r["modes"])
        nodes = recipe["standard_plus"]["nodes"]
        recipe["standard_plus"]["nodes"] = [n for n in nodes
                                            if n["id"] not in ("run-verify", "handoff")]
        # run-verify became a parallel-group anchor (W3); drop its group too
        # so the registry validates down to the terminal-shape assertion.
        recipe["standard_plus"]["parallel_groups"] = [
            g for g in recipe["standard_plus"].get("parallel_groups", [])
            if g.get("node") != "run-verify"
        ]
        full_run = next(n for n in recipe["standard_plus"]["nodes"] if n["id"] == "full-run")
        full_run.pop("continuation", None)
        full_run["terminal"] = True
        full_run["terminal_gate"] = full_run["completion_gate"]
        recipe["conditional_extensions"][0]["after"] = ["full-run"]
        recipe["completion_gates"] = [g for g in recipe["completion_gates"]
                                      if g not in ("lab-run-verify", "lab-setup-handoff")]
        recipe["resume_retry_boundaries"] = [b for b in recipe["resume_retry_boundaries"]
                                             if b not in ("run-verify", "handoff")]
        with self.assertRaises(TOPO.TopologyError) as caught:
            TOPO.validate_registry(broken)
        self.assertIn("detached resource run can never be the workflow terminal",
                      str(caught.exception))

    def test_a_detached_node_may_not_claim_a_non_supervised_continuation(self):
        broken = copy.deepcopy(self.registry)
        recipe = next(r for r in broken["recipes"]
                      if r["capability"] == "autopilot-lab" and "eval" in r["modes"])
        node = next(n for n in recipe["standard_plus"]["nodes"] if n["id"] == "eval-run")
        node["continuation"] = {"kind": "inline-next"}
        with self.assertRaisesRegex(TOPO.TopologyError, "cannot continue itself"):
            TOPO.validate_registry(broken)

    def test_a_stage_with_no_continuation_is_refused(self):
        broken = copy.deepcopy(self.registry)
        recipe = next(r for r in broken["recipes"] if r["capability"] == "autopilot-code")
        node = next(n for n in recipe["standard_plus"]["nodes"] if n["id"] == "execute")
        node.pop("continuation")
        with self.assertRaisesRegex(TOPO.TopologyError, "requires a continuation"):
            TOPO.validate_registry(broken)

    def test_an_unbound_human_gate_is_refused(self):
        broken = copy.deepcopy(self.registry)
        recipe = next(r for r in broken["recipes"] if r["capability"] == "autopilot-ship")
        recipe["human_gates"] = ["deploy-authorization", "invented-gate"]
        with self.assertRaisesRegex(TOPO.TopologyError, "bind to exactly one node"):
            TOPO.validate_registry(broken)

    def test_lab_setup_graph_carries_the_run_through_verification_to_handoff(self):
        recipe = self.recipe("autopilot-lab", "setup")
        ids = [node["id"] for node in recipe["standard_plus"]["nodes"]]
        self.assertEqual(ids, ["scaffold", "smoke", "full-run", "run-verify", "handoff"])
        by_id = {node["id"]: node for node in recipe["standard_plus"]["nodes"]}
        self.assertEqual(by_id["smoke"]["continuation"], {"kind": "inline-next"})
        self.assertEqual(recipe["human_gates"], [])
        self.assertEqual(recipe["human_gate_bindings"], [])
        self.assertEqual(by_id["full-run"]["continuation"], {"kind": "supervised"})
        self.assertTrue(by_id["handoff"]["terminal"])
        self.assertEqual(recipe["conditional_extensions"][0]["after"], ["handoff"])

    def test_lab_eval_resource_node_is_supervised_and_sync_is_terminal(self):
        recipe = self.recipe("autopilot-lab", "eval")
        by_id = {node["id"]: node for node in recipe["standard_plus"]["nodes"]}
        self.assertEqual(by_id["eval-run"]["continuation"], {"kind": "supervised"})
        self.assertTrue(by_id["sync"]["terminal"])

    def test_ship_default_has_start_approval_and_no_entry_gate(self):
        recipe = self.recipe("autopilot-ship", "default")
        by_id = {node["id"]: node for node in recipe["standard_plus"]["nodes"]}
        self.assertIn("deploy", by_id)
        self.assertIn("post-deploy-verify", by_id)
        self.assertEqual(recipe["human_gates"], [])
        self.assertEqual(recipe["human_gate_bindings"], [])
        self.assertEqual(TOPO.part_row(TOPO.load_registry(), "autopilot-ship:deploy")["start_approval"], "deploy")
        for reviewer in ("security-review", "release-review"):
            self.assertEqual(by_id[reviewer]["continuation"], {"kind": "inline-next"})
        self.assertTrue(by_id["post-deploy-verify"]["terminal"])

    def test_apply_default_has_start_approval_and_inline_verify(self):
        recipe = self.recipe("autopilot-apply", "default")
        by_id = {node["id"]: node for node in recipe["standard_plus"]["nodes"]}
        self.assertEqual(recipe["human_gates"], [])
        self.assertEqual(recipe["human_gate_bindings"], [])
        self.assertEqual(by_id["verify"]["continuation"], {"kind": "inline-next"})
        self.assertEqual(TOPO.part_row(TOPO.load_registry(), "autopilot-apply:handback")["start_approval"], "handback")

    def test_code_route_terminal_is_the_report(self):
        recipe = self.recipe("autopilot-code", "dev")
        by_id = {node["id"]: node for node in recipe["standard_plus"]["nodes"]}
        self.assertTrue(by_id["report"]["terminal"])
        self.assertEqual(by_id["execute"]["continuation"], {"kind": "inline-next"})


class TestSealedRoutes(unittest.TestCase):
    """The compiled route must carry the contract, not just the registry."""

    def compile(self, capability, mode, signals):
        with tempfile.TemporaryDirectory() as td:
            return compile_fixture(capability, mode, td, signals)

    def test_lab_setup_route_seals_terminal_handoff_and_supervised_run(self):
        route = self.compile("autopilot-lab", "setup", ["resource-run"])
        contract = route["workflow_contract"]
        self.assertEqual(contract["terminal_nodes"], ["handoff"])
        self.assertEqual(contract["continuations"]["full-run"], "supervised")
        self.assertEqual(contract["continuations"]["smoke"], "inline-next")
        self.assertEqual(route["human_gates"], [])
        self.assertEqual(route["human_gate_bindings"], [])
        ROUTE.verify_route(route, route["cwd"])

    def test_ship_route_seals_post_deploy_verification(self):
        route = self.compile("autopilot-ship", "default", ["human-gate"])
        self.assertEqual(route["workflow_contract"]["terminal_nodes"],
                         ["post-deploy-verify"])
        ROUTE.verify_route(route, route["cwd"])

    def test_code_route_seals_the_report_terminal(self):
        route = self.compile("autopilot-code", "dev", ["shared-contract"])
        self.assertEqual(route["workflow_contract"]["terminal_nodes"], ["report"])
        ROUTE.verify_route(route, route["cwd"])

    def test_tampered_workflow_contract_fails_verification(self):
        route = self.compile("autopilot-lab", "eval", ["gpu"])
        route["workflow_contract"]["terminal_nodes"] = ["eval-run"]
        route["route_hash"] = ROUTE.route_hash(route)
        route["route_id"] = "rt-" + route["route_hash"].split(":", 1)[1][:16]
        with self.assertRaisesRegex(ValueError, "workflow contract"):
            ROUTE.verify_route(route, route["cwd"])

    def test_direct_route_declares_its_single_terminal(self):
        with tempfile.TemporaryDirectory() as td:
            direct = ROUTE.compile_route(
                "autopilot-code", "dev", "direct", td, td,
                predicates=["atomic-outcome", "known-scope", "no-shared-contract",
                            "no-resource-run", "no-artifact-handoff",
                            "no-independent-verifier", "focused-verification"],
                signals=[], transport=None, inline_reason="atomic-direct",
                tracking="tracked", tracked_gate_evidence=copy.deepcopy(GATE))
            self.assertEqual(direct["workflow_contract"]["terminal_nodes"], ["inline"])
            self.assertEqual(direct["workflow_contract"]["continuations"], {})
            ROUTE.verify_route(direct, td)


class OwnerInputIdentityLineageTest(unittest.TestCase):
    def test_pinned_resource_owner_accepts_attempt_lineage_only(self):
        jobs = "/tmp/workflow-owner-lineage/jobs.log"
        parent = SimpleNamespace(status="open", metadata={
            "attempt_id": "att-owner", "pid": "555", "pid_start": "300",
            "owner_identity_lineage": "444:200+333:100",
        })
        input_module = SimpleNamespace(
            _target=lambda _jobs, _attempt: (parent, "target"),
            supervisor_lease_is_held=lambda *_args: True,
        )
        value = {"target": "target", "thread_id": "thread-1", "requests": []}
        route = {"route_id": "rt-owner", "route_hash": "sha256:owner"}
        armed = {"jobs": jobs, "route_id": "rt-owner", "route_hash": "sha256:owner"}
        # The row names its sealed route file; an unreadable address is an
        # unobserved holder, never a current one.
        route_dir = tempfile.TemporaryDirectory()
        self.addCleanup(route_dir.cleanup)
        route_file = Path(route_dir.name) / "rt-owner.json"
        route_file.write_text(json.dumps(route), encoding="utf-8")
        resource = {"route": str(route_file), "node": "full-run", "run_id": "run-1",
                    "parent_attempt_id": "att-owner", "owner_wait": {
            "session_id": "thread-1", "route_id": "rt-owner", "route_hash": "sha256:owner",
            "jobs": str(Path(jobs).resolve()), "parent_attempt_id": "att-owner",
            "owner_pid": 444, "owner_start": "200",
        }}
        self.assertTrue(SUP._owner_input_matches_locked(
            route, armed, resource, "att-owner", "thread-1", value, input_module))
        resource["owner_wait"]["owner_pid"] = 222
        resource["owner_wait"]["owner_start"] = "99"
        self.assertFalse(SUP._owner_input_matches_locked(
            route, armed, resource, "att-owner", "thread-1", value, input_module))


class TestCapabilityIntegration(WorkflowFixture):
    """One end-to-end pass per capability family, on the real compiled graphs."""

    def compiled(self, capability, mode, signals):
        route = compile_fixture(capability, mode, str(self.base), signals)
        path = self.base / f"{route['route_id']}.json"
        path.write_text(json.dumps(route, indent=2), encoding="utf-8")
        return route, path

    def test_old_lab_route_is_read_without_rewriting_its_sealed_gate(self):
        """A route sealed before the topology change keeps its original gate binding."""
        route = {
            "route_id": "rt-a73c20eda0f0f01e",
            "route_hash": "sha256:a73c20eda0f0f01ed5fda2c8bbc9acb3f469c2698ad0203ab1c458c567b4e98c",
            "human_gates": ["full-run-authorization"],
            "human_gate_bindings": [
                {"gate": "full-run-authorization", "node": "full-run", "position": "entry"}
            ],
            "nodes": [
                {"id": "smoke", "continuation": {
                    "kind": "human-gate", "gate": "full-run-authorization"}},
                {"id": "full-run", "continuation": {"kind": "supervised"}},
            ],
        }
        path = self.base / "old-lab-route.json"
        sealed_bytes = (json.dumps(route, indent=2) + "\n").encode("utf-8")
        path.write_bytes(sealed_bytes)
        sealed_hash = route["route_hash"]

        loaded = SUP.load_route(path)

        self.assertEqual(path.read_bytes(), sealed_bytes)
        self.assertEqual(loaded["route_hash"], sealed_hash)
        self.assertEqual(loaded["human_gate_bindings"], route["human_gate_bindings"])
        self.assertEqual(loaded["nodes"][0]["continuation"], {
            "kind": "human-gate", "gate": "full-run-authorization"})
        ledger = WS.WorkflowLedger(loaded["route_id"], loaded["route_hash"],
                                   root=self.workflow_root)
        ledger.set_workflow_state("READY", evidence={}, actor="fixture")
        ledger.set_workflow_state("BLOCKED_HUMAN_GATE",
                                  evidence={"gate": "full-run-authorization"}, actor="fixture")
        resolution = WS.human_gate_resolution(ledger.journal(), "full-run-authorization")
        self.assertEqual(resolution["status"], "blocked")
        self.assertEqual(resolution["epoch"], 1)
        self.assertEqual(path.read_bytes(), sealed_bytes)


    def test_lab_setup_run_advances_to_verification_exactly_once(self):
        """A finished training run carries itself forward.

        When training finishes, the `autopilot-lab --mode setup` graph's
        supervisor must now advance `full-run` into `run-verify` — once, and only on
        genuine terminal evidence.
        """
        route, path = self.compiled("autopilot-lab", "setup", ["resource-run"])
        self.assertEqual(route["workflow_contract"]["terminal_nodes"], ["handoff"])
        registry = self.resource_registry(exit_code=0)
        marker = self.arm(path, registry, node="full-run")
        ledger = SUP.ledger_for(route)
        result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "advanced")
        self.assertEqual([row["successor"] for row in result[0]["successors"]],
                         ["run-verify"])
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertEqual(marker.read_text(), "x")
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "settled")
        self.assertEqual(marker.read_text(), "x")
        # Training succeeding is not the workflow succeeding.
        self.assertNotEqual(ledger.state()["workflow_state"], "COMPLETE")

    def test_lab_eval_run_advances_into_metrics(self):
        route, path = self.compiled("autopilot-lab", "eval", ["gpu"])
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, node="eval-run")
        result = SUP.poll_once(route, SUP.ledger_for(route))
        self.assertEqual([row["successor"] for row in result[0]["successors"]], ["metrics"])

    def test_code_stages_are_inline_and_a_failed_registered_attempt_is_not_success(self):
        """Code stages continue in-payload; a supervisor must refuse to fake that.

        The failure evidence path still has to be exact, because the same registered
        attempt rows feed every capability that *does* supervise.
        """
        route, path = self.compiled("autopilot-code", "dev", ["shared-contract"])
        registry = self.resource_registry(exit_code=0)
        for node in ("execute", "test", "plan"):
            with self.assertRaisesRegex(SUP.SupervisorError, "supervisor governs only"):
                self.arm(path, registry, node=node)
        self.assertEqual(SUP.ledger_for(route).claims(), {})

        jobs = self.base / "jobs.log"
        def row(status, note, failure_class):
            meta = (f"attempt_id=att-code,route_node=execute,note={note},"
                    f"failure_class={failure_class}")
            return "\t".join(["2026-08-04T00:00:00Z", status, "repo", str(self.base),
                              "slug", meta])
        jobs.write_text(row("done", "dead-limit", "capacity") + "\n", encoding="utf-8")
        evidence = SUP.registered_evidence({"predecessor_id": "att-code", "jobs": str(jobs)})
        self.assertTrue(evidence["terminal"])
        self.assertFalse(evidence["succeeded"])
        jobs.write_text(row("done", "completed-marker", "pass") + "\n", encoding="utf-8")
        self.assertTrue(SUP.registered_evidence(
            {"predecessor_id": "att-code", "jobs": str(jobs)})["succeeded"])
        jobs.write_text(row("open", "", "") + "\n", encoding="utf-8")
        self.assertFalse(SUP.registered_evidence(
            {"predecessor_id": "att-code", "jobs": str(jobs)})["terminal"])

    def test_ship_readiness_does_not_raise_a_deploy_authorization_gate(self):
        route, _path = self.compiled("autopilot-ship", "default", [])
        self.assertEqual(route["human_gates"], [])
        self.assertEqual(route["human_gate_bindings"], [])
        ledger = SUP.ledger_for(route)

        def complete_ancestors(target):
            by_id = {node["id"]: node for node in route["nodes"]}
            pending = list(by_id[target].get("depends_on") or [])
            ancestors = set()
            while pending:
                node_id = pending.pop()
                if node_id in ancestors:
                    continue
                ancestors.add(node_id)
                pending.extend(by_id[node_id].get("depends_on") or [])
            for node in route["nodes"]:
                if node["id"] in ancestors:
                    ledger.record(node["id"], "STAGE_SUCCEEDED", actor="fixture-readiness")
            return by_id[target]

        deploy = complete_ancestors("deploy")
        _running, next_stage = SUP._stage_projection(route, ledger.state()["nodes"])
        self.assertEqual(next_stage, ["deploy"])
        DC._human_gate_entry_fence(route, deploy, self.base / "jobs.log")

        lab, _ = self.compiled("autopilot-lab", "setup", [])
        lab_ledger = SUP.ledger_for(lab)
        lab_ledger.record("smoke", "STAGE_SUCCEEDED", actor="fixture-readiness")
        _running, next_stage = SUP._stage_projection(lab, lab_ledger.state()["nodes"])
        self.assertEqual(next_stage, ["full-run"])
        DC._human_gate_entry_fence(
            lab, next(node for node in lab["nodes"] if node["id"] == "full-run"),
            self.base / "jobs.log")

        apply, _ = self.compiled("autopilot-apply", "default", [])
        apply_ledger = SUP.ledger_for(apply)
        apply_ledger.record("verify", "STAGE_SUCCEEDED", actor="fixture-readiness")
        _running, next_stage = SUP._stage_projection(apply, apply_ledger.state()["nodes"])
        self.assertEqual(next_stage, ["handback"])
        DC._human_gate_entry_fence(
            apply, next(node for node in apply["nodes"] if node["id"] == "handback"),
            self.base / "jobs.log")

    def test_generic_monitor_workflow_advances_only_on_a_matched_condition(self):
        """A composed observe → condition → approved-action → verify graph."""
        compose = _load("compose_route", "utilities/compose-route.py")
        topology = TOPO.load_registry()
        # SD-88: composed ad-hoc stages must carry the two-axis demand; the
        # fixture supplies it explicitly instead of a role-derived default.
        demand = {"schema_version": 1, "judgment_requirement": "predetermined",
                  "execution_scope": "short-local",
                  "judgment_reason": "Monitor fixture with a fixed condition.",
                  "execution_reason": "One bounded fixture action.",
                  "evidence_refs": ["fixture:monitor-workflow"]}
        units = [
            {"id": "observe", "unit": "qa/data-curate", "kind": "map-worker",
             "write_scope": ["shards/observe/**"], "outputs": ["shards/observe/state.json"],
             "gate": "note-scan", "continuation": {"kind": "monitor",
                                                   "monitor": "external-state-change"},
             "profile_demand": demand},
            {"id": "act", "unit": "dev/backend", "depends_on": ["observe"],
             "write_scope": ["source/**"], "outputs": ["source-diff"],
             "gate": "code-execute", "profile_demand": demand},
            # F3: a node's path-shaped outputs must land inside that node's own
            # write_scope. `reviews/monitor-verdict.json` is a sibling of
            # `reviews/monitor/`, not a member of it, so the composed recipe
            # declared an output the verify node could not write.
            {"id": "verify", "unit": "qa/test", "depends_on": ["act"],
             "write_scope": ["reviews/monitor/**"],
             "outputs": ["reviews/monitor/verdict.json"], "gate": "code-test",
             "profile_demand": demand},
        ]
        recipe = compose.build_recipe(
            "autopilot-code", "dev", units, topology_class="staged",
            quick_write_scope=["source/**"],
            quick_model_profile=topology["owner_profile_by_intensity"]["quick"],
            gate_index=compose.unit_io_gate_index(topology),
            cycle_anchors=["analysis_project"], map_anchor="shards",
            review_anchor="reviews",
            human_gate_bindings=[{"gate": "approved-action", "node": "act",
                                  "position": "entry"}],
        )
        by_id = {node["id"]: node for node in recipe["standard_plus"]["nodes"]}
        # An entry gate on the action node outranks the declared monitor: an approved
        # action is a human decision, not an automatic consequence of a match.
        self.assertEqual(by_id["observe"]["continuation"],
                         {"kind": "human-gate", "gate": "approved-action"})
        self.assertTrue(by_id["verify"]["terminal"])

        unattended = copy.deepcopy(units)
        recipe = compose.build_recipe(
            "autopilot-code", "dev", unattended, topology_class="staged",
            quick_write_scope=["source/**"],
            quick_model_profile=topology["owner_profile_by_intensity"]["quick"],
            gate_index=compose.unit_io_gate_index(topology),
            cycle_anchors=["analysis_project"], map_anchor="shards",
            review_anchor="reviews",
        )
        route = ROUTE.compile_composed_route(
            recipe, "dev", "standard", str(self.base), str(self.base),
            predicates=[], signals=["independent-verifier"], transport="headless",
            transport_evidence="fixture", tracking="tracked",
            tracked_gate_evidence=copy.deepcopy(GATE),
            dispatch_evidence=dispatch_evidence(self.base))
        self.assertEqual(route["workflow_contract"]["continuations"]["observe"], "monitor")
        self.assertEqual(route["workflow_contract"]["terminal_nodes"], ["verify"])
        path = self.base / f"{route['route_id']}.json"
        path.write_text(json.dumps(route, indent=2), encoding="utf-8")
        registry = self.resource_registry(exit_code=0)
        condition = self.base / "condition.json"
        condition.write_text(json.dumps({"condition": "pending"}), encoding="utf-8")
        marker = self.arm(path, registry, node="observe",
                          extra=["--monitor-evidence", str(condition)])
        ledger = SUP.ledger_for(route)
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "wait-monitor")
        condition.write_text(json.dumps({"condition": "matched"}), encoding="utf-8")
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "advanced")
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertEqual(marker.read_text(), "x")


class TestRouteClosure(unittest.TestCase):
    """A cycle that edits the registry must still be able to close its own route."""

    def setUp(self):
        # `close_route`/`route_status` now read completion markers through
        # `resolve_agent_home()`; isolate AGENT_HOME so those reads never touch the
        # real installed home.
        self.tmp_home = tempfile.TemporaryDirectory()
        (Path(self.tmp_home.name) / "core").mkdir(parents=True)
        (Path(self.tmp_home.name) / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        self._previous_agent_home = os.environ.get("AGENT_HOME")
        os.environ["AGENT_HOME"] = self.tmp_home.name
        self.addCleanup(self._restore_agent_home)

    def _restore_agent_home(self):
        if self._previous_agent_home is None:
            os.environ.pop("AGENT_HOME", None)
        else:
            os.environ["AGENT_HOME"] = self._previous_agent_home
        self.tmp_home.cleanup()

    def compile(self, cwd):
        return compile_fixture("autopilot-code", "dev", cwd, ["shared-contract"])

    def test_a_registry_edit_does_not_orphan_the_route_that_made_it(self):
        with tempfile.TemporaryDirectory() as td:
            route = self.compile(td)
            path = Path(td) / "route.json"
            ROUTE.write_once(path, route)
            stale = dict(route, registry_digest="sha256:" + "0" * 64)
            stale["route_hash"] = ROUTE.route_hash(stale)
            stale["route_id"] = "rt-" + stale["route_hash"].split(":", 1)[1][:16]
            stale_path = Path(td) / "stale-route.json"
            ROUTE.write_once(stale_path, stale)

            verified = ROUTE.verify_route(stale)
            # The per-capability digest is still current: an unrelated global registry
            # digest change does not stale this sealed route under current semantics.
            self.assertTrue(verified.get("_registry_current", True))
            outcome, created = ROUTE.close_route(verified, stale_path, "deadbeef", "superseded")
            self.assertTrue(created)
            self.assertIs(outcome["registry_current"], True)
            self.assertEqual(outcome["route_id"], stale["route_id"])

            fresh, _created = ROUTE.close_route(
                ROUTE.verify_route(route, allow_stale_registry=True), path, "deadbeef", "done")
            self.assertIs(fresh["registry_current"], True)

            rows = {row["route_id"]: row for row in ROUTE.route_status(td)}
            self.assertTrue(all(row["closed"] for row in rows.values()))
            self.assertIs(rows[stale["route_id"]]["registry_current"], True)

    def test_a_tampered_route_is_never_closable(self):
        with tempfile.TemporaryDirectory() as td:
            route = self.compile(td)
            route["nodes"][0]["write_scope"] = ["source/**"]
            # The route compiler may reject the changed node scope before it
            # reaches the later sealed-hash comparison. Either refusal keeps
            # the modified route from being closed.
            with self.assertRaises(ValueError):
                ROUTE.verify_route(route, allow_stale_registry=True)


class TestParentResumeOncePerBatch(unittest.TestCase):
    """Managed completion resumes the parent thread once per batch, not per child."""

    def test_a_batch_receipt_is_consumed_exactly_once(self):
        join = _load("dispatch_completion_join", "utilities/dispatch_completion_join.py")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "parent-session.json"
            session = "session-fixture"
            for attempt in ("att-one", "att-two"):
                join.register_parent_session_attempt(path, session, attempt)
            state = join.read_parent_session_batch_state(path, session)
            self.assertEqual(set(state.attempt_ids), {"att-one", "att-two"})
            join.write_parent_session_state(path, session, {"att-one", "att-two"},
                                            attempt_ids={"att-one", "att-two"})
            self.assertTrue(join.consume_parent_session_attempt(path, session, "att-one"))
            self.assertFalse(join.consume_parent_session_attempt(path, session, "att-one"),
                             "a delivered receipt may not wake the parent twice")
            self.assertTrue(join.consume_parent_session_attempt(path, session, "att-two"))
            self.assertFalse(path.exists())


# ---------------------------------------------------------------------------
# D. root-scoped read-only survey (P3)
# ---------------------------------------------------------------------------
class TestSurveyLedgerRoot(unittest.TestCase):
    """`default_ledger_root()` must resolve through the validated agent-home resolver,
    not a bare `AGENT_HOME`-or-checkout-`ROOT` fallback -- the exact bug that made a
    linked-worktree `status` call report `CREATED`/empty for a route that was really
    `RUNNING` under the actual installed `AGENT_HOME`."""

    def setUp(self):
        self._previous = {key: os.environ.get(key)
                          for key in ("AGENT_WORKFLOW_ROOT", "AGENT_HOME", "CLAUDE_HOME", "HOME")}
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_default_ledger_root_uses_validated_agent_home(self):
        for key in ("AGENT_WORKFLOW_ROOT", "AGENT_HOME", "CLAUDE_HOME"):
            os.environ.pop(key, None)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "agent_setting" / "core").mkdir(parents=True)
            (home / "agent_setting" / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
            os.environ["HOME"] = str(home)
            # Red before P3: the old fallback returned the utility checkout `ROOT`
            # (this repo's own worktree), never the real installed `agent_setting`.
            # The expected root is derived through the same
            # `resolve_dispatch_state_root(resolve_agent_home())` call
            # `default_ledger_root()` makes (review N-4): a hardcoded
            # `.../.dispatch` literal goes stale the moment `AGENT_DISPATCH_JOBS`
            # is inherited (every registered worker's environment), since that
            # env var -- not `agent_setting` -- then decides the state root.
            expected = DC.resolve_dispatch_state_root(home / "agent_setting") / "workflow"
            self.assertEqual(WS.default_ledger_root(), expected)
            self.assertNotEqual(WS.default_ledger_root(), WS.ROOT / ".dispatch" / "workflow")

    def test_agent_workflow_root_override_still_takes_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "explicit-workflow-root"
            os.environ["AGENT_WORKFLOW_ROOT"] = str(override)
            os.environ["AGENT_HOME"] = str(Path(tmp) / "unrelated-home")
            self.assertEqual(WS.default_ledger_root(), override)


class TestSurvey(WorkflowFixture):
    def test_survey_ranks_exited_unclaimed_external_watch_as_abandoned(self):
        # The exact detached resource shape: a fresh supervised watch, exact exited resource
        # predecessor, `successor_external: true`, no claim, no successor progress, and
        # an unproven terminal gate.
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        self.arm_external(path, registry)
        code, payload = self.run_survey()
        self.assertEqual(code, 0)
        self.assertTrue(payload["rows"])
        top = payload["rows"][0]
        self.assertEqual(top["route_id"], route["route_id"])
        self.assertEqual(top["risk"]["tier"], "abandoned")
        self.assertTrue(top["armed"]["run"]["successor_external"])
        self.assertEqual(top["armed"]["run"]["predecessor_liveness"], "exited")
        self.assertFalse(top["armed"]["run"]["claimed_or_progressed"])
        self.assertIs(top["terminal_gate_proven"], False)
        self.assertEqual(payload["ledger_root"], str(self.workflow_root))
        # Derived through the same resolve_dispatch_state_root(resolve_agent_home())
        # call the survey command makes (review N-4): a hardcoded
        # `self.agent_home / ".dispatch"` literal goes stale once
        # AGENT_DISPATCH_JOBS is inherited, since that env var then wins over
        # AGENT_HOME for the state root.
        self.assertEqual(
            payload["completion_root"],
            str(DC.resolve_dispatch_state_root(self.agent_home) / "completion"),
        )

    def test_survey_false_positive_matrix(self):
        # (a) an open human gate must never rank abandoned, even with an otherwise
        # identical exited/external/unclaimed watch.
        route_a, path_a = self.two_stage_route(human_gate="run-authorization")
        registry_a = self.resource_registry(exit_code=0)
        self.arm_external(path_a, registry_a)
        self.block_gate(path_a, "run-authorization", route_id=route_a["route_id"])
        _code, payload_a = self.run_survey()
        row_a = next(row for row in payload_a["rows"] if row["route_id"] == route_a["route_id"])
        self.assertNotEqual(row_a["risk"]["tier"], "abandoned")

        # (b) a matching claim for the successor is a claimed external handoff, not
        # abandonment.
        route_b, path_b = self.two_stage_route(
            route_id="rt-fixtureclaimedb", route_hash="sha256:fixtureclaimedb")
        registry_b = self.resource_registry(exit_code=0)
        self.arm_external(path_b, registry_b)
        ledger_b = SUP.ledger_for(route_b)
        ledger_b.claim("b" * 32, {"route_id": route_b["route_id"], "predecessor": "run",
                                  "successor": "verify"})
        _code, payload_b = self.run_survey()
        row_b = next(row for row in payload_b["rows"] if row["route_id"] == route_b["route_id"])
        self.assertNotEqual(row_b["risk"]["tier"], "abandoned")
        self.assertTrue(row_b["armed"]["run"]["claimed_or_progressed"])

        # (c) evidence older than the stale bound demotes to unknown, never abandoned.
        route_c, path_c = self.two_stage_route(
            route_id="rt-fixturestalec0", route_hash="sha256:fixturestalec0")
        registry_c = self.resource_registry(exit_code=0)
        self.arm_external(path_c, registry_c)
        _code, payload_c = self.run_survey(stale_after_seconds=1e-6)
        row_c = next(row for row in payload_c["rows"] if row["route_id"] == route_c["route_id"])
        self.assertNotEqual(row_c["risk"]["tier"], "abandoned")
        self.assertTrue(row_c["evidence_freshness"]["stale"])

        # `successor_external` changes score, never tier, among genuinely abandoned rows.
        route_d, path_d = self.two_stage_route(
            route_id="rt-fixtureexternal", route_hash="sha256:fixtureexternal")
        registry_d = self.resource_registry(exit_code=0)
        self.arm_external(path_d, registry_d)
        route_e, path_e = self.two_stage_route(
            route_id="rt-fixturenoexternal", route_hash="sha256:fixturenoexternal")
        registry_e = self.resource_registry(exit_code=0)
        marker = self.base / "successor-started-e"
        SUP.main([
            "arm", "--route", str(path_e), "--node", "run",
            "--predecessor-kind", "resource", "--predecessor-id", "fixture-run",
            "--resource-registry", str(registry_e),
            "--successor-command", json.dumps([
                sys.executable, "-c",
                f"import contextlib\nwith contextlib.suppress(OSError):\n"
                f"    open({str(marker)!r},'a').write('x')",
            ]),
        ])
        _code, payload_de = self.run_survey()
        row_d = next(row for row in payload_de["rows"] if row["route_id"] == route_d["route_id"])
        row_e = next(row for row in payload_de["rows"] if row["route_id"] == route_e["route_id"])
        self.assertEqual(row_d["risk"]["tier"], "abandoned")
        self.assertEqual(row_e["risk"]["tier"], "abandoned")
        self.assertGreater(row_d["risk"]["score"], row_e["risk"]["score"])

    def test_survey_keeps_unknown_and_corrupt_rows_fail_soft(self):
        good_route, _good_path = self.two_stage_route(
            route_id="rt-fixturenoledger", route_hash="sha256:fixturenoledger")
        corrupt_route, _corrupt_path = self.two_stage_route(
            route_id="rt-fixturecorrupt0", route_hash="sha256:fixturecorrupt0")
        corrupt_ledger = SUP.ledger_for(corrupt_route)
        corrupt_ledger.journal_path.parent.mkdir(parents=True, exist_ok=True)
        corrupt_ledger.journal_path.write_text("not-json\nnot-json-either\n", encoding="utf-8")
        malformed_path = self.base / "not-a-route.json"
        malformed_path.write_text(json.dumps({"note": "not a compiled route"}), encoding="utf-8")

        code, payload = self.run_survey()
        self.assertEqual(code, 0)
        rows_by_id = {row["route_id"]: row for row in payload["rows"]}
        self.assertEqual(rows_by_id[good_route["route_id"]]["risk"]["tier"], "unknown")
        self.assertIn("ledger-absent", rows_by_id[good_route["route_id"]]["risk"]["reasons"])
        self.assertEqual(rows_by_id[corrupt_route["route_id"]]["risk"]["tier"], "unknown")
        self.assertIn("ledger-unreadable", rows_by_id[corrupt_route["route_id"]]["risk"]["reasons"])
        unknown_paths = {row["route_file"] for row in payload["rows"] if row["route_id"] is None}
        self.assertIn(str(malformed_path), unknown_paths)
        self.assertTrue(any(d["path"] == str(malformed_path) for d in payload["diagnostics"]))

    def test_survey_is_read_only_on_cache_mismatch(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        self.arm_external(path, registry)
        ledger = SUP.ledger_for(route)
        ledger.claim("a" * 32, {"route_id": route["route_id"], "predecessor": "run",
                                "successor": "verify"})
        stale_cache = {
            "schema_version": WS.LEDGER_SCHEMA_VERSION, "route_id": route["route_id"],
            "route_hash": route.get("route_hash", ""), "workflow_state": "CREATED",
            "nodes": {}, "journal_entries": 0, "updated_at": None,
        }
        ledger.state_path.write_text(json.dumps(stale_cache), encoding="utf-8")

        def snapshot():
            rows = {}
            for candidate in sorted(self.base.rglob("*")):
                if candidate.is_file():
                    info = candidate.stat()
                    rows[str(candidate)] = (candidate.read_bytes(), info.st_size, info.st_mtime_ns)
            return rows

        before = snapshot()
        code, _payload = self.run_survey()
        after = snapshot()
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        # `state()` (the mutating path) would have repaired this cache; confirm the
        # read-only survey really left it exactly as planted.
        self.assertEqual(json.loads(ledger.state_path.read_text(encoding="utf-8")), stale_cache)

    def test_survey_preserves_canonical_and_legacy_discovery(self):
        route = compile_fixture("autopilot-lab", "setup", str(self.base), ["resource-run"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            canonical = ROUTE.canonical_routes_dir(root) / f"{route['route_id']}.json"
            ROUTE.write_once(canonical, route)
            legacy = root / "routes" / f"{route['route_id']}.json"
            ROUTE.write_once(legacy, route)
            _code, payload = self.run_survey(artifact_root=root)
            rows = {row["route_file"]: row for row in payload["rows"]}
            c_row = rows[str(canonical)]
            l_row = rows[str(legacy)]
            self.assertEqual(c_row["location"], "canonical")
            self.assertFalse(c_row["read_only"])
            self.assertEqual(l_row["location"], "legacy-routes")
            self.assertTrue(l_row["read_only"])
            self.assertIn("duplicate_locations", c_row)
            self.assertIn("duplicate_locations", l_row)


class TestGateSubjectNotCaller(WorkflowFixture):
    """Defect I and its sibling — the caller's identity must never override the
    route the call names.

    Measured 2026-09-03: the implementation owner ran its own suite, and eight
    fixture releases landed in the REAL `rt-6579b69141dc0c00.gate-release.json`
    under `.agent_reports/.runtime/routes/` because `AGENT_OWNER_ROUTE_FILE` was
    preferred over the route passed in. `close_route` folds that sidecar into the
    route outcome, so those eight would have become part of a real route's
    history. Evidence kept out of tree at
    `<scratchpad>/leaked-gate-release.json`; it is deliberately NOT restored
    beside the route.
    """

    def test_sidecar_is_written_beside_the_route_argument_not_the_callers_route(self):
        route, path = self.two_stage_route(human_gate="frame-review")
        foreign = self.base / "rt-callers-own-route.json"
        foreign.write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_OWNER_ROUTE_FILE": str(foreign)}):
            sidecar = SUP.gate_release_sidecar_path(path)
        self.assertEqual(sidecar, path.with_name(path.stem + ".gate-release.json"))
        self.assertFalse(foreign.with_name(foreign.stem + ".gate-release.json").exists())

    def test_a_release_leaves_nothing_beside_the_callers_route(self):
        route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _code = self.block_gate(path, "frame-review")
        foreign = self.base / "rt-callers-own-route.json"
        foreign.write_text("{}", encoding="utf-8")
        env = {"AGENT_OWNER_ROUTE_FILE": str(foreign),
               "AGENT_DISPATCH_REGISTERED_WORKER": "1"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            code = SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                             "--release"])
        self.assertEqual(code, 0)
        self.assertFalse(foreign.with_name(foreign.stem + ".gate-release.json").exists())
        rows = json.loads(
            path.with_name(path.stem + ".gate-release.json").read_text(encoding="utf-8")
        )["gate_releases"]
        self.assertEqual([r["gate"] for r in rows], ["frame-review"])
        self.assertEqual(rows[0]["route_hash"], route["route_hash"])

    def test_no_path_means_no_sidecar_rather_than_a_guess(self):
        """A live `rt-*.json` carries no `route_file`, so the old record fallback
        never fired and the env decided everything. With no path there is simply
        no sidecar; the ledger still holds the release."""
        self.assertIsNone(SUP.gate_release_sidecar_path(None))
        self.assertIsNone(SUP.gate_release_sidecar_path(""))
        _route, path = self.two_stage_route(human_gate="frame-review")
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("route_file", record)

    def test_a_foreign_attempt_id_does_not_choose_the_recipient(self):
        """`AGENT_DISPATCH_ATTEMPT_ID` describes the caller. An owner of route A
        blocking a gate on route B must resolve B's owner row, or the gate is
        delivered to a session that does not own it."""
        _route, path = self.two_stage_route(human_gate="frame-review",
                                            route_id="rt-fixture0000000")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        foreign_meta = ",".join([
            "attempt_id=att-foreign-owner0001", "parent_sid=sess-foreign-depth0",
            "parent_completion_delivery=claude-parent-runtime", "dispatch_depth=1",
            "worker_type=owner", "owner_route_id=rt-someone-elses0", "harness=claude",
            "registered_worker=1", "execution_surface=registered-headless",
        ])
        with jobs.open("a", encoding="utf-8") as fh:
            fh.write("\t".join(["2026-09-03T00:00:01Z", "open", str(self.base),
                                str(self.base), "foreign-owner", foreign_meta]) + "\n")
        rows = SUP._registry_rows(jobs)
        with mock.patch.dict(os.environ,
                             {"AGENT_DISPATCH_ATTEMPT_ID": "att-foreign-owner0001"}):
            row = SUP._owner_row(rows, "rt-fixture0000000")
        self.assertIsNotNone(row)
        self.assertEqual(row["meta"]["attempt_id"], "att-fixtureowner0001")
        self.assertEqual(row["meta"]["parent_sid"], "sess-fixture-depth0")

    def test_the_attempt_id_shortcut_still_wins_for_its_own_route(self):
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        rows = SUP._registry_rows(jobs)
        with mock.patch.dict(os.environ,
                             {"AGENT_DISPATCH_ATTEMPT_ID": "att-fixtureowner0001"}):
            row = SUP._owner_row(rows, "rt-fixture0000000")
        self.assertEqual(row["meta"]["attempt_id"], "att-fixtureowner0001")

    def test_close_route_folds_the_sidecar_into_the_outcome(self):
        """The commit claimed `close_route` folded the sidecar; nothing read it.
        A release recorded in a file no consumer opens is the same silence
        contract (d) exists to end."""
        route, path = self.two_stage_route(human_gate="frame-review")
        self.block_gate(path, "frame-review")
        env = {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--release"])
        releases = ROUTE._gate_releases(str(path))
        self.assertEqual([r["gate"] for r in releases], ["frame-review"])
        self.assertEqual(releases[0]["actor_kind"], "headless-owner")

    def test_a_missing_or_malformed_sidecar_folds_to_nothing(self):
        _route, path = self.two_stage_route(human_gate="frame-review")
        self.assertEqual(ROUTE._gate_releases(str(path)), [])
        path.with_name(path.stem + ".gate-release.json").write_text("{not json",
                                                                    encoding="utf-8")
        self.assertEqual(ROUTE._gate_releases(str(path)), [])
        path.with_name(path.stem + ".gate-release.json").write_text(
            json.dumps({"gate_releases": [{"no_gate": 1}, "junk"]}), encoding="utf-8")
        self.assertEqual(ROUTE._gate_releases(str(path)), [])

    def test_a_registered_worker_blocks_on_its_own_registry_on_every_harness(self):
        """A registered worker's `gate --block` reads its registry from
        `AGENT_DISPATCH_JOBS` like `arm` does; with no registry at all it is
        refused. One rule: no harness label turns it on or off."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness), mock.patch.dict(os.environ, {
                    "AGENT_DISPATCH_REGISTERED_WORKER": "1",
                    "AGENT_DISPATCH_CURRENT_HARNESS": harness}):
                os.environ.pop("AGENT_DISPATCH_JOBS", None)
                with self.assertRaisesRegex(SUP.SupervisorError, "human-gate-jobs-required"):
                    SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                              "--block", "--artifact", "a.json"])
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1",
                                          "AGENT_DISPATCH_JOBS": str(jobs)}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(0, SUP.main([
                "gate", "--route", str(path), "--gate", "frame-review", "--block",
                "--artifact", "a.json"]))
        receipt = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(receipt["jobs_path"], str(jobs.resolve()))

    def test_a_new_attempt_can_re_raise_the_same_gate(self):
        """Blocking finding #2(a). `IMMUTABLE_FIELDS` includes `attempt_ids`, so a
        delivery id keyed only on (recipient, route, gate) made a second attempt's
        raise a `pending-delivery-identity-conflict` — and `create_gate_delivery`
        turns that into a refusal, so the owner could not raise its gate at all.
        `release --decision revise` -> retry lands exactly here."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, SUP.main([
                "gate", "--route", str(path), "--gate", "frame-review", "--block",
                "--jobs", str(jobs), "--artifact", "shards/frame/frame-summary.json"]))
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--release", "--jobs", str(jobs)])
            # A different attempt now owns the route and raises the same gate.
            second = ",".join([
                "attempt_id=att-fixtureowner0002", "parent_sid=sess-fixture-depth0",
                "parent_completion_delivery=claude-parent-runtime", "dispatch_depth=1",
                "worker_type=owner", "owner_route_id=rt-fixture0000000",
                "harness=claude", "registered_worker=1",
                "execution_surface=registered-headless",
            ])
            with jobs.open("a", encoding="utf-8") as fh:
                fh.write("\t".join(["2026-09-04T00:00:00Z", "open", str(self.base),
                                     str(self.base), "owner-2", second]) + "\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = SUP.main([
                    "gate", "--route", str(path), "--gate", "frame-review", "--block",
                    "--jobs", str(jobs), "--artifact",
                    "shards/frame/frame-summary.json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["delivery_created"])
        self.assertTrue(Path(payload["delivery"]).is_file())

    def test_re_raising_after_an_ack_reaches_someone_again(self):
        """Blocking finding #2(b). The same attempt re-raising after the first
        record was acked used to get `created=False` and the gate reached nobody
        — the exact silence SD-123 (8) exists to end."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        root = Path(jobs).resolve(strict=False).parent
        first = io.StringIO()
        with contextlib.redirect_stdout(first):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", "a.json"])
        first_path = Path(json.loads(first.getvalue())["delivery"])
        delivery_id = json.loads(first_path.read_text(encoding="utf-8"))["delivery_id"]
        PENDING.claim(root, session, delivery_id, claim_owner="carrier",
                      lease_seconds=30.0)
        PENDING.ack(root, session, delivery_id, acked_by="carrier")
        second = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--release", "--jobs", str(jobs)])
        with contextlib.redirect_stdout(second):
            code = SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                             "--block", "--jobs", str(jobs), "--artifact", "a.json"])
        self.assertEqual(code, 0)
        payload = json.loads(second.getvalue())
        self.assertTrue(payload["delivery_created"], "the re-raise reached nobody")
        self.assertNotEqual(Path(payload["delivery"]), first_path)

    def test_release_retires_the_pending_record(self):
        """Finding #3: a released gate that stays `pending` keeps being announced
        by the next UserPromptSubmit sweep."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        root = Path(jobs).resolve(strict=False).parent
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", "a.json"])
        record = json.loads(Path(json.loads(out.getvalue())["delivery"]).read_text("utf-8"))
        self.assertEqual(record["state"], "pending")
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--release", "--jobs", str(jobs)])
        after = PENDING.read(root, session, record["delivery_id"])
        self.assertEqual(after["state"], "acked")

    def test_a_registered_worker_may_not_name_the_releaser(self):
        """Finding #4: enforcement compared against the literal "user" only, so
        `--by operator-a` from a headless owner recorded that name."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        self.block_gate(path, "frame-review")
        env = {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}
        for label in ("user", "operator-a", "headless-owner"):
            with self.subTest(label=label), mock.patch.dict(os.environ, env):
                with self.assertRaises(SUP.SupervisorError) as caught:
                    SUP.resolved_released_by("headless-owner", label)
                self.assertIn("gate-release-actor-refused", str(caught.exception))
        self.assertEqual(SUP.resolved_released_by("user", "operator-a"), "operator-a")
        self.assertEqual(SUP.resolved_released_by("headless-owner", None),
                         "headless-owner")

    def test_only_a_taught_carrier_may_receive_a_gate(self):
        """Finding #5: `gate_recipient` admitted all four recipient kinds, but the
        Codex gateway rejects this receipt on three counts — the record would be
        written, never deliverable, and would poison that session's delivery
        pass. Codex/OpenCode parity is SD-OPEN-33."""
        route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(
            route_id="rt-fixture0000000", recipient_kind="codex-stop-hook")
        with self.assertRaises(SUP.SupervisorError) as caught:
            SUP.gate_recipient(route, jobs)
        self.assertIn("gate-carrier-unsupported", str(caught.exception))
        self.assertIn("SD-OPEN-33", str(caught.exception))

    def test_a_gate_must_name_the_artifact_a_person_reviews(self):
        """Nit #8: `--artifact` defaulted to `-`, so a gate could arrive telling
        the reader nothing to look at."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        with self.assertRaises(SUP.SupervisorError) as caught:
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--block", "--jobs", str(jobs)])
        self.assertIn("gate-artifact-required", str(caught.exception))

    def test_a_repeated_block_converges_on_one_record(self):
        """Review New-1: `assert_transition` returns early when current == target
        and `set_workflow_state` appends regardless, so without a state guard a
        second `--block` minted a second raise epoch and a second record. The
        release then acked only the newest and the older stayed pending forever,
        which is the closed-gate announcement #3 exists to remove."""
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        seen = []
        for _ in range(2):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(0, SUP.main([
                    "gate", "--route", str(path), "--gate", "frame-review", "--block",
                    "--jobs", str(jobs), "--artifact", "a.json"]))
            seen.append(json.loads(buf.getvalue()))
        self.assertTrue(seen[0]["delivery_created"])
        self.assertFalse(seen[1]["delivery_created"])
        self.assertEqual(seen[0]["delivery"], seen[1]["delivery"])
        directory = PENDING.record_directory(
            Path(jobs).resolve(strict=False).parent, session)
        self.assertEqual(len(list(directory.glob("delivery-*.json"))), 1)

    def test_blocking_a_different_gate_while_one_is_in_force_is_refused(self):
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", "a.json"])
        route = json.loads(path.read_text(encoding="utf-8"))
        route["human_gates"].append("other-review")
        route["human_gate_bindings"].append(
            {"gate": "other-review", "node": "verify", "position": "entry"})
        path.write_text(json.dumps(route), encoding="utf-8")
        with self.assertRaises(SUP.SupervisorError) as caught:
            SUP.main(["gate", "--route", str(path), "--gate", "other-review", "--block",
                      "--jobs", str(jobs), "--artifact", "b.json"])
        self.assertIn("gate-already-blocked", str(caught.exception))

    def test_the_created_flag_uses_the_clock_create_stamps_with(self):
        """`PENDING.create` stamps `created_at_ns` with `time.monotonic_ns()`.
        Comparing it against `time.time_ns()` made the flag always False, so
        `delivery_created` misreported and the rollback could never fire."""
        source = Path(SUP.__file__).read_text(encoding="utf-8")
        index = source.index("before_ns = ")
        self.assertIn("monotonic_ns", source[index:index + 40])
        _route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", "a.json"])
        self.assertTrue(json.loads(buf.getvalue())["delivery_created"])

    def _retire_held_record(self, carrier_state):
        """A record the asyncRewake hook claimed moments ago (lease unexpired)
        must still be acked by the release: the release supersedes the record
        whoever holds its lease. Before the fix `reclaim` refused
        `lease-not-expired`, retirement fell through, the record stayed
        `claimed`/`sent-ambiguous` and the next prompt sweep re-announced the
        closed gate (rt-94b7f5a5, 2026-09-06)."""
        route, path = self.two_stage_route(human_gate="frame-review")
        jobs, session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        root = Path(jobs).resolve(strict=False).parent
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                      "--block", "--jobs", str(jobs), "--artifact", "a.json"])
        delivery_id = json.loads(
            Path(json.loads(out.getvalue())["delivery"]).read_text("utf-8")
        )["delivery_id"]
        PENDING.claim(root, session, delivery_id, claim_owner="hook:fixture",
                      lease_seconds=300.0)
        if carrier_state == "sent-ambiguous":
            PENDING.mark_sent_ambiguous(root, session, delivery_id,
                                        claim_owner="hook:fixture")
        self.assertEqual(PENDING.read(root, session, delivery_id)["state"], carrier_state)
        self.assertEqual(
            SUP.retire_gate_delivery(route, "frame-review", str(jobs)), "acked")
        after = PENDING.read(root, session, delivery_id)
        self.assertEqual(after["state"], "acked")
        self.assertEqual(after["acked_by"], "gate-released:frame-review")

    def test_release_retires_a_record_the_hook_still_holds_claimed(self):
        self._retire_held_record("claimed")

    def test_release_retires_a_record_the_hook_still_holds_sent_ambiguous(self):
        self._retire_held_record("sent-ambiguous")

    def test_release_retirement_survives_a_ledger_failure(self):
        """Review New-2: `ledger_for`/`gate_raise_epoch` sat outside the try, so a
        non-OSError there aborted the CLI after the release had already been
        committed, and the retry then failed with "workflow is RUNNING"."""
        route, path = self.two_stage_route(human_gate="frame-review")
        jobs, _session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", "a.json"])
        with mock.patch.object(SUP, "gate_raise_epoch",
                               side_effect=RuntimeError("ledger unreadable")):
            self.assertIsNone(SUP.retire_gate_delivery(route, "frame-review", str(jobs)))

    def test_release_subcommand_can_retire_its_record(self):
        """Review #3: the `release` subparser had no `--jobs`, so retirement there
        was silently skipped."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, session, _attempt = self.owner_registry(route_id="rt-fixture0000000")
        root = Path(jobs).resolve(strict=False).parent
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", "a.json"])
        delivery_id = json.loads(
            Path(json.loads(buf.getvalue())["delivery"]).read_text("utf-8")
        )["delivery_id"]
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                      "--decision", "stop", "--jobs", str(jobs)])
        self.assertEqual(PENDING.read(root, session, delivery_id)["state"], "acked")

    # -- SD-129: the owner's checked wait and the journal's one gate rule -------

    def _raise(self, path, jobs):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["gate", "--route", str(path), "--gate", "frame-review",
                             "--block", "--jobs", str(jobs), "--artifact",
                             "shards/frame/interview.json"])
        self.assertEqual(code, 0)
        os.environ["AGENT_WORKFLOW_ROOT"] = str(Path(jobs).parent / "workflow")
        return json.loads(buf.getvalue())

    def _await(self, path, *, maximum="0.2"):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["await-release", "--route", str(path), "--gate",
                             "frame-review", "--max", maximum, "--interval", "1"])
        return code, json.loads(buf.getvalue())

    def test_block_records_the_artifact_and_names_the_wait(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        payload = self._raise(path, jobs)
        self.assertIn("await-release", payload["await_command"])
        self.assertIn("--gate frame-review", payload["await_command"])
        last = SUP.ledger_for(route).journal()[-1]
        absolute = str(Path("shards/frame/interview.json").resolve())
        self.assertEqual(last["evidence"]["artifact"], absolute)   # sealed absolute (B2)
        resolution = WS.human_gate_resolution(SUP.ledger_for(route).journal(), "frame-review")
        self.assertEqual(resolution["status"], "blocked")
        self.assertEqual(resolution["artifact"], absolute)
        self.assertEqual(resolution["epoch"], 1)

    def test_await_release_never_raised_is_a_typed_error(self):
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        with self.assertRaisesRegex(SUP.SupervisorError, "gate-never-raised"):
            SUP.main(["await-release", "--route", str(path), "--gate", "frame-review",
                      "--max", "0"])

    def test_await_release_stays_bounded_while_blocked(self):
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        self._raise(path, jobs)
        code, payload = self._await(path)
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(payload["artifact"], str(Path("shards/frame/interview.json").resolve()))

    def test_await_release_returns_the_persons_decision(self):
        for decision, expected in (("proceed", 0), ("revise", 3), ("stop", 4)):
            with self.subTest(decision=decision):
                route, path = self.two_stage_route(
                    human_gate="frame-review",
                    continuation={"kind": "human-gate", "gate": "frame-review"},
                    route_id=f"rt-await-{decision}00")
                jobs, _session, _attempt = self.owner_registry(route_id=f"rt-await-{decision}00")
                self._raise(path, jobs)
                with contextlib.redirect_stdout(io.StringIO()):
                    SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                              "--decision", decision, "--actor", "fixture-user",
                              "--jobs", str(jobs)])
                code, payload = self._await(path)
                self.assertEqual(code, expected)
                self.assertEqual(payload["status"], decision)
                self.assertEqual(payload["released_by"], "fixture-user")
                self.assertEqual(payload["actor_kind"], "user")
                if decision == "proceed":
                    self.assertEqual(payload["successor"], ["verify"])

    def test_await_release_wakes_when_the_release_lands_mid_wait(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        self._raise(path, jobs)
        ledger = SUP.ledger_for(route)
        calls = {"n": 0}
        real_journal = ledger.journal

        def journal_then_release(*_a, **_k):
            calls["n"] += 1
            if calls["n"] == 2:
                with contextlib.redirect_stdout(io.StringIO()):
                    SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                              "--decision", "proceed", "--jobs", str(jobs)])
            return real_journal()

        with mock.patch.object(SUP, "ledger_for", return_value=ledger), \
                mock.patch.object(ledger, "journal", side_effect=journal_then_release), \
                mock.patch.object(SUP.time, "sleep"):
            code, payload = self._await(path, maximum="30")
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "proceed")

    def test_release_output_names_the_route_for_the_carrier(self):
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        self._raise(path, jobs)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                      "--decision", "proceed", "--jobs", str(jobs)])
        self.assertEqual(json.loads(buf.getvalue())["route_id"], "rt-fixture0000000")

    def test_a_revise_leaves_the_gate_unreleased_until_it_is_raised_again(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        self._raise(path, jobs)
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                      "--decision", "revise", "--jobs", str(jobs)])
        ledger = SUP.ledger_for(route)
        self.assertEqual(WS.human_gate_resolution(ledger.journal(), "frame-review")["status"],
                         "revise")
        # The retry boundary reruns frame and raises again: a second epoch.
        with ledger.lock():
            ledger.set_workflow_state("READY", evidence={"retry": "frame"}, actor="retry")
        payload = self._raise(path, jobs)
        self.assertTrue(payload["delivery_created"])
        resolution = WS.human_gate_resolution(ledger.journal(), "frame-review")
        self.assertEqual((resolution["status"], resolution["epoch"]), ("blocked", 2))

    def test_legacy_gate_release_counts_as_proceed(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        self._raise(path, jobs)
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--release",
                      "--jobs", str(jobs)])
        code, payload = self._await(path)
        self.assertEqual((code, payload["status"]), (0, "proceed"))

    # -- SD-129: the interview rides the gate ----------------------------------

    def _interview(self, **overrides):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import frame_interview as FI
        value = {
            "schema": FI.SCHEMA, "route_id": "rt-fixture0000000", "round": 1,
            "summary": "shards/frame/frame-summary.json",
            "understanding": "You want the approval request to reach you at once and to ask a few short questions first.",
            "brief": {"problem": "Approval arrives late.", "outcome": "It arrives in seconds.",
                      "affected": "You.", "constraints": "No new background process.", "open": ""},
            "questions": [{
                "id": "q-scope", "topic": "How much to change",
                "question": "Fix only the approval step, or the questions too?",
                "kind": "choice",
                "options": [{"label": "Both (recommended)", "means": "Fix both."},
                            {"label": "Approval only", "means": "Leave the questions."}],
                "recommended": 0, "why": "Only you can weigh the wording against the schedule."}],
        }
        value.update(overrides)
        path = self.base / "shards" / "frame" / "interview.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path, value

    def _answers(self, interview, **overrides):
        import frame_interview as FI
        answers = FI.answers_template(interview)
        answers["actor_kind"] = "user"
        answers["understanding_confirmed"] = True
        for qid in answers["answers"]:
            answers["answers"][qid]["choice"] = 1
            answers["answers"][qid]["note"] = "wording can wait"
        answers.update(overrides)
        path = self.base / "answers.json"
        path.write_text(json.dumps(answers, ensure_ascii=False), encoding="utf-8")
        return path, answers

    def test_answer_source_is_preserved_on_any_gate_without_human_approval_or_memory(self):
        import frame_interview as FI
        import tidy_decisions
        for index, kind in enumerate(("supervisor", "automatic", "unknown", "headless-owner", None)):
            with self.subTest(kind=kind):
                route_id = f"rt-actor-{index}"
                route, path = self.two_stage_route(human_gate="frame-review",
                    continuation={"kind": "human-gate", "gate": "frame-review"}, route_id=route_id)
                route["human_gate_bindings"][0]["release_authority"] = "any"
                path.write_text(json.dumps(route))
                jobs, _, _ = self.owner_registry(route_id=route_id)
                interview_path, interview = self._interview(route_id=route_id)
                self._block_with(path, jobs, interview_path)
                answer_path, answers = self._answers(interview, actor_kind=kind)
                if kind is None:
                    del answers["actor_kind"]
                    answer_path.write_text(json.dumps(answers))
                before = answer_path.read_bytes()
                out = io.StringIO()
                with mock.patch.object(tidy_decisions, "record_interview_answers") as memory, \
                     mock.patch.object(SUP, "owner_continuation", return_value=None) as continuation, \
                     contextlib.redirect_stdout(out):
                    self.assertEqual(SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                        "--decision", "proceed", "--answers", str(answer_path), "--jobs", str(jobs)]), 0)
                effective = kind or "unknown"
                self.assertEqual(answer_path.read_bytes(), before)
                memory.assert_not_called()
                if kind == "supervisor":          # an answer on the person's behalf continues the work
                    continuation.assert_called_once()
                else:
                    continuation.assert_not_called()
                payload = json.loads(out.getvalue())
                resolution = WS.human_gate_resolution(SUP.ledger_for(route, jobs).journal(), "frame-review")
                sidecar = json.loads(SUP.gate_release_sidecar_path(path).read_text())["gate_releases"][0]
                self.assertEqual((payload["actor_kind"], resolution["actor_kind"], sidecar["actor_kind"]),
                                 (effective, effective, effective))
                self.assertEqual(resolution["answers"]["actor_kind"], effective)
                self.assertEqual(sidecar["answers"]["actor_kind"], effective)
                text = FI.render_intent(interview, resolution["answers"])
                self.assertIn("actor_kind: " + effective, text)
                self.assertNotIn("User's note", text)

    def test_registered_caller_restrictions_are_independent_of_file_kind(self):
        route, path = self.two_stage_route(human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        route["human_gate_bindings"][0]["release_authority"] = "any"
        path.write_text(json.dumps(route))
        jobs, _, _ = self.owner_registry()
        interview_path, interview = self._interview()
        self._block_with(path, jobs, interview_path)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}):
            for kind in ("user", "supervisor", "automatic", "unknown"):
                answer, _ = self._answers(interview, actor_kind=kind)
                for label in ("user", "operator-a", "supervisor", "automatic"):
                    with self.subTest(kind=kind, label=label):
                        with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-actor-refused"):
                            SUP.main(["release", "--route", str(path), "--gate", "frame-review", "--decision", "proceed",
                                      "--answers", str(answer), "--actor", label, "--jobs", str(jobs)])
                if kind == "user":
                    with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-actor-refused"):
                        SUP.main(["release", "--route", str(path), "--gate", "frame-review", "--decision", "proceed",
                                  "--answers", str(answer), "--jobs", str(jobs)])
        self.assertEqual(WS.human_gate_resolution(SUP.ledger_for(route, jobs).journal(), "frame-review")["status"], "blocked")

    def _block_with(self, path, jobs, artifact):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                             "--jobs", str(jobs), "--artifact", str(artifact)])
        os.environ["AGENT_WORKFLOW_ROOT"] = str(Path(jobs).parent / "workflow")
        return code, json.loads(buf.getvalue())

    def test_style_only_interview_is_registered_on_its_first_submission(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, session, _attempt = self.owner_registry()
        interview, value = self._interview()
        value["questions"][0]["question"] = (
            "Should the owner re-dispatch the plan node on this route? "
            "The stage-dispatch wrapper records the exact registered attempt."
        )
        interview.write_text(json.dumps(value), encoding="utf-8")
        code, payload = self._block_with(path, jobs, interview)
        self.assertEqual(code, 0)
        self.assertTrue(payload["interview"])
        self.assertEqual(payload["questions"], 1)
        ledger = SUP.ledger_for(route)
        self.assertEqual(ledger.read_only_state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        root = Path(jobs).resolve(strict=False).parent
        self.assertTrue(list(PENDING.record_directory(root, session).glob("delivery-*.json")))

    def test_style_rich_questions_accept_user_and_supervisor_answers_once(self):
        for index, actor in enumerate(("user", "supervisor")):
            with self.subTest(actor=actor):
                route_id = f"rt-style-{index}"
                route, path = self.two_stage_route(
                    human_gate="frame-review",
                    continuation={"kind": "human-gate", "gate": "frame-review"},
                    route_id=route_id,
                )
                route["human_gate_bindings"][0]["release_authority"] = "any"
                path.write_text(json.dumps(route), encoding="utf-8")
                jobs, _session, _attempt = self.owner_registry(route_id=route_id)
                interview_path, interview = self._interview(route_id=route_id)
                interview["understanding"] = (
                    "We need to preserve the registered source subject. The owner should "
                    "explain the API path and CI contract before the plan is written."
                )
                interview["questions"][0]["question"] = (
                    "Should the owner re-dispatch the plan node on this route? "
                    "The stage-dispatch wrapper records the exact registered attempt."
                )
                interview_path.write_text(json.dumps(interview), encoding="utf-8")
                code, raised = self._block_with(path, jobs, interview_path)
                self.assertEqual(code, 0)
                self.assertTrue(raised["interview"])
                answer_path, answers = self._answers(interview, actor_kind=actor)
                with contextlib.redirect_stdout(io.StringIO()):
                    released = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                        "--decision", "proceed", "--answers", str(answer_path), "--jobs", str(jobs)])
                self.assertEqual(released, 0)
                result = WS.human_gate_resolution(SUP.ledger_for(route, jobs).journal(), "frame-review")
                self.assertEqual((result["status"], result["actor_kind"]), ("proceed", actor))

    def test_a_valid_interview_is_recorded_on_the_raise(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, _value = self._interview()
        code, payload = self._block_with(path, jobs, interview)
        self.assertEqual(code, 0)
        self.assertTrue(payload["interview"])
        self.assertEqual(payload["questions"], 1)
        last = SUP.ledger_for(route).journal()[-1]["evidence"]
        self.assertEqual((last["interview"], last["questions"], last["artifact"]),
                         (True, 1, str(interview)))

    def test_an_interview_for_another_route_or_round_is_refused(self):
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, _value = self._interview(route_id="rt-someone-else0")
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-route-mismatch"):
            self._block_with(path, jobs, interview)
        interview, _value = self._interview(round=2)
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-round-mismatch"):
            self._block_with(path, jobs, interview)

    def test_proceed_requires_the_answers_and_records_them(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, value = self._interview()
        self._block_with(path, jobs, interview)
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-required"):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                      "--decision", "proceed", "--jobs", str(jobs)])
        ledger = SUP.ledger_for(route)
        self.assertEqual(ledger.read_only_state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        answers_path, answers = self._answers(value)
        # an incomplete answer set is refused with the reason
        broken = dict(answers, understanding_confirmed=None)
        answers_path.write_text(json.dumps(broken), encoding="utf-8")
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-invalid"):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                      "--decision", "proceed", "--jobs", str(jobs), "--answers", str(answers_path)])
        answers_path.write_text(json.dumps(answers), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "proceed", "--jobs", str(jobs),
                             "--answers", str(answers_path), "--actor", "fixture-user"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["answers_recorded"], 1)
        resolution = WS.human_gate_resolution(ledger.journal(), "frame-review")
        self.assertEqual(resolution["status"], "proceed")
        self.assertEqual(resolution["answers"]["answers"]["q-scope"]["choice"], 1)
        sidecar = json.loads(path.with_name(path.stem + ".gate-release.json").read_text("utf-8"))
        self.assertEqual(sidecar["gate_releases"][0]["answers"]["answers"]["q-scope"]["note"],
                         "wording can wait")
        # the owner receives the answers as a file it can render
        out = self.base / "owner" / "answers.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["await-release", "--route", str(path), "--gate", "frame-review",
                             "--max", "0", "--answers-out", str(out)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["answers_file"], str(out))
        self.assertEqual(json.loads(out.read_text("utf-8"))["answers"]["q-scope"]["choice"], 1)

    def test_a_relative_interview_path_is_sealed_absolute_and_answers_stay_required(self):
        """review round 1, B2: the raise runs in the owner's cwd, the release in the
        depth-0 session's; whether answers are owed comes from the journal."""
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, value = self._interview()
        previous = os.getcwd()
        os.chdir(self.base)
        try:
            code, payload = self._block_with(path, jobs, "shards/frame/interview.json")
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0)
        self.assertEqual(SUP.ledger_for(route).journal()[-1]["evidence"]["artifact"], str(interview))
        elsewhere = self.base / "elsewhere"; elsewhere.mkdir()
        os.chdir(elsewhere)
        try:
            with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-required"):
                SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                          "--decision", "proceed", "--jobs", str(jobs)])
            # and a raise whose interview vanished before the release is refused, not waved through
            answers_path, _answers = self._answers(value)
            interview.unlink()
            with self.assertRaisesRegex(SUP.SupervisorError, "interview-artifact-unreadable"):
                SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                          "--decision", "proceed", "--jobs", str(jobs), "--answers", str(answers_path)])
            with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-required"):
                SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                          "--decision", "proceed", "--jobs", str(jobs)])
        finally:
            os.chdir(previous)
        self.assertEqual(SUP.ledger_for(route).read_only_state()["workflow_state"], "BLOCKED_HUMAN_GATE")

    def test_sd_open_48_headless_owner_may_not_release_an_interview_gate(self):
        """#11 (cairn W15b, rt-bf75754935faf8de, 2026-09-06): the owner released
        its own frame-review gate as `headless-owner`; the plan it unblocked was
        confirmed by nobody, and the depth-0 release was then refused."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, value = self._interview()
        code, payload = self._block_with(path, jobs, interview)
        self.assertEqual(code, 0)
        self.assertEqual(payload["release_authority"], "depth-0")
        answers, _ = self._answers(value)
        env = {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}
        with mock.patch.dict(os.environ, env):
            with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                          "--decision", "proceed", "--answers", str(answers), "--jobs", str(jobs)])
            with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--release",
                          "--jobs", str(jobs)])
        code, waited = self._await(path)
        self.assertEqual(waited["status"], "blocked", "the owner's refused release changed nothing")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "proceed", "--answers", str(answers), "--jobs", str(jobs)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["released_by"], "user")
        # review finding 13: a release refused as already released prints one
        # typed JSON line the depth-0 carrier can arm from.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaisesRegex(SUP.SupervisorError, "not blocked on a human gate"):
                SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                          "--decision", "proceed", "--answers", str(answers), "--jobs", str(jobs)])
        refusal = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertEqual((refusal["refusal"], refusal["route_id"], refusal["gate"]),
                         ("gate-not-blocked", "rt-fixture0000000", "frame-review"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaisesRegex(SUP.SupervisorError, "not blocked on a human gate"):
                SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--release",
                          "--jobs", str(jobs)])
        self.assertEqual(json.loads(buf.getvalue().strip().splitlines()[-1])["refusal"], "gate-not-blocked")

    def test_a_supervisor_answer_releases_a_depth0_frame_review_and_no_other_person_gate(self):
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, value = self._interview()
        code, payload = self._block_with(path, jobs, interview)
        self.assertEqual(payload["release_authority"], "depth-0")
        answers, _ = self._answers(value, actor_kind="supervisor")
        buf = io.StringIO()
        with mock.patch.object(SUP, "owner_continuation", return_value=None), contextlib.redirect_stdout(buf):
            self.assertEqual(SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                                       "--decision", "proceed", "--answers", str(answers), "--jobs", str(jobs)]), 0)
        self.assertEqual(json.loads(buf.getvalue())["actor_kind"], "supervisor")
        for gate in ("preview-disposition", "plan-approval"):
            with self.subTest(gate=gate):
                with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                    SUP.assert_release_authority("supervisor", {"release_authority": "depth-0"}, {"gate": gate}, gate)

    def test_preview_approval_cannot_be_self_released_even_by_a_legacy_owner(self):
        binding = {"gate": "preview-disposition"}
        self.assertEqual(SUP.gate_release_authority_at_raise(binding, None, "preview.md"), "depth-0")
        for resolution in ({}, {"release_authority": "any"}, {"release_authority": "depth-0"}):
            with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                SUP.assert_release_authority("headless-owner", resolution, binding, "preview-disposition")
            SUP.assert_release_authority("user", resolution, binding, "preview-disposition")

    def test_sd_open_48_legacy_interview_raise_without_authority_still_binds_the_owner(self):
        """review finding 4: a raise that predates `release_authority` but
        recorded an interview is depth-0 -- the flag was sealed at the raise."""
        legacy = {"gate": "frame-review", "status": "blocked", "interview": True, "questions": 5,
                  "release_authority": None}
        with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
            SUP.assert_release_authority("headless-owner", legacy, {"gate": "frame-review"}, "frame-review")
        plain = dict(legacy, interview=False, questions=0)
        SUP.assert_release_authority("headless-owner", plain, {"gate": "frame-review"}, "frame-review")
        declared = {"gate": "frame-review", "release_authority": "depth-0"}
        with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
            SUP.assert_release_authority("headless-owner", plain, declared, "frame-review")
        SUP.assert_release_authority("user", legacy, declared, "frame-review")

    def test_sd_open_48_artifact_declaring_depth0_authority_binds_its_owner(self):
        """The cairn owner's own artifact said `release_authority: depth-0`."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        artifact = self.base / "shards" / "frame" / "frame-summary.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps({"schema": "frame_summary_v1", "release_authority": "depth-0",
                                        "restatement": "plain"}), encoding="utf-8")
        code, payload = self._block_with(path, jobs, artifact)
        self.assertEqual(code, 0)
        self.assertFalse(payload["interview"])
        self.assertEqual(payload["release_authority"], "depth-0")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}):
            with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                          "--decision", "proceed", "--jobs", str(jobs)])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                                       "--decision", "proceed", "--jobs", str(jobs)]), 0)

    def test_sd_open_48_plain_gate_keeps_the_owner_allowance_unless_the_binding_says_otherwise(self):
        for declared in (None, "depth-0"):
            with self.subTest(binding_release_authority=declared):
                route, path = self.two_stage_route(
                    human_gate="frame-review",
                    continuation={"kind": "human-gate", "gate": "frame-review"})
                if declared:
                    route["human_gate_bindings"][0]["release_authority"] = declared
                    path.write_text(json.dumps(route, indent=2), encoding="utf-8")
                jobs, _session, _attempt = self.owner_registry()
                code, payload = self._block_with(path, jobs, "shards/frame/frame-summary.md")
                self.assertEqual(code, 0)
                self.assertEqual(payload["release_authority"], declared or "any")
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}):
                    buf = io.StringIO()
                    if declared:
                        with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                                      "--decision", "proceed", "--jobs", str(jobs)])
                    else:
                        with contextlib.redirect_stdout(buf):
                            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                                             "--decision", "proceed", "--jobs", str(jobs)])
                        self.assertEqual(code, 0)
                        self.assertEqual(json.loads(buf.getvalue())["released_by"], "headless-owner")

    def test_sd_open_48_foreign_interview_schema_is_refused_at_the_raise(self):
        """#12: `cairn-frame-interview/v1` passed as "not an interview", so the
        gate owed no answers and validate-answers later refused every answer."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        artifact = self.base / "shards" / "frame" / "interview.json"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps({"schema": "cairn-frame-interview/v1", "route_id": "rt-fixture0000000",
                                        "release_authority": "depth-0", "open_decisions_for_user": []}),
                            encoding="utf-8")
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-schema-unsupported.*cairn-frame-interview/v1"):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                      "--jobs", str(jobs), "--artifact", str(artifact)])

    def test_legacy_gate_release_refuses_an_interview_gate(self):
        """review round 1, M3."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, _value = self._interview()
        self._block_with(path, jobs, interview)
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-required"):
            SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--release",
                      "--jobs", str(jobs)])

    def test_a_repeated_block_returns_the_full_payload(self):
        """review round 1, minor 7."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        interview, _value = self._interview()
        self._block_with(path, jobs, interview)
        code, payload = self._block_with(path, jobs, interview)
        self.assertEqual(code, 0)
        self.assertFalse(payload["delivery_created"])
        self.assertTrue(payload["interview"])
        self.assertEqual(payload["questions"], 1)
        self.assertIn("await-release", payload["await_command"])

    def test_release_retires_a_record_after_repeated_carrier_recovery(self):
        route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, session, _attempt = self.owner_registry()
        root = Path(jobs).resolve(strict=False).parent
        interview, value = self._interview()
        _code, payload = self._block_with(path, jobs, interview)
        delivery_id = json.loads(Path(payload["delivery"]).read_text("utf-8"))["delivery_id"]
        for _ in range(10):
            PENDING.claim(root, session, delivery_id, claim_owner="x", lease_seconds=0.001)
            PENDING.reclaim(root, session, delivery_id, now_ns=time.monotonic_ns() + 10**12)
        self.assertEqual(PENDING.read(root, session, delivery_id)["attempts"], 10)
        answers_path, _answers = self._answers(value)
        with contextlib.redirect_stdout(io.StringIO()):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "proceed", "--jobs", str(jobs), "--answers", str(answers_path)])
        self.assertEqual(code, 0)
        record = PENDING.read(root, session, delivery_id)
        self.assertEqual(record["state"], "acked")
        self.assertEqual(record["acked_by"], "gate-released:frame-review")

    def test_await_release_refusals_carry_a_typed_reason(self):
        """review round 1, minor 6."""
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SUP.SupervisorError):
            SUP.main(["await-release", "--route", str(path), "--gate", "nope", "--max", "0"])
        self.assertEqual(json.loads(buf.getvalue())["reason"], "gate-undeclared")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SUP.SupervisorError):
            SUP.main(["await-release", "--route", str(self.base / "missing.json"), "--gate", "frame-review", "--max", "0"])
        self.assertEqual(json.loads(buf.getvalue())["reason"], "route-unreadable")

    def test_answers_for_a_summary_gate_are_refused_not_dropped(self):
        _route, path = self.two_stage_route(
            human_gate="frame-review",
            continuation={"kind": "human-gate", "gate": "frame-review"})
        jobs, _session, _attempt = self.owner_registry()
        self.block_gate(path, "frame-review", jobs=jobs)  # legacy frame-summary artifact
        _interview, value = self._interview()
        answers_path, _answers = self._answers(value)
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-absent"):
            SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                      "--decision", "proceed", "--jobs", str(jobs), "--answers", str(answers_path)])
        # and a summary gate still releases without answers, as before
        with contextlib.redirect_stdout(io.StringIO()):
            code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                             "--decision", "proceed", "--jobs", str(jobs)])
        self.assertEqual(code, 0)

    def test_stop_and_revise_do_not_need_answers(self):
        for decision in ("revise", "stop"):
            with self.subTest(decision=decision):
                _route, path = self.two_stage_route(
                    human_gate="frame-review",
                    continuation={"kind": "human-gate", "gate": "frame-review"},
                    route_id=f"rt-noans-{decision}00")
                jobs, _session, _attempt = self.owner_registry(route_id=f"rt-noans-{decision}00")
                interview, _value = self._interview(route_id=f"rt-noans-{decision}00")
                self._block_with(path, jobs, interview)
                with contextlib.redirect_stdout(io.StringIO()):
                    code = SUP.main(["release", "--route", str(path), "--gate", "frame-review",
                                     "--decision", decision, "--jobs", str(jobs)])
                self.assertEqual(code, 0)

    def test_no_test_in_this_class_writes_outside_its_temporary_root(self):
        """The leak was a test writing into real runtime state. Pin the invariant."""
        canonical = Path.home() / ".agent_reports"
        route, path = self.two_stage_route(human_gate="frame-review")
        sidecar = SUP.gate_release_sidecar_path(path)
        self.assertTrue(str(sidecar).startswith(str(self.base)))
        self.assertFalse(str(sidecar).startswith(str(canonical)))


class TestQuickPreviewApplyGate(WorkflowFixture):
    def test_one_conductor_cannot_apply_until_person_releases_current_preview(self):
        import artifact_producer as producer
        route, path = self.write_route([{"id": "one-shot", "dispatch_depth": 1,
            "terminal": True, "terminal_gate": "quick-complete", "completion_gate": "quick-complete",
            "inline_human_gates": ["preview-disposition"],
            "write_scope": ["target-artifact", "reviews/refine/**"]}])
        route.update(capability="autopilot-refine", effective_intensity="quick",
            human_gates=["preview-disposition"],
            human_gate_bindings=[{"gate": "preview-disposition", "node": "one-shot", "position": "terminal"}])
        route["route_hash"] = ROUTE.route_hash(route)
        route["route_id"] = "rt-" + route["route_hash"].split(":")[1][:16]
        path.write_text(json.dumps(route))
        jobs, _session, _attempt = self.owner_registry(route_id=route["route_id"])
        artifact_root = self.base / ".agent_reports"
        target = artifact_root / "documents" / "topic" / "doc.md"
        target.parent.mkdir(parents=True)
        target.write_text("original")
        preview = artifact_root / "reviews" / "refine" / "preview.md"
        preview.parent.mkdir(parents=True)
        preview.write_text("Change original to revised.")
        node = route["nodes"][0]
        with mock.patch.dict(os.environ, {"AGENT_ROUTE_FILE": str(path), "AGENT_ROUTE_NODE": "one-shot",
                "AGENT_DISPATCH_JOBS": str(jobs), "AGENT_DISPATCH_REGISTERED_WORKER": "1",
                "AGENT_DISPATCH_CURRENT_HARNESS": "claude"}):
            for harness in ("codex", "claude", "opencode"):
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_CURRENT_HARNESS": harness}):
                    with self.assertRaises(producer.ProducerError):
                        producer._quick_refine_write_gate(artifact_root, target)
                    self.assertEqual(producer.check_write(artifact_root, target)["reason"], "quick-preview-approval-required")
                    self.assertEqual(producer.check_write(artifact_root, artifact_root / "documents" / "flat.md")["reason"], "quick-preview-approval-required")
            producer._quick_refine_write_gate(artifact_root, preview)
            preview_check = subprocess.run([sys.executable, str(ROOT / "utilities" / "artifact-snapshot.py"),
                "prepare", "--artifact-root", str(artifact_root), "--target", str(preview),
                "--route", str(path), "--route-id", route["route_id"], "--node", "one-shot"],
                text=True, capture_output=True)
            self.assertEqual(preview_check.returncode, 0, preview_check.stderr)
            with contextlib.redirect_stdout(io.StringIO()):
                SUP.main(["gate", "--route", str(path), "--gate", "preview-disposition", "--block",
                          "--jobs", str(jobs), "--artifact", str(preview)])
            with self.assertRaises(SUP.SupervisorError):
                SUP.main(["release", "--route", str(path), "--gate", "preview-disposition",
                          "--decision", "proceed", "--jobs", str(jobs)])
            with self.assertRaises(WS.WorkflowStateError):
                WS.require_inline_gate_release(route, node, jobs=jobs)
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": ""}):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    SUP.main(["release", "--route", str(path), "--gate", "preview-disposition",
                              "--decision", "proceed", "--actor", "user", "--jobs", str(jobs)])
                self.assertEqual(json.loads(output.getvalue())["successors"], [])
            producer._quick_refine_write_gate(artifact_root, target)
            result = subprocess.run([sys.executable, str(ROOT / "utilities" / "artifact-snapshot.py"),
                "prepare", "--artifact-root", str(artifact_root), "--target", str(target),
                "--route", str(path), "--route-id", route["route_id"], "--node", "one-shot"],
                text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((target.parent / "_internal" / "versions" / "v1" / "doc.md").read_text(), "original")
            target.write_text("revised")
            for decision in ("revise", "stop"):
                with contextlib.redirect_stdout(io.StringIO()):
                    SUP.main(["gate", "--route", str(path), "--gate", "preview-disposition", "--block",
                              "--jobs", str(jobs), "--artifact", str(preview)])
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": ""}):
                    with contextlib.redirect_stdout(io.StringIO()):
                        SUP.main(["release", "--route", str(path), "--gate", "preview-disposition",
                                  "--decision", decision, "--actor", "user", "--jobs", str(jobs)])
                with self.assertRaises(producer.ProducerError):
                    producer._quick_refine_write_gate(artifact_root, target)
            self.assertEqual(len(SUP._registry_rows(jobs)), 1)


class TestLegacyPreviewGateRecovery(WorkflowFixture):
    def test_launch_refusal_materializes_preview_question_without_releasing_or_spawning(self):
        route, path = self.two_stage_route(human_gate="preview-disposition",
            continuation={"kind": "human-gate", "gate": "preview-disposition"})
        jobs, recipient, attempt = self.owner_registry()
        artifact = self.base / "preview.md"
        artifact.write_text("Proposed edit for the person's review.")
        marker_dir = DC.dispatch_state_roots(ROOT, jobs)[0] / "completion" / route["route_id"]
        marker_dir.mkdir(parents=True)
        (marker_dir / "run.json").write_text(json.dumps({"evidence": {"path": str(artifact)}}))
        error = DC.DispatchContractError("human-gate-not-raised", "preview-disposition: old route has no record")
        original_jobs = jobs.read_bytes()
        def gate_transaction(argv, **kwargs):
            self.assertIn("--block", argv)
            self.assertNotIn("--release", argv)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = SUP.main(argv[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), "")
        with patch_split(DC, "completion_marker_is_current", return_value=True) as marker_check, \
             patch_split(DC, "completion_attempt_readiness", return_value=DC.AttemptReadiness("ready", "fixture")), \
             mock.patch.object(DC.subprocess, "run", side_effect=gate_transaction) as transaction:
            detail = DC.recover_preview_gate_after_refusal(str(path), "verify", "start", ROOT, jobs, error)
            self.assertIn("preview_gate_recovery=blocked", detail)
            ledger = SUP.ledger_for(route, jobs)
            self.assertEqual(WS.human_gate_resolution(ledger.journal(), "preview-disposition")["status"], "blocked")
            records = list((jobs.parent / "pending-delivery").rglob("*.json"))
            self.assertEqual(len(records), 1)
            before = records[0].read_bytes()
            DC.recover_preview_gate_after_refusal(str(path), "verify", "start", ROOT, jobs, error)
            self.assertEqual(records[0].read_bytes(), before)
            self.assertEqual(jobs.read_bytes(), original_jobs)
            transaction.reset_mock()
            marker_check.return_value = False
            detail = DC.recover_preview_gate_after_refusal(str(path), "verify", "start", ROOT, jobs, error)
            self.assertIn("preview-marker-unverified", detail)
            transaction.assert_not_called()
            detail = DC.recover_preview_gate_after_refusal(str(path), "verify", "dry-run", ROOT, jobs, error)
            self.assertEqual(detail, error.detail)
            transaction.assert_not_called()

    def test_only_the_parents_own_raise_carries_the_receipt_delivery_option(self):
        # A refused child start is raised by whoever launched it (an owner may be that process), so it keeps
        # SD-OPEN-33; the parent's own `start` passes the internal option and its receipt is the delivery.
        route, path = self.two_stage_route(human_gate="preview-disposition",
            continuation={"kind": "human-gate", "gate": "preview-disposition"})
        jobs, _recipient, _attempt = self.owner_registry(recipient_kind="codex-stop-hook")
        jobs.write_text(jobs.read_text(encoding="utf-8").replace("\topen\t", "\tdone\t"), encoding="utf-8")
        artifact = self.base / "preview.md"
        artifact.write_text("Proposed edit for the person's review.")
        marker_dir = DC.dispatch_state_roots(ROOT, jobs)[0] / "completion" / route["route_id"]
        marker_dir.mkdir(parents=True)
        (marker_dir / "run.json").write_text(json.dumps({"evidence": {"path": str(artifact)}}))
        seen = []

        def gate_transaction(argv, **kwargs):
            seen.append((kwargs.get("env") or {}).get(DC.GATE_RECEIPT_DELIVERY_ENV))
            output = io.StringIO()
            with mock.patch.dict(os.environ, kwargs.get("env") or {}), contextlib.redirect_stdout(output):
                try:
                    code = SUP.main(argv[2:])
                except SUP.SupervisorError as exc:
                    return subprocess.CompletedProcess(argv, 64, "", str(exc))
            return subprocess.CompletedProcess(argv, code, output.getvalue(), "")
        error = DC.DispatchContractError("human-gate-not-raised", "preview-disposition: old route has no record")
        with patch_split(DC, "completion_marker_is_current", return_value=True), \
             patch_split(DC, "completion_attempt_readiness", return_value=DC.AttemptReadiness("ready", "fixture")), \
             mock.patch.object(DC.subprocess, "run", side_effect=gate_transaction):
            detail = DC.recover_preview_gate_after_refusal(str(path), "verify", "start", ROOT, jobs, error)
            self.assertIn("preview_gate_recovery=unavailable", detail)
            self.assertIn("gate-carrier-unsupported", detail)
            self.assertEqual(seen, [None])
            delivery = DC.raise_preview_gate_for_node(str(path), "verify", jobs, ROOT, in_parent_receipt=True)
        self.assertEqual((seen, delivery), ([None, "1"], "-"))
        self.assertEqual(WS.human_gate_resolution(SUP.ledger_for(route, jobs).journal(),
                                                  "preview-disposition")["status"], "blocked")
        self.assertEqual(list((jobs.parent / "pending-delivery").rglob("*.json")), [])


class TestInteractiveFrameGate(WorkflowFixture):
    def test_bootstrap_frame_cannot_replace_confirmation_with_plain_file(self):
        route, path = self.two_stage_route(human_gate="frame-review")
        route["nodes"][0].update(worker_type="frame", dispatch_depth=1)
        path.write_text(json.dumps(route))
        artifact = self.base / "plain-summary.md"
        artifact.write_text("This is not the user's confirmation.")
        jobs, _session, _attempt = self.owner_registry()
        with mock.patch.object(SUP, "create_gate_delivery") as delivery:
            with self.assertRaisesRegex(SUP.SupervisorError, "frame-interview-required"):
                SUP.main(["gate", "--route", str(path), "--gate", "frame-review", "--block",
                          "--jobs", str(jobs), "--artifact", str(artifact)])
            delivery.assert_not_called()

    def test_both_real_frame_rows_can_hand_back_to_parent_before_owner_exists(self):
        self._assert_local_frame_handback("codex", "CODEX_THREAD_ID")

    def test_opencode_parent_receives_local_frame_handback_before_owner_exists(self):
        self._assert_local_frame_handback("opencode", "OPENCODE_SESSION_ID")

    def test_claude_parent_receives_local_frame_handback_before_owner_exists(self):
        self._assert_local_frame_handback("claude", "CLAUDE_CODE_SESSION_ID")

    def _assert_local_frame_handback(self, harness, session_key):
        route, path = self.two_stage_route(human_gate="frame-review")
        route["effective_intensity"] = "quick"
        route["dispatch_contract_version"] = 3
        route["registered_headless_candidates"] = [
            {"harness": h, "status": "supported"} for h in ("codex", "claude")]
        route["human_gate_bindings"] = [{"gate": "frame-review", "node": "one-shot", "position": "entry"}]
        route["nodes"] = [{"id": n, "worker_type": "frame", "dispatch_depth": 1,
                           "unit": "plan/frame", "depends_on": [],
                           "continuation": {"kind": "human-gate", "gate": "frame-review"}}
                          for n in ("frame", "frame-alternative")]
        route["nodes"].append({"id": "one-shot", "depends_on": ["frame", "frame-alternative"]})
        path.write_text(json.dumps(route))
        artifact = self.base / "interview.json"
        artifact.write_text("{}")
        jobs = self.base / "dispatch" / "jobs.log"
        jobs.parent.mkdir(parents=True, exist_ok=True)
        markers = DC.dispatch_state_roots(ROOT, jobs)[0] / "completion" / route["route_id"]
        markers.mkdir(parents=True)
        lines = []
        for node,child_harness in zip(route["nodes"], ("codex", "claude")):
            attempt = "att-local-" + node["id"]
            (markers / (node["id"] + ".json")).write_text(json.dumps({"attempt_id": attempt}))
            meta = {"attempt_id": attempt, "parent_sid": "test-depth0", "route_id": route["route_id"],
                    "route_hash": route["route_hash"], "route_node": node["id"], "worker_type": "frame",
                    "dispatch_depth": "1", "harness": child_harness, "note": "completed-marker"}
            lines.append("ts\tdone\t/r\t/w\tframe\t" + ",".join(k+"="+v for k,v in meta.items()))
        jobs.write_text("\n".join(lines))
        with mock.patch.dict(os.environ, {session_key: "test-depth0", "AGENT_DISPATCH_CALLER_HARNESS": harness,
                "AGENT_DISPATCH_ATTEMPT_ID": "", "AGENT_DISPATCH_REGISTERED_WORKER": ""}, clear=True), \
             mock.patch.object(SUP.HUMAN_GATE, "probe_consumer") as probe_consumer, \
             patch_split(DC, "completion_marker_is_current", return_value=True), \
             patch_split(DC, "completion_attempt_readiness", return_value=DC.AttemptReadiness("ready", "fixture")):
            kwargs = dict(route_path=path, release_authority="depth-0", interview=True, questions=1)
            record_path, created = SUP.create_gate_delivery(route, "frame-review", str(artifact), jobs, 0, **kwargs)
            self.assertTrue(created)
            record = json.loads(record_path.read_text())
            self.assertEqual(record["kind"], "interactive-frame-handback")
            self.assertEqual(record["recipient_session"], "test-depth0")
            self.assertEqual(len(record["attempt_ids"]), 2)
            probe_consumer.assert_not_called()
            self.assertEqual(SUP.create_gate_delivery(route, "frame-review", str(artifact), jobs, 0, **kwargs),
                             (record_path, False))
            self.assertIsNone(SUP._owner_row(SUP._registry_rows(jobs), route["route_id"]))
            ledger = SUP.ledger_for(route, jobs)
            ledger.set_workflow_state("BLOCKED_HUMAN_GATE", evidence={"gate": "frame-review", "delivery": str(record_path)}, actor="gate")
            self.assertEqual(SUP.existing_gate_delivery(route, "frame-review", jobs)["delivery"], str(record_path))
            self.assertEqual(SUP.retire_gate_delivery(route, "frame-review", jobs), "acked")
            self.assertEqual(json.loads(record_path.read_text())["state"], "acked")
            with mock.patch.dict(os.environ, {session_key: "other-parent"}):
                current_path, created = SUP.create_gate_delivery(
                    route, "frame-review", str(artifact), jobs, 1, **kwargs)
                self.assertTrue(created)
                self.assertEqual(json.loads(current_path.read_text())["recipient_session"], "other-parent")


class TestGateRecipientIsNeverAFrameLeg(WorkflowFixture):
    """N3: dispatch depth 1 stopped being a synonym for "the owner".

    A route's two frame legs register at depth 1 as well, so the depth-1 walk in
    `_owner_row` -- which returns the most RECENTLY registered match -- would hand
    the direction-confirmation gate to a frame leg: a headless worker that cannot
    answer it. The gate then reaches nobody. These tests pin the recipient by
    ROLE, and pin it under two opposite registration orders so ordering can never
    silently decide it again.
    """

    # (attempt_id, worker_type, parent_sid, route-id key)
    # The wrapper writes `route_id=` for a node-bound row and `owner_route_id=`
    # for the capability owner (`adapters/claude/bin/dispatch-headless.py`
    # 1566-1574), and `_owner_row` matches either -- so the frame rows are
    # written the way a real frame leg is written, not the way the owner is.
    # The parent sessions are deliberately distinct: a frame leg's registered
    # parent is whatever launched it, which is exactly the thing a gate must not
    # be delivered to, so a shared value would make the assertion vacuous.
    ROWS = {
        "frame": ("att-fixtureframe0001", "frame", "sess-frame-leg-parent", "route_id"),
        "frame-alternative": ("att-fixtureframealt", "frame", "sess-frame-alt-parent", "route_id"),
        "one-shot": ("att-fixtureowner0001", "owner", "sess-fixture-depth0", "owner_route_id"),
    }

    def quick_registry(self, order, route_id="rt-fixture0000000", route_key=None):
        """A jobs registry holding one depth-1 row per named node, in `order`."""
        state_root = self.base / "dispatch"
        state_root.mkdir(parents=True, exist_ok=True)
        jobs = state_root / "jobs.log"
        lines = []
        for index, node in enumerate(order):
            attempt, worker_type, session, default_key = self.ROWS[node]
            key = default_key if worker_type == "owner" else (route_key or default_key)
            metadata = ",".join([
                f"attempt_id={attempt}", f"parent_sid={session}",
                "parent_completion_delivery=claude-parent-runtime", "dispatch_depth=1",
                f"worker_type={worker_type}", f"route_node={node}",
                f"{key}={route_id}", "harness=claude",
                "registered_worker=1", "execution_surface=registered-headless",
            ])
            lines.append("\t".join([f"2026-09-08T00:00:0{index}Z", "open", str(self.base),
                                    str(self.base), f"quick-{node}", metadata]))
        jobs.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return jobs

    def assert_owner_is_the_one_shot_row(self, jobs, route):
        row = SUP._owner_row(SUP._registry_rows(jobs), "rt-fixture0000000")
        self.assertIsNotNone(row, "no owner row resolved for a route that has one")
        self.assertEqual(row["meta"]["route_node"], "one-shot")
        self.assertEqual(row["meta"]["worker_type"], "owner")
        self.assertEqual(row["meta"]["attempt_id"], self.ROWS["one-shot"][0])
        recipient_key, kind, attempt_id, harness = SUP.gate_recipient(route, jobs)
        self.assertEqual(recipient_key, self.ROWS["one-shot"][2])
        self.assertEqual(attempt_id, self.ROWS["one-shot"][0])
        self.assertEqual((kind, harness), ("claude-parent-runtime", "claude"))

    def test_frame_legs_registered_before_the_owner_do_not_take_the_gate(self):
        route, _path = self.two_stage_route(human_gate="frame-review")
        for route_key in ("route_id", "owner_route_id"):
            with self.subTest(route_key=route_key):
                jobs = self.quick_registry(["frame", "frame-alternative", "one-shot"],
                                           route_key=route_key)
                self.assert_owner_is_the_one_shot_row(jobs, route)

    def test_frame_legs_registered_after_the_owner_do_not_take_the_gate(self):
        """The same three rows, reordered. `_owner_row` walks newest-first, so
        this is the order in which the unguarded walk actually loses: the last
        frame leg to register is the first depth-1 row the walk sees. Whichever
        order the runtime happens to produce, the recipient is the same row."""
        route, _path = self.two_stage_route(human_gate="frame-review")
        for order in (["one-shot", "frame", "frame-alternative"],
                      ["frame", "one-shot", "frame-alternative"]):
            with self.subTest(order=",".join(order)):
                jobs = self.quick_registry(order)
                self.assert_owner_is_the_one_shot_row(jobs, route)

    def test_a_registry_of_only_frame_legs_resolves_no_owner_at_all(self):
        """The guard, stated positively: a frame leg is not merely outranked by an
        owner row, it is not selectable at all. Without the skip this registry
        hands the gate to `frame-alternative`; with it, the gate fails loudly
        instead of being delivered somewhere that cannot answer it."""
        route, _path = self.two_stage_route(human_gate="frame-review")
        jobs = self.quick_registry(["frame", "frame-alternative"])
        rows = SUP._registry_rows(jobs)
        self.assertEqual([row["meta"]["route_node"] for row in rows],
                         ["frame", "frame-alternative"])
        self.assertIsNone(SUP._owner_row(rows, "rt-fixture0000000"))
        with self.assertRaises(SUP.SupervisorError) as caught:
            SUP.gate_recipient(route, jobs)
        self.assertIn("gate-recipient-unresolved", str(caught.exception))

    def test_a_frame_leg_asking_who_owns_the_gate_is_not_told_itself(self):
        """`_owner_row` has a SECOND door: an `AGENT_DISPATCH_ATTEMPT_ID`
        shortcut that returns the caller's own row before the depth walk runs.
        Guarding only the walk left the same wrong answer reachable through it --
        a frame leg asking who owns the gate would be handed itself, which is the
        exact delivery failure N3 exists to remove. The frame leg falls through
        to the walk instead, and gets the real owner.
        """
        route, _path = self.two_stage_route(human_gate="frame-review")
        jobs = self.quick_registry(["one-shot", "frame", "frame-alternative"])
        for node in ("frame", "frame-alternative"):
            with self.subTest(caller=node):
                with mock.patch.dict(
                    os.environ,
                    {"AGENT_DISPATCH_ATTEMPT_ID": self.ROWS[node][0]},
                ):
                    self.assert_owner_is_the_one_shot_row(jobs, route)

    def test_the_owner_shortcut_still_returns_the_owner_row(self):
        """The shortcut itself is unchanged for a non-frame caller: an owner
        asking about its own route still short-circuits to its own row."""
        route, _path = self.two_stage_route(human_gate="frame-review")
        jobs = self.quick_registry(["one-shot", "frame", "frame-alternative"])
        with mock.patch.dict(
            os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": self.ROWS["one-shot"][0]}
        ):
            self.assert_owner_is_the_one_shot_row(jobs, route)


class TestRegisteredEvidenceDeferredCompletion(unittest.TestCase):
    """C2 (S3a): a marker-bound deferred row now reads as terminal success."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def _row(self, status, meta_extra):
        meta = "attempt_id=att-deferred,route_node=execute," + meta_extra
        return "\t".join(["2026-09-24T00:00:00Z", status, "repo", str(self.base), "slug", meta])

    def test_pending_deferred_row_is_not_success(self):
        jobs = self.base / "jobs.log"
        jobs.write_text(self._row(
            "done",
            "note=completion-deferred,failure_class=infrastructure,"
            "classifier_source=registered-wrapper-completion-transient-v1",
        ) + "\n", encoding="utf-8")
        evidence = SUP.registered_evidence({"predecessor_id": "att-deferred", "jobs": str(jobs)})
        self.assertTrue(evidence["terminal"])
        self.assertFalse(evidence["succeeded"])

    def test_marker_bound_deferred_row_is_success(self):
        jobs = self.base / "jobs.log"
        jobs.write_text(self._row(
            "done",
            "note=completed-marker,failure_class=infrastructure,"
            "classifier_source=registered-wrapper-completion-transient-v1,"
            "completion_marker=/artifacts/.runtime/completions/execute.json",
        ) + "\n", encoding="utf-8")
        evidence = SUP.registered_evidence({"predecessor_id": "att-deferred", "jobs": str(jobs)})
        self.assertTrue(evidence["terminal"])
        self.assertTrue(evidence["succeeded"])


class SelectedGateReleaseBindingTest(WorkflowFixture):
    GATE = "frame-review"

    def _blocked(self, *, route_id="rt-selected-release", release_authority=None,
                 interview=None, artifact=None):
        route, path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": self.GATE},
            human_gate=self.GATE, route_id=route_id)
        if release_authority:
            route["human_gate_bindings"][0]["release_authority"] = release_authority
            path.write_text(json.dumps(route, indent=2), encoding="utf-8")
        jobs, _session, _attempt = self.owner_registry(route_id=route_id)
        artifact = (interview if interview is not None else
                    artifact if artifact is not None else "selected-gate-artifact.md")
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", self.GATE,
                      "--block", "--jobs", str(jobs), "--artifact", str(artifact)])
        return route, path, jobs

    def _args(self, route, path, jobs, decision, request_id, *, epoch=1,
              route_hash=None, answers=None, actor="fixture-user"):
        argv = ["release", "--route", str(path), "--gate", self.GATE,
                "--decision", decision, "--jobs", str(jobs),
                "--expected-route-hash", route_hash or route["route_hash"],
                "--expected-gate-epoch", str(epoch), "--request-id", request_id]
        if actor is not None:
            argv.extend(["--actor", actor])
        if answers is not None:
            argv.extend(["--answers", str(answers)])
        return argv

    def _release(self, *args, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = SUP.main(self._args(*args, **kwargs))
        return code, json.loads(output.getvalue())

    def test_current_proceed_revise_and_stop_return_bound_receipts(self):
        expected_states = {
            "proceed": "RUNNING",
            "revise": "FAILED_RETRYABLE",
            "stop": "CANCELLED",
        }
        for decision, state in expected_states.items():
            with self.subTest(decision=decision):
                route_id = f"rt-selected-{decision}"
                route, path, jobs = self._blocked(route_id=route_id)
                request_id = f"action-{decision}-01"
                code, payload = self._release(route, path, jobs, decision, request_id)
                self.assertEqual(code, 0)
                self.assertEqual(
                    (payload["route_id"], payload["route_hash"], payload["gate"],
                     payload["gate_epoch"], payload["request_id"], payload["decision"],
                     payload["workflow_state"]),
                    (route["route_id"], route["route_hash"], self.GATE, 1,
                     request_id, decision, state),
                )
                self.assertNotIn("answers", payload)
                ledger = SUP.ledger_for(route, jobs)
                self.assertEqual(ledger.state()["workflow_state"], state)
                release_event = next(
                    entry for entry in ledger.journal()
                    if (entry.get("evidence") or {}).get("selected_request_id") == request_id)
                release_evidence = release_event["evidence"]
                self.assertEqual(
                    (release_evidence["route_hash"], release_evidence["released_gate"],
                     release_evidence["gate_epoch"], release_evidence["decision"]),
                    (route["route_hash"], self.GATE, 1, decision),
                )
                if decision == "proceed":
                    self.assertEqual(len(ledger.claims()), 1)
                else:
                    self.assertEqual(ledger.claims(), {})
                sidecar = json.loads(
                    SUP.gate_release_sidecar_path(path).read_text(encoding="utf-8"))
                row = sidecar["gate_releases"][-1]
                self.assertEqual(
                    (row["route_id"], row["request_id"], row["gate_epoch"],
                     row["receipt"]["decision"]),
                    (route["route_id"], request_id, 1, decision),
                )

    def test_duplicate_recovers_the_receipt_without_another_transition_or_claim(self):
        route, path, jobs = self._blocked()
        request_id = "selected-action-replay"
        args = self._args(route, path, jobs, "proceed", request_id)
        first_output = io.StringIO()
        with contextlib.redirect_stdout(first_output):
            self.assertEqual(SUP.main(args), 0)
        first = json.loads(first_output.getvalue())
        ledger = SUP.ledger_for(route, jobs)
        journal_length = len(ledger.journal())
        claims = ledger.claims()

        replay_output = io.StringIO()
        with contextlib.redirect_stdout(replay_output):
            self.assertEqual(SUP.main(args), 0)
        replay = json.loads(replay_output.getvalue())
        self.assertTrue(replay["recovered"])
        for key in ("route_id", "route_hash", "gate", "gate_epoch", "request_id",
                    "decision", "workflow_state", "successors"):
            self.assertEqual(replay[key], first[key])
        self.assertEqual(len(ledger.journal()), journal_length)
        self.assertEqual(ledger.claims(), claims)

        with self.assertRaisesRegex(SUP.SupervisorError, "request-id-reused"):
            SUP.main(self._args(route, path, jobs, "stop", request_id))
        self.assertEqual(len(ledger.journal()), journal_length)
        self.assertEqual(ledger.claims(), claims)

    def test_old_epoch_is_refused_after_same_gate_and_artifact_are_raised_again(self):
        artifact = "same-review-artifact.md"
        route, path, jobs = self._blocked(artifact=artifact, route_id="rt-selected-reraise")
        # Re-raise the exact gate with the same artifact path after a real revise release.
        first_request = "selected-action-old-raise"
        self._release(route, path, jobs, "revise", first_request)
        ledger = SUP.ledger_for(route, jobs)
        with ledger.lock():
            ledger.set_workflow_state("READY", evidence={"retry": "frame"}, actor="retry")
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main(["gate", "--route", str(path), "--gate", self.GATE,
                      "--block", "--jobs", str(jobs), "--artifact", artifact])
        resolution = WS.human_gate_resolution(ledger.journal(), self.GATE)
        self.assertEqual((resolution["status"], resolution["epoch"]), ("blocked", 2))
        before = len(ledger.journal())
        with self.assertRaisesRegex(SUP.SupervisorError, "stale-gate-epoch"):
            SUP.main(self._args(route, path, jobs, "proceed", first_request, epoch=1))
        self.assertEqual(len(ledger.journal()), before)
        self.assertEqual(ledger.state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(ledger.claims(), {})

    def test_wrong_route_hash_and_partial_binding_do_not_release(self):
        route, path, jobs = self._blocked(route_id="rt-selected-wrong-hash")
        ledger = SUP.ledger_for(route, jobs)
        with self.assertRaisesRegex(SUP.SupervisorError, "route-mismatch"):
            SUP.main(self._args(route, path, jobs, "proceed", "selected-action-wrong-route",
                                route_hash="sha256:other"))
        with self.assertRaisesRegex(SUP.SupervisorError, "binding-incomplete"):
            SUP.main(["release", "--route", str(path), "--gate", self.GATE,
                      "--decision", "proceed", "--expected-route-hash", route["route_hash"]])
        self.assertEqual(ledger.state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(ledger.claims(), {})

    def test_matching_references_do_not_bypass_depth0_authority(self):
        route, path, jobs = self._blocked(
            route_id="rt-selected-depth0", release_authority="depth-0")
        ledger = SUP.ledger_for(route, jobs)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}):
            with self.assertRaisesRegex(SUP.SupervisorError, "gate-release-authority-refused"):
                SUP.main(self._args(route, path, jobs, "proceed", "selected-action-headless",
                                    actor=None))
        self.assertEqual(ledger.state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(ledger.claims(), {})

    def test_bound_release_still_requires_valid_current_interview_answers(self):
        route, path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": self.GATE},
            human_gate=self.GATE, route_id="rt-selected-interview")
        interview_path, interview = TestGateSubjectNotCaller._interview(
            self, route_id=route["route_id"])
        route, path, jobs = self._blocked(
            route_id=route["route_id"], interview=interview_path)
        ledger = SUP.ledger_for(route, jobs)
        request_id = "selected-action-interview"
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-required"):
            SUP.main(self._args(route, path, jobs, "proceed", request_id))

        answers_path, answers = TestGateSubjectNotCaller._answers(self, interview)
        invalid = copy.deepcopy(answers)
        invalid["answers"]["q-scope"]["choice"] = 99
        answers_path.write_text(json.dumps(invalid), encoding="utf-8")
        with self.assertRaisesRegex(SUP.SupervisorError, "interview-answers-invalid"):
            SUP.main(self._args(route, path, jobs, "proceed", request_id,
                                answers=answers_path))
        self.assertEqual(ledger.state()["workflow_state"], "BLOCKED_HUMAN_GATE")
        self.assertEqual(ledger.claims(), {})

        answers_path.write_text(json.dumps(answers), encoding="utf-8")
        output = io.StringIO()
        with mock.patch.object(SUP, "owner_continuation", return_value=None), \
             contextlib.redirect_stdout(output):
            self.assertEqual(SUP.main(self._args(route, path, jobs, "proceed", request_id,
                                                 answers=answers_path)), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["actor_kind"], payload["answers_recorded"]), ("user", 1))
        self.assertNotIn("answers", payload)
        resolution = WS.human_gate_resolution(ledger.journal(), self.GATE)
        self.assertEqual(resolution["answers"]["answers"]["q-scope"]["choice"], 1)


class TestReleaseOwnerContinuation(WorkflowFixture):
    """A person's proceed starts one continuation owner only for an owner parked at that gate."""
    GATE = "full-run-authorization"

    def setUp(self):
        super().setUp()
        self.route, self.path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": self.GATE}, human_gate=self.GATE)
        self.jobs, _code = self.block_gate(self.path, self.GATE)

    def park_owner(self):
        text = self.jobs.read_text(encoding="utf-8")
        self.jobs.write_text(text.replace("\topen\t", "\tdone\t").rstrip("\n")
                             + ",note=dead-worker-blocked,failure_class=blocked\n", encoding="utf-8")

    def parked(self, status="proceed", gate=None):
        return {"gate": gate or self.GATE, "status": status, "epoch": 1, "artifact": "/tmp/gate.md",
                "route_file": str(self.path), "route_id": self.route["route_id"],
                "route_hash": self.route["route_hash"], "gated_nodes": ["verify"]}

    def release(self, decision="proceed", **env):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(buf):
            code = SUP.main(["release", "--route", str(self.path), "--gate", self.GATE,
                             "--decision", decision, "--actor", "fixture-user", "--jobs", str(self.jobs)])
        return code, json.loads(buf.getvalue())

    def test_release_reports_a_live_owner_without_starting_another(self):
        with mock.patch.object(SUP, "start_owner_continuation", side_effect=AssertionError("owner is live")):
            code, payload = self.release()
        self.assertEqual(code, 0)
        self.assertEqual(payload["owner_continuation"], {"state": "owner-live", "attempt_id": "att-fixtureowner0001"})

    def test_release_starts_the_parked_owner_continuation_once(self):
        self.park_owner()
        receipt = {"state": "running", "owner_attempt_id": "att-new", "parent_next": "end-turn"}
        with mock.patch("dispatch_replacement.owner_parked_gate", return_value=self.parked()), \
             mock.patch.object(SUP, "start_owner_continuation", return_value=(0, receipt)) as started:
            code, payload = self.release()
        self.assertEqual(code, 0)
        started.assert_called_once_with(str(self.path), str(self.jobs))
        continuation = payload["owner_continuation"]
        self.assertEqual((continuation["state"], continuation["owner_attempt_id"], continuation["parent_next"]),
                         ("running", "att-new", "end-turn"))
        self.assertEqual(continuation["parked_attempt_id"], "att-fixtureowner0001")
        self.assertIn("capability-route.py start", continuation["resume_command"])
        ledger = SUP.ledger_for(self.route, self.jobs)
        self.assertEqual(ledger.state()["workflow_state"], "RUNNING")
        self.assertEqual(len(ledger.claims()), 1)

    def assert_no_continuation(self, decision, status, **env):
        self.park_owner()
        with mock.patch("dispatch_replacement.owner_parked_gate", return_value=self.parked(status)), \
             mock.patch.object(SUP, "start_owner_continuation", side_effect=AssertionError("no continuation")):
            _, payload = self.release(decision, **env)
        self.assertNotIn("owner_continuation", payload)

    def test_release_revise_never_starts_a_continuation(self):
        self.assert_no_continuation("revise", "revise")

    def test_release_stop_never_starts_a_continuation(self):
        self.assert_no_continuation("stop", "stop")

    def test_headless_owner_release_never_starts_a_continuation(self):
        self.park_owner()
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_REGISTERED_WORKER": "1"}), \
             mock.patch("dispatch_replacement.owner_parked_gate", return_value=self.parked()), \
             mock.patch.object(SUP, "start_owner_continuation", side_effect=AssertionError("no continuation")), \
             contextlib.redirect_stdout(buf):
            SUP.main(["release", "--route", str(self.path), "--gate", self.GATE,
                      "--decision", "proceed", "--jobs", str(self.jobs)])
        self.assertNotIn("owner_continuation", json.loads(buf.getvalue()))

    def test_continuation_failure_keeps_the_release(self):
        for label, outcome in (("timeout", subprocess.TimeoutExpired(["start"], 100)),
                               ("exit-code", (2, {"state": "needs-attention", "reason": "x"})),
                               ("no-receipt", (0, {}))):
            with self.subTest(case=label):
                self.setUp()
                self.park_owner()
                patch = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with mock.patch("dispatch_replacement.owner_parked_gate", return_value=self.parked()), \
                     mock.patch.object(SUP, "start_owner_continuation", **patch):
                    code, payload = self.release()
                self.assertEqual(code, 0)
                self.assertEqual(payload["decision"], "proceed")
                self.assertEqual(payload["owner_continuation"]["state"], "not-started")
                self.assertIn("capability-route.py start", payload["owner_continuation"]["resume_command"])
                self.assertEqual(SUP.ledger_for(self.route, self.jobs).state()["workflow_state"], "RUNNING")

    def test_frame_gate_release_without_owner_is_unchanged(self):
        self.jobs.write_text("", encoding="utf-8")
        with mock.patch.object(SUP, "start_owner_continuation", side_effect=AssertionError("no owner")):
            code, payload = self.release()
        self.assertEqual(code, 0)
        self.assertNotIn("owner_continuation", payload)

    def test_parked_at_other_gate_is_not_continued(self):
        self.park_owner()
        with mock.patch("dispatch_replacement.owner_parked_gate", return_value=self.parked(gate="another-gate")), \
             mock.patch.object(SUP, "start_owner_continuation", side_effect=AssertionError("other gate")):
            _, payload = self.release()
        self.assertNotIn("owner_continuation", payload)


class TestGateDeliveredInParentReceipt(WorkflowFixture):
    """The runtime's own raise inside the parent's `start` is delivered in the receipt it returns.

    Only that call carries the internal option. An owner's own `gate --block` is refused
    `gate-carrier-unsupported` for a recipient kind with no carrier, except `poll-fallback`: that parent
    polls `capability-route.py start`, which reads the ledger, so the raise is taken and no record is
    written (SD-OPEN-33 stays open for `codex-stop-hook`).
    """
    GATE = "full-run-authorization"
    OPTION = "AGENT_GATE_RECEIPT_DELIVERY"
    NO_PUSH_CARRIER = ("codex-stop-hook", "codex-native-queue", "codex-managed-gateway")

    def setUp(self):
        super().setUp()
        self.route, self.path = self.two_stage_route(
            continuation={"kind": "human-gate", "gate": self.GATE}, human_gate=self.GATE)

    def exited_owner(self, kind):
        jobs, _session, _attempt = self.owner_registry(recipient_kind=kind)
        jobs.write_text(jobs.read_text(encoding="utf-8").replace("\topen\t", "\tdone\t"), encoding="utf-8")
        return jobs

    def block(self, jobs, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            code = SUP.main(["gate", "--route", str(self.path), "--gate", self.GATE, "--block",
                             "--jobs", str(jobs), "--artifact", "/tmp/gate.md"])
        return code, json.loads(out.getvalue())

    def records(self, jobs):
        directory = Path(jobs).parent / "pending-delivery"
        return sorted(directory.rglob("*.json")) if directory.exists() else []

    def state(self, jobs):
        return SUP.ledger_for(self.route, jobs).state()["workflow_state"]

    def test_a_kind_without_a_push_carrier_blocks_the_gate_and_writes_no_record(self):
        for kind in self.NO_PUSH_CARRIER:
            with self.subTest(kind=kind):
                self.setUp()
                jobs = self.exited_owner(kind)
                code, payload = self.block(jobs, **{self.OPTION: "1"})
                self.assertEqual((code, payload["action"], payload["workflow_state"]), (0, "blocked", "BLOCKED_HUMAN_GATE"))
                self.assertIsNone(payload["delivery"])
                self.assertFalse(payload["delivery_created"])
                self.assertEqual(self.records(jobs), [])
                self.assertEqual(self.state(jobs), "BLOCKED_HUMAN_GATE")
                self.assertEqual(WS.human_gate_resolution(SUP.ledger_for(self.route, jobs).journal(), self.GATE)["status"],
                                 "blocked")

    def test_a_codex_queue_gate_outlives_its_owner_but_the_gateway_does_not(self):
        # The Codex prompt sweep reads the strict gate receipt after the owner's watcher ended;
        # the managed gateway still needs the owner alive. Without a sealed receipt to keep,
        # the parent reads the question in its own receipt (the test above).
        for kind, holds in (("codex-native-queue", True), ("codex-managed-gateway", False),
                            ("codex-stop-hook", False), ("claude-parent-runtime", True)):
            with self.subTest(kind=kind):
                self.setUp()
                jobs = self.exited_owner(kind)
                self.assertEqual(SUP.gate_carrier_holds(kind, self.route, jobs), holds)

    def test_a_kind_with_a_push_carrier_keeps_its_record_whatever_the_option_says(self):
        # Both read the parent's records themselves, so the record reaches it after the owner exited.
        for kind in ("claude-parent-runtime", "opencode-turn"):
            with self.subTest(kind=kind):
                self.setUp()
                jobs = self.exited_owner(kind)
                code, payload = self.block(jobs, **{self.OPTION: "1"})
                self.assertEqual(code, 0)
                self.assertTrue(payload["delivery_created"])
                self.assertTrue(Path(payload["delivery"]).is_file())
                self.assertEqual(len(self.records(jobs)), 1)

    def test_without_the_option_every_kind_is_refused_as_before(self):
        for kind in self.NO_PUSH_CARRIER:
            with self.subTest(kind=kind):
                self.setUp()
                jobs = self.exited_owner(kind)
                with self.assertRaises(SUP.SupervisorError) as caught:
                    self.block(jobs)
                self.assertIn("gate-carrier-", str(caught.exception))
                if kind == "codex-stop-hook":
                    self.assertIn("gate-carrier-unsupported", str(caught.exception))
                self.assertEqual(self.records(jobs), [])
                self.assertNotEqual(self.state(jobs), "BLOCKED_HUMAN_GATE")

    def test_a_registered_worker_cannot_use_the_option_to_get_a_gate_nobody_is_told_about(self):
        jobs = self.exited_owner("codex-stop-hook")
        with self.assertRaises(SUP.SupervisorError) as caught:
            self.block(jobs, **{self.OPTION: "1", "AGENT_DISPATCH_REGISTERED_WORKER": "1"})
        self.assertIn("gate-carrier-unsupported", str(caught.exception))
        self.assertEqual(self.records(jobs), [])

    def test_a_polling_parent_kind_takes_the_owners_own_raise_with_no_record(self):
        jobs, _session, _attempt = self.owner_registry(recipient_kind="poll-fallback")   # owner live
        code, payload = self.block(jobs, AGENT_DISPATCH_REGISTERED_WORKER="1")           # the owner's own raise
        self.assertEqual((code, payload["action"], payload["workflow_state"]), (0, "blocked", "BLOCKED_HUMAN_GATE"))
        self.assertIsNone(payload["delivery"])
        self.assertEqual(self.records(jobs), [])
        self.assertEqual(WS.human_gate_resolution(SUP.ledger_for(self.route, jobs).journal(), self.GATE)["status"],
                         "blocked")
        # a kind with no push carrier and no polling start keeps the typed refusal
        self.setUp()
        jobs, _session, _attempt = self.owner_registry(recipient_kind="codex-stop-hook")
        with self.assertRaises(SUP.SupervisorError) as caught:
            self.block(jobs, AGENT_DISPATCH_REGISTERED_WORKER="1")
        self.assertIn("gate-carrier-unsupported", str(caught.exception))
        self.assertEqual(self.records(jobs), [])

    def test_a_repeated_block_converges_and_the_persons_answer_works_without_a_record(self):
        jobs = self.exited_owner("codex-stop-hook")
        self.block(jobs, **{self.OPTION: "1"})
        code, again = self.block(jobs, **{self.OPTION: "1"})
        self.assertEqual((code, again["action"], again["delivery"]), (0, "blocked", None))
        self.assertEqual(gate_epoch(SUP.ledger_for(self.route, jobs), self.GATE), 1)
        out = io.StringIO()
        with mock.patch.object(SUP, "start_owner_continuation", return_value=(0, {"state": "completed"})), \
                contextlib.redirect_stdout(out):
            self.assertEqual(0, SUP.main(["release", "--route", str(self.path), "--gate", self.GATE,
                                          "--decision", "proceed", "--actor", "user", "--jobs", str(jobs)]))
        released = json.loads(out.getvalue())
        self.assertEqual((released["decision"], released["workflow_state"]), ("proceed", "RUNNING"))
        self.assertEqual(self.state(jobs), "RUNNING")


def gate_epoch(ledger, gate):
    return SUP.gate_raise_epoch(ledger, gate)


class TestHarnessResourceEvidence(WorkflowFixture):
    def test_mapped_run_record_is_the_resource_and_completion_output(self):
        route, path = self.two_stage_route(route_id="rt-mapped-run-output")
        mapped = "parts/autopilot-lab/full-run/run.json"
        route["nodes"][0].update(
            part="autopilot-lab:full-run", outputs=[mapped], write_scope=[mapped],
            part_io={"run.json": mapped},
        )
        path.write_text(json.dumps(route))
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, extra=["--artifact-base", str(self.base)])
        armed = SUP.read_armed(SUP.ledger_for(route))["run"]
        import resource_run_evidence as RUN_EVIDENCE
        resolved = Path(RUN_EVIDENCE.paths(armed)["runtime_output"])
        self.assertEqual(resolved, self.base / mapped)
        evidence = SUP.resource_evidence(armed)
        SUP.resource_output_evidence(route, armed, evidence)
        self.assertTrue(resolved.is_file())
        self.assertFalse((self.base / "run.json").exists())

    def test_a_row_changed_during_the_settle_is_a_not_yet_settled_look(self):
        # RV-1055: another writer changing the row between this read and the
        # settle raised `resource-reservation-changed` out of every caller.
        route, path = self.two_stage_route(route_id="rt-settle-race")
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, extra=["--artifact-base", str(self.base)])
        armed = SUP.read_armed(SUP.ledger_for(route))["run"]
        real_settle = SUP.runner().settle

        def concurrent_writer(registry_path, run_id, row, **kwargs):
            data = json.loads(Path(registry_path).read_text(encoding="utf-8"))
            data["runs"][run_id]["observed_by"] = "another-observer"
            Path(registry_path).write_text(json.dumps(data), encoding="utf-8")
            return real_settle(registry_path, run_id, row, **kwargs)

        with mock.patch.object(SUP.runner(), "settle", side_effect=concurrent_writer):
            raced = SUP.resource_evidence(armed)
        current = json.loads(registry.read_text(encoding="utf-8"))["runs"]["fixture-run"]
        self.assertEqual((raced["terminal"], raced["reason"]),
                         (False, "resource-reservation-changed"))
        self.assertEqual(raced["resource_sha256"], SUP.RESOURCE_RESUME.row_digest(current))
        settled = SUP.resource_evidence(armed)
        self.assertTrue(settled["terminal"], settled)
        self.assertTrue(settled["succeeded"], settled)

        route, path = self.two_stage_route(route_id="rt-settle-vanished")
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, extra=["--artifact-base", str(self.base)])
        armed = SUP.read_armed(SUP.ledger_for(route))["run"]

        def concurrent_removal(registry_path, run_id, row, **kwargs):
            data = json.loads(Path(registry_path).read_text(encoding="utf-8"))
            del data["runs"][run_id]
            Path(registry_path).write_text(json.dumps(data), encoding="utf-8")
            return real_settle(registry_path, run_id, row, **kwargs)

        with mock.patch.object(SUP.runner(), "settle", side_effect=concurrent_removal):
            self.assertEqual(SUP.resource_evidence(armed),
                             {"terminal": False, "reason": "resource-run-absent"})

    def test_owner_fields_added_to_runtime_document_preserve_exact_bytes(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, extra=['--artifact-base', str(self.base)])
        armed = SUP.read_armed(SUP.ledger_for(route))['run']
        evidence = SUP.resource_evidence(armed)
        SUP.resource_output_evidence(route, armed, evidence)
        output = self.base / 'run.json'
        document = json.loads(output.read_bytes())
        document['metric'] = 0.91
        before = json.dumps(document, separators=(', ', ' : ')).encode()
        output.write_bytes(before)
        later = {**armed, 'node': 'later'}
        self.assertFalse(SUP.resource_output_evidence(route, later, evidence)['runtime_only'])
        self.assertEqual(output.read_bytes(), before)

    def test_other_node_and_history_markers_preserve_bound_document(self):
        for name in ('previous.json', 'run.1.json'):
            with self.subTest(marker=name):
                route, path = self.two_stage_route(route_id='rt-marker-' + name)
                registry = self.resource_registry(exit_code=0)
                jobs = self.base / 'jobs.log'
                jobs.write_text('')
                self.arm(path, registry, extra=['--artifact-base', str(self.base), '--jobs', str(jobs)])
                armed = SUP.read_armed(SUP.ledger_for(route))['run']
                evidence = SUP.resource_evidence(armed)
                SUP.resource_output_evidence(route, armed, evidence)
                output = self.base / 'run.json'
                before = output.read_bytes()
                marker = SUP.route_module().completion_dir(route['route_id'], jobs=jobs) / name
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(json.dumps({'evidence': {'path': str(output)}}))
                # A later node would change the per-run facts without protection.
                later = {**armed, 'node': 'later'}
                SUP.resource_output_evidence(route, later, evidence)
                self.assertEqual(output.read_bytes(), before)
                output.unlink()

    def test_output_write_error_keeps_actual_execution_failure(self):
        for exit_code in (3, 0):
            with self.subTest(exit_code=exit_code):
                route, path = self.two_stage_route(route_id='rt-write-error-' + str(exit_code))
                registry = self.resource_registry(exit_code=exit_code)
                self.arm(path, registry, extra=['--artifact-base', str(self.base)])
                ledger = SUP.ledger_for(route)
                # The location was valid at arm time, then became unwritable.
                (self.base / 'run.json').mkdir()
                result = SUP.poll_once(route, ledger)[0]
                self.assertEqual(result['action'], 'halt-failed' if exit_code else 'wait-resource-output')
                state = ledger.state()
                self.assertEqual(state['nodes']['run']['state'], 'FAILED_RETRYABLE' if exit_code else 'RUNNING')
                if exit_code:
                    self.assertEqual(state['workflow_state'], 'FAILED_RETRYABLE')
                    self.assertEqual(state['nodes']['run']['evidence']['exit_code'], exit_code)
                    self.assertIn('runtime_output_error', state['nodes']['run']['evidence'])
                (self.base / 'run.json').rmdir()

    def test_late_output_recovery_resumes_each_durable_transition(self):
        for target in ('node-READY', 'node-RUNNING', 'workflow-READY', 'workflow-RUNNING'):
            with self.subTest(target=target):
                route, path = self.two_stage_route(route_id='rt-recover-' + target)
                route['nodes'][0]['outputs'].append('science.json')
                path.write_text(json.dumps(route))
                registry = self.resource_registry(exit_code=0)
                self.arm(path, registry, extra=['--artifact-base', str(self.base)])
                ledger = SUP.ledger_for(route)
                self.assertEqual(SUP.poll_once(route, ledger)[0]['action'], 'halt-missing-artifact')
                history = ledger.journal_path.read_bytes()
                (self.base / 'science.json').write_text('{"score":1}')
                method = 'record' if target.startswith('node') else 'set_workflow_state'
                original = getattr(WS.WorkflowLedger, method)
                def interrupted(instance, *args, **kwargs):
                    result = original(instance, *args, **kwargs)
                    state = args[1] if method == 'record' else args[0]
                    if state == target.split('-')[1] and kwargs.get('actor') == 'resource-output-recovery':
                        raise OSError('fixture interruption after durable append')
                    return result
                with mock.patch.object(WS.WorkflowLedger, method, interrupted):
                    with self.assertRaises(OSError):
                        SUP.poll_once(route, ledger)
                with mock.patch.object(SUP, '_start_successor', return_value={'started': True}) as start:
                    self.assertEqual(SUP.poll_once(route, ledger)[0]['action'], 'advanced')
                    self.assertEqual(SUP.poll_once(route, ledger)[0]['action'], 'settled')
                    self.assertEqual(start.call_count, 1)
                self.assertTrue(ledger.journal_path.read_bytes().startswith(history))
                (self.base / 'science.json').unlink()
                (self.base / 'run.json').unlink()

    def test_late_output_cannot_promote_failed_or_changed_execution(self):
        for kind in ('failed', 'sentinel', 'identity', 'namespace', 'cancelled', 'other-failure'):
            with self.subTest(kind=kind):
                route, path = self.two_stage_route(route_id='rt-' + kind)
                route['nodes'][0]['outputs'].append('science.json')
                path.write_text(json.dumps(route))
                registry = self.resource_registry(exit_code=3 if kind == 'failed' else 0)
                self.arm(path, registry, extra=['--artifact-base', str(self.base)])
                ledger = SUP.ledger_for(route)
                SUP.poll_once(route, ledger)
                old = ledger.journal_path.read_bytes()
                row = json.loads(registry.read_text())['runs']['fixture-run']
                if kind == 'sentinel':
                    Path(row['sentinel']).write_text('7')
                elif kind == 'identity':
                    row['starttime'] = 'another-birth'
                elif kind == 'namespace':
                    row['pid_namespace'] = 'foreign-namespace'
                elif kind == 'cancelled':
                    ledger.record('run', 'CANCELLED', evidence={'explicit_stop': True})
                    ledger.set_workflow_state('CANCELLED', evidence={'explicit_stop': True})
                    old = ledger.journal_path.read_bytes()
                elif kind == 'other-failure':
                    ledger.record('verify', 'FAILED_RETRYABLE', evidence={'scientific_failure': True})
                    old = ledger.journal_path.read_bytes()
                registry.write_text(json.dumps({'runs': {'fixture-run': row}}))
                (self.base / 'science.json').write_text('{"score":1}')
                with mock.patch.object(SUP, '_start_successor') as launch:
                    self.assertIn(SUP.poll_once(route, ledger)[0]['action'], ('halted', 'settled'))
                    self.assertEqual(launch.call_count, 0)
                self.assertEqual(ledger.journal_path.read_bytes(), old)
                (self.base / 'science.json').unlink()
                (self.base / 'run.json').unlink(missing_ok=True)

    def test_marker_bound_runtime_document_stays_byte_identical(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        jobs = self.base / 'jobs.log'
        jobs.write_text('')
        self.arm(path, registry, extra=['--artifact-base', str(self.base), '--jobs', str(jobs)])
        ledger = SUP.ledger_for(route)
        armed = SUP.read_armed(ledger)['run']
        evidence = SUP.resource_evidence(armed)
        SUP.resource_output_evidence(route, armed, evidence)
        before = (self.base / 'run.json').read_bytes()
        marker = SUP.route_module().completion_dir(route['route_id'], jobs=jobs) / 'run.json'
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{"fixture": "bound"}')
        SUP.resource_output_evidence(route, armed, evidence)
        self.assertEqual((self.base / 'run.json').read_bytes(), before)

    def test_wrong_owner_location_is_replaced_by_runtime_execution_evidence(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        wrong = self.base / "experiments" / "nested"
        wrong.mkdir(parents=True)
        (wrong / "run.json").write_text('{"metric": 0.91}')
        self.arm(path, registry, extra=["--artifact-base", str(self.base)])
        ledger = SUP.ledger_for(route)
        with mock.patch.object(SUP, "_start_successor", return_value={"started": True}) as launch:
            result = SUP.poll_once(route, ledger)
            self.assertEqual(result[0]["action"], "advanced", result)
            self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "settled")
        document = json.loads((self.base / "run.json").read_text())
        execution = document["hearting_resource_runs"]["runs"]["fixture-run"]
        self.assertEqual(execution["exit_code"], 0)
        self.assertEqual(execution["pid"], 999999999)
        self.assertEqual(execution["log"], str(self.base / "run.log"))
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(json.loads((wrong / "run.json").read_text()), {"metric": 0.91})

    def test_late_required_output_repolls_without_erasing_failure(self):
        route, path = self.two_stage_route()
        route["nodes"][0]["outputs"].append("metrics.json")
        path.write_text(json.dumps(route))
        registry = self.resource_registry(exit_code=0)
        self.arm(path, registry, extra=["--artifact-base", str(self.base)])
        ledger = SUP.ledger_for(route)
        self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "halt-missing-artifact")
        original = ledger.journal_path.read_bytes()
        (self.base / "metrics.json").write_text('{"score": 1}')
        with mock.patch.object(SUP, "_start_successor", return_value={"started": True}) as launch:
            self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "advanced")
            self.assertEqual(SUP.poll_once(route, ledger)[0]["action"], "settled")
        self.assertEqual(launch.call_count, 1)
        self.assertTrue(ledger.journal_path.read_bytes().startswith(original))
        self.assertEqual(ledger.state()["nodes"]["run"]["state"], "STAGE_SUCCEEDED")


class TestComputePollObservationBoundary(WorkflowFixture):
    def compute_fixture(self):
        route, path = self.two_stage_route(route_id="rt-compute-poll-boundary")
        route["registry_digest"] = "sha256:fixture-registry"
        path.write_text(json.dumps(route), encoding="utf-8")
        jobs = self.base / "dispatch" / "jobs.log"
        jobs.parent.mkdir(parents=True)
        jobs.write_text("", encoding="utf-8")
        resource_id = "fixture-resource"
        compute_id = "compute-fixture"
        run_root = self.base / "compute"
        run_dir = run_root / compute_id
        run_dir.mkdir(parents=True)
        (run_dir / "log").write_text("synthetic completed output\n", encoding="utf-8")
        (run_dir / "exit_code").write_text("0\n", encoding="utf-8")
        (self.base / "run.json").write_text("{}\n", encoding="utf-8")
        registry = self.base / "resource-runs.json"
        row = {
            "run_id": resource_id,
            "resource_policy": "supervised-owner",
            "route": str(path.resolve()),
            "node": "run",
            "jobs": str(jobs.resolve()),
            "compute_run_id": compute_id,
            "status": "succeeded",
            "exit_code": 0,
            "sentinel": str(run_dir / "exit_code"),
            "log": str(run_dir / "log"),
            "execution": {
                "kind": "compute-hosts",
                "run_id": compute_id,
                "run_root": str(run_root),
                "meta_sha256": "m" * 64,
                "exit_sha256": "e" * 64,
                "receipt_sha256": "r" * 64,
                "outputs_sha256": "o" * 64,
                "contract_sha256": "c" * 64,
                "provenance": {
                    "route_id": route["route_id"],
                    "route_hash": route["route_hash"],
                },
            },
        }
        registry.write_text(json.dumps({"schema_version": 1, "runs": {resource_id: row}}),
                            encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            SUP.main([
                "arm", "--route", str(path), "--node", "run",
                "--predecessor-kind", "resource", "--predecessor-id", resource_id,
                "--resource-registry", str(registry), "--jobs", str(jobs),
                "--artifact-base", str(self.base), "--successor-external",
            ])
        ledger = SUP.ledger_for(route, str(jobs))
        armed = SUP.read_armed(ledger)["run"]
        return route, path, jobs, registry, ledger, armed

    def local_observation_fixture(self, *, row_started_at):
        import dispatch_resource_wait as OWNER_RESOURCE
        route, path, jobs, registry, ledger, armed = self.compute_fixture()
        output = self.base / "local-output"
        (output / "logs").mkdir(parents=True)
        (output / "logs" / "epochs.jsonl").write_text(
            '{"epoch":1,"split":"valid","losses":{"L_se":-8.0}}\n')
        artifact = self.base / "artifact"
        artifact.mkdir()
        proc = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        def stop_process():
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self.addCleanup(stop_process)
        identity = SUP.RR.proc_identity(proc.pid)
        identity_deadline = time.monotonic() + 5
        while identity is None and time.monotonic() < identity_deadline:
            time.sleep(0.005)
            identity = SUP.RR.proc_identity(proc.pid)
        self.assertIsNotNone(identity)
        data = json.loads(registry.read_text(encoding="utf-8"))
        row = data["runs"]["fixture-resource"]
        row.pop("execution", None)
        row.pop("compute_run_id", None)
        row.pop("compute_host", None)
        row.update(**identity, status="running", started_at=time.time() - 7200,
            artifact_root=str(artifact), output_dir=str(output), planned_seconds=3600,
            route_id=route["route_id"], node="run", route=str(path.resolve()),
            jobs=str(jobs.resolve()))
        data["runs"]["fixture-resource"] = row
        registry.write_text(json.dumps(data), encoding="utf-8")
        armed["resource_binding"] = OWNER_RESOURCE.resource_body_digest(row)
        (ledger.root / "armed" / "run.json").write_text(json.dumps(armed), encoding="utf-8")
        return route, jobs, registry, ledger, row, identity, output, artifact, proc

    def test_supervisor_poll_owns_due_local_observation_without_fleet_or_prompt(self):
        import resource_progress
        route, jobs, registry, ledger, row, identity, output, artifact, proc = \
            self.local_observation_fixture(row_started_at=time.time() - 7200)
        rows = {"directory": str(output), "arm": "arm-known", "row_started_at": time.time() - 7200}
        runtime = self.base / "runtime"
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_RUNTIME_DIR": str(runtime),
                                          "AGENT_ARTIFACT_ROOT": str(artifact)}), \
                mock.patch.object(resource_progress, "collect", return_value=rows), \
                mock.patch.object(resource_progress, "remote_candidates", return_value=[]):
            SUP.poll_once(route, ledger)
            state_path = resource_progress._observation_state_path(
                row, registry, "arm-known", create=False)
            state = resource_progress._read_observation_state(state_path)
            public = resource_progress.read_public_run_record(artifact, row["run_id"])
        self.assertIsNone(proc.poll(), "observation must not stop the workload")
        self.assertTrue(state["observation"]["checkpoint_due"])
        self.assertEqual(state["row_started_at"], rows["row_started_at"])
        self.assertIsNotNone(public)
        self.assertEqual(public["rows"][0]["clock_scope"], "row")

    def test_supervisor_poll_observes_rootless_run_bound_admission_without_progress(self):
        import resource_progress
        route, path, jobs, registry, ledger, armed = self.compute_fixture()
        artifact = self.base / "artifact-rootless"
        artifact.mkdir()
        proc = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        def stop_process():
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self.addCleanup(stop_process)
        identity = SUP.RR.proc_identity(proc.pid)
        identity_deadline = time.monotonic() + 5
        while identity is None and time.monotonic() < identity_deadline:
            time.sleep(0.005)
            identity = SUP.RR.proc_identity(proc.pid)
        self.assertIsNotNone(identity)
        data = json.loads(registry.read_text(encoding="utf-8"))
        row = data["runs"]["fixture-resource"]
        row.pop("execution", None)
        row.pop("compute_run_id", None)
        row.pop("compute_host", None)
        row.pop("output_dir", None)
        started = time.time() - 7200
        row.update(**identity, status="running", started_at=started,
            artifact_root=str(artifact), planned_seconds=3600,
            route_id=route["route_id"], node="run", route=str(path.resolve()),
            jobs=str(jobs.resolve()))
        data["runs"]["fixture-resource"] = row
        registry.write_text(json.dumps(data), encoding="utf-8")
        bundle = self.base / "unfamiliar-bundle"
        bundle.mkdir()
        (bundle / "execution.json").write_text(json.dumps({
            "run_id": "fixture-resource", "started_at": started}))
        (bundle / "decision.json").write_text(json.dumps({
            "admitted": False, "snapshot": {"t": time.time()},
            "reasons": ["capacity"]}))
        armed["resource_binding"] = __import__("dispatch_resource_wait").resource_body_digest(row)
        (ledger.root / "armed" / "run.json").write_text(json.dumps(armed), encoding="utf-8")
        runtime = self.base / "runtime-rootless"
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_RUNTIME_DIR": str(runtime),
                                          "AGENT_ARTIFACT_ROOT": str(artifact)}), \
                mock.patch.object(resource_progress, "collect", return_value=None), \
                mock.patch.object(resource_progress, "remote_candidates", return_value=[]):
            SUP.poll_once(route, ledger)
            state_path = resource_progress._observation_state_path(
                row, registry, "run", create=False)
            state = resource_progress._read_observation_state(state_path)
            public = resource_progress.read_public_run_record(artifact, row["run_id"])
        self.assertIsNone(proc.poll())
        self.assertEqual(state["observation"]["admission"]["state"], "waiting")
        self.assertIsNone(state["observation"]["reached"])
        self.assertIsNone(state["observation"]["eta_seconds"])
        self.assertEqual(public["admission"]["state"], "waiting")
        self.assertIsNone(public["output_dir"])
        self.assertEqual(public["rows"][0]["admission"]["denied_samples"], 1)

    def test_supervisor_registry_caller_keeps_missing_arm_birth_unknown(self):
        import resource_progress
        route, jobs, registry, ledger, row, identity, output, artifact, proc = \
            self.local_observation_fixture(row_started_at=None)
        rows = {"directory": str(output), "arm": "arm-unknown", "row_started_at": None}
        runtime = self.base / "runtime"
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_RUNTIME_DIR": str(runtime),
                                          "AGENT_ARTIFACT_ROOT": str(artifact)}), \
                mock.patch.object(resource_progress, "collect", return_value=rows), \
                mock.patch.object(resource_progress, "remote_candidates", return_value=[]):
            SUP.poll_once(route, ledger)
            state_path = resource_progress._observation_state_path(
                row, registry, "arm-unknown", create=False)
            state = resource_progress._read_observation_state(state_path)
            public = resource_progress.read_public_run_record(artifact, row["run_id"])
        self.assertIsNone(proc.poll())
        self.assertEqual(state["clock_scope"], "unknown")
        self.assertIsNone(state["row_started_at"])
        self.assertIsNone(state["observation"]["elapsed_seconds"])
        self.assertIsNone(public["rows"][0]["started_at"])
        self.assertEqual(public["rows"][0]["clock_scope"], "unknown")

    def test_supervisor_poll_finalizes_only_after_exact_nonzero_exit_evidence(self):
        import dispatch_pending_delivery
        import resource_progress
        from peer_obligations import ObligationStore

        route, jobs, registry, ledger, row, identity, output, artifact, proc = \
            self.local_observation_fixture(row_started_at=None)
        now = time.time()
        row.update(started_at=now, ended_at=None, status="running", exit_code=None,
                   failure_class=None, sentinel=str(self.base / "local-exit-code"),
                   notify={"harness": "claude", "id": "fixture-supervisor"})
        data = json.loads(registry.read_text(encoding="utf-8"))
        data["runs"][row["run_id"]] = row
        registry.write_text(json.dumps(data), encoding="utf-8")
        runtime = self.base / "runtime"
        state_path = resource_progress._observation_state_path(row, registry, "run")
        observed_finals = []
        statuses = (("unknown", "unknown"), ("stale", "stale"),
                    ("reaping", "reaping"), ("exited", "unknown"))
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_RUNTIME_DIR": str(runtime),
                                          "AGENT_ARTIFACT_ROOT": str(artifact)}), \
                mock.patch.object(resource_progress, "observe_experiment",
                    wraps=resource_progress.observe_experiment) as observe, \
                mock.patch("session_notice.notify",
                    side_effect=AssertionError("unverified supervisor state sent a notice")):
            for liveness, public_status in statuses:
                with self.subTest(liveness=liveness), \
                        mock.patch.object(SUP.RR, "classify_identity",
                            return_value=(liveness, None, "fixture-" + liveness)):
                    SUP.poll_once(route, ledger)
                observed_finals.append(observe.call_args.kwargs["final"])
                public = resource_progress.read_public_run_record(artifact, row["run_id"])
                self.assertEqual(public["status"], public_status)
                self.assertIsNone(public["ended_at"])
                self.assertIsNone(public["rows"][0]["ended_at"])
                state = resource_progress._read_observation_state(state_path)
                self.assertNotIn("final:run", state.get("event_keys", []))
                self.assertFalse(any(event.get("kind") == "final"
                                     for event in state.get("outbox", [])))
                self.assertEqual(ObligationStore(jobs.parent).list(kinds={"run-notice"}), [])
                self.assertFalse((jobs.parent / "pending-delivery").exists())
                self.assertIsNone(proc.poll(), "polling must not stop or reap the workload")
        self.assertEqual(observed_finals, [False, False, False, False])

        proc.terminate()
        proc.wait(timeout=5)
        exit_path = Path(row["sentinel"])
        exit_path.write_text("7\n", encoding="utf-8")
        ended_at = time.time()
        row.update(status="failed", workflow_state="FAILED_RETRYABLE", exit_code=7,
                   failure_class="exit-7", ended_at=ended_at)
        data = json.loads(registry.read_text(encoding="utf-8"))
        data["runs"][row["run_id"]] = row
        registry.write_text(json.dumps(data), encoding="utf-8")

        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_RUNTIME_DIR": str(runtime),
                                          "AGENT_ARTIFACT_ROOT": str(artifact)}), \
                mock.patch.object(resource_progress, "observe_experiment",
                    wraps=resource_progress.observe_experiment) as observe, \
                mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
                mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
            SUP.poll_once(route, ledger)
            self.assertTrue(observe.call_args.kwargs["final"])
            final_public = resource_progress.read_public_run_record(artifact, row["run_id"])
            SUP.poll_once(route, ledger)
            self.assertTrue(observe.call_args.kwargs["final"])
            repeated_public = resource_progress.read_public_run_record(artifact, row["run_id"])

        self.assertEqual(final_public["status"], "failed")
        self.assertEqual(final_public["ended_at"], ended_at)
        self.assertEqual(repeated_public["status"], "failed")
        self.assertEqual(repeated_public["ended_at"], ended_at)
        self.assertEqual(final_public["metric_summary"]["latest"]["value"], -8.0)
        self.assertEqual(row["exit_code"], 7)
        self.assertEqual(row["failure_class"], "exit-7")
        record_path = resource_progress.public_record_path(artifact, row["run_id"])
        self.assertEqual(list(record_path.parent.glob("*.json")), [record_path])
        state = resource_progress._read_observation_state(state_path)
        final_events = [event for event in state.get("outbox", [])
                        if event.get("kind") == "final"]
        self.assertEqual(len(final_events), 1)
        duties = ObligationStore(jobs.parent).list(kinds={"run-notice"})
        self.assertEqual(len(duties), 1)
        delivery_id = duties[0]["intent"]["delivery_id"]
        notice = dispatch_pending_delivery.read(jobs.parent, "fixture-supervisor", delivery_id)
        self.assertIsNotNone(notice)
        self.assertEqual(notice["state"], "pending")
        self.assertIn("run=fixture-resource", notice["receipt"]["text"])

    def owner_terminal_settled_compute_fixture(self):
        import dispatch_resource_wait as OWNER_RESOURCE

        route, path, jobs, registry, ledger, armed = self.compute_fixture()
        data = json.loads(registry.read_text(encoding="utf-8"))
        row = data["runs"]["fixture-resource"]
        owner_id, session_id = "att-fixture-owner", "session-fixture-owner"
        row.update(parent_attempt_id=owner_id, owner_wait={
            "parent_attempt_id": owner_id, "session_id": session_id,
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "jobs": str(jobs.resolve()),
        })
        registry.write_text(json.dumps(data), encoding="utf-8")
        armed["resource_binding"] = OWNER_RESOURCE.resource_body_digest(row)
        (ledger.root / "armed" / "run.json").write_text(json.dumps(armed), encoding="utf-8")

        identity = SUP.RR.compute_execution_identity(row)
        evidence = {
            "terminal": True, "succeeded": True, "exit_code": 0,
            "liveness": "exited", "quiescent": True, "sentinel_present": True,
            "identity": identity, "resource_execution_identity": identity,
            "resource_sha256": SUP.RESOURCE_RESUME.row_digest(row),
            "owner_terminal_settlement": True, "owner_attempt_id": owner_id,
            "artifacts": {"checked": True, "missing": []},
        }
        if ledger.state()["nodes"]["run"]["state"] != "RUNNING":
            ledger.record("run", "RUNNING", evidence={"fixture": "owner-terminal-owner-pass"},
                          actor="fixture")
        ledger.record("run", "STAGE_SUCCEEDED", evidence=evidence, actor="completion-controller")
        node = WS.route_node(route, "run")
        os.environ["AGENT_DISPATCH_JOBS"] = str(jobs)
        SUP.route_module().write_completion_marker(
            route, node, "run", self.base / "run.json", jobs=jobs,
            resource_execution_identity=identity,
        )
        return route, jobs, registry, ledger

    def test_continuation_reuses_admitted_resource_without_model_sidecar(self):
        route, jobs, registry, ledger = self.owner_terminal_settled_compute_fixture()
        route_module = SUP.route_module()
        node = WS.route_node(route, "run")
        before = ledger.journal_path.read_bytes()
        with patch_split(route_module, "_continuation_source_jobs", return_value=jobs):
            result, _ = route_module._continuation_reused_evidence(route, node)
        self.assertIsNone(result["terminal_attempt_id"])
        evidence = ledger.read_only_state()["nodes"]["run"]["evidence"]
        self.assertEqual(result["resource_execution_identity"], evidence["identity"])
        self.assertEqual(result["resource_sha256"], evidence["resource_sha256"])
        self.assertEqual(ledger.journal_path.read_bytes(), before)
        document = json.loads(registry.read_text())
        document["runs"]["fixture-resource"]["execution"]["meta_sha256"] = "changed"
        registry.write_text(json.dumps(document))
        with patch_split(route_module, "_continuation_source_jobs", return_value=jobs):
            with self.assertRaises(ValueError):
                route_module._continuation_reused_evidence(route, node)

    def test_resource_reuse_rejects_missing_admitted_quiescence(self):
        route, jobs, registry, ledger = self.owner_terminal_settled_compute_fixture()
        node = WS.route_node(route, "run")
        route_module = SUP.route_module()
        marker_path = route_module.completion_dir(route["route_id"], jobs=jobs) / "run.json"
        marker = json.loads(marker_path.read_text())
        for field in ("terminal", "quiescent", "owner_terminal_settlement"):
            state = ledger.read_only_state()
            state["nodes"]["run"]["evidence"][field] = False
            with mock.patch.object(WS.WorkflowLedger, "read_only_state", return_value=state):
                with self.assertRaises(DC.DispatchContractError):
                    DC.resource_completion_reuse_proof(route, node, marker_path, marker, jobs)

    def _assert_observer_outside_writer_locks(self, ledger, registry, calls):
        def observe(_row):
            held = []
            for path in (ledger.lock_path, Path(str(registry) + ".lock")):
                with Path(path).open("a+") as stream:
                    try:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        held.append(str(path))
                    else:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            calls.append({"held_writer_locks": held})
            if held:
                self.fail(f"compute observation ran under writer locks: {held}")
            return {"state": "quiescent", "reason": "fixture-remote-empty"}
        return observe

    def test_new_compute_arm_after_empty_outer_snapshot_waits_without_observation(self):
        route, _path, _jobs, registry, ledger, armed = self.compute_fixture()
        before = ledger.journal_path.read_bytes()
        observer_calls = []
        with mock.patch.object(SUP, "read_armed", side_effect=[{}, {"run": armed}]), \
             mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=self._assert_observer_outside_writer_locks(
                                   ledger, registry, observer_calls)):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait")
        self.assertEqual(result[0]["evidence"]["reason"],
                         "compute-resource-binding-changed")
        self.assertEqual(observer_calls, [])
        self.assertEqual(ledger.journal_path.read_bytes(), before)

    def test_changed_captured_arm_waits_without_locked_reobservation_or_settlement(self):
        route, _path, _jobs, registry, ledger, armed = self.compute_fixture()
        changed_arm = {**armed, "armed_at": "later-binding"}
        before = ledger.journal_path.read_bytes()
        observer_calls = []
        with mock.patch.object(SUP, "read_armed", side_effect=[{"run": armed},
                                                                 {"run": changed_arm}]), \
             mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=self._assert_observer_outside_writer_locks(
                                   ledger, registry, observer_calls)):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait")
        self.assertEqual(result[0]["evidence"]["reason"],
                         "compute-resource-binding-changed")
        self.assertEqual(len(observer_calls), 1)
        self.assertEqual(observer_calls[0]["held_writer_locks"], [])
        self.assertEqual(ledger.journal_path.read_bytes(), before)

    def test_changed_captured_row_and_digest_wait_without_settlement(self):
        route, _path, _jobs, registry, ledger, armed = self.compute_fixture()
        before = ledger.journal_path.read_bytes()
        observer_calls = []
        observe = self._assert_observer_outside_writer_locks(ledger, registry, observer_calls)

        def mutate_after_observation(row):
            observation = observe(row)
            document = json.loads(registry.read_text(encoding="utf-8"))
            document["runs"]["fixture-resource"]["execution"]["meta_sha256"] = "x" * 64
            registry.write_text(json.dumps(document), encoding="utf-8")
            return {"state": "quiescent", "reason": "fixture-remote-empty"}

        with mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=mutate_after_observation):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait")
        self.assertEqual(result[0]["evidence"]["reason"],
                         "compute-resource-binding-changed")
        self.assertEqual(len(observer_calls), 1)
        self.assertEqual(observer_calls[0]["held_writer_locks"], [])
        self.assertEqual(ledger.journal_path.read_bytes(), before)

    def test_preobserved_compute_result_is_consumed_on_the_locked_path(self):
        route, _path, _jobs, registry, ledger, _armed = self.compute_fixture()
        observer_calls = []
        observer = self._assert_observer_outside_writer_locks(ledger, registry, observer_calls)
        with mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation", side_effect=observer), \
             mock.patch.object(SUP, "resource_output_evidence", return_value={"runtime_only": True}), \
             mock.patch.object(SUP, "artifact_evidence",
                               return_value={"checked": True, "missing": []}):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait-next-resource")
        self.assertEqual(len(observer_calls), 1)
        self.assertEqual(observer_calls[0]["held_writer_locks"], [])
        self.assertEqual(ledger.state()["nodes"]["run"]["state"], "RUNNING")
        self.assertTrue(ledger.state()["nodes"]["run"]["evidence"]["awaiting_next_resource"])

    def test_unsettled_compute_live_and_unknown_observations_remain_waiting(self):
        route, _path, _jobs, registry, ledger, _armed = self.compute_fixture()
        journal_before = ledger.journal_path.read_bytes()
        observer_calls = []
        boundary = self._assert_observer_outside_writer_locks(ledger, registry, observer_calls)
        for observed_state in ("working", "unknown"):
            with self.subTest(observed_state=observed_state), \
                 mock.patch("route_parent_close.ledger_intent", return_value=None), \
                 mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
                 mock.patch.object(SUP.RR, "compute_execution_observation",
                                   side_effect=lambda row, state=observed_state: (
                                       boundary(row) and {"state": state,
                                                          "reason": f"fixture-{state}"})):
                result = SUP.poll_once(route, ledger)
            self.assertEqual(result[0]["action"], "wait")
            self.assertEqual(result[0]["evidence"]["liveness"], observed_state)
            self.assertEqual(ledger.state()["nodes"]["run"]["state"], "RUNNING")
            self.assertEqual(ledger.claims(), {})
            self.assertEqual(ledger.journal_path.read_bytes(), journal_before)
        self.assertEqual([call["held_writer_locks"] for call in observer_calls], [[], []])

    def test_exact_owner_terminal_settlement_poll_skips_compute_reobservation(self):
        route, _jobs, _registry, ledger = self.owner_terminal_settled_compute_fixture()
        journal_before = ledger.journal_path.read_bytes()
        claims_before = ledger.claims()
        marker_path = SUP.route_module().completion_dir(route["route_id"], jobs=_jobs) / "run.json"
        marker_before = marker_path.read_bytes()
        observer_calls = []
        with mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=lambda _row: (observer_calls.append(True) or {
                                   "state": "unknown", "reason": "fixture-unknown"})):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result, [{"node": "run", "action": "settled", "state": "STAGE_SUCCEEDED"}])
        self.assertEqual(observer_calls, [])
        self.assertEqual(ledger.journal_path.read_bytes(), journal_before)
        self.assertEqual(marker_path.read_bytes(), marker_before)
        self.assertEqual(ledger.claims(), claims_before)

    def test_changed_captured_settlement_row_waits_without_observation_or_write(self):
        route, _jobs, registry, ledger = self.owner_terminal_settled_compute_fixture()
        journal_before = ledger.journal_path.read_bytes()
        observer_calls = []
        read_armed = SUP.read_armed
        reads = 0

        def change_owner_after_capture(current_ledger):
            nonlocal reads
            rows = read_armed(current_ledger)
            reads += 1
            if reads == 2:
                data = json.loads(registry.read_text(encoding="utf-8"))
                data["runs"]["fixture-resource"]["owner_wait"]["session_id"] = "foreign-session"
                registry.write_text(json.dumps(data), encoding="utf-8")
            return rows

        with mock.patch.object(SUP, "read_armed", side_effect=change_owner_after_capture), \
             mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=lambda _row: (observer_calls.append(True) or {
                                   "state": "unknown", "reason": "fixture-unknown"})):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait")
        self.assertEqual(result[0]["evidence"]["reason"], "compute-resource-binding-changed")
        self.assertEqual(observer_calls, [])
        self.assertEqual(ledger.journal_path.read_bytes(), journal_before)

    def test_changed_captured_settlement_identity_waits_without_observation_or_write(self):
        route, _jobs, registry, ledger = self.owner_terminal_settled_compute_fixture()
        journal_before = ledger.journal_path.read_bytes()
        observer_calls = []
        read_armed = SUP.read_armed
        reads = 0

        def change_identity_after_capture(current_ledger):
            nonlocal reads
            rows = read_armed(current_ledger)
            reads += 1
            if reads == 2:
                data = json.loads(registry.read_text(encoding="utf-8"))
                data["runs"]["fixture-resource"]["execution"]["meta_sha256"] = "x" * 64
                registry.write_text(json.dumps(data), encoding="utf-8")
            return rows

        with mock.patch.object(SUP, "read_armed", side_effect=change_identity_after_capture), \
             mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=lambda _row: (observer_calls.append(True) or {
                                   "state": "unknown", "reason": "fixture-unknown"})):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait")
        self.assertEqual(result[0]["evidence"]["reason"], "compute-resource-binding-changed")
        self.assertEqual(observer_calls, [])
        self.assertEqual(ledger.journal_path.read_bytes(), journal_before)

    def test_changed_captured_settlement_arm_waits_without_observation_or_write(self):
        route, _jobs, _registry, ledger = self.owner_terminal_settled_compute_fixture()
        journal_before = ledger.journal_path.read_bytes()
        observer_calls = []
        read_armed = SUP.read_armed
        reads = 0

        def change_arm_after_capture(current_ledger):
            nonlocal reads
            rows = read_armed(current_ledger)
            reads += 1
            if reads == 2:
                changed = {**rows["run"], "armed_at": "later-settlement-binding"}
                (ledger.root / "armed" / "run.json").write_text(json.dumps(changed), encoding="utf-8")
                rows = {"run": changed}
            return rows

        with mock.patch.object(SUP, "read_armed", side_effect=change_arm_after_capture), \
             mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch("artifact_checkpoint_trigger.launch_for_route"), \
             mock.patch.object(SUP.RR, "compute_execution_observation",
                               side_effect=lambda _row: (observer_calls.append(True) or {
                                   "state": "unknown", "reason": "fixture-unknown"})):
            result = SUP.poll_once(route, ledger)
        self.assertEqual(result[0]["action"], "wait")
        self.assertEqual(result[0]["evidence"]["reason"], "compute-resource-binding-changed")
        self.assertEqual(observer_calls, [])
        self.assertEqual(ledger.journal_path.read_bytes(), journal_before)

    def test_local_resource_calls_keep_omitted_observation_keywords(self):
        route, _path = self.two_stage_route(route_id="rt-local-poll-compat")
        registry = self.base / "local-resource-runs.json"
        registry.write_text(json.dumps({"runs": {"local-run": {"run_id": "local-run"}}}),
                            encoding="utf-8")
        armed = {
            "node": "run", "predecessor_kind": "resource",
            "predecessor_id": "local-run", "resource_registry": str(registry),
            "continuation_kind": "supervised",
        }
        ledger = SimpleNamespace(state=lambda: {
            "workflow_state": "RUNNING", "nodes": {"run": {"state": "RUNNING"}},
        })
        with mock.patch.object(SUP, "read_armed", return_value={"run": armed}), \
             mock.patch("route_parent_close.ledger_intent", return_value=None), \
             mock.patch.object(SUP, "reopen_resource_output_failure", return_value=False) as reopen, \
             mock.patch.object(SUP, "_evaluate") as evaluate:
            SUP._poll_once_locked(route, ledger, compute_observations={})
        self.assertEqual(reopen.call_args.args, (route, ledger, armed))
        self.assertEqual(reopen.call_args.kwargs, {})
        self.assertEqual(evaluate.call_args.args[:3], (route, ledger, armed))
        self.assertEqual(evaluate.call_args.kwargs, {})

    def test_arm_announces_and_checks_paths_before_any_execution(self):
        route, path = self.two_stage_route()
        registry = self.resource_registry(exit_code=0)
        output = self.base / "output"
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            self.arm(path, registry, extra=["--artifact-base", str(output)])
        receipt = json.loads(stream.getvalue())
        self.assertEqual(receipt["runtime_output"], str(output / "run.json"))
        self.assertEqual(receipt["expected_outputs"], [str(output / "run.json")])
        self.assertTrue(output.is_dir())
        bad = self.base / "not-a-directory"
        bad.write_text("foreign")
        with self.assertRaises((SUP.SupervisorError, OSError, ValueError)):
            self.arm(path, registry, extra=["--artifact-base", str(bad)])


WRITER_SCRIPT = """
import os, sys, time
from pathlib import Path
root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(os.environ["FIXTURE_WRITER_ROOT"])
while True:
    active = root / "peer-steward" / "obligations" / "active"
    active.mkdir(parents=True, exist_ok=True)
    (active / (str(os.getpid()) + ".json")).write_text("tick")
    time.sleep(0.01)
"""


class NestedFixtureWriterTest(WorkflowFixture):
    """d4: a fixture's nested base outlives only the writers it started."""

    def _spawn_writer(self, root, *, marker="argv"):
        args = [sys.executable, "-c", WRITER_SCRIPT]
        env = dict(os.environ)
        if marker == "argv":
            args.append(str(root))
            env.pop("FIXTURE_WRITER_ROOT", None)
        else:
            env["FIXTURE_WRITER_ROOT"] = str(root)
        return subprocess.Popen(
            args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)

    def _await_marked(self, marker):
        # Bounded start-of-process observation only: the assertion is about the
        # process disappearing, never about waiting for a race to clear.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            found = fixture_processes.marked_processes(marker)
            if found:
                return found
            time.sleep(0.01)
        self.fail(f"writer never carried its fixture marker {marker}")

    def test_nested_base_reaps_an_argv_marked_writer_before_removing_the_root(self):
        with self.nested_base() as nested:
            process = self._spawn_writer(nested, marker="argv")
            self.assertIn(process.pid, self._await_marked(str(nested)))
        process.wait(timeout=5)
        self.assertFalse(nested.exists())
        self.assertEqual(fixture_processes.marked_processes(str(nested)), {})

    def test_nested_base_reaps_an_environment_marked_writer(self):
        with self.nested_base() as nested:
            process = self._spawn_writer(nested, marker="environ")
            self.assertIn(process.pid, self._await_marked(str(nested)))
        process.wait(timeout=5)
        self.assertFalse(nested.exists())
        self.assertEqual(fixture_processes.marked_processes(str(nested)), {})

    def test_nested_base_reaps_the_real_obligation_runner_argv(self):
        import peer_obligations as PO
        with self.nested_base() as nested:
            store = PO.ObligationStore(nested)
            self.assertTrue(store.ensure_directory())
            lock = os.open(store.root / PO.RUNNER_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                process = subprocess.Popen(
                    [sys.executable, str(ROOT / "utilities" / "peer-steward.py"),
                     "__obligation-runner", "--lock-fd", str(lock),
                     "--state-root", str(nested)],
                    pass_fds=(lock,), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True, env=dict(os.environ))
            finally:
                os.close(lock)
            self.assertIn(process.pid, self._await_marked(str(nested)))
            self.assertIn(str(nested), " ".join(process.args))
        process.wait(timeout=5)
        self.assertFalse(nested.exists())
        self.assertEqual(fixture_processes.marked_processes(str(nested)), {})

    def test_ensure_obligations_request_carries_the_nested_root_in_the_environment(self):
        import peer_obligations as PO
        with self.nested_base() as nested:
            state_root = nested / "dispatch"
            state_root.mkdir()
            with mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(nested)}), \
                    mock.patch.object(PO, "peer_state_root", return_value=state_root), \
                    mock.patch.object(PO.subprocess, "Popen") as popen:
                self.assertTrue(PO.request_obligation_recovery())
            argv = popen.call_args.args[0]
            child_env = popen.call_args.kwargs["env"]
            self.assertNotIn(str(nested), argv)
            self.assertEqual(child_env["HARNESS_STATE_ROOT"], str(nested))
            self.assertEqual(os.path.realpath(child_env["HARNESS_STATE_ROOT"]),
                             os.path.realpath(nested))
            info = os.stat(state_root)
            self.assertEqual(child_env[PO.STATE_ROOT_IDENTITY_ENV],
                             f"{info.st_dev}:{info.st_ino}")
            self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def _start_obligation_runner(self, root):
        import peer_obligations as PO
        store = PO.ObligationStore(root)
        self.assertTrue(store.ensure_directory())
        lock = os.open(store.root / PO.RUNNER_LOCK_NAME,
                       os.O_RDWR | os.O_CREAT, 0o600)
        stderr = open(Path(root).parent / "runner-stderr.log", "wb")
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "utilities" / "peer-steward.py"),
             "__obligation-runner", "--lock-fd", str(lock),
             "--state-root", str(root)],
            pass_fds=(lock,), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=stderr,
            start_new_session=True, env=dict(os.environ))
        stderr.close()
        os.close(lock)
        return process

    def _await_path(self, path, *, process=None, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return
            if process is not None and process.poll() is not None:
                self.fail(f"runner exited ({process.returncode}) before writing {path}")
            time.sleep(0.01)
        self.fail(f"timed out waiting for {path}")

    def test_runner_exits_without_recreating_the_state_root_it_lost(self):
        """G1/G2: the real runner stops when its state root disappears.

        The root is renamed, not rmtree'd: an atomic rename makes "the path is
        gone" deterministic while the runner is alive, without racing the
        fixture deletion itself. Every later write must find no root, and the
        runner must exit on its own lock check.
        """
        with self.nested_base() as nested:
            root = nested / "state"
            root.mkdir()
            removed = nested / "state-gone"
            process = None
            try:
                process = self._start_obligation_runner(root)
                # One full maintenance pass is past every inbox/obligation/
                # runner-duties write before the root disappears.
                self._await_path(
                    root / "peer-steward" / "runner-duties" / "inbox-prefill.json",
                    process=process)
                os.rename(root, removed)
                process.wait(timeout=20)
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                fixture_processes.reap(str(root))
            self.assertEqual(
                process.returncode, 0,
                (nested / "runner-stderr.log").read_text(errors="replace"))
            self.assertFalse(root.exists())
            self.assertFalse((root / "recipient-inbox").exists())
            self.assertFalse((root / "peer-steward" / "obligations").exists())
            self.assertFalse((root / "peer-steward" / "runner-duties").exists())

    def test_maintenance_pass_refuses_a_vanished_state_root(self):
        import peer_obligations as PO
        steward = _load("peer_steward_gap_maintenance", "utilities/peer-steward.py")
        with self.nested_base() as nested:
            root = nested / "state"
            root.mkdir()
            store = PO.ObligationStore(root)
            self.assertTrue(store.ensure_directory())
            self.assertTrue(store._state_root_identity_is_current())
            shutil.rmtree(root)
            self.assertEqual(steward._runner_maintenance_pass(store), {})
            self.assertFalse(root.exists())

    def test_unprotected_inbox_write_recreates_the_root_and_the_guard_refuses(self):
        """Falsifier: the pre-fix writer recreated the vanished root."""
        import dispatch_recipient_inbox as inbox
        with self.nested_base() as nested:
            root = nested / "state"
            root.mkdir()
            info = os.stat(root)
            identity = (info.st_dev, info.st_ino)
            shutil.rmtree(root)
            inbox.write_steward_relations(root, [])
            self.assertTrue(
                (root / "recipient-inbox" / "steward-relations.json").is_file())
            shutil.rmtree(root)
            with self.assertRaises(OSError):
                inbox.write_steward_relations(
                    root, [], expected_root_identity=identity)
            self.assertFalse(root.exists())

    def _run_ensure_obligations(self, nested, *, identity=None):
        import peer_obligations as PO
        env = dict(os.environ)
        env["HARNESS_STATE_ROOT"] = str(nested)
        env.pop("AGENT_PEER_LEDGER_ROOT", None)
        if identity is None:
            env.pop(PO.STATE_ROOT_IDENTITY_ENV, None)
        else:
            env[PO.STATE_ROOT_IDENTITY_ENV] = identity
        return subprocess.run(
            [sys.executable, str(ROOT / "utilities" / "peer-steward.py"),
             "__ensure-obligations"],
            cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def test_ensure_obligations_does_not_recreate_a_root_observed_before_it_started(self):
        """G1/G2: a detached writer that starts after removal creates nothing."""
        with self.nested_base() as nested:
            state_root = nested / "dispatch"
            state_root.mkdir()
            info = os.stat(state_root)
            identity = f"{info.st_dev}:{info.st_ino}"
            shutil.rmtree(state_root)
            guarded = self._run_ensure_obligations(nested, identity=identity)
            self.assertEqual(guarded.returncode, 0, guarded.stderr)
            self.assertFalse(state_root.exists())
            # Falsifier: without the producer's observation the lifecycle
            # creation path still materializes the root (the pre-fix behaviour).
            unguarded = self._run_ensure_obligations(nested)
            try:
                self.assertEqual(unguarded.returncode, 0, unguarded.stderr)
                self.assertTrue(state_root.is_dir())
            finally:
                fixture_processes.reap(str(state_root))

    def test_retained_nested_base_retires_leases_before_reaping(self):
        order = []
        captured = {}

        def check_order():
            captured["process"].wait(timeout=5)
            self.assertEqual(order, ["lease"])
            self.assertFalse(Path(captured["path"]).exists())
            self.assertEqual(fixture_processes.marked_processes(captured["path"]), {})

        self.addCleanup(check_order)          # registered first -> runs last
        with self.nested_base(retain=True) as nested:
            captured["path"] = str(nested)
            self.addCleanup(lambda: order.append("lease"))
            captured["process"] = self._spawn_writer(nested, marker="argv")
            self._await_marked(str(nested))
        # retain=True defers removal to the test's cleanups, after the lease.
        self.assertTrue(nested.exists())

    def test_without_reap_a_live_writer_outlives_the_directory_removal(self):
        nested = Path(tempfile.mkdtemp(dir=self.base))
        try:
            process = self._spawn_writer(nested, marker="argv")
            self._await_marked(str(nested))
            with contextlib.suppress(OSError):
                shutil.rmtree(nested)        # the old order: remove without reaping
            self.assertTrue(fixture_processes.marked_processes(str(nested)))
        finally:
            for marker in {str(nested), os.path.realpath(nested)}:
                fixture_processes.reap(marker)
            process.wait(timeout=5)
            shutil.rmtree(nested, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=1)
