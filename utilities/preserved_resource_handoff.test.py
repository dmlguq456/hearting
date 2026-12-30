#!/usr/bin/env python3
"""Replay the owner-pin-handoff case on synthetic temp records (U5 plan 0).

The anonymized projection lives in ``fixtures/u5-pin-handoff-e4c2.json``;
workloads, task prose, paths, session IDs and machine/lease IDs are synthetic.
The captured record shape and handoff relationships are preserved. This module
rebuilds the sealed routes, the R0 ledger, the registry rows, the jobs rows and
the replacement owner's supervisor state under one private temporary root, then
proves the pre-repair refusal chain against unmodified source and the post-repair
expectations (d1-d4) through the public entry points.

Pre-repair proof (source at 2275cf79a):
    U5_EXPECT_PRE_REPAIR=1 python3 utilities/preserved_resource_handoff.test.py \
        PreservedResourceHandoffReplayTest.test_pre_repair_rejection_chain
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))

import artifact_producer as PRODUCER
import dispatch_completion_join as JOIN
import dispatch_contract as DC
import dispatch_owner_input as INPUT
import dispatch_resource_wait as WAIT
import owner_route_binding as OWNER
import resource_run_registry as RR
import resource_resume as RESUME
import route_authority as AUTH
import route_identity as RI
import route_lineage as RL
import route_parent_close as CLOSE
import workflow_state as WS

import fixture_processes


def _load(name, filename, path=None):
    spec = importlib.util.spec_from_file_location(name, path or (HERE / filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


SUP = WAIT.supervisor()
ROUTE = _load("u5_replay_route", "capability-route.py")
RUNNER = _load("u5_replay_runner", "resource-runner.py")
V3532 = _load("u5_v3532_wait", None, HERE / "fixtures" / "resource-v3532" / "dispatch_resource_wait.py")

FIXTURE_PATH = HERE / "fixtures" / "u5-pin-handoff-e4c2.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

OLD_OWNER = "att-45b52ff4a004334049fa5d1fcedbec9745c48d5e1a0e70ba"
OLD_OWNER_SID = "10000061-0000-4000-8000-00000000006f"
S71_SID = "10000082-0000-4000-8000-000000000091"
R1_OWNER = "att-9f4aaab1d16e79cb4f9f47f6a36a8856"
REPLACEMENT = "att-u5e9replacement00000000000000000"
E9_SID = "01a1811a-0000-7000-8000-000000000000"
E9_THREAD = "fixture-thread-e9owner"
VAR_RUN = "fixture-run-0070"
VAR_REMOTE = "fixture-run-0499"
FIX_DIRECT_REMOTE = "fixture-run-0507"
FIX_RUN = "fixture-run-0069"


def _replace(value, pairs):
    if isinstance(value, str):
        for old, new in pairs:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_replace(item, pairs) for item in value]
    if isinstance(value, dict):
        return {key: _replace(item, pairs) for key, item in value.items()}
    return value


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_OPENED = []
_OPEN_HOOK = []


def _record_open(event, args):
    if event == "open" and _OPENED:
        _OPENED[-1].append(os.fsdecode(args[0]) if isinstance(args[0], (str, bytes, os.PathLike))
                           else str(args[0]))


@contextlib.contextmanager
def _read_opens():
    """Paths this process opens inside the block (an audit hook stays for the process)."""
    if not _OPEN_HOOK:
        sys.addaudithook(_record_open)
        _OPEN_HOOK.append(True)
    opened = []
    _OPENED.append(opened)
    try:
        yield opened
    finally:
        _OPENED.pop()


class ReplayProcess:
    """A private payload/owner process owned by one test."""

    def __init__(self, marker):
        self.process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)"],
            start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "U5_REPLAY_MARKER": marker})
        self.identity = None
        for _ in range(200):
            self.identity = RR.proc_identity(self.process.pid)
            if self.identity:
                break
            time.sleep(0.01)

    def stop(self):
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.process.wait(timeout=10)


class PreservedResourceHandoffReplayTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        # TMPDIR (system temporary storage); AGENT_RUNTIME_DIR is NFS and its
        # `.nfs` handles make cleanup fail with EBUSY.
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(self._remove_base)
        self.dispatch = self.base / "dispatch"
        self.jobs = self.dispatch / "jobs.log"
        self.artifacts = self.base / "artifacts"
        self.worktree = self.base / "worktree"
        self.repo = self.base / "repo"
        self.registry = self.base / "registry" / "resource-runs.json"
        self.cycle_base = self.artifacts / "cycle"
        self.routes_dir = self.artifacts / ".runtime" / "routes"
        self.completion = self.dispatch / "completion"
        self.state_root = self.base / "state"
        for path in (self.dispatch, self.artifacts, self.worktree, self.repo,
                     self.registry.parent, self.cycle_base, self.routes_dir,
                     self.completion, self.state_root):
            path.mkdir(parents=True, exist_ok=True)
        self.jobs.write_text("")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("AGENT_")}
        env.update(
            AGENT_HOME=str(ROOT), AGENT_DISPATCH_JOBS=str(self.jobs),
            AGENT_ARTIFACT_ROOT=str(self.artifacts), AGENT_ARTIFACT_CHECKPOINT="off",
            AGENT_RESOURCE_RUN_INDEX=str(self.base / "resource-index.json"),
            XDG_STATE_HOME=str(self.state_root),
            COMPUTE_HOSTS_CONFIG=str(self.base / "no-compute.yaml"),
            CUDA_VISIBLE_DEVICES="",
        )
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.processes = []
        self.owners_patch = mock.patch.object(AUTH, "owns", return_value=False)
        self.owners_patch.start()
        self.addCleanup(self.owners_patch.stop)
        self.addCleanup(fixture_processes.reap, str(self.base))
        self._materialize()

    # ------------------------------------------------------------------ fixture
    def _paths(self):
        return [
            ("{ARTIFACT_ROOT}", str(self.artifacts)),
            ("{CWD}", str(self.worktree)),
            ("{DISPATCH}", str(self.dispatch)),
            ("{RELEASES}", str(self.base / "releases")),
            ("{COMPUTE_RUNS}", str(self.base / "compute-runs")),
            ("/home/example/projects/ProjectA", str(self.repo)),
        ]

    def _remove_base(self):
        import shutil
        for _ in range(20):
            shutil.rmtree(self.base, ignore_errors=True)
            if not self.base.exists():
                return
            time.sleep(0.1)
        shutil.rmtree(self.base, ignore_errors=True)

    def _reap(self):
        for process in self.processes:
            process.stop()

    def _spawn(self, marker):
        process = ReplayProcess(marker)
        self.processes.append(process)
        return process

    def _route(self, name, source=None):
        route = _replace(copy.deepcopy(FIXTURE["routes"][name]), self._paths())
        route["artifact_root"] = str(self.artifacts)
        route["cwd"] = str(self.worktree)
        lct = route.get("launch_compatibility_tuple")
        if isinstance(lct, dict) and isinstance(lct.get("jobs_path"), dict):
            lct["jobs_path"]["path"] = str(self.jobs)
        if source is not None:
            route["source_route_id"] = source["route_id"]
            route["source_route_hash"] = source["route_hash"]
            for key in ("source_route_supersession",):
                edge = route.get(key)
                if isinstance(edge, dict):
                    edge["from_route_id"] = source["route_id"]
                    edge["from_route_hash"] = source["route_hash"]
            for edge in route.get("supersession_edges") or []:
                edge["from_route_id"] = source["route_id"]
                edge["from_route_hash"] = source["route_hash"]
            for row in route.get("reused_nodes") or []:
                if isinstance(row.get("marker_path"), str):
                    row["marker_path"] = row["marker_path"].replace(
                        FIXTURE["routes"]["R0"]["route_id"], source["route_id"])
        digest = RI.route_hash(route)
        route["route_hash"] = digest
        route["route_id"] = RI.route_id_from_hash(digest)
        return route

    def _write_route(self, route):
        path = self.routes_dir / f"{route['route_id']}.json"
        path.write_text(json.dumps(route, sort_keys=True), encoding="utf-8")
        return path

    def _materialize(self):
        old = {name: FIXTURE["routes"][name]["route_id"] for name in ("R0", "R1", "S1", "S2")}
        self.r0 = self._route("R0")
        self.r0_path = self._write_route(self.r0)
        old_to_new = {old["R0"]: self.r0["route_id"]}
        self.r1 = self._route("R1", source=self.r0)
        self.r1_path = self._write_route(self.r1)
        self.s1 = self._route("S1", source=self.r0)
        self.s1_path = self._write_route(self.s1)
        self.s2 = self._route("S2", source=self.r0)
        self.s2_path = self._write_route(self.s2)
        old_to_new.update({old["R1"]: self.r1["route_id"],
                           old["S1"]: self.s1["route_id"],
                           old["S2"]: self.s2["route_id"]})
        id_pairs = []
        for name in ("R0", "R1", "S1", "S2"):
            id_pairs.append((FIXTURE["routes"][name]["route_id"], old_to_new[old[name]]))
            id_pairs.append((FIXTURE["routes"][name]["route_hash"],
                             {"R0": self.r0, "R1": self.r1, "S1": self.s1,
                              "S2": self.s2}[name]["route_hash"]))
        self.id_pairs = id_pairs
        self.old_to_new = old_to_new

        outcome = _replace(copy.deepcopy(FIXTURE["outcome"]["R0"]), self._paths() + id_pairs)
        outcome["route_file"] = str(self.r0_path)
        outcome["cwd"] = str(self.worktree)
        (self.routes_dir / f"{self.r0['route_id']}.outcome.json").write_text(
            json.dumps(outcome, sort_keys=True), encoding="utf-8")
        self.outcome = outcome

        pins = _replace(copy.deepcopy(FIXTURE["pin_changes"]["R0"]), self._paths() + id_pairs)
        (self.routes_dir / f"{self.r0['route_id']}.pin-changes.jsonl").write_text(
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in pins), encoding="utf-8")
        self.pin_changes = pins

        # R0 ledger: the exact close journal, rewritten to the temporary route.
        self.ledger0 = WS.WorkflowLedger(self.r0["route_id"], self.r0["route_hash"], jobs=self.jobs)
        for entry in _replace(copy.deepcopy(FIXTURE["ledger"]["R0"]["journal_close"]),
                              self._paths() + id_pairs):
            self.ledger0._append(entry)
        self.ledger0.state()

        # jobs.log: the two captured rows plus the replacement owner.
        old_row = _replace(FIXTURE["jobs"]["rows"]["old_owner"], self._paths() + id_pairs)
        r1_row = _replace(FIXTURE["jobs"]["rows"]["r1_owner"], self._paths() + id_pairs)
        self.old_owner_row = old_row
        self.r1_owner_row = r1_row
        self.owner_process = self._spawn("u5-replacement-owner")
        self.watcher_process = self._spawn("u5-original-watcher")
        self.payload_process = self._spawn(VAR_RUN)
        self.owner_row = self._replacement_row()
        self.jobs.write_text("\n".join([old_row, r1_row, self.owner_row]) + "\n",
                             encoding="utf-8")

        # registry: the captured rows with live fixture identities.
        rows = _replace(copy.deepcopy(FIXTURE["registry"]["rows"]), self._paths() + id_pairs)
        for run_id, row in rows.items():
            row["route"] = str(self.r0_path)
            row["route_id"] = self.r0["route_id"]
            row["jobs"] = str(self.jobs)
            row["artifact_root"] = str(self.artifacts)
            row["cwd"] = str(self.worktree)
            row["log"] = str(self.artifacts / "logs" / f"{run_id}.log")
            row["sentinel"] = str(self.artifacts / "logs" / f"{run_id}.log.exit")
            row["progress_file"] = str(self.artifacts / "logs" / f"{run_id}.log.progress.json")
            owner = row.get("owner_wait") or {}
            owner["route_id"] = self.r0["route_id"]
            owner["route_hash"] = self.r0["route_hash"]
            owner["jobs"] = str(self.jobs)
            row["owner_wait"] = owner
        var = rows[VAR_RUN]
        var.update({"status": "running", "workflow_state": "RUNNING",
                    "resource_policy": "supervised-owner", "launch_state": "started",
                    "pid": self.payload_process.process.pid,
                    "starttime": self.payload_process.identity["starttime"],
                    "command_hash": self.payload_process.identity["command_hash"],
                    "supervision": RR.proc_identity(self.watcher_process.process.pid),
                    "started_at": time.time() - 60})
        var.pop("process_group", None)
        var.pop("pid_namespace", None)
        for run_id in (FIX_RUN, FIX_RUN + "__a1"):
            rows[run_id]["status"] = "failed"
        self.registry_rows = rows
        self._write_registry()

        # R0 armed watch, bound to the temporary var row.
        armed = _replace(copy.deepcopy(FIXTURE["ledger"]["R0"]["armed_full_run"]),
                         self._paths() + id_pairs)
        armed.update({"route_id": self.r0["route_id"], "route_hash": self.r0["route_hash"],
                      "route_file": str(self.r0_path), "jobs": str(self.jobs),
                      "resource_registry": str(self.registry),
                      "artifact_base": str(self.cycle_base),
                      "successor_cwd": str(self.worktree),
                      "successor_log": str(self.dispatch / "workflow" / self.r0["route_id"]
                                           / "resource" / "verification-start.log")})
        armed["resource_binding"] = WAIT.resource_legacy_body_digest(var)
        armed_path = self.ledger0.root / "armed" / "full-run.json"
        armed_path.parent.mkdir(parents=True, exist_ok=True)
        armed_path.write_text(json.dumps(armed, indent=1, sort_keys=True), encoding="utf-8")
        self.armed = armed
        self.armed_path = armed_path

        # replacement owner input + supervisor state + held lease.
        state_path = self.dispatch / "supervisor-state" / f"{REPLACEMENT}.json"
        JOIN._write_supervisor_state_unlocked(state_path, REPLACEMENT, set(),
                                             phase="running-turn", resource=None)
        self.state_path = state_path
        lease_path = self.dispatch / "supervisor-state" / f"{REPLACEMENT}.lease"
        lease_meta = DC.parse_registry_metadata(self.owner_row.split("\t")[5])
        lease_path.write_bytes(DC._supervisor_lease_payload(lease_meta))
        self.lease_handle = lease_path.open("r+", encoding="utf-8")
        fcntl.flock(self.lease_handle.fileno(), fcntl.LOCK_EX)
        self.addCleanup(self.lease_handle.close)
        meta = DC.parse_registry_metadata(self.owner_row.split("\t")[5])
        target = INPUT._digest({key: meta.get(key, "") for key in
                                ("attempt_id", "harness", "owner_route_id", "owner_route_hash",
                                 "route_id", "route_hash", "parent_sid", "supervisor_lease_nonce")})
        input_path = lease_path.with_suffix(".input.json")
        input_path.write_text(json.dumps({
            "schema_version": 1, "attempt_id": REPLACEMENT, "target": target,
            "thread_id": E9_THREAD, "transport": "session-resume", "accepting": True,
            "generation": "generation-fixture", "requests": [],
        }, sort_keys=True), encoding="utf-8")
        self.input_path = input_path

        # byte snapshots used by d4
        self.snapshot = {
            "registry": self._registry_rows_sha(),
            "armed": _sha(self.armed_path),
            "journal": _sha(self.ledger0.journal_path),
            "state": _sha(self.ledger0.state_path),
        }

    def _registry_rows_sha(self):
        """Row content, canonically: the existing observer recovery may re-serialize
        the registry file (`locked_update`), but it must not change a row."""
        rows = json.loads(self.registry.read_text())["runs"]
        return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _replacement_row(self):
        template = DC.parse_registry_metadata(self.r1_owner_row.split("\t")[5])
        meta = dict(template)
        meta.update({
            "attempt_id": REPLACEMENT, "status": "open", "harness": "claude",
            "worker_type": "owner", "unit": "_kernel/owner", "dispatch_depth": "1",
            "attempt_schema_version": "2", "registered_worker": "1",
            "execution_surface": "registered-headless", "transport": "headless",
            "completion_delivery": "session-resume-supervised",
            "supervisor_lease": "flock-v1",
            "supervisor_lease_nonce": "a" * 64,
            "supervisor_lease_file": str(self.dispatch / "supervisor-state" / f"{REPLACEMENT}.lease"),
            "parent_sid": E9_SID, "owner_route_id": self.r1["route_id"],
            "owner_route_hash": self.r1["route_hash"], "owner_route_file": str(self.r1_path),
            "route_id": self.r1["route_id"], "route_hash": self.r1["route_hash"],
            "route_node": "handoff", "capability": "autopilot-lab",
            "capability_mode": "setup", "intensity": "standard",
            "artifact_root": str(self.artifacts),
            "pid": str(self.owner_process.process.pid),
            "pid_start": self.owner_process.identity["starttime"],
            "failure_class": "", "note": "", "parent_close_settled": "",
            "parent_close_route_id": "", "parent_close_route_hash": "",
        })
        for key in ("parent_close_requested", "parent_close_stop_resources"):
            meta.pop(key, None)
        meta.pop("owner_identity_lineage", None)
        fields = ["2026-10-28T02:00:00.000000Z", "open", str(self.repo), str(self.worktree),
                  "fixture-item-0713",
                  ",".join(f"{key}={value}" for key, value in meta.items())]
        self.owner_meta = meta
        return "\t".join(fields)

    def _write_registry(self):
        self.registry.write_text(json.dumps({"schema_version": 1, "runs": self.registry_rows},
                                            indent=1, sort_keys=True), encoding="utf-8")
        RR.register_registry(self.registry)

    # ------------------------------------------------------------------ helpers
    def _args(self, **overrides):
        value = dict(route_file=str(self.r1_path), jobs=str(self.jobs),
                     route_id=self.r1["route_id"], route_hash=self.r1["route_hash"],
                     parent_attempt_id=REPLACEMENT, node="full-run")
        value.update(overrides)
        return SimpleNamespace(**value)

    def _control(self, pending=False):
        return SimpleNamespace(thread_id=E9_THREAD, pending=lambda: pending)

    def _cycle(self, route=None):
        route = route or self.r0
        return {"cycle_id": "cyc_u5replay0000000000000000000000",
                "route_id": route["route_id"], "route_hash": route["route_hash"],
                "capability": "autopilot-lab", "intensity": "standard"}

    def _wait(self, *, sleep=None, args=None, control=None, path=None, emitted=None):
        emitted = emitted if emitted is not None else []
        args = args or self._args()
        control = control or self._control()
        path = path or self.state_path
        stop = sleep or self._stop_sleep
        self.slept = False

        def _sleep(_seconds):
            self.slept = True
            raise stop
        try:
            value = WAIT.wait(args, path, control, set(), emitted.append, sleep=_sleep)
        except stop:
            value = None
        return value, emitted

    class _StopWait(Exception):
        pass

    _stop_sleep = _StopWait

    def _fake_compute(self, execution, state="quiescent"):
        module = SimpleNamespace(
            ConfigError=type("ConfigError", (Exception,), {}),
            load_config=lambda: {"run_root": str(self.base / "compute-runs"), "hosts": {}},
            execution_record=lambda _config, _run_id: {"state": state, "execution": execution,
                                                       "run_dir": str(self.base / "run")},
            run_snapshot_current=lambda *_args: True,
            validate_compute_outputs=lambda *_args: {"ok": True},
        )
        loader = SimpleNamespace(exec_module=lambda _module: None)
        return [mock.patch("importlib.util.spec_from_file_location",
                           return_value=SimpleNamespace(loader=loader)),
                mock.patch("importlib.util.module_from_spec", return_value=module)]

    def _compute_execution(self, *, route, provenance_route):
        run_id = VAR_REMOTE
        return {
            "kind": "compute-hosts", "run_id": run_id,
            "run_root": str(self.base / "compute-runs"),
            "host": "gpu", "meta_sha256": "m" * 64, "exit_sha256": "e" * 64,
            "receipt_sha256": "r" * 64, "outputs_sha256": "o" * 64,
            "contract_sha256": "c" * 64, "contract": {}, "receipt_state": "finished",
            "identity": {"pid": 9}, "outputs": [], "started_at": 1.0, "ended_at": 2.0,
            # `compute-hosts.execution_record` hands over `provenance.resource`:
            # flat, and its run_id is the registry row, not the compute run.
            "provenance": {
                "run_id": VAR_RUN, "registry": str(self.registry),
                "route_id": provenance_route["route_id"],
                "route_hash": provenance_route["route_hash"],
                "route_file": str(self.r0_path if provenance_route is self.r0 else self.r1_path),
                "node": "full-run", "parent_attempt_id": OLD_OWNER,
                "contract": {"run_id": VAR_RUN, "route_hash": provenance_route["route_hash"],
                             "route_id": provenance_route["route_id"]},
            },
        }

    def _inherit(self):
        """Record the inherited watch through the post-repair public wait path."""
        try:
            value, emitted = self._wait()
        except self._StopWait:
            value, emitted = None, []
        self.assertTrue(any(item.get("type") == "dispatch.supervisor.resource-parked"
                            for item in emitted),
                        "wait must park on the inherited watch")
        return self.ledger1(), emitted

    def ledger1(self):
        return WS.WorkflowLedger(self.r1["route_id"], self.r1["route_hash"], jobs=self.jobs)

    # ---------------------------------------------------------------- the tests
    def test_pre_repair_rejection_chain(self):
        if os.environ.get("U5_EXPECT_PRE_REPAIR") != "1":
            self.skipTest("pre-repair chain runs only with U5_EXPECT_PRE_REPAIR=1")

        # ⓪ the cycle refuses the successor because the never-run siblings look like a fork.
        admission = PRODUCER.cycle_route_admission(self.artifacts, self._cycle(), dict(self.r1))
        self.assertFalse(admission.allow)
        self.assertEqual(admission.reason, "cycle-route-binding-mismatch:lineage-fork")

        # ① the replacement owner has no context: the current ledger has no watch.
        self.assertIsNone(WAIT.context(self._args(), self._control()))

        # ② run-verify has no full-run marker; an identity-bearing marker copy is
        #    refused as not-current without the owner admission journal.
        with self.assertRaises(DC.DispatchContractError) as missing:
            DC.completion_marker_gate(str(self.r1_path), "run-verify", "start", ROOT,
                                      self.jobs, attempt_id=REPLACEMENT)
        self.assertEqual(missing.exception.reason, "completion-marker-missing")
        marker_path = self.completion / self.r1["route_id"] / "full-run.json"
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker = {"schema_version": 2, "node_id": "full-run",
                  "resource_execution_identity": "fixture-identity"}
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        node = next(row for row in self.r1["nodes"] if row["id"] == "full-run")
        currency = DC._resource_stage_marker_current(self.r1, node, marker, marker_path,
                                                     self.jobs)
        self.assertEqual(currency.state, "resource-stage-not-current")

        # ③ the preserved compute run's provenance names R0, so R1 may not adopt it.
        execution = self._compute_execution(route=self.r1, provenance_route=self.r0)
        patches = self._fake_compute(execution)
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaises(SystemExit) as caught:
            RUNNER.adopt_compute_run(self.registry, self._args(), self.r1, self.r1_path,
                                     execution["run_id"])
        refusal = json.loads(caught.exception.resource_message)
        self.assertEqual(refusal["reason"], "resource-compute-route-mismatch")

    def test_d2_pin_handoff_proof_survives_retire_handover_and_cycle_admits_successor(self):
        proof = CLOSE.verified_owner_pin_handoff_close(dict(self.r0), jobs=self.jobs)
        self.assertIsNotNone(proof, "a pin moved by the handed-over seat is handoff authority")
        self.assertEqual(proof["successor"]["route_id"], self.r1["route_id"])
        admission = PRODUCER.cycle_route_admission(self.artifacts, self._cycle(), dict(self.r1))
        self.assertTrue(admission.allow, admission.reason)

    def test_d1_successor_owner_inherits_watch_and_parks(self):
        value, emitted = self._wait()
        parked = [item for item in emitted if item.get("type") == "dispatch.supervisor.resource-parked"]
        self.assertEqual(len(parked), 1, emitted)
        self.assertEqual(parked[0]["resource_count"], 1)
        ledger = self.ledger1()
        inherited = ledger.root / "armed" / "full-run.json"
        self.assertTrue(inherited.is_file())
        self.assertEqual(inherited.read_bytes(), self.armed_path.read_bytes())
        entries = [entry for entry in ledger.journal()
                   if (entry.get("evidence") or {}).get("inherited_watch")]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["evidence"]["inherited_watch"]["source_route_id"],
                         self.r0["route_id"])

    def test_a_file_wait_follows_the_handoff_and_wakes_the_successor_owner_once(self):
        import resource_file_wait as FILE_WAIT
        checkpoint = self.artifacts / "epoch10.pt"
        wait = {**{key: self.registry_rows[VAR_RUN][key] for key in (
                    "route", "route_id", "node", "jobs", "artifact_root", "cwd", "parent_attempt_id", "owner_wait")},
                "run_id": "wait-full-run-1", "resource_policy": FILE_WAIT.POLICY, "status": "running",
                "wait_files": [str(checkpoint)], "producer": None, "started_at": time.time(),
                "wait_until": time.time() + 3600}
        self.registry_rows[wait["run_id"]] = wait
        self._write_registry()
        FILE_WAIT._point(self.ledger0, {**{key: self.armed[key] for key in (
            "node", "resource_registry", "jobs", "route_file", "route_id", "route_hash")},
            "predecessor_kind": "resource", "predecessor_id": wait["run_id"]})
        # The predecessor's close preserved the wait beside the run, as `linked_resources` lists it.
        kept = {"run_id": wait["run_id"], "kind": "resource", "state": "exited", "preserved": True}
        outcome_path = self.routes_dir / f"{self.r0['route_id']}.outcome.json"
        outcome = json.loads(outcome_path.read_text())
        outcome["resources"].append(kept)
        outcome_path.write_text(json.dumps(outcome, sort_keys=True))
        entries = [json.loads(line) for line in self.ledger0.journal_path.read_text().splitlines()]
        for entry in entries:
            evidence = entry.get("evidence") or {}
            if evidence.get("parent_close"):
                evidence["parent_close"]["resources"].append(
                    {**{k: kept[k] for k in ("run_id", "kind")}, "registry": str(self.registry), "row": wait})
            if evidence.get("parent_close_result"):
                evidence["parent_close_result"]["resources"].append(kept)
        self.ledger0.journal_path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))

        # A successor closed before its supervisor ever looked still ends the wait it was handed.
        kept_registry = self.registry.read_text()
        FILE_WAIT.close(self.r1, self.jobs)
        self.assertEqual(json.loads(self.registry.read_text())["runs"][wait["run_id"]]["failure_class"],
                         FILE_WAIT.CANCELLED)
        self.registry.write_text(kept_registry)

        self._inherit()  # the live run's own handoff is unchanged beside it
        rows = lambda: json.loads(self.registry.read_text())["runs"]  # noqa: E731
        self.assertEqual(rows()[wait["run_id"]]["watched_by"]["pid"], os.getpid())
        self.assertTrue((self.ledger1().root / "file-waits" / "wait-full-run-1.json").is_file())
        self.assertFalse((self.ledger1().root / "armed" / "wait-full-run-1.json").exists())
        # The successor owner reads the same route step and registers the same file: still one wait.
        again = SimpleNamespace(files=[str(checkpoint)], node="full-run", producer=None, hours=None,
                                jobs=str(self.jobs), parent_attempt_id=REPLACEMENT)
        # This captured successor resumes at a resource run, which the command itself refuses to name.
        steps = {**self.r1, "nodes": [{**node, "kind": "review-worker"} for node in self.r1["nodes"]]}
        import route_lineage
        lineage = route_lineage.verified_route_lineage(self.r1, observe=True)
        with mock.patch.object(WAIT, "start_binding", return_value={"session_id": E9_THREAD}), \
                mock.patch.object(route_lineage, "verified_route_lineage", return_value=lineage), \
                mock.patch.object(FILE_WAIT, "_compute", return_value=SimpleNamespace(RUN_QUIET_SECONDS=60)):
            repeated = FILE_WAIT.register(again, steps, self.r1_path, self.artifacts / "another-registry.json")
        self.assertEqual((repeated["repeated"], repeated["run_id"]), (True, wait["run_id"]))
        self.assertEqual([row["parent_attempt_id"] for row in rows().values() if FILE_WAIT.is_wait(row)],
                         [wait["parent_attempt_id"]])
        checkpoint.write_bytes(b"weights")
        args = self._args()
        with mock.patch.object(FILE_WAIT, "LOOK_SECONDS", 0):
            prompt = WAIT.wait(args, self.state_path, self._control(), set(), lambda _: None,
                               sleep=lambda _: None)
        self.assertIn("The files you waited for are out.", prompt)
        receipt = JOIN.read_supervisor_phase_state(self.state_path, REPLACEMENT).resource["outbox"]
        self.assertEqual(receipt["receipt"]["route_id"], self.r1["route_id"])
        self.assertTrue(WAIT.acknowledge(self.state_path, REPLACEMENT, receipt["receipt_id"]))
        self.assertTrue(rows()[wait["run_id"]]["told_at"])
        self.assertEqual(self._wait()[0], None)

    def test_d1_finished_run_delivers_receipt_marker_and_run_verify_admission(self):
        self._inherit()
        self._finish_payload_and_deliver()

    def _stall_notices(self, t0, offsets):
        """Run the existing observer pass at each offset; 1 where it raised this owner's notice."""
        import dispatch_supervision as SUPERVISION
        result = []
        for offset in offsets:
            raised = []
            with mock.patch.object(SUPERVISION.time, "time", return_value=t0 + offset), \
                 mock.patch.object(SUPERVISION, "materialize",
                                   side_effect=lambda _jobs, ids, reason: raised.extend(ids) or []):
                SUPERVISION.update_open_attempt_stall_observations(self.jobs)
            result.append(int(REPLACEMENT in raised))
        return result

    def _park_successor_on_the_inherited_run(self):
        """The live replacement owner, parked on the run the proven handoff moved to it."""
        self.owner_meta.update(DC.process_launch_identity(self.owner_process.process.pid))
        fields = self.owner_row.split("\t")
        fields[5] = ",".join(f"{key}={value}" for key, value in self.owner_meta.items())
        self.owner_row = "\t".join(fields)
        self.jobs.write_text("\n".join([self.old_owner_row, self.r1_owner_row, self.owner_row]) + "\n",
                             encoding="utf-8")
        self._inherit()
        JOIN.write_supervisor_state(self.state_path, REPLACEMENT, set(), phase="parked")
        self.assertEqual(self.registry_rows[VAR_RUN]["parent_attempt_id"], OLD_OWNER)

    def test_successor_owner_parked_on_the_inherited_live_run_gets_no_stall_notice(self):
        # RV-PR1592-R2: the replacement owner parks on the live run its predecessor launched
        # and the proven pin handoff moved to its route. The run and owner records keep the
        # predecessor; before the fix the successor read as "no progress" from 601 s on.
        import dispatch_supervision as SUPERVISION
        self._park_successor_on_the_inherited_run()
        t0 = time.time()
        self.assertEqual(self._stall_notices(t0, (0, 601, 1202, 7200)), [0, 0, 0, 0])
        observation = SUPERVISION.update_attempt_stall_observation(
            self.jobs, REPLACEMENT, persist=False, now=t0 + 7200)
        self.assertEqual((observation["state"], observation["reason"]),
                         ("active", "supervised-owner-parked"))
        # Without the proven handoff the same live run and copied watch stay the predecessor's
        # route's: the owner's quiet windows run out as before (R1's foreign-run case).
        outcome = json.loads(self._outcome_path().read_text())
        outcome["summary"] = "cancelled"
        self._outcome_path().write_text(json.dumps(outcome), encoding="utf-8")
        self._assert_identity(self._var_holder())
        (DC.dispatch_state_root(self.jobs) / "watchdog" / f"{REPLACEMENT}.json").unlink()
        self.assertEqual(self._stall_notices(t0, (0, 601, 1202, 7200)), [0, 1, 1, 1])

    def test_a_collection_pass_is_one_snapshot_of_the_stall_and_the_next_pass_sees_the_change(self):
        # RV-PR1592-R5 / E9-CORRECT-SPEED-LEG4-2: a Fleet collection pass memoizes the notice's
        # stall observation, so an outcome cancelled after the first read shows in the next
        # pass. That is the contract (one pass, one snapshot), kept safe because every path that
        # acts on a notice observes outside a pass; a direct call and another thread see it now.
        import dispatch_supervision as SUPERVISION
        from tools.fleet import pass_scope
        self._park_successor_on_the_inherited_run()
        original = self._outcome_path().read_text()
        cancelled = json.loads(original)
        cancelled["summary"] = "cancelled"
        cancelled = json.dumps(cancelled)
        t0 = time.time()
        self._outcome_path().write_text(cancelled, encoding="utf-8")
        self.assertEqual(self._stall_notices(t0, (0, 601)), [0, 1])   # long-quiet stall on record
        self._outcome_path().write_text(original, encoding="utf-8")   # the proven handoff again
        with mock.patch.object(SUPERVISION.time, "time", return_value=t0 + 1202):
            row = SUPERVISION._rows(self.jobs, {REPLACEMENT})[REPLACEMENT]

            def seen():
                return SUPERVISION._stall_observation_for_notice(self.jobs, REPLACEMENT, row)

            def direct():
                return SUPERVISION.update_attempt_stall_observation(
                    self.jobs, REPLACEMENT, persist=False, row=row)

            with pass_scope.collection_pass():
                first = seen()
                self._outcome_path().write_text(cancelled, encoding="utf-8")   # lands after the read
                self.assertEqual((first["state"], first["reason"]), ("active", "supervised-owner-parked"))
                self.assertEqual(seen(), first)                  # the same pass: the same value
                self.assertEqual(seen(), first)
                self.assertEqual(direct()["state"], "stalled")   # a call outside the memo sees it now
                other_thread = []
                worker = threading.Thread(target=lambda: other_thread.append(seen()))
                worker.start()
                worker.join()
                self.assertEqual(other_thread[0]["state"], "stalled")   # the scope is thread-local
            with pass_scope.collection_pass():
                self.assertEqual(seen()["state"], "stalled")     # the next pass reflects the change
            self.assertEqual(seen()["state"], "stalled")         # outside a pass every call observes

    def test_one_observation_pass_reads_the_predecessor_close_journal_once(self):
        # RV-PR1592-R3: the handoff proof answers its intent, result, parent-close entries
        # and workflow state from one read of the predecessor's close journal. It used to
        # open and parse the same file five times on every pass of an inherited run.
        self._park_successor_on_the_inherited_run()
        journal = os.path.realpath(self.ledger0.journal_path)
        with _read_opens() as opened:
            notices = self._stall_notices(time.time(), (0,))
        self.assertEqual(notices, [0])
        self.assertEqual(sum(1 for path in opened if path.endswith("journal.jsonl")
                             and os.path.realpath(path) == journal), 1)

    @contextlib.contextmanager
    def _journal_changed_after_its_read(self, change):
        """Apply ``change`` to the predecessor journal right after the proof has read it.

        ``_rows`` runs after the proof's one journal read and before its state checks.
        """
        real_rows = CLOSE._rows

        def rows_then_change(*args, **kwargs):
            rows = real_rows(*args, **kwargs)
            change(self.ledger0.journal_path)
            return rows

        with mock.patch.object(CLOSE, "_rows", side_effect=rows_then_change):
            yield

    def _journal_changes(self):
        def corrupt(path):
            path.write_text("{broken\n", encoding="utf-8")

        def replace_with_empty(path):
            staged = path.with_name(path.name + ".staged")
            staged.write_bytes(b"")
            os.replace(staged, path)

        def append_running(path):
            del path
            self.ledger0._append({"at": WS.now_iso(), "route_id": self.r0["route_id"],
                                  "route_hash": self.r0["route_hash"], "node": None, "state": None,
                                  "workflow_state": "RUNNING", "evidence": None,
                                  "actor": "workflow-supervisor", "pid": os.getpid()})

        # change, and the state a fresh read of the changed journal gives
        return {"corrupt": (corrupt, ("CREATED", True)),
                "replace-with-empty": (replace_with_empty, ("CREATED", False)),
                "append-running": (append_running, ("RUNNING", False))}

    def test_a_predecessor_journal_changed_after_its_read_proves_no_handoff(self):
        # RV-PR1592-R4: the proof judges one journal read. A journal corrupted, replaced
        # by an empty file, or appended a RUNNING entry after that read was accepted as
        # the read's handoff; reading it again (as before the one-read change) refuses it.
        path = self.ledger0.journal_path
        original = path.read_bytes()
        self.assertIsNotNone(CLOSE.verified_owner_pin_handoff_close(self.r0, jobs=self.jobs))
        for name, (change, fresh) in self._journal_changes().items():
            with self.subTest(name):
                try:
                    with self._journal_changed_after_its_read(change):
                        self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(self.r0, jobs=self.jobs))
                    state = self.ledger0.read_only_state()
                    self.assertEqual((state["workflow_state"], state["journal_unreadable"]), fresh)
                finally:
                    path.write_bytes(original)
        self.assertIsNotNone(CLOSE.verified_owner_pin_handoff_close(self.r0, jobs=self.jobs))

    def test_a_journal_changed_within_each_observation_pass_keeps_the_stall_notice(self):
        # RV-PR1592-R4: the reviewer's alarm replay. Each pass starts from the intact
        # journal and the change lands after the pass's read: the notice must still come.
        for name, (change, _fresh) in self._journal_changes().items():
            with self.subTest(name):
                self.tearDown_and_rebuild()
                self._park_successor_on_the_inherited_run()
                path = self.ledger0.journal_path
                original = path.read_bytes()
                t0 = time.time()
                notices = []
                for offset in (0, 601, 1202, 7200):
                    path.write_bytes(original)
                    with self._journal_changed_after_its_read(change):
                        notices += self._stall_notices(t0, (offset,))
                path.write_bytes(original)
                self.assertEqual(notices, [0, 1, 1, 1])

    def _finish_payload_and_deliver(self):
        """Finish the payload, deliver the receipt, then admit the follow-up start.

        Scope: the run-verify *admission* and the full-run marker gate. No
        run-verify payload is launched here; that is watched in the real run.
        """
        self.payload_process.stop()
        var = self.registry_rows[VAR_RUN]
        Path(var["sentinel"]).parent.mkdir(parents=True, exist_ok=True)
        Path(var["sentinel"]).write_text("0", encoding="utf-8")
        for _ in range(40):
            value, emitted = self._wait()
            if value and "Runtime resource receipt" in value:
                break
            time.sleep(0.05)
        else:
            self.fail("wait did not deliver the resource receipt")
        box = JOIN.read_supervisor_phase_state(self.state_path, REPLACEMENT).resource["outbox"]
        self.assertEqual(box["receipt"]["route_id"], self.r1["route_id"])
        self.assertEqual(box["receipt"]["parent_attempt_id"], REPLACEMENT)
        self.assertEqual(box["receipt"]["state"], "succeeded")
        admitted = SUP.admit_owner_successor_start(
            dict(self.r1), "run-verify", str(self.jobs), REPLACEMENT, E9_THREAD)
        self.assertTrue(admitted)
        marker = self.completion / self.r1["route_id"] / "full-run.json"
        self.assertTrue(marker.is_file())
        stage = self.ledger1().state()["nodes"]["full-run"]
        self.assertEqual(stage["state"], "STAGE_SUCCEEDED")
        self.assertEqual(stage["evidence"]["owner_attempt_id"], REPLACEMENT)
        DC.completion_marker_gate(str(self.r1_path), "run-verify", "start", ROOT,
                                  self.jobs, attempt_id=REPLACEMENT)

    def test_d3_new_start_of_same_payload_is_refused_by_live_inherited_row(self):
        self._inherit()
        var = self.registry_rows[VAR_RUN]
        replacement = {
            "run_id": VAR_RUN + "-new", "cwd": str(self.worktree),
            "log": var["log"], "command": list(var["command"]),
            "route": str(self.r1_path), "node": "full-run", "jobs": str(self.jobs),
            "sentinel": var["sentinel"], "progress_file": var["progress_file"],
            "status": "launching", "parent_attempt_id": REPLACEMENT,
            "owner_wait": dict(self.owner_meta),
            "artifact_root": str(self.artifacts),
        }
        args = SimpleNamespace(jobs=str(self.jobs), node="full-run",
                               run_id=replacement["run_id"])
        blocked = RuntimeError("fixture-launch-blocked")
        with mock.patch.object(RUNNER, "register_registry", side_effect=blocked), \
                mock.patch.object(RUNNER, "start_watch", side_effect=blocked):
            with self.assertRaises(ValueError) as refused:
                RUNNER.start_verified(self.registry, args, self.r1, self.r1_path, replacement)
        self.assertEqual(str(refused.exception), "resource-route-body-conflict")
        self.assertNotIn(replacement["run_id"], json.loads(self.registry.read_text())["runs"])

    def test_d3_route_free_compute_run_is_not_adopted(self):
        execution = self._compute_execution(route=self.r1, provenance_route=self.r1)
        execution["provenance"] = {"run_id": execution["run_id"],
                                   "registry": str(self.registry), "route": None,
                                   "route_id": None, "route_hash": None,
                                   "route_file": None, "node": "full-run",
                                   "attempt_id": None, "parent_attempt_id": None}
        patches = self._fake_compute(execution)
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaises(SystemExit) as caught:
            RUNNER.adopt_compute_run(self.registry, self._args(), self.r1, self.r1_path,
                                     execution["run_id"])
        refusal = json.loads(caught.exception.resource_message)
        self.assertEqual(refusal["reason"], "resource-compute-route-mismatch")
        self.assertEqual(refusal["differences"][0]["field"], "provenance.route_id")

    def test_d3_lineage_compute_run_adopts_only_after_bridge_failed(self):
        # The lineage interpretation binds the preserved run to R1, but only a
        # failed baseline (never the live one) may be adopted.  The full __a1
        # adoption path is covered by resource_runner.test.py (plan 4.5); this
        # replay keeps the decision boundary and the route-free refusal.
        compute_holder = getattr(WAIT, "compute_holder", None)
        self.assertIsNotNone(compute_holder, "dispatch_resource_wait.compute_holder is missing")
        provenance = self._compute_execution(route=self.r1, provenance_route=self.r0)["provenance"]
        holder = compute_holder(provenance, run_id=VAR_REMOTE, jobs=str(self.jobs))
        self.assertIsNotNone(holder)
        self.assertTrue(holder["inherited"])
        self.assertEqual(holder["route_id"], self.r1["route_id"])
        self.assertFalse(compute_holder(
            {"route_id": None, "route_hash": None, "route_file": None, "node": "full-run",
             "run_id": VAR_RUN}, run_id=FIX_DIRECT_REMOTE, jobs=str(self.jobs))["inherited"])
        candidate = self.registry_rows[VAR_RUN]
        self.assertEqual(RR.classify_identity(candidate)[0], "working")
        failed = {**candidate, "status": "failed", "exit_code": 1,
                  "workflow_state": "FAILED_RETRYABLE", "pid": 999999, "starttime": "1",
                  "command_hash": "0" * 64}
        failed.pop("pid_namespace", None)
        failed.pop("process_group", None)
        self.assertEqual(RR.classify_identity(failed)[0], "exited")

    def test_d4_record_bytes_unchanged_through_real_inheritance_replay_and_reentry(self):
        # Snapshot (taken in setUp), then the real write path: an interrupted
        # first inheritance, the wait that finishes it, and a replay.
        self._interrupt_inheritance("after-ready")
        self._wait()
        self._wait()
        self._assert_original_records_unchanged()
        self._assert_inheritance_complete_once()
        legacy = _load("u5_legacy_wait", "dispatch_resource_wait.py",
                       HERE / "fixtures" / "resource-v3532" / "dispatch_resource_wait.py")
        # v3.53.2 read the flat armed record through this exact legacy digest;
        # the old fixture has no boolean helper, so compare the same projection.
        self.assertEqual(legacy.resource_body_digest(self.registry_rows[VAR_RUN]),
                         self.armed["resource_binding"])

    def _assert_original_records_unchanged(self):
        self.assertEqual(self._registry_rows_sha(), self.snapshot["registry"])
        self.assertEqual(_sha(self.armed_path), self.snapshot["armed"])
        self.assertEqual(_sha(self.ledger0.journal_path), self.snapshot["journal"])
        self.assertEqual(_sha(self.ledger0.state_path), self.snapshot["state"])

    class _Boom(Exception):
        pass

    def _interrupt_inheritance(self, boundary):
        """Stop `inherit_resource_watch` right after one of its three writes."""
        holder = WAIT.resource_holder(self.registry_rows[VAR_RUN])
        calls = {"workflow": 0}
        real_set, real_record = WS.WorkflowLedger.set_workflow_state, WS.WorkflowLedger.record

        def set_state(inner, *args, **kwargs):
            calls["workflow"] += 1
            if boundary == "after-file" or (boundary == "after-node" and calls["workflow"] >= 2):
                raise self._Boom(boundary)
            return real_set(inner, *args, **kwargs)

        def record(inner, *args, **kwargs):
            if boundary == "after-ready":
                raise self._Boom(boundary)
            return real_record(inner, *args, **kwargs)
        with mock.patch.object(WS.WorkflowLedger, "set_workflow_state", set_state), \
                mock.patch.object(WS.WorkflowLedger, "record", record):
            with self.assertRaises(self._Boom):
                SUP.inherit_resource_watch(dict(self.r1), self.ledger1(), self.armed, holder)

    def _inherited_journal(self):
        return [entry for entry in self.ledger1().journal()
                if (entry.get("evidence") or {}).get("inherited_watch")]

    def _assert_inheritance_complete_once(self):
        ledger = self.ledger1()
        self.assertEqual((ledger.root / "armed" / "full-run.json").read_bytes(),
                         self.armed_path.read_bytes())
        self.assertEqual(len(self._inherited_journal()), 1)
        state = ledger.state()
        self.assertEqual(state["workflow_state"], "RUNNING")
        self.assertEqual(state["nodes"]["full-run"]["state"], "RUNNING")
        self._assert_original_records_unchanged()

    def test_interrupted_inheritance_is_finished_by_the_next_wait(self):
        for boundary in ("after-file", "after-ready", "after-node"):
            with self.subTest(boundary=boundary):
                self.tearDown_and_rebuild()
                self._interrupt_inheritance(boundary)
                ledger = self.ledger1()
                self.assertTrue((ledger.root / "armed" / "full-run.json").is_file())
                state = ledger.read_only_state()
                if boundary == "after-file":
                    self.assertEqual(state["workflow_state"], "CREATED")
                    self.assertEqual(self._inherited_journal(), [])
                elif boundary == "after-ready":
                    self.assertEqual(state["workflow_state"], "READY")
                    self.assertEqual(self._inherited_journal(), [])
                else:
                    self.assertEqual(state["workflow_state"], "READY")
                    self.assertEqual(len(self._inherited_journal()), 1)
                _value, emitted = self._wait()
                self.assertTrue(any(item.get("type") == "dispatch.supervisor.resource-parked"
                                    for item in emitted), emitted)
                self._assert_inheritance_complete_once()
                self._finish_payload_and_deliver()

    def tearDown_and_rebuild(self):
        """A fresh replay root for one subTest (the first call keeps the setUp root)."""
        if getattr(self, "_rebuilt", False):
            self._reap()
            self.lease_handle.close()
            self._remove_base()
            self.setUp()
        self._rebuilt = True

    def test_inheritance_replay_and_concurrency_write_once(self):
        # Plain replay: nothing is written the second time.
        self._inherit()
        journal = self.ledger1().journal_path.read_bytes()
        self._inherit()
        self.assertEqual(self.ledger1().journal_path.read_bytes(), journal)
        self.assertEqual(len(list((self.ledger1().root / "armed").glob("*.json"))), 1)
        self.assertEqual(len(self._inherited_journal()), 1)
        self.assertFalse(SUP.inherit_resource_watch(
            dict(self.r1), self.ledger1(), self.armed,
            WAIT.resource_holder(self.registry_rows[VAR_RUN])))

    def test_concurrent_first_inheritance_writes_once(self):
        errors = []
        barrier = threading.Barrier(2)

        def worker():
            try:
                barrier.wait(timeout=10)
                self._wait()
            except BaseException as error:  # noqa: BLE001 - recorded and asserted below
                errors.append(repr(error))
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual([thread.is_alive() for thread in threads], [False, False])
        self.assertEqual(errors, [])
        # Fresh reads after the join, not the lists captured before the threads.
        self.assertEqual(len(self._inherited_journal()), 1)
        self.assertEqual(len(list((self.ledger1().root / "armed").glob("*.json"))), 1)
        self._assert_inheritance_complete_once()

    # ----------------------------------------------- identity: one cause each
    def _var_holder(self, **overrides):
        row = self.registry_rows[VAR_RUN]
        values = dict(route_file=row["route"], route_id=row["owner_wait"]["route_id"],
                      route_hash=row["owner_wait"]["route_hash"], node=row["node"],
                      run_id=row["run_id"])
        values.update(overrides)
        return CLOSE.pin_handoff_holder(
            values["route_file"], values["route_id"], values["route_hash"], values["node"],
            values["run_id"], kind=values.get("kind", "resource"), jobs=self.jobs)

    def _assert_transfers(self):
        proven = self._var_holder()
        self.assertTrue(proven["observed"], proven.get("unobserved_reason"))
        self.assertTrue(proven["inherited"])
        self.assertEqual(proven["route_id"], self.r1["route_id"])

    def _assert_identity(self, holder):
        self.assertTrue(holder["observed"], holder.get("unobserved_reason"))
        self.assertFalse(holder["inherited"])
        self.assertEqual(holder["route_id"], self.r0["route_id"])

    def _outcome_path(self):
        return self.routes_dir / f"{self.r0['route_id']}.outcome.json"

    def test_identity_when_the_close_is_not_an_owner_pin_handoff(self):
        self._assert_transfers()
        outcome = json.loads(self._outcome_path().read_text())
        outcome["summary"] = "cancelled"
        self._outcome_path().write_text(json.dumps(outcome), encoding="utf-8")
        self._assert_identity(self._var_holder())

    def test_identity_when_the_outcome_did_not_preserve_the_run(self):
        self._assert_transfers()
        outcome = json.loads(self._outcome_path().read_text())
        outcome["resources"] = [item for item in outcome["resources"]
                                if item.get("run_id") != VAR_RUN]
        self._outcome_path().write_text(json.dumps(outcome), encoding="utf-8")
        self._assert_identity(self._var_holder())

    def test_identity_when_the_old_owner_row_is_still_open(self):
        self._assert_transfers()
        self.assertIsNotNone(CLOSE.verified_owner_pin_handoff_close(dict(self.r0), jobs=self.jobs))
        rewritten = []
        for line in self.jobs.read_text(encoding="utf-8").splitlines():
            fields = line.split("\t")
            if OLD_OWNER in fields[5]:
                fields[1] = "open"
            rewritten.append("\t".join(fields))
        self.jobs.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
        # The close proof itself now fails; only then is the holder an identity.
        self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(dict(self.r0), jobs=self.jobs))
        self._assert_identity(self._var_holder())

    def test_identity_when_the_successor_resumes_another_node(self):
        self._assert_transfers()
        proof = CLOSE.verified_owner_pin_handoff_close(dict(self.r0), jobs=self.jobs)
        self.assertEqual(proof["successor"]["resume_from_node"], "full-run")
        # Same proof, same preserved run: only the asked node differs.
        self._assert_identity(self._var_holder(node="smoke"))

    def test_identity_for_a_sibling_route_that_never_closed(self):
        self._assert_transfers()
        sibling = self._var_holder(route_file=str(self.s1_path), route_id=self.s1["route_id"],
                                   route_hash=self.s1["route_hash"])
        self.assertTrue(sibling["observed"])
        self.assertFalse(sibling["inherited"])
        self.assertEqual(sibling["route_id"], self.s1["route_id"])

    # ----------------------------------- unobserved is not "no transfer"
    def _break(self, kind):
        """Make one read fail; returns a callable that restores it."""
        path = {"route": self.r0_path, "outcome": self._outcome_path(),
                "registry": self.registry}[kind]
        original = path.read_bytes()
        path.write_bytes(b"{ not json")

        def restore():
            path.write_bytes(original)
        return restore

    def test_unreadable_route_outcome_or_registry_is_unobserved_not_identity(self):
        holder = self._var_holder()
        self.assertTrue(holder["inherited"])
        for kind in ("route", "outcome"):
            with self.subTest(kind=kind):
                restore = self._break(kind)
                try:
                    unseen = self._var_holder()
                finally:
                    restore()
                self.assertFalse(unseen["observed"])
                self.assertIn(kind, unseen["unobserved_reason"])
                self.assertFalse(unseen["inherited"])
                self.assertEqual(unseen["origin"]["route_id"], self.r0["route_id"])
        mismatch = self._var_holder(route_hash="sha256:" + "0" * 64)
        self.assertFalse(mismatch["observed"])
        self.assertEqual(mismatch["unobserved_reason"], "route-identity-mismatch")
        # A route that was simply never closed has no outcome: observed identity.
        self.assertTrue(self._var_holder(route_file=str(self.r1_path),
                                         route_id=self.r1["route_id"],
                                         route_hash=self.r1["route_hash"])["observed"])

    def test_a_row_named_by_the_ledger_is_held_even_when_its_holder_cannot_be_read(self):
        # Position is ownership: an inherited watch in this ledger names the row.
        # Without such a watch, an unreadable holder proves nothing and is not held.
        attempts = {REPLACEMENT}
        restore = self._break("outcome")
        try:
            self.assertNotIn(VAR_RUN, [item["run_id"] for item in CLOSE.linked_resources(
                self.r1, self.r1_path, self.jobs, attempts)])
        finally:
            restore()
        self._inherit()
        restore = self._break("outcome")
        try:
            self.assertIn(VAR_RUN, [item["run_id"] for item in CLOSE.linked_resources(
                self.r1, self.r1_path, self.jobs, attempts)])
        finally:
            restore()

    def _new_start_row(self):
        var = self.registry_rows[VAR_RUN]
        return {
            "run_id": VAR_RUN + "-new", "cwd": str(self.worktree),
            "log": var["log"], "command": list(var["command"]),
            "route": str(self.r1_path), "node": "full-run", "jobs": str(self.jobs),
            "sentinel": var["sentinel"], "progress_file": var["progress_file"],
            "status": "launching", "parent_attempt_id": REPLACEMENT,
            "owner_wait": dict(self.owner_meta),
            "artifact_root": str(self.artifacts),
        }

    def _start_new_payload(self, *, registry_readable=True):
        replacement = self._new_start_row()
        args = SimpleNamespace(jobs=str(self.jobs), node="full-run", run_id=replacement["run_id"])
        blocked = RuntimeError("fixture-launch-blocked")
        with mock.patch.object(RUNNER, "register_registry", side_effect=blocked), \
                mock.patch.object(RUNNER, "start_watch", side_effect=blocked):
            with self.assertRaises(ValueError) as refused:
                RUNNER.start_verified(self.registry, args, self.r1, self.r1_path, replacement)
        if registry_readable:
            self.assertNotIn(replacement["run_id"], json.loads(self.registry.read_text())["runs"])
        return str(refused.exception)

    def test_new_start_is_refused_before_inheritance_is_recorded(self):
        # The successor ledger holds no watch yet: the ancestor's live row alone
        # must protect the node.
        self.assertFalse((self.ledger1().root / "armed").exists())
        self.assertEqual(self._start_new_payload(), "resource-route-body-conflict")

    def test_unobserved_history_refuses_new_start_and_keeps_waiting_before_and_after_recording(self):
        for recorded in (False, True):
            for kind in ("route", "outcome", "registry"):
                with self.subTest(recorded=recorded, kind=kind):
                    self.tearDown_and_rebuild()
                    if recorded:
                        self._inherit()
                    restore = self._break(kind)
                    try:
                        before = len(self._inherited_journal())
                        refusal = self._start_new_payload(registry_readable=kind != "registry")
                        if kind != "registry":
                            self.assertEqual(refusal, "resource-reservation-changed")
                        else:
                            # start_verified's own registry read refuses first
                            # (an existing, loud JSON error); it never proceeds.
                            self.assertNotEqual(refusal, "resource-route-body-conflict")
                        value, emitted = self._wait()
                        # Not "nothing to wait for": the loop slept to look again.
                        self.assertIsNone(value)
                        self.assertTrue(self.slept, "wait must look again on the next poll")
                        self.assertEqual(len(self._inherited_journal()), before)
                    finally:
                        restore()
                    # Reads recovered: the same paths continue.
                    self.assertEqual(self._start_new_payload(), "resource-route-body-conflict")
                    _value, emitted = self._wait()
                    self.assertTrue(any(item.get("type") == "dispatch.supervisor.resource-parked"
                                        for item in emitted), emitted)
                    self._assert_inheritance_complete_once()

    def test_unobserved_inheritance_source_waits_instead_of_ending(self):
        # `resource-watch-inheritance-unavailable` takes the same retry path.
        source = self.armed_path.read_bytes()
        self.armed_path.write_text("{ not json", encoding="utf-8")
        try:
            value, emitted = self._wait()
            self.assertIsNone(value)
            self.assertTrue(self.slept)
            self.assertFalse(any(item.get("type") == "dispatch.supervisor.resource-parked"
                                 for item in emitted))
        finally:
            self.armed_path.write_bytes(source)
        _value, emitted = self._wait()
        self.assertTrue(any(item.get("type") == "dispatch.supervisor.resource-parked"
                            for item in emitted), emitted)

    def test_pending_correction_ends_an_unobserved_wait(self):
        restore = self._break("outcome")
        try:
            value, _emitted = self._wait(control=self._control(pending=True))
        finally:
            restore()
        self.assertIn("pending user correction", value)
        self.assertFalse(self.slept)

    # ------------------------------------------ q2/q3 versus q4 (D)
    def test_responsibility_separates_the_past_owner_of_a_route_from_the_current_one(self):
        row = self.registry_rows[VAR_RUN]
        route = {"route_id": self.r1["route_id"], "route_hash": self.r1["route_hash"]}
        common = dict(row=row, route=route, session_id=E9_THREAD, jobs=str(self.jobs))
        self.assertIsNotNone(WAIT.current_responsibility(
            owner_attempt_id=REPLACEMENT, **common))
        # The BLOCKED owner of the same route: a recorded fact, not a live one.
        self.assertIsNone(WAIT.current_responsibility(owner_attempt_id=R1_OWNER, **common))
        self.assertIsNotNone(WAIT.current_responsibility(
            owner_attempt_id=R1_OWNER, historical=True, **common))
        # An attempt bound to no route proves nothing, in either mode.
        self.assertIsNone(WAIT.current_responsibility(
            owner_attempt_id="att-unknown", historical=True, **common))
        # The old owner belongs to R0: its row is not bound to the holder.
        self.assertIsNone(WAIT.current_responsibility(
            owner_attempt_id=OLD_OWNER, historical=True, **common))

    def test_wrong_native_session_is_refused_by_the_effect_paths(self):
        self._inherit()
        armed = self.armed
        row = self.registry_rows[VAR_RUN]
        self.assertTrue(SUP._owner_input_is_current(
            dict(self.r1), armed, row, REPLACEMENT, E9_THREAD))
        self.assertFalse(SUP._owner_input_is_current(
            dict(self.r1), armed, row, REPLACEMENT, "foreign-native"))
        with self.assertRaises(JOIN.JoinContractError) as changed:
            self._wait(control=SimpleNamespace(thread_id="foreign-native", pending=lambda: False))
        self.assertIn("resource-native-session-changed", str(changed.exception))

    def test_legacy_row_without_owner_route_uses_only_the_sealed_route_address(self):
        row = {"route": str(self.r1_path), "node": "full-run", "run_id": "legacy-run",
               "parent_attempt_id": REPLACEMENT, "jobs": str(self.jobs),
               "owner_wait": {"parent_attempt_id": REPLACEMENT, "session_id": E9_THREAD}}
        route = {"route_id": self.r1["route_id"], "route_hash": self.r1["route_hash"]}
        self.assertIsNotNone(WAIT.current_responsibility(
            row, route=route, owner_attempt_id=REPLACEMENT, session_id=E9_THREAD,
            jobs=str(self.jobs)))
        # The sealed file is the only fallback: an unreadable file is not current.
        row["route"] = str(self.routes_dir / "missing.json")
        self.assertIsNone(WAIT.current_responsibility(
            row, route=route, owner_attempt_id=REPLACEMENT, session_id=E9_THREAD,
            jobs=str(self.jobs)))

    def test_context_rejects_a_proven_row_for_an_owner_that_is_not_current(self):
        # The inherited row is a candidate for any caller; a past owner of the
        # same route is refused loudly, not skipped.
        self._inherit()
        with self.assertRaises(JOIN.JoinContractError) as refused:
            WAIT.context(self._args(parent_attempt_id=R1_OWNER), self._control())
        self.assertIn("resource-owner-binding-invalid", str(refused.exception))
        self.assertIsNotNone(WAIT.context(self._args(), self._control()))

    # ------------------------------------------- compute provenance (B)
    def _install_compute_meta(self):
        """The captured var meta, with its real nested provenance, under a real run root."""
        run_root = self.base / "compute-runs"
        directory = run_root / VAR_REMOTE
        directory.mkdir(parents=True)
        meta = _replace(copy.deepcopy(FIXTURE["compute"]["var_meta"]), self._paths() + self.id_pairs)
        meta["provenance"]["resource"]["registry"] = str(self.registry)
        (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        config = self.base / "compute-hosts.yaml"
        config.write_text("schema_version: 1\nrun_root: " + str(run_root) +
                          "\nhosts:\n  gpu:\n    ssh_host: 203.0.113.7\n", encoding="utf-8")
        os.environ["COMPUTE_HOSTS_CONFIG"] = str(config)
        return meta

    def test_captured_nested_compute_meta_is_held_by_the_successor_and_survives_a_second_handoff(self):
        # Integration on the real nested `meta.provenance` shape (no holder mocks).
        meta = self._install_compute_meta()
        self.assertNotIn("route_hash", meta["provenance"])  # nested, not flat
        self._inherit()
        resources = CLOSE.linked_resources(self.r1, self.r1_path, self.jobs, {REPLACEMENT})
        held = {(item["kind"], item["run_id"]) for item in resources}
        self.assertIn(("resource", VAR_RUN), held)
        self.assertIn(("compute", VAR_REMOTE), held)
        # Close R1 by another handoff: both stay in the preserved list.
        r2 = self._route("R1", source=self.r1)
        r2["reason"] = f"owner-pin-handoff:{REPLACEMENT}:codex"
        r2["selection_pins"] = {"contract_version": 1,
                                "owner": {"harness": "codex", "model": None, "effort": None}}
        r2_hash = RI.route_hash(r2)
        r2["route_hash"] = r2_hash
        r2["route_id"] = RI.route_id_from_hash(r2_hash)
        r2_path = self._write_route(r2)
        value = {"route": dict(self.r1), "route_file": str(self.r1_path),
                 "attempts": [REPLACEMENT], "resources": []}
        preserved = [{"run_id": item["run_id"], "kind": item["kind"], "preserved": True,
                      "state": item.get("state") or "working"}
                     for item in CLOSE._resources_for_close(value, self.jobs)]
        self._close_like_capture(r2_path, resources=preserved)
        outcome = json.loads((self.routes_dir / f"{self.r1['route_id']}.outcome.json").read_text())
        kept = {(item["kind"], item["run_id"]) for item in outcome["resources"]}
        self.assertTrue({("resource", VAR_RUN), ("compute", VAR_REMOTE)} <= kept, kept)
        compute_holder = WAIT.compute_holder(meta["provenance"], run_id=VAR_REMOTE,
                                             jobs=str(self.jobs))
        self.assertTrue(compute_holder["observed"], compute_holder)
        self.assertEqual(compute_holder["route_id"], r2["route_id"])
        self.assertEqual(compute_holder["origin"]["route_id"], self.r0["route_id"])
        # Mock-free: the same call with the flat `provenance.resource` form.
        flat = WAIT.compute_holder(meta["provenance"]["resource"], run_id=VAR_REMOTE,
                                   jobs=str(self.jobs))
        self.assertEqual(flat["route_id"], r2["route_id"])
        # The captured file itself was never rewritten.
        self.assertEqual(json.loads((self.base / "compute-runs" / VAR_REMOTE / "meta.json").read_text()), meta)

    def test_closing_a_successor_asks_who_holds_a_run_before_the_registry_lock(self):
        # Each answer reads other routes' files; the lock is what every other task waits for.
        self._install_compute_meta()
        self._inherit()
        inside, asked = [], []
        def probe(actual):
            def call(*args, **kwargs):
                asked.append(actual.__name__)
                with open(str(self.jobs) + ".lock", "a") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        inside.append(actual.__name__)
                return actual(*args, **kwargs)
            return call
        with mock.patch.object(CLOSE, "_owner", return_value=(REPLACEMENT, False)), \
             mock.patch.object(CLOSE, "pin_handoff_holder", probe(CLOSE.pin_handoff_holder)):
            value = CLOSE.request(self.r1, self.r1_path, jobs=self.jobs)
        self.assertIn("pin_handoff_holder", asked)
        self.assertEqual(inside, [])
        self.assertLessEqual({("resource", VAR_RUN), ("compute", VAR_REMOTE)},
                             {(item["kind"], item["run_id"]) for item in value["resources"]})

    # --------------------- compute-hosts settlement by the new owner (C)
    def _compute_shaped_var_row(self):
        """Turn the var row into a finished compute-hosts row *before* any inheritance.

        This edits only fixture records (the originals the product must not
        write); the snapshot used by d4 is refreshed afterwards.
        """
        run_dir = self.base / "compute" / "compute-fixture"
        run_dir.mkdir(parents=True)
        (run_dir / "log").write_text("remote fixture complete\n")
        (run_dir / "exit_code").write_text("0\n")
        var = self.registry_rows[VAR_RUN]
        self.payload_process.stop()
        var.update(status="succeeded", workflow_state="STAGE_SUCCEEDED", exit_code=0,
                   compute_run_id="compute-fixture", log=str(run_dir / "log"),
                   sentinel=str(run_dir / "exit_code"))
        var["execution"] = {
            "kind": "compute-hosts", "run_id": "compute-fixture",
            "run_root": str(self.base / "compute"), "meta_sha256": "m" * 64,
            "exit_sha256": "e" * 64, "receipt_sha256": "r" * 64,
            "outputs_sha256": "o" * 64, "contract_sha256": "c" * 64,
            "provenance": {"route_id": self.r0["route_id"], "route_hash": self.r0["route_hash"]},
        }
        self._write_registry()
        armed = json.loads(self.armed_path.read_text())
        armed["resource_binding"] = WAIT.resource_legacy_body_digest(var)
        self.armed_path.write_text(json.dumps(armed, indent=1, sort_keys=True), encoding="utf-8")
        self.armed = armed
        self.snapshot["registry"] = self._registry_rows_sha()
        self.snapshot["armed"] = _sha(self.armed_path)

    def test_new_owner_settles_an_inherited_compute_hosts_row_and_reentry_reuses_it(self):
        self._compute_shaped_var_row()
        var = self.registry_rows[VAR_RUN]
        out = self.cycle_base
        (out / "run.json").write_bytes(b'{"state":"compute-result"}\n')
        holder = WAIT.resource_holder(var)
        self.assertTrue(holder["inherited"], holder)
        SUP.inherit_resource_watch(dict(self.r1), self.ledger1(), self.armed, holder)
        observed = []

        def quiescent(_row):
            observed.append(True)
            return {"state": "quiescent", "reason": "fixture-remote-empty"}
        with mock.patch.object(RR, "compute_execution_observation", side_effect=quiescent), \
                mock.patch("review_input.preview_request_admission", return_value=None), \
                mock.patch("subprocess.check_output", return_value=str(self.base)):
            self.assertTrue(SUP.admit_owner_successor_start(
                dict(self.r1), "run-verify", str(self.jobs), REPLACEMENT, E9_THREAD))
            marker = self.completion / self.r1["route_id"] / "full-run.json"
            marker_before = marker.read_bytes()
            journal_before = self.ledger1().journal_path.read_bytes()
            ledger = self.ledger1()
            stage = ledger.state()["nodes"]["full-run"]
            self.assertEqual(stage["evidence"]["owner_attempt_id"], REPLACEMENT)
            # The settling owner is the new one; the row still records the old one.
            self.assertEqual(self.registry_rows[VAR_RUN]["parent_attempt_id"], OLD_OWNER)
            snapshot = SUP._owner_settlement_snapshot(dict(self.r1), ledger, self.armed, var)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["owner_attempt_id"], REPLACEMENT)
            node = next(row for row in self.r1["nodes"] if row["id"] == "full-run")
            self.assertIsNone(DC._resource_stage_marker_current(
                dict(self.r1), node, json.loads(marker_before), marker, self.jobs))
            calls = len(observed)
            # Re-entering the same follow-up start reuses the settlement.
            SUP.admit_owner_successor_start(
                dict(self.r1), "run-verify", str(self.jobs), REPLACEMENT, E9_THREAD)
        self.assertEqual(marker.read_bytes(), marker_before)
        self.assertEqual(self.ledger1().journal_path.read_bytes(), journal_before)
        self.assertEqual(len(observed), calls, "re-entry must reuse the settlement, not re-observe")
        self._assert_original_records_unchanged()
        # A holder that cannot be read is never "current": the marker is refused.
        restore = self._break("outcome")
        try:
            node = next(row for row in self.r1["nodes"] if row["id"] == "full-run")
            currency = DC._resource_stage_marker_current(
                dict(self.r1), node, json.loads(marker.read_bytes()), marker, self.jobs)
        finally:
            restore()
        self.assertEqual(currency.state, "resource-stage-not-current")

    def test_two_hop_handoff_keeps_holding(self):
        holder = getattr(CLOSE, "pin_handoff_holder", None)
        self.assertIsNotNone(holder)
        self._inherit()
        r2 = self._route("R1", source=self.r1)
        r2["reason"] = f"owner-pin-handoff:{REPLACEMENT}:codex"
        r2["selection_pins"] = {"contract_version": 1,
                                "owner": {"harness": "codex", "model": None, "effort": None}}
        r2_hash = RI.route_hash(r2)
        r2["route_hash"] = r2_hash
        r2["route_id"] = RI.route_id_from_hash(r2_hash)
        r2_path = self._write_route(r2)
        resources = CLOSE.linked_resources(self.r1, self.r1_path, self.jobs, {REPLACEMENT})
        self.assertIn(VAR_RUN, [item["run_id"] for item in resources])
        self._close_like_capture(r2_path)
        proof = CLOSE.verified_owner_pin_handoff_close(dict(self.r1), jobs=self.jobs)
        self.assertIsNotNone(proof)
        self.assertEqual(proof["successor"]["route_id"], r2["route_id"])
        row = self.registry_rows[VAR_RUN]
        held = holder(row["route"], row["owner_wait"]["route_id"],
                      row["owner_wait"]["route_hash"], row["node"], row["run_id"],
                      jobs=self.jobs)
        self.assertEqual(held["route_id"], r2["route_id"])

    def _close_like_capture(self, successor_path, resources=None):
        """Close R1 with the captured R0 close shape, rewritten to R1 -> R2."""
        intent_template = CLOSE.ledger_intent(self.r0, self.ledger0)
        result_template = CLOSE.settled_result(self.r0, self.ledger0)
        pairs = [(self.r0["route_id"], self.r1["route_id"]),
                 (self.r0["route_hash"], self.r1["route_hash"]),
                 (OLD_OWNER, REPLACEMENT)]
        intent = _replace(copy.deepcopy(intent_template), pairs)
        result = _replace(copy.deepcopy(result_template), pairs)
        intent.update(route_file=str(self.r1_path),
                      at="2026-10-28T03:00:00.000000Z",
                      resources=resources or [{"kind": "resource", "run_id": VAR_RUN,
                                               "preserved": True, "state": "working"}])
        intent["route"]["route_id"] = self.r1["route_id"]
        intent["route"]["route_hash"] = self.r1["route_hash"]
        result.update(route_file=str(self.r1_path), successor_route=str(successor_path),
                      handoff_pins={"owner": {"harness": "codex", "model": None,
                                              "effort": None}},
                      resources=intent["resources"])
        result["owner_attempt_id"] = REPLACEMENT
        ledger1 = self.ledger1()
        ledger1._append({"at": intent["at"], "route_id": self.r1["route_id"],
                         "route_hash": self.r1["route_hash"], "actor": "parent-close",
                         "evidence": {"parent_close": intent}})
        for node in ("full-run", "run-verify", "handoff"):
            ledger1._append({"at": intent["at"], "route_id": self.r1["route_id"],
                             "route_hash": self.r1["route_hash"], "node": node,
                             "state": "CANCELLED", "workflow_state": None,
                             "evidence": {"reason": "cancelled-by-parent"},
                             "actor": "parent-close", "pid": os.getpid()})
        ledger1._append({"at": intent["at"], "route_id": self.r1["route_id"],
                         "route_hash": self.r1["route_hash"], "node": None, "state": None,
                         "workflow_state": "CANCELLED", "evidence": {}, "actor": "parent-close",
                         "pid": os.getpid()})
        ledger1._append({"at": intent["at"], "route_id": self.r1["route_id"],
                         "route_hash": self.r1["route_hash"], "actor": "parent-close",
                         "evidence": {"parent_close_result": result}})
        (self.routes_dir / f"{self.r1['route_id']}.outcome.json").write_text(
            json.dumps(result), encoding="utf-8")
        (self.routes_dir / f"{self.r1['route_id']}.pin-changes.jsonl").write_text(
            json.dumps({"schema": 1, "route_id": self.r1["route_id"],
                        "route_hash": self.r1["route_hash"], "target": "owner",
                        "previous": {"harness": "claude"},
                        "pin": {"harness": "codex", "model": None, "effort": None},
                        "by": {"harness": "claude", "session_id": E9_SID},
                        "at": "2026-10-28T02:59:00Z"}) + "\n", encoding="utf-8")
        lines = self.jobs.read_text(encoding="utf-8").splitlines()
        rewritten = []
        for line in lines:
            fields = line.split("\t")
            metadata = DC.parse_registry_metadata(fields[5])
            if metadata.get("attempt_id") == REPLACEMENT:
                metadata.update(status="done", failure_class="cancelled",
                                parent_close_settled="1",
                                parent_close_route_id=self.r1["route_id"],
                                parent_close_route_hash=self.r1["route_hash"],
                                owner_route_id=self.r1["route_id"],
                                owner_route_hash=self.r1["route_hash"],
                                owner_route_file=str(self.r1_path))
                fields[1] = "done"
                fields[5] = ",".join(f"{key}={value}" for key, value in metadata.items())
            rewritten.append("\t".join(fields))
        self.jobs.write_text("\n".join(rewritten) + "\n", encoding="utf-8")


class PinHandoffHolderLineageTest(unittest.TestCase):
    """Walk and cycle behaviour of `pin_handoff_holder` on synthetic sealed routes.

    The close proof is replaced (mock) so that the chain length and shape are
    free; the real-proof coverage is the replay class above and
    route_parent_close.test.py. Only the walk is under test here.
    """

    RUN = "run-walked"

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.base, ignore_errors=True))

    def _chain(self, length, *, close_last=False):
        routes = []
        for index in range(length):
            route = {"route_id": f"rt-walk{index:04d}", "route_hash": f"sha256:walk{index:04d}"}
            path = self.base / f"{route['route_id']}.json"
            path.write_text(json.dumps(route), encoding="utf-8")
            routes.append((route, path))
        for index, (route, path) in enumerate(routes):
            if index < length - 1 or close_last:
                path.with_suffix(".outcome.json").write_text(json.dumps({
                    "summary": "owner-pin-handoff",
                    "resources": [{"kind": "resource", "run_id": self.RUN, "preserved": True}]}),
                    encoding="utf-8")
        return routes

    def _proof(self, routes, *, loop_to=None):
        by_id = {route["route_id"]: index for index, (route, _path) in enumerate(routes)}

        def proof(sealed, jobs=None):
            index = by_id[sealed["route_id"]]
            target = loop_to if loop_to is not None else index + 1
            if target >= len(routes):
                return None
            successor, path = routes[target]
            return {"successor": {**successor, "resume_from_node": "full-run",
                                  "nodes": [{"id": "full-run"}], "reused_nodes": []},
                    "successor_route": str(path), "owner_attempt_id": f"att-{index}",
                    "route_file": str(routes[index][1]), "resource_records": [],
                    "resources": [{"kind": "resource", "run_id": self.RUN, "preserved": True}]}
        return proof

    def _holder(self, routes, **kwargs):
        route, path = routes[0]
        return CLOSE.pin_handoff_holder(str(path), route["route_id"], route["route_hash"],
                                        "full-run", self.RUN, jobs=None)

    def test_a_long_lineage_ends_at_its_last_route(self):
        routes = self._chain(12)
        with mock.patch.object(CLOSE, "verified_owner_pin_handoff_close", self._proof(routes)):
            holder = self._holder(routes)
        self.assertTrue(holder["observed"], holder["unobserved_reason"])
        self.assertTrue(holder["inherited"])
        self.assertEqual(holder["route_id"], routes[-1][0]["route_id"])
        self.assertEqual(len(holder["chain"]), 11)
        self.assertEqual(holder["origin"]["route_id"], routes[0][0]["route_id"])

    def test_a_cycle_is_an_unobserved_lineage_not_a_holder(self):
        routes = self._chain(3, close_last=True)
        with mock.patch.object(CLOSE, "verified_owner_pin_handoff_close",
                               self._proof(routes, loop_to=0)):
            holder = self._holder(routes)
        self.assertFalse(holder["observed"])
        self.assertEqual(holder["unobserved_reason"], "lineage-cycle")

    def test_an_unexpected_failure_is_unobserved(self):
        routes = self._chain(2)
        with mock.patch.object(CLOSE, "verified_owner_pin_handoff_close",
                               side_effect=KeyError("surprise")):
            holder = self._holder(routes)
        self.assertFalse(holder["observed"])
        self.assertTrue(holder["unobserved_reason"].startswith("holder-unexpected:"))
        self.assertEqual(holder["route_id"], routes[0][0]["route_id"])

    def test_a_route_that_never_closed_has_no_outcome_and_no_transfer(self):
        routes = self._chain(1)
        holder = self._holder(routes)
        self.assertTrue(holder["observed"])
        self.assertFalse(holder["inherited"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
