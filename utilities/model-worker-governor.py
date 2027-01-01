#!/usr/bin/env python3
"""Shared admission control for repository-launched model workers."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import frame_repository
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

from replica_batch_contract import (
    ReplicaBatchContractError, verify_manifest, verify_peer_proof,
)
import process_row
from governor_identity import capture_local_identity, create_witness, close_witness, observe_witness, prove_witness_unheld, IdentityCaptureError, retained_witness_is_held


# Only a handle issued in this process authorizes a new lease's local return.
# Serialized PID/namespace/nonce values and a foreign live observation do not.
_LEASE_WITNESSES: dict[tuple[str, str], Any] = {}


def _witness_key(root: str | Path, token: str) -> tuple[str, str]:
    return str(Path(root).resolve()), token


def _identity_diagnostic(root: str | Path, record: dict[str, Any]) -> dict[str, Any]:
    binding = record.get("claimant_witness") if "claimant_witness" in record else record.get("owner_witness")
    if not isinstance(binding, dict):
        return {"state": "unknown", "reason": (
                    "identity-witness-unverifiable" if "claimant_witness" in record or "owner_witness" in record
                    else "legacy-identity-unverifiable"),
                "occupied": True, "required_evidence": "issued-token; group return requires original local runner"}
    observation = observe_witness(root, binding)
    return {"state": observation.state,
            "reason": (observation.reason if observation.state == "live" else "identity-witness-unverifiable"),
            "detail": observation.reason, "occupied": True,
            "required_evidence": "issued-token and original claimant handle for local return"}


def _validate_owner_witness(root: str | Path, binding: Any, pid: int, start: str) -> dict[str, Any]:
    if not isinstance(binding, dict):
        raise ValueError("identity-witness-unverifiable: invalid owner binding")
    identity = binding.get("identity")
    if (not isinstance(identity, dict) or identity.get("pid") != pid
            or identity.get("starttime") != start
            or not isinstance(identity.get("boot_id"), str) or not identity.get("boot_id")
            or type(identity.get("pid_namespace")) is not int
            or not isinstance(identity.get("NSpid"), list) or not identity.get("NSpid")
            or identity["NSpid"][-1] != str(pid)
            or not isinstance(identity.get("NSpgid"), list) or not identity.get("NSpgid")
            or not all(isinstance(v, str) and v.isdecimal() for v in identity["NSpid"] + identity["NSpgid"])
            or binding.get("phase") != "reservation"
            or binding.get("kind") != "governor-flock-v1"
            or observe_witness(root, binding).state != "live"):
        raise ValueError("identity-witness-unverifiable: owner witness conflict")
    return identity


def _local_return_proof(root: str | Path, token: str, lease: dict[str, Any]) -> str | None:
    binding = lease.get("claimant_witness")
    handle = _LEASE_WITNESSES.get(_witness_key(root, token))
    if not isinstance(binding, dict):
        if "claimant_witness" in lease:
            return "identity-witness-unverifiable: malformed claimant binding"
        # Preserve the legacy opaque-token return API only for non-group leases.
        # A legacy numeric PGID has no namespace-local proof and stays occupied.
        return "legacy-identity-unverifiable" if lease.get("group_owned") is True else None
    if (handle is None or handle._closed or handle.creator_pid != os.getpid()
            or handle.binding() != binding):
        return "identity-witness-unverifiable: original claimant handle required"
    try:
        if not retained_witness_is_held(handle):
            return "identity-witness-unverifiable: original FD lost"
        current = capture_local_identity()
        if any(current.get(key) != handle.identity.get(key) for key in
               ("pid", "starttime", "boot_id", "pid_namespace", "NSpid", "NSpgid")):
            return "identity-witness-unverifiable: local identity changed"
        if observe_witness(root, binding).state != "live":
            return "identity-witness-unverifiable: witness not held"
    except IdentityCaptureError as exc:
        return str(exc)
    if lease.get("group_owned") is True:
        pid = os.getpid()
        if lease.get("pid") != pid or lease.get("pgid") != pid or os.getpgrp() != pid:
            return "identity-witness-unverifiable: local group mismatch"
        # A vanished PID could have forked a child outside the snapshot.
        # Rescan that race only, with no wait, and require a complete scan to return.
        for _ in range(3):
            group = process_group_observation(pid)
            if group.reason and not group.reason.endswith(":disappeared"):
                return "group-observation-incomplete"
            if any(member != pid and state != "Z" for member, state in group.members):
                return "group-descendants-live"
            if not group.reason:
                break
        if group.reason or group.state == "unverifiable":
            return "group-observation-incomplete"
        # The live runner itself must be observed, not merely an empty scan.
        if (pid, "Z") in group.members or not any(member == pid for member, _ in group.members):
            return "group-observation-incomplete"
    return None


# Per-class concurrency caps. A `standard+` cycle occupies its dispatch-depth-1
# owner plus every leg of its 2-4-way parallel group at once, so one cycle alone
# holds 3-5 dispatch slots; the former cap of 5 made two concurrent standard+
# cycles structurally impossible and starved the title/loop classes whenever
# dispatch filled the shared global cap.
CLASS_LIMITS = {"dispatch": 24, "title": 4, "question": 2, "loop": 2}
START_WINDOW_SECONDS = 600
DEFAULT_TOTAL_LIMIT = 32
DEFAULT_START_BUDGET = 40
# Separate rolling start budgets per class (per START_WINDOW_SECONDS). A cheap
# background call (title refresh, a loop tick) used to spend the same rolling
# budget as an expensive dispatch launch, so a session with several live
# dispatch children could starve every new dispatch admission on their own
# periodic title updates alone. DEFAULT_START_BUDGET stays equal to
# CLASS_START_BUDGETS["dispatch"] -- it is the same pool under its old name.
# Text-only title calls retain a bounded rolling pool after their bootstrap
# reduction; periodic consumers leave four starts for first/final summaries.
# `question` reads a finished turn's reply for a question it only wrote (`reply_question.py`).
# On a busy host the titles had used all 24, and the person's question never came up (12-30);
# twelve days of real turns needed at most 10 in ten minutes, two at a time.
CLASS_START_BUDGETS = {"dispatch": DEFAULT_START_BUDGET, "title": 24, "question": 12, "loop": 4}
# Eight is the same "recent tail" size `status` already uses for
# `identity_diagnostics` -- enough for an operator to see the last few
# starts of a class without the receipt growing unbounded.
START_LABEL_TAIL = 8
START_LABEL_MAX = 128
RESERVATION_ENV = "AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN"
TOKEN_BYTES = 16
CLAIM_RECEIPT_SECONDS = START_WINDOW_SECONDS


def class_limit(worker_class: str) -> int:
    """Per-class cap, overridable through `AGENT_MODEL_WORKER_CLASS_LIMIT_<CLASS>`.

    The global cap already answered to `AGENT_MODEL_WORKER_TOTAL`, so leaving the
    class caps hardcoded meant raising the global one still failed closed here.
    A malformed or non-positive value keeps the default rather than widening or
    closing admission by accident.
    """
    raw = os.environ.get("AGENT_MODEL_WORKER_CLASS_LIMIT_" + worker_class.upper())
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return CLASS_LIMITS[worker_class]
        if value >= 1:
            return value
    return CLASS_LIMITS[worker_class]


def start_budget(worker_class: str, override: int | None = None) -> int:
    """Per-class rolling start budget, overridable per class or (dispatch only)
    through the legacy global env.

    `override` is the request-scoped `budget=` keyword every caller already
    accepts; it now narrows to *this class's* budget rather than a single
    shared one. `AGENT_MODEL_WORKER_START_BUDGET_<CLASS>` takes precedence over
    the legacy `AGENT_MODEL_WORKER_START_BUDGET`, which only ever applied to
    `dispatch`. A malformed or non-positive env value keeps the default,
    matching `class_limit()`; an explicit non-positive `override` still fails
    closed like the pre-existing `_limits` contract.
    """
    if override is not None:
        if isinstance(override, bool) or not isinstance(override, int) or override < 1:
            raise ValueError("model-worker limits must be positive")
        return override
    raw = os.environ.get("AGENT_MODEL_WORKER_START_BUDGET_" + worker_class.upper())
    if raw is None and worker_class == "dispatch":
        raw = os.environ.get("AGENT_MODEL_WORKER_START_BUDGET")
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return CLASS_START_BUDGETS[worker_class]
        if value >= 1:
            return value
    return CLASS_START_BUDGETS[worker_class]


def title_start_budget(*, priority: bool = False) -> int:
    """Leave up to four starts for first/final summaries in the existing pool.

    A caller's priority never raises the configured class budget or changes
    concurrency. Tiny user budgets retain at least one ordinary start.
    """
    budget = start_budget("title")
    reserve = min(4, budget - 1)
    return budget if priority else budget - reserve

BATCH_RESERVATION_KEYS = (
    "reservation_kind",
    "batch_declared_size",
    "batch_admission_count",
    "batch_group",
    "batch_route_id",
    "batch_parent_attempt_id",
    "batch_attempt_id",
    "batch_route_node",
    "batch_harness",
    "batch_fallback_hop",
    "batch_fallback_ordinal",
    "batch_independence",
    "batch_assignment_sha256",
    "batch_model_profile",
    "batch_perspective",
    "batch_parallel_leg_index",
    "batch_peer_count",
    "batch_peer_set",
    "batch_peer_set_sha256",
    # Schema-v1 read compatibility for an exact two-way recovery.
    "batch_peer_attempt_id",
    "batch_peer_state",
    "batch_peer_proof",
    "batch_peer_proof_sha256",
    "batch_manifest",
    "batch_manifest_sha256",
    "batch_leg_sha256",
    "batch_leg_class",
    "batch_auxiliary_check",
)
_BATCH_ISSUER_SEAL = object()


class _BatchIssuerCapability:
    """Process-local, one-shot proof of the canonical batch conductor."""

    __slots__ = ("pid", "starttime", "_seal", "_used")

    def __init__(self, pid: int, starttime: str, seal: object) -> None:
        self.pid = pid
        self.starttime = starttime
        self._seal = seal
        self._used = False


def default_root() -> Path:
    """Return a path writable by both the main checkout and linked workers."""
    explicit = os.environ.get("AGENT_MODEL_GOVERNOR_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve(strict=False)
    resolver = Path(__file__).resolve().with_name("artifact-root.sh")
    if not resolver.is_file():
        raise RuntimeError(f"artifact-root-resolution-failed: resolver missing: {resolver}")
    resolver_env = os.environ.copy()
    artifact_hint = resolver_env.get("AGENT_ARTIFACT_ROOT")
    if artifact_hint and not Path(artifact_hint).is_absolute():
        # A legacy relative hint must not split capacity across worktrees or
        # stop the caller. Let the existing resolver find the project root.
        resolver_env.pop("AGENT_ARTIFACT_ROOT")
    resolved = subprocess.run(
        [str(resolver), str(Path.cwd())],
        check=False,
        capture_output=True,
        text=True,
        env=resolver_env,
    )
    if resolved.returncode != 0 or not resolved.stdout.strip():
        detail = resolved.stderr.strip() or f"resolver exit={resolved.returncode}"
        raise RuntimeError(f"artifact-root-resolution-failed: {detail}")
    import unit_ephemeral  # a record-free unit route's scratch root counts under its project's governor
    return unit_ephemeral.counted_root(resolved.stdout.strip()) / ".runtime" / "model-worker-governor"


def process_observation(pid: int) -> tuple[str, str, str]:
    """Return visibility, starttime and state without merging denial with exit."""

    if sys.platform == "darwin":
        visibility, found = process_row.observed(pid)
        return (visibility, "", "") if found is None else (visibility, found["start"], found["state"])
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing", "", ""
    except PermissionError:
        return "inaccessible", "", ""
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ESRCH}:
            return "missing", "", ""
        return "inaccessible", "", ""
    try:
        tail = raw[raw.rfind(")") + 2 :].split()
        return "present", tail[19], tail[0]
    except IndexError:
        return "inaccessible", "", ""


def process_starttime(pid: int) -> str | None:
    """Compatibility starttime view; zombies are no longer active owners."""

    visibility, starttime, state = process_observation(pid)
    if visibility != "present" or state == "Z":
        return None
    return starttime


class ProcessGroupObservation(NamedTuple):
    state: str
    members: tuple[tuple[int, str], ...] = ()
    reason: str = ""


def process_group_observation(pgid: int) -> ProcessGroupObservation:
    if pgid <= 0:
        return ProcessGroupObservation("unverifiable", reason="invalid-pgid")
    if sys.platform == "darwin":
        groups = process_row.process_groups()
        if groups is None:
            return ProcessGroupObservation("unverifiable", reason="process-list-unreadable")
        found = tuple(sorted((pid, state) for pid, _start, state in groups.get(pgid, ())))
        return ProcessGroupObservation("populated" if found else "empty", found)
    members: list[tuple[int, str]] = []
    incomplete = ""
    disappeared = ""
    try:
        # Read high PIDs first to catch short-lived new processes sooner.
        entries = sorted(
            (entry for entry in Path("/proc").iterdir() if entry.name.isdigit()),
            key=lambda entry: int(entry.name), reverse=True,
        )
    except OSError as exc:
        return ProcessGroupObservation(
            "unverifiable", reason=f"procfs-enumeration:{exc.errno or 'error'}"
        )
    for entry in entries:
        try:
            raw = (entry / "stat").read_text(encoding="utf-8")
            tail = raw[raw.rfind(")") + 2 :].split()
            if int(tail[2]) == pgid:
                members.append((int(entry.name), tail[0]))
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) or exc.errno in {errno.ENOENT, errno.ESRCH}:
                disappeared = f"procfs-member:{entry.name}:disappeared"
            else:
                incomplete = f"procfs-member:{entry.name}:{exc.errno or 'error'}"
        except (IndexError, ValueError):
            incomplete = f"procfs-member:{entry.name}:malformed"
    incomplete = incomplete or disappeared
    ordered = tuple(sorted(members, key=lambda member: member[0]))
    if any(state != "Z" for _pid, state in ordered):
        return ProcessGroupObservation("populated", ordered, incomplete)
    if incomplete:
        return ProcessGroupObservation("unverifiable", ordered, incomplete)
    return ProcessGroupObservation("empty", ordered)


def process_group_members(pgid: int) -> tuple[tuple[int, str], ...]:
    return process_group_observation(pgid).members


def _owned_group_metadata(pid: int) -> dict[str, object]:
    try:
        pgid = os.getpgid(pid)
    except (OSError, ProcessLookupError):
        return {}
    if pgid != pid:
        return {}
    return {"group_owned": True, "pgid": pgid}


def _limits(total: int | None, budget: int | None) -> tuple[int, int]:
    """Resolve the global concurrency total; `budget` here is dispatch-only.

    Every caller now resolves its own class's start budget through
    `start_budget(worker_class, budget)` after calling this for `total`. The
    `budget` slot is kept (defaulting to the `dispatch` class) only so
    `reclaim`'s `_limits(None, None)[0]` total lookup is unaffected by a
    malformed per-class env value.
    """
    total = total if total is not None else int(os.environ.get("AGENT_MODEL_WORKER_TOTAL", DEFAULT_TOTAL_LIMIT))
    budget = start_budget("dispatch", budget)
    if total < 1:
        raise ValueError("model-worker limits must be positive")
    return total, budget


def _return_previous_boot(data: dict[str, Any], now: float) -> None:
    """Return only proven past-kernel capacity, retaining its claim evidence."""
    from resource_run_registry import previous_boot_evidence
    def record_proof(record, actor, pid_key, start_key):
        identity = record.get(actor + '_identity')
        proof = previous_boot_evidence(identity)
        if not proof:
            return None
        for key, coordinate in ((pid_key, 'pid'), (start_key, 'starttime')):
            if key in record and str(record[key]) != str(identity.get(coordinate)):
                return None
        witness = record.get(actor + '_witness')
        if isinstance(witness, dict) and 'identity' in witness and witness['identity'] != identity:
            return None
        return proof

    for token, lease in list(data['leases'].items()):
        if not isinstance(lease, dict):
            continue
        proof = record_proof(lease, 'claimant', 'pid', 'starttime')
        claim = data['claims'].get(token)
        if not proof:
            continue
        if isinstance(claim, dict) and claim.get('claimant_identity'):
            claim_proof = record_proof(claim, 'claimant', 'claimant_pid', 'claimant_starttime')
            if not claim_proof or claim_proof['previous_boot_id'] != proof['previous_boot_id']:
                continue
            left, right = lease['claimant_identity'], claim['claimant_identity']
            if any(str(left[key]) != str(right[key]) for key in left.keys() & right.keys()):
                continue
        del data['leases'][token]
    for token, claim in data['claims'].items():
        if not isinstance(claim, dict) or token in data['leases'] or claim.get('released_at') is not None:
            continue
        proof = record_proof(claim, 'claimant', 'claimant_pid', 'claimant_starttime')
        if proof:
            claim.update(released_at=now, release_proven=False, reclaimed_by='host-reboot',
                         reclaim_reason='host-reboot', previous_boot_id=proof['previous_boot_id'])
    for token, reservation in list(data['reservations'].items()):
        if isinstance(reservation, dict) and record_proof(reservation, 'owner', 'owner_pid', 'owner_starttime'):
            del data['reservations'][token]


def _state_change(root: str | Path, fn: Callable[[dict[str, Any], float], Any]) -> Any:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    state_path = root / "state.json"
    with (root / "lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
                "schema_version": 2,
                "claims": {},
                "leases": {},
                "reservations": {},
                "starts": [],
                "start_records": [],
            }
        except (json.JSONDecodeError, OSError) as exc:
            raise ValueError(f"invalid governor state: {exc}") from exc

        if not isinstance(data.get("leases", {}), dict):
            raise ValueError("invalid governor state: leases must be an object")
        if not isinstance(data.get("claims", {}), dict):
            raise ValueError("invalid governor state: claims must be an object")
        if not isinstance(data.get("reservations", {}), dict):
            raise ValueError("invalid governor state: reservations must be an object")
        if not isinstance(data.get("starts", []), list):
            raise ValueError("invalid governor state: starts must be an array")
        if not isinstance(data.get("start_records", []), list):
            raise ValueError("invalid governor state: start_records must be an array")
        schema_version = data.get("schema_version", 1)
        if isinstance(schema_version, bool) or not isinstance(schema_version, int):
            raise ValueError("invalid governor state: schema_version must be an integer")
        if schema_version < 1 or schema_version > 2:
            raise ValueError(f"unsupported governor state schema: {schema_version}")
        data["schema_version"] = 2
        data.setdefault("claims", {})
        data.setdefault("leases", {})
        data.setdefault("reservations", {})
        data.setdefault("starts", [])
        data.setdefault("start_records", [])

        now = time.time()
        data["starts"] = [stamp for stamp in data.get("starts", []) if now - stamp < START_WINDOW_SECONDS]
        # `start_records` is the class/label/pid provenance for every start,
        # including the background classes that never touch `starts`. An old
        # release never writes this key, so it is missing (not malformed) on a
        # state file it produced -- `.get(..., [])` above already covers that.
        # A malformed *element* (corrupt write, foreign schema) is dropped
        # rather than raised: a damaged background-pool record must never
        # block admission for every class.
        data["start_records"] = [
            {
                "at": record["at"],
                "class": record.get("class"),
                "label": record.get("label", ""),
                "pid": record.get("pid"),
            }
            for record in data.get("start_records", [])
            if isinstance(record, dict)
            and not isinstance(record.get("at"), bool)
            and isinstance(record.get("at"), (int, float))
            and now - record["at"] < START_WINDOW_SECONDS
        ]
        # The shared host/boot proof is independent of PID reuse or a missing
        # witness. Ordinary same-boot/foreign/unknown records stay protected.
        _return_previous_boot(data, now)
        # A short-lived runner may finish before its reserving wrapper observes
        # the transfer. Keep a bounded claim receipt while the claimant lease is
        # live, or until the live owner has had a full observation window.
        # Claim receipts are evidence of a completed transfer.  Their
        # retention is independent of lease/capacity reclamation.
        # Expire completed transfer receipts only. This never removes capacity.
        # A still-held owner witness protects a fast completion until observed.
        for token, claim in list(data["claims"].items()):
            if not isinstance(claim, dict):
                raise ValueError("invalid governor state: malformed claim")
            released = claim.get("released_at")
            if (token not in data["leases"] and claim.get("release_proven") is True
                    and isinstance(released, (int, float)) and not isinstance(released, bool)
                    and now - released >= CLAIM_RECEIPT_SECONDS):
                binding = claim.get("owner_witness")
                if not isinstance(binding, dict) or observe_witness(root, binding).state != "live":
                    del data["claims"][token]
        result = fn(data, now)
        tmp = root / "state.tmp"
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)
        return result


CAP_RECOVERY_HINT = (
    "; if the holders are gone this is recoverable: `model-worker-governor.py status` reports "
    "`reclaimable_leases` and `reclaim` returns the ones whose claimant is provably absent "
    "(witness lock free) -- never by editing state.json or raising the cap"
)
# The hint is a fixed string on purpose. It first computed `reclaimable(...)`,
# which opens every lease's witness and attempts a lock -- inside the state
# lock, on the refusal path. A diagnostic that takes locks is not a
# diagnostic: it perturbed the governor's own suite (two tests that had
# passed 4/4 began failing about half the time, one of them because a
# release silently stopped proving and the capacity it should have freed
# never came back). Reclaimability is reported by `status`, which is an
# explicit operator call, and proven by `reclaim`. Admission calls reclaim
# only after a capacity refusal has unwound the state lock.


class _AdmissionRefused(ValueError):
    """Admission refused for a reason a caller can present as a typed retry."""

    def __init__(self, message: str, refusal: dict[str, Any]) -> None:
        super().__init__(message)
        self.refusal = refusal


class _CapacityReached(_AdmissionRefused):
    """A concurrency cap refused admission (not validation or start budget)."""


class _StartBudgetReached(_AdmissionRefused):
    """The rolling per-class start budget refused admission."""


def _start_pool(data: dict[str, Any], worker_class: str) -> tuple[list[float], int]:
    """The timestamps and unclaimed-reservation count backing one class's budget.

    `dispatch` is judged against the legacy `starts` float list (so an old
    release's unattributed starts still count there); every other class is
    judged against its own `start_records` entries so a background start never
    spends the dispatch pool.
    """
    reservations = data["reservations"]
    reserved = sum(1 for item in reservations.values() if item.get("class") == worker_class)
    if worker_class == "dispatch":
        return list(data.get("starts", [])), reserved
    stamps = [
        record["at"] for record in data.get("start_records", []) if record.get("class") == worker_class
    ]
    return stamps, reserved


def _budget_refusal(
    worker_class: str, stamps: list[float], reserved: int, count: int, limit: int, now: float
) -> _StartBudgetReached:
    used = len(stamps) + reserved
    ordered = sorted(stamps)
    need = used + count - limit
    if need <= len(ordered):
        frees_at = ordered[need - 1] + START_WINDOW_SECONDS
    else:
        # An unclaimed reservation is blocking, not a timestamped start; there
        # is no earlier evidence than "wait out a full window".
        frees_at = now + START_WINDOW_SECONDS
    retry_after_seconds = max(1, min(START_WINDOW_SECONDS, math.ceil(frees_at - now)))
    refusal = {
        "state": "refused",
        "refusal": "start-budget",
        "class": worker_class,
        "used": used,
        "limit": limit,
        "retryable": True,
        "retry_after_seconds": retry_after_seconds,
        "frees_at": int(frees_at),
    }
    message = (
        f"rolling model-worker start budget reached: class={worker_class} used={used} "
        f"limit={limit} retry_after_seconds={retry_after_seconds}"
    )
    return _StartBudgetReached(message, refusal)


def _admit_with_reclaim(root: str | Path, operation: Callable) -> Any:
    try:
        return _state_change(root, operation)
    except _CapacityReached:
        # Never nest this in _assert_available or a _state_change callback:
        # reclaim owns its own state transaction and exact witness proof.
        if reclaim(root)["reclaimed_count"] == 0:
            raise
    # One retry, including identity, kill-switch, caps and rolling budget.
    # Another contender may have consumed the returned capacity meanwhile.
    return _state_change(root, operation)


def _assert_available(
    root: str | Path,
    data: dict[str, Any],
    worker_class: str,
    total: int,
    budget: int,
    count: int = 1,
    *,
    now: float,
) -> None:
    root = Path(root)
    if worker_class not in CLASS_LIMITS:
        raise ValueError("unknown worker class")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("reservation count must be a positive integer")
    if os.environ.get("AGENT_MODEL_WORKERS_DISABLED") == "1" or (root / "KILL_SWITCH").exists():
        raise ValueError("model-worker kill switch active")
    leases = data["leases"]
    reservations = data["reservations"]
    occupied = [*leases.values(), *reservations.values()]
    if len(occupied) + count > total:
        raise _CapacityReached("global model-worker cap reached" + CAP_RECOVERY_HINT, {
            "state": "refused", "refusal": "global-cap", "class": worker_class,
            "used": len(occupied), "limit": total, "retryable": True,
            "retry_after_seconds": None, "frees_at": None,
        })
    class_used = sum(item.get("class") == worker_class for item in occupied)
    limit = class_limit(worker_class)
    if class_used + count > limit:
        raise _CapacityReached(f"{worker_class} class cap reached" + CAP_RECOVERY_HINT, {
            "state": "refused", "refusal": "class-cap", "class": worker_class,
            "used": class_used, "limit": limit, "retryable": True,
            "retry_after_seconds": None, "frees_at": None,
        })
    # Unclaimed reservations of this class hold rolling start-budget capacity.
    # Claiming one moves that capacity from ``reservations`` into the class's
    # start pool (``starts`` for dispatch, ``start_records`` otherwise) in the
    # same lock.
    stamps, reserved = _start_pool(data, worker_class)
    if len(stamps) + reserved + count > budget:
        raise _budget_refusal(worker_class, stamps, reserved, count, budget, now)


def _record_start(data: dict[str, Any], worker_class: str, now: float, pid: int, label: str) -> None:
    """Append the class/label/pid provenance record, plus the legacy dispatch float.

    Only `dispatch` writes `starts`: that list is the compatibility read path a
    sealed old release's judgment (`len(starts)+len(reservations)`) still uses,
    so a background start must never inflate it.
    """
    data.setdefault("start_records", []).append(
        {"at": now, "class": worker_class, "label": (label or "")[:START_LABEL_MAX], "pid": pid}
    )
    if worker_class == "dispatch":
        data["starts"].append(now)


def check(root: str | Path, worker_class: str, *, total: int | None = None, budget: int | None = None) -> None:
    """Check admission without consuming a rolling-start budget entry."""
    total, _ = _limits(total, None)
    budget = start_budget(worker_class, budget)
    _state_change(root, lambda data, now: _assert_available(root, data, worker_class, total, budget, now=now))


def acquire(
    root: str | Path,
    worker_class: str,
    pid: int | None = None,
    *,
    total: int | None = None,
    budget: int | None = None,
    label: str = "",
    once: bool = False,
) -> str:
    """Admit one worker of this class and return its lease token.

    `once`: refused when a start of this class with this label is already on record in the window,
    for a caller that two processes may run for the same thing."""
    total, _ = _limits(total, None)
    budget = start_budget(worker_class, budget)
    pid = os.getpid() if pid is None else pid
    starttime = process_starttime(pid)
    if starttime is None:
        raise ValueError("requesting process identity unavailable")
    identity = capture_local_identity() if pid == os.getpid() else None
    handle = create_witness(root, "claimant", identity) if identity is not None else None

    def operation(data: dict[str, Any], now: float) -> str:
        if process_starttime(pid) != starttime:
            raise ValueError("requesting process identity changed")
        if once and any(record["class"] == worker_class and record["label"] == (label or "")[:START_LABEL_MAX]
                        for record in data["start_records"]):
            raise ValueError("model-worker already started for this label")
        _assert_available(root, data, worker_class, total, budget, now=now)
        token = _new_token(data)
        data["leases"][token] = {
            "class": worker_class,
            "pid": pid,
            "starttime": starttime,
            "acquired_at": now,
            **({"owner_identity": identity} if identity is not None else {}),
            **({"claimant_identity": identity, "claimant_witness": handle.binding()} if handle is not None else {}),
            **_owned_group_metadata(pid),
        }
        _record_start(data, worker_class, now, pid, label)
        return token

    try:
        token = _admit_with_reclaim(root, operation)
    except BaseException:
        if handle is not None:
            close_witness(handle)
        raise
    if handle is not None:
        _LEASE_WITNESSES[_witness_key(root, token)] = handle
    return token


def _new_token(data: dict[str, Any]) -> str:
    while True:
        token = secrets.token_hex(TOKEN_BYTES)
        if (
            token not in data["claims"]
            and token not in data["leases"]
            and token not in data["reservations"]
        ):
            return token


def _validate_reservation_token(token: str) -> None:
    if len(token) != TOKEN_BYTES * 2 or any(ch not in "0123456789abcdef" for ch in token):
        raise ValueError("invalid reservation token")


def _process_invokes_exact_python_script(pid: int, expected: Path) -> bool:
    """Return true only when argv's executed script slot is ``expected``.

    Looking for a matching path anywhere in argv is not an invocation proof: a
    ``python -c`` caller can append that path as inert data.  Repository batch
    launches use the current interpreter with the conductor as argv[1], so bind
    both the executable and that exact script slot.
    """

    try:
        if sys.platform == "darwin":
            # A framework Python runs from inside its application bundle, not from sys.executable,
            # so this process's own running file is the one to compare.
            executable, current_interpreter = process_row.executable(pid), process_row.executable(os.getpid())
            words, directory = process_row.argv(pid), process_row.cwd(pid)
            if None in (executable, current_interpreter, words, directory):
                return False
            argv, cwd = [os.fsdecode(raw) for raw in words if raw], Path(directory)
        else:
            executable = Path(f"/proc/{pid}/exe").resolve(strict=True)
            current_interpreter = Path(sys.executable).resolve(strict=True)
            argv = [
                os.fsdecode(raw)
                for raw in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                if raw
            ]
            cwd = Path(f"/proc/{pid}/cwd").resolve(strict=True)
    except (OSError, ValueError):
        return False
    if executable != current_interpreter or len(argv) < 2:
        return False
    script_arg = argv[1]
    if not script_arg or script_arg.startswith("-"):
        return False
    try:
        candidate = Path(script_arg).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        return candidate.resolve(strict=False) == expected.resolve(strict=False)
    except (OSError, ValueError):
        return False


def _batch_issuer_is_current_parent(pid: int) -> bool:
    """Accept a batch mint only from this exact repository conductor process."""

    return (
        pid == os.getppid()
        and _process_invokes_exact_python_script(
            pid, Path(__file__).resolve().with_name("dispatch-batch.py")
        )
    )


def _issue_batch_issuer_capability(pid: int) -> _BatchIssuerCapability:
    """Mint an opaque capability after validating the live parent invocation."""

    if not _batch_issuer_is_current_parent(pid):
        raise ValueError("parallel batch reservation issuer is not dispatch-batch")
    starttime = process_starttime(pid)
    if starttime is None:
        raise ValueError("parallel batch reservation issuer identity unavailable")
    return _BatchIssuerCapability(pid, starttime, _BATCH_ISSUER_SEAL)


def _consume_batch_issuer_capability(
    capability: _BatchIssuerCapability | None, pid: int
) -> None:
    """Require the exact verified issuer at the Python API boundary."""

    valid = (
        isinstance(capability, _BatchIssuerCapability)
        and capability._seal is _BATCH_ISSUER_SEAL
        and not capability._used
        and capability.pid == pid
        and process_starttime(pid) == capability.starttime
    )
    if not valid:
        raise ValueError("replica batch reservation issuer capability invalid")
    capability._used = True


def _record_digest(value: object) -> str:
    encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _validate_partial_replacement(
    replacement_manifest: dict[str, object],
    replacement_manifest_digest: str,
    source_manifest_raw: object,
    continuation: object,
    replacement_seal: object,
    peers: object,
) -> tuple[dict[str, object], str, dict[str, str], str]:
    """Verify the source-manifest supersession for one sealed gap attempt."""

    try:
        source_manifest, source_digest, source_leg_digests = verify_manifest(
            source_manifest_raw
        )
    except ReplicaBatchContractError as exc:
        raise ValueError(f"partial continuation source manifest invalid: {exc}") from exc
    if not isinstance(continuation, dict) or not isinstance(replacement_seal, dict):
        raise ValueError("partial continuation replacement evidence incomplete")
    partial = continuation.get("partial_group_continuation")
    if (
        continuation.get("continuation_contract_version") != 1
        or not isinstance(partial, dict)
        or partial.get("contract_version") != 1
        or continuation.get("source_route_id") != source_manifest.get("route_id")
        or partial.get("source_group_id")
        != (source_manifest.get("parallel_group") or source_manifest.get("replica_group"))
        or partial.get("source_batch_manifest_digest") != source_digest
        or partial.get("original_group_cardinality") != source_manifest.get("declared_size")
        or source_manifest.get("declared_size")
        != replacement_manifest.get("declared_size")
    ):
        raise ValueError("partial continuation source binding mismatch")
    expected_leg_digests = {
        str(member["route_node"]): source_leg_digests[str(member["attempt_id"])]
        for member in source_manifest["members"]
    }
    realized = partial.get("realized_peer_set")
    if (
        partial.get("leg_manifest_digests") != expected_leg_digests
        or not isinstance(realized, list)
        or partial.get("reused_peer_set_proof_digest") != _record_digest(realized)
    ):
        raise ValueError("partial continuation source evidence invalid")
    replacement_identity = _record_digest({
        "source_route_id": continuation.get("source_route_id"),
        "source_route_hash": continuation.get("source_route_hash"),
        "source_group_id": partial.get("source_group_id"),
        "failed_source_attempt_id": partial.get("failed_source_attempt_id"),
        "gap_leg_id": partial.get("gap_leg_id"),
        "reused_peer_set_proof_digest": partial.get("reused_peer_set_proof_digest"),
    })
    if (
        partial.get("replacement_leg_identity") != replacement_identity
        or partial.get("replacement_attempt_id")
        != "att-" + replacement_identity.split(":", 1)[1][:48]
    ):
        raise ValueError("partial continuation replacement identity invalid")

    source_by_node = {
        str(member["route_node"]): member for member in source_manifest["members"]
    }
    replacement_by_node = {
        str(member["route_node"]): member
        for member in replacement_manifest["members"]
    }
    gap = str(partial.get("gap_leg_id", ""))
    if set(source_by_node) != set(replacement_by_node) or gap not in source_by_node:
        raise ValueError("partial continuation replacement member census invalid")
    # A placed-again successor (a launched original's step 1, or any step >= 2
    # after a successor that ended without a result) may move the gap alone to
    # another harness, sealed with the excluded ones.
    step = replacement_seal.get("step", 1) if isinstance(replacement_seal, dict) else 1
    if not isinstance(step, int) or isinstance(step, bool) or step < 1:
        raise ValueError("partial continuation replacement step invalid")
    reassigned = step > 1 or "excluded_harnesses" in replacement_seal
    placement_keys = {"harness", "fallback_hop", "fallback_ordinal"}
    for node_id, source_member in source_by_node.items():
        replacement_member = replacement_by_node[node_id]
        ignored = {"attempt_id"} | (placement_keys if reassigned and node_id == gap else set())
        source_shape = {key: value for key, value in source_member.items() if key not in ignored}
        replacement_shape = {
            key: value for key, value in replacement_member.items() if key not in ignored
        }
        if source_shape != replacement_shape:
            raise ValueError("partial continuation replacement member drift")
        if node_id != gap and replacement_member["attempt_id"] != source_member["attempt_id"]:
            raise ValueError("partial continuation successful peer replacement forbidden")
    if reassigned:
        excluded = replacement_seal.get("excluded_harnesses")
        gap_member = replacement_by_node[gap]
        if (
            not isinstance(excluded, list)
            or source_by_node[gap].get("harness") not in excluded
            or gap_member.get("harness") in excluded
            or (gap_member.get("harness"), gap_member.get("fallback_hop"),
                gap_member.get("fallback_ordinal"))
            != (replacement_seal.get("replacement_harness"),
                replacement_seal.get("replacement_fallback_hop"),
                replacement_seal.get("replacement_fallback_ordinal"))
        ):
            raise ValueError("partial continuation successor placement invalid")
    source_attempt = str(source_by_node[gap]["attempt_id"])
    replacement_attempt = str(replacement_by_node[gap]["attempt_id"])
    if (
        source_attempt != partial.get("failed_source_attempt_id")
        or replacement_attempt == source_attempt
        or replacement_seal.get("replacement_attempt_id") != replacement_attempt
    ):
        raise ValueError("partial continuation gap attempt mismatch")
    expected_seal = {
        "schema_version": 1,
        "continuation_id": str(continuation.get("continuation_id", "")),
        "source_route_id": str(continuation.get("source_route_id", "")),
        "source_route_hash": str(continuation.get("source_route_hash", "")),
        "source_group_id": str(partial.get("source_group_id", "")),
        "source_batch_manifest_digest": source_digest,
        "failed_source_attempt_id": source_attempt,
        "gap_leg_id": gap,
        "reused_peer_set_proof_digest": str(
            partial.get("reused_peer_set_proof_digest", "")
        ),
        "replacement_leg_identity": replacement_identity,
        "replacement_attempt_id": replacement_attempt,
        "retry_claim_reused": replacement_seal.get("retry_claim_reused"),
    }
    if reassigned:
        predecessor = str(replacement_seal.get("predecessor_attempt_id", ""))
        expected_seal.update({
            key: replacement_seal.get(key) for key in (
                "replacement_harness", "replacement_fallback_hop",
                "replacement_fallback_ordinal", "excluded_harnesses")
        })
        expected_seal.update({"step": step, "predecessor_attempt_id": predecessor})
        if replacement_seal.get("retry_claim_reused") is not False or replacement_attempt != (
            "att-" + _record_digest({
                "replacement_leg_identity": replacement_identity,
                "predecessor_attempt_id": predecessor,
                "step": step,
            }).split(":", 1)[1][:48] if step > 1 else partial.get("replacement_attempt_id")
        ) or (step == 1 and predecessor != source_attempt):
            raise ValueError("partial continuation successor attempt invalid")
    if replacement_seal != expected_seal or not isinstance(
        replacement_seal.get("retry_claim_reused"), bool
    ):
        raise ValueError("partial continuation replacement seal mismatch")
    if step == 1 and not replacement_seal["retry_claim_reused"] and (
        replacement_attempt != partial.get("replacement_attempt_id")
    ):
        raise ValueError("partial continuation replacement attempt invalid")

    if not isinstance(peers, list) or not peers:
        raise ValueError("partial continuation replacement peers missing")
    jobs_values = {
        str(peer.get("jobs")) for peer in peers if isinstance(peer, dict)
    }
    if len(jobs_values) != 1:
        raise ValueError("partial continuation replacement registry ambiguous")
    jobs = Path(next(iter(jobs_values)))
    from dispatch_contract import parse_registry_metadata, validate_attempt_metadata
    try:
        with Path(f"{jobs}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise ValueError(f"partial continuation gap registry unreadable: {exc}") from exc
    rows = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = parse_registry_metadata(fields[5])
        if metadata.get("attempt_id") == source_attempt:
            rows.append((fields, metadata))
    if len(rows) != 1:
        raise ValueError("partial continuation gap row is not unique")
    fields, metadata = rows[0]
    validate_attempt_metadata(metadata)
    if (
        fields[1] != "done"
        or metadata.get("note") == "completed-marker"
        or metadata.get("route_id") != source_manifest["route_id"]
        or metadata.get("route_node") != gap
        or metadata.get("batch_manifest_sha256") != source_digest
        or metadata.get("batch_leg_sha256") != source_leg_digests[source_attempt]
    ):
        raise ValueError("partial continuation gap source row invalid")
    if replacement_seal["retry_claim_reused"]:
        if (
            metadata.get("retry_ordinal") != "1"
            or not metadata.get("recovery_id")
            or metadata.get("retry_attempt_id") != replacement_attempt
        ):
            raise ValueError("partial continuation recovery claim mismatch")
    elif metadata.get("retry_attempt_id"):
        raise ValueError("partial continuation recovery claim ignored")
    from route_authority import batch_gap_death
    if step == 1 and reassigned and batch_gap_death(fields) != "harness":
        # Only a launched original that died on its harness, process ended, is placed again at step 1.
        raise ValueError("partial continuation predecessor not proven resultless")
    if step > 1:
        # The predecessor is exactly the previous sealed successor, and it ended
        # without a result (never started, or died and its process ended).
        identity = replacement_identity.split(":", 1)[1]
        previous = jobs.parent / "recovery" / "partial-group" / (
            f"{identity}.json" if step == 2 else f"{identity}.step-{step - 1}.json")
        try:
            previous_seal = json.loads(previous.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("partial continuation predecessor seal missing") from exc
        predecessor_rows = [
            fields for fields in (line.split("\t") for line in lines)
            if len(fields) == 6 and parse_registry_metadata(fields[5]).get("attempt_id")
            == replacement_seal["predecessor_attempt_id"]
        ]
        if (
            previous_seal.get("replacement_attempt_id") != replacement_seal["predecessor_attempt_id"]
            or len(predecessor_rows) != 1
            or batch_gap_death(predecessor_rows[0]) not in {"unstarted", "harness", "parent"}
        ):
            raise ValueError("partial continuation predecessor not proven resultless")
    if replacement_manifest_digest == source_digest:
        raise ValueError("partial continuation manifest was not superseded")
    return source_manifest, source_digest, source_leg_digests, source_attempt


def _validate_batch_peer(
    peer: object,
    manifest: dict[str, object],
    manifest_digest: str,
    leg_digests: dict[str, str],
    selected_attempt_ids: list[str],
    *,
    proof_manifest_digest: str | None = None,
    require_terminal_success: bool = False,
    require_owner_closure: bool = False,
) -> dict[str, object]:
    """Prove one non-selected member before a one-leg recovery reservation."""

    required = {"agent_home", "attempt_id", "jobs", "route"}
    if not isinstance(peer, dict) or set(peer) != required:
        raise ValueError("parallel batch partial recovery requires exact peer proof")
    paths: dict[str, Path] = {}
    for key in ("agent_home", "jobs", "route"):
        value = peer.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError("parallel batch peer paths must be absolute")
        paths[key] = Path(value).resolve(strict=False)
    attempt_id = peer.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise ValueError("parallel batch peer attempt is invalid")
    members = {
        str(member["attempt_id"]): member for member in manifest["members"]
    }
    if attempt_id not in members or attempt_id in selected_attempt_ids:
        raise ValueError("parallel batch peer is not a non-selected member")

    try:
        route = json.loads(paths["route"].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"parallel batch peer route unreadable: {exc}") from exc
    if not isinstance(route, dict) or route.get("route_id") != manifest["route_id"]:
        raise ValueError("parallel batch peer route mismatch")
    group = manifest.get("parallel_group") or manifest.get("replica_group")
    group_nodes = sorted(
        str(node.get("id", ""))
        for node in route.get("nodes", [])
        if isinstance(node, dict)
        and (node.get("parallel_group") or node.get("replica_group")) == group
    )
    if group_nodes != sorted(str(member["route_node"]) for member in manifest["members"]):
        raise ValueError("parallel batch peer route group mismatch")

    from dispatch_contract import (  # local import avoids bootstrap cycles
        DispatchContractError,
        attempt_process_quiescence,
        completion_attempt_readiness,
        completion_marker_is_current,
        dispatch_state_roots,
        parse_registry_metadata,
        resolve_dispatch_state_root,
        validate_attempt_metadata,
        verdict_pass,
    )

    jobs = paths["jobs"]
    try:
        with Path(f"{jobs}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise ValueError(f"parallel batch peer registry unreadable: {exc}") from exc
    exact = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = parse_registry_metadata(fields[5])
        if metadata.get("attempt_id") == attempt_id:
            exact.append((fields, metadata))
    if len(exact) != 1:
        raise ValueError("parallel batch peer row is not unique")
    fields, metadata = exact[0]
    try:
        validate_attempt_metadata(metadata)
    except DispatchContractError as exc:
        raise ValueError(f"parallel batch peer row invalid: {exc.reason}") from exc
    member = members[attempt_id]
    schema_version = int(manifest.get("schema_version", 1))
    reservation_kind = "parallel-batch" if schema_version in (2, 3) else "replica-batch"
    expected = {
        "attempt_id": attempt_id,
        "route_id": str(manifest["route_id"]),
        "route_node": str(member["route_node"]),
        "parent_attempt_id": str(manifest["parent_attempt_id"]),
        "harness": str(member["harness"]),
        "child_harness": str(member["harness"]),
        "fallback_hop": str(member["fallback_hop"]),
        "fallback_ordinal": str(member["fallback_ordinal"]),
        "reservation_kind": reservation_kind,
        "batch_declared_size": str(manifest["declared_size"]),
        "batch_group": str(group),
        "batch_route_id": str(manifest["route_id"]),
        "batch_parent_attempt_id": str(manifest["parent_attempt_id"]),
        "batch_attempt_id": attempt_id,
        "batch_route_node": str(member["route_node"]),
        "batch_harness": str(member["harness"]),
        "batch_fallback_hop": str(member["fallback_hop"]),
        "batch_fallback_ordinal": str(member["fallback_ordinal"]),
        "batch_independence": str(manifest["independence"]),
        "batch_assignment_sha256": str(member["assignment_sha256"]),
        "batch_manifest_sha256": manifest_digest,
        "batch_leg_sha256": leg_digests[attempt_id],
        "launch_claimed": "1",
    }
    if schema_version == 2:
        expected.update({
            "parallel_group": str(group),
            "replica_group": str(group),
            "batch_model_profile": str(member["model_profile"]),
            "batch_perspective": str(member["perspective"]),
            "batch_parallel_leg_index": str(member["parallel_leg_index"]),
        })
    elif schema_version == 3:
        expected.update({
            "parallel_group": str(group),
            "replica_group": str(group),
            "batch_model_profile": str(member["model_profile"]),
            "batch_perspective": str(member["perspective"]),
            "batch_parallel_leg_index": str(member["parallel_leg_index"]),
            "batch_leg_class": str(member.get("leg_class", "peer")),
            "batch_auxiliary_check": (
                str(member["auxiliary_check"])
                if member.get("leg_class") == "auxiliary"
                else "-"
            ),
        })
    mismatches = [
        key for key, value in expected.items() if metadata.get(key) != value
    ]
    if (
        mismatches
        or os.path.realpath(fields[3]) != os.path.realpath(str(route.get("cwd", "")))
    ):
        raise ValueError(
            "parallel batch peer identity mismatch: " + ",".join(mismatches)
        )

    if require_terminal_success and (
        fields[1] != "done"
        or metadata.get("note") != "completed-marker"
        # DR-1 (2026-08-28): the ordinary completion path — worker self-close, then the
        # owner's `complete` publishing the marker — never wrote `failure_class=pass`
        # (live registry: 45 completed-marker rows, 44 without the field), so requiring
        # it made every sanctioned gap replacement refuse. An absent class defers to the
        # marker-verified proof below (marker current + completion readiness); an explicit
        # non-pass class still refuses here -- except a completion-budget deferred class
        # (6번), where `verdict_pass` reads the marker/classifier_source pair instead of
        # the literal (permanently `infrastructure`, never rewritten to `pass`).
        # An owner-closure retains the original FAIL class; its exact current
        # owner-overridden marker and settled readiness are checked below.
        or (not require_owner_closure
            and metadata.get("failure_class") not in (None, "", "-") and not verdict_pass(metadata))
    ):
        raise ValueError(
            "partial continuation peer is not immutable terminal success"
        )

    peer_state = ""
    proof_reason = ""
    if fields[1] in {"open", "running"}:
        process = attempt_process_quiescence(metadata)
        if process.state != "live":
            raise ValueError(f"parallel batch peer is not live: {process.reason}")
        peer_state, proof_reason = "active", process.reason
    elif fields[1] == "done" and metadata.get("note") == "completed-marker":
        node = next(
            (
                value for value in route.get("nodes", [])
                if isinstance(value, dict) and value.get("id") == member["route_node"]
            ),
            None,
        )
        marker_path = next(
            (
                candidate
                for candidate in (
                    root / "completion" / str(manifest["route_id"]) / f"{member['route_node']}.json"
                    for root in dispatch_state_roots(paths["agent_home"], jobs)
                )
                if candidate.is_file()
            ),
            resolve_dispatch_state_root(paths["agent_home"], jobs) / "completion"
            / str(manifest["route_id"]) / f"{member['route_node']}.json",
        )
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"parallel batch peer marker unreadable: {exc}") from exc
        if require_owner_closure and not (
            isinstance(marker, dict)
            and marker.get("review_gate_closure") == "owner-closure"
            and marker.get("review_independence") == "owner-overridden"
        ):
            raise ValueError("legacy visual peer is not owner-overridden closure")
        if not isinstance(node, dict) or not completion_marker_is_current(
            route, node, marker_path, marker, jobs=jobs,
        ):
            raise ValueError("parallel batch peer marker is not current")
        readiness = completion_attempt_readiness(
            route, node, marker, jobs, registry_lines=lines
        )
        if readiness.state != "ready":
            raise ValueError(f"parallel batch peer completion not ready: {readiness.reason}")
        peer_state, proof_reason = "completed", readiness.reason
    else:
        raise ValueError("parallel batch peer is terminal without completion")

    proof = {
        "agent_home": str(paths["agent_home"]),
        "attempt_id": attempt_id,
        "jobs": str(jobs),
        "manifest_sha256": proof_manifest_digest or manifest_digest,
        "reason": proof_reason,
        "route": str(paths["route"]),
        "state": peer_state,
    }
    verify_peer_proof(proof, parallel_group=str(
        manifest.get("parallel_group") or manifest.get("replica_group") or ""))
    encoded = json.dumps(proof, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return {
        "batch_peer_attempt_id": attempt_id,
        "batch_peer_state": peer_state,
        "batch_peer_proof": proof,
        "batch_peer_proof_sha256": "sha256:" + hashlib.sha256(encoded).hexdigest(),
    }


def _validate_batch_peers(
    peers: object,
    manifest: dict[str, object],
    manifest_digest: str,
    leg_digests: dict[str, str],
    selected_attempt_ids: list[str],
    *,
    source_replacement: tuple[
        dict[str, object], str, dict[str, str], str
    ] | None = None,
) -> dict[str, object]:
    """Prove the exact N-1 peer set for a single missing-leg recovery."""

    validation_manifest = manifest
    validation_digest = manifest_digest
    validation_legs = leg_digests
    validation_selected = selected_attempt_ids
    if source_replacement is not None:
        (
            validation_manifest,
            validation_digest,
            validation_legs,
            source_attempt,
        ) = source_replacement
        validation_selected = [source_attempt]
    members = {
        str(member["attempt_id"]) for member in validation_manifest["members"]
    }
    expected = members - set(validation_selected)
    if not isinstance(peers, list) or len(peers) != len(expected):
        raise ValueError("parallel batch recovery requires the exact N-1 peer set")
    supplied = [peer.get("attempt_id") if isinstance(peer, dict) else None for peer in peers]
    if len(set(supplied)) != len(supplied) or set(supplied) != expected:
        raise ValueError("parallel batch recovery peer membership mismatch")
    proofs = []
    for peer in peers:
        finished = (_finished_leg_peer(peer, manifest, manifest_digest)
                    if source_replacement is None else None)
        if finished is not None:
            proofs.append(finished)
            continue
        try:
            proof = _validate_batch_peer(
                peer,
                validation_manifest,
                validation_digest,
                validation_legs,
                validation_selected,
                proof_manifest_digest=(
                    manifest_digest if source_replacement is not None else None
                ),
                require_terminal_success=source_replacement is not None,
            )
        except ValueError as original_error:
            if source_replacement is not None:
                raise
            try:
                proof = _validate_legacy_visual_closure_peer(
                    peer, manifest, manifest_digest, leg_digests, selected_attempt_ids)
            except ValueError:
                raise original_error
        proofs.append(proof)
    normalized = sorted(
        (proof["batch_peer_proof"] for proof in proofs),
        key=lambda proof: str(proof["attempt_id"]),
    )
    encoded = json.dumps(normalized, separators=(",", ":"), sort_keys=True).encode("utf-8")
    result = {
        "batch_peer_count": len(normalized),
        "batch_peer_set": normalized,
        "batch_peer_set_sha256": "sha256:" + hashlib.sha256(encoded).hexdigest(),
    }
    if int(manifest.get("schema_version", 1)) == 1 and len(proofs) == 1:
        result.update(proofs[0])
    return result


def _finished_leg_peer(
    peer: dict[str, object], manifest: dict[str, object], manifest_digest: str,
) -> dict[str, object] | None:
    """Prove a member that finished outside this batch; None when that is not what it is.

    Its row stays bound to the batch that started it. What finished the leg is its completion of the current content:
    the member's own PASS, or the one its owner wrote after the leg was bound by its verdict-less rounds.
    Either way the member's process must have ended, as for any other peer."""
    from dispatch_contract import (
        attempt_process_quiescence, completion_attempt_readiness, parse_registry_metadata, verdict_pass,
    )
    from review_round_cap import current_completion
    try:
        paths = {key: Path(str(peer[key])).resolve(strict=False) for key in ("agent_home", "jobs", "route")}
        route = json.loads(paths["route"].read_text(encoding="utf-8"))
        with Path(f"{paths['jobs']}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            lines = paths["jobs"].read_text(encoding="utf-8", errors="replace").splitlines()
        member = next(row for row in manifest["members"] if row["attempt_id"] == peer["attempt_id"])
        node = next(row for row in route["nodes"] if row["id"] == member["route_node"])
        (fields, metadata), = [
            (fields, metadata) for fields in (line.split("\t") for line in lines) if len(fields) == 6
            for metadata in (parse_registry_metadata(fields[5]),) if metadata.get("attempt_id") == peer["attempt_id"]]
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return None  # the ordinary peer proof names what is wrong
    passed = verdict_pass(metadata)
    if (fields[1] != "done" or passed and metadata.get("batch_manifest_sha256") == manifest_digest
            or route.get("route_id") != manifest["route_id"]
            or any(metadata.get(key) != value for key, value in (
                ("route_id", route["route_id"]), ("route_hash", route.get("route_hash")), ("route_node", node["id"]),
                ("batch_group", manifest.get("parallel_group") or manifest.get("replica_group")),
                ("harness", member["harness"])))):
        return None
    marker = current_completion(route, node, paths["jobs"], owner=not passed)
    if marker is None or (passed and marker.get("attempt_id") != peer["attempt_id"]):
        return None
    ended = (completion_attempt_readiness(route, node, marker, paths["jobs"], registry_lines=lines) if passed
             else attempt_process_quiescence(metadata, terminal_receipt=True))
    if ended.state not in {"ready", "quiescent"}:
        raise ValueError(f"parallel batch peer completion not ready: {ended.reason}")
    proof = {**{key: str(path) for key, path in paths.items()}, "attempt_id": peer["attempt_id"],
             "manifest_sha256": manifest_digest, "reason": ended.reason, "state": "completed"}
    verify_peer_proof(proof, parallel_group=str(
        manifest.get("parallel_group") or manifest.get("replica_group") or ""))
    return {"batch_peer_proof": proof}


def _validate_legacy_visual_closure_peer(
    peer: object,
    manifest: dict[str, object],
    manifest_digest: str,
    leg_digests: dict[str, str],
    selected_attempt_ids: list[str],
) -> dict[str, object]:
    """Authenticate one old visual owner-closure as a peer of a fresh primary."""
    required = {"agent_home", "attempt_id", "jobs", "route"}
    if (not isinstance(peer, dict) or set(peer) != required
            or len(selected_attempt_ids) != 1
            or (manifest.get("parallel_group") or manifest.get("replica_group")) != "visual-verify"):
        raise ValueError("legacy visual closure proof scope invalid")
    paths = {key: Path(str(peer[key])).resolve(strict=False)
             for key in ("agent_home", "jobs", "route")}
    try:
        route = json.loads(paths["route"].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("legacy visual closure route unreadable") from exc
    if (not isinstance(route, dict) or route.get("capability") != "autopilot-design"
            or route.get("route_id") != manifest.get("route_id")):
        raise ValueError("legacy visual closure route identity invalid")

    from dispatch_contract import parse_registry_metadata
    jobs = paths["jobs"]
    try:
        with Path(f"{jobs}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise ValueError("legacy visual closure registry unreadable") from exc
    parsed_rows = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) == 6:
            parsed_rows.append((fields, parse_registry_metadata(fields[5])))
    peer_rows = [(fields, row) for fields, row in parsed_rows
                 if row.get("attempt_id") == peer["attempt_id"]]
    if len(peer_rows) != 1:
        raise ValueError("legacy visual closure row is not unique")
    _peer_fields, peer_row = peer_rows[0]
    source_digest = peer_row.get("batch_manifest_sha256", "")
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", source_digest)
            or source_digest == manifest_digest):
        raise ValueError("legacy visual closure source digest invalid")

    from recovery_history import RecoveryHistoryError, read_batch_input
    from replica_batch_contract import verify_manifest
    group = str(manifest.get("parallel_group") or manifest.get("replica_group") or "")
    node_ids = {str(node.get("id")) for node in route.get("nodes", [])
                if isinstance(node, dict)
                and (node.get("parallel_group") or node.get("replica_group")) == group}
    source_rows = [row for _fields, row in parsed_rows
                   if row.get("batch_manifest_sha256") == source_digest]
    try:
        payload = read_batch_input(jobs, source_rows, source_route=route, group=group,
                                   complete=True, node_ids=node_ids)
        source_manifest, verified_digest, source_leg_digests = verify_manifest(payload["manifest"])
    except (RecoveryHistoryError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("legacy visual closure input is not authenticated") from exc
    if (verified_digest != source_digest
            or source_manifest.get("route_id") != manifest.get("route_id")
            or (source_manifest.get("parallel_group") or source_manifest.get("replica_group")) != group
            or source_manifest.get("declared_size") != manifest.get("declared_size")
            or source_manifest.get("independence") != manifest.get("independence")):
        raise ValueError("legacy visual closure batch identity differs")
    source_parent = source_manifest.get("parent_attempt_id")
    current_parent = manifest.get("parent_attempt_id")
    if source_parent != current_parent:
        from dispatch_contract import review_self_disposition_lineage
        try:
            lineage = review_self_disposition_lineage(
                route, jobs, {"parent_attempt_id": source_parent})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError("legacy visual closure owner lineage invalid") from exc
        if not lineage or lineage[-1] != current_parent:
            raise ValueError("legacy visual closure owner lineage differs")

    source_members = {str(member["route_node"]): member
                      for member in source_manifest.get("members", [])}
    current_members = {str(member["route_node"]): member
                       for member in manifest.get("members", [])}
    current_by_attempt = {str(member["attempt_id"]): member
                          for member in manifest.get("members", [])}
    if set(source_members) != node_ids or set(current_members) != node_ids:
        raise ValueError("legacy visual closure member census differs")
    selected_member = current_by_attempt.get(str(selected_attempt_ids[0]))
    peer_member = current_by_attempt.get(str(peer["attempt_id"]))
    if (selected_member is None or peer_member is None
            or selected_member["route_node"] == peer_member["route_node"]):
        raise ValueError("legacy visual closure selected member invalid")
    source_selected = source_members.get(str(selected_member["route_node"]))
    source_peer = source_members.get(str(peer_member["route_node"]))
    if (source_selected is None or source_peer is None
            or source_peer.get("attempt_id") != peer["attempt_id"]
            or source_peer != peer_member):
        raise ValueError("legacy visual closure peer differs from sealed member")
    for node_id, source_member in source_members.items():
        if source_member.get("assignment_sha256") != current_members[node_id].get("assignment_sha256"):
            raise ValueError("legacy visual closure request input changed")

    proof = _validate_batch_peer(
        peer, source_manifest, verified_digest, source_leg_digests,
        [str(source_selected["attempt_id"])],
        proof_manifest_digest=manifest_digest,
        require_terminal_success=True,
        require_owner_closure=True,
    )
    peer_proof = proof["batch_peer_proof"]
    peer_proof.update({
        "legacy_owner_closure": True,
        "source_manifest_sha256": verified_digest,
        "source_selected_attempt_id": str(source_selected["attempt_id"]),
        "source_peer_leg_sha256": source_leg_digests[str(peer["attempt_id"])],
    })
    verify_peer_proof(peer_proof, parallel_group=group)
    encoded = json.dumps(peer_proof, separators=(",", ":"), sort_keys=True).encode("utf-8")
    proof["batch_peer_proof_sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return proof


def reserve(
    root: str | Path,
    worker_class: str,
    count: int,
    pid: int | None = None,
    *,
    total: int | None = None,
    budget: int | None = None,
    batch: dict[str, Any] | None = None,
    batch_issuer: _BatchIssuerCapability | None = None,
    witness_binding: dict[str, Any] | None = None,
) -> list[str]:
    """Atomically reserve ``count`` future leases for one live owner process."""
    total, _ = _limits(total, None)
    budget = start_budget(worker_class, budget)
    pid = os.getpid() if pid is None else pid
    starttime = process_starttime(pid)
    if starttime is None:
        raise ValueError("reservation owner identity unavailable")
    identity = capture_local_identity() if pid == os.getpid() else None
    members: list[dict[str, object]] = []
    batch_common: dict[str, Any] = {}
    if batch is not None:
        _consume_batch_issuer_capability(batch_issuer, pid)
        if (
            not isinstance(batch, dict)
            or set(batch) - {
                "manifest",
                "selected_attempt_ids",
                "peers",
                "source_manifest",
                "continuation",
                "replacement_seal",
            }
            or not {"manifest", "selected_attempt_ids"}.issubset(batch)
        ):
            raise ValueError("invalid parallel batch reservation metadata")
        try:
            manifest, manifest_digest, leg_digests = verify_manifest(batch["manifest"])
        except ReplicaBatchContractError as exc:
            raise ValueError(str(exc)) from exc
        selected = batch["selected_attempt_ids"]
        if (
            not isinstance(selected, list)
            or len(selected) != count
            or any(not isinstance(value, str) or not value for value in selected)
            or len(set(selected)) != count
        ):
            raise ValueError("parallel batch selected member count mismatch")
        member_by_attempt = {
            str(member["attempt_id"]): member for member in manifest["members"]
        }
        if any(attempt_id not in member_by_attempt for attempt_id in selected):
            raise ValueError("parallel batch selected member is not declared")
        members = [member_by_attempt[attempt_id] for attempt_id in selected]
        peer_proof: dict[str, object] = {}
        replacement_values = (
            batch.get("source_manifest"),
            batch.get("continuation"),
            batch.get("replacement_seal"),
        )
        if any(value is not None for value in replacement_values) and not all(
            value is not None for value in replacement_values
        ):
            raise ValueError("partial continuation replacement evidence incomplete")
        source_replacement = None
        if all(value is not None for value in replacement_values):
            if count != 1:
                raise ValueError("partial continuation replacement must reserve one leg")
            source_replacement = _validate_partial_replacement(
                manifest,
                manifest_digest,
                batch["source_manifest"],
                batch["continuation"],
                batch["replacement_seal"],
                batch.get("peers"),
            )
        if count == int(manifest["declared_size"]):
            if batch.get("peers") is not None:
                raise ValueError("full parallel batch reservation cannot include peer proof")
        elif count == 1:
            peer_proof = _validate_batch_peers(
                batch.get("peers"),
                manifest,
                manifest_digest,
                leg_digests,
                selected,
                source_replacement=source_replacement,
            )
        else:
            raise ValueError("parallel batch reservation count must be one or declared size")
        group = manifest.get("parallel_group") or manifest.get("replica_group")
        batch_common = {
            "reservation_kind": (
                "parallel-batch" if int(manifest.get("schema_version", 1)) in (2, 3)
                else "replica-batch"
            ),
            "batch_declared_size": manifest["declared_size"],
            "batch_admission_count": count,
            "batch_group": group,
            "batch_route_id": manifest["route_id"],
            "batch_parent_attempt_id": manifest["parent_attempt_id"],
            "batch_independence": manifest["independence"],
            "batch_manifest": manifest,
            "batch_manifest_sha256": manifest_digest,
            **peer_proof,
        }

    def operation(data: dict[str, Any], now: float) -> list[str]:
        if process_starttime(pid) != starttime:
            raise ValueError("reservation owner identity changed")
        owner_identity = identity
        if witness_binding is not None:
            owner_identity = _validate_owner_witness(root, witness_binding, pid, starttime)
        _assert_available(root, data, worker_class, total, budget, count, now=now)
        tokens = []
        for index in range(count):
            token = _new_token(data)
            reservation = {
                "class": worker_class,
                "owner_pid": pid,
                "owner_starttime": starttime,
                "reserved_at": now,
                **({"owner_identity": owner_identity} if owner_identity is not None else {}),
                **({"owner_witness": witness_binding} if witness_binding is not None else {}),
            }
            if members:
                reservation.update(batch_common)
                reservation.update({
                    "batch_attempt_id": members[index]["attempt_id"],
                    "batch_route_node": members[index]["route_node"],
                    "batch_harness": members[index]["harness"],
                    "batch_fallback_hop": members[index]["fallback_hop"],
                    "batch_fallback_ordinal": members[index]["fallback_ordinal"],
                    "batch_assignment_sha256": members[index]["assignment_sha256"],
                    "batch_leg_sha256": leg_digests[str(members[index]["attempt_id"])],
                })
                if int(manifest.get("schema_version", 1)) == 2:
                    reservation.update({
                        "batch_model_profile": members[index]["model_profile"],
                        "batch_perspective": members[index]["perspective"],
                        "batch_parallel_leg_index": members[index]["parallel_leg_index"],
                    })
                elif int(manifest.get("schema_version", 1)) == 3:
                    reservation.update({
                        "batch_model_profile": members[index]["model_profile"],
                        "batch_perspective": members[index]["perspective"],
                        "batch_parallel_leg_index": members[index]["parallel_leg_index"],
                        "batch_leg_class": members[index].get("leg_class", "peer"),
                        "batch_auxiliary_check": (
                            members[index]["auxiliary_check"]
                            if members[index].get("leg_class") == "auxiliary"
                            else "-"
                        ),
                    })
            data["reservations"][token] = reservation
            tokens.append(token)
        return tokens

    return _admit_with_reclaim(root, operation)


def reservation_check(
    root: str | Path,
    token: str,
    *,
    worker_class: str | None = None,
    owner_pid: int | None = None,
) -> dict[str, Any]:
    """Return bounded unclaimed/claimed/absent state without consuming a token."""
    _validate_reservation_token(token)

    def operation(data: dict[str, Any], now: float) -> dict[str, Any]:
        reservation = data["reservations"].get(token)
        claim = data["claims"].get(token)
        record = reservation or claim
        if record is None:
            return {"state": "absent"}
        if worker_class is not None and record["class"] != worker_class:
            raise ValueError("reservation class mismatch")
        if owner_pid is not None and int(record["owner_pid"]) != owner_pid:
            raise ValueError("reservation owner mismatch")
        if reservation is not None:
            result = {
                "class": reservation["class"],
                "owner_pid": int(reservation["owner_pid"]),
                "owner_starttime": str(reservation["owner_starttime"]),
                "state": "unclaimed",
            }
            result.update({key: reservation[key] for key in BATCH_RESERVATION_KEYS if key in reservation})
            result["identity_observation"] = _identity_diagnostic(root, reservation)
            result.update({key: reservation[key] for key in ("owner_identity", "owner_witness") if key in reservation})
            return result
        result = {
            "claimant_pid": int(claim["claimant_pid"]),
            "claimant_starttime": str(claim["claimant_starttime"]),
            "class": claim["class"],
            "lease_active": token in data["leases"],
            "owner_pid": int(claim["owner_pid"]),
            "owner_starttime": str(claim["owner_starttime"]),
            "state": "claimed",
        }
        result.update({key: claim[key] for key in BATCH_RESERVATION_KEYS if key in claim})
        result.update({key: claim[key] for key in ("owner_identity", "owner_witness", "claimant_identity", "claimant_witness", "release_proven") if key in claim})
        if token in data["leases"]:
            result["identity_observation"] = _identity_diagnostic(root, data["leases"][token])
        return result

    return _state_change(root, operation)


def claim_reservation(root: str | Path, token: str, worker_class: str, *, label: str = "") -> str:
    """Move one reservation into a lease owned by this governor-run process.

    The recorded start label prefers the reservation's own `batch_attempt_id`
    (the identity a parallel-batch reservation already carries) over the
    caller-supplied `label`, since that is the more specific provenance when
    both are present.
    """
    _validate_reservation_token(token)
    pid = os.getpid()
    starttime = process_starttime(pid)
    if starttime is None:
        raise ValueError("requesting process identity unavailable")
    identity = capture_local_identity()
    handle = create_witness(root, "claimant", identity)

    def operation(data: dict[str, Any], now: float) -> str:
        reservation = data["reservations"].get(token)
        if reservation is None:
            if token in data["leases"]:
                raise ValueError("reservation already claimed")
            raise ValueError("reservation unavailable")
        if reservation["class"] != worker_class:
            raise ValueError("reservation class mismatch")
        if process_starttime(pid) != starttime:
            raise ValueError("requesting process identity changed")
        owner_binding = reservation.get("owner_witness")
        if owner_binding is not None:
            _validate_owner_witness(root, owner_binding, int(reservation["owner_pid"]), str(reservation["owner_starttime"]))
        if capture_local_identity() != identity:
            raise ValueError("capture-error: claimant identity changed")
        del data["reservations"][token]
        claim = {
            "claimant_pid": pid,
            "claimant_starttime": starttime,
            "claimed_at": now,
            "class": worker_class,
            "owner_pid": int(reservation["owner_pid"]),
            "owner_starttime": str(reservation["owner_starttime"]),
            "released_at": None,
            "owner_identity": reservation.get("owner_identity"),
            "owner_witness": owner_binding,
            "claimant_identity": identity,
            "claimant_witness": handle.binding(),
        }
        claim.update({key: reservation[key] for key in BATCH_RESERVATION_KEYS if key in reservation})
        data["claims"][token] = claim
        data["leases"][token] = {
            "class": worker_class,
            "pid": pid,
            "starttime": starttime,
            "acquired_at": now,
            "reserved_at": reservation["reserved_at"],
            "claimant_identity": identity,
            "claimant_witness": handle.binding(),
            **_owned_group_metadata(pid),
        }
        effective_label = str(reservation.get("batch_attempt_id") or label)
        _record_start(data, worker_class, now, pid, effective_label)
        return token

    try:
        claimed = _state_change(root, operation)
    except BaseException:
        close_witness(handle)
        raise
    _LEASE_WITNESSES[_witness_key(root, claimed)] = handle
    return claimed


def cancel_reservation(root: str | Path, token: str) -> bool:
    """Cancel one unclaimed reservation; never release a claimed lease."""
    _validate_reservation_token(token)

    def operation(data: dict[str, Any], now: float) -> bool:
        if token in data["claims"] or token in data["leases"]:
            raise ValueError("reservation already claimed")
        return data["reservations"].pop(token, None) is not None

    return _state_change(root, operation)


def release(root: str | Path, token: str) -> dict[str, Any]:
    _validate_reservation_token(token)
    def operation(data: dict[str, Any], now: float) -> dict[str, Any]:
        lease = data["leases"].get(token)
        if lease is None:
            return {"status": "absent", "release_proven": False}
        if not isinstance(lease, dict):
            raise ValueError("invalid governor state: malformed lease")
        reason = _local_return_proof(root, token, lease)
        if reason:
            return {"status": "blocked", "reason": reason, "occupied": True,
                    "release_proven": False,
                    "required_evidence": "original local claimant handle and complete group drain"}
        del data["leases"][token]
        if token in data["claims"]:
            data["claims"][token].update(released_at=now, release_proven=True)
        return {"status": "released", "release_proven": True, "occupied": False}
    result = _state_change(root, operation)
    if result["status"] == "released":
        handle = _LEASE_WITNESSES.pop(_witness_key(root, token), None)
        if handle is not None:
            close_witness(handle)
    return result


# A reservation lives only while its launch claims or cancels it (seconds to
# minutes). Older batch wrappers reserved without an owner witness, so one that
# died mid-launch left its slots held with nothing to lock: measured
# 2026-10-20, 14 of 24 dispatch slots were reservations 2 to 18 days old. One
# whose owner witness is not held and that has outlived this bound has outlived
# every launch that could still claim it, on any host sharing the root.
UNCLAIMED_RESERVATION_MAX_SECONDS = 24 * 3600


def _reservation_return(root: str | Path, reservation: dict[str, Any], now: float) -> tuple[str, str]:
    """(state, reason) for an unclaimed reservation; only ``unheld`` returns it."""

    binding = reservation.get("owner_witness")
    if isinstance(binding, dict):
        proof = prove_witness_unheld(root, binding)
        if proof.state in {"unheld", "live"}:
            return proof.state, proof.reason
        state, reason = proof.state, proof.reason
    else:
        state, reason = "unknown", "no-identity-witness"
    reserved = reservation.get("reserved_at")
    if (isinstance(reserved, (int, float)) and not isinstance(reserved, bool)
            and now - reserved >= UNCLAIMED_RESERVATION_MAX_SECONDS):
        return "unheld", "unclaimed-past-launch-bound"
    return state, reason


def reclaim(root: str | Path, *, token: str | None = None) -> dict[str, Any]:
    """Return capacity held by leases or reservations whose holder is gone.

    Why this exists: `release` requires `_local_return_proof`, which requires
    the witness handle issued *in this process* -- so only the original,
    still-running claimant can return its own lease. That is the right rule
    for a normal return, but it left no path at all for a claimant that died
    without releasing: the slot stayed occupied forever and twelve such deaths
    lock the governor out entirely. Measured 2026-09-10: 12/12 leases held, 10
    of them by processes that no longer exist, blocking an approved route.

    This is not the PID-absence reclamation `_state_change` refuses. It rests
    on `prove_witness_unheld`: the witness is created with `LOCK_EX`, that lock
    lives on the open file description and is released by the kernel only when
    the last inherited descriptor closes, so taking `LOCK_EX` on the exact
    recorded file proves the claimant *and every descendant holding its
    descriptor* are gone -- in any namespace, without reading /proc. Anything
    less than that proof leaves the lease exactly where it is, with a reason.

    The claim receipt records `release_proven: false` and
    `reclaimed_by: witness-proof`, so an audit can tell a reclaimed slot from
    one its claimant handed back.
    """

    if token is not None:
        _validate_reservation_token(token)

    def operation(data: dict[str, Any], now: float) -> dict[str, Any]:
        reclaimed: list[dict[str, Any]] = []
        retained: list[dict[str, Any]] = []
        for candidate, lease in sorted(data["leases"].items()):
            if token is not None and candidate != token:
                continue
            if not isinstance(lease, dict):
                raise ValueError("invalid governor state: malformed lease")
            binding = lease.get("claimant_witness")
            row = {"token": candidate, "class": lease.get("class"),
                   "claimant_pid": lease.get("pid"),
                   "pid_namespace": (lease.get("claimant_identity") or {}).get("pid_namespace")}
            if not isinstance(binding, dict):
                # A legacy lease carries no witness, so nothing can be proven
                # about it here. It stays occupied rather than being guessed at.
                retained.append({**row, "state": "unknown", "reason": "no-identity-witness"})
                continue
            proof = prove_witness_unheld(root, binding)
            if proof.state != "unheld":
                retained.append({**row, "state": proof.state, "reason": proof.reason})
                continue
            del data["leases"][candidate]
            if candidate in data["claims"]:
                data["claims"][candidate].update(
                    released_at=now, release_proven=False, reclaimed_by="witness-proof",
                    reclaim_reason=proof.reason,
                )
            reclaimed.append({**row, "state": proof.state, "reason": proof.reason})
        for candidate, reservation in sorted(data["reservations"].items()):
            if token is not None and candidate != token:
                continue
            if not isinstance(reservation, dict):
                raise ValueError("invalid governor state: malformed reservation")
            row = {"token": candidate, "class": reservation.get("class"), "kind": "reservation",
                   "owner_pid": reservation.get("owner_pid"),
                   "pid_namespace": (reservation.get("owner_identity") or {}).get("pid_namespace")}
            state, reason = _reservation_return(root, reservation, now)
            if state != "unheld":
                retained.append({**row, "state": state, "reason": reason})
                continue
            del data["reservations"][candidate]
            reclaimed.append({**row, "state": state, "reason": reason})
        leases = data["leases"]
        return {
            "status": "reclaimed" if reclaimed else "none",
            "reclaimed_count": len(reclaimed),
            "reclaimed": reclaimed,
            "retained_count": len(retained),
            "retained": retained,
            "occupied_after": len(leases) + len(data["reservations"]),
            "total_limit": _limits(None, None)[0],
        }

    result = _state_change(root, operation)
    for row in result["reclaimed"]:
        handle = _LEASE_WITNESSES.pop(_witness_key(root, row["token"]), None)
        if handle is not None:
            close_witness(handle)
    return result


def reclaimable(root: str | Path, data: dict[str, Any]) -> int:
    """How many held leases a `reclaim` would return, for a refusal hint."""

    total = 0
    for lease in data.get("leases", {}).values():
        binding = lease.get("claimant_witness") if isinstance(lease, dict) else None
        if isinstance(binding, dict) and prove_witness_unheld(root, binding).state == "unheld":
            total += 1
    return total


def reclaimable_reservations(root: str | Path, data: dict[str, Any], now: float) -> int:
    """How many unclaimed reservations a `reclaim` would return."""

    return sum(isinstance(reservation, dict) and _reservation_return(root, reservation, now)[0] == "unheld"
               for reservation in data.get("reservations", {}).values())


def _become_subreaper() -> bool:
    """Adopt the worker's orphans: `setsid` or a double fork cannot leave this lineage."""
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    except (OSError, AttributeError):
        return False


PARENT_LIFETIME_ENV = "HEARTING_LAUNCH_PARENT_LIFETIME"  # set by launch-fence.py on macOS
PARENT_LOOK_SECONDS = 0.5


def _end_with_parent(bound: str) -> None:
    """macOS keeps no parent-death signal: look for the launching parent, and end this group with it.

    ``bound`` is ``<parent pid>:<signal>`` from the launch fence this process was a moment ago.
    Only the group this governor leads is signalled.
    """
    parent, _, signum = bound.partition(":")
    if not (parent.isdigit() and signum.isdigit()) or os.getpgrp() != os.getpid():
        return

    def look() -> None:
        while os.getppid() == int(parent):
            time.sleep(PARENT_LOOK_SECONDS)
        os.killpg(os.getpid(), int(signum))

    threading.Thread(target=look, name="launch-parent", daemon=True).start()


def _reap_adopted(runtime: int) -> None:
    """Collect exited adopted orphans, never awaiting a live one; the runtime's status stays for its wait."""
    with contextlib.suppress(ChildProcessError):
        while (found := os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)) and found.si_pid != runtime:
            os.waitpid(found.si_pid, os.WNOHANG)


def _record_lineage_empty(jobs: Path, attempt_id: str) -> None:
    """Last act: with every zombie collected, only ECHILD says no child is left; a live one
    answers `(0, 0)` and nothing waits for it (no import, no registry lock). The fact only
    speeds a close, so a busy lock is tried briefly and then left: any failure, that one
    included, keeps today's verdict path."""
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    with contextlib.suppress(Exception):
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
            return
        from dispatch_contract import annotate_attempt_row_if, parse_registry_metadata
        own = f"{os.getpid()}:{process_starttime(os.getpid())}"
        # Only this governor's exact row leader; a supervisor closes the row before it ends.
        annotate_attempt_row_if(jobs, attempt_id, {"lineage_empty": own}, lambda fields: own == ":".join(
            parse_registry_metadata(fields[5]).get(key, "") for key in ("pid", "pid_start")),
            statuses=frozenset({"open", "running", "done", "killed", "cancelled"}), lock_tries=11)


@frame_repository.process_entry
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=None)
    commands = parser.add_subparsers(dest="command", required=True)
    acquire_parser = commands.add_parser("acquire")
    acquire_parser.add_argument("--class", dest="worker_class", required=True)
    acquire_parser.add_argument("--pid", type=int)
    acquire_parser.add_argument("--label", default="")
    check_parser = commands.add_parser("check")
    check_parser.add_argument("--class", dest="worker_class", required=True)
    reserve_parser = commands.add_parser("reserve")
    reserve_parser.add_argument("--class", dest="worker_class", required=True)
    reserve_parser.add_argument("--count", type=int, required=True)
    reserve_parser.add_argument("--pid", type=int, required=True)
    reserve_parser.add_argument("--batch-manifest")
    reserve_parser.add_argument("--batch-attempt-id", action="append", default=[])
    reserve_parser.add_argument("--batch-peer-agent-home")
    reserve_parser.add_argument("--batch-peer-attempt-id")
    reserve_parser.add_argument("--batch-peer-jobs")
    reserve_parser.add_argument("--batch-peer-route")
    reserve_parser.add_argument("--batch-peers-json")
    reserve_parser.add_argument("--batch-source-manifest")
    reserve_parser.add_argument("--batch-continuation")
    reserve_parser.add_argument("--batch-replacement-seal")
    reserve_parser.add_argument("--owner-witness")
    reservation_check_parser = commands.add_parser("reservation-check")
    reservation_check_parser.add_argument("--token", required=True)
    reservation_check_parser.add_argument("--class", dest="worker_class")
    reservation_check_parser.add_argument("--pid", type=int, dest="owner_pid")
    cancel_parser = commands.add_parser("cancel")
    cancel_parser.add_argument("--token", required=True)
    release_parser = commands.add_parser("release")
    release_parser.add_argument("--token", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("--class", dest="worker_class", required=True)
    run_parser.add_argument("--label")
    run_parser.add_argument("command_argv", nargs=argparse.REMAINDER)
    commands.add_parser("status")
    reclaim_parser = commands.add_parser("reclaim")
    reclaim_parser.add_argument("--token", help="reclaim only this lease; default is every provable one")
    args = parser.parse_args()
    if args.root is None:
        args.root = str(default_root())

    if args.command == "acquire":
        print(acquire(args.root, args.worker_class, args.pid, label=args.label))
    elif args.command == "check":
        check(args.root, args.worker_class)
        print("governor=available")
    elif args.command == "reserve":
        peer_values = (
            args.batch_peer_agent_home,
            args.batch_peer_attempt_id,
            args.batch_peer_jobs,
            args.batch_peer_route,
        )
        batch_values = (
            args.batch_manifest,
            args.batch_attempt_id,
            *peer_values,
            args.batch_peers_json,
            args.batch_source_manifest,
            args.batch_continuation,
            args.batch_replacement_seal,
        )
        batch = None
        if any(batch_values):
            if not args.batch_manifest or not args.batch_attempt_id:
                raise ValueError("incomplete parallel batch reservation metadata")
            try:
                manifest = json.loads(args.batch_manifest)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid parallel batch manifest JSON") from exc
            batch = {
                "manifest": manifest,
                "selected_attempt_ids": args.batch_attempt_id,
            }
            if args.batch_peers_json and any(peer_values):
                raise ValueError("plural and legacy singular peer proof surfaces are exclusive")
            if args.batch_peers_json:
                try:
                    peers = json.loads(args.batch_peers_json)
                except json.JSONDecodeError as exc:
                    raise ValueError("invalid parallel batch peers JSON") from exc
                if not isinstance(peers, list):
                    raise ValueError("parallel batch peers JSON must be a list")
                batch["peers"] = peers
            elif any(peer_values):
                if not all(peer_values):
                    raise ValueError("incomplete replica batch peer proof")
                batch["peers"] = [{
                    "agent_home": args.batch_peer_agent_home,
                    "attempt_id": args.batch_peer_attempt_id,
                    "jobs": args.batch_peer_jobs,
                    "route": args.batch_peer_route,
                }]
            replacement_values = (
                args.batch_source_manifest,
                args.batch_continuation,
                args.batch_replacement_seal,
            )
            if any(replacement_values):
                if not all(replacement_values):
                    raise ValueError(
                        "partial continuation replacement evidence incomplete"
                    )
                try:
                    batch.update({
                        "source_manifest": json.loads(args.batch_source_manifest),
                        "continuation": json.loads(args.batch_continuation),
                        "replacement_seal": json.loads(args.batch_replacement_seal),
                    })
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        "invalid partial continuation replacement JSON"
                    ) from exc
            batch_issuer = _issue_batch_issuer_capability(args.pid)
        else:
            batch_issuer = None
        tokens = reserve(
            args.root,
            args.worker_class,
            args.count,
            args.pid,
            batch=batch,
            batch_issuer=batch_issuer,
            witness_binding=(json.loads(args.owner_witness) if args.owner_witness else None),
        )
        receipt = {
            "class": args.worker_class,
            "count": len(tokens),
            "owner_pid": args.pid,
            "tokens": tokens,
        }
        if batch is not None:
            receipt["batch_manifest_sha256"] = verify_manifest(batch["manifest"])[1]
        print(json.dumps(receipt, sort_keys=True))
    elif args.command == "reservation-check":
        result = reservation_check(
            args.root,
            args.token,
            worker_class=args.worker_class,
            owner_pid=args.owner_pid,
        )
        print(json.dumps(result, sort_keys=True))
        if result["state"] == "absent":
            return 75
    elif args.command == "cancel":
        cancelled = cancel_reservation(args.root, args.token)
        print(f"reservation={'cancelled' if cancelled else 'absent'}")
    elif args.command == "release":
        result = release(args.root, args.token)
        print(json.dumps(result, sort_keys=True))
        if result["status"] == "blocked":
            return 75
    elif args.command == "reclaim":
        result = reclaim(args.root, token=args.token)
        print(json.dumps(result, sort_keys=True))
    elif args.command == "status":
        data = _state_change(args.root, lambda data, now: data)
        diagnostics = [_identity_diagnostic(args.root, row) for row in
                       [*data["reservations"].values(), *data["leases"].values()][:8]
                       if isinstance(row, dict)]
        start_usage = {}
        for worker_class in CLASS_START_BUDGETS:
            stamps, reserved = _start_pool(data, worker_class)
            class_records = sorted(
                (record for record in data.get("start_records", []) if record.get("class") == worker_class),
                key=lambda record: record.get("at", 0),
            )
            start_usage[worker_class] = {
                "used": len(stamps) + reserved,
                "reserved": reserved,
                "limit": start_budget(worker_class),
                "frees_at": (int(min(stamps) + START_WINDOW_SECONDS) if stamps else None),
                "labels": [record.get("label", "") for record in class_records[-START_LABEL_TAIL:]],
            }
        # An operator reading a full governor needs to know whether the
        # occupancy is live work or dead claimants, without diffing /proc.
        print(json.dumps({**data, "identity_diagnostics": diagnostics,
                          "reclaimable_leases": reclaimable(args.root, data),
                          "reclaimable_reservations": reclaimable_reservations(args.root, data, time.time()),
                          "start_usage": start_usage}, sort_keys=True))
    else:
        command = args.command_argv[1:] if args.command_argv[:1] == ["--"] else args.command_argv
        if not command:
            raise ValueError("worker command is required")
        label = args.label or os.environ.get("AGENT_DISPATCH_ATTEMPT_ID") or Path(command[0]).name
        if RESERVATION_ENV in os.environ:
            token = claim_reservation(
                args.root,
                os.environ[RESERVATION_ENV],
                args.worker_class,
                label=label,
            )
        else:
            token = acquire(args.root, args.worker_class, label=label)
        child_env = dict(os.environ)
        child_env.pop(RESERVATION_ENV, None)
        parent_lifetime = child_env.pop(PARENT_LIFETIME_ENV, "")
        if parent_lifetime:
            _end_with_parent(parent_lifetime)
        returned = None
        jobs, attempt = os.environ.get("AGENT_DISPATCH_JOBS"), os.environ.get("AGENT_DISPATCH_ATTEMPT_ID")
        lineage = args.worker_class == "dispatch" and bool(jobs and attempt) and _become_subreaper()
        try:
            child = subprocess.Popen(command, **frame_repository.child_options(env=child_env))
            if lineage:
                signal.signal(signal.SIGCHLD, lambda *_: _reap_adopted(child.pid))
            return_code = child.wait()
            # Keep the existing group-drain wait, but make the single scan
            # inside release's state lock authoritative. A second scan after
            # the wait could race unrelated procfs churn and lose the return.
            while True:
                returned = release(args.root, token)
                if returned["status"] == "released":
                    if lineage:
                        _record_lineage_empty(Path(jobs), attempt)
                    return return_code
                if os.getpgrp() == os.getpid() and returned.get("reason") in {
                    "group-descendants-live", "group-observation-incomplete"
                }:
                    time.sleep(0.05)
                    continue
                print(json.dumps(returned, sort_keys=True), file=sys.stderr)
                return 75
        finally:
            if returned is None:
                # Exceptional unwinding never turns an undrained group into
                # a successful return; retain its occupied typed blocker.
                returned = release(args.root, token)
                if returned["status"] == "blocked":
                    print(json.dumps(returned, sort_keys=True), file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, IdentityCaptureError) as exc:
        if isinstance(exc, _AdmissionRefused):
            # A typed refusal is retryable evidence, not a validation failure:
            # put it on stdout (its own JSON line, ahead of the stderr
            # sentence) so a caller like `_governor_json` can parse it even
            # though the process exits non-zero.
            print(json.dumps(exc.refusal, sort_keys=True))
        print(f"model-worker-governor: {exc}", file=sys.stderr)
        raise SystemExit(75)
