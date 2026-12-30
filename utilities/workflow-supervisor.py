#!/usr/bin/env python3
"""Portable continuation supervisor for tracked workflows.

One implementation serves every capability (`core/OPERATIONS.md §5.12`). It is a
non-model process: it starts only the successor its sealed route already declares, it
opens no dispatch depth, and it never decides *what* work to do — only whether the
declared next stage may start yet.

Advance requires four independent proofs about the predecessor — exact process
identity, a terminal result, a sentinel or typed terminal handoff, and the declared
output artifacts — and it is claimed exactly once through the filesystem. Anything
missing is a refusal, not an assumption: a process disappearing must never be
read as proof that the stage succeeded.

  workflow-supervisor.py arm     --route R --node N --predecessor-kind resource|registered ...
  workflow-supervisor.py poll    --route R
  workflow-supervisor.py watch   --route R --max 3600
  workflow-supervisor.py gate    --route R --gate G --release|--block [--artifact P]
  workflow-supervisor.py release --route R --gate G --decision proceed|revise|stop
  workflow-supervisor.py await-release --route R --gate G [--max S] [--interval S]
  workflow-supervisor.py status  --route R [--json]
  workflow-supervisor.py complete --route R
  workflow-supervisor.py survey  --artifact-root ROOT [--stale-after-seconds S] [--json]
"""
from __future__ import annotations


import argparse
import functools
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
from hearting_gates import note_same_work_drift

from dispatch_contract import success_note, verdict_pass  # noqa: E402
try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test  # noqa: E402
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child
import workflow_state as WS  # noqa: E402
import resource_run_registry as RR  # noqa: E402
import resource_resume as RESOURCE_RESUME  # noqa: E402
import resource_run_evidence as RUN_EVIDENCE  # noqa: E402
import dispatch_pending_delivery as PENDING  # noqa: E402
import frame_interview as INTERVIEW  # noqa: E402
import human_gate_receipt as HUMAN_GATE  # noqa: E402

ARMED_SCHEMA_VERSION = 1
PREDECESSOR_KINDS = ("resource", "registered")
DEFAULT_POLL_INTERVAL = 5.0
SURVEY_SCHEMA_VERSION = 1
DEFAULT_STALE_AFTER_SECONDS = 86400.0
# Highest risk first. `complete` is not one of the plan's six ranked tiers -- it is the
# positively-proven safe label, so it sorts last, below `unknown`.
RISK_TIER_ORDER = (
    "abandoned", "closure-mismatch", "stale-open", "active-or-owned", "parked",
    "unknown", "complete",
)
RISK_TIER_RANK = {tier: index for index, tier in enumerate(RISK_TIER_ORDER)}


class SupervisorError(ValueError):
    pass


def _load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


_RUNNER = None
_ROUTE = None


def runner():
    """Load `resource-runner.py` (dashed name) for its shared settle/sentinel logic."""
    global _RUNNER
    if _RUNNER is None:
        _RUNNER = _load_module("resource_runner_cli", "utilities/resource-runner.py")
    return _RUNNER


def route_module():
    """Load `capability-route.py` for the shared read-only terminal-gate seam.

    One-way dependency only: this module reaches into `capability-route.py`, which
    must never import anything from `workflow_state`/`workflow-supervisor`/
    `resource-runner` back.
    """
    global _ROUTE
    if _ROUTE is None:
        _ROUTE = _load_module("capability_route_cli", "utilities/capability-route.py")
    return _ROUTE


def load_route(path):
    try:
        route = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SupervisorError(f"route unreadable: {exc}") from exc
    if not isinstance(route, dict) or "route_id" not in route or "nodes" not in route:
        raise SupervisorError("route record is not a compiled capability route")
    return route


def ledger_for(route, jobs=None):
    return WS.WorkflowLedger(route["route_id"], route.get("route_hash", ""), jobs=jobs)


def ledger_metadata(jobs=None, ledger=None):
    root, source = WS.ledger_root_for(jobs)
    selected = None
    if source == "explicit-jobs":
        selected = jobs
    elif source == "AGENT_DISPATCH_JOBS":
        selected = os.environ.get("AGENT_DISPATCH_JOBS")
    return {"workflow_root": str(root),
            "ledger_root": str(ledger.root) if ledger is not None else str(root),
            "ledger_root_source": source,
            "jobs_path": str(Path(selected).expanduser().resolve(strict=True)) if selected else None}


def armed_dir(ledger):
    return ledger.root / "armed"


def read_armed(ledger):
    rows = {}
    directory = armed_dir(ledger)
    if not directory.is_dir():
        return rows
    for path in sorted(directory.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(row, dict) and row.get("node"):
            rows[row["node"]] = row
    return rows


def resource_watch_key(armed):
    return (armed.get("node"), str(Path(armed.get("resource_registry") or "").resolve(strict=False)),
            armed.get("predecessor_id"))


def resource_watch_legacy_path(ledger, record):
    """Pre-lineage additive path, retained as a read-compatible location."""
    identity = ((record.get("resource_operation") or {}).get("operation_id")
                if isinstance(record.get("resource_operation"), dict) else None)
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        identity = hashlib.sha256(json.dumps(
            [record.get("resource_registry"), record.get("predecessor_id")],
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    node_dir = hashlib.sha256(str(record.get("node", "")).encode()).hexdigest()[:24]
    return armed_dir(ledger) / "resource-runs" / node_dir / f"{identity}.json"


def resource_watch_path(ledger, record):
    """Current per-execution slot; the old operation-only path remains readable."""
    operation = record.get("resource_operation")
    operation_id = operation.get("operation_id") if isinstance(operation, dict) else None
    if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{64}", operation_id):
        return resource_watch_legacy_path(ledger, record)
    execution_id = hashlib.sha256(json.dumps(
        [record.get("resource_registry"), record.get("predecessor_id")],
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    node_dir = hashlib.sha256(str(record.get("node", "")).encode()).hexdigest()[:24]
    return armed_dir(ledger) / "resource-runs" / node_dir / f"{operation_id}-{execution_id}.json"


def resource_watch_storage_path(ledger, record):
    """Continue using an existing legacy slot; otherwise choose the run-specific slot."""
    current = resource_watch_path(ledger, record)
    legacy = resource_watch_legacy_path(ledger, record)
    if current.is_file():
        return current
    if legacy.is_file():
        return legacy
    return current


def resource_watch_history_path(ledger, record):
    node_dir = hashlib.sha256(str(record.get("node", "")).encode()).hexdigest()[:24]
    execution_id = hashlib.sha256(json.dumps(
        [record.get("resource_registry"), record.get("predecessor_id")],
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return armed_dir(ledger) / "resource-history" / node_dir / f"{execution_id}.json"


def archive_primary_resource_watch(ledger, record, *, current=True):
    """Copy exact flat-view bytes to the current index or settled-history store."""
    source = armed_dir(ledger) / f"{record.get('node')}.json"
    try:
        if source.is_symlink():
            raise SupervisorError("resource-watch-primary-unsafe")
        raw = source.read_bytes()
        if json.loads(raw.decode("utf-8")) != record:
            raise SupervisorError("resource-watch-primary-changed")
        destination = (resource_watch_storage_path(ledger, record) if current
                       else resource_watch_history_path(ledger, record))
        if destination == source:
            return
        if destination.is_symlink():
            raise SupervisorError("resource-watch-archive-unsafe")
        if destination.exists():
            if destination.read_bytes() != raw:
                raise SupervisorError("resource-watch-archive-conflict")
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            WS._atomic_write(destination, raw.decode("utf-8"))
            if destination.read_bytes() != raw:
                raise SupervisorError("resource-watch-archive-mismatch")
    except SupervisorError:
        raise
    except (OSError, UnicodeError, ValueError) as error:
        raise SupervisorError("resource-watch-archive-failed") from error


def inherit_resource_watch(route, ledger, armed, holder):
    """Copy an ancestor's exact watch bytes into this ledger, once.

    The watch keeps naming the route that recorded it; only its location moves
    to the successor that now holds the run. A replay writes nothing when the
    watch and the READY/RUNNING records are all there, and otherwise finishes
    only the steps an interrupted earlier call left (returns whether this call
    wrote anything).
    """
    if armed.get("predecessor_kind") != "resource" or not holder.get("inherited"):
        raise SupervisorError("resource-watch-inheritance-not-applicable")
    node = armed.get("node")
    origin = holder.get("origin") or {}
    raw = None
    seen_routes = set()
    for address in [origin, *(holder.get("chain") or [])]:
        route_id = (address or {}).get("route_id")
        if not route_id or route_id in seen_routes:
            continue
        seen_routes.add(route_id)
        source = ledger_for({"route_id": route_id, "route_hash": address.get("route_hash")},
                            armed.get("jobs"))
        for path in (armed_dir(source) / f"{node}.json",
                     resource_watch_storage_path(source, armed)):
            try:
                if path.is_symlink():
                    raise SupervisorError("resource-watch-inheritance-unsafe")
                if not path.is_file():
                    continue
                candidate = path.read_bytes()
                if json.loads(candidate.decode("utf-8")) != armed:
                    continue
                raw = candidate
                break
            except SupervisorError:
                raise
            except (OSError, UnicodeError, ValueError):
                continue
        if raw is not None:
            break
    if raw is None:
        raise SupervisorError("resource-watch-inheritance-unavailable")
    wrote = False
    with ledger.lock():
        if resource_continuation_cancelled(route, ledger):
            raise SupervisorError("resource-parent-close-requested")
        present = False
        for watch in read_resource_watches(ledger, node):
            if resource_watch_key(watch) != resource_watch_key(armed):
                continue
            if watch != armed:
                raise SupervisorError("resource-watch-binding-conflict")
            present = True
        if not present:
            primary = read_armed(ledger).get(node)
            target = armed_dir(ledger) / f"{node}.json"
            if primary is not None and primary != armed:
                target = resource_watch_storage_path(ledger, armed)
            target.parent.mkdir(parents=True, exist_ok=True)
            WS._atomic_write(target, raw.decode("utf-8"))
            if target.read_bytes() != raw:
                raise SupervisorError("resource-watch-inheritance-mismatch")
            wrote = True
        # Whether this call wrote the file or an earlier one was interrupted
        # after it, finish only the steps still missing; never move a state that
        # has already progressed, finished, or been cancelled.
        state = ledger.state()
        if state["workflow_state"] == "CREATED":
            ledger.set_workflow_state("READY", evidence={"armed": node}, actor="arm")
            wrote = True
        state = ledger.state()
        watch_sha = hashlib.sha256(raw).hexdigest()
        if state["workflow_state"] in {"READY", "RUNNING"} and node not in state["nodes"] and not any(
                entry.get("node") == node
                and ((entry.get("evidence") or {}).get("inherited_watch") or {}).get(
                    "watch_sha256") == watch_sha
                for entry in ledger.journal()):
            chain = holder.get("chain") or []
            ledger.record(node, "RUNNING", evidence={"armed": True, "inherited_watch": {
                "source_route_id": origin.get("route_id"),
                "source_route_hash": origin.get("route_hash"),
                "source_route_file": origin.get("route_file"),
                "source_owner_attempt_id": (chain[-1] if chain else {}).get("owner_attempt_id"),
                "successor_route": holder.get("route_file"),
                "watch_sha256": watch_sha,
            }}, actor="arm")
            wrote = True
        if ledger.state()["workflow_state"] == "READY":
            ledger.set_workflow_state("RUNNING", evidence={"armed": node}, actor="arm")
            wrote = True
    return wrote


def read_resource_watches(ledger, node=None, *, primary=None):
    """Current legacy primary plus additive per-operation watches, never journal history."""
    rows = []
    seen = {}
    primary = read_armed(ledger) if primary is None else primary
    for row in primary.values():
        if row.get("predecessor_kind") == "resource" and (node is None or row.get("node") == node):
            seen[resource_watch_key(row)] = row
    if not hasattr(ledger, "root"):
        return sorted(seen.values(), key=lambda row: (str(row.get("node")),
            str((row.get("resource_operation") or {}).get("operation_id", "")),
            str(row.get("predecessor_id"))))
    directory = armed_dir(ledger) / "resource-runs"
    if directory.is_dir():
        for path in sorted(directory.glob("**/*.json")):
            if path.is_symlink():
                raise SupervisorError("resource-watch-path-unsafe")
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise SupervisorError("resource-watch-unreadable") from error
            if not isinstance(row, dict) or row.get("predecessor_kind") != "resource":
                raise SupervisorError("resource-watch-invalid")
            if path not in {resource_watch_path(ledger, row), resource_watch_legacy_path(ledger, row)}:
                raise SupervisorError("resource-watch-path-binding-mismatch")
            if node is not None and row.get("node") != node:
                continue
            key = resource_watch_key(row)
            prior = seen.get(key)
            if prior is not None:
                if prior == row:
                    continue
                raise SupervisorError("resource-watch-duplicate-binding")
            seen[key] = row
    rows.extend(seen.values())
    return sorted(rows, key=lambda row: (str(row.get("node")),
        str((row.get("resource_operation") or {}).get("operation_id", "")),
        str(row.get("predecessor_id"))))


def resource_watch_for_run(ledger, node, registry, run_id):
    expected = (node, str(Path(registry).resolve(strict=False)), run_id)
    return next((row for row in read_resource_watches(ledger, node)
                 if resource_watch_key(row) == expected), None)


def current_watches(ledger):
    """All current watches while keeping the public legacy node-key view intact."""
    primary = read_armed(ledger)
    resources = read_resource_watches(ledger, primary=primary)
    rows = [row for row in primary.values()
            if row.get("predecessor_kind") != "resource"]
    rows.extend(resources)
    return sorted(rows, key=lambda row: (str(row.get("node")),
        str(row.get("predecessor_kind")), str(row.get("predecessor_id"))))


def resource_continuation_cancelled(route, ledger):
    """The existing journal owns explicit parent close, including preserved runs."""
    return (ledger.state().get("workflow_state") == "CANCELLED" or any(
        (entry.get("evidence") or {}).get("parent_close")
        for entry in ledger.journal()))


def reattach_resource_watch(route, ledger, armed):
    """Serialize observer recovery; never reserve or release another payload."""
    if armed.get("predecessor_kind") != "resource":
        return None
    import dispatch_resource_wait as OWNER_RESOURCE
    with ledger.lock():
        if resource_continuation_cancelled(route, ledger):
            return None
        if ledger.state().get("workflow_state") == "BLOCKED_HUMAN_GATE":
            return None
        def recover(data):
            row = data.get("runs", {}).get(armed["predecessor_id"])
            if not isinstance(row, dict) or row.get("resource_policy") not in {
                    "verified-resume", "supervised-owner"}:
                return None
            if (row.get("route") != armed.get("route_file") or row.get("node") != armed.get("node")
                    or row.get("jobs") != armed.get("jobs")
                    or row.get("cancel_requested") or row.get("parent_close_requested")):
                return None
            if row.get("resource_policy") == "supervised-owner" and (
                    not OWNER_RESOURCE.resource_binding_matches(armed, row)):
                raise SupervisorError("resource-body-binding-mismatch")
            if row.get("status") != "running" or RR.classify_identity(row)[0] != "working":
                return None
            if RESOURCE_RESUME.supervisor_alive(row.get("supervision")):
                return {"run_id": row["run_id"], "node": armed["node"], "recovered": False,
                        "supervision": row["supervision"], "supervisor_alive": True}
            # A run's PID/start/command never changes on observer recovery.
            # Keep its already observed timeout even after log rotation/noise.
            previous = row.get("supervision") or {}
            resource_identity = f"{row['run_id']}:{row['pid']}:{row['starttime']}:{row['command_hash']}"
            expired = (previous.get("expired") is True and
                       previous.get("expiry_identity", resource_identity) == resource_identity)
            expired = expired or resource_watch_expired(ledger, armed, row)
            _watch, identity = runner().start_watch(armed["route_file"], armed["jobs"],
                row["cwd"], ledger.root / "resource")
            row["supervision"] = {**identity, "recovered": True, "expired": expired,
                                  "expiry_identity": resource_identity}
            return {"run_id": row["run_id"], "node": armed["node"], "recovered": True,
                    "supervision": row["supervision"], "supervisor_alive": True}
        return runner().locked_update(armed["resource_registry"], recover)


def resource_watch_expired(ledger, armed, row):
    """Recognize the old observer's existing timeout receipt, never a human stop."""
    identity = f"{row['run_id']}:{row.get('pid')}:{row.get('starttime')}:None"
    try:
        with (ledger.root / "resource/watch.log").open("r", encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    receipt = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(receipt, dict) or not isinstance(receipt.get("results"), list):
                    continue
                if (receipt.get("route_id") == ledger.route_id and receipt.get("timeout") is True
                        and any(isinstance(result, dict) and result.get("node") == armed["node"]
                            and isinstance(result.get("evidence"), dict)
                            and result["evidence"].get("identity") == identity
                            and result["evidence"].get("liveness") == "working"
                            for result in receipt["results"])):
                    return True
    except OSError:
        return False
    return False


def recover_resource_watches(route, jobs):
    ledger = ledger_for(route, jobs)
    # Normal owner start still has earlier work to resume when an inherited
    # resource sits behind the continuation boundary.
    return [result for armed in read_resource_watches(ledger)
            if (armed.get("route_id") == route["route_id"]
                or route.get("resume_from_node") == armed.get("node"))
            if (result := reattach_resource_watch(route, ledger, armed)) is not None]


def resume_recovered_resource_owner(route, ledger):
    """Publish proven resource success; only the claiming parent carrier resumes it."""
    import dispatch_owner_input as INPUT
    import dispatch_supervision as SUPERVISION
    pending = []
    with ledger.lock():
        if resource_continuation_cancelled(route, ledger) or route.get("human_gates"):
            return pending
        for armed in read_resource_watches(ledger):
            node = armed["node"]
            if (armed.get("predecessor_kind") != "resource" or not armed.get("successor_external")
                    or ledger.state().get("nodes", {}).get(node, {}).get("state") != "STAGE_SUCCEEDED"):
                continue
            try:
                row = json.loads(Path(armed["resource_registry"]).read_text())["runs"][armed["predecessor_id"]]
                if (row.get("resource_policy") != "supervised-owner"
                        or not (row.get("supervision") or {}).get("expired")
                        or row.get("cancel_requested") or row.get("parent_close_requested")):
                    continue
                owner = (row.get("owner_wait") or {}).get("parent_attempt_id")
                target, _ = INPUT._target(armed["jobs"], owner)
                if (target.metadata.get("parent_close_requested") == "1"
                        or INPUT.route_authority.answerable_owner_end(target.status, target.metadata) != "BLOCKED"
                        or INPUT.route_authority.owner_result_format_only_end(target.status, target.metadata)):
                    continue
                if INPUT.supervisor_lease_is_held(armed["jobs"], target.metadata):
                    pending.append({"node": node, "action": "wait-owner-resume", "reason": "owner-lease-held"})
                    continue
                evidence = resource_evidence(armed)
                stage = ledger.state()["nodes"][node].get("evidence") or {}
                if (not evidence.get("succeeded") or evidence.get("liveness") != "exited"
                        or stage.get("resource_sha256") != RESOURCE_RESUME.row_digest(row)):
                    continue
                request = "resource-" + hashlib.sha256(
                    (route["route_hash"] + node + evidence["identity"]).encode()).hexdigest()[:32]
                if any(item["id"] != request for item in INPUT.retained(armed["jobs"], owner)):
                    # A person's pending correction still owns what happens next.
                    continue
                submitted = INPUT.submit(armed["jobs"], owner,
                    f"The recovered resource watch proved {node} completed successfully for run {row['run_id']}. "
                    "Continue the same sealed route from its resource completion marker and pending successors. "
                    "Preserve this run; do not launch its payload again.", request_id=request, runtime_notice=True)
                if submitted.get("retained"):
                    # No parent SID injection or second resume scheduler here.
                    # The existing carrier claims this notice and owns continuation.
                    SUPERVISION.materialize(Path(armed["jobs"]), {owner},
                        reason=SUPERVISION.ANSWER_AWAITING_PARENT)
            except (OSError, ValueError, KeyError) as error:
                # The owner may release its lease immediately after row closure,
                # or its existing delivery surface may be transiently unavailable.
                pending.append({"node": node, "action": "wait-owner-resume", "reason": str(error)})
    return pending


# --------------------------------------------------------------------------------
# predecessor evidence
# --------------------------------------------------------------------------------

def _host_terminal_evidence(armed, row):
    """Reuse the exact host controller's observation, never a foreign PID absence.

    The existing journal records the observing PID and the complete resource row
    digest. This also reads pre-marker RUNNING/awaiting-next-resource observations;
    neither a derived state cache nor an owner's completion wording is authority.
    """
    import dispatch_resource_wait as OWNER_RESOURCE
    import route_identity
    try:
        owner = row.get("owner_wait") or {}
        controller = row.get("launch_controller") or {}
        boot = RR.boot_identity()
        if (row.get("resource_policy") != "supervised-owner"
                or owner.get("launch_scope") != "codex-owner-controller"
                or row.get("launch_state") != "started"
                or row.get("status") != "succeeded" or row.get("exit_code") != 0
                or row.get("failure_class") is not None or not row.get("parent_attempt_id")
                or row.get("cancel_requested") or row.get("parent_close_requested")
                or not row.get("ended_at") or not row.get("pid_namespace")
                or row.get("process_group") != row.get("pid")
                or controller.get("pid_namespace") != row["pid_namespace"]
                or not all(controller.get(key) for key in RR.IDENTITY_KEYS)
                or not all(row.get(key) for key in RR.IDENTITY_KEYS)
                or not boot or any(row.get(key) != value or controller.get(key) != value
                                   for key, value in boot.items())
                or row.get("run_id") != armed.get("predecessor_id")
                or row.get("route") != armed.get("route_file")
                or row.get("node") != armed.get("node") or row.get("jobs") != armed.get("jobs")
                or owner.get("parent_attempt_id") != row.get("parent_attempt_id")
                or not owner.get("session_id")
                or not OWNER_RESOURCE.resource_binding_matches(armed, row)
                or runner().read_sentinel(row.get("sentinel")) != 0):
            return None
        sentinel = Path(row["sentinel"])
        if sentinel.is_symlink() or not sentinel.is_file():
            return None
        sentinel_mtime = sentinel.stat().st_mtime
        route = load_route(armed["route_file"])
        if (route.get("route_id") != armed.get("route_id")
                or route.get("route_hash") != armed.get("route_hash")
                or route_identity.route_hash(route) != route.get("route_hash")
                or owner.get("route_id") != route["route_id"]
                or owner.get("route_hash") != route["route_hash"]
                or owner.get("jobs") != armed["jobs"]
                or WS.route_node(route, armed["node"]) is None):
            return None
        ledger = ledger_for(route, armed["jobs"])
        if (any(Path(path).is_symlink() for path in (armed["route_file"], armed["resource_registry"],
                                                    ledger.journal_path, armed_dir(ledger) / f"{armed['node']}.json"))
                or not ledger.journal_path.is_file()
                or armed not in read_resource_watches(ledger, armed["node"])):
            return None
        # A torn/unreadable journal is unknown, including any unread cancellation.
        raw = ledger.journal_path.read_bytes()
        if not raw.endswith(b"\n"):
            return None
        entries = [RR.strict_json_loads(line) for line in raw.splitlines() if line.strip()]
        if any(not isinstance(entry, dict) or (entry.get("evidence") or {}).get("parent_close")
               or entry.get("workflow_state") == "CANCELLED" for entry in entries):
            return None
        identity = f"{row['run_id']}:{row['pid']}:{row['starttime']}:{row['exit_code']}"
        expected = {"terminal": True, "succeeded": True, "identity": identity,
                    "liveness": "exited", "quiescent": True, "exit_code": 0,
                    "sentinel": row.get("sentinel"), "sentinel_present": True,
                    "ended_at": row["ended_at"], "failure_class": None,
                    "never_started": False, "reason": "process-absent", "log": row.get("log"),
                    "parent_attempt_id": row.get("parent_attempt_id"),
                    "resource_sha256": RESOURCE_RESUME.row_digest(row)}
        for entry in reversed(entries):
            evidence = entry.get("evidence") or {}
            operation_result = evidence.get("resource_operation_result")
            if (entry.get("actor") == "resource-operation-settlement"
                    and isinstance(operation_result, dict)
                    and operation_result.get("run_id") == row["run_id"]):
                operation = row.get("resource_operation") or {}
                result_tuple = {"run_id": row["run_id"],
                    "operation_id": operation.get("operation_id"),
                    "resource_sha256": expected["resource_sha256"],
                    "identity": identity, "exit_code": 0, "succeeded": True,
                    "quiescent": True}
                if (not operation or operation_result.get("resource_watch") != armed
                        or any(type(operation_result.get(key)) is not type(value)
                               or operation_result.get(key) != value
                               for key, value in result_tuple.items())):
                    return None
                # Historical abbreviated results cannot supply missing host facts.
                evidence = operation_result.get("terminal_observation") or {}
                producer_matches = True
            elif entry.get("node") == armed["node"]:
                # Successor and completion-controller records consume observations;
                # they do not replace either host producer (or a sibling run).
                if entry.get("actor") != "poll":
                    continue
                producer_matches = evidence.get("awaiting_next_resource") is True
                if entry.get("state") not in {"RUNNING", "STAGE_SUCCEEDED"}:
                    return None
            else:
                continue
            if (entry.get("route_id") != route["route_id"]
                    or entry.get("route_hash") != route["route_hash"]
                    or any(type(evidence.get(key)) is not type(value) or evidence.get(key) != value
                           for key, value in expected.items())):
                return None
            observer = next((item for item in (controller, row.get("supervision") or {})
                             if item.get("pid") == entry.get("pid")
                             and all(item.get(key) for key in RR.IDENTITY_KEYS)
                             and all(item.get(key) == value for key, value in boot.items())), None)
            if not producer_matches or observer is None:
                continue
            observed_at = datetime.fromisoformat(entry["at"].replace("Z", "+00:00")).timestamp()
            armed_at = datetime.fromisoformat(armed["armed_at"].replace("Z", "+00:00")).timestamp()
            if (not armed_at <= observed_at or sentinel_mtime > observed_at
                    or not armed_at <= row["ended_at"] <= observed_at
                    or ("started_at" in row and not row["started_at"] <= row["ended_at"])):
                return None
            return {**expected, "host_observation": {"at": entry["at"], "pid": entry["pid"]}}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def resource_evidence(armed, *, compute_observation=None):
    """Terminal evidence for a detached resource child, settled if it is gone."""
    import dispatch_resource_wait as OWNER_RESOURCE
    registry = Path(armed["resource_registry"])
    run_id = armed["predecessor_id"]
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
        row = (data.get("runs") or {}).get(run_id)
    except (OSError, ValueError) as exc:
        return {"terminal": False, "reason": f"resource-registry-unreadable:{exc}"}
    if not isinstance(row, dict):
        return {"terminal": False, "reason": "resource-run-absent"}
    execution = row.get("execution")
    if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
        if (row.get("resource_policy") != "supervised-owner"
                or row.get("route") != armed.get("route_file")
                or row.get("node") != armed.get("node")
                or row.get("jobs") != armed.get("jobs")
                or row.get("compute_run_id") != execution.get("run_id")
                or row.get("sentinel") != str(Path(execution.get("run_root", ""))
                                                / str(execution.get("run_id", "")) / "exit_code")
                or row.get("log") != str(Path(execution.get("run_root", ""))
                                           / str(execution.get("run_id", "")) / "log")
                or (execution.get("provenance") or {}).get("route_id") != armed.get("route_id")
                or (execution.get("provenance") or {}).get("route_hash") != armed.get("route_hash")
                or row.get("status") not in ("succeeded", "failed")
                or not OWNER_RESOURCE.resource_binding_matches(armed, row)):
            return {"terminal": False, "reason": "compute-resource-binding-mismatch"}
        observation = compute_observation or RR.compute_execution_observation(row)
        identity = RR.compute_execution_identity(row)
        if observation.get("state") != "quiescent" or not identity:
            return {"terminal": False, "reason": observation.get("reason", "compute-run-observation-unavailable"),
                    "liveness": observation.get("state"), "identity": identity}
        return {"terminal": True, "succeeded": row.get("status") == "succeeded",
                "identity": identity, "liveness": "exited", "quiescent": True,
                "exit_code": row.get("exit_code"), "sentinel": row.get("sentinel"),
                "sentinel_present": bool(row.get("sentinel")) and Path(str(row["sentinel"])).is_file(),
                "ended_at": row.get("ended_at"), "failure_class": row.get("failure_class"),
                "never_started": False, "reason": "compute-hosts-process-group-empty",
                "log": row.get("log"), "parent_attempt_id": row.get("parent_attempt_id"),
                "resource_sha256": RESOURCE_RESUME.row_digest(row),
                "execution_observation": observation}
    resume = row.get("resource_policy") in {"verified-resume", "supervised-owner"}
    if resume and (row.get("route") != armed.get("route_file") or row.get("node") != armed.get("node")
                   or row.get("jobs") != armed.get("jobs")):
        return {"terminal": False, "reason": "resource-binding-mismatch"}
    if row.get("resource_policy") == "supervised-owner":
        if not OWNER_RESOURCE.resource_binding_matches(armed, row):
            return {"terminal": False, "reason": "resource-body-binding-mismatch"}
    if resume and row.get("status") == "launching":
        return {"terminal": False, "reason": "resource-launching"}
    if (row.get("resource_policy") == "supervised-owner" and row.get("status") != "failed"
            and RR.classify_identity(row) == ("stale", None, "process-namespace-mismatch")):
        recorded = _host_terminal_evidence(armed, row)
        if recorded is not None:
            return recorded
        # This reader cannot settle a host process or contradict its controller.
        return {"terminal": False, "liveness": "stale", "quiescent": None,
                "reason": "resource-host-observation-unavailable"}
    try:
        row, _settled = runner().settle(registry, run_id, row)
    except ValueError as exc:
        if str(exc) == "unknown run id":
            return {"terminal": False, "reason": "resource-run-absent"}
        if str(exc) != "resource-reservation-changed":
            raise
        # Another writer changed the row between this read and the settle. That is
        # an observation race, not a resource result: report the row as not settled
        # yet, bound to the row as it now is, and let the next look read it again.
        try:
            current = (json.loads(registry.read_text(encoding="utf-8")).get("runs") or {}).get(run_id)
        except (OSError, ValueError, AttributeError):
            current = None
        return {"terminal": False, "reason": "resource-reservation-changed",
                "resource_sha256": (RESOURCE_RESUME.row_digest(current)
                                    if isinstance(current, dict) else None)}
    liveness, _current, reason = RR.classify_identity(row)
    identity = f"{run_id}:{row.get('pid')}:{row.get('starttime')}:{row.get('exit_code')}"
    if liveness == "working":
        return {"terminal": False, "reason": "resource-still-running", "liveness": liveness,
                "identity": identity}
    if liveness == "reaping":
        return {"terminal": False, "reason": reason, "liveness": liveness,
                "identity": identity}
    status = row.get("status")
    if status not in ("succeeded", "failed"):
        # Gone but unsettled means the observation could not be persisted; refuse.
        return {"terminal": False, "reason": f"resource-unsettled:{status}", "liveness": liveness,
                "identity": identity}
    quiescent = (RR.resource_process_group_quiescent(row)
                 if row.get("resource_policy") == "supervised-owner" and liveness == "exited"
                 else None)
    return {
        "terminal": True,
        "succeeded": status == "succeeded",
        "identity": identity,
        "liveness": liveness,
        "quiescent": quiescent,
        "exit_code": row.get("exit_code"),
        "sentinel": row.get("sentinel"),
        "sentinel_present": bool(row.get("sentinel")) and Path(str(row["sentinel"])).is_file(),
        "ended_at": row.get("ended_at"),
        "failure_class": row.get("failure_class"),
        "never_started": RR.resource_never_started(row),
        "reason": reason,
        "log": row.get("log"),
        "parent_attempt_id": row.get("parent_attempt_id"),
        "resource_sha256": RESOURCE_RESUME.row_digest(row),
    }


def resource_recorded_evidence(armed):
    """Read terminal intent history without observing or settling a host process."""
    import dispatch_resource_wait as OWNER_RESOURCE
    registry = Path(armed["resource_registry"])
    run_id = armed["predecessor_id"]
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
        row = (data.get("runs") or {}).get(run_id)
    except (OSError, ValueError) as exc:
        return {"terminal": False, "reason": f"resource-registry-unreadable:{exc}"}
    if not isinstance(row, dict):
        return {"terminal": False, "reason": "resource-run-absent"}
    execution = row.get("execution")
    if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
        return {"terminal": False, "reason": "compute-resource-observation-required"}
    resume = row.get("resource_policy") in {"verified-resume", "supervised-owner"}
    if (resume and (row.get("route") != armed.get("route_file")
                    or row.get("node") != armed.get("node")
                    or row.get("jobs") != armed.get("jobs"))):
        return {"terminal": False, "reason": "resource-binding-mismatch"}
    if (row.get("resource_policy") == "supervised-owner"
            and not OWNER_RESOURCE.resource_binding_matches(armed, row)):
        return {"terminal": False, "reason": "resource-body-binding-mismatch"}

    identity_present = any(row.get(key) is not None for key in RR.IDENTITY_KEYS)
    # resource_never_started may classify an identity-bearing row. Intent arm
    # accepts only the identity-free recorded form and never probes that path.
    never_started = not identity_present and RR.resource_never_started(row)
    sentinel_code = runner().read_sentinel(row.get("sentinel"))
    status = row.get("status")
    recorded_exit = (
        status in {"succeeded", "failed"}
        and row.get("exit_code") is not None
        and sentinel_code == row.get("exit_code")
        and not (status == "failed" and sentinel_code == 0)
        and not (status == "succeeded" and sentinel_code != 0)
        and row.get("launch_state") not in {"queued", "claimed"}
    )
    settled_cancel = (
        row.get("cancel_requested") is True
        and status == "failed"
        and row.get("ended_at") is not None
        and not row.get("parent_close_requested")
        and row.get("launch_state") not in {"queued", "claimed", "launching"}
    )
    if not (never_started or recorded_exit or settled_cancel):
        return {"terminal": False, "reason": "resource-recorded-nonterminal"}

    return {
        "terminal": True,
        "succeeded": status == "succeeded",
        "identity": f"{run_id}:{row.get('pid')}:{row.get('starttime')}:{row.get('exit_code')}",
        "liveness": None,
        "quiescent": None,
        "exit_code": row.get("exit_code"),
        "sentinel": row.get("sentinel"),
        "sentinel_present": bool(row.get("sentinel")) and Path(str(row["sentinel"])).is_file(),
        "ended_at": row.get("ended_at"),
        "failure_class": row.get("failure_class"),
        "never_started": never_started,
        "reason": "recorded-terminal-host-unobserved",
        "log": row.get("log"),
        "parent_attempt_id": row.get("parent_attempt_id"),
        "resource_sha256": RESOURCE_RESUME.row_digest(row),
    }


def _registry_rows(jobs_path):
    try:
        raw = Path(jobs_path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise SupervisorError(f"jobs registry unreadable: {exc}") from exc
    return [row for row in map(_registry_row, raw.splitlines()) if row is not None]


def _registry_row(line):
    """One registry line as a row, or None."""
    fields = line.split("\t")
    if len(fields) != 6:
        return None
    metadata = dict(part.split("=", 1) for part in fields[5].split(",") if "=" in part)
    return {"time": fields[0], "status": fields[1], "repo": fields[2],
            "worktree": fields[3], "slug": fields[4], "meta": metadata}


def registered_evidence(armed):
    """Terminal evidence for a registered headless attempt."""
    attempt_id = armed["predecessor_id"]
    try:
        rows = _registry_rows(armed["jobs"])
    except SupervisorError as exc:
        return {"terminal": False, "reason": str(exc)}
    matches = [row for row in rows if row["meta"].get("attempt_id") == attempt_id]
    if not matches:
        return {"terminal": False, "reason": "attempt-row-absent"}
    row = matches[-1]
    meta = row["meta"]
    identity = f"{attempt_id}:{meta.get('pid')}:{meta.get('pid_start')}:{row['status']}"
    if row["status"] != "done":
        return {"terminal": False, "reason": f"attempt-open:{row['status']}",
                "identity": identity}
    note = meta.get("note") or ""
    failure_class = meta.get("failure_class") or ""
    # SUCCESS_NOTES gained `completed-subsession` (SD-130), so a slice row can
    # now satisfy an armed stage's terminal evidence. That is not an authority
    # grant: arming names an exact attempt id, so a slice only counts where a
    # supervisor was armed on that slice deliberately.
    # 6번: `success_note`/`verdict_pass` fold in a marker-bound deferred row
    # (note=completed-marker, failure_class stays infrastructure) as success;
    # `note == "completed"` and the bare empty-class allowance are this
    # consumer's own extra literals, kept exactly as before.
    succeeded = (
        (success_note(meta) or note == "completed")
        and (verdict_pass(meta) or failure_class == "")
    )
    # A live exact PID after a terminal row is draining, not quiescent: the successor
    # must not start while the predecessor's process group still holds resources.
    quiescent = True
    pid, pid_start = meta.get("pid"), meta.get("pid_start")
    if pid and pid_start:
        current = RR.proc_identity(pid)
        if current and str(current["starttime"]) == str(pid_start):
            quiescent = False
    return {
        "terminal": True,
        "succeeded": succeeded,
        "quiescent": quiescent,
        "identity": identity,
        "note": note,
        "failure_class": failure_class,
        "reason": "attempt-terminal",
    }


def artifact_evidence(armed):
    """Declared outputs must actually exist before a successor may consume them.

    Only concrete declared names are checked. A glob (`logs/**`) and an abstract
    handoff name are deliberately not invented into paths — an unverifiable check that
    silently passes is worse than a recorded `checked: false`.
    """
    base = armed.get("artifact_base")
    import resource_run_evidence as RUN_EVIDENCE
    concrete = RUN_EVIDENCE.outputs(armed)
    if not base:
        return {"checked": False, "reason": "no-artifact-base", "missing": []}
    if not concrete:
        return {"checked": False, "reason": "no-concrete-declared-output", "missing": []}
    missing = [name for name in concrete if not (Path(base) / name).exists()]
    return {"checked": True, "missing": missing, "reason": "artifacts-present" if not missing
            else "declared-artifact-missing"}


# --------------------------------------------------------------------------------
# completion markers
# --------------------------------------------------------------------------------

def terminal_gate_state(route, jobs=None):
    """Report, per terminal node, whether its completion gate is actually proven.

    Delegates to the shared `capability-route.py` seam so `status`/`complete` here and
    `close`'s outcome sidecar always agree on gate truth from the same evidence.
    """
    return route_module().terminal_gate_observation(route, jobs=jobs)


# --------------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------------

def cancelled_mutation(route, ledger):
    import route_parent_close
    if route_parent_close.ledger_intent(route, ledger):
        print(json.dumps({"state": "cancelled", "reason": "cancelled-by-parent",
                          "route_id": route["route_id"]}, sort_keys=True))
        return True
    return False


def cmd_arm(args):
    route = load_route(args.route)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    with ledger.lock():
        if cancelled_mutation(route, ledger):
            return 0
    node = WS.route_node(route, args.node)
    if node is None:
        raise SupervisorError(f"unknown route node: {args.node}")
    continuation = node.get("continuation")
    if not isinstance(continuation, dict):
        raise SupervisorError(
            f"node {args.node} is terminal or declares no continuation; nothing to supervise"
        )
    kind = continuation["kind"]
    if kind not in ("supervised", "monitor"):
        raise SupervisorError(
            f"node {args.node} declares continuation {kind}; a supervisor governs only "
            "supervised and monitor continuations"
        )
    if args.predecessor_kind not in PREDECESSOR_KINDS:
        raise SupervisorError("invalid predecessor kind")
    if args.predecessor_kind == "resource" and not args.resource_registry:
        raise SupervisorError("--resource-registry is required for a resource predecessor")
    if args.predecessor_kind == "registered" and not args.jobs:
        args.jobs = os.environ.get("AGENT_DISPATCH_JOBS")
    if args.predecessor_kind == "registered" and not args.jobs:
        raise SupervisorError("--jobs is required for a registered predecessor")
    successors = WS.route_successors(route, args.node)
    if not successors:
        raise SupervisorError(f"node {args.node} has no declared successor")
    command = None
    if args.successor_command:
        try:
            command = json.loads(args.successor_command)
        except ValueError as exc:
            raise SupervisorError(f"--successor-command must be a JSON argv array: {exc}")
        if not isinstance(command, list) or not command or not all(
                isinstance(part, str) for part in command):
            raise SupervisorError("--successor-command must be a non-empty JSON array of strings")
    elif not args.successor_external:
        # An armed watch with no way to start the next stage is the failure this tool
        # exists to prevent, so the caller must say so out loud.
        raise SupervisorError(
            "supervised continuation requires --successor-command, or an explicit "
            "--successor-external declaring that another checked surface starts it"
        )
    if kind == "monitor" and not args.monitor_evidence:
        raise SupervisorError("monitor continuation requires --monitor-evidence")
    record = {
        "schema_version": ARMED_SCHEMA_VERSION,
        "route_id": route["route_id"],
        "route_hash": route.get("route_hash"),
        "route_file": str(Path(args.route).resolve()),
        "node": args.node,
        "continuation_kind": kind,
        "monitor": continuation.get("monitor"),
        "monitor_evidence": args.monitor_evidence,
        "predecessor_kind": args.predecessor_kind,
        "predecessor_id": args.predecessor_id,
        "resource_registry": str(Path(args.resource_registry).resolve())
        if args.resource_registry else None,
        "jobs": str(Path(args.jobs).resolve()) if args.jobs else None,
        "successors": successors,
        "successor_command": command,
        "successor_external": bool(args.successor_external),
        "successor_cwd": args.successor_cwd or route.get("cwd"),
        "successor_log": args.successor_log,
        "artifact_base": str(Path(args.artifact_base).resolve()) if args.artifact_base else None,
        "declared_outputs": list(node.get("outputs") or []),
        "write_scope": list(node.get("write_scope") or []),
        "part_io": dict(node.get("part_io") or {}),
        "armed_at": WS.now_iso(),
    }
    if args.predecessor_kind == "resource":
        resource = json.loads(Path(args.resource_registry).read_text())["runs"][args.predecessor_id]
        import dispatch_resource_wait as OWNER_RESOURCE
        queued_intent = (resource.get("resource_policy") == "supervised-owner"
                         and OWNER_RESOURCE.controller_intent(resource)
                         and resource.get("launch_state") == "queued")
        if resource.get("resource_policy") == "supervised-owner":
            if (resource.get("route") != record["route_file"] or resource.get("node") != args.node
                    or resource.get("jobs") != record["jobs"]):
                raise SupervisorError("resource-watch-binding-mismatch")
            record["resource_binding"] = OWNER_RESOURCE.resource_legacy_body_digest(resource)
            if resource.get("resource_operation") is not None:
                record["resource_operation"] = resource["resource_operation"]
                record["resource_current_binding"] = OWNER_RESOURCE.resource_body_digest(resource)
    import resource_run_evidence as RUN_EVIDENCE
    output_receipt = RUN_EVIDENCE.paths(record, prepare=True)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    prior_observations = {}
    if args.predecessor_kind == "resource":
        for prior_record, prior_row in resource_predecessors(ledger, args.node):
            try:
                prior_execution = prior_row.get("execution") if isinstance(prior_row, dict) else None
                if isinstance(prior_execution, dict) and prior_execution.get("kind") == "compute-hosts":
                    prior_observations[resource_watch_key(prior_record)] = (
                        prior_record, resource_evidence(prior_record), prior_row)
            except (OSError, ValueError, KeyError, TypeError):
                prior_observations[resource_watch_key(prior_record)] = (prior_record, None, None)
    with ledger.lock():
        if cancelled_mutation(route, ledger):
            return 0
        if resource_continuation_cancelled(route, ledger):
            raise SupervisorError("resource-parent-close-requested")
        armed_dir(ledger).mkdir(parents=True, exist_ok=True)
        target = armed_dir(ledger) / f"{args.node}.json"
        if args.predecessor_kind == "resource":
            current = read_resource_watches(ledger, args.node)
            exact = next((prior for prior in current
                          if resource_watch_key(prior) == resource_watch_key(record)), None)
            if exact is not None and all(
                    _comparable_armed(exact, record).get(k) == record.get(k)
                    for k in record if k != "armed_at"):
                print(json.dumps({"armed": args.node, "replayed": True,
                                  **output_receipt,
                                  **ledger_metadata(getattr(args, "jobs", None), ledger)}, sort_keys=True))
                return 0

            from route_authority import require_resource_predecessors
            prior_pairs = resource_predecessors(ledger, args.node)
            prior_rows = [row for _, row in prior_pairs]
            observations = {}
            for prior_armed, prior_row in prior_pairs:
                captured = prior_observations.get(resource_watch_key(prior_armed))
                if captured is not None:
                    if captured[0] != prior_armed or captured[2] != prior_row or captured[1] is None:
                        raise SupervisorError("resource-evidence-changed")
                    observations[prior_row.get("run_id")] = {
                        "row": prior_row, "state": captured[1].get("execution_observation", {}).get("state")
                            or captured[1].get("liveness"),
                    }
            def require_arm_predecessors():
                try:
                    if queued_intent:
                        require_resource_intent_predecessors(prior_rows, resource)
                    else:
                        require_resource_predecessors(prior_rows, resource, observations=observations)
                except ValueError as error:
                    if str(error) in {"resource-route-body-conflict",
                                      "resource-operation-authorization-required"}:
                        raise SupervisorError("resource-watch-binding-conflict") from error
                    raise SupervisorError(str(error)) from error
            if current:
                primary = read_armed(ledger).get(args.node)
                if primary is not None and primary.get("predecessor_kind") == "resource":
                    captured = prior_observations.get(resource_watch_key(primary))
                    observed = captured[1] if captured and captured[0] == primary else None
                    reconcile_superseded_resource_stage(
                        route, ledger, primary, candidate=resource, observed_evidence=observed)
            if current and record.get("resource_operation") is not None:
                operation = record["resource_operation"]
                prior_operation = next((prior for prior in current
                    if isinstance(prior.get("resource_operation"), dict)
                    and prior["resource_operation"].get("operation_id") == operation.get("operation_id")), None)
                if prior_operation is not None:
                    try:
                        prior_row = json.loads(Path(prior_operation["resource_registry"]).read_text(
                            encoding="utf-8"))["runs"][prior_operation["predecessor_id"]]
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        raise SupervisorError("resource-history-binding-mismatch") from error
                    captured = prior_observations.get(resource_watch_key(prior_operation))
                    preobserved = None
                    if captured is not None:
                        if captured[0] != prior_operation or captured[2] != prior_row or captured[1] is None:
                            raise SupervisorError("resource-evidence-changed")
                        preobserved = (prior_operation, captured[1])
                    require_arm_predecessors()
                    replace_resource_predecessor(route, ledger, prior_operation, record, resource,
                                                  preobserved=preobserved, intent=queued_intent)
                    queued_owner_launch = (resource.get("resource_policy") == "supervised-owner"
                                           and resource.get("launch_state") == "queued")
                    target = (armed_dir(ledger) / f"{args.node}.json"
                              if queued_owner_launch or prior_operation == read_armed(ledger).get(args.node)
                              else resource_watch_storage_path(ledger, prior_operation))
                else:
                    if ledger.state().get("nodes", {}).get(args.node, {}).get("state") == "STAGE_SUCCEEDED":
                        primary = read_armed(ledger).get(args.node)
                        captured = prior_observations.get(resource_watch_key(primary)) if primary else None
                        if not primary or primary.get("predecessor_kind") != "resource":
                            raise SupervisorError("resource-watch-binding-conflict")
                        if captured is not None and captured[0] == primary:
                            observed = captured[1]
                        else:
                            observed = resource_evidence(primary)
                        if not reconcile_legacy_supervised_resource_success(
                                route, ledger, primary, candidate=resource,
                                observed_evidence=observed):
                            raise SupervisorError("resource-watch-binding-conflict")
                    require_arm_predecessors()
                    queued_owner_launch = (resource.get("resource_policy") == "supervised-owner"
                                           and resource.get("launch_state") == "queued")
                    target = (armed_dir(ledger) / f"{args.node}.json"
                              if not current or queued_owner_launch
                              else resource_watch_storage_path(ledger, record))
            elif current:
                require_arm_predecessors()
                prior = read_armed(ledger).get(args.node)
                if prior is not None and prior.get("predecessor_kind") == "resource":
                    try:
                        prior_row = json.loads(Path(prior["resource_registry"]).read_text(
                            encoding="utf-8"))["runs"][prior["predecessor_id"]]
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        raise SupervisorError("resource-history-binding-mismatch") from error
                    captured = prior_observations.get(resource_watch_key(prior))
                    preobserved = ((prior, captured[1]) if captured and captured[0] == prior
                                   and captured[2] == prior_row and captured[1] is not None else None)
                    replace_resource_predecessor(route, ledger, prior, record, resource,
                                                  preobserved=preobserved, intent=queued_intent)
                else:
                    target = resource_watch_storage_path(ledger, record)
            else:
                target = armed_dir(ledger) / f"{args.node}.json"
        flat_target = armed_dir(ledger) / f"{args.node}.json"
        if target == flat_target and args.predecessor_kind == "resource":
            primary = read_armed(ledger).get(args.node)
            if (primary and primary.get("predecessor_kind") == "resource"
                    and resource_watch_key(primary) != resource_watch_key(record)):
                prior_operation = (primary.get("resource_operation") or {}).get("operation_id")
                next_operation = (resource.get("resource_operation") or {}).get("operation_id")
                queued_owner_launch = (resource.get("resource_policy") == "supervised-owner"
                                       and resource.get("launch_state") == "queued"
                                       and isinstance(resource.get("resource_operation"), dict))
                archive_primary_resource_watch(
                    ledger, primary,
                    current=queued_owner_launch and prior_operation != next_operation)
        target.parent.mkdir(parents=True, exist_ok=True)
        WS._atomic_write(target, json.dumps(record, indent=2, sort_keys=True) + "\n")
        state = ledger.state()
        if state["workflow_state"] == "CREATED":
            ledger.set_workflow_state("READY", evidence={"armed": args.node}, actor="arm")
        if args.node not in state["nodes"]:
            ledger.record(args.node, "RUNNING", evidence={"armed": True}, actor="arm")
        # A watch is armed on a stage that is already executing, so the workflow is
        # RUNNING from this point; leaving it READY would make the first legitimate
        # failure an illegal transition.
        if ledger.state()["workflow_state"] == "READY":
            ledger.set_workflow_state("RUNNING", evidence={"armed": args.node}, actor="arm")
    print(json.dumps({"armed": args.node, **ledger_metadata(getattr(args, "jobs", None), ledger),
                      **output_receipt,
                      "successors": successors,
                      "continuation": kind}, sort_keys=True))
    return 0


def _start_successor(armed, successor, key):
    command = armed.get("successor_command")
    if not command:
        return {"started": False, "surface": "external",
                "reason": "successor start is owned by a declared external checked surface"}
    log_path = armed.get("successor_log")
    stdout = None
    handle = None
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        handle = open(log_path, "ab", buffering=0)
        stdout = handle
    from parent_next_directive import RUNTIME_READER_ENV
    try:
        environment = {
            **os.environ,
            RUNTIME_READER_ENV: "1",
            "AGENT_WORKFLOW_ROUTE_ID": armed["route_id"],
            "AGENT_WORKFLOW_NODE": successor,
            "AGENT_WORKFLOW_CLAIM": key,
        }
        proc = subprocess.Popen(
            command, cwd=armed.get("successor_cwd") or None, env=environment,
            stdout=stdout, stderr=subprocess.STDOUT if stdout else None,
            start_new_session=True,
        )
        end_with_test(proc)
    finally:
        if handle is not None:
            handle.close()
    identity = RR.launched_identity(proc) or {}
    return {"started": True, "surface": "detached", "pid": proc.pid,
            "starttime": identity.get("starttime"), "command": command,
            "log": log_path}


def _claim_successors(route, ledger, armed, node_id, successors, evidence=None):
    """Exactly-once successor claim + start, factored out of `_evaluate` (A50-8)
    so ordinary poll advancement and an explicit `release --decision proceed`
    share the one claim primitive (`ledger.claim`) instead of each growing its
    own copy of this loop."""
    started = []
    for successor in successors:
        key = WS.successor_key(route.get("route_hash", ""), node_id,
                               str((evidence or {}).get("identity")), successor)
        created, claim = ledger.claim(key, {
            "route_id": route["route_id"], "predecessor": node_id, "successor": successor,
            "predecessor_identity": (evidence or {}).get("identity"),
        })
        if not created:
            started.append({"successor": successor, "claim": key, "created": False,
                            "note": "already claimed", "claim_record": claim})
            continue
        outcome = _start_successor(armed, successor, key)
        started.append({"successor": successor, "claim": key, "created": True, **outcome})
    return started


def _checked_resource_row(armed, evidence, *, require_success=True, require_finished=True):
    """Recheck the existing exit tuple at the resource admission boundary."""
    from route_authority import resource_predecessor_finished
    row = json.loads(Path(armed["resource_registry"]).read_text())["runs"][armed["predecessor_id"]]
    if not require_finished:
        finished = True
    else:
        execution = row.get("execution") if isinstance(row, dict) else None
        if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
            # The fresh observation is captured before writer locks. Under a lock,
            # revalidate its row digest and receipt tuple without probing the host.
            observation = evidence.get("execution_observation") or {}
            finished = observation.get("state") == "quiescent"
        elif ("host_observation" in evidence
              or (evidence.get("awaiting_next_resource") is True
                  and (row.get("owner_wait") or {}).get("launch_scope") == "codex-owner-controller"
                  and row.get("status") == "succeeded")
              or (row.get("resource_policy") == "supervised-owner" and row.get("status") != "failed"
                  and RR.classify_identity(row) == ("stale", None, "process-namespace-mismatch"))):
            # Re-read the authoritative journal, watch, boot and row at each
            # admission check instead of repeating the reader-local group scan.
            recorded = _host_terminal_evidence(armed, row)
            finished = (recorded is not None
                        and all(type(evidence.get(key)) is type(value) and evidence.get(key) == value
                                for key, value in recorded.items() if key != "host_observation"))
            if finished and "host_observation" in evidence:
                supplied = evidence["host_observation"]
                metadata = recorded["host_observation"]
                finished = (type(supplied) is dict and supplied.keys() == metadata.keys()
                            and all(type(supplied[key]) is type(value) and supplied[key] == value
                                    for key, value in metadata.items()))
            if RR.classify_identity(row) != ("stale", None, "process-namespace-mismatch"):
                finished = finished and resource_predecessor_finished(row)
        else:
            finished = resource_predecessor_finished(row)
    if (RESOURCE_RESUME.row_digest(row) != evidence.get("resource_sha256")
            or runner().read_sentinel(row.get("sentinel")) != evidence.get("exit_code")
            or (require_success and evidence.get("exit_code") != 0)
            or not finished):
        return None
    return row


def resource_output_evidence(route, armed, evidence):
    """Write only an exact exited execution; leave marker-bound bytes alone."""
    import resource_run_evidence as RUN_EVIDENCE
    row = _checked_resource_row(armed, evidence, require_success=False)
    if row is None:
        raise SupervisorError("resource-evidence-changed")
    try:
        receipt = RUN_EVIDENCE.paths(armed)
    except ValueError as exc:
        if "resource-output-node-binding-mismatch" in str(exc):
            return {"expected_outputs": [], "runtime_output": None, "runtime_only": False}
        raise
    preserve = False
    if armed.get("jobs"):
        directory = route_module().completion_dir(route["route_id"], jobs=armed["jobs"])
        preserve = (directory / (armed["node"] + ".json")).is_file()
        output = receipt["runtime_output"]
        for marker in directory.glob("*.json") if output and not preserve else ():
            try:
                recorded = json.loads(marker.read_text())["evidence"]["path"]
                if Path(recorded).resolve() == Path(output).resolve():
                    preserve = True
                    break
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return RUN_EVIDENCE.write(armed, row, preserve=preserve)


def reopen_resource_output_failure(route, ledger, armed, *, observed_evidence=None):
    """Append recovery of missing output, without treating a file as an exit."""
    stage = ledger.state()["nodes"].get(armed["node"], {})
    previous = stage.get("evidence") or {}
    if stage.get("state") != "FAILED_RETRYABLE" and not previous.get("resolved_missing_outputs"):
        return False
    journal = ledger.journal()
    latest = next((e for e in reversed(journal) if e.get("node") == armed["node"]), {})
    recovering = (stage.get("state") in {"READY", "RUNNING"}
                  and latest.get("actor") == "resource-output-recovery")
    if recovering:
        failure = next((e for e in reversed(journal) if e.get("node") == armed["node"]
                        and e.get("state") == "FAILED_RETRYABLE"), {})
        previous = failure.get("evidence") or {}
    if (armed.get("predecessor_kind") != "resource"
            or (stage.get("state") != "FAILED_RETRYABLE" and not recovering)
            or previous.get("succeeded") is not True or previous.get("exit_code") != 0
            or not previous.get("resource_sha256")
            or (previous.get("artifacts") or {}).get("reason") != "declared-artifact-missing"):
        return False
    if any(row.get("state") in WS.vocabulary()["failure_states"]
           for node, row in ledger.state()["nodes"].items() if node != armed["node"]):
        return False
    current = observed_evidence if observed_evidence is not None else resource_evidence(armed)
    if (not current.get("succeeded") or current.get("identity") != previous.get("identity")
            or current.get("liveness") != "exited" or not current.get("sentinel_present")
            or current.get("exit_code") != 0
            or current.get("resource_sha256") != previous["resource_sha256"]):
        return False
    try:
        resource_output_evidence(route, armed, current)
        if artifact_evidence(armed).get("missing"):
            return False
    except (OSError, ValueError, SupervisorError, KeyError):
        return False
    state = ledger.state()
    failure = next((e for e in reversed(ledger.journal()) if e.get("workflow_state")), {})
    if (state["workflow_state"] == "FAILED_RETRYABLE"
            and (failure.get("evidence") or {}).get("node") != armed["node"]):
        return False
    if state["workflow_state"] in {"CANCELLED", "FAILED_TERMINAL", "COMPLETE", "BLOCKED_HUMAN_GATE"}:
        return False
    recovered = {**current, "artifacts": artifact_evidence(armed),
                 "resolved_missing_outputs": previous["artifacts"]["missing"]}
    if stage["state"] == "FAILED_RETRYABLE":
        ledger.record(armed["node"], "READY", evidence=recovered, actor="resource-output-recovery")
    if ledger.state()["nodes"][armed["node"]]["state"] == "READY":
        ledger.record(armed["node"], "RUNNING", evidence=recovered, actor="resource-output-recovery")
    if state["workflow_state"] == "FAILED_RETRYABLE":
        ledger.set_workflow_state("READY", evidence={"resolved_resource_artifacts": [armed["node"]]},
                                  actor="resource-output-recovery")
    if ledger.state()["workflow_state"] == "READY":
        ledger.set_workflow_state("RUNNING", evidence={"node": armed["node"]},
                                 actor="resource-output-recovery")
    return True


def resource_predecessors(ledger, node):
    """Resolve active and journal-preserved bindings without dropping old runs."""
    import dispatch_resource_wait as OWNER_RESOURCE
    records = [*read_resource_watches(ledger, node), *[
        (entry.get("evidence") or {}).get("previous_resource")
        for entry in ledger.journal() if entry.get("node") == node]]
    result, seen = [], set()
    for armed in records:
        if not armed or armed.get("predecessor_kind") != "resource":
            continue
        key = (armed["resource_registry"], armed["predecessor_id"])
        if key in seen:
            continue
        seen.add(key)
        row = json.loads(Path(key[0]).read_text())["runs"][key[1]]
        if (row.get("route") != armed.get("route_file") or row.get("node") != node
                or row.get("jobs") != armed.get("jobs")
                or (row.get("resource_policy") == "supervised-owner" and
                    not OWNER_RESOURCE.resource_binding_matches(armed, row))):
            raise SupervisorError("resource-history-binding-mismatch")
        result.append((armed, row))
    return result


# Keys an older release's `arm` did not write. Each is read from the route node the record
# names, and `route_hash` is still compared, so a missing key means the value this release
# derives from the same sealed node.
ARMED_NODE_KEYS_ADDED = ("write_scope", "part_io")


def _comparable_armed(prior, record):
    """`prior` as this release would have written it, for comparison only (never stored)."""
    return {**{key: record.get(key) for key in ARMED_NODE_KEYS_ADDED if key not in prior}, **prior}


def _resource_owner_matches(left, right):
    import dispatch_resource_wait as OWNER_RESOURCE
    left_owner, right_owner = left.get("owner_wait") or {}, right.get("owner_wait") or {}
    left_holder = OWNER_RESOURCE.resource_holder(left)
    right_holder = OWNER_RESOURCE.resource_holder(right)
    if (not left_holder.get("observed", True) or not right_holder.get("observed", True)
            or (left_holder.get("route_id"), left_holder.get("route_hash"))
            != (right_holder.get("route_id"), right_holder.get("route_hash"))
            or left.get("resource_policy") != "supervised-owner"
            or right.get("resource_policy") != "supervised-owner"
            or left.get("node") != right.get("node")
            or left.get("jobs") != right.get("jobs")
            or any(left.get(key) != right.get(key) for key in (
                "config_ref", "config_sha256", "source_commit", "source_dirty",
                "source_git_state", "config_layout"))):
        return False
    if not left_holder.get("inherited") and not right_holder.get("inherited"):
        return (left.get("resource_policy") == "supervised-owner"
                and left.get("route") == right.get("route")
                and left.get("parent_attempt_id") == right.get("parent_attempt_id")
                and left_owner.get("parent_attempt_id") == right_owner.get("parent_attempt_id")
                and left_owner.get("session_id") == right_owner.get("session_id")
                and left_owner.get("route_id") == right_owner.get("route_id")
                and left_owner.get("route_hash") == right_owner.get("route_hash")
                and left_owner.get("jobs") == right_owner.get("jobs"))
    inherited, other = ((left, right) if left_holder.get("inherited") else (right, left))
    other_owner = other.get("owner_wait") or {}
    return OWNER_RESOURCE.current_responsibility(
        inherited,
        route={"route_id": left_holder.get("route_id"),
               "route_hash": left_holder.get("route_hash")},
        owner_attempt_id=other_owner.get("parent_attempt_id"),
        session_id=other_owner.get("session_id"), jobs=other.get("jobs"),
        historical=True) is not None


def _owner_input_matches_locked(route, armed, resource_row, owner_attempt_id, owner_session_id,
                                value, input_module):
    import dispatch_contract as DC
    import dispatch_resource_wait as OWNER_RESOURCE
    parent, target = input_module._target(armed["jobs"], owner_attempt_id)
    owner = resource_row.get("owner_wait") or {}
    # Older input readers accepted an absent top-level parent, but never a
    # conflicting one. Normalize only this read; do not rewrite the resource.
    responsibility_row = {"parent_attempt_id": owner.get("parent_attempt_id"), **resource_row}
    pinned_owner_identity = (str(owner.get("owner_pid", "")),
                             str(owner.get("owner_start", "")))
    holder = OWNER_RESOURCE.resource_holder(resource_row)
    responsibility = OWNER_RESOURCE.current_responsibility(
        responsibility_row, route=route, owner_attempt_id=owner_attempt_id,
        session_id=owner_session_id, jobs=str(Path(armed["jobs"]).resolve()))
    return not (
        value is None or value.get("target") != target
        or value.get("thread_id") != owner_session_id
        or responsibility is None
        or (not holder.get("inherited")
            and responsibility_row.get("parent_attempt_id") == owner_attempt_id
            and pinned_owner_identity not in DC.attempt_identity_lineage(parent.metadata))
        or parent.status not in {"open", "running"}
        or parent.metadata.get("attempt_id") != owner_attempt_id
        or not input_module.supervisor_lease_is_held(armed["jobs"], parent.metadata)
        or any(item.get("state") == "queued" for item in value.get("requests", []))
    )


def _owner_input_is_current(route, armed, resource_row, owner_attempt_id, owner_session_id):
    """Read the live owner and queued corrections under the existing input lock."""
    import dispatch_owner_input as INPUT
    try:
        with INPUT._locked(armed["jobs"], owner_attempt_id) as (_, value):
            return _owner_input_matches_locked(
                route, armed, resource_row, owner_attempt_id, owner_session_id, value, INPUT,
            )
    except (INPUT.InputError, OSError, ValueError, KeyError, TypeError):
        return False


def _owner_settlement_snapshot(route, ledger, armed, row=None):
    """Return only a current, exact compute-owner settlement suitable for local reuse."""
    import dispatch_contract as DC
    import dispatch_resource_wait as OWNER_RESOURCE

    if armed.get("predecessor_kind") != "resource":
        return None
    if row is None:
        try:
            document = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))
            row = (document.get("runs") or {}).get(armed["predecessor_id"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
    if not isinstance(row, dict):
        return None
    execution = row.get("execution")
    if not isinstance(execution, dict) or execution.get("kind") != "compute-hosts":
        return None

    owner = row.get("owner_wait") or {}
    if not isinstance(owner, dict):
        return None
    # The row's own owner is the run's recorded history (q1). Who settled it is
    # the stage evidence's owner; a run no handoff moved was settled by that
    # same original owner under its recorded session.
    row_owner_id = row.get("parent_attempt_id")
    identity = RR.compute_execution_identity(row)
    row_digest = RESOURCE_RESUME.row_digest(row)
    resource_binding = OWNER_RESOURCE.resource_body_digest(row)
    node_id = armed.get("node")
    stage = ledger.state().get("nodes", {}).get(node_id, {})
    if not isinstance(stage, dict):
        return None
    evidence = stage.get("evidence") or {}
    if not isinstance(evidence, dict):
        return None
    owner_successor_start = evidence.get("owner_successor_start") is True
    owner_terminal_settlement = evidence.get("owner_terminal_settlement") is True
    route_file = armed.get("route_file")
    jobs = armed.get("jobs")
    provenance = execution.get("provenance") or {}
    if (not isinstance(route_file, str) or not isinstance(jobs, str)
            or not isinstance(provenance, dict)):
        return None
    try:
        canonical_jobs = str(Path(jobs).resolve())
        canonical_route_file = str(Path(route_file).resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    holder = OWNER_RESOURCE.resource_holder(row)
    origin = holder.get("origin") or {}
    owner_attempt_id = evidence.get("owner_attempt_id")
    same_owner = owner_attempt_id == row_owner_id
    if holder.get("inherited") or not same_owner:
        settling_session = evidence.get("owner_session_id")
    else:
        settling_session = owner.get("session_id")
    responsibility = OWNER_RESOURCE.current_responsibility(
        row, route=route, owner_attempt_id=owner_attempt_id,
        session_id=settling_session, jobs=jobs, historical=True)
    if (stage.get("state") != "STAGE_SUCCEEDED"
            or responsibility is None
            or not (owner_successor_start or owner_terminal_settlement)
            or not row_owner_id or owner.get("parent_attempt_id") != row_owner_id
            or not owner_attempt_id
            or (not holder.get("inherited") and not same_owner and not settling_session)
            or (not holder.get("inherited") and same_owner
                and evidence.get("owner_session_id") is not None
                and evidence.get("owner_session_id") != owner.get("session_id"))
            or row.get("run_id") != armed.get("predecessor_id")
            or row.get("resource_policy") != "supervised-owner"
            or row.get("status") != "succeeded" or row.get("exit_code") != 0
            or row.get("route") != origin.get("route_file") or row.get("node") != node_id
            or row.get("jobs") != jobs
            or jobs != canonical_jobs or route_file != canonical_route_file
            or armed.get("route_id") != origin.get("route_id")
            or armed.get("route_hash") != origin.get("route_hash")
            or armed.get("route_file") != origin.get("route_file")
            or owner.get("jobs") != jobs or not owner.get("session_id")
            or not identity or identity != evidence.get("identity")
            or identity != evidence.get("resource_execution_identity")
            or evidence.get("resource_sha256") != row_digest
            or evidence.get("terminal") is not True
            or evidence.get("succeeded") is not True
            or evidence.get("exit_code") != 0
            or evidence.get("liveness") != "exited"
            or evidence.get("quiescent") is not True
            or evidence.get("sentinel_present") is not True
            or not OWNER_RESOURCE.resource_binding_matches(armed, row)
            or row.get("compute_run_id") != execution.get("run_id")
            or provenance.get("route_id") != origin.get("route_id")
            or provenance.get("route_hash") != origin.get("route_hash")):
        return None

    artifacts = evidence.get("artifacts")
    if (not isinstance(artifacts, dict) or artifacts.get("checked") is not True
            or artifacts.get("missing")):
        return None
    node = WS.route_node(route, node_id)
    if node is None:
        return None
    marker_path = route_module().completion_dir(route["route_id"], jobs=jobs) / f"{node_id}.json"
    try:
        marker_bytes = marker_path.read_bytes()
        marker = json.loads(marker_bytes)
        if (marker.get("resource_execution_identity") != identity
                or not DC.completion_marker_is_current(
                    route, node, marker_path, marker, jobs=jobs)):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return {
        "identity": identity,
        "row_digest": row_digest,
        "resource_binding": resource_binding,
        "owner_attempt_id": owner_attempt_id,
        "settlement_evidence": evidence,
        "marker_sha256": hashlib.sha256(marker_bytes).hexdigest(),
    }


def _successor_registry_snapshot(route, armed, *, allow_settled=False):
    """Read an unchanged successor registry with no executing/uncertain child."""
    import dispatch_contract as DC
    try:
        jobs_path = Path(armed["jobs"])
        before = jobs_path.read_bytes()
        lines = before.decode("utf-8", errors="strict").splitlines()
    except (OSError, UnicodeError, KeyError, TypeError):
        return None
    targets = set(armed.get("successors") or [])
    if not targets:
        return None
    from dispatch_replacement import never_started
    for line in lines:
        if not line:
            continue
        fields = line.split("\t")
        if len(fields) != 6:
            return None
        metadata = DC.parse_registry_metadata(fields[5])
        if metadata.get("route_id") != route.get("route_id"):
            continue
        node_id = metadata.get("route_node") or metadata.get("node")
        if node_id not in targets:
            continue
        if metadata.get("route_hash") != route.get("route_hash"):
            return None
        if not never_started(fields[1], metadata):
            if (not allow_settled or fields[1] not in {"done", "cancelled", "killed"}
                    or DC.terminal_conflict_pending(metadata)
                    or metadata.get("note") == "completion-deferred"
                    or DC.attempt_process_quiescence(metadata, terminal_receipt=True).state != "quiescent"):
                return None
    try:
        return before if jobs_path.read_bytes() == before else None
    except OSError:
        return None


def _successor_registry_snapshot_unstarted(route, armed):
    return _successor_registry_snapshot(route, armed)


def _legacy_poll_marker(route, armed, evidence):
    """Validate the exact historical poll marker without granting it current use."""
    import dispatch_contract as DC
    try:
        node = WS.route_node(route, armed["node"])
        output = RUN_EVIDENCE.paths(armed)["runtime_output"]
        directory = route_module().completion_dir(route["route_id"], jobs=armed["jobs"])
        path = directory / f"{armed['node']}.json"
        raw = path.read_bytes()
        marker = json.loads(raw)
        sequence = marker.get("sequence")
        history = directory / f"{armed['node']}.{sequence}.json"
        if (node is None or marker.get("route_id") != route["route_id"]
                or marker.get("route_hash") != route.get("route_hash")
                or marker.get("node_id") != armed["node"]
                or marker.get("evidence", {}).get("path") != output
                or marker.get("resource_execution_identity") is not None
                or not isinstance(sequence, int) or sequence < 1
                or history.read_bytes() != raw):
            return None
        schema_ok, _ = DC._marker_schema_identity_ok(route, node, marker, path, observe=True)
        currency = DC.evidence_currency(route, node, path, marker, observe=True, jobs=armed["jobs"])
        if (not schema_ok or currency.state != "current"
                or not DC._marker_link_current(route, node, marker, path)):
            return None
        return {"path": path, "marker": marker, "bytes": raw,
                "sha256": hashlib.sha256(raw).hexdigest()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _legacy_continuation_attempt(armed, prior_row, candidate=None):
    """Find the same owner's exact next resource, not an inferred run-id pattern."""
    import resource_run_registry as RR
    try:
        registry = Path(armed["resource_registry"])
        data = json.loads(registry.read_text(encoding="utf-8"))
        rows = data.get("runs")
        if not isinstance(rows, dict):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if candidate is not None:
        candidates = [candidate]
    else:
        candidates = [row for run_id, row in rows.items()
                      if isinstance(row, dict) and run_id != armed.get("predecessor_id")
                      and row.get("route") == armed.get("route_file")
                      and row.get("node") == armed.get("node")]
    valid = []
    for row in candidates:
        if (not isinstance(row, dict) or row.get("run_id") == armed.get("predecessor_id")
                or not _resource_owner_matches(prior_row, row)):
            continue
        try:
            after_previous = float(row.get("started_at")) >= float(prior_row.get("ended_at"))
        except (TypeError, ValueError):
            after_previous = False
        never_started_candidate = RR.resource_never_started(row)
        reserved_before_release = (
            candidate is not None and row.get("status") == "launching"
            and not any(row.get(key) is not None for key in
                        ("pid", "starttime", "command_hash", "process_group", "launch_state")))
        if after_previous and (never_started_candidate or reserved_before_release):
            valid.append(row)
    if candidate is not None:
        return valid[0] if len(valid) == 1 else None
    # A newer started or unknown run makes absence unprovable, even if another
    # later retry has a never-started receipt.
    newer = [row for run_id, row in rows.items() if isinstance(row, dict)
             and run_id != armed.get("predecessor_id")
             and row.get("route") == armed.get("route_file")
             and row.get("node") == armed.get("node")
             and row.get("parent_attempt_id") == prior_row.get("parent_attempt_id")]
    if not newer or len(valid) != len(newer):
        return None
    return max(valid, key=lambda row: float(row.get("started_at", 0)))


def _resume_resource_retraction(route, ledger, armed, event, *,
                                actor="resource-false-success-reconciliation",
                                flag="resource_false_success_retracted", producer_actors=("poll",)):
    """Finish the existing legal recovery path after an interrupted journal append."""
    node_id = armed["node"]
    evidence = {flag: True,
                "resource_identity": event.get("resource_identity"),
                "marker_sha256": event.get("marker_sha256"),
                "retired_successor_claims": event.get("retired_successor_claims", [])}
    state = ledger.state()
    stage_state = state["nodes"].get(node_id, {}).get("state")
    if stage_state == "STAGE_SUCCEEDED":
        latest = next((entry for entry in reversed(ledger.journal())
                       if entry.get("node") == node_id and entry.get("state")), {})
        prior = latest.get("evidence") or {}
        if (latest.get("actor") not in producer_actors
                or prior.get("identity") != event.get("resource_identity")
                or (flag == "resource_false_success_retracted"
                    and prior.get("awaiting_next_resource") is True)):
            return False
        ledger.record(node_id, "FAILED_RETRYABLE", evidence=evidence,
                      actor=actor)
        stage_state = "FAILED_RETRYABLE"
    if stage_state == "FAILED_RETRYABLE":
        latest = next((entry for entry in reversed(ledger.journal())
                       if entry.get("node") == node_id and entry.get("state")), {})
        if (latest.get("actor") != actor
                or (latest.get("evidence") or {}).get(flag) is not True):
            return False
        ledger.record(node_id, "READY", evidence=evidence,
                      actor=actor)
        stage_state = "READY"
    if stage_state == "READY":
        ledger.record(node_id, "RUNNING", evidence=evidence,
                      actor=actor)
        stage_state = "RUNNING"
    if stage_state != "RUNNING":
        stage = ledger.state()["nodes"].get(node_id, {})
        if ((stage.get("evidence") or {}).get("identity") != event.get("resource_identity")
                or (stage.get("evidence") or {}).get("awaiting_next_resource") is not True):
            return False
    workflow = ledger.state().get("workflow_state")
    if workflow in {"STAGE_SUCCEEDED", "NEXT_REGISTERED", "NEXT_RUNNING"}:
        ledger.set_workflow_state("FAILED_RETRYABLE", evidence=evidence,
                                  actor=actor)
        workflow = "FAILED_RETRYABLE"
    if workflow == "FAILED_RETRYABLE":
        latest = next((entry for entry in reversed(ledger.journal())
                       if entry.get("workflow_state")), {})
        if ((latest.get("evidence") or {}).get(flag) is not True):
            workflow_evidence = latest.get("evidence") or {}
            if (latest.get("actor") != "poll"
                    or workflow_evidence.get("node") != node_id):
                return False
            ledger.set_workflow_state("FAILED_RETRYABLE", evidence=evidence,
                                      actor=actor)
        ledger.set_workflow_state("READY", evidence=evidence,
                                  actor=actor)
        workflow = "READY"
    if workflow == "READY":
        ledger.set_workflow_state("RUNNING", evidence=evidence,
                                  actor=actor)
    return ledger.state()["nodes"].get(node_id, {}).get("state") == "RUNNING"


def _resume_legacy_resource_retraction(route, ledger, armed, event):
    return _resume_resource_retraction(route, ledger, armed, event)


def reconcile_superseded_resource_stage(route, ledger, armed, *, candidate,
                                         observed_evidence=None):
    """Apply the common supersession judgment to the existing watch/claim cache."""
    import dispatch_contract as DC
    from route_authority import require_resource_predecessors
    if (armed.get("predecessor_kind") != "resource"
            or candidate.get("resource_policy") not in {"supervised-owner", "verified-resume"}
            or candidate.get("run_id") == armed.get("predecessor_id")
            or candidate.get("route") != armed.get("route_file")
            or candidate.get("node") != armed.get("node")
            or candidate.get("jobs") != armed.get("jobs")
            or resource_continuation_cancelled(route, ledger)
            or ledger.state().get("workflow_state") in {
                "CANCELLED", "FAILED_TERMINAL", "COMPLETE", "BLOCKED_HUMAN_GATE"}):
        return False
    stage = ledger.state()["nodes"].get(armed["node"], {})
    if stage.get("state") not in {"STAGE_SUCCEEDED", "FAILED_RETRYABLE", "READY", "RUNNING"}:
        return False
    latest = next((entry for entry in reversed(ledger.journal())
                   if entry.get("node") == armed["node"] and entry.get("state")), {})
    if (stage.get("state") == "STAGE_SUCCEEDED"
            and latest.get("actor") not in {"owner-successor-start", "poll"}):
        return False
    if (stage.get("state") != "STAGE_SUCCEEDED"
            and (latest.get("actor") != "resource-input-supersession"
                 or (stage.get("evidence") or {}).get("resource_input_superseded") is not True)):
        return False
    if any(row.get("state") in WS.vocabulary()["failure_states"]
           for node, row in ledger.state()["nodes"].items() if node != armed["node"]):
        return False
    node = WS.route_node(route, armed["node"])
    path = route_module().completion_dir(route["route_id"], jobs=armed["jobs"]) / f"{armed['node']}.json"
    try:
        raw = path.read_bytes()
        marker = json.loads(raw)
        currency = DC.gate_currency(route, node, path, marker, observe=True, jobs=armed["jobs"])
        if not DC.completion_superseded(currency):
            return False
        evidence = observed_evidence if observed_evidence is not None else resource_evidence(armed)
        old = _checked_resource_row(armed, evidence, require_success=False) if evidence.get("terminal") else None
        expected_identity = (stage.get("evidence") or {}).get(
            "identity" if stage.get("state") == "STAGE_SUCCEEDED" else "resource_identity")
        if (old is None or evidence.get("quiescent") is not True
                or evidence.get("identity") != expected_identity
                or marker.get("resource_execution_identity") not in (None, evidence["identity"])):
            return False
        existing_event = next((entry.get("evidence") or {} for entry in reversed(ledger.journal())
            if entry.get("actor") == "resource-input-supersession"
            and (entry.get("evidence") or {}).get("marker_sha256") == hashlib.sha256(raw).hexdigest()
            and (entry.get("evidence") or {}).get("resource_identity") == evidence["identity"]), None)
        if stage.get("state") != "STAGE_SUCCEEDED" and existing_event is None:
            return False
        observations = {old["run_id"]: {"row": old,
            "state": (evidence.get("execution_observation") or {}).get("state") or evidence.get("liveness")}}
        require_resource_predecessors([row for _, row in resource_predecessors(ledger, armed["node"])],
                                      candidate, observations=observations)
        jobs_bytes = _successor_registry_snapshot(route, armed, allow_settled=True)
        if jobs_bytes is None:
            return False
        retired = []
        for key, claim in ledger.claims().items():
            if claim.get("predecessor") != armed["node"]:
                continue
            if (claim.get("route_id") != route["route_id"]
                    or claim.get("predecessor_identity") != evidence["identity"]
                    or claim.get("successor") not in armed.get("successors", [])):
                return False
            retired.append(key)
        if (path.read_bytes() != raw or Path(armed["jobs"]).read_bytes() != jobs_bytes
                or _checked_resource_row(armed, evidence, require_success=False) is None):
            return False
    except (OSError, ValueError, KeyError, TypeError):
        return False
    event = existing_event or {"resource_identity": evidence["identity"],
             "marker_sha256": hashlib.sha256(raw).hexdigest(),
             "retired_successor_claims": retired, "next_resource": candidate.get("run_id"),
             "reason": currency.reason}
    if existing_event is None:
        ledger.record_event(evidence=event, actor="resource-input-supersession")
    return _resume_resource_retraction(route, ledger, armed, event,
        actor="resource-input-supersession", flag="resource_input_superseded",
        producer_actors=("owner-successor-start", "poll"))


def reconcile_legacy_supervised_resource_success(route, ledger, armed, *, candidate=None,
                                                   observed_evidence=None):
    """Retract only a poll success contradicted by the same owner's unstarted next run."""
    if armed.get("predecessor_kind") != "resource" or armed.get("successor_external") is not True:
        return False
    if resource_continuation_cancelled(route, ledger):
        return False
    try:
        registry = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))
        prior_row = registry["runs"][armed["predecessor_id"]]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if prior_row.get("resource_policy") != "supervised-owner":
        return False
    evidence = observed_evidence if observed_evidence is not None else resource_evidence(armed)
    checked = _checked_resource_row(armed, evidence) if evidence.get("terminal") else None
    if (checked is None or evidence.get("succeeded") is not True or evidence.get("exit_code") != 0
            or evidence.get("liveness") != "exited" or evidence.get("sentinel_present") is not True
            or evidence.get("quiescent") is False):
        return False
    stage = ledger.state()["nodes"].get(armed["node"], {})
    workflow_state = ledger.state().get("workflow_state")
    if workflow_state in {"CANCELLED", "FAILED_TERMINAL", "COMPLETE", "BLOCKED_HUMAN_GATE"}:
        return False
    if any(row.get("state") in WS.vocabulary()["failure_states"]
           for node, row in ledger.state()["nodes"].items() if node != armed["node"]):
        return False
    owner = prior_row.get("owner_wait") or {}
    owner_id, session_id = owner.get("parent_attempt_id"), owner.get("session_id")
    if not owner_id or prior_row.get("parent_attempt_id") != owner_id:
        return False
    continuation = _legacy_continuation_attempt(armed, prior_row, candidate)
    if continuation is None:
        return False
    marker = _legacy_poll_marker(route, armed, evidence)
    jobs_snapshot = _successor_registry_snapshot_unstarted(route, armed)
    if marker is None or jobs_snapshot is None:
        return False
    existing_event = next((entry.get("evidence") or {} for entry in reversed(ledger.journal())
                           if entry.get("actor") == "resource-false-success-reconciliation"
                           and (entry.get("evidence") or {}).get("marker_sha256") == marker["sha256"]
                           and (entry.get("evidence") or {}).get("resource_identity") == evidence.get("identity")), None)
    stage = ledger.state()["nodes"].get(armed["node"], {})
    latest = next((entry for entry in reversed(ledger.journal())
                   if entry.get("node") == armed["node"] and entry.get("state")), {})
    if existing_event is None and (
            stage.get("state") != "STAGE_SUCCEEDED"
            or latest.get("actor") != "poll"
            or (latest.get("evidence") or {}).get("identity") != evidence.get("identity")
            or (latest.get("evidence") or {}).get("awaiting_next_resource") is True):
        return False
    if existing_event is not None and (
            existing_event.get("owner_attempt_id") != owner_id
            or existing_event.get("owner_session_id") != session_id):
        return False
    if workflow_state == "FAILED_RETRYABLE":
        latest_workflow = next((entry for entry in reversed(ledger.journal())
                                if entry.get("workflow_state")), {})
        workflow_evidence = latest_workflow.get("evidence") or {}
        if (existing_event is None and latest_workflow.get("actor") != "poll"):
            return False
        if (existing_event is None and workflow_evidence.get("node") != armed["node"]):
            return False
    active_claims = ledger.claims()
    retired_claims = []
    for key, claim in active_claims.items():
        if claim.get("predecessor") != armed["node"]:
            continue
        if (claim.get("route_id") != route.get("route_id")
                or claim.get("predecessor_identity") != evidence.get("identity")
                or claim.get("successor") not in armed.get("successors", [])):
            return False
        retired_claims.append(key)
    if existing_event is None and not _owner_input_is_current(route, armed, prior_row, owner_id, session_id):
        return False
    try:
        current_marker_bytes = marker["path"].read_bytes()
        current_jobs_bytes = Path(armed["jobs"]).read_bytes()
        current_resource = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))
        current_row = current_resource["runs"][armed["predecessor_id"]]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if (current_marker_bytes != marker["bytes"] or current_jobs_bytes != jobs_snapshot
            or RESOURCE_RESUME.row_digest(current_row) != evidence.get("resource_sha256")
            or not _resource_owner_matches(prior_row, continuation)):
        return False
    event = existing_event
    if event is None:
        event = {"resource_identity": evidence["identity"],
                 "marker_sequence": marker["marker"]["sequence"],
                 "marker_sha256": marker["sha256"],
                 "retired_successor_claims": retired_claims,
                 "successors": list(armed.get("successors") or []),
                 "owner_attempt_id": owner_id, "owner_session_id": session_id,
                 "jobs_registry_sha256": hashlib.sha256(jobs_snapshot).hexdigest(),
                 "continuation_run_id": continuation.get("run_id")}
        ledger.record_event(evidence=event, actor="resource-false-success-reconciliation")
    return _resume_legacy_resource_retraction(route, ledger, armed, event)


def resource_stage_blocked(ledger, node):
    """Keep the existing other-failure and claimed-successor blockers in one place."""
    state = ledger.state()
    if any(row.get("state") in WS.vocabulary()["failure_states"]
           for other, row in state["nodes"].items() if other != node):
        return True
    return any(claim.get("predecessor") == node for claim in ledger.claims().values())


def require_resource_intent_predecessors(rows, candidate):
    """Preserve evidence addresses for an intent without deciding execution admission."""
    import dispatch_resource_wait as OWNER_RESOURCE
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = json.dumps(row, sort_keys=True, separators=(",", ":"))
        if key in seen:
            continue
        seen.add(key)
        if OWNER_RESOURCE.resource_evidence_paths_conflict(row, candidate):
            raise ValueError("resource-route-body-conflict")


def replace_resource_predecessor(route, ledger, prior, record, resource, *, preobserved=None,
                                 intent=False):
    """Called under the ledger lock, with the old run and journal preserved."""
    import dispatch_resource_wait as OWNER_RESOURCE
    changing = {"predecessor_id", "resource_registry", "resource_binding", "resource_current_binding",
                "resource_operation", "armed_at"}
    comparable = _comparable_armed(prior, record)
    prior_operation = prior.get("resource_operation")
    current_operation = record.get("resource_operation")
    same_operation = (
        prior_operation is None and current_operation is None
        or isinstance(prior_operation, dict) and isinstance(current_operation, dict)
        and prior_operation.get("operation_id") == current_operation.get("operation_id")
    )
    if (prior.get("predecessor_kind") != "resource"
            or prior.get("predecessor_id") == record.get("predecessor_id")
            or not same_operation
            or any(comparable.get(k) != record.get(k) for k in set(comparable) | set(record) if k not in changing)
            or resource.get("resource_policy") not in {"supervised-owner", "verified-resume"}):
        raise SupervisorError("resource-watch-binding-conflict")
    if preobserved is not None:
        observed_armed, evidence = preobserved
        if observed_armed != prior:
            raise SupervisorError("resource-evidence-changed")
    else:
        try:
            recorded = json.loads(Path(prior["resource_registry"]).read_text(encoding="utf-8"))[
                "runs"][prior["predecessor_id"]]
        except (OSError, ValueError, KeyError, TypeError):
            recorded = {}
        execution = recorded.get("execution") if isinstance(recorded, dict) else None
        if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
            raise SupervisorError("resource-compute-observation-unavailable")
        evidence = (resource_recorded_evidence(prior)
                    if intent else resource_evidence(prior))
    old = (_checked_resource_row(prior, evidence, require_success=False,
                                 require_finished=not intent)
           if evidence.get("terminal") else None)
    missing = artifact_evidence(prior)
    state = ledger.state()
    stage = state["nodes"].get(prior["node"], {})
    latest = next((entry for entry in reversed(ledger.journal())
                   if entry.get("node") == prior["node"] and entry.get("state")), {})
    if (old is not None and old.get("resource_policy") == "supervised-owner"
            and (stage.get("state") == "STAGE_SUCCEEDED"
                 or (stage.get("state") == "FAILED_RETRYABLE"
                     and latest.get("actor") == "resource-false-success-reconciliation"))):
        observed_evidence = (resource_evidence(prior) if intent and preobserved is None else evidence)
        reconcile_legacy_supervised_resource_success(route, ledger, prior, candidate=resource,
                                                       observed_evidence=observed_evidence)
        state = ledger.state()
        stage = state["nodes"].get(prior["node"], {})
    execution = old.get("execution") if isinstance(old, dict) else None
    compute_finished = (isinstance(execution, dict) and execution.get("kind") == "compute-hosts"
                        and evidence.get("execution_observation", {}).get("state") == "quiescent")
    if (old is None or (not (intent or compute_finished or
                            OWNER_RESOURCE.resource_execution_finished(old)))
            or (evidence.get("succeeded") and old.get("resource_policy") != "supervised-owner"
                and (not missing.get("checked") or
                (not missing.get("missing") and not (stage.get("evidence") or {}).get("runtime_only_output"))))
            or stage.get("state") not in {"RUNNING", "FAILED_RETRYABLE"}
            or state["workflow_state"] not in {"RUNNING", "STAGE_SUCCEEDED", "NEXT_REGISTERED", "NEXT_RUNNING", "FAILED_RETRYABLE"}
            or resource_stage_blocked(ledger, prior["node"])
            or any(OWNER_RESOURCE.resource_evidence_paths_conflict(row, resource)
                   for _, row in resource_predecessors(ledger, prior["node"]))):
        raise SupervisorError("resource-watch-binding-conflict")
    if stage["state"] == "FAILED_RETRYABLE" or state["workflow_state"] == "FAILED_RETRYABLE":
        previous = stage.get("evidence") or {}
        workflow_failure = next((item for item in reversed(ledger.journal()) if item.get("workflow_state")), {})
        if (previous.get("resource_sha256") != evidence.get("resource_sha256")
                or previous.get("succeeded") != evidence.get("succeeded")
                or previous.get("exit_code") != evidence.get("exit_code")
                or (evidence.get("succeeded") and
                    (previous.get("artifacts") or {}).get("reason") != "declared-artifact-missing")
                or (state["workflow_state"] == "FAILED_RETRYABLE"
                    and (workflow_failure.get("evidence") or {}).get("node") != prior["node"])):
            raise SupervisorError("resource-watch-binding-conflict")
        if stage["state"] == "FAILED_RETRYABLE":
            ledger.record(prior["node"], "READY", evidence=previous, actor="arm")
        if state["workflow_state"] == "FAILED_RETRYABLE":
            ledger.set_workflow_state("READY", evidence={"resuming_resource": prior["node"]}, actor="arm")
    ledger.record(prior["node"], "RUNNING", evidence={"previous_resource": prior,
                  "execution": evidence, "next_resource": record["predecessor_id"]}, actor="arm")


def resource_failure_observations(ledger):
    """Capture compute failure observations for a later locked resolution pass."""
    captured = {}
    for armed in read_resource_watches(ledger):
        node = armed["node"]
        if armed.get("predecessor_kind") != "resource":
            continue
        try:
            row = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))[
                "runs"][armed["predecessor_id"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        execution = row.get("execution") if isinstance(row, dict) else None
        if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
            observation = RR.compute_execution_observation(row)
            captured[resource_watch_key(armed)] = {"armed": armed, "row": row,
                "observation": observation,
                "evidence": resource_evidence(armed, compute_observation=observation)}
    return captured


def reconcile_resource_artifacts(route, ledger, owner_attempt_id, jobs, *, terminal_gates=None,
                                 compute_observations=None):
    """Resolve a late output at exact owner settlement, without starting work.

    Called under the ledger lock after the owner's terminal gates pass. The
    original successful exit tuple must still be current; the journal retains
    the earlier missing-output observation and its legal recovery transitions.
    """
    import dispatch_resource_wait as OWNER_RESOURCE
    import resource_failure_resolution
    from dispatch_contract_gates import inherited_resource_prerequisites_current, inherited_resource_refusal_detail
    compute_observations = compute_observations or {}
    resource_failure_resolution.reconcile(route, ledger,
        terminal_gates if terminal_gates is not None else
        route_module().terminal_gate_observation(route, jobs=jobs, exact_terminal=True),
        jobs, route_module(), compute_observations=compute_observations)
    resolved_nodes = []
    journal = ledger.journal()
    watches_by_node = {}
    for item in read_resource_watches(ledger):
        watches_by_node.setdefault(item["node"], []).append(item)
    aggregate_nodes = set()
    for node, watches in watches_by_node.items():
        if len(watches) < 2 and not any(row.get("resource_operation") is not None for row in watches):
            continue
        stage = ledger.state()["nodes"].get(node, {})
        if stage.get("state") not in {"RUNNING", "READY", "FAILED_RETRYABLE", "STAGE_SUCCEEDED"}:
            continue
        operation_results = []
        leader = next((row for row in watches if read_armed(ledger).get(node) == row), watches[0])
        for armed in watches:
            captured = compute_observations.get(resource_watch_key(armed))
            try:
                row = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))[
                    "runs"][armed["predecessor_id"]]
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise WS.WorkflowStateError(f"resource-operation-unsettled:{node}:{armed.get('predecessor_id')}") from error
            owner = row.get("owner_wait") or {}
            holder = OWNER_RESOURCE.current_responsibility(
                    row, route=route, owner_attempt_id=owner_attempt_id,
                    session_id=owner.get("session_id"), jobs=str(jobs),
                    historical=True)
            if holder is None:
                raise WS.WorkflowStateError(f"resource-operation-owner-unsettled:{node}:{row.get('run_id')}")
            if not inherited_resource_prerequisites_current(route, WS.route_node(route, node), row, jobs, holder):
                raise WS.WorkflowStateError(f"resource-owner-prerequisites-unverified:{node}"
                    + inherited_resource_refusal_detail(route, WS.route_node(route, node), row, jobs, holder))
            execution = row.get("execution") if isinstance(row, dict) else None
            if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
                if (not isinstance(captured, dict) or captured.get("armed") != armed
                        or captured.get("row") != row or not isinstance(captured.get("evidence"), dict)):
                    raise WS.WorkflowStateError(f"resource-operation-unsettled:{node}:{row.get('run_id')}")
                evidence = captured["evidence"]
            else:
                evidence = resource_evidence(armed)
            checked = _checked_resource_row(armed, evidence)
            if (checked is None or evidence.get("succeeded") is not True
                    or evidence.get("exit_code") != 0 or evidence.get("quiescent") is not True):
                raise WS.WorkflowStateError(f"resource-operation-unsettled:{node}:{row.get('run_id')}")
            try:
                output = resource_output_evidence(route, armed, evidence)
            except (OSError, ValueError, SupervisorError) as error:
                raise WS.WorkflowStateError(f"resource-operation-unsettled:{node}:{row.get('run_id')}") from error
            artifacts = artifact_evidence(armed)
            if not artifacts.get("checked") or artifacts.get("missing"):
                raise WS.WorkflowStateError(f"resource-operation-output-pending:{node}:{row.get('run_id')}")
            operation_results.append({
                "operation_id": (row.get("resource_operation") or {}).get("operation_id"),
                "run_id": row.get("run_id"),
                "resource_sha256": RESOURCE_RESUME.row_digest(row),
                "identity": evidence.get("identity"), "exit_code": evidence.get("exit_code"),
                "request_sha256": (row.get("resource_operation") or {}).get("request_sha256"),
                "input": (row.get("resource_operation") or {}).get("input"),
                "output_sha256": output.get("runtime_output_sha256"),
            })
        operation_results.sort(key=lambda item: (str(item.get("operation_id", "")), str(item["run_id"])))
        aggregate_sha = hashlib.sha256(json.dumps(
            operation_results, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode()).hexdigest()
        try:
            leader_row = json.loads(Path(leader["resource_registry"]).read_text(encoding="utf-8"))[
                "runs"][leader["predecessor_id"]]
            leader_evidence = resource_evidence(leader)
            output = resource_output_evidence(route, leader, leader_evidence)
        except (OSError, ValueError, KeyError, TypeError, SupervisorError) as error:
            raise WS.WorkflowStateError(f"resource-operation-unsettled:{node}") from error
        resolved = {**leader_evidence, "artifacts": artifact_evidence(leader),
            "resource_operations": operation_results,
            "resource_operations_sha256": aggregate_sha,
            "owner_terminal_settlement": True, "owner_attempt_id": owner_attempt_id,
            "resource_execution_identity": leader_evidence.get("identity")}
        route_module().write_completion_marker(route, WS.route_node(route, node), node,
            Path(output["runtime_output"]), jobs=jobs,
            resource_execution_identity=leader_evidence.get("identity"))
        if stage.get("state") == "FAILED_RETRYABLE":
            ledger.record(node, "READY", evidence=resolved, actor="completion-controller")
        for state in WS.completion_transition_path(
                ledger.state()["nodes"][node]["state"], "STAGE_SUCCEEDED", ledger.registry_path):
            ledger.record(node, state, evidence=resolved, actor="completion-controller")
        resolved_nodes.append(node)
        aggregate_nodes.add(node)

    for armed in read_resource_watches(ledger):
        node = armed["node"]
        if node in aggregate_nodes:
            continue
        stage = ledger.state()["nodes"].get(node, {})
        latest = next((entry for entry in reversed(journal) if entry.get("node") == node), {})
        if stage.get("state") == "RUNNING" and (latest.get("evidence") or {}).get("awaiting_next_resource"):
            pass
        elif stage.get("state") != "FAILED_RETRYABLE":
            # A previous settlement can stop between legal journal transitions.
            # Resume its same observation, never an owner's unrelated retry.
            if (stage.get("state") not in {"READY", "RUNNING", "STAGE_SUCCEEDED"}
                    or latest.get("actor") != "completion-controller"):
                continue
            latest = next((entry for entry in reversed(journal)
                           if entry.get("node") == node and entry.get("state") == "FAILED_RETRYABLE"), {})
        evidence = latest.get("evidence") or {}
        artifacts = evidence.get("artifacts") or {}
        if (evidence.get("succeeded") is not True or evidence.get("exit_code") != 0
                or not (evidence.get("awaiting_next_resource") is True
                        or (artifacts.get("reason") == "declared-artifact-missing" and artifacts.get("missing"))
                        or evidence.get("runtime_only_output") is True)
                or armed.get("predecessor_kind") != "resource"):
            continue
        try:
            row = _checked_resource_row(armed, evidence)
            if row is not None:
                resource_output_evidence(route, armed, evidence)
            current_artifacts = artifact_evidence(armed)
            holder = OWNER_RESOURCE.resource_holder(row or {})
            origin = holder.get("origin") or {}
            responsibility = OWNER_RESOURCE.current_responsibility(
                row or {}, route=route, owner_attempt_id=owner_attempt_id,
                session_id=(row or {}).get("owner_wait", {}).get("session_id"),
                jobs=str(jobs), historical=True)
            if (row is None or row.get("resource_policy") != "supervised-owner"
                    or responsibility is None
                    or row.get("route") != origin.get("route_file") or row.get("node") != node
                    or row.get("jobs") != str(jobs) or armed.get("jobs") != str(jobs)
                    or armed.get("route_id") != origin.get("route_id")
                    or armed.get("route_hash") != origin.get("route_hash")
                    or armed.get("route_file") != origin.get("route_file")
                    or not OWNER_RESOURCE.resource_binding_matches(armed, row)
                    or not inherited_resource_prerequisites_current(
                        route, WS.route_node(route, node), row, jobs, responsibility)
                    or not current_artifacts.get("checked") or current_artifacts.get("missing")):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        resolved = {**evidence, "artifacts": current_artifacts,
                    "owner_terminal_settlement": True,
                    "owner_attempt_id": owner_attempt_id,
                    "resource_execution_identity": evidence.get("identity")}
        resolved.pop("awaiting_next_resource", None)
        route_module().write_completion_marker(route, WS.route_node(route, node), node,
            Path(RUN_EVIDENCE.paths(armed)["runtime_output"]), jobs=jobs,
            resource_execution_identity=evidence.get("identity"))
        if stage.get("state") == "FAILED_RETRYABLE":
            ledger.record(node, "READY", evidence=resolved, actor="completion-controller")
        for state in WS.completion_transition_path(
                ledger.state()["nodes"][node]["state"], "STAGE_SUCCEEDED", ledger.registry_path):
            ledger.record(node, state, evidence=resolved, actor="completion-controller")
        resolved_nodes.append(node)
    current = ledger.state()
    failed_workflow = next((entry for entry in reversed(ledger.journal())
                            if entry.get("workflow_state")), {})
    if (resolved_nodes and current["workflow_state"] == "FAILED_RETRYABLE"
            and (failed_workflow.get("evidence") or {}).get("node") in resolved_nodes
            and not any(row.get("state") in WS.vocabulary(ledger.registry_path)["failure_states"]
                        for row in current["nodes"].values())):
        ledger.set_workflow_state("READY", evidence={"resolved_resource_artifacts": resolved_nodes},
                                  actor="completion-controller")
    for node, stage in ledger.state()["nodes"].items():
        if stage.get("state") == "RUNNING" and (stage.get("evidence") or {}).get("awaiting_next_resource"):
            raise WS.WorkflowStateError(f"resource-stage-output-pending:{node}")


def _evaluate(route, ledger, armed, results, *, observed_evidence=None):
    node_id = armed["node"]
    kind = armed["continuation_kind"]
    row_data = None
    if armed["predecessor_kind"] == "resource":
        evidence = observed_evidence if observed_evidence is not None else resource_evidence(armed)
    else:
        evidence = registered_evidence(armed)
    if (armed["predecessor_kind"] == "resource" and evidence.get("terminal") and evidence.get("succeeded")
            and evidence.get("liveness") != "exited"):
        results.append({"node": node_id, "action": "wait", "reason": "resource-identity-unproven"})
        return
    if (armed["predecessor_kind"] == "resource" and evidence.get("terminal")
            and evidence.get("quiescent") is False):
        results.append({"node": node_id, "action": "wait-draining", "reason": "resource-process-group-active"})
        return
    if (evidence.get("resource_sha256") and evidence.get("terminal")
            and evidence.get("succeeded") and evidence.get("liveness") == "exited"):
        # Runtime facts and scientific judgment have distinct owners.
        row_data = _checked_resource_row(armed, evidence)
        if row_data is None:
            results.append({"node": node_id, "action": "wait", "reason": "resource-evidence-changed"})
            return
    runtime_output = {}
    if (armed["predecessor_kind"] == "resource" and evidence.get("terminal")
            and evidence.get("liveness") == "exited" and evidence.get("sentinel_present")):
        try:
            runtime_output = resource_output_evidence(route, armed, evidence)
        except (OSError, ValueError, SupervisorError) as error:
            if evidence.get("succeeded"):
                results.append({"node": node_id, "action": "wait-resource-output", "reason": str(error)})
                return
            evidence["runtime_output_error"] = str(error)
    artifacts = artifact_evidence(armed)
    evidence["artifacts"] = artifacts
    row = {"node": node_id, "evidence": evidence}

    if not evidence.get("terminal"):
        row["action"] = "wait"
        results.append(row)
        return
    if evidence.get("quiescent") is False:
        row["action"] = "wait-draining"
        results.append(row)
        return
    if not evidence.get("succeeded"):
        ledger.record(node_id, "FAILED_RETRYABLE", evidence=evidence, actor="poll")
        ledger.set_workflow_state("FAILED_RETRYABLE", evidence={"node": node_id}, actor="poll")
        row["action"] = "halt-failed"
        results.append(row)
        return
    runtime_only = runtime_output.get("runtime_only") is True
    if (row_data is not None and row_data.get("resource_policy") == "supervised-owner"
            and kind == "supervised"):
        # A resource is one execution inside an owner-controlled logical stage.
        # Its output document can be prepared before the payload starts, so only
        # the owner's existing successor start may settle the stage.
        evidence["awaiting_next_resource"] = True
        evidence["runtime_only_output"] = runtime_only
        previous = ledger.state()["nodes"].get(node_id, {}).get("evidence")
        if previous != evidence:
            ledger.record(node_id, "RUNNING", evidence=evidence, actor="poll")
        row["action"] = "wait-next-resource"
        results.append(row)
        return
    if ((artifacts.get("checked") and artifacts.get("missing")) or
            (runtime_only and row_data is not None and row_data.get("resource_policy") == "supervised-owner")):
        if row_data is not None and row_data.get("resource_policy") == "supervised-owner":
            evidence["awaiting_next_resource"] = True
            evidence["runtime_only_output"] = runtime_only
            previous = ledger.state()["nodes"].get(node_id, {}).get("evidence")
            if previous != evidence:
                ledger.record(node_id, "RUNNING", evidence=evidence, actor="poll")
            row["action"] = "wait-next-resource"
            results.append(row)
            return
        ledger.record(node_id, "FAILED_RETRYABLE", evidence=evidence, actor="poll")
        ledger.set_workflow_state("FAILED_RETRYABLE", evidence={"node": node_id}, actor="poll")
        row["action"] = "halt-missing-artifact"
        results.append(row)
        return
    if kind == "monitor":
        matched = False
        try:
            monitor = json.loads(Path(armed["monitor_evidence"]).read_text(encoding="utf-8"))
            matched = monitor.get("condition") == "matched"
        except (OSError, ValueError, AttributeError, TypeError):
            matched = False
        if not matched:
            row["action"] = "wait-monitor"
            results.append(row)
            return
        evidence["monitor"] = "matched"

    owner_row = (json.loads(Path(armed["resource_registry"]).read_text())["runs"][armed["predecessor_id"]]
                 if armed["predecessor_kind"] == "resource" else {})
    if owner_row.get("resource_policy") == "supervised-owner":
        # The same input lock serializes correction admission and the external
        # successor claim. No model child is started by this watcher.
        import dispatch_owner_input as INPUT
        owner = owner_row.get("owner_wait") or {}
        try:
            with INPUT._locked(armed["jobs"], owner["parent_attempt_id"]) as (_, value):
                _, target = INPUT._target(armed["jobs"], owner["parent_attempt_id"])
                if (value is None or value.get("target") != target
                        or value.get("thread_id") != owner.get("session_id")
                        or any(item.get("state") == "queued" for item in value["requests"])):
                    results.append({"node": node_id, "action": "wait-owner-input"})
                    return
                if armed.get("successor_command") is not None or not armed.get("successor_external"):
                    raise SupervisorError("resource-owner-successor-not-external")
                if _checked_resource_row(armed, evidence) is None:
                    results.append({"node": node_id, "action": "wait", "reason": "resource-evidence-changed"})
                    return
                # Bind the original producer bytes before ordinary owner admission;
                # this resource marker is not an independent verifier verdict.
                route_module().write_completion_marker(route, WS.route_node(route, node_id), node_id,
                    Path(RUN_EVIDENCE.paths(armed)["runtime_output"]), jobs=armed["jobs"])
                ledger.record(node_id, "STAGE_SUCCEEDED", evidence=evidence, actor="poll")
                started = _claim_successors(route, ledger, armed, node_id, armed["successors"], evidence)
        except (INPUT.InputError, KeyError):
            results.append({"node": node_id, "action": "wait-owner-input-unavailable"})
            return
    else:
        if RESOURCE_RESUME.route_selected(route):
            route_module().write_completion_marker(route, WS.route_node(route, node_id), node_id,
                Path(RUN_EVIDENCE.paths(armed)["runtime_output"]), jobs=armed["jobs"])
        ledger.record(node_id, "STAGE_SUCCEEDED", evidence=evidence, actor="poll")
        started = _claim_successors(route, ledger, armed, node_id, armed["successors"], evidence)
    row["action"] = "advanced"
    row["successors"] = started
    if any(entry.get("created") for entry in started):
        current = ledger.state()["workflow_state"]
        if WS.can_transition(current, "NEXT_REGISTERED"):
            ledger.set_workflow_state("NEXT_REGISTERED",
                                      evidence={"node": node_id, "successors": armed["successors"]},
                                      actor="poll")
        if any(entry.get("started") for entry in started):
            current = ledger.state()["workflow_state"]
            if WS.can_transition(current, "NEXT_RUNNING"):
                ledger.set_workflow_state("NEXT_RUNNING", evidence={"node": node_id},
                                          actor="poll")
    results.append(row)


def _admit_owner_resource_aggregate(route, ledger, successor, jobs, owner_attempt_id,
                                    owner_session_id, node, initial_watches):
    """Check every current operation before the node's one existing successor claim."""
    import dispatch_owner_input as INPUT
    import route_authority as AUTHORITY
    from dispatch_contract_gates import inherited_resource_prerequisites_current, inherited_resource_refusal_detail
    expected = {resource_watch_key(row): row for row in initial_watches}
    preobserved = {}
    for armed in initial_watches:
        try:
            row = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))[
                "runs"][armed["predecessor_id"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        execution = row.get("execution") if isinstance(row, dict) else None
        if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
            preobserved[resource_watch_key(armed)] = (armed, row, resource_evidence(armed))

    with ledger.lock():
        if resource_continuation_cancelled(route, ledger):
            raise SupervisorError("resource-owner-continuation-cancelled")
        watches = [row for row in read_resource_watches(ledger, node)
                   if successor in (row.get("successors") or [])]
        current = {resource_watch_key(row): row for row in watches}
        if current != expected or not watches:
            raise SupervisorError("resource-owner-successor-binding-conflict")
        operations = [((row.get("resource_operation") or {}).get("operation_id")) for row in watches]
        named = [identity for identity in operations if identity is not None]
        if len(named) != len(set(named)) or operations.count(None) > 1:
            raise SupervisorError("resource-owner-operation-set-ambiguous")

        rows = []
        for armed in watches:
            try:
                resource = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))[
                    "runs"][armed["predecessor_id"]]
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise SupervisorError("resource-owner-operation-unreadable") from error
            owner = resource.get("owner_wait") or {}
            holder = __import__("dispatch_resource_wait").resource_holder(resource)
            origin = holder.get("origin") or {}
            responsibility = __import__("dispatch_resource_wait").current_responsibility(
                resource, route=route, owner_attempt_id=owner_attempt_id,
                session_id=owner_session_id, jobs=str(Path(jobs).resolve()))
            if (resource.get("resource_policy") != "supervised-owner"
                    or resource.get("route") != origin.get("route_file")
                    or resource.get("route_id") not in (None, origin.get("route_id"))
                    or resource.get("node") != node or resource.get("jobs") != str(Path(jobs).resolve())
                    or responsibility is None
                    or armed.get("route_id") != origin.get("route_id")
                    or armed.get("route_hash") != origin.get("route_hash")
                    or armed.get("route_file") != origin.get("route_file")
                    or armed.get("jobs") != str(Path(jobs).resolve())
                    or not __import__("dispatch_resource_wait").resource_binding_matches(armed, resource)
                    or armed.get("successor_external") is not True
                    or armed.get("successor_command") is not None):
                raise SupervisorError("resource-owner-successor-binding-conflict")
            capture = preobserved.get(resource_watch_key(armed))
            if isinstance(resource.get("execution"), dict) and resource["execution"].get("kind") == "compute-hosts":
                if (capture is None or capture[0] != armed or capture[1] != resource):
                    raise SupervisorError("resource-owner-successor-binding-conflict")
                evidence = capture[2]
            else:
                evidence = resource_evidence(armed)
            if (not evidence.get("terminal") or evidence.get("succeeded") is not True
                    or evidence.get("exit_code") != 0 or evidence.get("liveness") != "exited"
                    or evidence.get("quiescent") is not True
                    or _checked_resource_row(armed, evidence) is None):
                raise SupervisorError("resource-owner-operation-unsettled:" + str(resource.get("run_id")))
            try:
                output = resource_output_evidence(route, armed, evidence)
            except (OSError, ValueError, SupervisorError) as error:
                raise SupervisorError("resource-owner-output-unsettled:" + str(error)) from error
            artifacts = artifact_evidence(armed)
            if not artifacts.get("checked") or artifacts.get("missing"):
                raise SupervisorError("resource-owner-output-unsettled:" + str(resource.get("run_id")))
            rows.append((armed, resource, evidence, output, artifacts))

        covered = {resource.get("run_id") for _, resource, *_ in rows}
        for registry_path in sorted({armed["resource_registry"] for armed, *_ in rows}):
            try:
                registry = json.loads(Path(registry_path).read_text(encoding="utf-8"))
                registry_rows = (registry.get("runs") or {}).values()
            except (OSError, ValueError, TypeError) as error:
                raise SupervisorError("resource-owner-operation-registry-unreadable") from error
            if any(isinstance(resource, dict)
                   and resource.get("route") == str(Path(rows[0][0]["route_file"]).resolve())
                   and resource.get("node") == node
                   and resource.get("parent_attempt_id") == owner_attempt_id
                   and resource.get("resource_policy") == "supervised-owner"
                   and resource.get("launch_state") in {"queued", "claimed", "launching"}
                   and resource.get("run_id") not in covered
                   for resource in registry_rows):
                raise SupervisorError("resource-owner-operation-unarmed")

        primary = read_armed(ledger).get(node)
        leader = next((item for item in rows if primary == item[0]), rows[0])
        operation_results = [{
            "operation_id": (resource.get("resource_operation") or {}).get("operation_id"),
            "run_id": resource.get("run_id"),
            "resource_sha256": RESOURCE_RESUME.row_digest(resource),
            "identity": evidence.get("identity"), "exit_code": evidence.get("exit_code"),
            "request_sha256": (resource.get("resource_operation") or {}).get("request_sha256"),
            "input": (resource.get("resource_operation") or {}).get("input"),
            "output_sha256": output.get("runtime_output_sha256"),
        } for _armed, resource, evidence, output, _artifacts in sorted(
            rows, key=lambda item: (str((item[1].get("resource_operation") or {}).get("operation_id", "")),
                                   str(item[1].get("run_id"))))]
        aggregate_sha = hashlib.sha256(json.dumps(
            operation_results, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        stage = ledger.state().get("nodes", {}).get(node, {})
        evidence = dict(leader[2])
        evidence.update(resource_operations=operation_results,
                        resource_operations_sha256=aggregate_sha,
                        owner_attempt_id=owner_attempt_id,
                        owner_session_id=owner_session_id)
        with INPUT._locked(jobs, owner_attempt_id) as (_, value):
            if not _owner_input_matches_locked(route, leader[0], leader[1], owner_attempt_id,
                                               owner_session_id, value, INPUT):
                raise SupervisorError("resource-owner-input-unavailable")
            # Input/lease reads can be slow. A sibling must not change while the
            # leader alone is rechecked, including reuse of a prior claim.
            if (resource_continuation_cancelled(route, ledger)
                    or {resource_watch_key(w): w for w in read_resource_watches(ledger, node)
                        if successor in (w.get("successors") or [])} != current
                    or any(_checked_resource_row(w, observed) != resource
                           for w, resource, observed, _output, _artifacts in rows)):
                raise SupervisorError("resource-evidence-changed")
            resource_node = WS.route_node(route, node)
            from dispatch_resource_wait import resource_holder
            for _, row, *_ in rows:
                if not inherited_resource_prerequisites_current(
                        route, resource_node, row, jobs, resource_holder(row)):
                    raise SupervisorError("resource-owner-prerequisites-unverified:" + node
                        + inherited_resource_refusal_detail(route, resource_node, row, jobs, resource_holder(row)))
            if stage.get("state") == "STAGE_SUCCEEDED":
                prior = stage.get("evidence") or {}
                if prior.get("resource_operations_sha256") != aggregate_sha:
                    raise SupervisorError("resource-owner-operation-set-changed-after-success")
                marker_path = route_module().completion_dir(route["route_id"], jobs=jobs) / f"{node}.json"
                try:
                    marker = json.loads(marker_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as error:
                    raise SupervisorError("resource-owner-marker-unavailable") from error
                import dispatch_contract as DC
                if not DC.completion_marker_is_current(route, WS.route_node(route, node),
                                                        marker_path, marker, jobs=jobs):
                    raise SupervisorError("resource-owner-marker-not-current")
                _claim_owner_successors(route, ledger, leader[0], node, prior)
                return True
            if stage.get("state") != "RUNNING":
                raise SupervisorError("resource-owner-stage-not-running")
            admitted = _admit_owner_resource_stage_locked(
                route, ledger, leader[0], node, jobs, owner_attempt_id,
                owner_session_id, (leader[0], leader[2]), operation_results=operation_results)
        return admitted


def admit_owner_successor_start(route, successor, jobs, owner_attempt_id, owner_session_id):
    """Settle supervised-owner resources only at their live owner's ordinary start."""
    route_node = WS.route_node(route, successor)
    if route_node is None:
        raise SupervisorError("resource-successor-route-node-missing")
    import dispatch_owner_input as INPUT
    import dispatch_resource_wait as OWNER_RESOURCE
    from dispatch_contract_gates import inherited_resource_prerequisites_current, inherited_resource_refusal_detail
    ledger = ledger_for(route, str(jobs))
    resource_nodes = set(route_node.get("depends_on") or [])
    for predecessor in resource_nodes:
        if (WS.route_node(route, predecessor) or {}).get("kind") != "resource-runner":
            continue
        try:
            for armed, row in OWNER_RESOURCE.held_watches(route, str(Path(jobs).resolve()), predecessor):
                if successor not in (armed.get("successors") or []):
                    continue
                holder = OWNER_RESOURCE.resource_holder(row)
                if not _owner_input_is_current(route, armed, row, owner_attempt_id, owner_session_id):
                    raise SupervisorError("resource-owner-input-unavailable")
                inherit_resource_watch(route, ledger, armed, holder)
        except OWNER_RESOURCE.HolderUnobserved as error:
            raise SupervisorError(str(error)) from error
    initial_resources = [row for row in read_resource_watches(ledger)
        if row.get("node") in resource_nodes and successor in (row.get("successors") or [])]
    by_node = {}
    for row in initial_resources:
        by_node.setdefault(row["node"], []).append(row)
    if any(len(rows) > 1 or any(row.get("resource_operation") is not None for row in rows)
           for rows in by_node.values()):
        admitted = False
        for node, rows in sorted(by_node.items()):
            admitted = (_admit_owner_resource_aggregate(route, ledger, successor, jobs,
                        owner_attempt_id, owner_session_id, node, rows) or admitted)
        return admitted
    # Compute-host evidence may require SSH. Capture it before either writer
    # lock, then compare the exact armed record and resource digest after lock.
    preobserved = {}
    for predecessor, armed in read_armed(ledger).items():
        if (predecessor not in (route_node.get("depends_on") or [])
                or successor not in (armed.get("successors") or [])
                or armed.get("predecessor_kind") != "resource"):
            continue
        try:
            data = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))
            row = data["runs"][armed["predecessor_id"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        execution = row.get("execution") if isinstance(row, dict) else None
        if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
            settled_snapshot = _owner_settlement_snapshot(route, ledger, armed, row)
            preobserved[predecessor] = (
                armed, {"settled_snapshot": settled_snapshot}
                if settled_snapshot is not None else resource_evidence(armed)
            )
    admitted = False
    with ledger.lock():
        if resource_continuation_cancelled(route, ledger):
            raise SupervisorError("resource-owner-continuation-cancelled")
        armed_rows = read_armed(ledger)
        for predecessor in route_node.get("depends_on") or []:
            armed = armed_rows.get(predecessor)
            captured_predecessor = preobserved.get(predecessor)
            captured_settlement = (
                captured_predecessor[1].get("settled_snapshot")
                if captured_predecessor is not None
                and isinstance(captured_predecessor[1], dict) else None
            )
            if (not armed or armed.get("predecessor_kind") != "resource"
                    or successor not in (armed.get("successors") or [])):
                if captured_settlement is not None:
                    raise SupervisorError("resource-owner-successor-binding-conflict")
                continue
            try:
                data = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))
                row = data["runs"][armed["predecessor_id"]]
            except (OSError, ValueError, KeyError, TypeError):
                if captured_settlement is not None:
                    raise SupervisorError("resource-owner-successor-binding-conflict")
                continue
            if row.get("resource_policy") != "supervised-owner":
                if captured_settlement is not None:
                    raise SupervisorError("resource-owner-successor-binding-conflict")
                continue
            execution = row.get("execution") if isinstance(row, dict) else None
            is_compute = isinstance(execution, dict) and execution.get("kind") == "compute-hosts"
            if is_compute:
                if (captured_predecessor is None or captured_predecessor[0] != armed):
                    if captured_settlement is not None:
                        raise SupervisorError("resource-owner-successor-binding-conflict")
                    continue
                if captured_settlement is not None and _owner_settlement_snapshot(
                        route, ledger, armed, row) != captured_settlement:
                    raise SupervisorError("resource-owner-successor-binding-conflict")
            elif captured_settlement is not None:
                raise SupervisorError("resource-owner-successor-binding-conflict")
            owner = row.get("owner_wait") or {}
            holder = OWNER_RESOURCE.resource_holder(row)
            origin = holder.get("origin") or {}
            responsibility = OWNER_RESOURCE.current_responsibility(
                row, route=route, owner_attempt_id=owner_attempt_id,
                session_id=owner_session_id, jobs=str(Path(jobs).resolve()))
            if (armed.get("route_id") != origin.get("route_id")
                    or armed.get("route_hash") != origin.get("route_hash")
                    or armed.get("route_file") != origin.get("route_file")
                    or armed.get("route_file") != str(Path(armed["route_file"]).resolve())
                    or armed.get("jobs") != str(Path(jobs).resolve())
                    or responsibility is None
                    or armed.get("successor_external") is not True
                    or armed.get("successor_command") is not None):
                raise SupervisorError("resource-owner-successor-binding-conflict")
            stage = ledger.state()["nodes"].get(predecessor, {})
            stage_evidence = stage.get("evidence") or {}
            if stage.get("state") == "STAGE_SUCCEEDED":
                owner_settled = (
                    _owner_settlement_snapshot(route, ledger, armed, row) is not None
                    if is_compute else
                    (stage_evidence.get("resource_execution_identity") == stage_evidence.get("identity")
                     and (stage_evidence.get("owner_successor_start") is True
                          or stage_evidence.get("owner_terminal_settlement") is True)
                     and OWNER_RESOURCE.current_responsibility(
                         row, route=route,
                         owner_attempt_id=stage_evidence.get("owner_attempt_id"),
                         session_id=stage_evidence.get("owner_session_id") or owner.get("session_id"),
                         jobs=str(Path(jobs).resolve()), historical=True) is not None)
                )
                if not owner_settled:
                    if captured_predecessor is not None:
                        if (is_compute and captured_settlement is not None):
                            raise SupervisorError("resource-owner-successor-binding-conflict")
                        reconciled = reconcile_legacy_supervised_resource_success(
                            route, ledger, armed, observed_evidence=captured_predecessor[1])
                    else:
                        reconciled = reconcile_legacy_supervised_resource_success(
                            route, ledger, armed)
                    if reconciled:
                        # The old marker is now history. The ordinary read-only
                        # marker gate below will refuse this start and the owner can
                        # continue the approved resource sequence on the same route.
                        continue
                    continue
            elif stage.get("state") != "RUNNING":
                continue
            try:
                with INPUT._locked(armed["jobs"], owner_attempt_id) as (_, value):
                    if not _owner_input_matches_locked(
                            route, armed, row, owner_attempt_id, owner_session_id, value, INPUT):
                        raise SupervisorError("resource-owner-input-unavailable")
                    if not inherited_resource_prerequisites_current(
                            route, WS.route_node(route, predecessor), row, jobs, responsibility):
                        raise SupervisorError("resource-owner-prerequisites-unverified:" + predecessor
                            + inherited_resource_refusal_detail(
                                route, WS.route_node(route, predecessor), row, jobs, responsibility))
                    if stage.get("state") == "STAGE_SUCCEEDED":
                        if not is_compute:
                            current = resource_evidence(armed)
                            if (_checked_resource_row(armed, current) is None
                                    or current.get("identity") != stage_evidence.get("identity")
                                    or current.get("resource_sha256") != stage_evidence.get("resource_sha256")
                                    or current.get("quiescent") is not True):
                                raise SupervisorError("resource-evidence-changed")
                        marker_path = route_module().completion_dir(
                            route["route_id"], jobs=jobs,
                        ) / f"{predecessor}.json"
                        try:
                            marker = json.loads(marker_path.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            raise SupervisorError("resource-owner-marker-unavailable")
                        import dispatch_contract as DC
                        if not DC.completion_marker_is_current(
                                route, WS.route_node(route, predecessor), marker_path,
                                marker, jobs=jobs):
                            raise SupervisorError("resource-owner-marker-not-current")
                        workflow = ledger.state().get("workflow_state")
                        if WS.can_transition(workflow, "STAGE_SUCCEEDED", ledger.registry_path):
                            ledger.set_workflow_state("STAGE_SUCCEEDED", evidence={"node": predecessor},
                                                      actor="owner-successor-start")
                        _claim_owner_successors(route, ledger, armed, predecessor, stage_evidence)
                        admitted = True
                        continue
                    captured_predecessor = preobserved.get(predecessor)
                    if captured_predecessor is not None:
                        admitted_stage = _admit_owner_resource_stage_locked(
                            route, ledger, armed, predecessor, jobs, owner_attempt_id,
                            owner_session_id, captured_predecessor)
                    else:
                        admitted_stage = _admit_owner_resource_stage_locked(
                            route, ledger, armed, predecessor, jobs, owner_attempt_id,
                            owner_session_id)
                    if admitted_stage:
                        admitted = True
            except INPUT.InputError as error:
                raise SupervisorError("resource-owner-input-unavailable") from error
    return admitted


def _admit_owner_resource_stage_locked(route, ledger, armed, predecessor, jobs,
                                       owner_attempt_id, owner_session_id, preobserved=None,
                                       operation_results=None):
    """Settle one verified resource while the ledger and owner-input locks are held."""
    if preobserved is not None:
        observed_armed, evidence = preobserved
        if observed_armed != armed:
            return False
    else:
        evidence = resource_evidence(armed)
    checked = _checked_resource_row(armed, evidence) if evidence.get("terminal") else None
    if (checked is None or evidence.get("succeeded") is not True
            or evidence.get("exit_code") != 0 or evidence.get("liveness") != "exited"
            or evidence.get("sentinel_present") is not True
            or evidence.get("quiescent") is not True):
        return False
    try:
        output = resource_output_evidence(route, armed, evidence)
    except (OSError, ValueError, SupervisorError) as error:
        raise SupervisorError(str(error)) from error
    artifacts = artifact_evidence(armed)
    if not artifacts.get("checked") or artifacts.get("missing"):
        return False
    if _checked_resource_row(armed, evidence) is None:
        raise SupervisorError("resource-evidence-changed")
    evidence = {**evidence, "artifacts": artifacts,
                "runtime_only_output": output.get("runtime_only") is True,
                "owner_successor_start": True,
                "owner_attempt_id": owner_attempt_id,
                "owner_session_id": owner_session_id,
                "resource_execution_identity": evidence["identity"]}
    if operation_results is not None:
        evidence["resource_operations"] = operation_results
        evidence["resource_operations_sha256"] = hashlib.sha256(json.dumps(
            operation_results, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode()).hexdigest()
    route_module().write_completion_marker(
        route, WS.route_node(route, predecessor), predecessor,
        Path(output["runtime_output"]), jobs=jobs,
        resource_execution_identity=evidence["identity"],
    )
    if _checked_resource_row(armed, evidence) is None:
        raise SupervisorError("resource-evidence-changed")
    if ledger.state()["nodes"].get(predecessor, {}).get("state") == "RUNNING":
        ledger.record(predecessor, "STAGE_SUCCEEDED", evidence=evidence,
                      actor="owner-successor-start")
    workflow = ledger.state().get("workflow_state")
    if WS.can_transition(workflow, "STAGE_SUCCEEDED", ledger.registry_path):
        ledger.set_workflow_state("STAGE_SUCCEEDED", evidence={"node": predecessor},
                                  actor="owner-successor-start")
    _claim_owner_successors(route, ledger, armed, predecessor, evidence)
    return True


def _claim_owner_successors(route, ledger, armed, node_id, evidence):
    claims = _claim_successors(route, ledger, armed, node_id, armed["successors"], evidence)
    if claims:
        current = ledger.state().get("workflow_state")
        if WS.can_transition(current, "NEXT_REGISTERED", ledger.registry_path):
            ledger.set_workflow_state("NEXT_REGISTERED",
                                      evidence={"node": node_id, "successors": armed["successors"]},
                                      actor="owner-successor-start")
        if any(item.get("started") for item in claims):
            current = ledger.state().get("workflow_state")
            if WS.can_transition(current, "NEXT_RUNNING", ledger.registry_path):
                ledger.set_workflow_state("NEXT_RUNNING", evidence={"node": node_id},
                                          actor="owner-successor-start")
    return claims


def _poll_compute_evidence(armed, compute_observations):
    """Use only an exact pre-lock compute snapshot; local rows keep their old path."""
    import dispatch_resource_wait as OWNER_RESOURCE

    changed = {"terminal": False, "reason": "compute-resource-binding-changed"}
    captured = compute_observations.get(resource_watch_key(armed))
    if not armed.get("resource_registry"):
        return changed if captured is not None else None
    try:
        data = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))
        row = (data.get("runs") or {}).get(armed["predecessor_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return changed if captured is not None else {
            "terminal": False, "reason": "resource-run-absent"}

    execution = row.get("execution") if isinstance(row, dict) else None
    is_compute = isinstance(execution, dict) and execution.get("kind") == "compute-hosts"
    if captured is None:
        return changed if is_compute else None

    if (not isinstance(captured, dict) or captured.get("armed") != armed
            or not is_compute or not isinstance(row, dict)):
        return changed
    evidence = captured.get("evidence")
    if not isinstance(evidence, dict):
        return changed
    resource_sha256 = RESOURCE_RESUME.row_digest(row)
    resource_binding = OWNER_RESOURCE.resource_body_digest(row)
    identity = RR.compute_execution_identity(row)
    evidence_sha256 = evidence.get("resource_sha256")
    if (not identity or evidence.get("identity") != identity
            or captured.get("resource_sha256") != resource_sha256
            or captured.get("resource_binding") != resource_binding
            or not OWNER_RESOURCE.resource_binding_matches(armed, row)
            or (evidence_sha256 is not None and evidence_sha256 != resource_sha256)
            or (evidence.get("terminal") is True and evidence_sha256 != resource_sha256)):
        return changed
    return evidence


def _observe_resource_operation(route, ledger, armed, evidence):
    """Settle one execution fact without letting it overwrite its node siblings."""
    node, run_id = armed["node"], armed["predecessor_id"]
    operation = armed.get("resource_operation") or {}
    row = {"node": node, "run_id": run_id,
           "operation_id": operation.get("operation_id"), "evidence": evidence}
    if not evidence.get("terminal"):
        row["action"] = "wait-resource-operation"
        return row
    if evidence.get("quiescent") is not True:
        row["action"] = "wait-draining"
        row["reason"] = "resource-process-group-active-or-unknown"
        return row
    try:
        resource = _checked_resource_row(armed, evidence, require_success=False)
        if resource is None:
            row.update(action="wait-resource-operation", reason="resource-evidence-changed")
            return row
        output = (resource_output_evidence(route, armed, evidence)
                  if evidence.get("succeeded") else {})
        artifacts = artifact_evidence(armed)
    except (OSError, ValueError, SupervisorError) as error:
        output, artifacts = {}, {}
        row["settlement_error"] = str(error)
    result = {"operation_id": operation.get("operation_id"), "run_id": run_id,
        "resource_sha256": evidence.get("resource_sha256"),
        "identity": evidence.get("identity"), "exit_code": evidence.get("exit_code"),
        "succeeded": evidence.get("succeeded") is True,
        "quiescent": evidence.get("quiescent") is True,
        "terminal_observation": {key: value for key, value in evidence.items()
                                 if key != "host_observation"},
        "resource_watch": armed,
        "artifacts": artifacts,
        "runtime_output_sha256": output.get("runtime_output_sha256"),
        "settlement_error": row.get("settlement_error")}
    duplicate = any(
        (entry.get("evidence") or {}).get("resource_operation_result") == result
        for entry in ledger.journal())
    if not duplicate:
        ledger.record_event(evidence={"resource_operation_result": result},
                            actor="resource-operation-settlement")
    row["action"] = "resource-result"
    row["result"] = result
    return row


def _poll_once_locked(route, ledger, *, compute_observations=None):
    compute_observations = compute_observations or {}
    primary_watches = read_armed(ledger)
    resource_watches = read_resource_watches(ledger, primary=primary_watches)
    all_watches = [
        (row if row.get("node") else {**row, "node": node_id})
        for node_id, row in primary_watches.items()
        if row.get("predecessor_kind") != "resource"
    ] + resource_watches
    watches_by_node = {}
    for resource in resource_watches:
        watches_by_node.setdefault(resource["node"], []).append(resource)

    def evidence_for(armed):
        evidence = _poll_compute_evidence(armed, compute_observations)
        return resource_evidence(armed) if evidence is None else evidence

    import route_parent_close
    closing = route_parent_close.ledger_intent(route, ledger)
    if closing:
        # The original watcher keeps the resource result obligation. It must
        # not read deleted producer artifacts or launch a cancelled successor.
        results = []
        for armed in all_watches:
            node_id = armed["node"]
            if armed["predecessor_kind"] == "resource":
                evidence = evidence_for(armed)
                if evidence.get("terminal"):
                    prior = [e for e in ledger.journal() if (e.get("evidence") or {}).get(
                        "cancelled_resource_result", {}).get("identity") == evidence.get("identity")]
                    if not prior:
                        ledger._append({"at": WS.now_iso(), "route_id": route["route_id"],
                            "route_hash": route["route_hash"], "actor": "resource-supervisor",
                            "evidence": {"cancelled_resource_result": {"node": node_id, **evidence}}})
                results.append({"node": node_id, "action": "cancelled-result" if evidence.get("terminal")
                                else "wait-preserved-resource", "evidence": evidence})
        return results or [{"action": "cancelled"}]
    results = []
    for armed in all_watches:
        node_id = armed["node"]
        if (armed.get("predecessor_kind") == "resource"
                and (len(watches_by_node.get(node_id, [])) > 1
                     or armed.get("resource_operation") is not None)):
            results.append(_observe_resource_operation(
                route, ledger, armed, evidence_for(armed)))
            continue
        state = ledger.state()["nodes"].get(node_id, {}).get("state")
        captured = compute_observations.get(resource_watch_key(armed))
        settled_snapshot = (captured.get("settled_snapshot")
                            if isinstance(captured, dict) else None)
        if settled_snapshot is not None:
            current_snapshot = (
                _owner_settlement_snapshot(route, ledger, armed)
                if captured.get("armed") == armed else None
            )
            if (state != "STAGE_SUCCEEDED" or current_snapshot != settled_snapshot):
                results.append({"node": node_id, "action": "wait",
                                "evidence": {"terminal": False,
                                             "reason": "compute-resource-binding-changed"}})
            else:
                results.append({"node": node_id, "action": "settled", "state": state})
            continue
        observed_evidence = (
            _poll_compute_evidence(armed, compute_observations)
            if armed.get("predecessor_kind") == "resource" else None
        )
        if (state == "STAGE_SUCCEEDED" and armed.get("predecessor_kind") == "resource"):
            reconciled = (
                reconcile_legacy_supervised_resource_success(
                    route, ledger, armed, observed_evidence=observed_evidence)
                if observed_evidence is not None else
                reconcile_legacy_supervised_resource_success(route, ledger, armed)
            )
            if reconciled:
                state = ledger.state()["nodes"].get(node_id, {}).get("state")
        if state in ("STAGE_SUCCEEDED", "FAILED_TERMINAL", "CANCELLED"):
            results.append({"node": node_id, "action": "settled", "state": state})
            continue
        if state in {"FAILED_RETRYABLE", "READY", "RUNNING"}:
            recovered = (
                reopen_resource_output_failure(
                    route, ledger, armed, observed_evidence=observed_evidence)
                if observed_evidence is not None else
                reopen_resource_output_failure(route, ledger, armed)
            )
            if state == "FAILED_RETRYABLE" and not recovered:
                results.append({"node": node_id, "action": "halted", "state": state})
                continue
        if armed["continuation_kind"] == "human-gate":
            results.append({"node": node_id, "action": "human-gate"})
            continue
        if observed_evidence is not None:
            _evaluate(route, ledger, armed, results, observed_evidence=observed_evidence)
        else:
            _evaluate(route, ledger, armed, results)
    return results


def poll_once(route, ledger):
    import dispatch_resource_wait as OWNER_RESOURCE

    compute_observations = {}
    for armed in read_resource_watches(ledger):
        node = armed["node"]
        try:
            row = json.loads(Path(armed["resource_registry"]).read_text(encoding="utf-8"))[
                "runs"][armed["predecessor_id"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        execution = row.get("execution") if isinstance(row, dict) else None
        if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
            settled_snapshot = _owner_settlement_snapshot(route, ledger, armed, row)
            if settled_snapshot is not None:
                compute_observations[resource_watch_key(armed)] = {
                    "armed": armed, "settled_snapshot": settled_snapshot,
                }
            else:
                compute_observations[resource_watch_key(armed)] = {
                    "armed": armed,
                    "resource_sha256": RESOURCE_RESUME.row_digest(row),
                    "resource_binding": OWNER_RESOURCE.resource_body_digest(row),
                    "evidence": resource_evidence(armed),
                }
        else:
            try:
                import resource_run_registry
                resource_run_registry.observe_run_if_due(
                    str(row.get("run_id") or armed.get("predecessor_id")), row,
                    Path(armed["resource_registry"]), now=time.time())
            except Exception:  # noqa: BLE001 -- observation cannot change lifecycle evidence
                pass
    with ledger.lock():
        results = _poll_once_locked(route, ledger, compute_observations=compute_observations)
        import route_parent_close
        closing = route_parent_close.ledger_intent(route, ledger)
    if closing:
        return results
    # A supervised run is live work: let its open cycle republish the interim
    # manifest (detached and rate-limited, outside the ledger lock).
    try:
        import artifact_checkpoint_trigger
        artifact_checkpoint_trigger.launch_for_route(route, trigger="supervisor-poll")
    except Exception:  # noqa: BLE001
        pass
    return results


def cmd_poll(args):
    route = load_route(args.route)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    results = poll_once(route, ledger)
    print(json.dumps({"route_id": route["route_id"], **ledger_metadata(getattr(args, "jobs", None), ledger),
                      "workflow_state": ledger.state()["workflow_state"],
                      "results": results}, sort_keys=True))
    return 0


def cmd_watch(args):
    import dispatch_resource_wait as OWNER_RESOURCE
    route = load_route(args.route)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    ready_fd = getattr(args, "ready_fd", None)
    if ready_fd is not None:
        if not current_watches(ledger):
            raise SupervisorError("resource-watch-not-armed")
        os.write(ready_fd, b"ready\n")
        os.close(ready_fd)
    interval = max(1.0, float(args.interval))
    began = time.monotonic()
    deadline = began + max(1.0, float(args.max))
    last = []
    while True:
        last = poll_once(route, ledger)
        last.extend(resume_recovered_resource_owner(route, ledger))
        state = ledger.state()["workflow_state"]
        waiting_preserved = any(row.get("action") == "wait-preserved-resource" for row in last)
        if state in ("COMPLETE", "TERMINAL_VERIFY", "FAILED_TERMINAL", "FAILED_RETRYABLE",
                     "CANCELLED", "BLOCKED_HUMAN_GATE") and not waiting_preserved:
            break
        if all(row.get("action") in ("advanced", "settled", "halted", "human-gate", "wait-next-resource")
               for row in last) and last:
            break
        resource_nodes = {
            row.get("node") or node_id
            for node_id, row in read_armed(ledger).items()
            if row.get("predecessor_kind") == "resource"
        }
        resource_nodes.update(row.get("node") for row in read_resource_watches(ledger)
                              if row.get("node"))
        live_resource = any(row.get("node") in resource_nodes
                            and row.get("evidence", {}).get("liveness") == "working"
                            for row in last)
        if time.monotonic() >= deadline and not live_resource:
            print(json.dumps({"route_id": route["route_id"],
                              **ledger_metadata(getattr(args, "jobs", None), ledger),
                              "timeout": True,
                              "workflow_state": state, "results": last}, sort_keys=True))
            return 3
        time.sleep(max(interval, OWNER_RESOURCE.look_pause(time.monotonic() - began)))
    print(json.dumps({"route_id": route["route_id"],
                      **ledger_metadata(getattr(args, "jobs", None), ledger),
                      "timeout": False,
                      "workflow_state": ledger.state()["workflow_state"],
                      "results": last}, sort_keys=True))
    return 0


def _sync_frame_gate_question(ledger, gate, jobs):
    """Publish or retire the observer's exact frame gate while the transition lock is held."""
    if gate != "frame-review":
        return
    try:
        import human_gate_observation as observation
        import human_wait_state as waits

        resolution = WS.human_gate_resolution(ledger.journal(), gate)
        item_id = observation.gate_wait_id(ledger.route_id, gate, resolution["raised_at"])
        if not item_id:
            return
        if resolution["status"] == "blocked":
            liveness = observation._session_liveness_probe()
            result = observation.read_answer_waits(jobs_paths=(jobs or default_jobs_path(),), only_id=item_id,
                                                   owner_liveness=liveness)
            waits.publish_registered_waits([
                row for row in result["items"] if row["id"] == item_id and row["route_hash"] == ledger.route_hash],
                owner_liveness=liveness)
        else:
            waits._settle_published_wait(item_id)
    except Exception:  # The normal collection can still see the committed transition.
        pass


def cmd_gate(args):
    route = load_route(args.route)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    with ledger.lock():
        if cancelled_mutation(route, ledger):
            return 0
    if args.block and not getattr(args, "jobs", None) \
            and os.environ.get("AGENT_DISPATCH_REGISTERED_WORKER") == "1":
        # A registered worker's own registry, the same default `arm` takes.
        args.jobs = os.environ.get("AGENT_DISPATCH_JOBS")
        if not args.jobs:
            raise SupervisorError(
                "human-gate-jobs-required: a registered worker's gate --block requires --jobs "
                "when AGENT_DISPATCH_JOBS is unset"
            )
    ledger = ledger_for(route, getattr(args, "jobs", None))
    gates = {row["gate"]: row for row in (route.get("human_gate_bindings") or [])}
    if args.gate not in gates:
        hint = ("; to ask a person here, end BLOCKED and name the question in your handoff: their "
                "answer (capability-route.py correct) continues this route in a replacement owner"
                if args.block else "")
        raise SupervisorError(f"route declares no human gate {args.gate!r}{hint}")
    payload = {"gate": args.gate,
               **ledger_metadata(getattr(args, "jobs", None), ledger)}
    with ledger.lock():
        if cancelled_mutation(route, ledger):
            return 0
        if args.release:
            state = ledger.state()["workflow_state"]
            if state != "BLOCKED_HUMAN_GATE":
                refuse_gate_not_blocked(route, args.gate, state)
            actor_kind = release_actor_kind()
            released_by = resolved_released_by(actor_kind, args.by)
            resolution = WS.human_gate_resolution(ledger.journal(), args.gate)
            assert_release_authority(actor_kind, resolution, gates[args.gate], args.gate)
            if any(args.gate in n.get("inline_human_gates", []) for n in route.get("nodes", [])):
                WS.require_gate_artifact_current(resolution)
            if resolution["interview"]:
                # The legacy surface has no --answers, and an interview gate
                # released without them is the guess the interview replaces
                # (review round 1, M3).
                raise SupervisorError(
                    "interview-answers-required: this gate carries an interview; release it "
                    "with `release --decision proceed --answers <file>` (or revise/stop)")
            ledger.set_workflow_state("RUNNING", evidence={"released_gate": args.gate,
                                                           "released_by": released_by,
                                                           "actor_kind": actor_kind},
                                      actor="gate")
            _sync_frame_gate_question(ledger, args.gate, args.jobs)
            record_gate_release(route, args.route, gate=args.gate, decision="proceed",
                                released_by=released_by, actor_kind=actor_kind)
            retired = retire_gate_delivery(route, args.gate, args.jobs)
            payload.update({"released_by": released_by, "actor_kind": actor_kind,
                            "delivery_retired": retired, "route_id": route["route_id"]})
            action = "released"
        else:
            # SD-123 (8)(a): the record and the transition are one transaction.
            # Creating the record first is what makes "transition failed ->
            # zero records" recoverable at all: the reverse order can leave a
            # blocked gate nobody can be told about, and there is no compensating
            # action for that. `delivery_id` is deterministic, so the unlink
            # below can only remove the record this call just created.
            blocked_on = currently_blocked_gate(ledger)
            if blocked_on is not None and blocked_on != args.gate:
                raise SupervisorError(
                    f"gate-already-blocked: workflow is blocked on {blocked_on!r}, "
                    f"not {args.gate!r}"
                )
            if blocked_on == args.gate:
                # `assert_transition` returns early when current == target and
                # `set_workflow_state` appends anyway, so without this guard a
                # repeated `--block` minted a SECOND raise epoch and a second
                # record. Releasing then acked only the newest, leaving the older
                # one pending forever — the sweep would announce a closed gate on
                # every prompt, the exact symptom the release-time retirement
                # exists to remove. Converge on the raise already made, and hand
                # back the same payload a first raise gets (review round 1, minor 7).
                current = WS.human_gate_resolution(ledger.journal(), args.gate)
                _sync_frame_gate_question(ledger, args.gate, args.jobs)
                payload.update(existing_gate_delivery(route, args.gate, args.jobs))
                payload.update({"action": "blocked",
                                "interview": current["interview"],
                                "questions": current["questions"],
                                "artifact": current["artifact"],
                                "await_command": await_release_command(args.route, args.gate, getattr(args, "jobs", None)),
                                "workflow_state": ledger.state()["workflow_state"]})
                print(json.dumps(payload, sort_keys=True))
                return 0
            if not args.artifact or args.artifact == "-":
                # Contract (a) names the reviewable artifact as part of the
                # record. A gate that arrives saying `artifact=-` tells the
                # person nothing to look at, which defeats the delivery.
                raise SupervisorError(
                    "gate-artifact-required: --artifact must name the artifact a "
                    "person reviews at this gate"
                )
            jobs_path = Path(args.jobs) if args.jobs else default_jobs_path()
            epoch = gate_raise_epoch(ledger, args.gate)
            # The raise happens in the owner's cwd and the release in the
            # depth-0 session's; a relative artifact path would name two files
            # (review round 1, B2). Seal the absolute path in the record and
            # the journal.
            args.artifact = str(Path(str(args.artifact)).expanduser().resolve(strict=False))
            interview = load_interview_artifact(args.artifact)
            if (args.gate == "frame-review"
                    and any(n.get("worker_type") == "frame" and n.get("dispatch_depth") == 1
                            for n in route.get("nodes", []))
                    and interview is None):
                raise SupervisorError("frame-interview-required: bootstrap confirmation requires an interview and the person's answers")
            if interview is not None:
                # SD-129: an interview is refused BEFORE it reaches a person when
                # a tired reader could not answer it -- the validator is the
                # acceptance bar, not a style hint.
                errors = INTERVIEW.validate(
                    interview, intensity=str(route.get("effective_intensity") or "standard"))
                if errors:
                    raise SupervisorError("interview-invalid: " + "; ".join(errors))
                if interview.get("round", 1) != epoch + 1:
                    raise SupervisorError(
                        f"interview-round-mismatch: interview round {interview.get('round', 1)} "
                        f"but this is raise {epoch + 1} of {args.gate!r}")
                if interview.get("route_id") != route["route_id"]:
                    raise SupervisorError(
                        f"interview-route-mismatch: {interview.get('route_id')!r} is not this route")
            release_authority = gate_release_authority_at_raise(
                gates[args.gate], interview, args.artifact)
            if args.gate == "frame-review" and any(n.get("worker_type") == "frame" for n in route.get("nodes", [])):
                release_authority = "depth-0"
            inline_gate = any(args.gate in n.get("inline_human_gates", []) for n in route.get("nodes", []))
            preview_digest = None
            if inline_gate:
                if not Path(args.artifact).is_file():
                    raise SupervisorError("inline-gate-preview-unreadable")
                preview_digest = hashlib.sha256(Path(args.artifact).read_bytes()).hexdigest()
            elif args.gate == "preview-disposition" and Path(args.artifact).is_file():
                # A staged refine's preview is approved the same way: record which bytes the
                # person was shown, so a later edit of the preview is not covered by the release.
                preview_digest = hashlib.sha256(Path(args.artifact).read_bytes()).hexdigest()
            current_state = ledger.state()["workflow_state"]
            revised = (current_state == "FAILED_RETRYABLE"
                       and WS.human_gate_resolution(ledger.journal(), args.gate)["status"] == "revise")
            # Re-enter an explicitly revised gate through the existing retry
            # state path. Validate both hops before creating a delivery record.
            if revised:
                WS.assert_transition(current_state, "READY")
            WS.assert_transition("READY" if revised else current_state, "BLOCKED_HUMAN_GATE")
            record_path, created = create_gate_delivery(
                route, args.gate, args.artifact, jobs_path, epoch,
                route_path=args.route, release_authority=release_authority,
                interview=interview is not None,
                questions=len(interview.get("questions") or []) if interview is not None else 0,
            )
            try:
                if revised:
                    ledger.set_workflow_state("READY", evidence={"retry_gate": args.gate}, actor="gate")
                # `artifact` rides in the journal so every later reader -- the
                # owner's await-release, the launch fence, a release that
                # validates interview answers -- finds the reviewable path
                # from the ledger alone, without reopening the delivery record.
                ledger.set_workflow_state("BLOCKED_HUMAN_GATE",
                                          evidence={"gate": args.gate,
                                                    "binding": gates[args.gate],
                                                    "delivery": str(record_path) if record_path else None,
                                                    "artifact": str(args.artifact),
                                                    "interview": interview is not None,
                                                    "questions": len(interview.get("questions") or [])
                                                    if interview is not None else 0,
                                                    "release_authority": release_authority,
                                                    **({"artifact_sha256": preview_digest} if preview_digest else {})},
                                          actor="gate")
            except BaseException:
                if created:
                    _rollback_gate_delivery(record_path)
                raise
            _sync_frame_gate_question(ledger, args.gate, jobs_path)
            payload.update({"delivery": str(record_path) if record_path else None, "delivery_created": created,
                            "interview": interview is not None,
                            "questions": len(interview.get("questions") or []) if interview is not None else 0,
                            "release_authority": release_authority,
                            "await_command": await_release_command(args.route, args.gate, getattr(args, "jobs", None))})
            action = "blocked"
    payload.update({"action": action, "workflow_state": ledger.state()["workflow_state"]})
    print(json.dumps(payload, sort_keys=True))
    return 0


# --- SD-123 (8): the gate has to reach a person -------------------------------
#
# Until v59 a human gate was a ledger state and nothing else. The two carriers
# that wake a depth-0 session -- `hooks/dispatch-owner-rewake.py` (asyncRewake)
# and `hooks/dispatch-session-sweep.py` (UserPromptSubmit) -- both read only
# `<dispatch-state-root>/pending-delivery/<sha256(session_id)>/`, and nothing
# wrote a gate there, because a gate is workflow state while those carriers wait
# on an *attempt*. So an owner that raised a gate had two options and both were
# wrong: wait forever (one owner sat 53 minutes and died BLOCKED) or press its
# own gate (two cycles did). A gate that does not reach a person is not a gate.
#
# The fix is deliberately small: the one transition into BLOCKED_HUMAN_GATE also
# writes one SD-111 record, in the same storage, with the same lock discipline.
# No new polling surface, no new command, no schema change.

# The recipient kinds whose carriers were actually taught `human-gate:` (v59).
# One kind, two carriers: asyncRewake and the UserPromptSubmit sweep both
# deliver to a `claude-parent-runtime` recipient; the OpenCode plugin's turn
# carrier delivers the same records to an `opencode-turn` recipient.
GATE_CARRIER_KINDS = frozenset({
    "claude-parent-runtime", "codex-managed-gateway", "codex-native-queue", "opencode-turn",
})
# Carriers that read the parent's records themselves, so a record always reaches
# the parent: Claude's sweep and rewake, the OpenCode plugin's turn carrier, and the
# Codex prompt hook's sweep (it also reads the strict gate receipt once the owner's
# sidecar watcher has ended). Only the managed gateway still needs a live owner.
GATE_RECORD_CARRIER_KINDS = frozenset({"claude-parent-runtime", "opencode-turn", "codex-native-queue"})

# A parent with no push carrier was told `bounded-wait`: it polls `capability-route.py start`, and that
# call reads the ledger (`dispatch_replacement.owner_parked_gate`) and answers `waiting-human-gate`.
# Its own receipt is where the question arrives, so no record is written for it.
GATE_POLLED_KINDS = frozenset({"poll-fallback"})

GATE_SESSION_GENERATION = "unsupported"
GATE_SESSION_GENERATION_SUPPORTED = "0"


def default_jobs_path():
    from dispatch_contract import resolve_agent_home, resolve_dispatch_state_root

    return resolve_dispatch_state_root(
        resolve_agent_home(), os.environ.get("AGENT_DISPATCH_JOBS") or None
    ) / "jobs.log"


def _owner_row(rows, route_id):
    """The depth-1 owner row for this route, latest wins.

    `AGENT_DISPATCH_ATTEMPT_ID` is a shortcut for the common case where the
    caller *is* this route's owner, but it describes the CALLER, not the subject.
    So the shortcut counts only when that row also belongs to `route_id`;
    otherwise it is ignored and the route scan decides. Without the check, an
    owner of route A that blocks a gate on route B derives the recipient from
    A's row and the gate is delivered to the wrong depth-0 session — the person
    who owns route B is never told, and someone else is handed a gate that is
    not theirs.
    """
    attempt_id = os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", "")
    if attempt_id:
        for row in reversed(rows):
            meta = row["meta"]
            if meta.get("attempt_id") != attempt_id:
                continue
            # N3, second door: this shortcut identifies the CALLER, and a frame
            # leg can be the caller. Excluding frame legs only from the depth
            # walk below would leave the same wrong answer reachable here --
            # a frame leg asking who owns the gate would be told "you do".
            # A frame leg is never the gate recipient, by either route in.
            if meta.get("worker_type") == "frame":
                break
            if route_id in (meta.get("owner_route_id"), meta.get("route_id")):
                return row
            break
    for row in reversed(rows):
        meta = row["meta"]
        if meta.get("dispatch_depth") != "1":
            continue
        # N3: depth 1 is no longer a synonym for "the owner". A route's frame
        # legs register at depth 1 too, and this walk returns the most RECENTLY
        # registered match -- so without this skip the direction-confirmation
        # gate is handed to a frame leg (a headless worker that cannot answer
        # it) instead of the session that opened the route, and the gate never
        # reaches the user. Registration ORDER must not decide the recipient.
        if meta.get("worker_type") == "frame":
            continue
        if route_id in (meta.get("owner_route_id"), meta.get("route_id")):
            return row
    return None


def gate_delivered_in_receipt():
    """True for the runtime's own raise inside the parent's `start`; never for an owner's `gate --block`.

    That call is made by the parent session itself and reads the receipt it returns, so the receipt is
    the delivery: a parent kind with no push carrier needs no pending record. A registered worker
    (an owner) never qualifies, so SD-OPEN-33 still refuses its raise for an unsupported kind.
    """
    from dispatch_contract import GATE_RECEIPT_DELIVERY_ENV
    return os.environ.get(GATE_RECEIPT_DELIVERY_ENV) == "1" and release_actor_kind() == "user"


def gate_carrier_holds(recipient_kind, route, jobs_path):
    """Whether the recipient's push carrier can hold a record for this raise right now.

    A record-reading carrier always can (Claude's sweep and rewake, the OpenCode plugin's turn
    carrier, the Codex prompt-hook sweep). The managed gateway needs a live sealed owner: after the
    owner exited it has no carrier, only the parent's own receipt.
    """
    if recipient_kind in GATE_RECORD_CARRIER_KINDS:
        return True
    if recipient_kind not in GATE_CARRIER_KINDS:
        return False
    row = _owner_row(_registry_rows(jobs_path), route["route_id"])
    return row is not None and row["status"] in {"open", "running"}


def gate_recipient(route, jobs_path, *, receipt_delivery=False):
    """`(recipient_key, recipient_kind, owner_attempt_id, harness)` for one gate.

    `receipt_delivery` (see `gate_delivered_in_receipt`) lets a kind without a carrier through:
    the caller then writes no record and the parent's receipt is the delivery.

    The recipient is not in the route record: `owner_attempt_id` there is
    `AGENT_DISPATCH_ATTEMPT_ID or "-"`, and a standard+ route is compiled by the
    depth-0 session, which has no attempt id. The registry row is the only place
    that names the session that opened the route, under the same key SD-111
    already delivers to -- `parent_sid`.
    """
    row = _owner_row(_registry_rows(jobs_path), route["route_id"])
    if row is None:
        raise SupervisorError("gate-recipient-unresolved: no depth-1 owner row for this route")
    meta = row["meta"]
    recipient_key = meta.get("parent_sid", "")
    recipient_kind = meta.get("parent_completion_delivery", "")
    attempt_id = meta.get("attempt_id", "")
    if not recipient_key or not attempt_id:
        raise SupervisorError("gate-recipient-unresolved: owner row names no parent session")
    polled = recipient_kind in GATE_POLLED_KINDS
    if recipient_kind not in PENDING.RECIPIENT_KINDS and not polled:
        raise SupervisorError(f"gate-recipient-unresolved: recipient kind {recipient_kind!r}")
    if recipient_kind not in GATE_CARRIER_KINDS and not (receipt_delivery or polled):
        # A carrier may be selected only after its receipt vocabulary and live
        # recipient proof exist. The legacy Codex stop hook still does not carry
        # this contract and therefore fails closed here.
        raise SupervisorError(
            "gate-carrier-unsupported: no human-gate carrier for recipient kind "
            f"{recipient_kind!r} (SD-OPEN-33); supported: "
            + ", ".join(sorted(GATE_CARRIER_KINDS))
        )
    return recipient_key, recipient_kind, attempt_id, meta.get("harness", "-")


def currently_blocked_gate(ledger):
    """The gate the workflow is blocked on right now, or None.

    Read from the journal rather than inferred: `state()` carries the workflow
    state but not which gate produced it.
    """
    if ledger.state()["workflow_state"] != "BLOCKED_HUMAN_GATE":
        return None
    for entry in reversed(ledger.journal()):
        if entry.get("workflow_state") != "BLOCKED_HUMAN_GATE":
            continue
        gate = (entry.get("evidence") or {}).get("gate")
        if gate:
            return gate
    return None


def existing_gate_delivery(route, gate, jobs):
    """The record for the raise already in force, for a repeated `--block`.

    Reports `delivery_created: False` and never allocates a new raise epoch, so
    one raise keeps one record.
    """
    ledger = ledger_for(route, jobs)
    epoch = max(gate_raise_epoch(ledger, gate) - 1, 0)
    for entry in reversed(ledger.journal()):
        evidence = entry.get("evidence") or {}
        if entry.get("workflow_state") == "BLOCKED_HUMAN_GATE" and evidence.get("gate") == gate:
            recorded = evidence.get("delivery")
            if recorded and Path(recorded).is_file():
                return {"delivery": recorded, "delivery_created": False}
            break
    try:
        jobs_path = Path(jobs) if jobs else default_jobs_path()
        recipient_key, _kind, attempt_id, _harness = gate_recipient(route, jobs_path)
        root = Path(jobs_path).resolve(strict=False).parent
    except (SupervisorError, OSError):
        return {"delivery": None, "delivery_created": False}
    delivery_id = gate_delivery_id(recipient_key, route["route_id"], gate,
                                   attempt_id, epoch)
    path = PENDING.record_path(root, recipient_key, delivery_id)
    return {"delivery": str(path) if path.is_file() else None,
            "delivery_created": False}


def gate_raise_epoch(ledger, gate):
    """How many times this gate has already been raised on this route.

    Read from the append-only ledger journal before the new transition is
    appended, so it is stable for the raise being made and increments for the
    next one.
    """
    epoch = 0
    for entry in ledger.journal():
        if entry.get("workflow_state") != "BLOCKED_HUMAN_GATE":
            continue
        if ((entry.get("evidence") or {}).get("gate")) == gate:
            epoch += 1
    return epoch


def gate_delivery_id(recipient_key, route_id, gate, attempt_id, epoch):
    """Identity for one RAISE of a gate, not for the gate.

    Keying only on `(recipient, route, gate)` looked idempotent and was in fact
    two bugs, because `dispatch_pending_delivery.IMMUTABLE_FIELDS` includes
    `attempt_ids` and `receipt_digest`, which are per-attempt:

      · a NEW owner attempt re-raising the same gate hit
        `pending-delivery-identity-conflict: attempt_ids`, `create_gate_delivery`
        turned that into a refusal, and the transition was refused with it — the
        owner could not raise its gate at all. This branch's own
        `release --decision revise` -> retry path lands exactly here.
      · the SAME attempt re-raising after the first record was acked got the
        acked record back with `created=False`, the transition proceeded, and the
        gate reached nobody — the precise failure SD-123 (8) exists to end.

    So the discriminator is the raise: attempt id plus the ledger's raise epoch.
    Repeated work inside one raise converges because `cmd_gate` refuses to mint a
    second raise while one is in force. It is NOT the ledger that prevents it:
    `assert_transition` returns early when current == target and
    `set_workflow_state` appends regardless, so a second `--block` really did
    create a second record before that guard existed.
    """
    payload = json.dumps(
        {"attempt_id": attempt_id, "epoch": epoch, "gate": gate,
         "recipient": recipient_key, "route_id": route_id},
        separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    return "delivery-" + hashlib.sha256(payload).hexdigest()[:32]


def gate_receipt(*, attempt_id, jobs_path, gate, artifact, harness):
    """The gate receipt, built from the existing canonical key vocabulary only.

    `CANONICAL_RECEIPT_KEYS`/`CANONICAL_CHILD_KEYS` are duplicated by hand across
    three modules and any widening breaks the digest in all of them, so the
    artifact **path** rides in `reason` -- already a free-form string, and a path
    is neither a body nor a summary. Contract (a) forbids body and summary text;
    it does not forbid reusing a field.
    """
    child = {
        "attempt_id": attempt_id,
        "status": "open",
        "readiness": "human-gate",
        "reason": str(artifact),
        "required_action": f"human-gate:{gate}",
        "harness": harness or "-",
        "delivery_classification": "attention",
    }
    return {
        "schema_version": 2,
        "state": "attention",
        "parent_attempt_id": attempt_id,
        "job_registry": str(jobs_path),
        "children": [child],
        "delivery_classification": "attention",
    }


def create_local_frame_gate_delivery(route, gate, artifact, jobs_path, epoch, *, route_path,
                                     release_authority, interview, questions):
    """A frame interview belongs to the already interactive parent, before any owner.

    Keep a durable local handback record. No fake owner or asynchronous receipt is
    issued: the raising depth-0 session displays this command's artifact/questions.
    """
    if gate != "frame-review" or _owner_row(_registry_rows(jobs_path), route["route_id"]) is not None:
        return None
    frames = [n for n in route.get("nodes", []) if n.get("worker_type") == "frame"
              and n.get("dispatch_depth") == 1]
    import route_plan as RP
    if not RP.valid_frame_legs(route, [n.get("id") for n in frames]):
        return None
    if release_actor_kind() == "headless-owner" or os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"):
        raise SupervisorError("frame-gate-depth0-required")
    from dispatch_parent_completion import interactive_parent_identity
    try:
        parent_harness, session = interactive_parent_identity()
    except ValueError as exc:
        raise SupervisorError(str(exc)) from exc
    if not session:
        raise SupervisorError("frame-gate-parent-identity-missing")
    bindings = [b for b in route.get("human_gate_bindings", []) if b.get("gate") == gate]
    if len(bindings) != 1:
        raise SupervisorError("frame-gate-binding-invalid")
    from dispatch_contract import completion_marker_gate, dispatch_state_roots, parse_registry_metadata
    import dispatch_contract as contract
    rows = Path(jobs_path).read_text().splitlines()
    try:
        completion_marker_gate(str(route_path), bindings[0]["node"], "start", ROOT,
                               Path(jobs_path), registry_lines=rows, _raising_frame_gate=True)
    except contract.DispatchContractError as exc:
        raise SupervisorError(f"frame-gate-not-ready: {exc.reason}: {exc.detail}") from exc
    attempts = []
    for frame in frames:
        candidates = [root / "completion" / route["route_id"] / (frame["id"] + ".json")
                      for root in dispatch_state_roots(ROOT, Path(jobs_path))]
        marker_path = next(path for path in candidates if path.is_file())
        attempt = json.loads(marker_path.read_text())["attempt_id"]
        metadata = [parse_registry_metadata(line.split("\t")[5]) for line in rows
                    if len(line.split("\t")) == 6
                    and parse_registry_metadata(line.split("\t")[5]).get("attempt_id") == attempt]
        if len(metadata) != 1:
            raise SupervisorError("frame-gate-parent-binding-mismatch")
        from dispatch_seat_handover import owns   # the launching session, or its same-seat successor
        owned = owns(metadata[0], session, Path(jobs_path))
        if owned is None:  # an unreadable lineage is no mismatch
            note_same_work_drift("handover-unreadable", attempt)
        elif not owned:
            note_same_work_drift("frame-gate-parent-binding-mismatch")
        attempts.append(attempt)
    # A pre-owner frame interview is already running in its interactive
    # parent. Bind its local handback to the native session id; requiring the
    # retired managed-gateway control socket would make an ordinary Codex TUI
    # unable to approve its own frame results.
    artifact_path = Path(artifact)
    if not artifact_path.is_absolute() or not artifact_path.is_file():
        raise SupervisorError("frame-gate-artifact-unreadable")
    ledger = ledger_for(route, jobs_path)
    path = ledger.root / "local-frame-gates" / f"raise-{epoch + 1}.json"
    record = {"schema_version": 1, "kind": "interactive-frame-handback", "state": "pending",
              "route_id": route["route_id"], "route_hash": route.get("route_hash"),
              "gate": gate, "epoch": epoch + 1, "recipient_session": session,
              "attempt_ids": attempts, "artifact": str(artifact), "interview": interview,
              "questions": questions, "release_authority": "depth-0"}
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if json.loads(path.read_text()) != record:
            raise SupervisorError("frame-gate-record-conflict")
        return path, False
    with path.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    return path, True


def create_gate_delivery(
    route, gate, artifact, jobs_path, epoch, *, route_path,
    release_authority, interview, questions,
):
    """Write the one durable record a gate transition owes its depth-0 session.

    Returns `(record_path, created)`. Raises `SupervisorError` on any refusal --
    the caller must not take the transition if this fails, so a gate never exists
    without a way to reach a person. `(None, False)` only when the raise is the
    parent's own and its receipt carries the question (`gate_delivered_in_receipt`).
    """
    local = create_local_frame_gate_delivery(
        route, gate, artifact, jobs_path, epoch, route_path=route_path,
        release_authority=release_authority, interview=interview, questions=questions)
    if local is not None:
        return local
    in_receipt = gate_delivered_in_receipt()
    recipient_key, recipient_kind, attempt_id, harness = gate_recipient(
        route, jobs_path, receipt_delivery=in_receipt)
    if recipient_kind in GATE_POLLED_KINDS or (
            in_receipt and not gate_carrier_holds(recipient_kind, route, jobs_path)):
        return None, False  # the parent reads the question in its own (polled) start receipt
    delivery_id = gate_delivery_id(
        recipient_key, route["route_id"], gate, attempt_id, epoch
    )
    route_node = _gate_route_node(route, gate)
    if recipient_kind in {HUMAN_GATE.RECIPIENT_KIND, HUMAN_GATE.LEGACY_RECIPIENT_KIND}:
        if recipient_kind == HUMAN_GATE.RECIPIENT_KIND:
            # Native queue binds to the immutable exact thread id. There is no
            # gateway epoch; 1 is a protocol generation tag in the existing
            # receipt field, not a claim about a TUI connection generation.
            capability = {"epoch": 1}
            session_generation = "1"
        else:
            control = os.environ.get("AGENT_CODEX_MANAGED_CONTROL_SOCKET")
            if not control:
                raise SupervisorError("gate-carrier-unavailable: managed control socket missing")
            try:
                capability = HUMAN_GATE.probe_consumer(
                    Path(control), expected_thread_id=recipient_key
                )
            except HUMAN_GATE.HumanGateReceiptError as exc:
                raise SupervisorError(f"gate-carrier-unavailable: {exc}") from exc
            session_generation = str(capability["epoch"])
        owner = _owner_row(_registry_rows(jobs_path), route["route_id"])
        metadata = owner["meta"] if owner is not None else {}
        sealed_batch_id = metadata.get("managed_sealed_batch_id") or ""
        # The native queue's record is read by the parent's prompt sweep as well, so it
        # outlives the owner's watcher; only the gateway needs the owner alive.
        live_needed = recipient_kind != HUMAN_GATE.RECIPIENT_KIND
        if (
            owner is None
            or (live_needed and owner["status"] not in {"open", "running"})
            or metadata.get("attempt_id") != attempt_id
            or not sealed_batch_id
        ):
            if in_receipt:
                return None, False  # no strict receipt to keep: the parent reads it in its own receipt
            raise SupervisorError("gate-carrier-unavailable: live sealed owner missing")
        try:
            receipt = HUMAN_GATE.make_receipt(
                route_file=Path(route_path).resolve(strict=False), route=route,
                route_node=route_node, gate=gate, gate_epoch=epoch + 1,
                owner_attempt_id=attempt_id, sealed_batch_id=sealed_batch_id,
                jobs=Path(jobs_path).resolve(strict=False),
                recipient_thread_id=recipient_key,
                recipient_epoch=capability["epoch"], artifact_path=Path(artifact),
                release_authority=release_authority, interview=bool(interview),
                questions=int(questions), pending_delivery_id=delivery_id,
                recipient_kind=recipient_kind,
            )
        except HUMAN_GATE.HumanGateReceiptError as exc:
            raise SupervisorError(f"gate-delivery-refused: {exc}") from exc
        generation_supported = "1"
        receipt_digest = HUMAN_GATE.digest(receipt)
        row_revision = f"human-gate:{gate}:{epoch + 1}"
    else:
        receipt = gate_receipt(
            attempt_id=attempt_id, jobs_path=jobs_path, gate=gate,
            artifact=artifact, harness=harness,
        )
        session_generation = GATE_SESSION_GENERATION
        generation_supported = GATE_SESSION_GENERATION_SUPPORTED
        receipt_digest = PENDING._canonical_receipt_digest(receipt)
        row_revision = f"human-gate:{gate}"
    root = Path(jobs_path).resolve(strict=False).parent
    path = PENDING.record_path(root, recipient_key, delivery_id)
    # Reading existence before `create` was a TOCTOU, and holding
    # `PENDING._record_lock` across the call deadlocks because `create` takes the
    # same flock on its own descriptor. So ask the record itself: `create` stamps
    # `created_at_ns` inside that lock, and a record that already existed carries
    # an older stamp than this instant.
    #
    # The clock has to be the SAME clock. `create` uses `time.monotonic_ns()`;
    # comparing against `time.time_ns()` made this test always false, so
    # `delivery_created` was always reported False and the compensating rollback
    # below could never fire. CLOCK_MONOTONIC is system-wide on Linux, so the
    # comparison holds across processes.
    before_ns = time.monotonic_ns()
    try:
        record = PENDING.create(
            root,
            recipient_kind=recipient_kind,
            recipient_key=recipient_key,
            delivery_id=delivery_id,
            session_generation=session_generation,
            session_generation_supported=generation_supported,
            attempt_ids=[attempt_id],
            parent_attempt_id=attempt_id,
            route_id=route["route_id"],
            route_node=route_node,
            receipt=receipt,
            receipt_digest=receipt_digest,
            row_revisions={attempt_id: row_revision},
        )
    except PENDING.PendingDeliveryError as exc:
        raise SupervisorError(f"gate-delivery-refused: {exc}") from exc
    created = bool(record) and (record.get("created_at_ns") or 0) >= before_ns
    return path, created


def _rollback_gate_delivery(record_path):
    """Remove a gate record whose transition did not happen — but only while it is
    still untouched, so a carrier that already claimed it never loses it."""
    try:
        record = json.loads(Path(record_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(record, dict) or record.get("state") != "pending":
        return
    try:
        Path(record_path).unlink()
    except OSError:
        pass


def _gate_route_node(route, gate_name):
    node = _gate_predecessor_node(route, gate_name)
    if node is not None:
        return str(node["id"])
    binding = next(
        (row for row in (route.get("human_gate_bindings") or []) if row.get("gate") == gate_name),
        None,
    )
    return str((binding or {}).get("node") or "_gate")


def resolved_released_by(actor_kind, requested):
    """`released_by` for this release, refusing a registered worker's own label.

    The first cut only compared the requested value against the literal
    `"user"`, so `--by operator-a` from a headless owner recorded
    `released_by=operator-a` and only `actor_kind` still betrayed it — the exact
    indistinguishability contract (d) exists to prevent. A registered worker now
    may not name the releaser at all; its label is derived.
    """
    if actor_kind != "user" and requested and (actor_kind == "headless-owner" or requested != actor_kind):
        raise SupervisorError(
            "gate-release-actor-refused: a non-user answer may not name a person; "
            "released_by is derived from its source"
        )
    return requested or actor_kind


RELEASE_AUTHORITIES = ("depth-0", "any")
GATE_NOT_BLOCKED_REFUSAL = "gate-not-blocked"


def refuse_gate_not_blocked(route, gate, state):
    """One typed JSON line on stdout, then the usual prose refusal.

    SD-OPEN-48 (#13): the depth-0 carrier (`hooks/dispatch-owner-rewake.py`)
    re-arms its wait on this route's running owner from this line's
    `route_id` + `refusal` token -- never from the prose, never from the
    `--route` literal (review finding 13).
    """
    print(json.dumps({"gate": gate, "route_id": route["route_id"],
                      "refusal": GATE_NOT_BLOCKED_REFUSAL, "workflow_state": state},
                     sort_keys=True))
    raise SupervisorError(f"workflow is {state}, not blocked on a human gate")


def gate_release_authority_at_raise(binding, interview, artifact):
    """Who may release this raise: sealed into the journal at the raise.

    `depth-0` when the route binding declares it, when the artifact is an
    interview (its answers are the user's -- SD-129), or when the artifact
    itself declares `release_authority: depth-0` (the cairn W15b owner wrote
    exactly that into its own artifact and then released the gate itself,
    2026-09-06, rt-bf75754935faf8de). Otherwise `any`: the SD-123 (8)(d)
    allowance for a headless owner to release a plain, non-interview gate
    rather than die at it after 53 minutes stays as it was.
    """
    if (binding or {}).get("gate") == "preview-disposition":
        return "depth-0"  # Applying an edit always requires the person's decision.
    declared = str((binding or {}).get("release_authority") or "").strip()
    if declared:
        if declared not in RELEASE_AUTHORITIES:
            raise SupervisorError(
                f"gate-release-authority-invalid: binding declares {declared!r}; "
                f"expected one of {list(RELEASE_AUTHORITIES)}")
        return declared
    if interview is not None:
        return "depth-0"
    if artifact_declares_depth0_authority(artifact):
        return "depth-0"
    return "any"


def artifact_declares_depth0_authority(artifact):
    """True when a JSON artifact says `release_authority: depth-0` about itself."""
    if not artifact or artifact == "-":
        return False
    path = Path(str(artifact))
    if not path.is_file() or path.suffix.lower() != ".json":
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and str(value.get("release_authority") or "").strip() == "depth-0"


def assert_release_authority(actor_kind, resolution, binding, gate):
    """SD-OPEN-48: a registered headless owner may not release a gate whose
    raise sealed `release_authority=depth-0`.

    Contract (d) made an owner's release distinguishable; it did not make it
    acceptable for a gate that exists so a person decides. An interview gate
    released by its own owner records answers nobody gave, and the plan it
    unblocks was never confirmed -- and the depth-0 session's later release
    is then refused (`workflow is RUNNING, not blocked`), which is how the
    completion wake was lost on 2026-09-07 (#13). Legacy raises that recorded
    no authority keep the `any` allowance; a binding that declares `depth-0`
    is honoured even when the raise predates this field.
    """
    if INTERVIEW.answer_releases_gate(actor_kind, gate):
        return
    if gate == "preview-disposition":
        raise SupervisorError("gate-release-authority-refused: preview-disposition requires the person's decision")
    authority = str((resolution or {}).get("release_authority") or "").strip()
    if not authority and (resolution or {}).get("interview"):
        # A raise that predates the field but recorded an interview: the
        # interview flag is itself sealed at the raise, so this is not a
        # re-read of the artifact (review finding 4).
        authority = "depth-0"
    if not authority:
        authority = str((binding or {}).get("release_authority") or "any").strip()
    if authority == "depth-0":
        raise SupervisorError(
            f"gate-release-authority-refused: {gate!r} is released by the depth-0 "
            "session (release_authority=depth-0), not by the registered owner that "
            "raised it or another non-user source; keep waiting with `await-release` -- the person records the "
            "decision with `release --decision proceed|revise|stop`")


def retire_gate_delivery(route, gate, jobs):
    """Retire the pending gate record once the gate is released.

    Without this the record stays `pending` after a release, and the next
    `UserPromptSubmit` sweep keeps announcing a gate that is already closed.
    Fail-soft on purpose: the ledger transition is the authoritative release, so
    a record that cannot be retired must never fail the release. Returns the
    state it reached, or None when there was nothing to retire.
    """
    try:
        jobs_path = Path(jobs) if jobs else default_jobs_path()
        ledger = ledger_for(route, jobs)
        for entry in reversed(ledger.journal()):
            evidence = entry.get("evidence") or {}
            if entry.get("workflow_state") != "BLOCKED_HUMAN_GATE" or evidence.get("gate") != gate:
                continue
            path = Path(evidence.get("delivery") or "/missing")
            if path.parent != ledger.root / "local-frame-gates":
                break
            record = json.loads(path.read_text())
            if record.get("kind") != "interactive-frame-handback" or record.get("route_id") != route["route_id"]:
                break
            record["state"] = "acked"
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, sort_keys=True))
            os.replace(temporary, path)
            return "acked"
        recipient_key, _kind, attempt_id, _harness = gate_recipient(route, jobs_path)
        root = Path(jobs_path).resolve(strict=False).parent
        # Inside the try as well: the release transition and its sidecar row are
        # already committed by the time this runs, so a `WorkflowStateError` from
        # reading the ledger would abort the CLI with no payload and leave a retry
        # failing with "workflow is RUNNING". Retirement is best-effort by design.
        ledger = ledger_for(route, jobs)
        highest = gate_raise_epoch(ledger, gate)
    except Exception:
        return None
    # Every raise of this gate, newest first: a release closes whichever raise is
    # still outstanding, and older ones may legitimately be acked already.
    for epoch in range(highest, -1, -1):
        delivery_id = gate_delivery_id(recipient_key, route["route_id"], gate,
                                       attempt_id, epoch)
        try:
            record = PENDING.read(root, recipient_key, delivery_id)
            if record is None or record.get("state") in {"acked", "expired"}:
                continue
            if record.get("state") not in {"claimed", "sent-ambiguous"}:
                # `pending`: nobody holds it, so take the ordinary claim path.
                PENDING.claim(root, recipient_key, delivery_id,
                              claim_owner=f"gate-release:{os.getpid()}",
                              lease_seconds=60.0, require_generation_proof=False)
            # `claimed` / `sent-ambiguous`: ack straight from the carrier's own
            # state. The release supersedes the record whoever holds its lease
            # -- a hook that claimed it seconds ago (lease unexpired) must not
            # keep the record alive past the release, or the next prompt sweep
            # re-announces a gate that is already closed (rt-94b7f5a5,
            # 2026-09-06: `reclaim` refused `lease-not-expired`, the record
            # stayed `sent-ambiguous`, and the sweep re-delivered it once).
            PENDING.ack(root, recipient_key, delivery_id,
                        acked_by=f"gate-released:{gate}")
            return "acked"
        except (PENDING.PendingDeliveryError, OSError, TypeError):
            continue
    return None


def release_actor_kind(answers=None):
    """File releases use declared answer provenance plus known worker identity.

    Calls without an answer file retain the existing interactive/worker contract
    for stop/revise, plain gates and transport helpers. That caller identity must
    also be checked before a file's kind so it cannot relax registered guards.
    """
    registered_worker = os.environ.get("AGENT_DISPATCH_REGISTERED_WORKER") == "1"
    if answers is not None:
        try:
            return INTERVIEW.answer_actor_kind(answers, registered_worker=registered_worker)
        except ValueError as exc:
            raise SupervisorError(str(exc)) from exc
    if registered_worker:
        return "headless-owner"
    return "user"


def gate_release_sidecar_path(route_path):
    """The sidecar beside the route being released — the path the caller named.

    This used to read `AGENT_OWNER_ROUTE_FILE` first and fall back to
    `route["route_file"]`. Both halves were wrong. A live route record
    (`rt-*.json`) carries no `route_file` at all — only its `.outcome.json` does,
    written from `args.route` at close — so the fallback never fired and the
    function was effectively env-only. And the env names the route the CALLING
    owner runs under, not the route being released.

    Measured 2026-09-03: an owner running its own suite put eight fixture
    releases (`route_hash: "sha256:fixture"`) into the real
    `rt-6579b69141dc0c00.gate-release.json`, and `close_route` folds that
    sidecar into the route outcome, so those eight would have entered a real
    route's history. The same precedence misfiles a genuine release whenever an
    owner releases a gate on a nested or continuation route.

    So the subject is passed in, the way `close_route` already builds
    `route_file` from `args.route`. No env, no guessing: without a path there is
    no sidecar, and the ledger remains the authoritative record of the release.
    """
    if not route_path:
        return None
    path = Path(route_path)
    return path.with_name(path.stem + ".gate-release.json")


def record_gate_release(route, route_path, *, gate, decision, released_by, actor_kind,
                        answers=None, request_id=None, gate_epoch=None, receipt=None):
    """Append one gate release to the route's sidecar; `close_route` folds it into
    the outcome. Fail-soft: a release must never be lost because a sidecar could
    not be written, and the ledger already holds the authoritative transition.

    `route_path` is the file the caller named, kept separate from `route` because
    a loaded route record does not know its own path (see
    `gate_release_sidecar_path`)."""
    path = gate_release_sidecar_path(route_path)
    if path is None:
        return None
    row = {
        "gate": gate, "decision": decision, "released_by": released_by,
        "actor_kind": actor_kind, "route_hash": route.get("route_hash", ""),
        "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if answers is not None:
        row["answers"] = answers
    if request_id is not None and gate_epoch is not None:
        row["route_id"] = route["route_id"]
        row["request_id"] = request_id
        row["gate_epoch"] = gate_epoch
        if isinstance(receipt, dict):
            row["receipt"] = receipt
    try:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        rows = existing.get("gate_releases") if isinstance(existing, dict) else None
        rows = list(rows) if isinstance(rows, list) else []
        rows.append(row)
        payload = json.dumps(
            {"schema_version": 1, "route_id": route["route_id"], "gate_releases": rows},
            sort_keys=True, indent=2,
        ) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(str(tmp), str(path))
    except OSError:
        return None
    return path


def _gate_predecessor_node(route, gate_name):
    """The node whose declared continuation names this gate -- the node the
    workflow was blocked leaving, as opposed to `human_gate_bindings`' own
    `node`/`position`, which name where the gate blocks *entry*."""
    for node in route.get("nodes", []) or []:
        continuation = node.get("continuation") or {}
        if WS.node_raises_human_gate(node, gate_name):
            return node
    return None


OWNER_CONTINUATION_TIMEOUT_SECONDS = 100  # stays inside a 120s tool-call limit; a later start resumes a half-done launch


def start_owner_continuation(route_path, jobs):
    """Run the shared resume handle once. Tests replace this function."""
    argv = [sys.executable, str(ROOT / "utilities/capability-route.py"), "start",
            "--route", str(Path(route_path).resolve()), "--jobs", str(jobs)]
    from parent_next_directive import RUNTIME_READER_ENV
    completed = subprocess.run(argv, text=True, capture_output=True, check=False,
                               timeout=OWNER_CONTINUATION_TIMEOUT_SECONDS,
                               env={**os.environ, RUNTIME_READER_ENV: "1"})
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    return completed.returncode, (json.loads(lines[-1]) if lines else {})


def owner_continuation(route, route_path, gate, jobs):
    """After a person's proceed: report a live owner, or start the continuation
    for an owner parked at this gate. None when there is nothing to continue."""
    row = _owner_row(_registry_rows(jobs), route["route_id"])
    if row is None:
        return None
    attempt = row["meta"].get("attempt_id", "")
    if row["status"] in {"open", "running"}:
        return {"state": "owner-live", "attempt_id": attempt}
    import dispatch_replacement
    parked = dispatch_replacement.owner_parked_gate(Path(jobs), attempt)
    if not parked or parked["gate"] != gate or parked["status"] != "proceed":
        return None
    from parent_next_directive import resume_command
    resume = resume_command(Path(route_path).resolve(), jobs, agent_home=ROOT)
    try:
        code, receipt = start_owner_continuation(route_path, jobs)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"state": "not-started", "reason": type(exc).__name__,
                "parked_attempt_id": attempt, "resume_command": resume}
    kept = {key: receipt[key] for key in ("state", "reason", "owner_attempt_id", "parent_next",
            "parent_next_command", "required_action", "next_step") if key in receipt}
    if code or not kept.get("state"):
        kept["state"] = "not-started"
    return {**kept, "parked_attempt_id": attempt, "resume_command": resume}


def selected_release_binding(args):
    """The exact optional selection binding supplied by the Fleet response path."""
    route_hash = getattr(args, "expected_route_hash", None)
    epoch = getattr(args, "expected_gate_epoch", None)
    request_id = getattr(args, "request_id", None)
    supplied = (route_hash is not None, epoch is not None, request_id is not None)
    if not any(supplied):
        return None
    if not all(supplied):
        raise SupervisorError(
            "release-binding-incomplete: --expected-route-hash, "
            "--expected-gate-epoch, and --request-id must be supplied together"
        )
    if not isinstance(route_hash, str) or not route_hash.strip():
        raise SupervisorError("release-binding-route-hash-invalid")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise SupervisorError("release-binding-gate-epoch-invalid")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", request_id):
        raise SupervisorError("release-binding-request-id-invalid")
    return {"route_hash": route_hash, "gate_epoch": epoch, "request_id": request_id}


def selected_release_journal_evidence(route, gate, decision, node_id, binding):
    if binding is None:
        return {}
    return {
        "selected_request_id": binding["request_id"],
        "gate_epoch": binding["gate_epoch"],
        "route_hash": route["route_hash"],
        "released_gate": gate,
        "decision": decision,
        "node": node_id,
    }


def selected_release_receipt(route, route_path, ledger, gate, decision, binding, resolution):
    """Validate a selected gate identity and recover an already-applied request.

    Call only while holding the route's existing workflow-ledger lock. A
    receipt is recoverable from the normal gate-release sidecar when present;
    the append-only workflow journal remains sufficient to refuse stale or
    conflicting requests and to return a compact receipt if that sidecar was
    unavailable.
    """
    if binding["route_hash"] != route.get("route_hash"):
        raise SupervisorError("release-binding-route-mismatch")
    if resolution.get("epoch") != binding["gate_epoch"]:
        raise SupervisorError(
            "release-binding-stale-gate-epoch: selected epoch "
            f"{binding['gate_epoch']} is not current epoch {resolution.get('epoch')}"
        )

    journal = ledger.journal()
    request_entries = []
    for entry in journal:
        evidence = entry.get("evidence") if isinstance(entry.get("evidence"), dict) else {}
        if evidence.get("selected_request_id") == binding["request_id"]:
            request_entries.append((entry, evidence))
    if request_entries:
        if any(evidence.get("route_hash") != route.get("route_hash")
               or evidence.get("released_gate") != gate
               or evidence.get("gate_epoch") != binding["gate_epoch"]
               or evidence.get("decision") != decision
               for _entry, evidence in request_entries):
            raise SupervisorError("release-binding-request-id-reused")

        sidecar_path = gate_release_sidecar_path(route_path)
        if sidecar_path is not None:
            try:
                sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
                if sidecar.get("route_id") == route.get("route_id"):
                    for row in reversed(sidecar.get("gate_releases") or []):
                        if (row.get("request_id") == binding["request_id"]
                                and row.get("gate_epoch") == binding["gate_epoch"]
                                and row.get("gate") == gate
                                and row.get("decision") == decision
                                and row.get("route_hash") == route.get("route_hash")
                                and isinstance(row.get("receipt"), dict)):
                            return {**row["receipt"], "recovered": True}
            except (OSError, ValueError, TypeError, AttributeError):
                pass

        first_entry, first_evidence = request_entries[0]
        last_entry, last_evidence = request_entries[-1]
        receipt = {
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "gate": gate, "gate_epoch": binding["gate_epoch"],
            "request_id": binding["request_id"], "decision": decision,
            "node": first_evidence.get("node"),
            "workflow_state": last_entry.get("workflow_state"),
            "released_by": first_evidence.get("released_by"),
            "actor_kind": first_evidence.get("actor_kind"),
            "answers_recorded": len((first_evidence.get("answers") or {}).get("answers") or {}),
        }
        if isinstance(last_evidence.get("successor_claims"), list):
            receipt["successors"] = last_evidence["successor_claims"]
        return {**receipt, "recovered": True}
    return None


def selected_release_public_receipt(payload):
    """Keep the replayable result body-free and limited to normal release facts."""
    fields = ("route_id", "route_hash", "gate", "gate_epoch", "request_id",
              "decision", "node", "workflow_state", "retry_boundary",
              "successors", "released_by", "actor_kind", "answers_recorded")
    return {key: payload[key] for key in fields if key in payload}


def cmd_release(args):
    """A50-8: `release --decision proceed|revise|stop`, semantically
    consistent with `gate --release|--block` but closing the gap `gate
    --release` alone leaves open -- `poll_once` reports `action=human-gate`
    for a human-gate continuation and stops there (:465-471); nothing else
    ever calls `_evaluate` for that node, so a bare `gate --release` leaves
    the workflow RUNNING with no successor claimed or started. `proceed`
    performs both, atomically, inside one `ledger.lock()`.
    """
    binding = selected_release_binding(args)
    route = load_route(args.route)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    if binding is None:
        with ledger.lock():
            if cancelled_mutation(route, ledger):
                return 0
    gates = {row["gate"]: row for row in (route.get("human_gate_bindings") or [])}
    if args.gate not in gates:
        raise SupervisorError(f"route declares no human gate {args.gate!r}")
    predecessor = _gate_predecessor_node(route, args.gate)
    if predecessor is None:
        raise SupervisorError(
            f"route declares no node continuing into human gate {args.gate!r}"
        )
    node_id = str(predecessor["id"])
    # SD-123 (8)(d): `released_by` is derived, not asserted. A registered
    # headless owner may release its own gate -- forbidding it leaves only the
    # 53-minute BLOCKED death -- but it may not sign that release as a person.
    actor_kind = release_actor_kind()
    actor = resolved_released_by(actor_kind, args.actor)
    with ledger.lock():
        if binding is not None:
            resolution = WS.human_gate_resolution(ledger.journal(), args.gate)
            receipt = selected_release_receipt(
                route, args.route, ledger, args.gate, args.decision, binding, resolution)
            if receipt is not None:
                _sync_frame_gate_question(ledger, args.gate, args.jobs)
                print(json.dumps(receipt, sort_keys=True))
                return 0
        if cancelled_mutation(route, ledger):
            if binding is not None:
                raise SupervisorError("release-binding-workflow-no-longer-current")
            return 0
        state = ledger.state()["workflow_state"]
        if state != "BLOCKED_HUMAN_GATE":
            refuse_gate_not_blocked(route, args.gate, state)
        resolution = WS.human_gate_resolution(ledger.journal(), args.gate)
        if binding is not None and resolution.get("status") != "blocked":
            raise SupervisorError("release-binding-gate-not-current")
        assert_release_authority(
            actor_kind, resolution, gates[args.gate], args.gate)
        inline_gate = args.gate in predecessor.get("inline_human_gates", [])
        if inline_gate and args.decision == "proceed":
            WS.require_gate_artifact_current(resolution)
        answers = release_answers(ledger, args.gate, args.decision, getattr(args, "answers", None))
        if answers is not None:
            actor_kind = release_actor_kind(answers)
            actor = resolved_released_by(actor_kind, args.actor)
            assert_release_authority(actor_kind, resolution, gates[args.gate], args.gate)
            answers = {**answers, "actor_kind": actor_kind}
        answered_interview = interview_of_gate(ledger, args.gate) if answers else None
        if args.gate == "frame-review" and args.decision == "proceed" and answers:
            import work_intent
            crossed = work_intent.supervisor_crossing(route, answered_interview, answers)
            if crossed:
                raise SupervisorError(
                    "gate-release-authority-refused: the chosen direction crosses the intent's 안 할 것 ("
                    + "; ".join(crossed) + "); only the person can choose it -- present the registered "
                    "question to the person")
        binding_evidence = selected_release_journal_evidence(
            route, args.gate, args.decision, node_id, binding)
        if args.decision == "proceed":
            ledger.set_workflow_state(
                "RUNNING",
                evidence={"released_gate": args.gate, "released_by": actor,
                          "actor_kind": actor_kind, "decision": "proceed",
                          "answers": answers, **binding_evidence},
                actor="release",
            )
            _sync_frame_gate_question(ledger, args.gate, args.jobs)
            successors = WS.route_successors(route, node_id)
            # No armed record exists for a human-gate node (cmd_arm governs only
            # supervised/monitor continuations), so the successor start is always
            # the declared-external-surface shape of `_start_successor`: the
            # owner conductor itself dispatches the next stage after this call
            # returns. Only the exactly-once claim is this function's job.
            armed_like = {"route_id": route["route_id"], "successor_command": None}
            started = _claim_successors(route, ledger, armed_like, node_id, successors)
            if any(entry.get("created") for entry in started):
                current = ledger.state()["workflow_state"]
                if WS.can_transition(current, "NEXT_REGISTERED"):
                    ledger.set_workflow_state(
                        "NEXT_REGISTERED",
                        evidence={"node": node_id, "successors": successors,
                                  "successor_claims": started, **binding_evidence},
                        actor="release",
                    )
            payload = {"gate": args.gate, "decision": "proceed", "node": node_id,
                      "successors": started,
                      "workflow_state": ledger.state()["workflow_state"]}
        elif args.decision == "revise":
            # BLOCKED_HUMAN_GATE has no direct transition to FAILED_RETRYABLE in
            # the topology registry's workflow_transitions -- both hops
            # (-> RUNNING -> FAILED_RETRYABLE) are declared, so revise takes
            # them in the same lock rather than widening the vocabulary.
            ledger.set_workflow_state(
                "RUNNING",
                evidence={"released_gate": args.gate, "released_by": actor,
                          "actor_kind": actor_kind, "decision": "revise",
                          "answers": answers, **binding_evidence},
                actor="release",
            )
            _sync_frame_gate_question(ledger, args.gate, args.jobs)
            if not inline_gate:
                ledger.set_workflow_state(
                    "FAILED_RETRYABLE",
                    evidence={"gate": args.gate, "released_by": actor,
                              "retry_boundary": "frame", "next_stage": "code-refine",
                              **binding_evidence},
                    actor="release",
                )
            payload = {"gate": args.gate, "decision": "revise", "node": node_id,
                      "retry_boundary": "preview" if inline_gate else "frame",
                      "workflow_state": ledger.state()["workflow_state"]}
        elif args.decision == "stop":
            ledger.set_workflow_state(
                "CANCELLED",
                evidence={"gate": args.gate, "released_gate": args.gate,
                          "released_by": actor, "actor_kind": actor_kind,
                          "abandon_reason": "operator-decision", **binding_evidence},
                actor="release",
            )
            _sync_frame_gate_question(ledger, args.gate, args.jobs)
            payload = {"gate": args.gate, "decision": "stop", "node": node_id,
                      "workflow_state": ledger.state()["workflow_state"]}
        else:
            raise SupervisorError(f"unknown --decision: {args.decision!r}")
        payload["released_by"] = actor
        payload["actor_kind"] = actor_kind
        payload["answers_recorded"] = len((answers or {}).get("answers") or {}) if answers else 0
        # `route_id` lets the depth-0 carrier (`hooks/dispatch-owner-rewake.py`)
        # re-arm its wait on this route's owner from the release output alone,
        # even when the command spelled the route through a shell variable.
        payload["route_id"] = route["route_id"]
        payload.update(ledger_metadata(getattr(args, "jobs", None), ledger))
        if binding is not None:
            payload.update({"route_hash": route["route_hash"],
                            "gate_epoch": binding["gate_epoch"],
                            "request_id": binding["request_id"]})
        record_gate_release(route, args.route, gate=args.gate, decision=args.decision,
                            released_by=actor, actor_kind=actor_kind, answers=answers,
                            request_id=binding["request_id"] if binding else None,
                            gate_epoch=binding["gate_epoch"] if binding else None,
                            receipt=selected_release_public_receipt(payload) if binding else None)
        retire_gate_delivery(route, args.gate, args.jobs)
    record_answered_decisions(route, answered_interview, answers, actor_kind=actor_kind)
    if args.decision == "proceed" and INTERVIEW.answer_releases_gate(actor_kind, args.gate):
        jobs = args.jobs or (None if payload.get("ledger_root_source") == "AGENT_WORKFLOW_ROOT"
                             else default_jobs_path())
        if jobs:
            try:
                continuation = owner_continuation(route, args.route, args.gate, jobs)
            except (SupervisorError, OSError, ValueError) as exc:
                continuation = {"state": "not-started", "reason": str(exc)[:240]}
            if continuation is not None:
                payload["owner_continuation"] = continuation
    print(json.dumps(payload, sort_keys=True))
    return 0


def interview_of_gate(ledger, gate):
    """The interview the gate was raised with, or None; never raises."""
    try:
        return load_interview_artifact(WS.human_gate_resolution(ledger.journal(), gate).get("artifact"))
    except Exception:  # noqa: BLE001 - only the decision record needs it
        return None


def record_answered_decisions(route, interview, answers, *, actor_kind="unknown"):
    """D-87: only actual user answers accepted by this release become user memories.

    `cmd_release` is the one place a frame-review answer is accepted (both
    `release --answers` and `capability-route.py start --answers` reach it), so
    the record is made here and nowhere else. A short bounded child writes the
    records; any failure leaves the original text in the waiting folder and one
    stderr line. The release result, exit code and stdout are never affected.
    """
    if not answers or not interview or actor_kind != "user":
        return
    try:
        import tidy_decisions
        tidy_decisions.record_interview_answers(
            interview, answers, route_id=route.get("route_id", ""),
            cwd=route.get("cwd") or os.getcwd(), actor_kind=actor_kind)
    except BaseException as exc:  # noqa: BLE001 - never change the accepted release
        if isinstance(exc, KeyboardInterrupt):
            raise
        sys.stderr.write(f"[decision] 방향 확인 답의 기억 기록을 건너뜁니다: {type(exc).__name__}\n")


def load_interview_artifact(artifact):
    """The interview at `artifact`, or None when the artifact is something else
    (a legacy frame summary, a directory, a non-JSON file). Unreadable JSON that
    claims to be an interview is an error, not None."""
    if not artifact or artifact == "-":
        return None
    path = Path(str(artifact))
    if not path.is_file() or path.suffix.lower() != ".json":
        return None
    try:
        value = INTERVIEW.load_json_file(path)
    except (OSError, ValueError) as exc:
        raise SupervisorError(f"interview-unreadable: {path}: {exc}") from exc
    if not INTERVIEW.is_interview(value):
        # SD-OPEN-48 (#12): an artifact that calls itself an interview under
        # some other schema (`cairn-frame-interview/v1`, 2026-09-07) used to
        # pass here as "not an interview", so the gate was raised without
        # answers owed and `validate-answers` later refused every real answer
        # with `no such question`. Refuse it where the owner can still fix it.
        foreign = INTERVIEW.foreign_interview_schema(value)
        if foreign is not None:
            raise SupervisorError(
                f"interview-schema-unsupported: {path} declares schema {foreign!r}; the frame "
                f"gate accepts only {INTERVIEW.SCHEMA!r} (write it with the shape "
                "`frame_interview.py answers-template` reads, then `frame_interview.py "
                "validate`), or raise the gate with a plain non-interview artifact")
        return None
    value.setdefault("self_path", str(path))
    return value


def release_answers(ledger, gate, decision, answers_path):
    """The validated answers this release records, or None.

    Whether answers are owed is decided by what the RAISE recorded in the
    journal (`interview`, `questions`), never by re-reading the artifact at
    release time (review round 1, B2: a relative path, a moved file or a
    rewritten round-2 interview each let `proceed` through without answers).
    An interview gate released `proceed` without answers is refused: the
    questions were the point, and a plan written without the answers is the
    guess the interview exists to replace. `revise`/`stop` may carry answers or
    not. Answers offered for a gate whose raise was not an interview are
    refused rather than dropped silently. Validating the answers still needs
    the interview text; when it cannot be read the release is refused, not
    waved through."""
    resolution = WS.human_gate_resolution(ledger.journal(), gate)
    is_interview = bool(resolution.get("interview"))
    if answers_path is None:
        if is_interview and decision == "proceed":
            raise SupervisorError(
                "interview-answers-required: this gate carries "
                f"{resolution.get('questions') or 0} question(s); record the user's "
                "answers with --answers <file> (template: frame_interview.py answers-template)")
        return None
    if not is_interview:
        raise SupervisorError("interview-absent: --answers given but this gate was not raised with an interview")
    interview = load_interview_artifact(resolution.get("artifact"))
    if interview is None:
        raise SupervisorError(
            f"interview-artifact-unreadable: the raise named {resolution.get('artifact')!r} as its "
            "interview and it is no longer a readable interview file; restore it or release with "
            "revise/stop")
    try:
        answers = INTERVIEW.load_json_file(
            answers_path, max_bytes=INTERVIEW.MAX_ANSWERS_BYTES, kind="answers")
    except (OSError, ValueError) as exc:
        raise SupervisorError(f"interview-answers-unreadable: {answers_path}: {exc}") from exc
    errors = INTERVIEW.validate_answers(interview, answers)
    if errors:
        raise SupervisorError("interview-answers-invalid: " + "; ".join(errors))
    return answers


# --- SD-129: the owner waits for the release on a checked, bounded surface ------
#
# SD-123 (8) gave the gate a way to reach a person. It gave the owner nothing to
# wait on: "wait for the release rather than polling or sleeping" was prose, and
# a headless owner has exactly two ways to wait -- poll or exit. Measured on the
# eight real `frame-review` raises before this cycle: three owners released
# their own gate, one wrote an ad-hoc polling script and sat 53 minutes, one
# did not wait at all and spawned `plan` before the release (defect M). This is
# the one checked wait: bounded, read-only, and answered from the same journal
# rule the launch fence uses, so the owner and the fence can never disagree.

AWAIT_RELEASE_EXIT = {"proceed": 0, "blocked": 2, "revise": 3, "stop": 4}
DEFAULT_AWAIT_MAX_SECONDS = 110.0   # one foreground Bash call in an owner turn
MAX_AWAIT_SECONDS = 600.0


def await_release_command(route_path, gate, jobs=None):
    command = (f"python3 <agent-home>/utilities/workflow-supervisor.py await-release "
               f"--route {shlex.quote(str(route_path))} --gate {shlex.quote(str(gate))}")
    if jobs:
        command += f" --jobs {shlex.quote(str(jobs))}"
    return command + f" --max {int(DEFAULT_AWAIT_MAX_SECONDS)}"


def cmd_await_release(args):
    try:
        route = load_route(args.route)
    except SupervisorError:
        print(json.dumps({"route": str(args.route), "gate": args.gate,
                          "status": "error", "reason": "route-unreadable"}, sort_keys=True))
        raise
    ledger = ledger_for(route, getattr(args, "jobs", None))
    gates = {row["gate"]: row for row in (route.get("human_gate_bindings") or [])}
    if args.gate not in gates:
        # Every refusal of this surface prints one typed JSON line on stdout
        # before the exit-64 prose (review round 1, minor 6): an owner script
        # branches on `reason`, not on the message.
        print(json.dumps({"route_id": route["route_id"], "gate": args.gate,
                          **ledger_metadata(getattr(args, "jobs", None), ledger),
                          "status": "error", "reason": "gate-undeclared"}, sort_keys=True))
        raise SupervisorError(f"route declares no human gate {args.gate!r}")
    interval = max(1.0, float(args.interval))
    maximum = min(max(0.0, float(args.max)), MAX_AWAIT_SECONDS)
    started = time.monotonic()
    deadline = started + maximum
    while True:
        # Read-only on purpose: `read_only_state()` never repairs the cache or
        # creates the ledger directory, so a waiting owner mutates nothing.
        resolution = WS.human_gate_resolution(ledger.journal(), args.gate)
        status = resolution["status"]
        if status == "not-raised":
            print(json.dumps({"route_id": route["route_id"], "gate": args.gate,
                              **ledger_metadata(getattr(args, "jobs", None), ledger),
                              "status": "not-raised", "reason": "gate-never-raised"},
                             sort_keys=True))
            raise SupervisorError(
                f"gate-never-raised: {args.gate!r} has no BLOCKED_HUMAN_GATE entry; "
                "raise it with `gate --block --artifact <path>` first"
            )
        if status != "blocked" or time.monotonic() >= deadline:
            break
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    payload = {
        "route_id": route["route_id"], "gate": args.gate, "status": status,
        **ledger_metadata(getattr(args, "jobs", None), ledger),
        "epoch": resolution["epoch"], "waited_seconds": round(time.monotonic() - started, 1),
        "released_by": resolution["released_by"], "actor_kind": resolution["actor_kind"],
        "artifact": resolution["artifact"], "answers": resolution["answers"],
        "workflow_state": ledger.read_only_state()["workflow_state"],
    }
    if status == "proceed":
        payload["successor"] = [str(b.get("node")) for b in route.get("human_gate_bindings") or []
                                if b.get("gate") == args.gate]
    answers_out = getattr(args, "answers_out", None)
    if answers_out and resolution["answers"] is not None and status in ("proceed", "revise"):
        out = Path(answers_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(resolution["answers"], ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(out))
        payload["answers_file"] = str(out)
    print(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    return AWAIT_RELEASE_EXIT[status]


def resource_children(route, ledger):
    """Child resource jobs of this route, from the shared resource-run global index.

    A resource row belongs to this workflow when an armed watch names its run id, or
    when the row's own `route` record resolves to this route id. Visibility is a
    requirement, so an unreadable index degrades to the armed set rather than to
    silence.
    """
    armed_keys = set()
    armed_rows = read_resource_watches(ledger)
    for armed in armed_rows:
        if armed.get("predecessor_id") and armed.get("resource_registry"):
            armed_keys.add((str(Path(armed["resource_registry"]).resolve(strict=False)),
                            armed["predecessor_id"]))
    armed_runs = set()
    for registry_path, run_id in armed_keys:
        armed_runs.add(run_id)
        try:
            armed_runs.update(json.loads(Path(registry_path).read_text(encoding="utf-8")).get("runs") or ())
        except (OSError, ValueError, AttributeError, TypeError):
            pass  # reported below, per armed run

    def may_be_ours(run):
        """The index holds every run of this account. A run's record names its route by the route
        file, which carries the route id, so only this route's runs are observed (log, process,
        progress). A route file under any other name is still opened by the check below."""
        name = Path(str(run.get("route") or "")).stem
        return run.get("run_id") in armed_runs or name == route["route_id"] or bool(
            name and not name.startswith("rt-"))
    try:
        rows, _diagnostics = RR.scan(keep=may_be_ours)
    except Exception:
        rows = []
    unique = {}
    for row in rows:
        run_id = row.get("run_id")
        registry_path = str(Path(row.get("registry_path") or "").resolve(strict=False))
        key = (registry_path, run_id)
        owned = key in armed_keys
        if not owned and registry_path in {path for path, _ in armed_keys}:
            owned = True
        if not owned and row.get("route"):
            try:
                owned = json.loads(
                    Path(str(row["route"])).read_text(encoding="utf-8")
                ).get("route_id") == route["route_id"]
            except (OSError, ValueError):
                owned = False
        if owned:
            unique[key] = row
    # A child the global index has not seen yet is still this workflow's child: read it
    # from the registry the armed watch already names, so the fallback carries real
    # identity instead of the word "unknown".
    for armed in armed_rows:
        run_id = armed.get("predecessor_id")
        registry_key = str(Path(armed.get("resource_registry") or "").resolve(strict=False))
        key = (registry_key, run_id)
        if not run_id or key in unique or not armed.get("resource_registry"):
            continue
        registry = Path(armed["resource_registry"])
        try:
            row = (json.loads(registry.read_text(encoding="utf-8")).get("runs")
                   or {}).get(run_id)
            unique[key] = RR.normalize_run(run_id, row, registry)
            unique[key]["index_state"] = "registry-direct"
        except Exception:
            unique[key] = {"run_id": run_id, "liveness": "unknown",
                              "registry_path": str(registry),
                              "state_evidence": {"reason": "resource-registry-unreadable"}}
    for registry_path, run_id in sorted(armed_keys - set(unique)):
        unique[(registry_path, run_id)] = {"run_id": run_id, "registry_path": registry_path,
            "liveness": "unknown", "state_evidence": {"reason": "not-in-resource-run-index"}}
    return [unique[key] for key in sorted(unique)]


def _stage_projection(route, node_states):
    """Current running nodes and the declared-but-not-yet-satisfied next stage.

    Shared by `status` and `survey` so both report the same stage projection from the
    same node-state dict, instead of two independently maintained copies drifting apart.
    """
    running = sorted(node for node, row in node_states.items() if row.get("state") == "RUNNING")
    next_stage = sorted({successor
                         for node, row in node_states.items()
                         if row.get("state") == "STAGE_SUCCEEDED"
                         for successor in WS.route_successors(route, node)
                         if node_states.get(successor, {}).get("state") != "STAGE_SUCCEEDED"})
    if not next_stage:
        satisfied = {node for node, row in node_states.items()
                     if row.get("state") == "STAGE_SUCCEEDED"}
        next_stage = sorted({
            node["id"] for node in route.get("nodes", [])
            if node["id"] not in node_states
            and set(node.get("depends_on") or []) <= satisfied
        })
    return running, next_stage


def _status_outcome(route, route_file):
    from capability_route_close import outcome_path
    try:
        outcome = json.loads(outcome_path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if (isinstance(outcome, dict) and outcome.get("route_id") == route.get("route_id")
            and outcome.get("route_hash") == route.get("route_hash")):
        return outcome
    return {}


def _closed_terminal_projection(outcome, gates, node_states):
    """Read-only proof that a closed route's exact terminal gate is current."""
    if not gates or outcome.get("terminal_gate_proven") is not True:
        return False
    if any(str(row.get("state", "")).startswith("FAILED")
           or row.get("state") == "RUNNING" for row in node_states.values()):
        return False
    return route_module().terminal_gate_proven(gates) is True


def _status_registry(jobs):
    """The registry status reads once: `(path, rows)`, or `(None, None)` when it cannot be read."""
    try:
        path = jobs or default_jobs_path()
        return path, _registry_rows(path)
    except (OSError, ValueError, SupervisorError):
        return None, None


def _status_owner(route, jobs, rows=None):
    """Read-only owner projection from the actual registry, including initial execution."""
    try:
        # A status caller can itself be an older owner; newest registered owner wins.
        if rows is None:
            rows = _registry_rows(jobs or default_jobs_path())
        owners = [row for row in rows if row["meta"].get("dispatch_depth") == "1"
                  and row["meta"].get("worker_type") != "frame"
                  and route["route_id"] in (row["meta"].get("owner_route_id"),
                                           row["meta"].get("route_id"))]
        if not owners:
            return {"attempt_id": None, "liveness": "unknown", "reason": "owner-not-registered"}
        # A late terminal row from the predecessor cannot displace its replacement.
        attempts = {}
        for row in owners:
            attempt = row["meta"].get("attempt_id")
            if attempt:
                attempts[attempt] = row  # dict order preserves first registration
        if not attempts:
            return {"attempt_id": None, "liveness": "unknown", "reason": "owner-not-registered"}
        row = next(reversed(attempts.values()))
        meta = row["meta"]
        from dispatch_contract import attempt_process_quiescence
        observed = attempt_process_quiescence(meta, terminal_receipt=row["status"] not in {"open", "running"})
        owner = {"attempt_id": meta.get("attempt_id"), "registry_status": row["status"],
                 "liveness": {"live": "live", "quiescent": "ended"}.get(observed.state, "unknown"),
                 "reason": observed.reason, "current_stage": meta.get("route_node"),
                 "last_activity": row.get("time")}
        if row["status"] == "done" and not verdict_pass(meta):
            from dispatch_completion_join import network_cause_line
            from dispatch_replacement import network_wait_recorded
            if cause := network_cause_line(meta):
                owner["network_cause"] = cause
                owner["replacement_waits_for_network"] = network_wait_recorded(
                    jobs or default_jobs_path(), meta.get("attempt_id"))
        return owner
    except (OSError, ValueError, SupervisorError) as exc:
        return {"attempt_id": None, "liveness": "unknown", "reason": type(exc).__name__}


def owner_completion_delivery(route, route_file, jobs_path, rows=None):
    """Where each owner completion record of this route stands, read only.

    One entry per latest depth-1 owner row that asked for delivery: its record's state, why it is
    not delivered (`undelivered` while the record is open and the route is closed; the expiry
    reason once expired) and the recipient session's first eight characters. None when the
    registry or a record cannot be read; status never fails for it. ``rows`` are the registry rows
    the caller already read from ``jobs_path``."""
    try:
        latest = {}
        for row in (_registry_rows(jobs_path) if rows is None else rows):
            meta = row["meta"]
            if (meta.get("attempt_id") and meta.get("dispatch_depth") == "1"
                    and meta.get("worker_type") == "owner" and meta.get("delivery_intent") == "1"
                    and route["route_id"] in (meta.get("owner_route_id"), meta.get("route_id"))):
                latest[meta["attempt_id"]] = meta
        if not latest:
            return []
        closed = route_module().outcome_path(route_file).is_file()
        result = []
        for attempt_id, meta in latest.items():
            record = PENDING.read(Path(jobs_path).resolve().parent, meta.get("parent_sid", ""),
                                  meta.get("delivery_id", ""))
            if not isinstance(record, dict):
                continue
            state = record.get("state")
            if state in PENDING.OPEN_STATES:
                reason = "undelivered" if closed else "-"
            else:
                reason = record.get("expiry_reason") or "-"
            result.append({"attempt_id": attempt_id, "delivery_id": record.get("delivery_id"),
                           "state": state, "reason": reason,
                           "recipient": str(meta.get("parent_sid", ""))[:8]})
        return result
    except (OSError, ValueError, KeyError, TypeError, SupervisorError, PENDING.PendingDeliveryError):
        return None


def _memory_delivery(route, rows, attempt=None, *, route_file=None, jobs_path=None):
    """Which saved preferences each attempt's stored prompt carried, why, and their state now (read-only).

    The evidence is the prompt file the launcher keeps next to the attempt's log. It is written before the
    process starts, so each entry also says whether the attempt launched; a pruned or unreadable prompt or
    log is that attempt's own result and never stops the others. An explicit attempt whose settled row was
    moved to the registry archive is read from there, without restoring it. Whether a record still qualifies
    is judged for that attempt's own labels (from the route status loaded) and worktree.

    The copy is read and judged the way the work basis panel and the resume assembly do
    (``worker_bootstrap.read_kept_input`` and ``kept_input_evidence``): the same log folder check, digest,
    strict UTF-8, start evidence and older-copy bounds. ``evidence`` is that judgement's word; an
    ``unknown-*`` entry lists no record, which means unknown, not zero.
    """
    import worker_bootstrap as WB
    identity = route["route_id"]
    rows = list(rows or ())
    if attempt and jobs_path and not any(row["meta"].get("attempt_id") == attempt for row in rows):
        try:
            from dispatch_registry_archive import archived_rows
            rows += [row for row in map(_registry_row, archived_rows(jobs_path, "attempt_id=" + attempt)) if row]
        except (OSError, ValueError):
            pass
    seen, report = set(), []
    for row in reversed(rows):   # the newest row of an attempt carries its latest facts
        meta = row["meta"]
        aid = meta.get("attempt_id")
        if (not aid or aid in seen or identity not in (meta.get("route_id"), meta.get("owner_route_id"))
                or (attempt and aid != attempt)):
            continue
        seen.add(aid)
        data, kept, mtime = WB.read_kept_input(jobs_path, meta, slug=row.get("slug"))   # bytes and time of one file
        judged = WB.kept_input_evidence(data, kept, meta, aid, request=WB._route_request_of(meta))
        entry = {"attempt_id": aid, "node": meta.get("route_node"), "harness": meta.get("harness"),
                 "unit": meta.get("unit"), "launched": WB.attempt_launch_evidence(meta),
                 "evidence": judged["evidence"], "records": [],
                 "prompt": {"kept": "kept", "missing": "prompt-not-kept"}.get(kept, "prompt-unreadable")}
        if judged["records"]:
            try:
                labels = list(WB._work_style_labels(SimpleNamespace(
                    worker_type=meta.get("worker_type"), unit=meta.get("unit"),
                    route_file=str(route_file or meta.get("route_file") or ""), owner_route_binding=None)))
            except Exception:
                labels = None
            states = WB.memory_record_states(
                judged["records"], datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
                labels=labels, worktree=row.get("worktree"),
                evidence=judged.get("delivered_evidence", judged["evidence"]))
            entry["records"] = [{k: v for k, v in item.items() if k != "body"} | {"state": states[item["id"]]}
                                for item in judged["records"]]
        report.append(entry)
    report.reverse()
    return report


def cmd_status(args):
    jobs = getattr(args, "jobs", None)
    given_attempt = getattr(args, "attempt", None)
    if not args.route and not given_attempt:
        raise SupervisorError("status needs --route, or --attempt alone to find its route")
    if getattr(args, "memory", False) or given_attempt:
        import worker_bootstrap as WB
        refusal = WB.memory_reader_refusal()
        if refusal:
            raise SupervisorError(refusal)
    try:   # an attempt id resolves through the same registry/archive lookup `--route` already accepts
        route_file = route_module().resolve_route_argument(args.route or given_attempt, jobs)
    except ValueError as exc:
        raise SupervisorError(str(exc)) from exc
    if not args.route and not Path(route_file).is_file():
        raise SupervisorError(f"unknown attempt {given_attempt}: no registry row names a route for it")
    route = load_route(route_file)
    ledger = ledger_for(route, jobs)
    state = ledger.read_only_state()
    armed = read_armed(ledger)
    terminal_nodes = WS.route_terminal_nodes(route)
    gates = terminal_gate_state(route, jobs)
    node_states = state["nodes"]
    claims = ledger.claims()
    failed = {node: row for node, row in node_states.items()
              if str(row.get("state", "")).startswith("FAILED")}
    running, next_stage = _stage_projection(route, node_states)
    outcome = _status_outcome(route, route_file)
    closed_complete = _closed_terminal_projection(outcome, gates, node_states)
    derived = WS.derive_workflow_state(
        node_states, terminal_nodes,
        terminal_gates_passed=bool(gates) and all(row["passed"] for row in gates.values()),
        pending_claims=len(claims),
    )
    if closed_complete:
        derived = "COMPLETE"
        running, next_stage = [], []
    registry_path, registry_rows = _status_registry(jobs)
    owner = _status_owner(route, jobs, rows=registry_rows)
    if registry_path and route.get("capability", "").startswith("autopilot-"):
        from dispatch_replacement import unchanged_failure_continuation
        if continuation := unchanged_failure_continuation(registry_path, route=route):
            owner["unchanged_failure_continuation"] = continuation
    displayed_state = "COMPLETE" if closed_complete else state["workflow_state"]
    if (not closed_complete and not failed and owner.get("liveness") == "live"
            and owner.get("registry_status") in {"open", "running"}
            and displayed_state in {"CREATED", "READY", "COMPLETE"}):
        # A live owner runs a turn. After an earlier turn COMPLETE, a follow-up
        # owner is still work in progress; the top value must not read as done.
        # The journal and the derived state keep their own values.
        was_starting = displayed_state in {"CREATED", "READY"}
        displayed_state = "RUNNING"
        if was_starting:
            derived = "RUNNING"
        if not running:
            node = owner.get("current_stage")
            declared = {entry["id"] for entry in route.get("nodes") or ()}
            running = [node] if node in declared else (list(declared) if len(declared) == 1 else ["_owner"])
            next_stage = [node for node in next_stage if node not in running]
    from capability_route_close import parent_acceptance_fields
    close_fields = parent_acceptance_fields(outcome)
    payload = {
        "route_id": route["route_id"],
        "route_file": str(Path(route_file).resolve()),
        "capability": route.get("capability"),
        "capability_mode": route.get("capability_mode"),
        "effective_intensity": route.get("effective_intensity"),
        "workflow_state": displayed_state,
        "owner": owner,
        "owner_attempt_id": owner.get("attempt_id"),
        "journal_workflow_state": state["workflow_state"],
        "derived_workflow_state": derived,
        "updated_at": state["updated_at"],
        "current_stage": sorted(running),
        "next_stage": next_stage,
        "terminal_nodes": terminal_nodes,
        "terminal_gates": gates,
        "human_gate_bindings": route.get("human_gate_bindings") or [],
        "failure_reason": {node: row.get("evidence", {}).get("reason")
                           for node, row in failed.items()} or None,
        "nodes": node_states,
        "armed": {node: {"kind": row.get("continuation_kind"),
                         "predecessor_kind": row.get("predecessor_kind"),
                         "predecessor_id": row.get("predecessor_id"),
                         "successors": row.get("successors"),
                         "successor_external": row.get("successor_external")}
                  for node, row in armed.items()},
        "resource_watches": [{"node": row.get("node"),
                              "predecessor_id": row.get("predecessor_id"),
                              "resource_registry": row.get("resource_registry"),
                              "operation_id": (row.get("resource_operation") or {}).get("operation_id")}
                             for row in read_resource_watches(ledger)],
        "claims": claims,
        "resource_children": resource_children(route, ledger),
        **ledger_metadata(jobs, ledger),
        **close_fields,
    }
    # The registry `owner` was read from (`--jobs`, else the default one), read once for both.
    payload["owner_completion_delivery"] = (
        owner_completion_delivery(route, route_file, registry_path, rows=registry_rows)
        if registry_rows is not None else None)
    from dispatch_attempt_policy import provider_failure_kind
    provider_failures = []
    identity = (route["route_id"], route.get("route_hash"))
    for row in registry_rows or ():
        if row["status"] != "done":
            continue
        meta = row["meta"]
        if identity not in ((meta.get("route_id"), meta.get("route_hash")),
                            (meta.get("owner_route_id"), meta.get("owner_route_hash"))):
            continue
        kind = provider_failure_kind(meta.get("provider_failure_kind"))
        if kind:
            provider_failures.append({"attempt_id": meta.get("attempt_id"), "node": meta.get("route_node"),
                                      "harness": meta.get("harness"), "provider_failure_kind": kind})
    if provider_failures:
        payload["provider_failures"] = provider_failures
    # A stage selected at `top` that ran below it, and a review leg that turned off its named tier.
    from model_profile import (ANOTHER_MODEL, TIER_NOTE_KEY, lowered_review_notes, top_stage_selected,
                               top_stage_tier_notes)
    tier_notes = []
    if any(top_stage_selected(node) for node in route.get("nodes") or ()):
        from dispatch_degradation import route_rows as degradation_rows
        tier_notes = top_stage_tier_notes(
            route, rows=[row["meta"] for row in registry_rows or ()],
            degradations=degradation_rows(route["route_id"], jobs=registry_path))
    tier_notes += lowered_review_notes(route, rows=[row["meta"] for row in registry_rows or ()])
    if tier_notes:
        payload["tier_notes"] = tier_notes
    try:  # what the owner types for a next step it runs itself, or what that command still lacks
        import worker_bootstrap as WB
        steps = {node["id"]: WB.human_run_step(route, route_file, node, jobs)
                 for node in route.get("nodes") or () if node.get("id") in next_stage}
    except Exception:
        steps = {}
    payload["next_steps"] = {node: line for node, line in steps.items() if line}
    if getattr(args, "memory", False) or getattr(args, "attempt", None):
        payload["memory_delivery"] = _memory_delivery(route, registry_rows, given_attempt,
                                                      route_file=route_file, jobs_path=registry_path)
        if given_attempt and not payload["memory_delivery"]:
            raise SupervisorError(f"attempt {given_attempt} is not an attempt of route {route['route_id']}")
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        # 11-20: a unit route has no intensity; `effective_intensity` stays in the record and in `--json`.
        label = (payload['capability'] if payload['capability'] == "unit"
                 else f"{payload['capability']}/{payload['capability_mode']} {payload['effective_intensity']}")
        print(f"route      {payload['route_id']} ({label})")
        workflow_label = close_fields.get("close_label") or f"{payload['workflow_state']} (derived {derived})"
        print(f"workflow   {workflow_label}")
        print(f"owner      {owner.get('attempt_id') or '-'} {owner.get('liveness')} reason={owner.get('reason')}")
        if owner.get("network_cause"):
            print(f"cause      {owner['network_cause']}" + (
                " Its replacement starts once the server answers again."
                if owner.get("replacement_waits_for_network") else ""))
        if continuation := owner.get("unchanged_failure_continuation"):
            import notice_text
            if continuation["state"] == "started":
                line = notice_text.text("completion.unchanged_failure_continued",
                                        "Continued once after FAIL with no source changes.")
            else:
                line = notice_text.text("notice.unchanged_failure_waiting_for_parent",
                    "The owner ended FAIL without changing source. Its route is waiting for the parent to continue it.")
            print(f"note       {line}")
        print(f"stage      current={payload['current_stage'] or '-'} "
              f"next={payload['next_stage'] or '-'}")
        for line in payload["next_steps"].values():
            print(f"next step  {line}")
        if (owner.get("liveness") == "live"
                and owner.get("registry_status") in {"open", "running"}
                and owner.get("current_stage") in payload["next_steps"]):
            print("note       owner is live — the owner closes its own stage")
        print(f"terminal   {terminal_nodes} gates="
              f"{ {k: v['passed'] for k, v in gates.items()} }")
        for child in payload["resource_children"]:
            print(f"resource   {child.get('run_id')} {child.get('liveness')} "
                  f"class={child.get('resource_class')} log={child.get('log_path')}")
        if payload["failure_reason"]:
            print(f"failure    {payload['failure_reason']}")
        for item in payload["owner_completion_delivery"] or []:
            if item["state"] in PENDING.OPEN_STATES or item["state"] == "expired":
                print(f"delivery   {item['attempt_id']} {item['state']} {item['reason']}")
        for item in tier_notes:
            print(f"tier       {item['node']} {item[TIER_NOTE_KEY]}"
                  + (" (off its producer's or paired review's model)" if item.get("reason") == ANOTHER_MODEL else ""))
        for line in _memory_delivery_lines(payload.get("memory_delivery") or []):
            print(line)
    return 0


def _memory_delivery_lines(entries):
    """The text form of ``_memory_delivery``. An unknown copy lists no record, which is not "0 records",
    so it says ``records unknown`` instead of a count."""
    lines = []
    for entry in entries:
        launch = {True: "launch attested", False: "prepared only, never launched",
                  None: "launch not recorded"}[entry["launched"]]
        counted = ("records unknown" if entry["evidence"].startswith("unknown")
                   else f"{len(entry['records'])} record(s)")
        lines.append(f"memory     {entry['attempt_id']} {entry['node'] or '-'} {entry['harness'] or '-'}: "
                     f"{counted}, prompt {entry['prompt']}, {launch}, evidence {entry['evidence']}")
        for item in entry["records"]:
            lines.append(f"           {item['id']} [{item['form']}] {item['why'] or 'matched: (not recorded)'}"
                         f" -> {item['state']}")
    return lines


def cmd_complete(args):
    route = load_route(args.route)
    ledger = ledger_for(route, getattr(args, "jobs", None))
    compute_observations = resource_failure_observations(ledger)
    terminal_nodes = WS.route_terminal_nodes(route)
    if not terminal_nodes:
        raise SupervisorError("route declares no terminal node")
    with ledger.lock():
        if cancelled_mutation(route, ledger):
            return 0
        state = ledger.state()
        gates = terminal_gate_state(route, getattr(args, "jobs", None))
        unproven = {node: row for node, row in gates.items() if row.get("passed") is not True}
        unproven.update({node: {"passed": False, "reason": "missing-terminal-gate"}
                         for node in terminal_nodes if node not in gates})
        if unproven:
            print(json.dumps({"complete": False, "reason": "terminal-gate-unproven",
                              **ledger_metadata(getattr(args, "jobs", None), ledger),
                              "unproven": unproven,
                              "workflow_state": state["workflow_state"]}, sort_keys=True))
            return 3
        import resource_failure_resolution
        resource_failure_resolution.reconcile(route, ledger, gates,
            getattr(args, "jobs", None) or ledger.root.parent.parent / "jobs.log", route_module(),
            compute_observations=compute_observations)
        ledger.complete(terminal_nodes, gates)
    print(json.dumps({"complete": True, **ledger_metadata(getattr(args, "jobs", None), ledger),
                      "terminal_nodes": terminal_nodes,
                      "workflow_state": ledger.state()["workflow_state"]}, sort_keys=True))
    return 0


def cmd_recover_gate_delivery(args):
    """Preview, or explicitly apply, one exact unreleasable gate expiry."""
    route = load_route(args.route)
    raw_jobs_path = Path(args.jobs).expanduser()
    try:
        # Use the same authority validation as every workflow reader/writer;
        # importantly, inspect the caller's spelling before resolving it so a
        # symlink cannot disappear into an apparently regular target.
        WS.ledger_root_for(raw_jobs_path)
    except WS.WorkflowStateError as exc:
        raise SupervisorError(
            f"gate-delivery-recovery-refused: {exc}"
        ) from exc
    jobs_path = raw_jobs_path.resolve(strict=True)
    if args.raise_epoch < 1:
        raise SupervisorError("gate-delivery-recovery-refused: raise-epoch-invalid")
    rows = _registry_rows(jobs_path)
    latest = {}
    for row in rows:
        attempt_id = row["meta"].get("attempt_id")
        if attempt_id:
            latest[attempt_id] = row
    owner = latest.get(args.source_attempt_id)
    if owner is None:
        raise SupervisorError("gate-delivery-recovery-refused: source-attempt-missing")
    meta = owner["meta"]
    if (
        owner["status"] != "done" or meta.get("dispatch_depth") != "1"
        or meta.get("worker_type") != "owner"
        or meta.get("registered_worker") != "1"
        or meta.get("execution_surface") != "registered-headless"
    ):
        raise SupervisorError("gate-delivery-recovery-refused: source-owner-not-terminal")
    if route["route_id"] not in (meta.get("owner_route_id"), meta.get("route_id")):
        raise SupervisorError("gate-delivery-recovery-refused: source-route-mismatch")
    if meta.get("owner_route_hash") and meta["owner_route_hash"] != route.get("route_hash"):
        raise SupervisorError("gate-delivery-recovery-refused: source-route-hash-mismatch")
    if meta.get("owner_route_file") and Path(meta["owner_route_file"]).resolve(strict=False) \
            != Path(args.route).resolve(strict=False):
        raise SupervisorError("gate-delivery-recovery-refused: source-route-file-mismatch")
    recipient_key = meta.get("parent_sid") or ""
    kind = meta.get("parent_completion_delivery") or ""
    if recipient_key != args.recipient or kind not in PENDING.RECIPIENT_KINDS:
        raise SupervisorError("gate-delivery-recovery-refused: recipient-or-kind-mismatch")
    for attempt_id, row in latest.items():
        other = row["meta"]
        if attempt_id == args.source_attempt_id or row["status"] == "done":
            continue
        if other.get("dispatch_depth") == "1" and route["route_id"] in (
            other.get("owner_route_id"), other.get("route_id")
        ):
            raise SupervisorError("gate-delivery-recovery-refused: route-owner-still-live")
    expected_id = gate_delivery_id(recipient_key, route["route_id"], args.gate,
                                    args.source_attempt_id, args.raise_epoch - 1)
    if expected_id != args.delivery_id:
        raise SupervisorError("gate-delivery-recovery-refused: delivery-id-mismatch")
    ledger = ledger_for(route, jobs_path)
    resolution = WS.human_gate_resolution(ledger.journal(), args.gate)
    if resolution["status"] == "not-raised" or resolution["epoch"] != args.raise_epoch:
        raise SupervisorError("gate-delivery-recovery-refused: raise-epoch-mismatch")
    current_gate = currently_blocked_gate(ledger)
    if current_gate not in (None, args.gate):
        raise SupervisorError("gate-delivery-recovery-refused: different-live-gate")
    root = jobs_path.parent
    record = PENDING.read(root, recipient_key, args.delivery_id)
    if record is None:
        raise SupervisorError("gate-delivery-recovery-refused: delivery-missing")
    receipt = record.get("receipt")
    if not isinstance(receipt, dict):
        raise SupervisorError("gate-delivery-recovery-refused: receipt-invalid")
    if receipt.get("kind") == HUMAN_GATE.KIND:
        try:
            normalized = HUMAN_GATE.validate_receipt(
                receipt, jobs=jobs_path, expected_thread_id=recipient_key,
                expected_epoch=int(record.get("session_generation") or 0),
                expected_attempts={args.source_attempt_id},
                expected_sealed_batch_id=(meta.get("managed_sealed_batch_id")
                                          or receipt.get("sealed_batch_id")),
                validate_live=False,
            )
            HUMAN_GATE.validate_digest(normalized, record.get("receipt_digest"))
        except (HUMAN_GATE.HumanGateReceiptError, ValueError) as exc:
            raise SupervisorError(
                "gate-delivery-recovery-refused: strict-receipt-invalid"
            ) from exc
        if (
            normalized.get("route_id") != route["route_id"]
            or normalized.get("route_hash") != route.get("route_hash")
            or normalized.get("gate") != args.gate
            or normalized.get("gate_epoch") != args.raise_epoch
            or normalized.get("owner_attempt_id") != args.source_attempt_id
            or normalized.get("pending_delivery_id") != args.delivery_id
            or normalized.get("job_registry") != str(jobs_path)
            or normalized.get("route_node") != _gate_route_node(route, args.gate)
        ):
            raise SupervisorError("gate-delivery-recovery-refused: strict-receipt-identity")
        expected_receipt_digest = HUMAN_GATE.digest(normalized)
        expected_revision = f"human-gate:{args.gate}:{args.raise_epoch}"
    else:
        children = receipt.get("children")
        child = children[0] if isinstance(children, list) and len(children) == 1 else {}
        if (
            receipt.get("parent_attempt_id") != args.source_attempt_id
            or receipt.get("job_registry") != str(jobs_path)
            or child.get("attempt_id") != args.source_attempt_id
            or child.get("required_action") != f"human-gate:{args.gate}"
        ):
            raise SupervisorError("gate-delivery-recovery-refused: legacy-receipt-identity")
        expected_receipt_digest = PENDING._canonical_receipt_digest(receipt)
        expected_revision = f"human-gate:{args.gate}"
    revision = (record.get("row_revisions") or {}).get(args.source_attempt_id)
    if revision != expected_revision:
        raise SupervisorError("gate-delivery-recovery-refused: receipt-row-mismatch")
    expected = {
        "recipient_kind": kind,
        "attempt_ids": [args.source_attempt_id],
        "parent_attempt_id": args.source_attempt_id,
        "route_id": route["route_id"],
            "route_node": _gate_route_node(route, args.gate),
        "receipt_digest": expected_receipt_digest,
        "row_revisions": {args.source_attempt_id: expected_revision},
    }
    result = PENDING.expire_recovery(
        root, recipient_key, args.delivery_id, expected=expected,
        actor=args.actor, reason=args.reason, apply=args.apply,
    )
    result.update({"eligible": True, "apply": bool(args.apply), "route_id": route["route_id"],
                   "gate": args.gate, "delivery_id": args.delivery_id,
                   "recipient": recipient_key, "recipient_kind": kind,
                   "source_attempt_id": args.source_attempt_id,
                   "raise_epoch": args.raise_epoch,
                   **ledger_metadata(jobs_path, ledger)})
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    return 0


# --------------------------------------------------------------------------------
# survey: read-only, root-scoped "what is stuck" report
# --------------------------------------------------------------------------------

def _iso_to_epoch(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def resource_liveness_readonly(armed):
    """Read-only liveness for a resource predecessor: registry parse + `classify_identity()`
    only. Never calls `runner().settle()` -- settling can persist terminal state, which a
    read-only survey must not do."""
    registry_path = armed.get("resource_registry")
    if not registry_path:
        return {"liveness": "unknown", "reason": "resource-registry-not-recorded"}
    try:
        data = json.loads(Path(registry_path).read_text(encoding="utf-8"))
        row = (data.get("runs") or {}).get(armed.get("predecessor_id"))
    except (OSError, ValueError) as exc:
        return {"liveness": "unknown", "reason": f"resource-registry-unreadable:{exc}"}
    if not isinstance(row, dict):
        return {"liveness": "unknown", "reason": "resource-run-absent"}
    liveness, _current, reason = RR.classify_identity(row)
    return {"liveness": liveness, "reason": reason}


def predecessor_liveness_readonly(armed):
    """Read-only liveness for either predecessor kind, without settling anything.

    `registered_evidence()` is already a pure read (jobs-registry parse plus a live PID
    probe), so it is reused as-is; only the resource path needed a settle-free variant.
    """
    if armed.get("predecessor_kind") == "resource":
        info = resource_liveness_readonly(armed)
        return {"kind": "resource", "liveness": info["liveness"], "reason": info["reason"]}
    evidence = registered_evidence(armed)
    if not evidence.get("terminal"):
        liveness = "working"
    elif evidence.get("quiescent") is False:
        liveness = "working"
    else:
        liveness = "exited"
    return {"kind": "registered", "liveness": liveness, "reason": evidence.get("reason")}


def _has_claim_or_progress(node_states, claims, node_id, successors):
    """A claim naming this predecessor/successor pair, or any recorded successor node
    state at all, both mean something already owns the advance -- read-only, no exact
    predecessor-identity recomputation required."""
    for row in claims.values():
        if isinstance(row, dict) and row.get("predecessor") == node_id and row.get("successor") in successors:
            return True
    return any((node_states.get(successor) or {}).get("state") for successor in successors)


def _diagnostic_row(diagnostic):
    """A malformed/unreadable route candidate stays visible as its own `unknown` row --
    D-2 discovery drops it silently today; survey must not repeat that silence."""
    location = diagnostic.get("location")
    return {
        "route_id": None, "route_file": diagnostic.get("path"), "location": location,
        "read_only": location in route_module()._LEGACY_LOCATIONS if location else None,
        "closed": None, "route_read": {"status": "unknown", "reason": diagnostic.get("reason")},
        "workflow_state": "unknown", "derived_workflow_state": "unknown",
        "current_stage": [], "next_stage": [], "terminal_nodes": [],
        "terminal_gate_proven": None, "terminal_gates": {},
        "armed": {}, "claims": {},
        "evidence_freshness": {"newest_at": None, "age_seconds": None, "stale": True},
        "risk": {"tier": "unknown", "score": 0, "reasons": [diagnostic.get("reason")]},
    }


def _survey_route_row(route_row, stale_after_seconds, now):
    """One ranked survey row for one route candidate `route_status()` already found.

    Re-reads the route file (read-only) for its node graph, recomputes the terminal
    gate live through the shared `capability-route.py` seam (never from a stored outcome
    sidecar -- a pre-existing v2 sidecar has no gate fields at all), and derives workflow
    state through `WorkflowLedger.read_only_state()`, which mutates nothing.
    """
    path = route_row["route_file"]
    try:
        route = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(route, dict) or "route_id" not in route or "nodes" not in route:
            raise ValueError("route-malformed-missing-required-keys")
    except (OSError, ValueError) as exc:
        return {
            "route_id": route_row.get("route_id"), "route_file": path,
            "location": route_row.get("location"), "read_only": route_row.get("read_only"),
            "closed": route_row.get("closed"),
            "route_read": {"status": "unknown", "reason": f"route-unreadable:{exc}"},
            "workflow_state": "unknown", "derived_workflow_state": "unknown",
            "current_stage": [], "next_stage": [], "terminal_nodes": [],
            "terminal_gate_proven": None, "terminal_gates": {},
            "armed": {}, "claims": {},
            "evidence_freshness": {"newest_at": None, "age_seconds": None, "stale": True},
            "risk": {"tier": "unknown", "score": 0, "reasons": [f"route-unreadable:{exc}"]},
        }

    terminal_nodes = WS.route_terminal_nodes(route)
    gates = route_module().terminal_gate_observation(route)
    proven = route_module().terminal_gate_proven(gates)

    ledger = ledger_for(route, None)
    ledger_state = ledger.read_only_state()
    entries = ledger.journal()
    armed = read_armed(ledger)
    resource_armed = read_resource_watches(ledger)
    claims = ledger.claims()
    node_states = ledger_state.get("nodes", {})

    reasons = []
    ledger_known = True
    if not ledger_state.get("ledger_dir_exists"):
        ledger_known = False
        reasons.append("ledger-absent")
    elif ledger_state.get("journal_unreadable"):
        ledger_known = False
        reasons.append("ledger-unreadable")
    elif route.get("route_hash") and any(
            entry.get("route_hash") and entry.get("route_hash") != route.get("route_hash")
            for entry in entries):
        ledger_known = False
        reasons.append("route-hash-mismatch")

    candidates = [t for t in (
        [_iso_to_epoch(ledger_state.get("updated_at"))]
        + [_iso_to_epoch(row.get("armed_at")) for row in armed.values()]
        + [_iso_to_epoch(row.get("armed_at")) for row in resource_armed]
        + [_iso_to_epoch(row.get("claimed_at")) for row in claims.values() if isinstance(row, dict)]
    ) if t is not None]
    newest_epoch = max(candidates) if candidates else None
    age_seconds = (now - newest_epoch) if newest_epoch is not None else None
    stale = bool(ledger_known and entries and age_seconds is not None
                and age_seconds > stale_after_seconds)
    if stale:
        ledger_known = False
        reasons.append("evidence-stale")
    evidence_freshness = {
        "newest_at": (
            datetime.fromtimestamp(newest_epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            if newest_epoch is not None else None
        ),
        "age_seconds": age_seconds,
        "stale": stale,
    }

    if ledger_known:
        workflow_state = ledger_state.get("workflow_state", "CREATED")
        running, next_stage = _stage_projection(route, node_states)
        journal_workflow_state = workflow_state
        closed_complete = _closed_terminal_projection(_status_outcome(route, path), gates, node_states)
        derived = WS.derive_workflow_state(
            node_states, terminal_nodes,
            terminal_gates_passed=bool(gates) and proven is True,
            pending_claims=len(claims))
        if closed_complete:
            workflow_state, derived, running, next_stage = "COMPLETE", "COMPLETE", [], []
    else:
        workflow_state, derived, running, next_stage = "unknown", "unknown", [], []
        journal_workflow_state = None

    open_gate = ledger_known and workflow_state == "BLOCKED_HUMAN_GATE"

    armed_out = {}
    any_abandoned = False
    abandoned_external = False
    any_active = False
    for node_id, row in armed.items():
        if ledger_known:
            liveness_info = predecessor_liveness_readonly(row)
            claimed_or_progressed = _has_claim_or_progress(
                node_states, claims, node_id, row.get("successors") or [])
        else:
            liveness_info = {"liveness": "unknown", "reason": "ledger-unknown"}
            claimed_or_progressed = False
        successor_external = bool(row.get("successor_external"))
        armed_out[node_id] = {
            "continuation_kind": row.get("continuation_kind"),
            "predecessor_kind": row.get("predecessor_kind"),
            "predecessor_id": row.get("predecessor_id"),
            "predecessor_liveness": liveness_info.get("liveness"),
            "successors": row.get("successors") or [],
            "successor_external": successor_external,
            "claimed_or_progressed": claimed_or_progressed,
        }
        settled = node_states.get(node_id, {}).get("state") in (
            "STAGE_SUCCEEDED", "FAILED_TERMINAL", "CANCELLED")
        if (ledger_known and not open_gate and not settled
                and row.get("continuation_kind") == "supervised"
                and liveness_info.get("liveness") == "exited"
                and not claimed_or_progressed):
            any_abandoned = True
            abandoned_external = abandoned_external or successor_external
        if liveness_info.get("liveness") == "working" or claimed_or_progressed:
            any_active = True

    resource_watches_out = []
    for row in resource_armed:
        if ledger_known:
            liveness_info = predecessor_liveness_readonly(row)
        else:
            liveness_info = {"liveness": "unknown", "reason": "ledger-unknown"}
        resource_watches_out.append({"node": row.get("node"),
            "predecessor_id": row.get("predecessor_id"),
            "resource_registry": row.get("resource_registry"),
            "operation_id": (row.get("resource_operation") or {}).get("operation_id"),
            "predecessor_liveness": liveness_info.get("liveness"),
            "successors": row.get("successors") or []})
        if liveness_info.get("liveness") == "working":
            any_active = True

    reasons_out = list(reasons)
    if any_abandoned:
        tier = "abandoned"
        score = 10 + (5 if abandoned_external else 0)
        reasons_out.append("supervised-predecessor-exited-unclaimed")
        if abandoned_external:
            reasons_out.append("successor-external")
    elif route_row.get("closed") and proven is False:
        tier, score = "closure-mismatch", 8
        reasons_out.append("closed-with-unproven-terminal-gate")
    elif (not route_row.get("closed")) and terminal_nodes and proven is False and ledger_known:
        tier, score = "stale-open", 5
        reasons_out.append("open-with-unproven-terminal-gate")
    elif any_active:
        tier, score = "active-or-owned", 3
        reasons_out.append("live-predecessor-or-claimed-successor")
    elif open_gate:
        tier, score = "parked", 2
        reasons_out.append("blocked-human-gate")
    elif proven is True and (route_row.get("closed") or derived == "COMPLETE"):
        tier, score = "complete", 0
        reasons_out.append("terminal-gate-proven")
    elif not ledger_known:
        tier, score = "unknown", 1
    else:
        tier, score = "unknown", 0
        reasons_out.append("no-actionable-risk-signal")

    row = {
        "route_id": route.get("route_id"), "route_file": path,
        "location": route_row.get("location"), "read_only": route_row.get("read_only"),
        "closed": route_row.get("closed"), "route_read": {"status": "ok", "reason": None},
        "workflow_state": workflow_state, "derived_workflow_state": derived,
        "journal_workflow_state": journal_workflow_state,
        "current_stage": running, "next_stage": next_stage, "terminal_nodes": terminal_nodes,
        "terminal_gate_proven": proven, "terminal_gates": gates,
        "armed": armed_out, "resource_watches": resource_watches_out, "claims": claims,
        "evidence_freshness": evidence_freshness,
        "risk": {"tier": tier, "score": score, "reasons": reasons_out},
    }
    if "duplicate_locations" in route_row:
        row["duplicate_locations"] = route_row["duplicate_locations"]
    return row


def _survey_sort_key(row):
    risk = row["risk"]
    return (RISK_TIER_RANK.get(risk["tier"], len(RISK_TIER_ORDER)), -risk["score"],
            row.get("route_id") or "", row["route_file"])


def cmd_survey(args):
    if args.stale_after_seconds <= 0:
        raise SupervisorError("--stale-after-seconds must be a positive float")
    artifact_root = Path(args.artifact_root).resolve()
    diagnostics = []
    route_rows = route_module().route_status(str(artifact_root), diagnostics=diagnostics)
    now = time.time()
    rows = [_survey_route_row(row, args.stale_after_seconds, now) for row in route_rows]
    rows.extend(_diagnostic_row(diagnostic) for diagnostic in diagnostics)
    rows.sort(key=_survey_sort_key)
    payload = {
        "schema_version": SURVEY_SCHEMA_VERSION,
        "artifact_root": str(artifact_root),
        "ledger_root": str(WS.default_ledger_root()),
        "completion_root": str(
            route_module().resolve_dispatch_state_root(route_module().resolve_agent_home())
            / "completion"
        ),
        "stale_after_seconds": args.stale_after_seconds,
        "rows": rows,
        "diagnostics": diagnostics,
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        for row in rows:
            print(f"{row['risk']['tier']:16} score={row['risk']['score']:<3} "
                  f"{row.get('route_id') or row['route_file']} "
                  f"workflow={row['workflow_state']} closed={row['closed']} "
                  f"reasons={row['risk']['reasons']}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="workflow-supervisor", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True,
                                parser_class=functools.partial(argparse.ArgumentParser, allow_abbrev=False))

    arm = sub.add_parser("arm", help="register a continuation watch for one node")
    arm.add_argument("--route", required=True)
    arm.add_argument("--node", required=True)
    arm.add_argument("--predecessor-kind", required=True, choices=PREDECESSOR_KINDS)
    arm.add_argument("--predecessor-id", required=True)
    arm.add_argument("--resource-registry")
    arm.add_argument("--jobs")
    arm.add_argument("--successor-command", help="JSON argv array that starts the next stage")
    arm.add_argument("--successor-external", action="store_true",
                     help="another checked surface owns the successor start; recorded explicitly")
    arm.add_argument("--successor-cwd")
    arm.add_argument("--successor-log")
    arm.add_argument("--artifact-base", help="directory the node's declared outputs live under")
    arm.add_argument("--monitor-evidence")

    poll = sub.add_parser("poll", help="evaluate every armed watch once")
    poll.add_argument("--route", required=True)
    poll.add_argument("--jobs")

    watch = sub.add_parser("watch", help="poll until terminal or the bounded deadline")
    watch.add_argument("--route", required=True)
    watch.add_argument("--jobs")
    watch.add_argument("--ready-fd", type=int, help=argparse.SUPPRESS)
    watch.add_argument("--max", type=float, default=3600.0)
    watch.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL)

    gate = sub.add_parser("gate", help="record or release a declared human gate")
    gate.add_argument("--route", required=True)
    gate.add_argument("--gate", required=True)
    gate.add_argument("--by")
    gate.add_argument("--jobs", help="canonical registry path (default: dispatch state root)")
    gate.add_argument("--artifact", default="-",
                      help="path to the artifact a person reviews at this gate; "
                           "carried in the delivery record, never its contents. "
                           "Required with --block, and \"-\" is not accepted "
                           "there; --release ignores it")
    group = gate.add_mutually_exclusive_group(required=True)
    group.add_argument("--release", action="store_true")
    group.add_argument("--block", action="store_true")

    release = sub.add_parser("release", help="resolve a declared human gate: proceed, revise, or stop")
    release.add_argument("--route", required=True)
    release.add_argument("--gate", required=True)
    release.add_argument("--decision", required=True, choices=("proceed", "revise", "stop"))
    release.add_argument("--actor")
    release.add_argument("--expected-route-hash",
                         help="require the selected route hash to match under the workflow ledger lock")
    release.add_argument("--expected-gate-epoch", type=int,
                         help="require the selected human-gate raise epoch to remain current")
    release.add_argument("--request-id",
                         help="private selected-action id for an idempotent, recoverable release receipt")
    release.add_argument("--answers",
                         help="frame interview answers file (frame_interview.py answers-template); "
                              "required for --decision proceed when the gate artifact is an interview")
    release.add_argument("--jobs",
                         help="canonical registry, used to retire the gate's pending "
                              "delivery record; without it retirement is skipped and a "
                              "released gate keeps being announced by the sweep")

    await_release = sub.add_parser(
        "await-release",
        help="bounded, read-only wait for a raised human gate to be released "
             "(exit 0 proceed, 2 still blocked, 3 revise, 4 stop)")
    await_release.add_argument("--route", required=True)
    await_release.add_argument("--gate", required=True)
    await_release.add_argument("--jobs")
    await_release.add_argument("--max", type=float, default=DEFAULT_AWAIT_MAX_SECONDS,
                               help=f"seconds to wait before exit 2 (clamped to {int(MAX_AWAIT_SECONDS)})")
    await_release.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL)
    await_release.add_argument("--answers-out",
                               help="write the recorded interview answers here (owner-owned path) "
                                    "so `frame_interview.py render-intent` can consume them")

    status = sub.add_parser("status", help="portable workflow/stage/resource projection")
    status.add_argument("--route", help="route ID or route file (optional with --attempt)")
    status.add_argument("--jobs")
    status.add_argument("--json", action="store_true")
    status.add_argument("--memory", action="store_true",
                        help="also list the saved preferences each attempt's prompt carried, why, and their state now")
    status.add_argument("--attempt", help="one attempt id: lists its memory; alone it finds the attempt's route")

    complete = sub.add_parser("complete", help="verify terminal gates, then close the workflow")
    complete.add_argument("--route", required=True)
    complete.add_argument("--jobs")

    recover = sub.add_parser("recover-gate-delivery",
                             help="preview or atomically expire one unreleasable gate delivery")
    recover.add_argument("--route", required=True)
    recover.add_argument("--gate", required=True)
    recover.add_argument("--delivery-id", required=True)
    recover.add_argument("--recipient", required=True)
    recover.add_argument("--source-attempt-id", required=True)
    recover.add_argument("--raise-epoch", required=True, type=int)
    recover.add_argument("--actor", required=True)
    recover.add_argument("--reason", required=True)
    from dispatch_contract import inherited_jobs_argument
    recover.add_argument("--jobs", **inherited_jobs_argument())
    recover.add_argument("--apply", action="store_true")

    survey = sub.add_parser("survey", help="read-only, root-scoped abandoned/stuck workflow report")
    survey.add_argument("--artifact-root", required=True)
    survey.add_argument("--stale-after-seconds", type=float, default=DEFAULT_STALE_AFTER_SECONDS)
    survey.add_argument("--json", action="store_true")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    handler = {
        "arm": cmd_arm, "poll": cmd_poll, "watch": cmd_watch, "gate": cmd_gate,
        "release": cmd_release, "await-release": cmd_await_release,
        "status": cmd_status, "complete": cmd_complete, "recover-gate-delivery": cmd_recover_gate_delivery,
        "survey": cmd_survey,
    }[args.command]
    return handler(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (SupervisorError, WS.WorkflowStateError) as exc:
        if getattr(exc, "next_step", None) is not None:
            print(json.dumps({"complete": False, "reason": exc.code, "detail": str(exc),
                              "next_step": exc.next_step}, ensure_ascii=False))
            raise SystemExit(3)
        print(f"workflow-supervisor: {exc}", file=sys.stderr)
        raise SystemExit(64)
