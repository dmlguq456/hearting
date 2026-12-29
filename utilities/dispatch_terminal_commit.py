#!/usr/bin/env python3
"""Durable, forward-only terminal settlement primitives (SD-120/121)."""
from __future__ import annotations

import hashlib
import fcntl
import functools
import importlib.util
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from contextlib import ExitStack, contextmanager

import artifact_lifecycle
import route_identity
import route_lineage
from route_plan import is_depth0_leg
from route_form import one_shot_review_nodes, serial_attempt_route
import dispatch_contract
import dispatch_lock_order
from dispatch_attempt_policy import verdict_pass

_TOPOLOGY = None

TERMINAL_RESULTS = frozenset({"completed", "recoverable", "needs-owner", "ineligible"})
TERMINAL_REASONS = frozenset({
    "route-identity-unverified", "terminal-marker-not-current", "child-not-quiescent",
    "producer-binding-required", "producer-binding-mismatch", "route-close-failed",
    "producer-finalize-failed", "transaction-conflict", "recovery-unavailable",
})
CLEANUP_VERDICTS = frozenset({"allowed", "denied-operation", "denied-target",
                              "denied-route", "denied-cycle", "denied-expired", "denied-consumed"})


@dataclass(frozen=True)
class CleanupVerdict:
    verdict: str
    detail: str = ""

_DETAIL_REASON_MAP = {
    "owner-route-mismatch": "route-identity-unverified",
    "terminal-attempt-not-pass": "terminal-marker-not-current",
    "child-not-terminal": "child-not-quiescent",
    "active-retry": "child-not-quiescent",
    "active-review-lease": "producer-finalize-failed",
}


def producer_lifecycle_applies(route: Mapping[str, Any]) -> bool:
    """Return whether the canonical topology declares producer lifecycle here."""
    global _TOPOLOGY
    if not isinstance(route, Mapping):
        return False
    if _TOPOLOGY is None:
        topology_spec = importlib.util.spec_from_file_location(
            "terminal_capability_topology",
            Path(__file__).resolve().parents[1] / "tools" / "capability_topology.py",
        )
        if topology_spec is None or topology_spec.loader is None:
            return False
        _TOPOLOGY = importlib.util.module_from_spec(topology_spec)
        topology_spec.loader.exec_module(_TOPOLOGY)
    capability = route.get("capability")
    mode = _TOPOLOGY.current_mode(capability, route.get("capability_mode", "default"))
    registry = _TOPOLOGY.load_registry(Path(__file__).resolve().parents[1] / "capabilities" / "topologies.json")
    manifest = json.loads((Path(__file__).resolve().parents[1] / "harness-manifest.json").read_text(encoding="utf-8"))
    known = ((capability, mode) in _TOPOLOGY.recipe_keys(registry)
             and (capability, mode) in _TOPOLOGY.expected_recipe_keys(manifest))
    lifecycle = registry.get("producer_lifecycle", {})
    intensity = route.get("effective_intensity", "standard")
    intensity_key = intensity if intensity in {"direct", "quick"} else "standard+"
    return bool(known and lifecycle.get("contract") == "artifact-producer/v1"
                and lifecycle.get("by_intensity", {}).get(intensity_key, {}).get("finalize"))

_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
CONTRACT = "producer_binding_v1"


class TerminalCommitError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class ProducerBindingResult:
    status: str
    path: Path
    binding: Optional[Mapping[str, Any]] = None
    digest: Optional[str] = None
    replay: bool = False

    def __getitem__(self, key: str) -> Any:
        return {"status": self.status, "path": self.path, "binding": self.binding,
                "digest": self.digest, "replay": self.replay}[key]


@dataclass(frozen=True)
class TerminalCommitRequest:
    route_file: Path
    owner_attempt_id: str
    jobs: Path
    artifact_root: Path
    owner_handoff: Optional[Mapping[str, Any]] = None
    campaign_goal: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class TerminalProof:
    status: str
    reason: Optional[str] = None
    detail: Optional[str] = None


@dataclass(frozen=True)
class TerminalCommitResult:
    result: str
    reason: Optional[str] = None
    detail: Optional[str] = None
    terminal_nodes: tuple[str, ...] = ()
    envelope_text: Optional[str] = None
    shared_publication: Optional[Mapping[str, Any]] = None
    next_step: Optional[Mapping[str, Any]] = None
    campaign_goal: Optional[Mapping[str, Any]] = None


def _default_close_route(route, route_file, **kwargs):
    module = _route_module()
    kwargs.setdefault("allow_unproven", False)
    return module.close_route(route, route_file, **kwargs)


def _producer_operation(operation, *args, **kwargs):
    import artifact_admission
    import artifact_producer
    try:
        return operation(*args, **kwargs)
    except (artifact_producer.ProducerError, artifact_admission.AdmissionBusy,
            artifact_admission.AdmissionRecoveryRequired) as exc:
        # Publication can commit before producer bookkeeping does. Preserve
        # the transaction checkpoint so exact recovery can finish that cycle.
        raise TerminalCommitError("producer-finalize-failed", str(exc)) from exc


def _default_finalize_exact_cycle(root, *, cycle_id, expected_binding, **kwargs):
    import artifact_producer
    return _producer_operation(artifact_producer.finalize_exact_cycle,
        root, cycle_id=cycle_id, expected_binding=expected_binding, **kwargs)


def _default_seal_envelope(**kwargs):
    return _seal_owner_envelope(**kwargs)


def _default_shared_publication(root, *, cycle_id):
    import artifact_producer
    return artifact_producer.completed_spec_publication(root, cycle_id=cycle_id, settle=True)


@dataclass(frozen=True)
class TerminalCommitServices:
    close_route: Any = _default_close_route
    finalize_exact_cycle: Any = _default_finalize_exact_cycle
    seal_envelope: Any = _default_seal_envelope
    crash_after: Optional[str] = None
    shared_publication: Any = _default_shared_publication


@dataclass(frozen=True)
class CleanupScope:
    artifact_root: Path
    route_id: str
    allowed_targets: tuple[Path, ...] = ()
    owner_attempt_id: str = ""
    route_hash: str = ""
    terminal_commit_id: str = ""
    claim_id: str = ""
    intent_id: str = ""
    cycle_id: Optional[str] = None
    allowed_write_roots: tuple[Path, ...] = ()
    allowed_read_roots: tuple[Path, ...] = ()
    allowed_recovery_targets: tuple[Path, ...] = ()
    allowed_operations: tuple[str, ...] = ("partial-report", "final-report", "close-forward-recovery",
                                            "finalize-forward-recovery", "read", "verify")
    expires_at: Optional[float] = None
    one_use: bool = True
    consumed: bool = False
    scope_digest: str = ""


def terminal_slot(artifact_root: Path, route_id: str, owner_attempt_id: str) -> Path:
    return Path(artifact_root).resolve() / ".runtime" / "terminal-commits" / "v1" / _component(route_id, "route") / _component(owner_attempt_id, "owner")


def terminal_commit_error_evidence(exc: "TerminalCommitError", *, route_file: Path | None,
                                   route_id: str, owner_attempt_id: str) -> dict[str, str]:
    """Best-effort next-action fields for a `TerminalCommitError` a session
    supervisor's top-level handler is about to report (D2).

    Never raises: a handler that is already reporting one failure must not
    be able to fail a second time while trying to explain the first. The
    terminal slot path is the one place that failure's own attempt records
    (`_record_attempt`) already live, so it is exactly the "next action"
    evidence a human or later reader needs -- read-only, no mutation here.
    """
    evidence = {"code": exc.code, "detail": (exc.detail or "")[:240]}
    try:
        if route_file is None:
            return evidence
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        evidence["terminal_slot"] = str(terminal_slot(Path(route["artifact_root"]), route_id, owner_attempt_id))
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        pass
    return evidence


def _atomic_json(path: Path, value: Mapping[str, Any], *, exclusive: bool = False) -> None:
    data = _canonical(dict(value)) + b"\n"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if exclusive:
        _write_exclusive(path, data)
        return
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.replace(temp, path)
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally:
        try: temp.unlink()
        except OSError: pass


def terminal_marker_digest(markers: list[Mapping[str, Any]]) -> str:
    fields = ("node_id", "attempt_id", "completion_gate", "marker_digest", "evidence_digest")
    rows = []
    for row in markers:
        if not all(isinstance(row.get(key), str) and row[key] for key in fields):
            raise TerminalCommitError("terminal-marker-not-current", "terminal-identity-incomplete")
        rows.append([row[key] for key in fields])
    rows.sort(key=lambda row: row[0])
    if len({row[0] for row in rows}) != len(rows):
        raise TerminalCommitError("terminal-marker-not-current", "duplicate-terminal-node")
    return _digest(_canonical(rows))


def terminal_commit_id(*, route_id: str, route_hash: str, owner_attempt_id: str,
                       marker_digest: str, producer_digest: str) -> str:
    return _digest(_canonical([route_id, route_hash, owner_attempt_id, marker_digest, producer_digest]))


def _commit_state_path(request: TerminalCommitRequest) -> Path:
    try:
        route_id = json.loads(Path(request.route_file).read_text(encoding="utf-8")).get("route_id", request.route_file.stem)
    except (OSError, ValueError, TypeError):
        route_id = request.route_file.stem
    return terminal_slot(request.artifact_root, route_id, request.owner_attempt_id) / "terminal-commit.json"


def _record_attempt(request: TerminalCommitRequest, reason: str, detail: str = "",
                    evidence: Optional[str] = None) -> None:
    # One record per distinct refusal. A caller that keeps retrying a settlement
    # which keeps failing the same way bumps that record's count and last time
    # instead of adding a file per retry; concurrent writers may drop a count.
    slot = _commit_state_path(request).parent / "attempts"
    event = hashlib.sha256(f"{reason}:{detail}".encode()).hexdigest()
    path = slot / f"{event}.json"
    now = time.time_ns()
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    previous = previous if isinstance(previous, dict) else {}
    count, first = previous.get("count"), previous.get("first_ns")
    record = {"reason": reason, "detail": detail, "event": event,
              "count": (count if isinstance(count, int) and count > 0 else 0) + 1,
              "first_ns": first if isinstance(first, int) else now, "last_ns": now}
    # The evidence a held refusal stands on (see `_finalize_refusal_evidence`);
    # a later refusal without one never erases what an earlier observation saw.
    stored_evidence = evidence if evidence is not None else previous.get("evidence")
    if isinstance(stored_evidence, str) and stored_evidence:
        record["evidence"] = stored_evidence
    _atomic_json(path, record)


def last_owner_refusal(request: TerminalCommitRequest, *, observer=None) -> Optional[dict[str, Any]]:
    """Read the newest valid refusal for this exact owner transaction only."""
    directory = _commit_state_path(request).parent / "attempts"
    if observer is not None:
        observer("file", directory)
    directory_fd = None
    try:
        if not getattr(os, "O_NOFOLLOW", 0) or not getattr(os, "O_DIRECTORY", 0):
            return None
        directory_fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        entries = sorted(os.listdir(directory_fd))
    except OSError:
        if directory_fd is not None:
            os.close(directory_fd)
        return None
    valid = []
    try:
        for name in entries[:4096]:
            if not re.fullmatch(r"[0-9a-f]{64}\.json", name):
                continue
            if observer is not None:
                observer("file", directory / name)
            fd = None
            try:
                before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode):
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                             dir_fd=directory_fd)
                opened = os.fstat(fd)
                if ((not stat.S_ISREG(opened.st_mode))
                        or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                        or opened.st_size > 64 * 1024):
                    continue
                with os.fdopen(os.dup(fd), "rb") as stream:
                    raw = stream.read(64 * 1024 + 1)
                if len(raw) > 64 * 1024:
                    continue
                after = os.fstat(fd)
                if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                    continue
                record = json.loads(raw.decode("utf-8"))
                if not isinstance(record, dict):
                    continue
                reason, detail = record.get("reason"), record.get("detail")
                count, last_ns, event = record.get("count"), record.get("last_ns"), record.get("event")
                first_ns = record.get("first_ns")
                if (not isinstance(reason, str) or not reason or not isinstance(detail, str)
                        or isinstance(count, bool) or not isinstance(count, int) or count < 1
                        or isinstance(first_ns, bool) or not isinstance(first_ns, int) or first_ns < 0
                        or isinstance(last_ns, bool) or not isinstance(last_ns, int) or last_ns < first_ns
                        or event != Path(name).stem
                        or hashlib.sha256(f"{reason}:{detail}".encode()).hexdigest() != event):
                    continue
                remediation = None
                if (reason == "output-invalid"
                        or (reason == "producer-finalize-failed" and detail.startswith("output-invalid:"))):
                    remediation = ("Correct the reported locator, add an existing self-exclusion marker to that exact "
                                   "payload directory, or move it outside the cycle; the next completion join judges closure again "
                                   "and the same files give the same result.")
                evidence = record.get("evidence")
                if not (isinstance(evidence, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", evidence)):
                    evidence = None  # an old or foreign value is no evidence; the record still counts
                valid.append((last_ns, name, {
                    "reason": reason, "detail": detail, "count": count, "last_ns": last_ns,
                    "record_path": str(directory / name), "remediation": remediation,
                    "evidence": evidence,
                }))
            except (OSError, ValueError, TypeError, UnicodeError):
                continue
            finally:
                if fd is not None:
                    os.close(fd)
        if not valid:
            return None
        return max(valid, key=lambda item: (item[0], item[1]))[2]
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


@contextmanager
def _jobs_lock(jobs: Path):
    """Hold the canonical registry lock for the claim/state publication fence."""
    lock_path = Path(f"{jobs}.lock")
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        # PRD §13.53.4(3): rank 2 of the canonical table. Declaring it here is
        # what makes "the producer lock is never held when the jobs lock is
        # taken" a checked property rather than a comment.
        try:
            with dispatch_lock_order.acquired("jobs"):
                yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


_STATES = ("claimed", "route-closed", "producer-finalized", "not-applicable", "owner-envelope-sealed")
_STATE_INDEX = {name: index for index, name in enumerate(_STATES)}


def _advance_state(path: Path, commit_id: str, expected_from: str, to_state: str,
                   receipts: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    # State publication is a small CAS, separate from producer work. The
    # producer lock has been released before any caller reaches this point.
    with (path.parent / "state.lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            # Rank 6 of the canonical table: declaring it is what makes "this
            # CAS is taken only after the producer lock was released" checkable
            # rather than a comment two modules away.
            with dispatch_lock_order.acquired("terminal-commit-state"):
                return _advance_state_locked(path, commit_id, expected_from, to_state, receipts)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _advance_state_locked(path: Path, commit_id: str, expected_from: str, to_state: str,
                          receipts: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    if to_state not in _STATE_INDEX or expected_from not in _STATE_INDEX:
        raise TerminalCommitError("recovery-unavailable", "invalid-state")
    current = json.loads(path.read_text(encoding="utf-8"))
    if current.get("terminal_commit_id") != commit_id:
        raise TerminalCommitError("transaction-conflict", str(path))
    actual = current.get("state")
    if actual == to_state:
        return current
    if actual != expected_from:
        if _STATE_INDEX.get(actual, -1) > _STATE_INDEX[expected_from]:
            return current
        raise TerminalCommitError("recovery-unavailable", f"state:{actual}:{expected_from}")
    updated = dict(current)
    updated["state"] = to_state
    if receipts:
        updated.setdefault("receipts", {}).update(dict(receipts))
    _atomic_json(path, updated)
    return updated


def _in_root_regular(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        return resolved.is_file() and not path.is_symlink() and (resolved == root or root in resolved.parents)
    except OSError:
        return False


def _placed(candidate: Path) -> Path:
    """Follow the producer's recorded placement: an earlier release's finalize may have
    moved a loose terminal report (``artifacts/final_report.md`` ->
    ``artifacts/plans/final_report.md``) after its completion marker named the old path."""
    try:
        from artifact_producer import resolve_placed_output
        return resolve_placed_output(candidate)
    except Exception:
        return candidate


def select_primary_artifact(route: Mapping[str, Any], gates: Mapping[str, Any],
                            binding: Optional[Mapping[str, Any]], *, artifact_root: Path) -> Optional[Path]:
    root = Path(artifact_root).resolve()
    explicit = (binding or {}).get("primary") or (binding or {}).get("primary_artifact")
    if isinstance(explicit, str):
        candidate = _placed(Path(explicit))
        if candidate.is_absolute() and _in_root_regular(candidate, root) and candidate.stat().st_size:
            return candidate.resolve()
    official = _official_spec_primary(root, route, binding)
    if official is not None:
        return official
    contract = route.get("workflow_contract") or {}
    declared = contract.get("terminal_nodes")
    if not isinstance(declared, list) or not declared:
        return None
    candidates = []
    for node_id in declared:
        row = gates.get(node_id)
        evidence = row.get("evidence") if isinstance(row, Mapping) else None
        if isinstance(evidence, str):
            candidate = _placed(Path(evidence))
            if candidate.is_absolute() and _in_root_regular(candidate, root) and candidate.stat().st_size:
                candidates.append(candidate.resolve())
    return candidates[0] if len(candidates) == 1 else (candidates[0] if candidates else None)


def _official_spec_primary(root, route, binding):
    if route.get("capability") != "autopilot-spec" or not (binding or {}).get("cycle_id"):
        return None
    import artifact_producer
    record = artifact_producer.read_cycle_record(root, binding["cycle_id"])
    return (artifact_producer.official_spec_primary_path(root, record, route)
            if record is not None else None)


def _publication_observation(request, route, binding):
    if binding is None:
        return None
    import artifact_producer
    publication = artifact_producer.completed_spec_publication(
        request.artifact_root, cycle_id=binding["cycle_id"])
    return publication if publication.get("status") != "not-applicable" else None


def _completed_result(request, services, route, binding, terminal_nodes, envelope, detail=None):
    publication = None
    if binding is not None:
        observed = getattr(services, "shared_publication", _default_shared_publication)(
            request.artifact_root, cycle_id=binding["cycle_id"])
        publication = observed if observed.get("status") != "not-applicable" else None
        if publication is not None and getattr(services, "crash_after", None) == "admission-after":
            raise RuntimeError("crash-after-admission")
    # The summary is sealed after the publication attempt, so the one delivery
    # names a publication that did not happen instead of holding the closure.
    slot = _commit_state_path(request).parent
    try:
        sealed = json.loads((slot / "owner-envelope.json").read_text(encoding="utf-8"))
        primary = sealed.get("primary_path") if isinstance(sealed, Mapping) else None
    except (OSError, ValueError):
        primary = None
    if isinstance(primary, str):
        _seal_completion_summary(request, route, primary, slot, publication=publication)
    return TerminalCommitResult("completed", None, detail, terminal_nodes, envelope, publication)


def _seal_owner_envelope(*, request: TerminalCommitRequest, route: Mapping[str, Any],
                         commit_id: str, gates: Mapping[str, Any], binding: Optional[Mapping[str, Any]],
                         slot: Path, terminal_nodes: tuple[str, ...]) -> Optional[str]:
    selected_binding = dict(binding or {})
    owner_hint = (request.owner_handoff or {}).get("primary")
    # Producer cycles select the hint once, before the immutable terminal
    # claim, and persist only a payload-validated primary in the binding.  Do
    # not let envelope sealing re-introduce an ignored private or late hint.
    if (not producer_lifecycle_applies(route) and "primary" not in selected_binding
            and isinstance(owner_hint, str)):
        selected_binding["primary"] = owner_hint
    primary = select_primary_artifact(route, gates, selected_binding, artifact_root=request.artifact_root)
    if primary is None:
        return None
    first_digest = _digest(primary.read_bytes())
    second_digest = _digest(primary.read_bytes())
    if first_digest != second_digest:
        raise TerminalCommitError("recovery-unavailable", "primary-changed-before-envelope")
    text = f"artifact: {primary}\nverdict: PASS\nblocker: none\n"
    txt_path = slot / "owner-envelope.txt"
    try:
        _write_exclusive(txt_path, text.encode())
    except FileExistsError:
        if txt_path.read_bytes() != text.encode():
            raise TerminalCommitError("transaction-conflict", str(txt_path))
    meta = {"content_digest": _digest(text.encode()), "primary_path": str(primary),
            "primary_digest": second_digest, "terminal_commit_id": commit_id,
            "owner_attempt_id": request.owner_attempt_id, "terminal_nodes": list(terminal_nodes)}
    _atomic_json(slot / "owner-envelope.json", meta, exclusive=not (slot / "owner-envelope.json").exists())
    return text


def _leg_items(request, route, primary):
    """What the items files beside the report and the current qa-stage evidence say about the leg's
    `done_when` (route_plan.route_leg_items), or None; a read that fails only leaves it out."""
    try:
        import route_plan
        return route_plan.route_leg_items(route, primary, jobs=request.jobs)
    except Exception:  # noqa: BLE001 -- an unreadable items file leaves the summary as it was
        return None


def _seal_completion_summary(request, route, primary, slot, *, publication=None) -> None:
    """Write-once runtime close text beside the envelope (WORKFLOW §0.5); never fails the commit."""
    try:
        import work_intent
        if (slot / work_intent.SUMMARY_NAME).exists():
            return
        from dispatch_owner_input import completion_corrections
        assessment = owner = row = None
        if work_intent.requested_owner(route):
            # Only work that asked for an owner harness can differ from it; the owner row names
            # the harness and model that ran, and without it the summary omits that line.
            try:
                from dispatch_completion_join import exact_attempt_row
                owner = exact_attempt_row(Path(request.jobs), request.owner_attempt_id).metadata
            except Exception:  # noqa: BLE001
                owner = None
        # A finished review whose subject did not pass: an audit, or any owner that
        # closed on a review disposition (`수정 후 병합`, route_authority.handoff_search).
        try:
            row = owner
            if row is None:
                from dispatch_completion_join import exact_attempt_row
                row = exact_attempt_row(Path(request.jobs), request.owner_attempt_id).metadata
            if row.get("reconcile_reason") == "completed-audit-with-findings":
                assessment = "FAIL"
            elif row.get("worker_type") != "owner":
                # A unit route's leg: its FAIL handoff with a readable report reads as PASS plus this
                # assessment (the same reading as an audit's), left in the exact log and the row.
                from codex_dispatch_terminal import inspect_terminal_attempt
                view = inspect_terminal_attempt(row.get("log_file"), worktree=route["cwd"],
                    artifact_root_metadata=route.get("artifact_root"), worker_type=row.get("worker_type"),
                    artifact_binding=row)
                if view.get("assessment_verdict") == "FAIL":
                    assessment = "FAIL"
        except Exception:  # noqa: BLE001 -- an unreadable row only leaves the assessment unnamed
            assessment = None
        import review_seen
        import unit_ephemeral
        t = work_intent.ui_translator()
        seen = (review_seen.summary_line(route, request.jobs, request.owner_attempt_id, t)
                if route.get("capability") == "unit" else "")
        if unit_ephemeral.is_scratch_root(route.get("artifact_root")):
            # An ephemeral unit route: the answer itself is what the caller is given.
            text = unit_ephemeral.answer_summary(route, primary, head=t("completion.head"), seen=seen)
        else:
            from dispatch_replacement import unchanged_failure_continuation
            continuation = unchanged_failure_continuation(request.jobs, route=route)
            text = work_intent.completion_summary(route, primary, route_file=request.route_file,
                                                  cost=_completion_cost(request, route),
                                                  corrections=completion_corrections(request.jobs, request.owner_attempt_id),
                                                  assessment=assessment, owner=owner,
                                                  spec=_spec_line(request, route, primary, publication, t),
                                                  tier_notes=_tier_notes(request, route),
                                                  same_model=_same_model_reviews(request, route),
                                                  leg_items=_leg_items(request, route, primary), seen=seen,
                                                  review=(None if assessment == "FAIL"
                                                          else _review_need(request, route, row)),
                                                  correction=_correction(request, route),
                                                  continued_failure=bool(continuation and continuation['state'] == 'started'))
        if text:
            _write_exclusive(slot / work_intent.SUMMARY_NAME, text.encode())
    except Exception:  # noqa: BLE001 -- an existing or unrenderable summary keeps the delivery as it was
        return


def _spec_line(request, route, primary, publication, t) -> str:
    """`work_intent.spec_line` for this close: the outcome's head, the report and its cycle's `pipeline_summary.md`."""
    import work_intent
    try:
        from capability_route_close import outcome_path
        head = json.loads(outcome_path(request.route_file).read_text(encoding="utf-8")).get("head_commit")
    except Exception:  # noqa: BLE001 -- an unread outcome still leaves the publication to name
        head = None
    cycle = next((folder for folder in Path(primary or "").parents if folder.name == "artifacts"), None)
    return work_intent.spec_line(route, head, publication, (primary, cycle and cycle / "pipeline_summary.md"), t)


def _review_need(request, route, owner) -> Optional[dict]:
    """What the close says about an independent review of code this work committed: `{"passed": True}` when the
    route's own implementation reviews passed, else the product `lines` it changed and the recorded tier
    (`profile`) of the owner that made them alone on that tier's own model. Where a review started beside the
    work already passed on this branch, `lines` are those changed after the commit it saw (`since_pass`). None
    when there is no such commit or a fact cannot be read."""
    try:
        from capability_route_close import outcome_path
        from route_form import one_shot_owner
        outcome = json.loads(outcome_path(request.route_file).read_text(encoding="utf-8"))
        head = outcome.get("head_commit")
        if route.get("capability") != "autopilot-code" or not head or head == route.get("source_commit"):
            return None
        from review_source_subject import is_implementation_review
        reviews = [node["id"] for node in route.get("nodes") or () if is_implementation_review(route, node)]
        if reviews and _reviews_passed(request.jobs, outcome.get("review_independence") or {}, reviews):
            return {"passed": True}
        import deliverables
        common = route["source_repository"]["git_common_dir"]["path"]
        lines = deliverables.product_lines(common, head)
        if lines is None:
            return None
        owner = owner or {}
        # A model the person pinned (`--pin owner=<harness>:<model>`) runs under the tier's name without being it.
        made_at_tier = (not reviews and one_shot_owner(route)
                        and not str(owner.get("model_source") or "").startswith("pin"))
        need = {"lines": lines, "profile": owner.get("model_profile") if made_at_tier else None}
        import work_intent
        since = None if work_intent.review_free(need) else _lines_since_pass(request, route, common, head)
        return need if since is None or since >= lines else {**need, "lines": since, "since_pass": True}
    except Exception:  # noqa: BLE001 -- what cannot be read adds no line and never holds the close back
        return None


def _lines_since_pass(request, route, common, head) -> Optional[int]:
    """Product lines changed after the commit the newest passing review of this branch saw, or None."""
    try:
        import deliverables
        import review_seen
        passed = review_seen.last_passed(request.jobs, route["artifact_root"], route["cwd"], head,
                                         deliverables.default_branch(common))
        return deliverables.product_lines(common, head, since=passed["commit"]) if passed else None
    except Exception:  # noqa: BLE001 -- an unread review leaves the count of the whole branch
        return None


def _reviews_passed(jobs, seen, nodes) -> bool:
    """Every one of these review nodes closed on an independent reviewer whose own verdict was PASS. A marker
    alone does not say so: an owner may close the node over a FAIL, or name a reviewer that found something."""
    from dispatch_completion_join import exact_attempt_row
    return all((seen.get(node) or {}).get("review_independence") == "independent"
               and verdict_pass(exact_attempt_row(Path(jobs), seen[node]["reviewer_identity"]).metadata)
               for node in nodes)


def _correction(request, route) -> str:
    """The command that gives this same work a fix, as a start receipt prints it; "" when it takes none."""
    try:
        from parent_next_directive import correction_command
        from work_start import takes_correction
        return (correction_command(request.owner_attempt_id, request.jobs, agent_home=Path(__file__).resolve().parents[1])
                if takes_correction(route) else "")
    except Exception:  # noqa: BLE001 -- the summary is the same without the line
        return ""


def _tier_notes(request, route) -> list:
    """Each stage of this route selected at `top` that ran below it, from the route's registry rows and
    its degradation ledger (`model_profile.top_stage_tier_notes`), and each review leg that turned off
    its named tier (`lowered_review_notes`); [] when unreadable."""
    try:
        from model_profile import (lowered_review_notes, named_review_nodes, top_stage_selected,
                                   top_stage_tier_notes)
        if not named_review_nodes(route) and not any(top_stage_selected(node) for node in route.get("nodes") or ()):
            return []
        from dispatch_degradation import route_rows
        from dispatch_registry_cache import registry_view
        records = registry_view(Path(request.jobs)).completion_related(
            request.owner_attempt_id, str(route.get("route_id") or ""), str(route.get("route_hash") or ""))
        rows = [record.completion_metadata() for record in records]
        return (top_stage_tier_notes(route, rows=rows,
                                     degradations=route_rows(route.get("route_id"), jobs=request.jobs))
                + lowered_review_notes(route, rows=rows))
    except Exception:  # noqa: BLE001 -- an unreadable record leaves the summary without the line
        return []


def _same_model_reviews(request, route) -> list:
    """`[(node, model, status)]` for each review leg of this route whose latest run judged with its
    producer's model: `same-model` (the launcher looked and no other model was usable),
    `same-model-selected` (the person's tier or model) or `same-model-unchecked` (it ran so without
    that search); [] when unreadable."""
    try:
        from dispatch_registry_cache import registry_view
        import review_round_cap as ROUND
        records = registry_view(Path(request.jobs)).completion_related(
            request.owner_attempt_id, str(route.get("route_id") or ""), str(route.get("route_hash") or ""))
        latest = {}
        for record in records:
            meta = record.completion_metadata()
            if meta.get("route_node") and meta.get("launch_started") == "1":
                latest[meta["route_node"]] = (record, meta)
        notes = []
        for node, (record, meta) in latest.items():
            if meta.get("model_diversity") not in ("same-model", "same-model-selected", "same-model-unchecked"):
                continue
            try:
                judged = ROUND.classify_round_row(
                    record.status, meta, worker_type=meta.get("worker_type") or "review") == "verdict"
            except Exception:  # noqa: BLE001 -- this candidate alone stays unnamed
                judged = False
            if judged:
                notes.append((node, str(meta.get("model") or "-"), meta["model_diversity"]))
        return notes
    except Exception:  # noqa: BLE001 -- an unreadable record leaves the summary without the line
        return []


def _row_epoch(stamp) -> Optional[float]:
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def _completion_cost(request, route, *, now=None) -> dict[str, Any]:
    """Elapsed time and session tokens of this route's registered attempts (the owner, its
    workers and their retries), for the summary's cost line. A continued unit turn counts its own attempt only.

    Elapsed runs from the first registry row of those attempts to this seal. Tokens are
    the counts each session wrote into its exact attempt log -- the rows Fleet reads,
    through the same shared path check (`attempt_view.session_tokens`); an attempt whose
    log reports none is counted as unknown, never estimated; one whose started turn or step
    never reported counts as `partial`, and the total is then a lower bound."""
    cost: dict[str, Any] = {"elapsed_seconds": None, "tokens": None, "sessions": 0, "unknown": 0,
                            "partial": 0, "turns": 0}
    try:
        from dispatch_registry_cache import registry_view
        records = registry_view(Path(request.jobs)).completion_related(
            request.owner_attempt_id, str(route.get("route_id") or ""), str(route.get("route_hash") or ""))
        latest: dict[str, Mapping[str, Any]] = {}
        started = []
        records = list(records)
        if any(record.completion_metadata().get("attempt_id") == request.owner_attempt_id
               and record.completion_metadata().get("continues_attempt_id") for record in records):
            # A unit route's continued turn is its own attempt: count that turn, not every turn before it.
            records = [record for record in records
                       if record.completion_metadata().get("attempt_id") == request.owner_attempt_id]
        for record in records:
            metadata = record.completion_metadata()
            attempt = metadata.get("attempt_id")
            if not attempt:
                continue
            latest[attempt] = metadata
            epoch = _row_epoch(record.fields[0])
            if epoch is not None:
                started.append(epoch)
    except Exception:  # noqa: BLE001 -- an unreadable registry leaves the line `unknown`
        return cost
    if started:
        cost["elapsed_seconds"] = max(0.0, (now if now is not None else time.time()) - min(started))
    if not latest:
        return cost
    try:
        from attempt_view import session_tokens
    except Exception:  # noqa: BLE001 -- without the reader every session is unknown
        session_tokens = None
    total = None
    for metadata in latest.values():
        cost["sessions"] += 1
        try:
            tokens, complete = session_tokens(metadata, request.jobs) if session_tokens else (None, False)
        except Exception:  # noqa: BLE001
            tokens, complete = None, False
        if tokens is None:
            cost["unknown"] += 1
        else:
            total = (total or 0) + tokens
            cost["partial"] += 0 if complete else 1
    cost["tokens"] = total
    # This work's owner turns among the counted attempts (a correction's replacement owner is
    # another turn; its workers and retries of a turn are not): derived here, stored nowhere new.
    owners = {attempt for attempt, metadata in latest.items()
              if metadata.get("worker_type") == "owner" or attempt == request.owner_attempt_id}
    cost["turns"] = len(owners) if owners else (1 if latest else 0)
    return cost


def _component(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."} or not _SAFE.fullmatch(value):
        raise TerminalCommitError("producer-binding-mismatch", f"unsafe-{label}")
    return value


def producer_binding_path(artifact_root: Path, route_id: str, owner_attempt_id: str) -> Path:
    root = Path(artifact_root).resolve()
    return root / ".runtime" / "terminal-commits" / "v1" / _component(route_id, "route") / _component(owner_attempt_id, "owner") / "producer-binding.json"


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _write_exclusive(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".terminal-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        os.unlink(temporary)


def load_producer_binding(*, artifact_root: Path, route_id: str, owner_attempt_id: str, historical: bool = False) -> ProducerBindingResult:
    path = producer_binding_path(artifact_root, route_id, owner_attempt_id)
    try:
        raw = path.read_bytes()
        value = json.loads(raw.decode())
    except (OSError, UnicodeError, ValueError) as exc:
        if not path.exists():
            raise TerminalCommitError(
                "producer-binding-required",
                "not published at owner launch; next: the owner re-runs artifact_producer.py "
                f"begin --require-cycle for this route, or close the route and finalize the cycle by hand: {path}",
            ) from exc
        raise TerminalCommitError("producer-binding-mismatch", str(path)) from exc
    if not isinstance(value, dict) or value.get("contract") != CONTRACT:
        raise TerminalCommitError("producer-binding-mismatch", str(path))
    if (value.get("owner_attempt_id") != owner_attempt_id or value.get("route_id") != route_id
            or (not historical and value.get("artifact_root") != str(Path(artifact_root).resolve()))):
        raise TerminalCommitError("producer-binding-mismatch", "binding-identity")
    identity = artifact_lifecycle.read_root_identity(Path(artifact_root))
    if identity is None or value.get("root_identity") != {
            "repository_id": identity.repository_id, "artifact_root_id": identity.artifact_root_id}:
        raise TerminalCommitError("producer-binding-mismatch", "root-identity")
    return ProducerBindingResult("loaded", path, value, _digest(raw), True)


def validate_owner_route(*, jobs: Path, route_file: Path, owner_attempt_id: str,
                         registry_rows=None) -> owner_route_binding.OwnerRouteBinding:
    """Verify the live registry owner before producer admission is locked."""
    # Route loading belongs to terminal proof, not import-time artifact guards.
    import owner_route_binding
    if owner_attempt_id == "-" or not owner_attempt_id:
        raise TerminalCommitError("producer-binding-required", "owner-attempt")
    try:
        owner, _status = owner_route_binding.resolve_owner_route_lifecycle(
            jobs, owner_attempt_id=owner_attempt_id, registry_rows=registry_rows)
        if owner is None:
            # A registered quick one-shot already seals the complete node
            # tuple in route_* fields, without the standard owner's separate
            # launch/attachment fields. Verify that existing contract exactly.
            fields, meta = owner_route_binding._owner_snapshot(
                Path(jobs), owner_attempt_id, rows=registry_rows)
            route = json.loads(Path(route_file).read_text())
            # Quick is a three-node route: `one-shot` plus two depth-1 frame
            # legs. The owner and a depth-0 leg both terminate through here, and
            # the derived tuple must come from the node the row actually names --
            # assuming `one-shot` made every frame leg's termination fail as
            # `route-identity-unverified: quick-owner-tuple`.
            named = next((n for n in route.get("nodes") or [] if isinstance(n, dict)
                          and n.get("id") == meta.get("route_node")), None)
            if (not serial_attempt_route(route)
                    or not (meta.get("worker_type") == "owner" or (
                        is_depth0_leg(named) and meta.get("worker_type") == named.get("worker_type")))
                    or meta.get("dispatch_depth") != "1" or meta.get("registered_worker") != "1"
                    or fields[1] not in {"open", "running", "done"}
                    or (fields[1] == "done" and not verdict_pass(meta))):
                raise TerminalCommitError("route-identity-unverified", "quick-owner-axes")
            quick = owner_route_binding.derive_quick_owner_binding(route_file,
                worktree=fields[3], capability=meta.get("capability", ""),
                capability_mode=meta.get("capability_mode", ""),
                intensity=meta.get("intensity", ""), harness=meta.get("harness", ""),
                route_node=meta.get("route_node") or "one-shot")
            for key in ("route_id", "route_hash", "route_node", "registry_digest", "completion_gate"):
                if meta.get(key) != getattr(quick, key):
                    raise TerminalCommitError("route-identity-unverified", "quick-owner-tuple")
            if Path(meta.get("route_file", "")).resolve() != Path(quick.route_file):
                raise TerminalCommitError("route-identity-unverified", "quick-owner-route")
            if meta.get("write_scope") != quick.write_scope:
                raise TerminalCommitError("route-identity-unverified", "quick-owner-scope")
            owner = owner_route_binding.OwnerRouteBinding(quick.route_file, quick.route_id, quick.route_hash)
    except owner_route_binding.OwnerRouteBindingError as exc:
        raise TerminalCommitError("route-identity-unverified", str(exc)) from exc
    if owner is None or owner.route_file != str(Path(route_file).resolve()):
        raise TerminalCommitError("route-identity-unverified", "owner-route")
    return owner


def verify_request_identity(request, route, *, registry_rows=None):
    digest = route_identity.route_hash(route)
    if (route.get("route_hash") != digest or route.get("route_id") != route_identity.route_id_from_hash(digest)
            or Path(route.get("artifact_root", "")).resolve() != Path(request.artifact_root).resolve()):
        raise TerminalCommitError("route-identity-unverified", "canonical-route-identity")
    if registry_rows is not None:
        rows = registry_rows
    else:
        from dispatch_registry_cache import registry_view
        view = registry_view(Path(request.jobs))
        if view.has_invalid_utf8 or view.has_partial_tail:
            # Preserve the legacy reader's strict decoding and final-line behavior.
            rows = []
            for line in Path(request.jobs).read_text().splitlines():
                fields = line.split("\t")
                if len(fields) == 6:
                    rows.append((fields, dispatch_contract.parse_registry_metadata(fields[5])))
        else:
            # Candidates are raw input, not a cached owner-completion decision.
            selected = {record.order: record for record in view.completion_related(
                request.owner_attempt_id, route["route_id"], "")}
            selected.update((record.order, record) for record in
                            view.completion_attempt_records(request.owner_attempt_id))
            rows = [(selected[order].fields, selected[order].completion_metadata())
                    for order in sorted(selected)]
    binding = validate_owner_route(jobs=request.jobs, route_file=request.route_file,
                                   owner_attempt_id=request.owner_attempt_id,
                                   registry_rows=registry_rows)
    owners = [(fields, meta) for fields, meta in rows if dispatch_contract.finishes_route(meta)
              and (meta.get("owner_route_id") == route["route_id"]
                   or meta.get("route_id") == route["route_id"]
                   or meta.get("attempt_id") == request.owner_attempt_id)]
    if not owners or owners[-1][1].get("attempt_id") != request.owner_attempt_id:
        raise TerminalCommitError("route-identity-unverified", "owner-not-current")
    fields, meta = owners[-1]
    if (meta.get("dispatch_depth") != "1" or meta.get("registered_worker") != "1"
            or meta.get("harness") not in dispatch_contract.WRAPPER_PARENT_HARNESSES or binding.route_hash != digest
            or fields[1] not in {"open", "running", "done"}
            or (fields[1] == "done" and not verdict_pass(meta))):
        raise TerminalCommitError("route-identity-unverified", "owner-axes")


def publish_producer_binding(*, artifact_root: Path, jobs: Path, route_file: Path,
                             owner_attempt_id: str, cycle_id: str,
                             owner_begin: bool, owner=None) -> ProducerBindingResult:
    """Write (or replay) the owner's producer binding for ``cycle_id``.

    ``owner`` is the `validate_owner_route` result its caller already has for
    this exact owner and route; `begin` validates before it takes the admission
    lock, so the registry is not read a second time while the lock is held.
    The registry is never under that lock, so a second read only narrowed the
    window in which the row can close or the owner route advance after it was
    checked; it never closed it.  The window is now the admission wait (at most
    `LOCK_TIMEOUT_DEFAULT`) plus the locked work.  A binding published inside it
    names the owner as checked: it is keyed by this route and attempt, its write
    is exclusive and replay-compared, and the cycle-route admission below (under
    the caller's admission lock) still refuses a cycle the route cannot bind.
    A launch binding is written before the owner is spawned, so that owner
    cannot have advanced yet.
    """
    if owner_attempt_id == "-" or not owner_attempt_id:
        raise TerminalCommitError("producer-binding-required", "owner-attempt")
    root = Path(artifact_root).resolve()
    route_path = Path(route_file).resolve()
    if owner is None:
        owner = validate_owner_route(jobs=jobs, route_file=route_path, owner_attempt_id=owner_attempt_id)
    try:
        route = json.loads(route_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise TerminalCommitError("route-identity-unverified", str(route_path)) from exc
    if route.get("route_id") != owner.route_id or route.get("route_hash") != owner.route_hash:
        raise TerminalCommitError("route-identity-unverified", "route-binding")
    identity = artifact_lifecycle.read_root_identity(root)
    record_path = root / ".runtime" / "artifact-producer" / "v1" / "cycles" / f"{cycle_id}.json"
    try:
        record_raw = record_path.read_bytes()
        record = json.loads(record_raw.decode())
    except (OSError, UnicodeError, ValueError) as exc:
        raise TerminalCommitError("producer-binding-mismatch", f"cycle:{cycle_id}") from exc
    if not isinstance(record, dict) or record.get("cycle_id") != cycle_id:
        raise TerminalCommitError("producer-binding-mismatch", f"cycle:{cycle_id}")
    producer = __import__("artifact_producer")
    admission = producer.cycle_route_admission(root, record, route)
    if not admission.allow:
        raise TerminalCommitError("producer-binding-mismatch", "cycle-route")
    if identity is None:
        raise TerminalCommitError("producer-binding-mismatch", "root-identity")
    binding = {
        "schema_version": 1, "contract": CONTRACT,
        "owner_attempt_id": owner_attempt_id, "route_file": str(route_path),
        "route_id": owner.route_id, "route_hash": owner.route_hash,
        "artifact_root": str(root),
        "root_identity": {"repository_id": identity.repository_id, "artifact_root_id": identity.artifact_root_id},
        "campaign_id": record.get("campaign_id"), "cycle_id": cycle_id,
        "producer_id": record.get("producer_id"),
        "cycle_record_digest": cycle_identity_digest(record), "observed_state": record.get("state"),
    }
    path = producer_binding_path(root, owner.route_id, owner_attempt_id)
    data = _canonical(binding) + b"\n"
    if not owner_begin:
        existing = load_producer_binding(artifact_root=root, route_id=owner.route_id,
                                         owner_attempt_id=owner_attempt_id)
        if not _binding_replays(existing, data, binding, record):
            raise TerminalCommitError("transaction-conflict", str(path))
        return ProducerBindingResult("replayed", path, existing.binding, existing.digest, True)
    try:
        _write_exclusive(path, data)
        return ProducerBindingResult("published", path, binding, _digest(data), False)
    except FileExistsError:
        existing = load_producer_binding(artifact_root=root, route_id=owner.route_id, owner_attempt_id=owner_attempt_id)
        if existing.binding is not None and _binding_replays(existing, data, binding, record):
            return ProducerBindingResult("replayed", path, existing.binding, existing.digest, True)
        raise TerminalCommitError("transaction-conflict", str(path))


def _binding_replays(existing, data, fresh, record) -> bool:
    """Whether a binding published earlier is this same binding read again.

    The stored bytes are never rewritten.  A cycle that has since been closed
    or moved to another campaign is still the same cycle: the state it was
    observed in and its campaign are a snapshot of that moment, so only the
    cycle/producer/route identity and the owner/route fields must agree.
    """
    if existing.path.read_bytes() == data:
        return True
    stored = existing.binding or {}
    projection = {"campaign_id", "cycle_record_digest", "observed_state"}
    if "primary" not in fresh:
        projection.add("primary")
    if ({k: v for k, v in stored.items() if k not in projection}
            != {k: v for k, v in fresh.items() if k not in projection}):
        return False
    return cycle_identity_matches(record, stored.get("cycle_record_digest"), campaign_id=stored.get("campaign_id"))


def _valid_cycle_primary(candidate: Any, *, root: Path, binding: Mapping[str, Any]) -> Optional[Path]:
    if not isinstance(candidate, str) or not candidate or candidate == "-":
        return None
    path = Path(candidate)
    if not path.is_absolute():
        return None
    path = _placed(path)
    if not _in_root_regular(path, Path(root).resolve()):
        return None
    try:
        if not path.stat().st_size:
            return None
        import artifact_producer
        record = artifact_producer.read_cycle_record(Path(root), binding["cycle_id"])
        directory = artifact_producer.cycle_dir(Path(root), record["campaign_id"],
                                                 binding["cycle_id"], record).resolve()
        payload = (directory / "artifacts").resolve()
        path.resolve(strict=True).relative_to(payload)
    except Exception:
        return None
    return path.resolve()


def _exact_owner_handoff(jobs: Path, attempt: str, route: Mapping[str, Any], *,
                         registry_rows=None) -> Optional[dict[str, str]]:
    """Inspect the exact current owner log; never infer from directory recency."""
    try:
        if registry_rows is None:
            from dispatch_completion_join import exact_attempt_row
            row = exact_attempt_row(Path(jobs), attempt)
            fields, meta = row.raw.split("\t"), row.metadata
        else:
            matches = [(fields, meta) for fields, meta in registry_rows
                       if meta.get("attempt_id") == attempt]
            if len(matches) != 1:
                return None
            fields, meta = matches[0]
        if not dispatch_contract.finishes_route(meta):
            return None
        log_file = meta.get("log_file")
        if not isinstance(log_file, str) or not log_file:
            return None
        from codex_dispatch_terminal import inspect_terminal_attempt
        inspected = inspect_terminal_attempt(
            log_file, worktree=fields[3], artifact_root_metadata=route.get("artifact_root"),
            worker_type=meta.get("worker_type"), artifact_binding=meta)
        if (inspected.get("state") != "valid" or inspected.get("verdict") != "PASS"
                or inspected.get("artifact_state") != "readable"):
            return None
        import base64
        encoded = inspected.get("artifact_path_b64")
        if not isinstance(encoded, str) or not encoded:
            return None
        primary = Path(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode())
        # The terminal artifact names PASS evidence. It is not an explicit
        # user/owner choice of the spec's representative document.
        return {"primary": str(primary), "source": "terminal-artifact"}
    except (OSError, UnicodeError, ValueError, TypeError, RuntimeError):
        return None
    return None


def parse_campaign_goal(value: Any) -> tuple[Optional[dict], str]:
    """Validate the optional goal shape; malformed stays a skip, never a close.

    Fixed shape: `{"campaign_id": "camp_…", "verdict": "satisfied", "reason": "<one line, optional>"}`.
    """
    if value is None:
        return None, "no-judgment"
    if not isinstance(value, Mapping):
        return None, "malformed-goal"
    campaign_id, verdict, reason = value.get("campaign_id"), value.get("verdict"), value.get("reason", "")
    try:
        import artifact_identity as _identity
        well_formed = _identity.is_well_formed(campaign_id, "campaign")
    except (ImportError, AttributeError):
        import re as _re
        well_formed = isinstance(campaign_id, str) and _re.fullmatch(r"camp_[0-9a-f]{32}", campaign_id) is not None
    if (set(value) - {"campaign_id", "verdict", "reason"}
            or not well_formed or verdict != "satisfied"):
        return None, "malformed-goal"
    if reason is not None and not isinstance(reason, str):
        return None, "malformed-goal"
    cleaned = str(reason).strip()[:240] if isinstance(reason, str) and str(reason).strip() else ""
    return {"campaign_id": campaign_id, "verdict": "satisfied", "reason": cleaned}, "ok"


def read_owner_campaign_goal(primary: Optional[str]) -> tuple[Optional[dict], str]:
    """Consume an explicit optional judgment in the exact owner primary only.

    JSON primaries use the campaign_goal key. Markdown uses a dedicated
    campaign-goal fence; ordinary JSON examples and neighboring files are
    never executable judgments. No report is required to carry this block.
    """
    if not primary:
        return None, "no-judgment"
    try:
        path = Path(primary)
        if path.is_symlink():
            return None, "malformed-goal"
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None, "no-judgment"
    candidates = []
    try:
        document = json.loads(text)
        if isinstance(document, Mapping) and "campaign_goal" in document:
            candidates.append(document["campaign_goal"])
    except ValueError:
        import re
        for match in re.finditer(r"^```campaign-goal[ \t]*\n(.*?)\n```[ \t]*$", text, re.M | re.S):
            try:
                candidates.append(json.loads(match.group(1)))
            except ValueError:
                return None, "malformed-goal"
    if not candidates:
        return None, "no-judgment"
    if len(candidates) != 1:
        return None, "ambiguous-goal"
    return parse_campaign_goal(candidates[0])


def campaign_goal_path(request: TerminalCommitRequest) -> Path:
    return _commit_state_path(request).parent / "campaign-goal.json"


def prepare_campaign_goal(request, binding, commit_id):
    """Save the optional duty before claiming/closing the existing transaction."""
    goal, source = parse_campaign_goal(request.campaign_goal)
    hint = (request.owner_handoff or {}).get("primary")
    if hint is not None and (not binding or _valid_cycle_primary(
            hint, root=request.artifact_root, binding=binding) is None):
        goal = None
    if goal is None and isinstance(binding, Mapping):
        goal, source = read_owner_campaign_goal(binding.get("primary"))
    if goal is None:
        return
    path = campaign_goal_path(request)
    if path.exists():
        return  # A replay retains the first decision, including its stream fence.
    intent = {"terminal_commit_id": commit_id, "goal": goal, "head": None,
              "event": None, "status": "pending", "reason": "goal-close-pending", "event_id": None}
    try:
        import artifact_producer as producer
        import artifact_campaign as campaign
        record = producer.read_cycle_record(request.artifact_root, binding["cycle_id"]) if binding else None
        if not record or record.get("campaign_id") != goal["campaign_id"]:
            intent.update(status="skipped", reason="campaign-mismatch")
        else:
            target = campaign.campaign_path(request.artifact_root, goal["campaign_id"], heal=False)
            intent["head"] = campaign.completion_head(request.artifact_root, target)
    except Exception as exc:
        # Do not claim a terminal transaction or persist an unusable stream
        # fence. The existing completion controller retries this preparation.
        raise TerminalCommitError("goal-input-unavailable",
                                  str(getattr(exc, "code", type(exc).__name__))) from exc
    _atomic_json(path, intent, exclusive=True)


def settle_campaign_goal(request, binding=None):
    """Retry the stored optional duty while preserving the committed owner PASS."""
    path = campaign_goal_path(request)
    try:
        intent = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state_path = _commit_state_path(request)
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        if state.get("campaign_goal_duty"):
            return {"status": "pending", "reason": "goal-state-missing", "event_id": None}
        return {"status": "skipped", "reason": "no-judgment", "event_id": None}
    if intent["status"] in ("satisfied", "skipped") or intent.get("head") is None:
        return intent
    import artifact_campaign as campaign

    def before_publish(event):
        # The exact official event is durable before it can become visible.
        # After a crash, replay publishes these same bytes or recognizes this
        # event in the stream, including after a later reopen.
        intent["event"] = event
        _atomic_json(path, intent)

    try:
        # Refresh after acquiring the writer lock as well, so simultaneous
        # recovering consumers observe the same prepared event.
        result = campaign.close_for_completion(request.artifact_root, intent["goal"]["campaign_id"],
            intent=intent, before_publish=before_publish,
            load_intent=lambda: json.loads(path.read_text(encoding="utf-8")))
        intent.update(status="skipped" if result.get("skipped") else "satisfied",
                      reason=result.get("skipped") or "goal-satisfied", event_id=result.get("event_id"))
    except Exception as exc:
        # A committed event may need projection recovery. The saved event
        # makes the next ordinary completion retry safe without a new proof.
        intent.update(status="pending", reason=str(getattr(exc, "code", "goal-close-error")))
    with _jobs_lock(request.jobs):
        stored = json.loads(path.read_text(encoding="utf-8"))
        if stored.get("status") in ("satisfied", "skipped"):
            return stored
        # Do not lose a prepared event written by a concurrent recovery.
        intent["event"] = stored.get("event") or intent.get("event")
        _atomic_json(path, intent)
    return intent


def producer_binding_digest(binding_path: Path) -> str:
    try:
        return _digest(Path(binding_path).read_bytes())
    except OSError as exc:
        raise TerminalCommitError("producer-binding-required", str(binding_path)) from exc


def cycle_identity_digest(record):
    """Only immutable cycle identity; state/mtime/projection updates are not identity."""
    return _digest(_canonical({key: record.get(key) for key in (
        "campaign_id", "cycle_id", "producer_id", "route_id", "route_hash", "route_file")}))


def cycle_identity_matches(record, expected_digest, *, campaign_id=None) -> bool:
    """Whether ``record`` is the cycle whose identity digest was stored as ``expected_digest``.

    A cycle moved to another campaign is the same cycle (§45 D-123): the stored
    campaign (``campaign_id``) stands in for the record's current one, while the
    cycle, producer and begin-route identity stay exact.
    """
    if not expected_digest:
        return False
    if cycle_identity_digest(record) == expected_digest:
        return True
    if campaign_id and record.get("campaign_id") != campaign_id:
        return cycle_identity_digest({**record, "campaign_id": campaign_id}) == expected_digest
    return False


@functools.lru_cache(maxsize=1)
def _judgment_runtime() -> str:
    """Identity of the installed runtime the current judgment comes from.

    A whole-release identity, not a list of judgment modules: any installed
    change can change the answer, and a development tree without the release
    marker is told apart by its path.
    """
    root = Path(__file__).resolve().parents[1]
    try:
        return _digest((root / ".hearting-release.json").read_bytes())
    except OSError:
        return str(root)


_OUTPUT_INVALID = "output-invalid:"


def _refused_output_evidence(artifact_root: Path, record: Mapping[str, Any],
                             detail: str) -> Optional[list]:
    """What an `output-invalid` refusal stands on: each file it names and the folders above it.

    The detail lists `<code>:<cycle-relative path>` items. Renaming, moving or removing a
    named file, or marking a folder above it for self-exclusion, changes these identities, so
    the next settle judges the close again. `None` (no evidence, judged again) when a name
    cannot be read back, a named file is gone or no longer what was refused, a folder above
    it is now excluded, or the files moved while they were read.
    """
    import artifact_payload
    import artifact_producer
    items = [item.strip() for item in detail[len(_OUTPUT_INVALID):].split(";")]
    try:
        directory = artifact_producer.cycle_dir(Path(artifact_root).resolve(), record["campaign_id"],
                                                record["cycle_id"], record)
    except Exception:  # noqa: BLE001 -- an unresolvable cycle is no evidence
        return None
    payload_root = directory / "artifacts"

    def observe() -> Optional[list]:
        rows = []
        for item in items:
            if re.fullmatch(r"and [0-9]+ more", item):
                continue   # the unnamed rest: fixing the named files makes the next close name them
            code, sep, rel = item.partition(":")
            parts = rel.split("/")
            if (not sep or not code or not rel or rel.startswith("/")
                    or any(part in ("", ".", "..") for part in parts)):
                return None
            folders = []
            current = directory
            for part in parts[:-1]:
                current = current / part
                if current != payload_root and payload_root not in current.parents:
                    continue
                excluded, snapshot = artifact_payload.observe_directory(current, payload_root=payload_root)
                if excluded or (isinstance(snapshot, tuple) and snapshot[:1] == ("error",)):
                    return None
                folders.append(snapshot)
            try:
                info = os.lstat(str(directory / rel))
            except OSError:
                return None
            if code == "non-regular-file" and stat.S_ISREG(info.st_mode):
                return None
            rows.append([code, rel, [info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns,
                                     info.st_ctime_ns], folders])
        return rows

    try:
        first = observe()
        return first if first is not None and _canonical(observe()) == _canonical(first) else None
    except (OSError, ValueError, TypeError):
        return None


def _finalize_refusal_evidence(artifact_root: Path,
                               record: Optional[Mapping[str, Any]],
                               detail: Optional[str] = None) -> Optional[str]:
    """sha256(installed runtime, cycle lineage, cycle state) for a held refusal.

    Only durable records enter it. The jobs registry is shared and changes for
    unrelated work, so it must not resurrect a held refusal that only a route
    lineage or installed-runtime change can resolve. The cycle's storage state
    is part of the judgment: when another route seals or deletes the cycle, the
    refusal no longer describes what the next settle will see. An
    `output-invalid` refusal (``detail``) also stands on the files it names
    (`_refused_output_evidence`), which a person fixes.
    """
    if not isinstance(record, Mapping):
        return None
    try:
        import artifact_producer
        lineage = artifact_producer.finalize_lineage_evidence(Path(artifact_root), record)
    except Exception:
        # Evidence that cannot be observed is "not held"; the next settle
        # judges the refusal again rather than inheriting an unknown block.
        return None
    if not isinstance(lineage, str) or not lineage:
        return None
    parts = [_judgment_runtime(), lineage, record.get("state"), record.get("deleted_at")]
    if isinstance(detail, str) and detail.startswith(_OUTPUT_INVALID):
        files = _refused_output_evidence(artifact_root, record, detail)
        if files is None:
            return None
        parts.append(files)
    return _digest(_canonical(parts))


def _current_finalize_evidence(request, route_id: str, detail: Optional[str] = None) -> Optional[str]:
    """Recompute the refusal evidence from the cycle a historic binding names."""
    try:
        binding = load_producer_binding(artifact_root=request.artifact_root, route_id=route_id,
                                        owner_attempt_id=request.owner_attempt_id, historical=True)
    except TerminalCommitError:
        return None
    cycle_id = (binding.binding or {}).get("cycle_id")
    if not isinstance(cycle_id, str) or not cycle_id:
        return None
    try:
        import artifact_producer
        record = artifact_producer.read_cycle_record(request.artifact_root, cycle_id)
    except (OSError, ValueError, TypeError, ImportError):
        return None
    return _finalize_refusal_evidence(request.artifact_root, record, detail)


def _finalize_refusal_held(request, checkpoint: Optional[str]) -> bool:
    """Whether the route-closed checkpoint's last refusal still describes this lineage.

    Only a deterministic refusal with recorded evidence that is unchanged now
    holds; an old record without evidence, a changed lineage, or a changed
    runtime all read as not held, so the next settle judges again.
    """
    if checkpoint != "route-closed":
        return False
    from route_authority import deterministic_finalize_refusal
    refusal = last_owner_refusal(request)
    if refusal is None or not deterministic_finalize_refusal(
            refusal.get("reason"), refusal.get("detail")):
        return False
    recorded = refusal.get("evidence")
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        route_id = json.loads(Path(request.route_file).read_text(encoding="utf-8")).get("route_id")
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(route_id, str) or not route_id:
        return False
    return _current_finalize_evidence(request, route_id, refusal.get("detail")) == recorded


@functools.lru_cache(maxsize=1)
def _route_module():
    """Load code once; its functions still read current route/claim/state inputs.

    Re-executing this large module for every historical owner also recreated
    its topology/default modules and repeatedly grew sys.path. Installed
    service upgrades exec the new release, just like other imported code.
    """
    path = Path(__file__).with_name("capability-route.py")
    spec = importlib.util.spec_from_file_location("terminal_capability_route", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _proof_failure(reason: str, detail: Optional[str] = None) -> TerminalProof:
    return TerminalProof("rejected", _DETAIL_REASON_MAP.get(reason, reason), reason if detail is None else detail)


def _related_route_identity(metadata, route):
    """Classify one registry row against the route's canonical identities.

    Depth-1 owners bind through ``owner_route_*`` while depth-2 workers bind
    through their own route tuple.  Any alias that names this route is
    validated rather than ignored, so a malformed or conflicting row cannot
    disappear from the quiescence sweep.
    """
    expected_id = route.get("route_id")
    expected_hash = route.get("route_hash")
    nodes = [node for node in route.get("nodes", []) if isinstance(node, Mapping)]
    owner_nodes = [
        node for node in nodes
        if node.get("dispatch_depth") == 1
        and node.get("kind") == "capability-owner"
        and node.get("unit") == "_kernel/owner"
        and node.get("terminal") is True
    ]

    owner_values = (metadata.get("owner_route_id"), metadata.get("owner_route_hash"))
    route_values = (metadata.get("route_id"), metadata.get("route_hash"))
    # An empty expected alias must never match an empty row value: a route
    # without a hash (or a row without one) is not evidence that the row
    # names this route.  Compare only aliases that are actually present.
    owner_names_this_route = (
        (bool(expected_id) and expected_id in owner_values)
        or (bool(expected_hash) and expected_hash in owner_values)
    )
    route_names_this_route = (
        (bool(expected_id) and expected_id in route_values)
        or (bool(expected_hash) and expected_hash in route_values)
    )

    # Relevance precedes validation.  An incomplete tuple that names another
    # route is not evidence about this transaction and cannot veto its cleanup.
    # Conversely, once either canonical alias names this route, malformed or
    # conflicting identity remains a fail-closed condition.
    if not owner_names_this_route and not route_names_this_route:
        return False

    # Some legacy/non-owner topologies carry an owner binding in their
    # registry fixture even though the route declares no terminal owner node.
    # That tuple was never part of this sweep's identity contract.  Preserve
    # the historical non-applicability while still letting an exact depth-2
    # route tuple below identify a real worker on such a topology.
    if owner_names_this_route and not owner_nodes and not route_names_this_route:
        return False

    try:
        dispatch_depth = int(metadata.get("dispatch_depth"))
    except (TypeError, ValueError):
        raise ValueError("registered dispatch depth invalid")

    # Only a depth-1 capability owner binds through inherited owner_route_*.
    # Depth-2 rows may legitimately carry that context, but their own exact
    # route tuple is the worker identity that cleanup must consume.
    if dispatch_depth == 1 and any(owner_values):
        if not owner_names_this_route:
            raise ValueError("owner route alias mismatch")
        if not all(owner_values) or len(owner_nodes) != 1:
            raise ValueError("owner route binding incomplete")
        identity = route_identity.registered_node_identity(metadata, owner_nodes[0])
        if identity[:2] != (expected_id, expected_hash):
            raise ValueError("owner route alias mismatch")
        return True

    if not route_names_this_route:
        return False
    node_id = metadata.get("route_node")
    matching_nodes = [node for node in nodes if node.get("id") == node_id]
    if len(matching_nodes) != 1:
        raise ValueError("registered route node missing")
    # The historical sweep admitted hash-less rows by route id.  Keep that
    # narrow compatibility for already-proved legacy rows; an explicit hash
    # still has to match the canonical route below.
    if metadata.get("route_id") == expected_id and not metadata.get("route_hash"):
        return True
    identity = route_identity.registered_node_identity(metadata, matching_nodes[0])
    if identity != (expected_id, expected_hash, node_id):
        raise ValueError("registered route identity mismatch")
    return True


def _prove_route_children(request, route, gates, *, registry_rows=None, settled=False):
    """Use the shared attempt policy for initial closure and every replay.

    `settled` reads work whose owner envelope is sealed. The settlement proved every process stopped
    before it sealed and its claim fences later starts, so only the registry rows are read: measured
    again, an old row can only lose the evidence of a stop that already happened."""
    from route_authority import decide_continuation
    related = []
    seen_attempts = set()
    if registry_rows is None:
        from dispatch_registry_cache import registry_view
        view = registry_view(request.jobs)
        try:
            view.require_complete_text()
        except UnicodeError:
            return _proof_failure("route-identity-unverified")
        candidates = [(record.order, list(record.fields), record.completion_metadata())
                      for record in view.completion_related(
                          request.owner_attempt_id, route.get("route_id", ""),
                          route.get("route_hash", ""))]
    else:
        candidates = [(index, list(fields), dict(metadata))
                      for index, (fields, metadata) in enumerate(registry_rows)]
    for row_index, fields, meta in candidates:
        try:
            same_route = _related_route_identity(meta, route)
        except (TypeError, ValueError):
            return _proof_failure("owner-route-mismatch")
        related_by_parent = meta.get("parent_attempt_id") == request.owner_attempt_id
        if same_route or related_by_parent:
            identity = meta.get("attempt_id") or f"row-{row_index}"
            if identity in seen_attempts:
                return _proof_failure("transaction-conflict", "duplicate-related-attempt")
            seen_attempts.add(identity)
            related.append((fields[1], meta, fields))
    for node in route.get("nodes", []):
        if node.get("terminal") is not True:
            continue
        gate = gates.get(node["id"], {})
        if gate.get("source") == "owner-terminal":
            if gate.get("attempt_id") != request.owner_attempt_id:
                return _proof_failure("owner-route-mismatch")
            continue  # The common gate already proves the exact owner and its cleanup.
        # terminal_gate_observation(exact_terminal=True) has already consumed
        # the canonical identity/readiness proof.  Do not reimplement a
        # child-only route_id/route_node matcher here: depth-1 owner rows bind
        # through owner_route_* and inline markers intentionally have no row.
        # A passed exact-terminal gate is itself the shared current/readiness
        # proof.

    choice = decide_continuation(action="completion-state", facts={"gate_only": True,
        "gates": {key: gate for key, gate in gates.items() if gate.get("source") != "owner-terminal"}})
    if not choice.allowed:
        return _proof_failure("terminal-attempt-not-pass")
    scan_scope_open = False
    with ExitStack() as stack:
        for status, meta, fields in related:
            never_started = status == "done" and dispatch_contract.attempt_row_never_started(fields)
            process = None
            if settled:
                process = dispatch_contract.ProcessQuiescence("quiescent", "settled-at-seal")
            elif not never_started:
                if not scan_scope_open:
                    stack.enter_context(dispatch_contract.process_table_scan_scope())
                    scan_scope_open = True
                process = dispatch_contract.attempt_process_quiescence(
                    meta, terminal_receipt=True)
            choice = decide_continuation(action="terminal-child", status=status, metadata=meta,
                facts={"contradiction": status == "done" and dispatch_contract.completed_marker_verdict_contradicts(meta),
                       "never_started": never_started,
                       "process": process})
            if not choice.allowed:
                return _proof_failure(choice.reason, choice.detail or None)
    # Retry timestamps record history. Real rows and the shared jobs-lock
    # terminal claim decide what remains active and fence every later start.
    return TerminalProof("proved")


def prove_terminal_authority(request: TerminalCommitRequest) -> TerminalProof:
    """Read-only, exact terminal authority proof; it performs zero mutation."""
    try:
        route_file = Path(request.route_file).resolve()
        route = json.loads(route_file.read_text(encoding="utf-8"))
        if not isinstance(route, dict) or not route.get("route_id") or not route.get("route_hash"):
            return _proof_failure("route-identity-unverified")
        verify_request_identity(request, route)
        owner = validate_owner_route(jobs=request.jobs, route_file=route_file,
                                     owner_attempt_id=request.owner_attempt_id)
        if owner.route_id != route.get("route_id") or owner.route_hash != route.get("route_hash"):
            return _proof_failure("owner-route-mismatch")
        route_mod = _route_module()
        gates = route_mod.terminal_gate_observation(route, jobs=request.jobs, exact_terminal=True)
        if not gates or any(not row.get("passed") for row in gates.values()):
            return _proof_failure("terminal-marker-not-current")
        children = _prove_route_children(request, route, gates)
        if children.status != "proved":
            return children
        if producer_lifecycle_applies(route):
            # Binding is immutable and must still point at the same cycle; the
            # cycle's state and campaign are not part of that identity.
            binding = load_producer_binding(artifact_root=request.artifact_root,
                                            route_id=route["route_id"],
                                            owner_attempt_id=request.owner_attempt_id)
            if binding.binding.get("route_hash") != route["route_hash"]:
                return _proof_failure("producer-binding-mismatch")
            cycle_path = Path(request.artifact_root).resolve() / ".runtime/artifact-producer/v1/cycles" / f"{binding.binding['cycle_id']}.json"
            cycle = json.loads(cycle_path.read_text(encoding="utf-8"))
            if not cycle_identity_matches(cycle, binding.binding.get("cycle_record_digest"),
                                          campaign_id=binding.binding.get("campaign_id")):
                return _proof_failure("producer-binding-mismatch", "cycle-identity-drift")
            producer = __import__("artifact_producer")
            admission = producer.cycle_route_admission(Path(request.artifact_root).resolve(), cycle, route)
            if not admission.allow:
                return _proof_failure("producer-binding-mismatch", "cycle-route")
            if _producer_operation(producer._live_review_lease,
                    Path(request.artifact_root), binding.binding["cycle_id"]):
                return _proof_failure("active-review-lease")
        # Non-producer routes explicitly carry the absence as a proof detail.
        else:
            return TerminalProof("proved", None, "producer-binding:not-applicable")
    except TerminalCommitError as exc:
        return _proof_failure(exc.code, exc.detail)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return _proof_failure("route-identity-unverified")
    return TerminalProof("proved", None)


# A settled transaction (the envelope is sealed) is replayed from what it recorded
# (§45 D-127).  The route's live gate observation judges a completion marker's evidence
# file by today's bytes, so a report edited, moved or deleted after the settlement reads as
# "evidence moved on".  For these two reasons only, the row is rebuilt from the marker
# itself: its own bytes and the evidence digest it recorded, which is what the claim bound.
_EVIDENCE_MOVED_ON = frozenset({"completion-evidence-revised-unrecorded", "completion-evidence-unreadable"})


def _settled_gate_rows(route_module, route, request, gates, *, historical=False,
                       registry_rows=None):
    """Replay the terminal rows already bound by the closed route outcome.

    The outcome/claim/commit identity remains authoritative. Live gate reads
    can report an evidence edit or missing report after settlement, so sealed
    replay rebuilds worker rows from the exact marker bytes and owner rows from
    the matching recorded outcome. It never invents a worker marker for an
    owner, and callers still prove the related rows.
    """
    nodes = {node.get("id"): node for node in route.get("nodes", []) if isinstance(node, dict)}
    try:
        outcome = json.loads(route_module.outcome_path(request.route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, AttributeError):
        outcome = None
    recorded = outcome.get("terminal_gates") if isinstance(outcome, Mapping) else None
    outcome_matches = (isinstance(outcome, Mapping)
                       and outcome.get("route_id") == route.get("route_id")
                       and outcome.get("route_hash") == route.get("route_hash")
                       and outcome.get("terminal_gate_proven") is True
                       and isinstance(recorded, Mapping))
    rows = {}
    gate_kwargs = ({"registry_rows": registry_rows}
                   if registry_rows is not None else {})
    if registry_rows is not None:
        gate_kwargs["exact_terminal"] = True
        fresh_gates = route_module.terminal_gate_observation(
            route, jobs=request.jobs, **gate_kwargs)
        gates = fresh_gates
    rows = {}
    for node_id, row in gates.items():
        rebuilt = None
        node = nodes.get(node_id)
        if node is None:
            rows[node_id] = row
            continue
        if (outcome_matches and getattr(route_module, "owner_executed_terminal", lambda _node: False)(node)):
            candidate = recorded.get(node_id)
            if (isinstance(candidate, Mapping) and candidate.get("passed") is True
                    and candidate.get("current") is True
                    and candidate.get("source") == "owner-terminal"
                    and candidate.get("route_id") == route.get("route_id")
                    and candidate.get("route_hash") == route.get("route_hash")
                    and candidate.get("node_id") == node_id
                    and candidate.get("completion_gate") == node.get("terminal_gate")
                    and isinstance(candidate.get("attempt_id"), str)
                    and re.fullmatch(r"[0-9a-f]{64}", str(candidate.get("evidence_digest") or ""))
                    and re.fullmatch(r"[0-9a-f]{64}", str(candidate.get("marker_digest") or ""))):
                rebuilt = dict(candidate)
        if (rebuilt is None and (historical or not getattr(route_module, "owner_executed_terminal", lambda _node: False)(node))):
            try:
                path = route_module.completion_dir(route["route_id"], jobs=request.jobs) / f"{node_id}.json"
                raw = path.read_bytes()
                marker = json.loads(raw)
                evidence = marker.get("evidence") or {}
                if (marker.get("route_id") == route["route_id"] and marker.get("route_hash") == route["route_hash"]
                        and marker.get("node_id") == node_id
                        and marker.get("completion_gate") == nodes[node_id].get("terminal_gate")
                        and isinstance(marker.get("attempt_id"), str) and isinstance(evidence.get("sha256"), str)):
                    marker_digest = hashlib.sha256(raw).hexdigest()
                    rebuilt = {"passed": True, "node_id": node_id, "attempt_id": marker["attempt_id"],
                               "completion_gate": marker["completion_gate"],
                               "marker_digest": marker_digest,
                               "evidence_digest": evidence["sha256"], "evidence": evidence.get("path")}
                    # The commit identity was taken from the live row the closed outcome
                    # recorded; when the evidence changed after the marker was written,
                    # that recorded digest, not the marker's, is the one bound to it.
                    candidate = recorded.get(node_id) if outcome_matches else None
                    if (isinstance(candidate, Mapping) and candidate.get("passed") is True
                            and candidate.get("node_id") == node_id
                            and candidate.get("attempt_id") == marker["attempt_id"]
                            and candidate.get("completion_gate") == marker["completion_gate"]
                            and candidate.get("marker_digest") == marker_digest
                            and re.fullmatch(r"[0-9a-f]{64}", str(candidate.get("evidence_digest") or ""))):
                        rebuilt["evidence_digest"] = candidate["evidence_digest"]
            except (OSError, ValueError, TypeError, AttributeError):
                rebuilt = None
        rows[node_id] = rebuilt or row
    return rows


def _reverify_forward_recovery(
    request: TerminalCommitRequest, existing_state_value: Mapping[str, Any]
) -> TerminalProof:
    """A82-7/§13.53.5 exact forward recovery proof.

    Re-entry after route-close/producer-finalize/envelope-seal must not fall
    back to `prove_terminal_authority` -- that function assumes an
    open-cycle, from-scratch quiescence/review-lease proof, which forward
    progress has already legitimately invalidated (finalize closes the
    cycle; close_route can flip node state). It also must not accept the
    stored `state` string alone as proof (that was the bypass this replaces).
    Instead it recomputes the exact terminal identity from the *current*
    route/marker/binding and requires it to still match the durable
    record's `terminal_commit_id`, and re-validates that the current
    registry owner/route binding is still the one on file. Either check
    failing is `transaction-conflict` with zero mutation -- never a silent
    pass-through.
    """
    try:
        route_file = Path(request.route_file).resolve()
        route = json.loads(route_file.read_text(encoding="utf-8"))
        if not isinstance(route, dict) or not route.get("route_id") or not route.get("route_hash"):
            return _proof_failure("route-identity-unverified")
        verify_request_identity(request, route)
        validate_owner_route(
            jobs=request.jobs, route_file=route_file, owner_attempt_id=request.owner_attempt_id
        )
        route_module = _route_module()
        gates = route_module.terminal_gate_observation(route, jobs=request.jobs, exact_terminal=True)
        if existing_state_value.get("state") == "owner-envelope-sealed":
            gates = _settled_gate_rows(route_module, route, request, gates)
        marker_digest = terminal_marker_digest(list(gates.values()))
        if producer_lifecycle_applies(route):
            binding = load_producer_binding(
                artifact_root=request.artifact_root,
                route_id=route["route_id"],
                owner_attempt_id=request.owner_attempt_id,
            )
            producer_digest = binding.digest or producer_binding_digest(binding.path)
        else:
            producer_digest = _digest(_canonical({
                "contract": "producer-binding-not-applicable/v1",
                "reason": "sealed-topology-nonproducer",
            }))
        recomputed = terminal_commit_id(
            route_id=route["route_id"], route_hash=route["route_hash"],
            owner_attempt_id=request.owner_attempt_id,
            marker_digest=marker_digest, producer_digest=producer_digest,
        )
    except TerminalCommitError as exc:
        return _proof_failure(exc.code, exc.detail)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return _proof_failure("route-identity-unverified")
    if recomputed != existing_state_value.get("terminal_commit_id"):
        return _proof_failure("transaction-conflict", "forward-recovery-identity-mismatch")
    try:
        children = _prove_route_children(request, route, gates)
    except (OSError, ValueError, TypeError) as exc:
        return _proof_failure("transaction-conflict", type(exc).__name__)
    if children.status != "proved":
        return children
    claim = dispatch_contract.terminal_claim_observation(
        request.jobs, route["route_id"], request.owner_attempt_id
    )
    if not isinstance(claim, Mapping):
        return _proof_failure("transaction-conflict", "terminal-claim-missing")
    proof_claim = claim.get("proof") if isinstance(claim.get("proof"), Mapping) else {}
    if proof_claim.get("terminal_commit_id") != recomputed:
        return _proof_failure("transaction-conflict", "terminal-claim-identity-mismatch")
    return TerminalProof("proved", None, "forward-recovery-replay")


def _unsettled_result(reason, detail=None):
    from route_authority import decide_continuation
    choice = decide_continuation(action="terminal-result", facts={"reason": reason, "detail": detail or ""})
    return TerminalCommitResult(choice.state, reason, detail,
        next_step={"action": choice.next_action, "retry_when": choice.retry_when} if choice.retry_when else None)


def settle_terminal_commit(request: TerminalCommitRequest, services: Any = None) -> TerminalCommitResult:
    production_services = services is None
    services = services if services is not None else TerminalCommitServices()
    # A forward retry must be allowed to inspect the durable transaction after
    # route-close/producer-finalize changed the live cycle state.  The original
    # claim already contains the exact identity; re-running the open-cycle
    # eligibility proof here would turn a recoverable retry into a false
    # ineligible result. But (A82-7/§13.53.5) that forward-recovery allowance
    # is not a blanket bypass keyed off "state != claimed" -- it is
    # conditioned on recomputing the exact `terminal_commit_id` from the
    # *current* route/marker/binding and requiring it to still match the
    # durable record. A stored state string alone proves nothing about
    # whether the owner/route/marker set is still the one that was claimed.
    existing_state_value: Optional[dict] = None
    try:
        existing_hint = _commit_state_path(request)
        if existing_hint.exists():
            existing_state_value = json.loads(existing_hint.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        existing_state_value = None
    if existing_state_value is not None and existing_state_value.get("state") != "claimed":
        proof = _reverify_forward_recovery(request, existing_state_value)
    else:
        proof = prove_terminal_authority(request)
    if proof.status != "proved":
        _record_attempt(request, proof.reason or "recovery-unavailable", proof.detail or "")
        return _unsettled_result(proof.reason, proof.detail)
    refusal_evidence: Optional[str] = None
    refusal_record = None
    try:
        route = json.loads(Path(request.route_file).read_text(encoding="utf-8"))
        route_module = _route_module()
        gates = route_module.terminal_gate_observation(route, jobs=request.jobs, exact_terminal=True)
        settled = existing_state_value is not None and existing_state_value.get("state") == "owner-envelope-sealed"
        if settled:
            gates = _settled_gate_rows(route_module, route, request, gates)
        markers = list(gates.values())
        terminal_nodes = tuple((route.get("workflow_contract") or {}).get("terminal_nodes") or ())
        marker_digest = terminal_marker_digest(markers)
        binding_value = None
        pending_primary = None
        owner_hint = (request.owner_handoff or {}).get("primary")
        if producer_lifecycle_applies(route):
            binding = load_producer_binding(artifact_root=request.artifact_root,
                                            route_id=route["route_id"], owner_attempt_id=request.owner_attempt_id)
            binding_value = binding.binding
            selected_primary = _valid_cycle_primary(owner_hint, root=request.artifact_root,
                                                    binding=binding_value)
            if selected_primary is None:
                selected_primary = _valid_cycle_primary(binding_value.get("primary"),
                                                        root=request.artifact_root, binding=binding_value)
            if route.get("capability") == "autopilot-spec":
                if (request.owner_handoff or {}).get("source") == "terminal-artifact":
                    selected_primary = (_valid_cycle_primary(binding_value.get("primary"),
                        root=request.artifact_root, binding=binding_value)
                        or _official_spec_primary(request.artifact_root, route, binding_value)
                        or selected_primary)
                elif selected_primary is None:
                    selected_primary = _official_spec_primary(request.artifact_root, route, binding_value)
            if (selected_primary is not None and binding_value.get("primary") != str(selected_primary)
                    and existing_state_value is None):
                pending_primary = selected_primary
            producer_digest = binding.digest or producer_binding_digest(binding.path)
        else:
            producer_digest = _digest(_canonical({"contract": "producer-binding-not-applicable/v1",
                                                  "reason": "sealed-topology-nonproducer"}))
        commit_id = terminal_commit_id(route_id=route["route_id"], route_hash=route["route_hash"],
                                       owner_attempt_id=request.owner_attempt_id,
                                       marker_digest=marker_digest, producer_digest=producer_digest)
        path = _commit_state_path(request)
        initial = {"schema_version": 1, "terminal_commit_id": commit_id,
                   "route_id": route["route_id"], "route_hash": route["route_hash"],
                   "owner_attempt_id": request.owner_attempt_id,
                   "terminal_marker_digest": marker_digest,
                   "producer_binding_digest": producer_digest, "state": "claimed"}
        # The terminal claim and the first durable commit record share the
        # existing jobs.log.lock.  This closes the snapshot->claim race with
        # start/retry/marker writers, which perform the matching claim-absent
        # check in their jobs-lock critical section.  No producer lock is held
        # here, preserving node -> jobs -> producer lock order.
        with _jobs_lock(request.jobs) as jobs_lock:
            fresh = (_reverify_forward_recovery(request, existing_state_value)
                     if existing_state_value is not None and existing_state_value.get("state") != "claimed"
                     else prove_terminal_authority(request))
            if fresh.status != "proved":
                raise TerminalCommitError(fresh.reason or "transaction-conflict", fresh.detail or "claim-proof-changed")
            fresh_gates = route_module.terminal_gate_observation(route, jobs=request.jobs, exact_terminal=True)
            if settled:
                fresh_gates = _settled_gate_rows(route_module, route, request, fresh_gates)
            if terminal_marker_digest(list(fresh_gates.values())) != marker_digest:
                raise TerminalCommitError("transaction-conflict", "claim-markers-changed")
            if pending_primary is not None:
                existing_claim = dispatch_contract.terminal_claim_observation(
                    request.jobs, route["route_id"], request.owner_attempt_id)
                if existing_claim is None:
                    binding_value = {**binding_value, "primary": str(pending_primary)}
                    binding_path = producer_binding_path(
                        request.artifact_root, route["route_id"], request.owner_attempt_id)
                    _atomic_json(binding_path, binding_value)
                    producer_digest = _digest(binding_path.read_bytes())
                    commit_id = terminal_commit_id(
                        route_id=route["route_id"], route_hash=route["route_hash"],
                        owner_attempt_id=request.owner_attempt_id,
                        marker_digest=marker_digest, producer_digest=producer_digest)
                    path = _commit_state_path(request)
                    initial = {"schema_version": 1, "terminal_commit_id": commit_id,
                               "route_id": route["route_id"], "route_hash": route["route_hash"],
                               "owner_attempt_id": request.owner_attempt_id,
                               "terminal_marker_digest": marker_digest,
                               "producer_binding_digest": producer_digest, "state": "claimed"}
                else:
                    # A claimant may have published the immutable registry fence
                    # and crashed before its local state file.  Under this same
                    # jobs lock, re-read the exact producer binding and only
                    # replay the claim when all route, owner, marker and digest
                    # identities still agree.  The claim's selected primary is
                    # authoritative over any later valid owner hint.
                    claim_proof = existing_claim.get("proof") if isinstance(existing_claim, dict) else None
                    if (existing_claim.get("schema_version") != 1
                            or existing_claim.get("contract") != dispatch_contract.TERMINAL_CLAIM_CONTRACT
                            or existing_claim.get("route_id") != route["route_id"]
                            or existing_claim.get("owner_attempt_id") != request.owner_attempt_id
                            or not isinstance(claim_proof, dict)
                            or claim_proof.get("terminal_marker_digest") != marker_digest):
                        raise TerminalCommitError("transaction-conflict", "terminal-claim-identity")
                    current_binding = load_producer_binding(
                        artifact_root=request.artifact_root, route_id=route["route_id"],
                        owner_attempt_id=request.owner_attempt_id)
                    current_digest = _digest(current_binding.path.read_bytes())
                    if current_binding.digest != current_digest:
                        raise TerminalCommitError("transaction-conflict", "terminal-claim-binding-changed")
                    expected_id = terminal_commit_id(
                        route_id=route["route_id"], route_hash=route["route_hash"],
                        owner_attempt_id=request.owner_attempt_id, marker_digest=marker_digest,
                        producer_digest=current_digest)
                    if (claim_proof.get("producer_binding_digest") != current_digest
                            or claim_proof.get("terminal_commit_id") != expected_id):
                        raise TerminalCommitError("transaction-conflict", "terminal-claim-binding")
                    binding_value = current_binding.binding
                    producer_digest = current_digest
                    commit_id = expected_id
                    path = _commit_state_path(request)
                    initial = {"schema_version": 1, "terminal_commit_id": commit_id,
                               "route_id": route["route_id"], "route_hash": route["route_hash"],
                               "owner_attempt_id": request.owner_attempt_id,
                               "terminal_marker_digest": marker_digest,
                               "producer_binding_digest": producer_digest, "state": "claimed"}
            if existing_state_value is None:
                prepare_campaign_goal(request, binding_value, commit_id)
            if campaign_goal_path(request).exists():
                intent = json.loads(campaign_goal_path(request).read_text())
                initial["campaign_goal_duty"] = {key: intent[key] for key in ("terminal_commit_id", "goal", "head")}
            dispatch_contract.claim_terminal_route_locked(
                request.jobs, route["route_id"], request.owner_attempt_id,
                lock_fd=jobs_lock.fileno(),
                proof={
                    "terminal_commit_id": commit_id,
                    "terminal_marker_digest": marker_digest,
                    "producer_binding_digest": producer_digest,
                },
            )
            try:
                _atomic_json(path, initial, exclusive=True)
            except FileExistsError:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if existing.get("terminal_commit_id") != commit_id:
                    raise TerminalCommitError("transaction-conflict", str(path))
        state = json.loads(path.read_text(encoding="utf-8"))
        checkpoint = getattr(services, "crash_after", None)
        if state.get("state") == "claimed":
            if checkpoint == "claim-after":
                raise RuntimeError("crash-after-claim")
            services.close_route(route, request.route_file, allow_unproven=False, jobs=request.jobs,
                                 expected_terminal_marker_digest=marker_digest,
                                 terminal_commit_id=commit_id,
                                 expected_owner_attempt_id=request.owner_attempt_id,
                                 expected_producer_binding_digest=producer_digest)
            state = _advance_state(path, commit_id, "claimed", "route-closed",
                                   {"route": "closed"})
            if checkpoint == "close-after":
                raise RuntimeError("crash-after-close")
        if state.get("state") == "route-closed":
            if binding_value is not None:
                finalize_args = {"expected_binding": binding_value, "jobs": request.jobs}
                primary = binding_value.get("primary")
                if isinstance(primary, str):
                    try:
                        import artifact_producer
                        record = artifact_producer.read_cycle_record(request.artifact_root,
                                                                     binding_value["cycle_id"])
                        directory = artifact_producer.cycle_dir(
                            request.artifact_root, record["campaign_id"],
                            binding_value["cycle_id"], record).resolve()
                        finalize_args["primary"] = Path(primary).resolve(strict=True).relative_to(directory).as_posix()
                    except (OSError, ValueError, KeyError, TypeError):
                        finalize_args["primary"] = primary
                # Read the lineage evidence before the call, so a refusal records
                # what the judgment saw rather than a lineage that moved after it.
                try:
                    import artifact_producer as _producer
                    refusal_record = _producer.read_cycle_record(
                        request.artifact_root, binding_value["cycle_id"])
                except (OSError, ValueError, KeyError, TypeError, ImportError):
                    refusal_record = None
                refusal_evidence = _finalize_refusal_evidence(request.artifact_root, refusal_record)
                services.finalize_exact_cycle(request.artifact_root, cycle_id=binding_value["cycle_id"],
                                              **finalize_args)
                state = _advance_state(path, commit_id, "route-closed", "producer-finalized",
                                       {"producer": "finalized"})
                if checkpoint == "finalize-after":
                    raise RuntimeError("crash-after-finalize")
            else:
                state = _advance_state(path, commit_id, "route-closed", "not-applicable",
                                       {"producer": "not-applicable"})
        if state.get("state") in {"producer-finalized", "not-applicable"}:
            if production_services:
                _verify_settled_outputs(request, route, commit_id, binding_value, gates)
            envelope = services.seal_envelope(request=request, route=route, commit_id=commit_id,
                                               gates=gates, binding=binding_value, slot=path.parent,
                                               terminal_nodes=terminal_nodes)
            if envelope is None:
                _record_attempt(request, "recovery-unavailable", "material-primary-required")
                return TerminalCommitResult("needs-owner", "recovery-unavailable", "material-primary-required",
                                            terminal_nodes)
            _advance_state(path, commit_id, state["state"], "owner-envelope-sealed",
                           {"envelope": "sealed"})
            return _completed_result(request, services, route, binding_value, terminal_nodes, envelope)
        if state.get("state") == "owner-envelope-sealed":
            if production_services:
                _verify_settled_outputs(request, route, commit_id, binding_value, gates, historical=True)
            try:
                envelope_text, after_seal = _sealed_owner_envelope(request, commit_id)
            except TerminalCommitError as exc:
                _record_attempt(request, exc.code, exc.detail)
                return TerminalCommitResult("recoverable", exc.code, exc.detail, terminal_nodes)
            # §45 D-127: the stored envelope is delivered as it was; a report that
            # changed or went away afterwards is information beside it, not a failure.
            return _completed_result(request, services, route, binding_value, terminal_nodes,
                                     envelope_text, after_seal)
        return TerminalCommitResult("recoverable", "recovery-unavailable", "partial-state", terminal_nodes)
    except TerminalCommitError as exc:
        from route_authority import deterministic_finalize_refusal
        evidence = refusal_evidence if deterministic_finalize_refusal(exc.code, exc.detail) else None
        if evidence is not None and str(exc.detail).startswith(_OUTPUT_INVALID):
            # The named files can only be read once the refusal names them; the lineage half is
            # still what the judgment saw, so it must not have moved meanwhile.
            unchanged = _finalize_refusal_evidence(request.artifact_root, refusal_record) == evidence
            evidence = (_finalize_refusal_evidence(request.artifact_root, refusal_record, exc.detail)
                        if unchanged else None)
        _record_attempt(request, exc.code, exc.detail, evidence=evidence)
        return _unsettled_result(exc.code, exc.detail)
    except RuntimeError as exc:
        _record_attempt(request, "recovery-unavailable", str(exc))
        return TerminalCommitResult("recoverable", "recovery-unavailable", str(exc))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _record_attempt(request, "recovery-unavailable", str(exc))
        return TerminalCommitResult("recoverable", "recovery-unavailable", str(exc))


def _missing_after_seal(artifact_root: Path, primary: Path) -> str:
    """Why the sealed report is not there: its cycle was deleted since (§45 D-126), or it moved on.

    Information beside the stored envelope, never a failure."""
    directory = Path(artifact_root) / ".runtime/artifact-producer/v1/cycles"
    try:
        names = os.listdir(str(directory))
    except OSError:
        return "primary-missing-after-seal"
    text = primary.as_posix()
    for name in names:
        try:
            raw = (directory / name).read_bytes()
            if b'"deleted_at"' not in raw:
                continue
            record = json.loads(raw)
        except (OSError, ValueError):
            continue
        locator = record.get("locator") if isinstance(record, dict) else None
        if isinstance(locator, str) and locator and record.get("deleted_at") and f"/{locator}/" in text:
            return "cycle-deleted-after-seal"
    return "primary-missing-after-seal"


def _sealed_owner_envelope(request, commit_id):
    """The stored envelope text and what became of its primary report afterwards.

    The envelope and its content digest, and the commit identity they were sealed
    under, are proved.  The report the envelope names is judged only as news
    (§45 D-127): `None` when it still holds the sealed bytes, else
    `primary-changed-after-seal`, `primary-missing-after-seal` (moved or removed) or
    `cycle-deleted-after-seal` (its cycle was deleted, §45 D-126).  Nothing here fails because the report moved on."""
    slot = _commit_state_path(request).parent
    try:
        meta = json.loads((slot / "owner-envelope.json").read_text())
        text = (slot / "owner-envelope.txt").read_text()
    except (OSError, ValueError, TypeError) as exc:
        raise TerminalCommitError("recovery-unavailable", "envelope-unreadable") from exc
    if meta.get("terminal_commit_id") != commit_id:
        raise TerminalCommitError("transaction-conflict", "envelope-identity-mismatch")
    if _digest(text.encode()) != meta.get("content_digest"):
        raise TerminalCommitError("transaction-conflict", "envelope-content-mismatch")
    primary = Path(meta.get("primary_path") or "")
    if not primary.is_absolute():
        raise TerminalCommitError("recovery-unavailable", "primary-no-longer-in-root")
    if not _in_root_regular(primary, request.artifact_root.resolve()):
        return text, _missing_after_seal(request.artifact_root, primary)
    try:
        sealed_bytes = primary.read_bytes()
    except OSError:
        return text, _missing_after_seal(request.artifact_root, primary)
    if _digest(sealed_bytes) != meta.get("primary_digest"):
        return text, "primary-changed-after-seal"
    return text, None


def _read_sealed_owner_envelope(request, commit_id):
    """One read-only envelope proof for settlement replay and delivery."""
    return _sealed_owner_envelope(request, commit_id)[0]


def _verify_settled_outputs(request, route, commit_id, binding, gates, *, historical=False):
    """The closure is this settlement's own: it names the settlement, or its parent closed and sealed
    these same results first and the closure stays as it was sealed."""
    from capability_route_close import closes_same_results
    outcome = json.loads(_route_module().outcome_path(request.route_file).read_text())
    if (outcome.get("terminal_gate_proven") is not True
            or outcome.get("route_id") != route["route_id"]
            or outcome.get("route_hash") != route["route_hash"]
            or not (outcome.get("terminal_commit_id") == commit_id
                    and outcome.get("terminal_owner_attempt_id") == request.owner_attempt_id
                    or closes_same_results(outcome, gates, terminal_marker_digest(list(gates.values()))))):
        raise TerminalCommitError("transaction-conflict", "settled-outcome-mismatch")
    if binding is not None:
        import artifact_producer
        _producer_operation(artifact_producer.observe_finalized_cycle if historical else
                            artifact_producer.verify_finalized_cycle, request.artifact_root,
            cycle_id=binding["cycle_id"], expected_binding=binding)


def load_active_cleanup_scope(state_root, owner_attempt_id: str) -> CleanupScope | None:
    from dispatch_budget_record import terminal_handoff_root
    path = terminal_handoff_root(state_root, owner_attempt_id, 0).parent
    # An intent published just before a crash is already a restrictive state;
    # a missing scope sidecar must not restore unrestricted owner authority.
    matches = list(path.glob("*/prompt-intent.json"))
    if not matches:
        return None
    # D7/§13.53.9: the ordinal segment (`.../<ordinal>/cleanup-scope.json`) is
    # an integer, but `Path.glob` returns matches in directory order (not
    # even reliably lexical) -- picking `matches[-1]` as "the latest" silently
    # selects the wrong scope once ordinal 10 exists alongside ordinal 9, or
    # on any filesystem/glob ordering that doesn't happen to sort ascending.
    # Parse and sort numerically; a non-numeric ordinal segment is dropped
    # rather than guessed at.
    def _ordinal(candidate: Path) -> Optional[int]:
        try:
            return int(candidate.parent.name)
        except (ValueError, TypeError):
            return None

    numbered = sorted(
        (m for m in matches if _ordinal(m) is not None), key=_ordinal
    )
    if not numbered:
        return None
    try:
        intent = json.loads(numbered[-1].read_text(encoding="utf-8"))
        raw = intent["cleanup_scope"]
        digest = hashlib.sha256(_canonical({k: v for k, v in raw.items() if k != "scope_digest"})).hexdigest()
        if (digest != raw.get("scope_digest") or raw.get("owner_attempt_id") != owner_attempt_id
                or raw.get("claim_id") != intent.get("claim_id")
                or raw.get("intent_id") != intent.get("intent_id")):
            raise TerminalCommitError("transaction-conflict", "cleanup-scope-identity")
        return CleanupScope(
            artifact_root=Path(raw.get("artifact_root", ".")), route_id=raw.get("route_id", ""),
            cycle_id=raw.get("cycle_id"), owner_attempt_id=raw.get("owner_attempt_id", owner_attempt_id),
            route_hash=raw.get("route_hash", ""), terminal_commit_id=raw.get("terminal_commit_id", ""),
            claim_id=raw.get("claim_id", ""), intent_id=raw.get("intent_id", ""),
            allowed_targets=tuple(Path(x) for x in raw.get("allowed_targets", [])),
            allowed_write_roots=tuple(Path(x) for x in raw.get("allowed_write_roots", [])),
            allowed_read_roots=tuple(Path(x) for x in raw.get("allowed_read_roots", [])),
            allowed_recovery_targets=tuple(Path(x) for x in raw.get("allowed_recovery_targets", [])),
            allowed_operations=tuple(raw.get("allowed_operations", ())),
            expires_at=raw.get("expires_at"), one_use=bool(raw.get("one_use", True)),
            consumed=(numbered[-1].parent / "cleanup-consumed.json").exists(), scope_digest=raw.get("scope_digest", ""),
        )
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise TerminalCommitError("recovery-unavailable", "cleanup-scope-unreadable") from exc


def authorize_cleanup_operation(scope: CleanupScope, *, operation: str, target: Optional[Path],
                                route_id: str, cycle_id: Optional[str],
                                owner_attempt_id: Optional[str] = None,
                                route_hash: Optional[str] = None,
                                terminal_commit_id: Optional[str] = None,
                                claim_id: Optional[str] = None,
                                intent_id: Optional[str] = None) -> CleanupVerdict:
    if operation not in set(scope.allowed_operations):
        return CleanupVerdict("denied-operation", operation)
    if route_id != scope.route_id:
        return CleanupVerdict("denied-route", route_id)
    identity = (
        ("owner_attempt_id", owner_attempt_id, scope.owner_attempt_id),
        ("route_hash", route_hash, scope.route_hash),
        ("terminal_commit_id", terminal_commit_id, scope.terminal_commit_id),
        ("claim_id", claim_id, scope.claim_id),
        ("intent_id", intent_id, scope.intent_id),
    )
    for name, supplied, recorded in identity:
        if recorded and supplied != recorded:
            return CleanupVerdict("denied-identity", name)
    if scope.cycle_id is not None and cycle_id != scope.cycle_id:
        return CleanupVerdict("denied-cycle", str(cycle_id))
    if scope.expires_at is not None and time.time() >= float(scope.expires_at):
        return CleanupVerdict("denied-expired")
    if scope.one_use and scope.consumed:
        return CleanupVerdict("denied-consumed")
    if target is not None:
        target = Path(target).resolve()
        if operation in {"close-forward-recovery", "finalize-forward-recovery"}:
            return (CleanupVerdict("allowed") if target in {p.resolve() for p in scope.allowed_recovery_targets}
                    else CleanupVerdict("denied-target", str(target)))
        roots = scope.allowed_read_roots if operation in {"read", "verify"} else scope.allowed_write_roots
        roots = roots or scope.allowed_targets
        if not any(target == p.resolve() or p.resolve() in target.parents for p in roots):
            return CleanupVerdict("denied-target", str(target))
    elif operation in {"read", "verify", "partial-report", "final-report"}:
        return CleanupVerdict("denied-target", "explicit-target-required")
    return CleanupVerdict("allowed")


def authorize_bound_cleanup(scope, *, operation, target, owner_attempt_id, route_id, cycle_id=None):
    """The loaded, digest-verified scope supplies transaction identities.

    Caller identities still come from the immutable launch environment;
    knowing a route name does not make a foreign owner its cleanup holder.
    """
    return authorize_cleanup_operation(
        scope, operation=operation, target=target, owner_attempt_id=owner_attempt_id,
        route_id=route_id, cycle_id=cycle_id if cycle_id is not None else scope.cycle_id,
        route_hash=scope.route_hash, terminal_commit_id=scope.terminal_commit_id,
        claim_id=scope.claim_id, intent_id=scope.intent_id)


def require_current_cleanup(operation, *, target=None, cycle_id=None, jobs=None, environ=None):
    """Common direct-writer guard, including post-join owners with no child.

    `environ` names the caller's launch environment when it is not this process's own
    (a launcher checking on behalf of the detached child it is about to start)."""
    environ = os.environ if environ is None else environ
    # A detached settlement child carries its owner without the descendant tag.
    owner = environ.get("AGENT_DISPATCH_ATTEMPT_ID", "") or environ.get(
        dispatch_contract.CLEANUP_OWNER_ENV, "")
    if not owner:
        return
    registry = jobs or environ.get("AGENT_DISPATCH_JOBS")
    state_root = Path(registry).parent if registry else dispatch_contract.resolve_dispatch_state_root(
        dispatch_contract.resolve_agent_home())
    scope = load_active_cleanup_scope(state_root, owner)
    if scope is None:
        return
    verdict = authorize_bound_cleanup(scope, operation=operation, target=target,
                                      owner_attempt_id=owner,
                                      route_id=environ.get("AGENT_ROUTE_ID", ""), cycle_id=cycle_id)
    if verdict.verdict != "allowed":
        raise TerminalCommitError("recovery-unavailable", "cleanup-scope-" + verdict.verdict)
    return scope


def cleanup_tool_permission(scope, *, tool, arguments, cwd, owner_attempt_id, route_id):
    """Closed native tool surface; shell prefixes never grant permission."""
    import shlex
    operation, target = "denied", None
    if tool in {"Read", "Write", "ArtifactWrite"}:
        value = arguments.get("file_path")
        if isinstance(value, str) and value:
            target = Path(value)
            if not target.is_absolute():
                target = Path(cwd) / target
            operation = "read" if tool == "Read" else "partial-report"
    elif tool in {"Bash", "Shell", "shell", "bash"}:
        command = arguments.get("command", "")
        if isinstance(command, str) and not any(c in command for c in "$`\n\r;&|<>()"):
            try:
                parts = shlex.split(command)
            except ValueError:
                parts = []
            helper = Path(__file__).resolve()
            if (len(parts) == 3 and parts[0] in {"python3", sys.executable}
                    and Path(parts[1]).is_absolute() and Path(parts[1]).resolve() == helper
                    and parts[2] == "cleanup-recover" and scope.terminal_commit_id):
                operation = "close-forward-recovery"
    return authorize_bound_cleanup(scope, operation=operation, target=target,
                                   owner_attempt_id=owner_attempt_id, route_id=route_id)


def owner_workflow_gaps(jobs, metadata, route):
    """One read-only diagnosis for execution handback and legacy recovery."""
    if metadata.get("workflow_completion") != "runtime-v1":
        return {}
    module = _route_module()
    missing = {}
    for node in route["nodes"]:
        if module.owner_executed_terminal(node):
            missing.update(module.owner_terminal_prerequisites(route, node, Path(jobs)))
        elif node.get("terminal") and node.get("dispatch_depth") == 2:
            proof = module._marker_identity_row(route, node, node["id"], node.get("terminal_gate"),
                                                jobs=Path(jobs), exact_terminal=True)
            if not proof.get("passed"):
                missing[node["id"]] = proof.get("reason", "unproven")
    return missing  # The executor's own handoff can only be proved after it exits.


def _completion_owner_choice(jobs, status, metadata, *, executing=False,
                             selected_registry_rows=None):
    import route_parent_close
    import unit_continue
    from route_authority import decide_continuation
    return decide_continuation(action="completion-owner", status=status, metadata=metadata,
        facts={"closing": route_parent_close.row_requested(
            metadata, jobs, registry_rows=selected_registry_rows), "executing": executing,
            "continued": unit_continue.continued_by_later_turn(jobs, metadata)})


def owner_workflow_continuation(jobs, owner_attempt_id, route_file):
    """Keep the executing owner until the declared work can enter settlement.

    This consumes the same terminal-gate observation as settlement. A model's
    PASS text is still a proposal here; committing it first would strand any
    missing stage after the only executor exits. No preset stages are added.
    """
    from dispatch_completion_join import exact_attempt_row
    row = exact_attempt_row(Path(jobs), owner_attempt_id)
    if not _completion_owner_choice(jobs, row.status, row.metadata, executing=True).allowed:
        return None
    route = json.loads(Path(route_file).read_text())
    missing = owner_workflow_gaps(jobs, row.metadata, route)
    from route_authority import decide_continuation
    choice = decide_continuation(action="completion-state", facts={"gate_only": True,
        "gates": {node: {"passed": False, "reason": reason} for node, reason in missing.items()}})
    if choice.allowed:
        return None
    text = (
        "[workflow-completion-pending]\n"
        "Your report is preserved, but the selected route still lacks completion evidence: "
        + json.dumps(missing, ensure_ascii=False, sort_keys=True)
        + ". Continue this same owner and the remaining declared stages through the assigned checked stage surface. "
        "Use the existing task and user answers; do not add preset stages, ask again, or create another owner. "
        "When a child starts, yield runtime_wait: registered-children so the runtime collects it. "
        "Return the final handoff after the declared stages finish. If execution cannot proceed, "
        "report the actual blocker and retained report instead of PASS. Runtime settlement owns close/finalize."
    )
    reviews = [node for node in one_shot_review_nodes(route) if node["id"] in missing]
    if reviews:
        text += "\n" + _middle_cell_review_sentence(route, route_file, reviews, missing, jobs)
    return text


def _middle_cell_review_sentence(route, route_file, reviews, missing, jobs):
    """What is true of the middle cell's review when its owner ends without it standing: it has not run, it
    passed work the owner has since changed, it blocked (the verdict text's own instruction), or its rounds are
    spent. The owner cannot close the review itself, so each sentence leads to the one start command or to the end."""
    import review_round_cap as ROUND
    import worker_bootstrap
    from route_form import one_shot_test_node
    # The reviews come first; the test (from `strong`) is the missing node only once every review stands.
    test = one_shot_test_node(route)
    reviews = [node for node in reviews if test is None or node["id"] != test["id"]] or reviews
    what = "independent test" if test is not None and reviews[0]["id"] == test["id"] else "independent review"
    # One command starts the whole review group (any member names it; the anchor is the first).
    anchor = reviews[0].get("parallel_anchor") or reviews[0]["id"]
    start = (f"`{worker_bootstrap.route_start_command(route_file, anchor, jobs=jobs)}` and yield "
             "runtime_wait: registered-children")
    no_inline = (f"You cannot {'test' if what == 'independent test' else 'review'} your own work or close this "
                 f"{what.split()[-1]} inline; do not report PASS without it.")
    if what == "independent test":
        # What the test's handoff and its refused start say: an open FAIL, no round, running, or unreadable.
        fields = worker_bootstrap.one_shot_test_followup(route, route_file, jobs)
        if fields:
            return worker_bootstrap.continuation_followup_text(fields)
    lineage = worker_bootstrap._lineage_rows(route, jobs)
    blocking, ran_without_verdict = [], False
    for review in reviews:
        rows = [(status, meta) for status, meta in lineage.get(review["id"], ())]
        verdicts = [(status, meta) for status, meta in rows   # the test runs as a stage worker: its own type
                    if ROUND.classify_round_row(status, meta, worker_type=meta.get("worker_type") or "review") == "verdict"]
        if verdicts and ROUND.last_verdict_blocking(rows, "review") and what == "independent review":
            blocking.append((review, verdicts[-1][1]))
        elif rows and not verdicts:
            ran_without_verdict = True
    if blocking:
        # Every blocking leg of a review group is named; the owner fixes them in one pass.
        fixes = [fields for fields in (worker_bootstrap.continuation_followup_fields(route, review, meta, jobs, route_file)
                                       for review, meta in blocking) if fields.get("owner_fixes")]
        if fixes:
            return worker_bootstrap.continuation_followup_text(fixes if len(fixes) > 1 else fixes[0])
        return ("Your route's independent review blocks your current work. Fix the blocking findings in its report, "
                f"commit, then start it again with exactly: {start}. {no_inline}")
    stale = [str(missing[review["id"]]).startswith(("completion-review-source-stale", "completion-test-source-stale"))
             for review in reviews]
    if any(stale) and not all(stale):
        # Some legs of a group passed before the work changed and the rest gave no verdict or have not run.
        return (f"Part of your route's {what} passed but the work changed after it, and the rest ended "
                f"without a verdict or has not run. Commit your work, then start the {what.split()[-1]} again with "
                f"exactly: {start}. {no_inline}")
    if any(stale):
        return (f"Your route's {what} passed, but the work changed after it. Commit your work, then start "
                f"the {what.split()[-1]} again with exactly: {start}. {no_inline}")
    if ran_without_verdict:
        return (f"Your route's {what} ended without a verdict. Commit your work, then start it again with "
                f"exactly: {start}. {no_inline}")
    return (f"Your route's {what} has not run. Commit your work, then start it with exactly: "
            f"{start}. {no_inline}")


def _historical_request(jobs, status, metadata, *, selected_registry_rows=None, observer=None):
    """Locate a past transaction without granting current launch authority."""
    if not _completion_owner_choice(
            jobs, status, metadata,
            selected_registry_rows=selected_registry_rows).allowed:
        return None
    import owner_route_binding
    fields, meta = owner_route_binding._owner_snapshot(
        Path(jobs), metadata["attempt_id"], rows=selected_registry_rows)
    # Standard owners follow recorded route adoption. Quick owners seal route_*.
    owner, _ = owner_route_binding.resolve_owner_route_lifecycle(
        Path(jobs), owner_attempt_id=metadata["attempt_id"],
        registry_rows=selected_registry_rows, **({"observer": observer} if observer is not None else {}))
    path = Path(owner.route_file if owner else meta.get("route_file", "")).resolve()
    if observer is not None:
        observer("file", path)
    route = json.loads(path.read_text())
    digest = route_identity.route_hash(route)
    if (route.get("route_hash") != digest or route.get("route_id") != route_identity.route_id_from_hash(digest)
            or (owner and (owner.route_id != route["route_id"] or owner.route_hash != digest))
            or (not owner and (not serial_attempt_route(route)
                or meta.get("route_id") != route["route_id"] or meta.get("route_hash") != digest))
            or fields[1] not in {"open", "running", "done"} or meta.get("attempt_id") != metadata["attempt_id"]
            or meta.get("registered_worker") != "1" or meta.get("dispatch_depth") != "1"
            or not dispatch_contract.finishes_route(meta) or meta.get("harness") not in dispatch_contract.WRAPPER_PARENT_HARNESSES
            or (fields[1] == "done" and not verdict_pass(meta))):
        raise TerminalCommitError("route-identity-unverified", "historical-owner-identity")
    root = Path(route["artifact_root"]).resolve()
    # Canonical route placement is an existing locator, not a filesystem search.
    if path.parent.name == "routes" and path.parent.parent.name == ".runtime":
        root = path.parent.parent.parent
    return TerminalCommitRequest(path, metadata["attempt_id"], Path(jobs), root)


def recorded_owner_completion_notice(jobs, status, metadata, *, observer=None):
    """Last recorded diagnosis only; never verify settlement or publication.

    A sealed checkpoint is still pending here. Only the exact stored completion
    receipt can retire a notice; this reader grants no completion authority.
    """
    result = {"attempt_id": metadata.get("attempt_id"), "state": "closure-pending"}
    try:
        if observer is not None:
            observer("file", Path(jobs))
        request = _historical_request(jobs, status, metadata, observer=observer)
        if request is None:
            return {**result, "state": "not-applicable"}
        route = json.loads(request.route_file.read_text())
        result.update(route_id=route["route_id"], route_hash=route["route_hash"],
                      artifact_root=str(request.artifact_root), checkpoint="not-claimed")
        path = _commit_state_path(request)
        if observer is not None:
            observer("file", path)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            fd = None
        if fd is not None:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
                    raise ValueError("notice-transaction-unreadable")
                state = json.loads(stream.read(64 * 1024 + 1))
            if (not isinstance(state, dict) or state.get("schema_version") != 1
                    or state.get("route_id") != route["route_id"]
                    or state.get("route_hash") != route["route_hash"]
                    or state.get("owner_attempt_id") != request.owner_attempt_id
                    or state.get("state") not in {"claimed", "route-closed", "producer-finalized",
                                                   "not-applicable", "owner-envelope-sealed"}
                    or not all(isinstance(state.get(k), str) and state[k]
                               for k in ("terminal_marker_digest", "producer_binding_digest"))
                    or state.get("terminal_commit_id") != terminal_commit_id(
                        route_id=route["route_id"], route_hash=route["route_hash"],
                        owner_attempt_id=request.owner_attempt_id,
                        marker_digest=state["terminal_marker_digest"],
                        producer_digest=state["producer_binding_digest"])):
                raise ValueError("notice-transaction-binding-mismatch")
            result["checkpoint"] = state["state"]
        refusal = last_owner_refusal(request, observer=observer)
        if refusal is not None:
            result.update(last_refusal=refusal, last_refusal_reason=refusal["reason"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result.update(state="unknown", reason=getattr(exc, "code", "recorded-diagnosis-unavailable"))
        result.pop("checkpoint", None)
    return result


def _observe_settled_transaction(request, state, *, selected_registry_rows=None, publication=False):
    """Prove immutable history and current obligations without locks or repairs.

    The shared-spec publication is read only when a caller asks for it: it is
    information beside the completion, never part of whether the work completed.
    """
    route = json.loads(request.route_file.read_text())
    module = _route_module()
    gates = _settled_gate_rows(module, route, request,
        {n["id"]: {} for n in route.get("nodes", []) if n.get("terminal")},
        historical=True, registry_rows=selected_registry_rows)
    binding = (load_producer_binding(artifact_root=request.artifact_root,
        route_id=route["route_id"], owner_attempt_id=request.owner_attempt_id,
        historical=True) if producer_lifecycle_applies(route) else None)
    if binding and binding.binding.get("route_hash") != route["route_hash"]:
        raise TerminalCommitError("producer-binding-mismatch", "route-hash")
    producer_digest = binding.digest if binding else _digest(_canonical({
        "contract": "producer-binding-not-applicable/v1", "reason": "sealed-topology-nonproducer"}))
    commit_id = terminal_commit_id(route_id=route["route_id"], route_hash=route["route_hash"],
        owner_attempt_id=request.owner_attempt_id, marker_digest=terminal_marker_digest(list(gates.values())),
        producer_digest=producer_digest)
    claim = dispatch_contract.terminal_claim_observation(request.jobs, route["route_id"], request.owner_attempt_id)
    if (commit_id != state.get("terminal_commit_id") or not isinstance(claim, Mapping)
            or (claim.get("proof") or {}).get("terminal_commit_id") != commit_id):
        raise TerminalCommitError("transaction-conflict", "historical-terminal-identity")
    children = _prove_route_children(
        request, route, gates, registry_rows=selected_registry_rows, settled=True)
    if children.status != "proved":
        raise TerminalCommitError(children.reason or "child-not-quiescent", children.detail or "")
    value = binding.binding if binding else None
    _verify_settled_outputs(request, route, commit_id, value, gates, historical=True)
    envelope = _read_sealed_owner_envelope(request, commit_id)
    publication = _publication_observation(request, route, value) if publication else None
    goal_path = campaign_goal_path(request)
    goal = json.loads(goal_path.read_text()) if goal_path.exists() else None
    if goal is not None and (not isinstance(goal, Mapping)
            or goal.get("status") not in {"pending", "satisfied", "skipped"}
            or goal.get("terminal_commit_id") != commit_id):
        raise TerminalCommitError("transaction-conflict", "campaign-goal-identity")
    goal_pending = bool(state.get("campaign_goal_duty") and goal is None
                        or goal is not None and goal["status"] == "pending")
    return envelope, publication, goal_pending


def _completion_request(jobs, status, metadata, *, selected_registry_rows=None):
    """The launch contract, not terminal words alone, assigns workflow closure."""
    if not _completion_owner_choice(
            jobs, status, metadata,
            selected_registry_rows=selected_registry_rows).allowed:
        return None
    import owner_route_binding
    binding, _ = owner_route_binding.resolve_owner_route_lifecycle(
        Path(jobs), owner_attempt_id=metadata["attempt_id"],
        registry_rows=selected_registry_rows)
    path = Path(binding.route_file if binding else metadata.get("route_file", ""))
    route = json.loads(path.read_text())
    handoff = _exact_owner_handoff(
        Path(jobs), metadata["attempt_id"], route,
        registry_rows=selected_registry_rows)
    explicit_handoff = metadata.get("owner_handoff")
    if isinstance(explicit_handoff, Mapping) and isinstance(explicit_handoff.get("primary"), str):
        handoff = {"primary": explicit_handoff["primary"]}
    # Optional goal judgment: metadata alone is insufficient; the exact
    # owner-bound primary artifact is authoritative across harnesses.
    goal, _goal_source = read_owner_campaign_goal((handoff or {}).get("primary"))
    request = TerminalCommitRequest(path, metadata["attempt_id"], Path(jobs),
                                    Path(route["artifact_root"]), handoff, goal)
    verify_request_identity(request, route, registry_rows=selected_registry_rows)
    validate_owner_route(jobs=request.jobs, route_file=path,
                         owner_attempt_id=request.owner_attempt_id,
                         registry_rows=selected_registry_rows)
    return request


@dataclass(frozen=True)
class CompletionState:
    """Compatibility projection of the common completion decision."""
    state: str
    reason: str = ""
    next_action: str = ""
    retry_when: str = ""

    @property
    def settled(self):
        from route_authority import completion_satisfied
        return completion_satisfied(self.state)


from route_authority import PROVEN_BLOCKED_GATE_REASONS as _PROVEN_BLOCKED_GATE_REASONS


def owner_completion_state(jobs, status, metadata, *, selected_registry_rows=None) -> CompletionState:
    """Observe immutable settlement bytes; the common admission selects their state."""
    import dispatch_registry_cache
    with dispatch_registry_cache.registry_read_scope():
        if selected_registry_rows is None:
            return _owner_completion_state_scoped(jobs, status, metadata)
        return _owner_completion_state_scoped(
            jobs, status, metadata, selected_registry_rows=selected_registry_rows)


def _owner_completion_state_scoped(jobs, status, metadata, *, selected_registry_rows=None) -> CompletionState:
    from route_authority import decide_continuation
    facts = {}
    try:
        request = _historical_request(
            jobs, status, metadata, selected_registry_rows=selected_registry_rows)
        if request is None:
            return CompletionState("not-applicable")
        path = _commit_state_path(request)
        facts["commit_exists"] = path.exists()
        if facts["commit_exists"]:
            state = json.loads(path.read_text())
            if not isinstance(state, dict):
                raise ValueError("terminal-checkpoint-invalid")
            facts["checkpoint"] = state.get("state")
            if facts["checkpoint"] == "claimed":
                from capability_route_close import _outcome_replay_matches, closes_same_results
                from dispatch_notice_state import closed_outcome
                route = json.loads(request.route_file.read_text())
                outcome = closed_outcome(request.route_file, route)
                if outcome:
                    if type(outcome.get("terminal_gate_proven")) is not bool:
                        raise ValueError("route-close-outcome-invalid")
                    if "terminal_owner_attempt_id" in outcome:
                        owner = _component(outcome["terminal_owner_attempt_id"], "owner")
                        if owner == "-":
                            raise ValueError("route-close-outcome-invalid")
                    for key in ("terminal_commit_id", "terminal_marker_digest", "producer_binding_digest"):
                        if key in outcome and not re.fullmatch(r"sha256:[0-9a-f]{64}", outcome[key]):
                            raise ValueError("route-close-outcome-invalid")
                    identity = dict(route_id=route["route_id"], route_hash=route["route_hash"],
                                    owner_attempt_id=request.owner_attempt_id)
                    marker, binding = state["terminal_marker_digest"], state["producer_binding_digest"]
                    commit = terminal_commit_id(**identity, marker_digest=marker, producer_digest=binding)
                    if state["terminal_commit_id"] != commit:
                        raise ValueError("terminal-checkpoint-binding-mismatch")
                    facts["claimed_close_conflict"] = not _outcome_replay_matches(
                        outcome, **identity, terminal_commit_id=commit,
                        terminal_marker_digest=marker, producer_binding_digest=binding,
                        allow_partial_history=True) and not closes_same_results(
                            outcome, _route_module().terminal_gate_observation(
                                route, jobs=request.jobs, exact_terminal=True), marker)
            elif facts["checkpoint"] == "route-closed":
                # A deterministic finalize refusal whose recorded lineage
                # evidence still holds is a proven-permanent block: the same
                # settle would produce the same refusal.
                facts["finalize_refusal_held"] = _finalize_refusal_held(request, facts["checkpoint"])
            elif facts["checkpoint"] == "owner-envelope-sealed":
                _, _, goal_pending = _observe_settled_transaction(
                    request, state, selected_registry_rows=selected_registry_rows)
                facts["goal_pending"] = goal_pending
        else:
            request = _completion_request(
                jobs, status, metadata, selected_registry_rows=selected_registry_rows)
            route = json.loads(request.route_file.read_text())
            import dispatch_registry_cache
            snapshot = dispatch_registry_cache.registry_snapshot(request.jobs)
            if not snapshot.matches_jobs(request.jobs):
                facts["error"] = "registry-generation-changed"
            elif not snapshot.complete:
                facts["error"] = snapshot.reason or "registry-incomplete"
            elif (selected_registry_rows is not None
                    and not snapshot.contains_current_attempt(
                        selected_registry_rows,
                        attempt_id=str(metadata.get("attempt_id") or ""),
                        status=status)):
                # A bounded selection identifies the owner candidate only. It
                # cannot be promoted to complete authority or mixed with a
                # different current registry generation at the terminal gate.
                facts["error"] = "registry-generation-changed"
            else:
                facts["gates"] = _route_module().terminal_gate_observation(
                    route, jobs=request.jobs, exact_terminal=True,
                    registry_snapshot=snapshot)
    except (OSError, ValueError, KeyError, TypeError, TerminalCommitError) as exc:
        facts["error"] = str(getattr(exc, "code", type(exc).__name__))
    choice = decide_continuation(action="completion-state", facts=facts)
    return CompletionState(choice.state, choice.reason, choice.next_action, choice.retry_when)


def owner_completion_pending(jobs, status, metadata) -> bool:
    """Compatibility bool; delivery/inspection use the full common state."""
    return owner_completion_state(jobs, status, metadata).state in {"pending", "unknown"}


def completed_owner_handoff(jobs, status, metadata):
    """Expose the proved report after the shared consumer classified success."""
    request = _historical_request(jobs, status, metadata)
    if request is None or owner_completion_state(jobs, status, metadata).state != "complete":
        return None
    state = json.loads(_commit_state_path(request).read_text())
    return _observe_settled_transaction(request, state)[0]


def completed_owner_publication(jobs, status, metadata):
    """Publication uses the same exact historical judgment as completion."""
    request = _historical_request(jobs, status, metadata)
    if request is None or owner_completion_state(jobs, status, metadata).state != "complete":
        return None
    state = json.loads(_commit_state_path(request).read_text())
    return _observe_settled_transaction(request, state, publication=True)[1]


def inspect_owner_completion(jobs, status, metadata):
    """Read-only closure diagnosis; used by public start and operator recovery."""
    result = {"attempt_id": metadata.get("attempt_id"), "state": "closure-pending"}
    try:
        request = _completion_request(jobs, status, metadata)
        if request is None:
            return {**result, "state": "not-applicable"}
        route = json.loads(request.route_file.read_text())
        result["terminal_gates"] = _route_module().terminal_gate_observation(
            route, jobs=Path(jobs), exact_terminal=True)
        result["process"] = dispatch_contract.attempt_process_quiescence(metadata, terminal_receipt=True).state
        completion = owner_completion_state(jobs, status, metadata)
        result.update(state="completed" if completion.state == "complete" else "closure-pending",
                      reason=completion.reason, next_action=completion.next_action, retry_when=completion.retry_when)
        path = _commit_state_path(request)
        result["checkpoint"] = json.loads(path.read_text()).get("state") if path.exists() else "not-claimed"
        if result["state"] == "closure-pending":
            refusal = last_owner_refusal(request)
            if refusal is not None:
                result["last_refusal"] = refusal
                result["last_refusal_reason"] = refusal["reason"]
        if producer_lifecycle_applies(route):
            binding = load_producer_binding(artifact_root=request.artifact_root, route_id=route["route_id"],
                                            owner_attempt_id=request.owner_attempt_id).binding
            publication = _publication_observation(request, route, binding)
            if publication is not None:
                result["shared_publication"] = publication
        from parent_next_directive import entrypoint
        result["recovery_command"] = shlex.join([sys.executable, entrypoint(
            Path(__file__).resolve().parents[1], "utilities/dispatch_terminal_commit.py"), "finish",
            "--jobs", str(Path(jobs).resolve()), "--attempt", metadata["attempt_id"]])
    except (OSError, ValueError, KeyError, TypeError, TerminalCommitError) as exc:
        result.update(reason=getattr(exc, "code", "recovery-unavailable"), detail=str(exc))
    return result


def _parent_has_notice_carrier(metadata) -> bool:
    """Whether a completion notice has a carrier to reach the parent.

    A poll-fallback parent has none: it reads the same state from its own `start --wait`
    receipt, so building the notice could only fail again on every poll. A child row's
    lineage root is resolved by `materialize` itself.
    """
    if metadata.get("parent_attempt_id") not in (None, "", "-"):
        return True
    import dispatch_pending_delivery as pending_delivery
    return (bool(metadata.get("parent_sid"))
            and metadata.get("parent_completion_delivery") in pending_delivery.RECIPIENT_KINDS)


def settle_owner_completion(jobs, status, metadata) -> TerminalCommitResult | None:
    """Runtime-owned, retryable workflow/route/cycle closure after exact PASS.

    Reapers, recovering joins and explicit recovery all use this transaction.
    A failure preserves the committed PASS and leaves an attention obligation;
    it cannot grant another model execution or manufacture a failure result.
    """
    try:
        request = _completion_request(jobs, status, metadata)
        if request is None:
            return None
        from route_authority import decide_continuation
        choice = decide_continuation(action="terminal-child", status=status, metadata=metadata,
            facts={"process": dispatch_contract.attempt_process_quiescence(metadata, terminal_receipt=True)})
        if not choice.allowed:
            return _unsettled_result(choice.reason, choice.detail)
        route = json.loads(request.route_file.read_text())
        import workflow_state as workflow
        # The binding is published at owner launch by artifact_producer.bind_owner_launch,
        # or by the owner's own begin; settlement remains read-only (§13.53.3).
        ledger = workflow.WorkflowLedger(route["route_id"], route["route_hash"], jobs=request.jobs)
        route_module = _route_module()
        gates = route_module.terminal_gate_observation(route, jobs=request.jobs, exact_terminal=True)
        commit_path = _commit_state_path(request)
        try:
            prior_state = json.loads(commit_path.read_text(encoding="utf-8")) if commit_path.exists() else None
        except (OSError, ValueError, TypeError):
            prior_state = None
        if isinstance(prior_state, Mapping) and prior_state.get("state") == "owner-envelope-sealed":
            gates = _settled_gate_rows(route_module, route, request, gates)
        gate_choice = decide_continuation(action="completion-state", facts={"gate_only": True, "gates": gates})
        if not gate_choice.allowed:
            result = TerminalCommitResult(gate_choice.next_action, "terminal-marker-not-current", json.dumps(gate_choice.census, sort_keys=True))
        else:
            from dispatch_resource_wait import supervisor
            compute_observations = supervisor().resource_failure_observations(ledger)
            with ledger.lock():
                supervisor().reconcile_resource_artifacts(route, ledger, request.owner_attempt_id, request.jobs,
                                                         terminal_gates=gates,
                                                         compute_observations=compute_observations)
                ledger.completion_paths(workflow.route_terminal_nodes(route), gates)
            result = settle_terminal_commit(request)
        if result.result == "completed":
            # The terminal transaction fences late starts and proves every
            # child before the workflow can advertise COMPLETE.
            goal_outcome = settle_campaign_goal(request)
            with ledger.lock():
                ledger.complete(workflow.route_terminal_nodes(route), gates, actor="completion-controller")
            result = TerminalCommitResult(result.result, result.reason, result.detail,
                                          result.terminal_nodes, result.envelope_text,
                                          result.shared_publication, next_step=result.next_step,
                                          campaign_goal=goal_outcome)
    except (OSError, ValueError, KeyError, TypeError, TerminalCommitError) as exc:
        result = TerminalCommitResult("recoverable", getattr(exc, "code", "recovery-unavailable"), str(exc),
                                      next_step=getattr(exc, "next_step", None))
    except Exception as exc:
        # Producer/ledger errors are owned recovery outcomes, never a new
        # terminal failure. Preserve their typed reason without model content.
        result = TerminalCommitResult("recoverable", "recovery-unavailable",
                                      str(getattr(exc, "code", type(exc).__name__)))
    # An unpublished shared spec is not a pending closure: the completion is
    # delivered once and its sealed summary names the publication that did not
    # happen (see `_completed_result`).
    goal_pending = result.campaign_goal is not None and result.campaign_goal.get("status") == "pending"
    if (result.result != "completed" or goal_pending) and _parent_has_notice_carrier(metadata):
        from dispatch_supervision import materialize
        try:
            materialize(Path(jobs), {metadata["attempt_id"]}, reason="workflow-completion-pending")
        except (OSError, ValueError, RuntimeError) as exc:
            # The immutable launch contract keeps the obligation discoverable
            # even if the notice store fails. The next join retries both.
            sys.stderr.write(f"workflow-completion-notice-pending attempt={metadata['attempt_id']} reason={exc}\n")
    return result


def cleanup_recover():
    """Structured exact forward settlement; no user-supplied mutation argv."""
    jobs = Path(os.environ["AGENT_DISPATCH_JOBS"])
    owner = os.environ["AGENT_DISPATCH_ATTEMPT_ID"]
    scope = load_active_cleanup_scope(jobs.parent, owner)
    if scope is None or not scope.terminal_commit_id:
        raise TerminalCommitError("recovery-unavailable", "cleanup-scope-required")
    verdict = authorize_bound_cleanup(scope, operation="close-forward-recovery", target=None,
                                      owner_attempt_id=owner, route_id=os.environ.get("AGENT_ROUTE_ID", ""))
    if verdict.verdict != "allowed":
        raise TerminalCommitError("recovery-unavailable", verdict.verdict)
    route_file = Path(os.environ["AGENT_ROUTE_FILE"])
    request = TerminalCommitRequest(route_file, owner, jobs, scope.artifact_root)
    state = json.loads(_commit_state_path(request).read_text())
    if state.get("terminal_commit_id") != scope.terminal_commit_id:
        raise TerminalCommitError("transaction-conflict", "cleanup-commit-mismatch")
    result = settle_terminal_commit(request)
    print(json.dumps({"result": result.result, "reason": result.reason, "detail": result.detail,
                      **({"next_step": result.next_step} if result.next_step is not None else {}),
                      **({"shared_publication": result.shared_publication} if result.shared_publication is not None else {})}))
    return 0 if result.result == "completed" else 70


if __name__ == "__main__":
    if sys.argv[1:] == ["cleanup-recover"]:
        raise SystemExit(cleanup_recover())
    import argparse
    parser = argparse.ArgumentParser(description="Recover one runtime-owned workflow completion; never launch a model.")
    parser.add_argument("operation", choices=["inspect", "finish"])
    parser.add_argument("--jobs", type=Path, **dispatch_contract.inherited_jobs_argument())
    parser.add_argument("--attempt", required=True)
    args = parser.parse_args()
    from dispatch_completion_join import exact_attempt_row, materialize_after_terminal_close
    row = exact_attempt_row(args.jobs, args.attempt)
    if args.operation == "inspect":
        print(json.dumps(inspect_owner_completion(args.jobs, row.status, row.metadata)))
        raise SystemExit(0)
    dispatch_contract.ensure_global_registry_writable(args.jobs)
    result = settle_owner_completion(args.jobs, row.status, row.metadata)
    if result is None:
        print(json.dumps({"result": "not-applicable", "reason": "no-runtime-owned-successful-workflow"}))
        raise SystemExit(3)
    if result.result == "completed":
        materialize_after_terminal_close(args.jobs, args.attempt)
    print(json.dumps({"result": result.result, "reason": result.reason, "detail": result.detail,
                      **({"next_step": result.next_step} if result.next_step is not None else {}),
                      **({"shared_publication": result.shared_publication} if result.shared_publication is not None else {})}))
    raise SystemExit(0 if result.result == "completed" else 70)
