#!/usr/bin/env python3
"""Atomically admit and concurrently launch one immutable 2..4-way group."""

from __future__ import annotations


import argparse
import fcntl
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
from dispatch_contract import (  # noqa: E402
    DispatchContractError,
    GOVERNOR_RESERVATION_ENV,
    attempt_process_quiescence,
    completion_attempt_readiness,
    completion_marker_gate,
    PRELAUNCH_PROCESS_BLOCK_REASONS,
    completion_marker_is_current,
    gate_currency,
    dispatch_state_roots,
    owner_closure_shape,
    parse_registry_metadata,
    recover_unstarted_attempt,
    resolve_agent_home,
    resolve_dispatch_state_root,
    resolve_global_registry,
    resolve_live_parent_attempt,
    resolve_model_governor_root,
    ROUTE_STATE_REFUSAL_REASONS,
    route_state_next_action,
    validate_attempt_metadata,
    validate_dispatch_log_dir,
    verdict_pass,
)
from governor_identity import IdentityCaptureError, create_witness  # noqa: E402
try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test  # noqa: E402
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child
from dispatch_contract_roots import same_registry  # noqa: E402
from dispatch_lifecycle import (  # noqa: E402
    FOREGROUND_NOTICE,
    FOREGROUND_SCOPED,
    select_launch_lifecycle,
)
from replica_batch_contract import (  # noqa: E402
    DIGEST,
    ReplicaBatchContractError,
    build_manifest,
    effective_independence_axes,
    verify_manifest,
)
from dispatch_launch_evidence import OUTPUT_TAIL_BYTES, save_wrapper_evidence  # noqa: E402
from dispatch_degradation import record_degradation  # noqa: E402
from dispatch_allocation_receipt import record_allocation_receipt  # noqa: E402
from parent_next_directive import worker_utility  # noqa: E402
from dispatch_quality_peer import quality_peer_families  # noqa: E402
from stage_session_contract import StageSessionError, validate_subdivision_or_fallback  # noqa: E402
from dispatch_allocation import (  # noqa: E402
    STRATEGY as ALLOCATION_STRATEGY,
    allocation_for_profile,
    attempt_counts_for_profiles,
    effective_harness_weights,
)
import subdivision_batch_admission as SUBDIVISION_ADMISSION  # noqa: E402
from route_authority import (  # noqa: E402
    batch_gap_death, decide_continuation, route_in_force, sealed_pin_harness, selection_pin_rows, selection_pin, node_pin_worker_type,
)

CAPACITY_SPEC = importlib.util.spec_from_file_location(
    "harness_capacity", ROOT / "utilities" / "harness-capacity.py"
)
if CAPACITY_SPEC is None or CAPACITY_SPEC.loader is None:
    raise RuntimeError("harness-capacity loader unavailable")
CAPACITY = importlib.util.module_from_spec(CAPACITY_SPEC)
CAPACITY_SPEC.loader.exec_module(CAPACITY)

ROUTE_SPEC = importlib.util.spec_from_file_location(
    "capability_route_batch", ROOT / "utilities" / "capability-route.py"
)
if ROUTE_SPEC is None or ROUTE_SPEC.loader is None:
    raise RuntimeError("capability-route loader unavailable")
ROUTE_MODULE = importlib.util.module_from_spec(ROUTE_SPEC)
ROUTE_SPEC.loader.exec_module(ROUTE_MODULE)

NODE_SPEC = importlib.util.spec_from_file_location(
    "dispatch_node", ROOT / "utilities" / "dispatch-node.py"
)
if NODE_SPEC is None or NODE_SPEC.loader is None:  # pragma: no cover - install corruption
    raise RuntimeError("dispatch-node loader unavailable")
DISPATCH_NODE = importlib.util.module_from_spec(NODE_SPEC)
NODE_SPEC.loader.exec_module(DISPATCH_NODE)

# All three, in preference order. `DISPATCH_NODE.resolve_checked_tuple` filters the
# node's own compiled fallback_hops by child_harness and by the actual launching
# parent identity, so an adapter listed here is only ever selected when the route
# actually sealed a supported, this-parent candidate for it — this list widens what
# may be chosen, never what is authorized. OpenCode was absent without a recorded
# reason while `dispatch-defaults.DISPATCHABLE_HARNESSES` already authorized it as a
# relief target. Width-two groups now prefer distinct harnesses after existing gates
# and policy rankings; broader support gives that preference more eligible options.
SUPPORTED_BATCH_HARNESSES = ("codex", "claude", "opencode")
SAFE_SLUG = re.compile(r"[^A-Za-z0-9._-]+")
RESERVATION_TOKEN = re.compile(r"[0-9a-f]{32}")
DEFAULT_PROMPT = "Execute the selected immutable parallel leg and emit its completion evidence."

# Closed degradation vocabulary. An unconstrained free-text reason reproduces
# the defect one layer down: dispatch_degradation.py clips `reason` to 160
# characters and enforces nothing.
DEGRADATION_CAUSES = frozenset({
    "single-usable-harness-family",   # exactly one usable family for the group
    "no-usable-harness-family",       # a leg had no usable adapter at all
})
# Compact ledger codes: `detail` clips at 512 chars, so full typed reasons do
# not fit for a three-family group.
EXCLUSION_CODES = {
    "dispatch-evidence-no-eligible-fallback": "no-candidate",
    "dispatch-evidence-candidate-unsupported": "unsupported",
    "dispatch-evidence-ambiguous-candidate": "ambiguous",
    "dispatch-evidence-no-top-level-counterpart": "no-counterpart",
    "dispatch-evidence-conflicting-counterparts": "conflicting-counterparts",
    "dispatch-evidence-parent-runtime-mismatch": "parent-mismatch",
}


class BatchError(RuntimeError):
    def __init__(
        self,
        reason: str,
        detail: str = "",
        *,
        degradation_reason: str | None = None,
        route_node: str | None = None,
        exit_code: int | None = None,
    ):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason
        # Set only where the failure site knows a code other than its caller's
        # default (a deterministic governor entry refusal, see reserve_batch).
        self.exit_code = exit_code
        # Set only for the two assign_harnesses failures that carry typed
        # degradation evidence. They remain part of the failure receipt;
        # failures never write an outcome ledger row because no child launched.
        self.degradation_reason = degradation_reason
        self.route_node = route_node


def fail(reason: str, code: int, **fields: object) -> int:
    receipt = {"schema_version": 1, "state": "blocked", "reason": reason, **fields}
    print(json.dumps(receipt, separators=(",", ":"), sort_keys=True))
    return code


def load_route(route_path: Path, launch_phase: str = "dry-run") -> dict[str, object]:
    try:
        route = json.loads(route_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BatchError("route-record-unreadable", str(exc)) from exc
    if not isinstance(route, dict):
        raise BatchError("route-record-invalid", "route root must be an object")
    verify = subprocess.run(
        [
            sys.executable,
            str(ROOT / "utilities" / "capability-route.py"),
            "verify",
            "--route",
            str(route_path),
            "--cwd",
            str(route.get("cwd", "")),
            "--launch-phase",
            launch_phase,
        ],
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
    )
    if verify.returncode:
        detail = verify.stderr.strip()[:512]
        if "launch-runtime-root-mismatch" in detail:
            raise BatchError("launch-runtime-root-mismatch", detail)
        if "launch-compatibility-tuple-required" in detail:
            raise BatchError("launch-compatibility-tuple-required", detail)
        raise BatchError("route-record-invalid", detail)
    return route_in_force(route)  # the verified sealed route, with its parent's pin changes


PARTIAL_PEER_KEYS = (
    "node_id",
    "terminal_attempt_id",
    "marker_path",
    "marker_digest",
    "verdict",
    "quiescence_proof_digest",
    "output_evidence_digest",
    "contract_hash",
)


def record_digest(value: object) -> str:
    encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def load_partial_continuation(
    path: Path,
    source_route: dict[str, object],
    parallel_group: str,
    launch_phase: str,
) -> tuple[dict[str, object], dict[str, object]]:
    """Load one official continuation and bind it to the exact source group."""

    continuation = load_route(path.resolve(), launch_phase)
    partial = continuation.get("partial_group_continuation")
    if (
        continuation.get("continuation_contract_version") != 1
        or continuation.get("source_route_id") != source_route.get("route_id")
        or continuation.get("source_route_hash") != source_route.get("route_hash")
        or not isinstance(partial, dict)
        or partial.get("contract_version") != 1
        or partial.get("source_group_id") != parallel_group
    ):
        raise BatchError("partial-continuation-binding-mismatch")
    realized = partial.get("realized_peer_set")
    if (
        not isinstance(realized, list)
        or not realized
        or partial.get("reused_peer_set_proof_digest") != record_digest(realized)
    ):
        raise BatchError("partial-continuation-peer-proof-invalid")
    replacement_identity = record_digest({
        "source_route_id": source_route["route_id"],
        "source_route_hash": source_route["route_hash"],
        "source_group_id": parallel_group,
        "failed_source_attempt_id": partial.get("failed_source_attempt_id"),
        "gap_leg_id": partial.get("gap_leg_id"),
        "reused_peer_set_proof_digest": partial.get("reused_peer_set_proof_digest"),
    })
    if (
        partial.get("replacement_leg_identity") != replacement_identity
        or partial.get("replacement_attempt_id")
        != "att-" + replacement_identity.split(":", 1)[1][:48]
    ):
        raise BatchError("partial-continuation-replacement-identity-invalid")
    return continuation, partial


def revalidate_partial_peers(
    route: dict[str, object],
    nodes: list[dict[str, object]],
    partial: dict[str, object],
) -> list[dict[str, object]]:
    """Recompute every reused peer proof from current marker/registry evidence."""

    gap = str(partial.get("gap_leg_id", ""))
    by_id = {str(node.get("id")): node for node in nodes}
    expected_ids = set(by_id) - {gap}
    realized = partial.get("realized_peer_set")
    if (
        gap not in by_id
        or not isinstance(realized, list)
        or {str(row.get("node_id")) for row in realized if isinstance(row, dict)}
        != expected_ids
    ):
        raise BatchError("partial-continuation-peer-set-incomplete")
    current_rows: list[dict[str, object]] = []
    try:
        for sealed in realized:
            node_id = str(sealed["node_id"])
            if ROUTE_MODULE._reused_pass_superseded(route, node_id):
                # The sealed peer PASS was superseded after the seal: it no longer covers
                # the current input, which is a peer proof that drifted.
                raise BatchError(
                    "partial-continuation-peer-proof-drift", f"node={node_id}")
            current, _last_turn = ROUTE_MODULE._continuation_reused_evidence(
                route, by_id[node_id]
            )
            current_row = {key: current[key] for key in PARTIAL_PEER_KEYS}
            if current_row != sealed:
                raise BatchError(
                    "partial-continuation-peer-proof-drift", f"node={node_id}"
                )
            current_rows.append(current_row)
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, BatchError):
            raise
        raise BatchError("partial-continuation-peer-proof-drift", str(exc)) from exc
    if record_digest(current_rows) != partial.get("reused_peer_set_proof_digest"):
        raise BatchError("partial-continuation-peer-proof-drift")
    return current_rows


def partial_source_rows(jobs: Path, partial: dict) -> dict:
    """Read the exact original census shared by placement and manifest recovery."""
    attempts = {
        str(peer["node_id"]): str(peer["terminal_attempt_id"])
        for peer in partial["realized_peer_set"]
    }
    attempts[str(partial["gap_leg_id"])] = str(partial["failed_source_attempt_id"])
    try:
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise BatchError("batch-registry-unreadable", str(exc)) from exc
    rows = {}
    for node_id, attempt_id in attempts.items():
        exact = []
        for line in lines:
            fields = line.split("\t")
            if len(fields) == 6:
                metadata = parse_registry_metadata(fields[5])
                if metadata.get("attempt_id") == attempt_id:
                    exact.append((fields, metadata))
        if len(exact) != 1:
            raise BatchError("partial-continuation-source-row-not-unique",
                             f"node={node_id}:attempt_id={attempt_id}:rows={len(exact)}")
        rows[node_id] = exact[0]
    return rows


def partial_source_assignments(
    jobs: Path,
    route: dict[str, object],
    nodes: list[dict[str, object]],
    partial: dict[str, object],
    parent_identity: dict[str, str],
) -> list[tuple[dict[str, object], str, str, int]]:
    """Reuse source placement and admit its tuple against the current parent."""

    try:
        with Path(f"{jobs}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            rows = partial_source_rows(jobs, partial)
    except OSError as exc:
        raise BatchError("batch-registry-unreadable", str(exc)) from exc
    assignments = []
    for node in nodes:
        node_id = str(node["id"])
        _fields, metadata = rows[node_id]
        try:
            validate_attempt_metadata(metadata)
            adapter = metadata.get("batch_harness") or metadata["harness"]
            selected = DISPATCH_NODE.resolve_checked_tuple(
                route, node, adapter, parent_identity=parent_identity
            )
        except (
            DispatchContractError,
            DISPATCH_NODE.DispatchNodeError,
            KeyError,
            ValueError,
        ) as exc:
            raise BatchError(
                "partial-continuation-source-assignment-invalid",
                f"node={node_id}:{exc}",
            ) from exc
        # Original tuple integrity belongs to the history reader.  A current
        # parent can legitimately realize a different same/cross-harness hop.
        assignments.append((node, adapter, selected.fallback_hop, selected.ordinal))
    return assignments


def partial_batch_input(jobs: Path, route: dict, nodes: list[dict], partial: dict):
    """Read the source payload/rows without rebuilding from today's retry route."""
    from recovery_history import RecoveryHistoryError, read_batch_input
    rows = partial_source_rows(jobs, partial)
    try:
        metadata = [rows[node["id"]][1] for node in nodes]
        if any(row.get("batch_manifest_sha256") != partial.get("source_batch_manifest_digest")
               for row in metadata):
            raise BatchError("partial-continuation-source-manifest-drift")
        return read_batch_input(jobs, metadata, source_route=route,
            group=str(partial["source_group_id"]), complete=True,
            node_ids={node["id"] for node in nodes})
    except (DispatchContractError, RecoveryHistoryError, KeyError) as exc:
        raise BatchError("partial-continuation-source-manifest-invalid", str(exc)) from exc


def producer_manifest_matches_generation(manifest, route, nodes, parent_attempt, generation):
    """Whether a sealed plan batch's member identities belong to this revision."""
    members = manifest.get("members") if isinstance(manifest, dict) else None
    if not isinstance(members, list) or len(members) != len(nodes):
        return False
    by_id = {str(node.get("id")): node for node in nodes}
    if {str(member.get("route_node")) for member in members if isinstance(member, dict)} != set(by_id):
        return False
    for member in members:
        if not isinstance(member, dict):
            return False
        node_id = str(member.get("route_node"))
        try:
            expected = stable_attempt_id(
                route, by_id[node_id], "", "", parent_attempt,
                str(member["harness"]), int(member["fallback_ordinal"]),
                producer_generation=generation,
            )
        except (KeyError, TypeError, ValueError, BatchError):
            return False
        if str(member.get("attempt_id")) != expected:
            return False
    return True


def producer_prior_attempt_ids(jobs, route, nodes, group, parent_attempt, generation,
                               current_attempt_ids=None):
    """Prove earlier producer manifests before excluding their rows from replay."""
    if not parent_attempt or not jobs.is_file():
        return frozenset()
    rows_by_manifest = {}
    node_ids = {str(node["id"]) for node in nodes}
    for line in jobs.read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = parse_registry_metadata(fields[5])
        if (metadata.get("route_id") == route.get("route_id")
                and metadata.get("batch_group") == group
                and metadata.get("parent_attempt_id") == parent_attempt
                and metadata.get("batch_manifest_sha256")
                and str(metadata.get("route_node")) in node_ids):
            rows_by_manifest.setdefault(metadata["batch_manifest_sha256"], []).append(metadata)
    if not rows_by_manifest:
        return frozenset()
    from recovery_history import RecoveryHistoryError, read_batch_input
    prior = set()
    current_ids = set((current_attempt_ids or {}).values())
    for rows in rows_by_manifest.values():
        try:
            payload = read_batch_input(jobs, rows, source_route=route, group=group,
                                       node_ids=node_ids)
        except RecoveryHistoryError as exc:
            raise BatchError(exc.reason, exc.detail) from exc
        manifest, _digest, _leg_digests = verify_manifest(payload["manifest"])
        member_ids = {str(member.get("attempt_id")) for member in manifest.get("members", [])}
        current_match = bool(current_ids) and len(current_ids) == len(nodes) and member_ids == current_ids
        generation_match = producer_manifest_matches_generation(
            manifest, route, nodes, parent_attempt, generation,
        )
        if not (current_match or generation_match):
            prior.update(member_ids)
    return frozenset(prior)


def _refuse_unfinished_prior_producer_generation(present, *, group):
    """Do not strand live, unknown, or unsettled members when a revision advances."""
    if not present:
        raise BatchError("replacement-batch-source-drift", f"unfinished prior producer generation:{group}")
    for fields, metadata in present:
        attempt_id = str(metadata.get("attempt_id") or "")
        if fields[1] in {"open", "running"}:
            quiescence = attempt_process_quiescence(
                metadata, terminal_receipt=metadata.get("terminal_event") is not None,
            )
            if quiescence.state == "live":
                raise BatchError("prior-attempt-still-live", f"attempt={attempt_id}:{quiescence.reason}")
            if quiescence.state == "unverifiable":
                raise BatchError("prior-attempt-unverifiable", f"attempt={attempt_id}:{quiescence.reason}")
            raise BatchError("round-unsettled", f"attempt={attempt_id}:open producer generation")
        if fields[1] != "done" or metadata.get("note") != "completed-marker":
            raise BatchError("round-unsettled", f"attempt={attempt_id}:prior producer generation")
    raise BatchError("replacement-batch-source-drift", f"incomplete prior producer generation:{group}")


def prior_batch_input(jobs: Path, route: dict, nodes: list[dict], group: str,
                      parent_attempt: str, prompt: str, *, prior_attempt_ids=frozenset(),
                      producer_managed=False, producer_generation=None,
                      current_attempt_ids=None):
    """Reuse a previously sealed launch input before applying current ranking.

    One exact registered member plus its verified immutable input proves the
    whole original allocation. Final per-row checks still run before launch.
    A pre-SD-157 registry proves the whole original manifest from its N rows.
    The shared round admission names historical attempts already consumed by
    this next round; their bindings remain stored but cannot bind its input.
    """
    if not parent_attempt or not jobs.exists():
        return None
    from recovery_history import RecoveryHistoryError, read_batch_input
    candidates = []
    candidate_rows = {}
    for line in jobs.read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        meta = parse_registry_metadata(fields[5])
        if (meta.get("route_id") == route["route_id"]
                and meta.get("batch_group") == group
                and meta.get("parent_attempt_id") == parent_attempt
                and meta.get("attempt_id") not in prior_attempt_ids
                and meta.get("batch_manifest_sha256")):
            digest = meta["batch_manifest_sha256"]
            candidate_rows.setdefault(digest, []).append(meta)
    if not candidate_rows:
        return None
    try:
        selected = []
        node_ids = {str(node["id"]) for node in nodes}
        current_ids = set((current_attempt_ids or {}).values())
        for digest, rows in candidate_rows.items():
            payload = read_batch_input(jobs, rows, source_route=route, group=group,
                                       node_ids=node_ids)
            if producer_managed:
                manifest = payload.get("manifest") or {}
                member_ids = {str(member.get("attempt_id")) for member in manifest.get("members", [])}
                current_match = bool(current_ids) and member_ids == current_ids and len(current_ids) == len(nodes)
                generation_match = producer_manifest_matches_generation(
                    manifest, route, nodes, parent_attempt, producer_generation,
                )
                if not (current_match or generation_match):
                    continue
            selected.append((digest, rows))
        if not selected:
            return None
        if len(selected) != 1:
            raise BatchError("batch-prior-binding-ambiguous", group)
        _digest, rows = selected[0]
        return read_batch_input(jobs, rows, source_route=route, group=group,
                                prompt=prompt, node_ids=node_ids)
    except RecoveryHistoryError as exc:
        raise BatchError(exc.reason, exc.detail) from exc
    except DispatchContractError as exc:
        raise BatchError("batch-prior-binding-invalid", str(exc)) from exc


def unfinished_batch_input(jobs, route, nodes, group, parent_attempt, prompt, admissions, *, route_file,
                           producer_managed=False, producer_generation=None,
                           current_attempt_ids=None, finished=None):
    """Restore sealed unfinished membership before selecting a fresh round.

    Registered members use the historical input reader. With no registered
    member, the sealed input must match every admission-selected stable id.
    Current row/process validation and admission of missing legs still follow.
    `finished` names the kept legs' attempts (node to attempt id): one may sit in
    this batch from an earlier one, where its row stays bound.
    """
    finished = finished or {}
    from recovery_history import INPUT_SCHEMA, RecoveryHistoryError, _read, read_batch_input
    if (not admissions and not producer_managed) or not parent_attempt or not jobs.exists():
        return None
    rows = []
    for line in jobs.read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) == 6:
            rows.append((fields, parse_registry_metadata(fields[5])))
    by_id = {meta.get("attempt_id"): (fields, meta) for fields, meta in rows}
    directory = jobs.resolve().parent / "automatic-replacements" / "batch-inputs"
    candidates = []
    for path in sorted(directory.glob("*.json")):
        try:
            payload = _read(path)
            if not payload or payload.get("route_id") != route["route_id"]:
                continue
            raw = payload.get("manifest", {})
            if not isinstance(raw, dict):
                raise BatchError("batch-prior-binding-invalid", "manifest shape")
            if (raw.get("parent_attempt_id") != parent_attempt
                    or (raw.get("parallel_group") or raw.get("replica_group")) != group):
                continue
            manifest, digest, _ = verify_manifest(raw)
            if {m["route_node"] for m in manifest["members"]} != {n["id"] for n in nodes}:
                raise BatchError("replacement-batch-source-drift", "node census")
            members = manifest["members"]
            present = [by_id[m["attempt_id"]] for m in members if m["attempt_id"] in by_id]
            if producer_managed:
                fully_settled = (len(present) == len(members) and all(
                    fields[1] == "done" and meta.get("note") == "completed-marker"
                    for fields, meta in present))
                if fully_settled:
                    continue
            elif len(present) == len(members) and not any(
                    fields[1] == "open" and meta.get("launch_claimed") == "0"
                    for fields, meta in present):
                continue

            producer_generation_match = False
            producer_current_match = False
            if producer_managed:
                producer_generation_match = producer_manifest_matches_generation(
                    manifest, route, nodes, parent_attempt, producer_generation,
                )
                current_ids = set((current_attempt_ids or {}).values())
                member_ids = {str(member.get("attempt_id")) for member in members}
                producer_current_match = bool(current_ids) and len(current_ids) == len(nodes) and member_ids == current_ids
                if not (producer_generation_match or producer_current_match):
                    _refuse_unfinished_prior_producer_generation(present, group=group)
            # The common logical census selects history, including replacement
            # originals. A sealed file cannot revive a superseded physical id.
            eligible = producer_generation_match or producer_current_match
            if not producer_managed:
                eligible = True
                for member in members:
                    if finished.get(member["route_node"]) == member["attempt_id"]:
                        continue
                    admission = admissions.get(member["route_node"])
                    if admission is None:
                        eligible = False
                        break
                    aid = member["attempt_id"]
                    if aid in by_id:
                        if aid not in admission.current_attempt_ids:
                            eligible = False
                            break
                    else:
                        node = next(n for n in nodes if n["id"] == member["route_node"])
                        expected = stable_attempt_id(route, node, "", "", parent_attempt,
                            member["harness"], member["fallback_ordinal"],
                            review_round=admission.budget.next_round)
                        if aid != expected:
                            eligible = False
                            break
            if not eligible:
                continue
            options = payload.get("options", {})
            if not isinstance(options, dict):
                raise BatchError("replacement-batch-source-drift", "options shape")
            if (payload.get("schema") != INPUT_SCHEMA
                    or not same_registry(payload.get("jobs"), jobs)
                    or payload.get("route_hash") != route["route_hash"]
                    or manifest["route_id"] != route["route_id"]
                    or payload.get("manifest_digest") != digest
                    or path.stem != digest.split(":")[1]
                    or options.get("parallel_group") != group
                    or options.get("route") != str(route_file.resolve())
                    or options.get("parent") != os.environ.get("AGENT_DISPATCH_SELF_SLUG")
                    or options.get("prompt_text") != prompt
                    or any(m["assignment_sha256"] != "sha256:" + hashlib.sha256(
                        prompt.encode("utf-8")).hexdigest() for m in members
                        if finished.get(m["route_node"]) != m["attempt_id"])):
                raise BatchError("replacement-batch-source-drift")
            own = [meta for _, meta in present if meta.get("batch_manifest_sha256") == digest
                   or finished.get(meta.get("route_node")) != meta.get("attempt_id")]
            if own:
                payload = read_batch_input(jobs, own, source_route=route, group=group, prompt=prompt,
                                           node_ids={n["id"] for n in nodes})
            candidates.append(payload)
        except RecoveryHistoryError as exc:
            raise BatchError(exc.reason, exc.detail) from exc
        except (ReplicaBatchContractError, TypeError, KeyError) as exc:
            raise BatchError("batch-prior-binding-invalid", str(exc)) from exc
    if len(candidates) > 1:
        raise BatchError("batch-prior-binding-ambiguous", group)
    return candidates[0] if candidates else None


def _changed_input_peer_refusal(jobs: Path, route: dict, route_file, detail: str):
    """The existing integrity refusal for a peer whose reviewed input changed without a revision.

    `detail` is `continuation-source-node-unverified:<peer>:review-input-content-changed`. The
    refusal and its `revise` guidance are the ones the ordinary dependency gate raises
    (`dispatch_contract_gates._review_input_revision_action`); None when that guidance cannot
    be built, so the caller keeps the ordinary round path.
    """
    peer = detail.split(":")[1] if detail.count(":") >= 2 else ""
    node = next((row for row in route.get("nodes", []) if row.get("id") == peer), None)
    if node is None:
        return None
    try:
        import dispatch_contract_gates
        marker_path = ROUTE_MODULE.completion_dir(route["route_id"], jobs=jobs) / f"{peer}.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        action = dispatch_contract_gates._review_input_revision_action(
            route_file, node, marker, marker_path)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not action:
        return None
    error = BatchError("completion-marker-integrity-broken",
                       f"{peer}:integrity-broken:review-input-content-changed")
    error.next_action = action
    return error


def _changed_artifact_files_refusal(jobs: Path, route: dict, route_file, node: dict, marker_path: Path):
    """Name the files that changed in a finished review's input folders, and what to do about them.

    Compares the file list sealed for the passed attempt with the one observed now. None for
    another kind of review, or when the lists match or cannot be read.
    """
    from review_source_subject import observe_artifact_files_for_diagnostics, read_binding_record
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        if not str(marker["source_subject"].get("family", "")).startswith("artifact-review:"):
            return None
        sealed = read_binding_record(jobs, str(marker["attempt_id"]), route_id=route["route_id"],
                                     route_hash=route["route_hash"], node_id=node["id"])
        current = observe_artifact_files_for_diagnostics(route, node)
        if sealed is None or current is None:
            return None
        before = {row["path"]: row for row in sealed["manifest"]}
        after = {row["path"]: row for row in current["manifest"]}
        producers = current["provenance"]["producer_nodes"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    changes = {"added": sorted(after.keys() - before.keys()),
               "changed": sorted(path for path in after.keys() & before.keys() if after[path] != before[path]),
               "removed": sorted(before.keys() - after.keys())}
    if not any(changes.values()):
        return None
    listed = ";".join(f"{kind}={','.join(paths[:10])}" + (f",+{len(paths) - 10} more" if len(paths) > 10 else "")
                      for kind, paths in changes.items() if paths)
    error = BatchError("completion-review-source-stale", f"{node['id']}:{listed}")
    error.next_action = (
        "if these files are not part of the reviewed work, move added files out of the reviewed folders "
        "(restore changed or removed ones) and rerun this same command: it reuses the passed review. "
        "If the change is intended, " + _artifact_revision_step(
            jobs, route, route_file, producers, [path for paths in changes.values() for path in paths]))
    return error


def _artifact_revision_step(jobs: Path, route: dict, route_file, producers: list[str], paths: list[str]) -> str:
    """The `revise` command that opens a new review after an intended change of `paths`.

    It names the most upstream stage that writes one of them, because its revision also supersedes
    the later stages. `revise` accepts only evidence whose digest differs from the recorded one, so
    this is the recorded evidence if that changed, else the written folder or file.
    """
    import shlex
    import artifact_producer
    from dispatch_contract import evidence_digest
    nodes = {str(item.get("id")): item for item in route.get("nodes", [])}
    writers = []
    for producer in producers:
        written = {}
        for scope in nodes.get(producer, {}).get("write_scope") or ():
            scope = scope.removeprefix("artifacts/")
            for path in paths:
                if scope.endswith("/**") and path.startswith(scope[:-2]):
                    written[scope[:-3]] = None
                elif path == scope:
                    written[path] = None
        if written:
            writers.append((producer, list(written)))

    def depth(node_id):
        return max((1 + depth(parent) for parent in nodes.get(node_id, {}).get("depends_on") or ()), default=0)

    for producer, written in sorted(writers, key=lambda item: depth(item[0])):
        marker_path = ROUTE_MODULE.completion_dir(route["route_id"], jobs=jobs) / f"{producer}.json"
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            if marker.get("state") == "superseded-by-upstream-revision":
                return (f"stage {producer}, which writes them, has a superseded completion: run that stage "
                        "again, then rerun this same command")
            if gate_currency(route, nodes[producer], marker_path, marker, allow_source_transition=True,
                             jobs=jobs).state not in ("current", "revised-unrecorded"):
                continue
            root = Path(route["artifact_root"])
            cycle = artifact_producer.route_cycle_for(root, route)
            output = artifact_producer.cycle_dir(
                root, str(cycle["campaign_id"]), str(cycle["cycle_id"]), cycle) / "artifacts"
            recorded = marker["evidence"]
            evidence = next(path for path in (Path(recorded["path"]), *(output / name for name in written))
                            if path.exists() and evidence_digest(path) != recorded["sha256"])
        except (OSError, ValueError, KeyError, TypeError, StopIteration, artifact_producer.ProducerError):
            continue
        command = [
            "revise", "--route", str(Path(route_file).resolve()), "--node", producer,
            "--evidence", str(evidence), "--basis", "owner-correction",
            "--reason", "reviewed files changed after the review passed",
            "--author-attempt-id", os.environ.get("AGENT_DISPATCH_ATTEMPT_ID") or "<your-attempt-id>",
        ]
        utility = worker_utility(os.environ.get("AGENT_HOME") or ROOT, "capability-route.py")
        return f"run `{utility} {shlex.join(command)}`, then rerun this same command: it opens a new review"
    return ("no `revise` applies (no stage of this route has a current completion for these files): "
            "report this to the parent")


def _changed_input_finished_refusal(jobs: Path, route: dict, route_file, results: list[dict]):
    """The same refusal when every leg finished, so there is no gap for the partial path to see.

    A finished leg is replayed by its exact attempt. When the only thing wrong with the failed
    replays is that the reviewed input changed after the PASS without a revision, the same command
    can never settle it, so it ends as the partial path does. A review of artifact folders names
    the changed files instead. None keeps the ordinary receipt.
    """
    failed = [row for row in results if row.get("launch_state") == "failed"]
    if any(row.get("reason") != "existing-completed-attempt-completion-marker-not-current"
           for row in failed):
        return None
    for row in failed:
        node = next((item for item in route.get("nodes", []) if item.get("id") == row.get("node")), None)
        if node is None:
            continue
        marker_path = ROUTE_MODULE.completion_dir(route["route_id"], jobs=jobs) / f"{row['node']}.json"
        reason = gate_currency(route, node, marker_path, jobs=jobs).reason
        refusal = None
        if reason == "review-input-content-changed":
            refusal = _changed_input_peer_refusal(
                jobs, route, route_file,
                f"continuation-source-node-unverified:{row['node']}:review-input-content-changed")
        elif reason == "completion-review-source-stale":
            refusal = _changed_artifact_files_refusal(jobs, route, route_file, node, marker_path)
        if refusal is not None:
            return refusal
    return None


def discover_unstarted_partial_group(jobs: Path, route: dict, nodes: list[dict], group: str,
                                     route_file=None):
    """Find one sealed group with exactly one member that ended without a result
    (`batch_gap_death`) and every other member PASS."""
    directory = jobs.resolve().parent / "automatic-replacements" / "batch-inputs"
    if not directory.is_dir():
        return None, None
    by_id, ordered = {}, []
    for line in jobs.read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split("\t")
        if len(fields) == 6:
            metadata = parse_registry_metadata(fields[5])
            by_id.setdefault(metadata.get("attempt_id"), []).append((fields, metadata))
            ordered.append((fields, metadata))
    matches = []
    for path in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            manifest, digest, leg_digests = verify_manifest(payload["manifest"])
        except (OSError, ValueError, KeyError, TypeError, ReplicaBatchContractError):
            continue
        if (manifest.get("route_id") != route.get("route_id")
                or (manifest.get("parallel_group") or manifest.get("replica_group")) != group
                or {str(row.get("route_node")) for row in manifest.get("members", [])}
                    != {str(node.get("id")) for node in nodes}):
            continue
        no_starts = []
        valid = True
        peer_unsettled = False
        for member in manifest["members"]:
            rows = by_id.get(str(member.get("attempt_id")), [])
            if len(rows) != 1:
                valid = False
                break
            fields, metadata = rows[0]
            expected = (metadata.get("route_id") == route.get("route_id")
                and metadata.get("route_node") == member.get("route_node")
                and metadata.get("batch_group") == group
                and metadata.get("batch_manifest_sha256") == digest
                and metadata.get("batch_leg_sha256") == leg_digests.get(str(member.get("attempt_id"))))
            if not expected:
                valid = False
                break
            kind = (batch_gap_death(fields) if fields[1] in {"done", "cancelled", "killed"}
                    and metadata.get("note") != "completed-marker" else "")
            if kind in GAP_DEATHS or kind in {"live", "unverifiable"}:
                no_starts.append((member, kind))
            elif fields[1] not in {"done", "cancelled", "killed"} or metadata.get("note") != "completed-marker":
                # A live or explicitly unsettled sibling must not make this
                # look like a fresh group. Preserve the single-gap continuation
                # and let the caller retry this exact command after settlement.
                if (member.get("route_node") != manifest.get("gap_leg_id")
                        and (fields[1] in {"open", "running", "draining"}
                             or metadata.get("terminal_conflict") == "1"
                             or metadata.get("note", "").startswith("terminal-observation-"))):
                    peer_unsettled = True
                else:
                    valid = False
                    break
        if not valid or len(no_starts) != 1:
            continue
        gap = next(node for node in nodes if str(node["id"]) == str(no_starts[0][0]["route_node"]))
        if DISPATCH_NODE.REVIEW_ROUND_CAP.current_completion(route, gap, jobs, owner=True):
            continue  # the owner completed this leg itself: no gap is left
        if peer_unsettled:
            error = BatchError("partial-continuation-peer-unsettled",
                               f"group={group}:peer terminal state is not settled")
            error.next_action = "same-command"
            error.retry_when = PEER_RETRY_WHEN
            raise error
        member, kind = no_starts[0]
        later = [(fields, metadata) for fields, metadata in ordered[next(
            index for index, (_fields, metadata) in enumerate(ordered)
            if metadata.get("attempt_id") == member["attempt_id"]) + 1:]
            if metadata.get("route_id") == route.get("route_id")
            and metadata.get("route_node") == member.get("route_node")]
        if any(fields[1] in {"done", "cancelled", "killed"} and not batch_gap_death(fields, observe=False)
               for fields, _metadata in later):
            continue  # a later attempt of this node ended with a result: the ordinary round path owns it
        if kind in {"live", "unverifiable"}:
            raise gap_wait_error(kind, f"{member['route_node']}:{member['attempt_id']}")
        try:
            partial = ROUTE_MODULE.partial_group_continuation(
                route, source_group_id=group, source_batch_manifest=manifest,
                failed_source_attempt_id=str(member["attempt_id"]),
                gap_leg_id=str(member["route_node"]))
        except ValueError as exc:
            detail = str(exc)
            if detail.endswith(":review-input-content-changed"):
                # The reviewed input changed after the peer's PASS and no revision recorded it:
                # waiting for the same command never settles that. It ends in the existing
                # integrity refusal with its `revise` guidance (a revision then opens both legs
                # on the new input); without that guidance it takes the ordinary round path.
                refusal = _changed_input_peer_refusal(jobs, route, route_file, detail)
                if refusal is not None:
                    raise refusal
                continue
            if detail.startswith("partial-continuation-peer-superseded"):
                # A revision superseded the peer's PASS: it is finished, not a peer to reuse.
                # This group is not a partial-continuation source, and the ordinary round path
                # opens both legs on the current input.
                continue
            if ("continuation-source-node-unverified" in detail
                    or "continuation-source-verdict-not-pass" in detail):
                error = BatchError("partial-continuation-peer-unsettled", detail[:512])
                error.next_action = "same-command"
                error.retry_when = PEER_RETRY_WHEN
                raise error
            continue
        except (KeyError, TypeError):
            continue
        chain = partial_gap_lineage(jobs, partial, observe=False)
        known = {*chain["prior_successors"], str((chain["seal"] or {}).get("replacement_attempt_id", ""))}
        if any(fields[1] not in {"done", "cancelled", "killed"} and metadata.get("attempt_id") not in known
               for fields, metadata in later):
            continue  # another attempt of this node is open: this group's gap is not the node's work
        continuation_id = "cont-" + hashlib.sha256(
            json.dumps(partial, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]
        partial["continuation_id"] = continuation_id
        continuation = {"continuation_contract_version": 1,
            "source_route_id": route["route_id"], "source_route_hash": route["route_hash"],
            "continuation_id": continuation_id, "partial_group_continuation": partial}
        matches.append((continuation, partial))
    if len(matches) > 1:
        raise BatchError("partial-continuation-source-ambiguous", group)
    return matches[0] if matches else (None, None)


def prior_batch_assignments(payload: dict, route: dict, nodes: list[dict], parent_identity: dict):
    members = {m["route_node"]: m for m in payload["manifest"]["members"]}
    assignments = []
    for node in nodes:
        member = members[node["id"]]
        selected = DISPATCH_NODE.resolve_checked_tuple(
            route, node, member["harness"], parent_identity=parent_identity)
        if (selected.fallback_hop != member["fallback_hop"]
                or selected.ordinal != member["fallback_ordinal"]):
            raise BatchError("batch-prior-binding-drift", str(node["id"]))
        assignments.append((node, member["harness"], selected.fallback_hop, selected.ordinal))
    return assignments


def parallel_nodes(route: dict[str, object], group: str) -> list[dict[str, object]]:
    nodes = [
        node
        for node in route.get("nodes", [])
        if isinstance(node, dict)
        and (node.get("parallel_group") or node.get("replica_group")) == group
    ]
    if not 2 <= len(nodes) <= 4:
        raise BatchError("parallel-group-cardinality", f"group={group} count={len(nodes)}")
    if any("parallel_leg_index" in node for node in nodes):
        nodes.sort(key=lambda node: int(node.get("parallel_leg_index", -1)))
        if [node.get("parallel_leg_index") for node in nodes] != list(range(len(nodes))):
            raise BatchError("parallel-group-leg-index-invalid", group)
        if any(node.get("parallel_leg_count") != len(nodes) for node in nodes):
            raise BatchError("parallel-group-width-mismatch", group)
    if any(node.get("dispatch_depth") != 2 for node in nodes):
        raise BatchError("parallel-group-depth-invalid", group)
    dependencies = {tuple(node.get("depends_on", [])) for node in nodes}
    if len(dependencies) != 1:
        raise BatchError("parallel-group-dependency-mismatch", group)
    perspectives = [node.get("perspective") for node in nodes]
    if (any(not isinstance(value, str) or not value.strip() for value in perspectives)
            or len({value.strip() for value in perspectives}) != len(nodes)):
        raise BatchError("parallel-group-perspective-duplicate", group)
    summaries = [
        row for row in route.get("parallel_groups", [])
        if isinstance(row, dict) and row.get("id") == group
    ]
    if summaries:
        summary = summaries[0]
        if (len(summaries) != 1 or summary.get("width") != len(nodes)
                or summary.get("members") != [node.get("id") for node in nodes]):
            raise BatchError("parallel-group-summary-mismatch", group)
    return nodes


def pending_round_admission_nodes(nodes: list[dict], reusable_peers: dict[str, dict]) -> list[dict]:
    """Only group members without a proven current completion owe admission."""
    return [node for node in nodes if str(node.get("id")) not in reusable_peers]


# One-window import compatibility. New callers and CLI diagnostics use parallel_nodes.
replica_nodes = parallel_nodes


def _exclusion_codes(exclusions: dict[str, set[str]], *, exclude: set[str] = frozenset()) -> str:
    """Render every reason for every excluded adapter, deterministically.

    `next(iter(set_of_str))` picks by string hash, which CPython randomises
    per process; it also silently drops every reason but one when an adapter
    carries more than one. Sort both levels instead so the same inputs always
    render the same string, and no reason is discarded.
    """
    return ";".join(
        f"{adapter}=" + "+".join(EXCLUSION_CODES.get(reason, reason) for reason in sorted(reasons))
        for adapter, reasons in sorted(exclusions.items())
        if adapter not in exclude
    )


def _persist_degradation(
    agent_home: Path,
    route: dict[str, object],
    *,
    route_node: str | None,
    reason: str,
    detail: str,
    **tier_fields: str,
) -> None:
    record_degradation(
        route_id=route.get("route_id"), route_node=route_node,
        route_hash=route.get("route_hash"), dispatch_depth=2,
        fallback_hop=None, execution_surface="registered-headless",
        writer="dispatch-batch.py", kind="degradation",
        agent_home=agent_home,
        reason=reason, detail=detail[:512], **tier_fields,
    )


def _persist_leg_allocations(
    agent_home: Path,
    route: dict[str, object],
    diagnostics: dict[str, object],
    results: list[dict[str, object]],
    *,
    action: str | None = None,
) -> str | None:
    """One allocation receipt per realized leg (2026-08-29).

    Records the sealed policy, the capacity/counts the placement score saw,
    and the family the config preferred beside the family each leg actually
    landed on. Same realization gate as `_persist_launched_degradation`: only a
    started leg leaves evidence, and a ledger failure never changes the batch.
    """
    units = {
        str(node.get("id")): node.get("unit")
        for node in route.get("nodes", [])
        if isinstance(node, dict)
    }
    paths = []
    for leg in results:
        if leg.get("launch_state") != "started":
            continue
        selection = (diagnostics.get("allocation_by_node") or {}).get(str(leg.get("node")))
        if selection is None:
            selection = diagnostics.get("allocation") or {}
        # A leg records what settled that leg alone (a pin, its only candidate, the closure
        # check, the stage's set harness), on the harness it was given; any other leg, none.
        reason = (diagnostics.get("allocation_reason_by_node") or {}).get(str(leg.get("node")))
        harness = leg.get("adapter") or leg.get("harness")
        if not isinstance(reason, dict) or (reason.get("facts") or {}).get("chosen") != harness:
            reason = None
        receipt = record_allocation_receipt(
            route_id=route.get("route_id"), route_node=leg.get("node"),
            route_hash=route.get("route_hash"), dispatch_depth=2,
            writer="dispatch-batch.py", action=action,
            attempt_id=leg.get("attempt_id"),
            unit=units.get(str(leg.get("node"))),
            child_harness=leg.get("adapter") or leg.get("harness"),
            fallback_hop=leg.get("hop"),
            allocation=selection.get("policy"),
            preferred=selection.get("preferred"),
            counts=selection.get("counts"),
            capacity=diagnostics.get("capacity"),
            sole_gate=diagnostics.get("sole_gate"),
            parallel_group=leg.get("parallel_group"),
            parallel_leg_index=leg.get("parallel_leg_index"),
            parallel_leg_count=leg.get("parallel_leg_count") or len(results),
            field=route.get("field"),
            agent_home=agent_home,
            reason=reason,
        )
        if receipt:
            paths.append(receipt["path"])
    return paths[-1] if paths else None


def _persist_launched_degradation(
    agent_home: Path,
    route: dict[str, object],
    diagnostics: dict[str, object],
    results: list[dict[str, object]],
) -> None:
    """Persist one group degradation only after a validated new child start.

    `--start` is an intent, not launch evidence: parent validation, completion
    gates, governor admission, duplicate checks, or wrapper startup may still
    stop the batch. The ledger records realized dispatch outcomes, so retries
    that resolve entirely to existing attempts and prelaunch failures must not
    add rows either.
    """
    reason = diagnostics.get("degradation_cause")
    if not reason or not any(row.get("launch_state") == "started" for row in results):
        return
    _persist_degradation(
        agent_home,
        route,
        route_node=None,
        reason=str(reason),
        detail=str(diagnostics.get("degradation_detail", "")),
        **_group_tier_fields(results),
    )


def _persist_sole_gate_degradation(
    agent_home: Path,
    route: dict[str, object],
    diagnostics: dict[str, object],
    results: list[dict[str, object]],
) -> None:
    """Persist one sole-gate degradation after a validated new child start.

    Mirrors `_persist_launched_degradation`'s realization gate: the ledger only
    records a dispatched outcome, so retries resolving to existing attempts or
    prelaunch failures must not add a row. `leg_class` and `sole_gate` ride the
    record so SD-100 typed reasons keep their distinguishing fields (D7).
    """
    if diagnostics.get("sole_gate") != "degraded":
        return
    if not any(row.get("launch_state") == "started" for row in results):
        return
    record_degradation(
        route_id=route.get("route_id"), route_node=None,
        route_hash=route.get("route_hash"), dispatch_depth=2,
        fallback_hop=None, execution_surface="registered-headless",
        writer="dispatch-batch.py", kind="degradation",
        agent_home=agent_home,
        reason="sole-gate-non-peer-harness",
        detail=(
            "no hard-eligible quality-peer family; group proceeded with "
            "gate authority off the quality-peer set"
        )[:512],
        sole_gate="degraded",
        **_group_tier_fields(results),
    )


def _policy_by_profile(route, nodes):
    """Collect sealed per-profile harness policies for the quality-peer derivation.

    The owner policy (always deep for standard+ routes) plus every realized
    node's own `harness_policy` keyed by its model_profile. Returns an empty
    dict when no config-derived policy is present, which the caller treats as
    not-applicable (D8-①).
    """
    by_profile: dict[str, object] = {}
    owner = route.get("owner_harness_policy")
    if isinstance(owner, dict):
        by_profile.setdefault("deep", owner)
    for node in nodes:
        policy = node.get("harness_policy")
        profile = node.get("model_profile")
        if isinstance(policy, dict) and isinstance(profile, str) and profile:
            by_profile.setdefault(profile, policy)
    return by_profile


def _sibling_pair_proposals(assignments, *, route=None, source_root=ROOT, jobs=None):
    """Suggest one declared-profile turn for a same-harness, width-two pair."""
    if len(assignments) != 2:
        return {}, {"reason": "out-of-scope"}
    (left, left_adapter, _, _), (right, right_adapter, _, _) = assignments
    if left_adapter != right_adapter:
        return {}, {"reason": "distinct-harness"}
    worker_pins = [selection_pin(route, worker_type=node_pin_worker_type(node)) for node in (left, right)]
    if any(isinstance(pin, dict) and pin.get("model") for pin in worker_pins):
        return {}, {"reason": "explicit-model"}
    try:
        from model_config import resolve_config
        from model_profile import pair_model_rotation, resolve_profile_values
        config, _ = resolve_config(left_adapter, source_root=source_root)
        own = [resolve_profile_values(left_adapter, config, str(node.get("model_profile")))
               for node in (left, right)]
    except (ImportError, ValueError, OSError) as exc:
        return {}, {"reason": "unverified-kept-sealed", "detail": str(exc)[:160]}
    if own[0]["model"] != own[1]["model"]:
        return {}, {"reason": "distinct", "model": "-"}
    order = {name: index for index, name in enumerate(("top", "deep", "balanced-deep", "balanced", "light"))}
    rotate_index = max(range(2), key=lambda i: (
        order.get(str((left, right)[i].get("model_profile")), -1),
        int((left, right)[i].get("parallel_leg_index", i))))
    node = (left, right)[rotate_index]
    try:
        candidate = pair_model_rotation(
            left_adapter, config, str(node.get("model_profile")), own[1 - rotate_index]["model"])
    except ValueError as exc:
        return {}, {"reason": "unverified-kept-sealed", "detail": str(exc)[:160]}
    if candidate is None:
        return {}, {"reason": "unavailable", "sealed_profile": str(node.get("model_profile"))}
    from dispatch_capacity_evidence import usage_states
    states = usage_states(jobs, profile=candidate["profile"],
                          models={left_adapter: candidate["model"]}, recheck=False) if jobs else {}
    state = states.get(left_adapter, "unknown")
    if str(state).startswith("limited("):
        return {}, {"reason": "target-limited", "profile": candidate["profile"]}
    return {str(node["id"]): candidate["profile"]}, {
        "reason": "proposed", "node": str(node["id"]),
        "sealed_profile": str(node.get("model_profile")),
        "profile": candidate["profile"], "sibling_model": own[1 - rotate_index]["model"],
    }


def _pair_model_proposals(assignments, *, route=None, source_root=ROOT, jobs=None):
    """Suggest the declared-profile turns for a width-two pair.

    A pair with no review leg on a known producer keeps the sibling rule exactly
    (`_sibling_pair_proposals`). A review pair follows `model_profile.review_rotation_plan`,
    which the launcher re-derives (`prepare_pair_model_rotation`): no leg judges with its
    producer's model when another model of its harness is free, a person-selected `top`
    keeps its tier, and a turn whose model is out of usage is left out."""
    if len(assignments) != 2:
        return {}, {"reason": "out-of-scope"}
    from model_profile import review_producer_models
    producers = [review_producer_models(route, node, jobs) if jobs else [] for node, *_ in assignments]
    if not any(producers):
        return _sibling_pair_proposals(assignments, route=route, source_root=source_root, jobs=jobs)
    worker_pins = [selection_pin(route, worker_type=node_pin_worker_type(node)) for node, *_ in assignments]
    if any(isinstance(pin, dict) and pin.get("model") for pin in worker_pins):
        return {}, {"reason": "explicit-model"}
    legs = [{"id": str(node["id"]), "harness": adapter, "profile": str(node.get("model_profile")),
             "index": int(node.get("parallel_leg_index", index)), "producers": producers[index]}
            for index, (node, adapter, _hop, _ordinal) in enumerate(assignments)]
    try:
        from model_config import resolve_config
        from model_profile import review_rotation_plan
        configs: dict[str, dict] = {}

        def config_for(adapter):
            if adapter not in configs:
                configs[adapter] = resolve_config(adapter, source_root=source_root)[0]
            return configs[adapter]

        plan = review_rotation_plan(legs, config_for=config_for)
    except (ImportError, ValueError, OSError) as exc:
        return {}, {"reason": "unverified-kept-sealed", "detail": str(exc)[:160]}
    from dispatch_capacity_evidence import usage_states
    proposals, legs_seen = {}, {}
    for leg in legs:
        entry = plan[leg["id"]]
        candidate = entry["candidate"]
        legs_seen[leg["id"]] = {"status": entry["status"], "producer_models": list(leg["producers"])}
        if not candidate:
            continue
        state = (usage_states(jobs, profile=candidate["profile"], models={leg["harness"]: candidate["model"]},
                              recheck=False) if jobs else {}).get(leg["harness"], "unknown")
        if str(state).startswith("limited("):
            legs_seen[leg["id"]]["status"] = "target-limited"
            continue
        proposals[leg["id"]] = candidate["profile"]
        legs_seen[leg["id"]]["profile"] = candidate["profile"]
    return proposals, {"reason": "proposed" if proposals else "review-legs-kept", "legs": legs_seen}


def assign_harnesses(
    route: dict[str, object],
    nodes: list[dict[str, object]],
    *,
    allow_degraded: bool,
    parent_identity: dict[str, str] | None = None,
    jobs: Path | None = None,
    recheck: bool = False,
    fixed: dict[str, tuple[str, str, int]] | None = None,
    excluded: dict[str, set[str]] | None = None,
    closure_harnesses: dict[str, str] | None = None,
) -> tuple[list[tuple[dict[str, object], str, str, int]], str, dict[str, object]]:
    """Pick a harness per node. Side-effect free unless `recheck` (a launch that will start),
    which may send the usage gate's Claude probe; never writes the ledger.

    `fixed` keeps a node on its already-realized tuple (a reused successful
    peer: no capacity probe, but it still takes part in the group's quality
    and diversity rules). `excluded` removes harnesses a node's previous
    attempts could not start on. Both default to the ordinary placement.
    `closure_harnesses` names, per leg closing its own blocking review, that
    reviewer's harness: preferred after the usage gate and quality band, never required.

    A caller that realizes a new child launch may persist this function's
    returned diagnostics (`degradation_cause`/`degradation_detail`). Raised
    BatchError fields remain typed failure-receipt evidence, never proof that a
    dispatch happened (see `_persist_launched_degradation`).
    """
    options: list[list[tuple[str, str, int]]] = []
    exclusions: dict[str, set[str]] = {}
    # A usable pin leads the selection order. A top model pin needs its own harness,
    # even when the remaining candidates could run the portable profile.
    pinned_legs: set[int] = set()
    pin_by_leg = {}
    enabled = None
    pool = None  # v1/v2 declared ordering, not an enabled-harness ceiling
    for node in nodes:
        pin = selection_pin(route, worker_type=node_pin_worker_type(node)) or {}
        worker_pin = pin.get("harness")
        choices = []
        # Scoped to this node only, so a later node's failure detail cannot
        # report an earlier (possibly already-succeeded) node's exclusions as
        # its own. `exclusions` keeps accumulating across nodes for the
        # group-level diagnostics/degradation evidence below, which
        # legitimately wants group-wide reasons.
        node_exclusions: dict[str, set[str]] = {}
        if fixed and str(node.get("id")) in fixed:
            options.append([tuple(fixed[str(node.get("id"))])])
            continue
        if enabled is None:
            try:
                config = DISPATCH_NODE.current_launch_defaults()
                enabled = ROUTE_MODULE.DEFAULTS.current_enabled_harnesses(config)
                if config.get("schema_version") in {3, 4}:
                    pool = (route.get("dispatch_allocation") or {}).get("harness_order")
            except DISPATCH_NODE.DispatchNodeError as exc:
                raise BatchError(exc.reason, str(exc.fields)) from exc
        admitted_pin = DISPATCH_NODE.ROUTE_AUTHORITY.harness_admitted(route, worker_pin, node=node)
        if worker_pin and worker_pin not in enabled and not admitted_pin:
            raise BatchError("explicit-adapter-disabled-by-user-policy", worker_pin)
        unstarted = (excluded or {}).get(str(node.get("id")), set())
        from dispatch_capacity_evidence import active_limits
        from model_profile import top_model_pin

        fixed_model = top_model_pin(pin, source_root=ROOT)
        quota_limits = (active_limits(jobs, profile=node.get("model_profile"), recheck=recheck,
                                      **({"models": {worker_pin: pin["model"]}} if fixed_model else {}))
                        if jobs is not None else {})
        node_policy = node.get("harness_policy")
        policy_members = (
            {name for band in ("primary", "relief", "last_resort")
             for name in (node_policy.get(band) or [])}
            if isinstance(node_policy, dict) else None
        )
        for adapter in SUPPORTED_BATCH_HARNESSES:
            if fixed_model and adapter != worker_pin:
                continue
            if ((adapter not in enabled and not (adapter == worker_pin and admitted_pin))
                    or (adapter != worker_pin and isinstance(pool, list) and adapter not in pool)):
                exclusions.setdefault(adapter, set()).add("disabled-by-user-policy")
                node_exclusions.setdefault(adapter, set()).add("disabled-by-user-policy")
                continue
            if policy_members is not None and adapter not in policy_members and adapter != worker_pin:
                # The profile's policy does not use this harness (for example
                # OpenCode is absent from `deep`): it is not a candidate here,
                # not merely ranked last.
                exclusions.setdefault(adapter, set()).add("outside-profile-policy")
                node_exclusions.setdefault(adapter, set()).add("outside-profile-policy")
                continue
            if adapter in unstarted:
                # A gap's harness it died on; a mapping names the dead row's note.
                reason = (unstarted.get(adapter) if isinstance(unstarted, dict) else "") or "launch-never-started"
                exclusions.setdefault(adapter, set()).add(reason)
                node_exclusions.setdefault(adapter, set()).add(reason)
                continue
            if adapter in quota_limits:
                reason = f"quota-until-{quota_limits[adapter]['reset_epoch']}"
                exclusions.setdefault(adapter, set()).add(reason)
                node_exclusions.setdefault(adapter, set()).add(reason)
                continue
            try:
                selection = DISPATCH_NODE.resolve_checked_tuple(
                    route, node, adapter, parent_identity=parent_identity
                )
            except DISPATCH_NODE.DispatchNodeError as exc:
                exclusions.setdefault(adapter, set()).add(exc.reason)
                node_exclusions.setdefault(adapter, set()).add(exc.reason)
                continue
            choices.append((adapter, selection.fallback_hop, selection.ordinal))
        if worker_pin and any(choice[0] == worker_pin for choice in choices):
            choices = [choice for choice in choices if choice[0] == worker_pin]
            pinned_legs.add(len(options))
            pin_by_leg[len(options)] = worker_pin
        if not choices:
            detail = f"node={node.get('id', '-')}"
            codes = _exclusion_codes(node_exclusions)
            if codes:
                detail += f";{codes}"
            raise BatchError(
                "parallel-headless-unavailable", detail,
                degradation_reason="no-usable-harness-family",
                route_node=node.get("id"),
            )
        options.append(choices)

    usable = sorted({adapter for choices in options for adapter, _hop, _ord in choices})

    combinations = list(itertools.product(*options))
    # SD-100 sole-gate authority remains independent of SD-160 placement.
    # A peer leg must use a quality-peer family; a legacy degradation flag
    # never overrides this gate.
    policy_by_profile = _policy_by_profile(route, nodes)
    quality_peer = (
        quality_peer_families(policy_by_profile) if policy_by_profile else None
    )
    sole_gate = "not-applicable" if quality_peer is None else "ok"
    if quality_peer is not None:
        peer_indices = [
            index for index, node in enumerate(nodes)
            if node.get("leg_class") == "peer"
        ]
        if any(index in pinned_legs and pin_by_leg[index] not in quality_peer for index in peer_indices):
            # The user's own pin chose a family outside the quality-peer set: a recorded
            # degradation of the sole gate, never a refusal (the stage fallback does the same).
            sole_gate = "degraded"
        elif peer_indices and not quality_peer:
            # The user's policy defines no quality-peer family (for example an
            # OpenCode-only setup, or a `--profile light` route with no
            # balanced-deep policy). That is a policy shape, not a shortage,
            # so the group proceeds and `sole-gate-non-peer-harness` is
            # recorded. A defined peer set that is merely unavailable keeps
            # the SD-100 refusals below.
            sole_gate = "degraded"
        elif peer_indices:
            gated = [
                rows for rows in combinations
                if any(rows[index][0] in quality_peer for index in peer_indices)
            ]
            if gated:
                combinations = gated
            elif usable and (set(usable) & quality_peer):
                raise BatchError(
                    "parallel-cross-harness-unavailable",
                    "peer-gate:no-peer-leg-on-quality-peer-family",
                    degradation_reason="sole-gate-non-peer-harness",
                )
            else:
                # No hard-eligible quality-peer family can own this gate.
                raise BatchError(
                    "parallel-cross-harness-unavailable",
                    "peer-gate:no-quality-peer-family-hard-eligible",
                    degradation_reason="sole-gate-non-peer-harness",
                )
    # Prefer distinct harnesses for automatically placed width-two groups after
    # usage, quality, and capacity policy; explicit pins keep exact behavior. A review
    # group weighs them only after the usage share (see `score`).
    review_group = bool(nodes) and all(node.get("kind") == "review-worker" for node in nodes)
    independence = "persona"
    degradation_cause = ""
    distinct_reason = None
    if len(nodes) == 2:
        if pinned_legs:
            distinct_reason = "explicit-worker-pin"
        else:
            distinct = [rows for rows in combinations if rows[0][0] != rows[1][0]]
            if not distinct:
                distinct_reason = "single-usable-family" if len(usable) == 1 else "no-distinct-eligible-pair"
                if len(usable) == 1:
                    degradation_cause = "single-usable-family"

    allocation = route.get("dispatch_allocation")
    profiles = [node.get("model_profile") for node in nodes]
    counts = dict.fromkeys(profiles, dict.fromkeys(SUPPORTED_BATCH_HARNESSES, 0))
    declared_order = list(SUPPORTED_BATCH_HARNESSES)
    if (
        jobs is not None
        and isinstance(allocation, dict)
        and allocation.get("strategy") in {ALLOCATION_STRATEGY, "capacity-aware", "balanced"}
    ):
        counts = attempt_counts_for_profiles(jobs, allocation, profiles)
        declared_order = allocation.get("harness_order") or declared_order
    order = {harness: index for index, harness in enumerate(declared_order)}
    capacity = (
        CAPACITY.capacity_scores()
        if isinstance(allocation, dict) and allocation.get("strategy") in {"capacity-aware", "balanced"}
        else {harness: None for harness in SUPPORTED_BATCH_HARNESSES}
    )

    def band_rank(node, harness):
        policy = node.get("harness_policy")
        if not isinstance(policy, dict):
            return 0
        if enabled is not None and not (fixed and str(node.get("id")) in fixed):
            allowed = [h for h in enabled if not isinstance(pool, list) or h in pool]
            policy = ROUTE_MODULE.DEFAULTS.restrict_harness_policy(policy, allowed)
        bands = ["primary", "relief", "last_resort"]
        threshold = policy.get("promote_relief_below", 0)
        primary = [CAPACITY.raw_headroom(capacity, name) for name in policy.get("primary", [])]
        primary = [value for value in primary if value is not None]
        if (
            policy.get("relief")
            and threshold
            and primary
            and len(primary) == len(policy.get("primary", []))
            and max(primary) <= threshold
        ):
            bands = ["relief", "primary", "last_resort"]
        for index, band in enumerate(bands):
            if harness in policy.get(band, []):
                return index
        return len(bands) + 1

    # SD-16 depth affinity, resolved once for the whole search rather than per
    # combination. `balanced` carries the preference inside the shared deficit
    # (a soft target share), so it needs no separate term here and must not get
    # one -- a hard include-preference would turn the configured 0.65 weight
    # into a pin. `capacity-aware` has no share arithmetic and scores whole
    # combinations rather than a ranked band, so it cannot reuse `rank_band`'s
    # in-class reorder; it asks the same shared margin oracle whether the
    # preferred family is close enough to the best gauge to be preferred at all,
    # and then prefers combinations that include it.
    selection_by_profile = {}
    deficits = {}
    for profile, profile_counts in counts.items():
        applied = allocation_for_profile(allocation, profile)
        preferred = CAPACITY.preferred_for_depth(applied, 2) if isinstance(applied, dict) else None
        selection_by_profile[profile] = {
            "policy": applied, "preferred": preferred, "counts": profile_counts,
        }
        if isinstance(applied, dict) and applied.get("strategy") == "balanced":
            deficits[profile] = CAPACITY.allocation_deficit(
                capacity, profile_counts, usable, preferred=preferred,
                affinity_weight=applied.get("depth_affinity_weight", 0.5),
                headroom_exponent=applied.get("usage_headroom_exponent", 1),
                harness_weights=effective_harness_weights(applied),
            )
    depth_preferred = selection_by_profile[profiles[0]]["preferred"]
    depth_affinity_active = (
        isinstance(allocation, dict)
        and allocation.get("strategy") not in {None, "balanced"}
        and CAPACITY.within_affinity_margin(
            capacity, depth_preferred, usable,
            affinity_weight=allocation.get("depth_affinity_weight", 0.5),
        )
    )

    def score(rows: tuple[tuple[str, str, int], ...]) -> tuple:
        recent = sum(counts[profile].get(row[0], 0) for profile, row in zip(profiles, rows))
        affinity_misses = sum(
            1
            for node, row in zip(nodes, rows)
            if node.get("harness_affinity") not in {
                None, "", "unspecified", "diverse", row[0]
            }
        )
        if isinstance(allocation, dict) and allocation.get("strategy") == "balanced":
            gate_pct = allocation.get("usage_gate_used_percent", 90)
            gated = [
                CAPACITY.is_gated(capacity, row[0], usage_gate_used_percent=gate_pct)
                for row in rows
            ]
            all_gated = bool(gated) and all(gated)
            gated_legs = sum(1 if item else 0 for item in gated)
            if all_gated:
                # Documented scarcity contract (OPERATIONS §5.10 SD-16): when
                # every candidate is gated, maximum fresh headroom breaks the
                # tie. min-sort: count the gated (headroom <= 100-usage_gate)
                # legs so an exhausted harness is avoided, not preferred. The
                # inverted `0 if item else 1` form selected codex at 0%
                # headroom for two consecutive retrieval groups (2026-08-20
                # artifact-knowledge-index gen-1/gen-2) against the
                # balanced-first policy where usage acts only as the
                # 90%-used exclusion gate.
                gate_order = (
                    gated_legs,
                    -sum(float(CAPACITY.raw_headroom(capacity, row[0])) for row in rows),
                )
                allocation_order = (
                    float(recent),
                    0.0,
                )
            else:
                # Maximize total deficit over the whole usable family pool,
                # using each leg's own profile and window.
                deficit = sum(deficits[profile].get(row[0], 0.0)
                              for profile, row in zip(profiles, rows))
                gate_order = (gated_legs, 0.0)
                allocation_order = (0.0, round(-deficit, 9))
        else:
            gate_order = (0, 0.0)
            allocation_order = (
                -sum(CAPACITY.ordering_score(capacity, row[0]) for row in rows),
                recent,
            )
        # A soft depth preference stays inside usage and quality gates and
        # never overrides an explicit per-stage affinity. Harness diversity
        # is descriptive, not a ranking dimension (SD-160).
        depth_affinity_miss = (
            0 if not depth_affinity_active or depth_preferred in {row[0] for row in rows}
            else 1
        )
        # Capacity-aware keeps its quality-band precedence, but an affinity
        # inside that band cannot select a usage-gated family over a healthy
        # peer. In scarcity, headroom wins before a soft affinity (SD-160).
        within_band_gate = (0, 0.0)
        if isinstance(allocation, dict) and allocation.get("strategy") == "capacity-aware":
            gated = [CAPACITY.is_gated(capacity, row[0],
                     usage_gate_used_percent=allocation.get("usage_gate_used_percent", 90))
                     for row in rows]
            within_band_gate = (sum(gated),
                -sum(float(CAPACITY.raw_headroom(capacity, row[0])) for row in rows) if all(gated) else 0.0)
        diversity_order = (0 if len(rows) == 2 and rows[0][0] != rows[1][0]
                           and not pinned_legs else
                           1 if len(rows) == 2 and not pinned_legs else 0)
        # A leg closing its own blocking review goes back to that reviewer's harness (CONVENTIONS §1.1).
        closure_misses = sum(1 for node, row in zip(nodes, rows)
                             if (closure_harnesses or {}).get(str(node.get("id")), row[0]) != row[0])
        if review_group:
            # Independent review needs another model, not another harness: a second harness only
            # breaks a tie the usage share left, and `_pair_model_proposals` turns the model.
            return (
                *gate_order,  # B-1: the balanced usage gate precedes quality band
                sum(band_rank(node, row[0]) for node, row in zip(nodes, rows)),
                *within_band_gate,
                closure_misses,  # inside the usage gate and band
                affinity_misses,
                depth_affinity_miss,
                *allocation_order,
                diversity_order,
                sum(row[2] for row in rows),
                tuple(order.get(row[0], len(order)) for row in rows),
            )
        return (
            *gate_order,  # B-1: the balanced usage gate precedes quality band
            sum(band_rank(node, row[0]) for node, row in zip(nodes, rows)),
            *within_band_gate,
            closure_misses,  # inside the usage gate and band, ahead of diversity
            diversity_order,
            affinity_misses,
            depth_affinity_miss,
            *allocation_order,
            sum(row[2] for row in rows),
            tuple(order.get(row[0], len(order)) for row in rows),
        )

    diagnostics = {
        "families_considered": list(SUPPORTED_BATCH_HARNESSES),
        "usable_families": usable,
        "quality_peer_families": sorted(quality_peer) if quality_peer is not None else None,
        "sole_gate": sole_gate,
        "harness_diversity": ({"reason": distinct_reason} if distinct_reason else
                              {"reason": "automatic-distinct"} if len(nodes) == 2 and not pinned_legs else None),
        "independence_axes": (["persona"] if distinct_reason else
                              ["persona", "harness"] if len(nodes) == 2 and not pinned_legs
                              else ["persona"]),
        "family_exclusions": {
            adapter: sorted(reasons)
            for adapter, reasons in sorted(exclusions.items())
            if adapter not in usable
        },
        "capacity": {h: capacity.get(h) for h in SUPPORTED_BATCH_HARNESSES},
        "degradation_cause": degradation_cause,
        # Sealed policy + the inputs the placement score actually saw, so the
        # per-leg allocation receipt (2026-08-29) can say which family the
        # config preferred beside the family each leg landed on.
        "allocation": selection_by_profile[profiles[0]],
    }
    if isinstance(allocation, dict) and allocation.get("split_light_history") and "light" in counts and len(counts) > 1:
        diagnostics["allocation_by_node"] = {
            str(node["id"]): selection_by_profile[profile] for node, profile in zip(nodes, profiles)
        }
    if degradation_cause:
        detail = f"usable={','.join(usable) or '-'}"
        codes = _exclusion_codes(exclusions, exclude=set(usable))
        if codes:
            detail += f";{codes}"
        diagnostics["degradation_detail"] = detail[:512]

    chosen = min(combinations, key=score)
    try:
        diagnostics["allocation_reason_by_node"] = _leg_reasons(
            chosen, nodes=nodes, options=options, pinned_legs=pinned_legs,
            closure_harnesses=closure_harnesses)
        diagnostics["allocation_reason"] = _placement_reason(chosen, nodes, diagnostics["allocation_reason_by_node"])
    except Exception:  # noqa: BLE001 -- a reason never changes or stops the placement
        diagnostics["allocation_reason"], diagnostics["allocation_reason_by_node"] = None, {}
    if len(nodes) == 2:
        if pinned_legs:
            diagnostics["harness_diversity"] = {"reason": "explicit-worker-pin"}
            diagnostics["independence_axes"] = ["persona"]
        elif chosen[0][0] != chosen[1][0]:
            diagnostics["harness_diversity"] = {"reason": "automatic-distinct"}
            diagnostics["independence_axes"] = ["persona", "harness"]
        else:
            diagnostics["harness_diversity"] = {"reason": distinct_reason or "existing-policy-ranking"}
            diagnostics["independence_axes"] = ["persona"]
    return [
        (node, adapter, hop, ordinal)
        for node, (adapter, hop, ordinal) in zip(nodes, chosen)
    ], independence, diagnostics


def _leg_reasons(chosen, *, nodes, options, pinned_legs, closure_harnesses):
    """`{node_id: reason}` for the legs whose harness a fact of that leg alone settled: a person's
    pin (`named`), one candidate (`only-one`), the closure check (`closure-reviewer`) or the
    stage's set harness (`stage-affinity`). Any other leg was placed by the whole placement's
    score, whose reason is not told yet, and records none ("automatic allocation")."""
    by_node = {}
    for index, (node, row) in enumerate(zip(nodes, chosen)):
        node_id, harness = str(node.get("id")), row[0]
        if index in pinned_legs:
            code = "named"
        elif len(options[index]) == 1:
            code = "only-one"
        elif (closure_harnesses or {}).get(node_id) == harness:
            code = "closure-reviewer"
        elif node.get("harness_affinity") == harness:
            code = "stage-affinity"
        else:
            continue
        by_node[node_id] = {"codes": [code], "facts": {"chosen": harness, "step": [code], "against": []}}
    return by_node


def _placement_reason(chosen, nodes, by_node):
    """The placement's diagnostic reason: the one code every leg records alike, else none."""
    legs = {str(node.get("id")): row[0] for node, row in zip(nodes, chosen)}
    codes = [tuple((by_node.get(node_id) or {}).get("codes") or ()) for node_id in legs]
    same = list(codes[0]) if codes and codes[0] and all(code == codes[0] for code in codes) else []
    return {"codes": same, "facts": {"chosen": sorted(set(legs.values())), "legs": legs, "step": list(same),
                                     "against": []}}


def stable_attempt_id(
    route: dict[str, object], node: dict[str, object], slug: str, parent: str,
    parent_attempt_id: str, adapter: str, ordinal: int,
    superseding_recovery_discriminator: str = "",
    *, review_round: int = 1,
    producer_generation: str | None = None,
) -> str:
    # Display labels are deliberately excluded. One exact parent generation,
    # route node, admitted review round and selected fallback tuple must always
    # resolve to the same launch identity when a caller varies --slug-prefix.
    del slug, parent
    payload = {
        "route_id": route["route_id"],
        "route_node": node["id"],
        "parent_attempt_id": parent_attempt_id,
        "target_harness": adapter,
        "fallback_ordinal": ordinal,
    }
    if review_round > 1:
        # The shared admission census owns the generation, not prompt bytes
        # or display labels. Keep the historic first-round identity unchanged.
        payload["review_round"] = review_round
    if producer_generation not in (None, "1"):
        if not re.fullmatch(r"rev-[0-9a-f]{64}", str(producer_generation)):
            raise BatchError("producer-revision-generation-invalid")
        payload["producer_generation"] = str(producer_generation)
    if superseding_recovery_discriminator:
        if not DIGEST.fullmatch(superseding_recovery_discriminator):
            raise BatchError("partial-continuation-replacement-identity-invalid")
        # The discriminator is already the compiler's canonical digest over
        # source route/group/gap/peer evidence. Reusing its digest component
        # keeps compiler and executor on one stable replacement attempt.
        return "att-" + superseding_recovery_discriminator.split(":", 1)[1][:48]
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return "att-" + digest[:48]


def manifest_members(legs: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "assignment_sha256": str(leg["assignment_sha256"]),
            "attempt_id": str(leg["attempt_id"]),
            "route_node": str(leg["node"]),
            "harness": str(leg["adapter"]),
            "fallback_hop": str(leg["hop"]),
            "fallback_ordinal": int(leg["ordinal"]),
            "model_profile": str(leg["model_profile"]),
            **({key: leg[key] for key in ("profile_demand", "profile_selection")}
               if "profile_selection" in leg else {}),
            "perspective": str(leg["perspective"]),
            "parallel_leg_index": int(leg["parallel_leg_index"]),
            "leg_class": str(leg["leg_class"]),
            **(
                {"auxiliary_check": str(leg["auxiliary_check"])}
                if leg.get("leg_class") == "auxiliary"
                else {}
            ),
        }
        for leg in legs
    ]


def source_manifest_for_digest(kwargs: dict, expected_digest: str):
    """Compatibility entry for immutable historical schema/encoding reads."""
    from recovery_history import source_manifest_for_digest as read_source_manifest
    return read_source_manifest(kwargs, expected_digest)


def _write_once_json(path: Path, payload: dict[str, object]) -> None:
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.read_text(encoding="utf-8") != data:
            raise BatchError("partial-continuation-replacement-seal-conflict")
        return
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _recovery_replacement_attempt(metadata: dict[str, str]) -> str:
    """Return one live retry claim, refusing every permanent blocked seal."""

    if (
        metadata.get("start_permitted") == "0"
        or metadata.get("note") == "receipt-unavailable-retry-exhausted"
        or metadata.get("failure_class") == "blocked"
    ):
        raise BatchError("receipt-unavailable-retry-exhausted")
    retry_attempt = metadata.get("retry_attempt_id", "")
    if retry_attempt:
        if (
            metadata.get("retry_ordinal") != "1"
            or not metadata.get("recovery_id")
        ):
            raise BatchError("partial-continuation-recovery-claim-invalid")
        return retry_attempt
    if metadata.get("recovery_id"):
        raise BatchError("receipt-unavailable-retry-exhausted")
    return ""


def _partial_seal_path(jobs: Path, partial: dict, step: int) -> Path:
    identity = str(partial["replacement_leg_identity"]).split(":", 1)[1]
    suffix = "" if step == 1 else f".step-{step}"
    return jobs.parent / "recovery" / "partial-group" / f"{identity}{suffix}.json"


def partial_successor_attempt_id(partial: dict, predecessor_attempt_id: str, step: int) -> str:
    """Deterministic successor of a successor that ended without a result (step >= 2)."""
    return "att-" + record_digest({
        "replacement_leg_identity": str(partial["replacement_leg_identity"]),
        "predecessor_attempt_id": predecessor_attempt_id,
        "step": step,
    }).split(":", 1)[1][:48]


GAP_DEATHS = frozenset({"unstarted", "harness", "parent"})
PEER_RETRY_WHEN = "every peer leg has ended with a current PASS marker and its process has exited"


def gap_wait_error(kind: str, detail: str) -> BatchError:
    """A gap row closed while its process has not ended: wait, launch nothing."""
    error = BatchError("prior-attempt-still-live" if kind == "live" else "prior-attempt-unverifiable",
                       detail)
    error.next_action = "same-command"
    error.retry_when = "the ended leg's process has exited"
    return error


def gap_continuation_fields(jobs: Path, legs: list[dict], results: list[dict]) -> dict:
    """`same-command` when the one failed leg ended without a result: once its peers
    pass, the group's next start continues it (discover_unstarted_partial_group)."""
    failed = [result for result in results if result.get("launch_state") == "failed"]
    if len(failed) != 1 or len(results) != len(legs):
        return {}
    try:
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    rows = [fields for fields in (line.split("\t") for line in lines) if len(fields) == 6
            and parse_registry_metadata(fields[5]).get("attempt_id") == failed[0].get("attempt_id")]
    if len(rows) != 1 or batch_gap_death(rows[0]) not in GAP_DEATHS | {"live", "unverifiable"}:
        return {}
    return {"next_action": "same-command", "retry_when": PEER_RETRY_WHEN}


def partial_gap_lineage(jobs: Path, partial: dict, *, lines: list[str] | None = None,
                        observe: bool = True, widened: bool = True) -> dict:
    """Follow one gap's sealed successors past attempts that ended without a result.

    A launched original that died (`route_authority.batch_gap_death` "harness") is
    placed again from step 1 without its harness; one that never started or that its
    parent took down keeps its harness at step 1. Each sealed successor that again
    ends without a result adds its harness to the exclusions and moves the chain on.
    A successor that is registered, live, has a result, or has no row yet ends the walk
    (`end` names which: "", "live", "unverifiable" or "result"). An explicit continuation
    route (`widened=False`) keeps its sealed placement: only no-start attempts move it on.
    """
    if lines is None:
        try:
            lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise BatchError("batch-registry-unreadable", str(exc)) from exc
    rows: dict[str, list[tuple[list[str], dict[str, str]]]] = {}
    for line in lines:
        fields = line.split("\t")
        if len(fields) == 6:
            metadata = parse_registry_metadata(fields[5])
            rows.setdefault(str(metadata.get("attempt_id", "")), []).append((fields, metadata))

    def death(attempt_id: str) -> tuple[str, str, str]:
        found = rows.get(attempt_id, [])
        if len(found) != 1:
            return "", "", ""
        fields, metadata = found[0]
        kind = (batch_gap_death(fields, observe=observe)
                if fields[1] in {"done", "cancelled", "killed"} else "open")
        return kind, str(metadata.get("batch_harness") or metadata.get("harness") or ""), str(
            metadata.get("note", ""))

    source_kind, source_harness, source_note = death(str(partial["failed_source_attempt_id"]))
    excluded, reasons = [], {}
    gap_kinds = GAP_DEATHS if widened else {"unstarted"}
    if (source_kind == "unstarted" or widened and source_kind == "harness") and source_harness:
        excluded.append(source_harness)
        reasons[source_harness] = source_note
    reassign = widened and source_kind == "harness" and not any(  # an earlier retry claim keeps its seal
        meta.get("retry_attempt_id") for _f, meta in rows.get(str(partial["failed_source_attempt_id"]), ()))
    step, seal, passed, predecessor = 1, None, [], str(partial["failed_source_attempt_id"])
    while True:
        path = _partial_seal_path(jobs, partial, step)
        try:
            seal = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            seal = None
        except (OSError, ValueError) as exc:
            raise BatchError("partial-continuation-seal-invalid", str(path)) from exc
        state = {"step": step, "seal": seal, "excluded": sorted(set(excluded)), "widened": widened,
                 "excluded_reasons": reasons, "prior_successors": passed,
                 "reassign": reassign or step > 1, "source_death": source_kind}
        if seal is None:
            return {**state, "predecessor_attempt_id": predecessor, "end": ""}
        attempt = str(seal.get("replacement_attempt_id", ""))
        kind, harness, note = death(attempt)
        if kind not in gap_kinds or not harness:
            ended = kind == "" and len(rows.get(attempt, [])) == 1
            return {**state, "predecessor_attempt_id": str(seal.get("predecessor_attempt_id", "")),
                    "end": kind if kind in {"live", "unverifiable"} else "result" if ended else ""}
        excluded.append(harness)
        reasons.setdefault(harness, note)
        passed.append(attempt)
        predecessor = attempt
        step += 1


def _seal_partial_successor(jobs, partial, lines, lineage, gap_assignment, *, apply, base,
                            first_attempt=""):
    """Seal one placed-again successor under the registry lock (see partial_gap_lineage)."""
    current = partial_gap_lineage(jobs, partial, lines=lines, observe=False,
                                  widened=lineage.get("widened", True))
    if current["step"] != lineage["step"]:
        error = BatchError("partial-continuation-lineage-advanced",
                           f"step={lineage['step']}:current={current['step']}")
        error.next_action = "same-command"
        raise error
    if gap_assignment is None:
        raise BatchError("partial-continuation-lineage-placement-missing")
    adapter, hop, ordinal = gap_assignment
    if current["seal"] is not None:
        seal = current["seal"]
        if (seal.get("replacement_harness"), seal.get("replacement_fallback_hop"),
                seal.get("replacement_fallback_ordinal")) != (adapter, hop, int(ordinal)):
            error = BatchError("partial-continuation-lineage-advanced", "sealed placement differs")
            error.next_action = "same-command"
            raise error
        return seal
    if adapter in current["excluded"]:
        raise BatchError("partial-continuation-lineage-placement-invalid", adapter)
    step = int(current["step"])
    predecessor = str(current["predecessor_attempt_id"])
    seal = {
        **base,
        "replacement_attempt_id": (partial_successor_attempt_id(partial, predecessor, step)
                                   if step > 1 else first_attempt),
        "retry_claim_reused": False,
        "step": step,
        "predecessor_attempt_id": predecessor,
        "replacement_harness": adapter,
        "replacement_fallback_hop": hop,
        "replacement_fallback_ordinal": int(ordinal),
        "excluded_harnesses": list(current["excluded"]),
    }
    if apply:
        _write_once_json(_partial_seal_path(jobs, partial, step), seal)
    return seal


def prepare_partial_replacement(
    jobs: Path,
    route: dict[str, object],
    partial: dict[str, object],
    source_manifest: dict[str, object],
    source_manifest_digest: str,
    source_leg_digests: dict[str, str],
    *,
    apply: bool,
    lineage: dict | None = None,
    gap_assignment: tuple[str, str, int] | None = None,
) -> dict[str, object]:
    """CAS the exact gap replacement identity before governor reservation.

    When the `lineage` places the gap again (a launched death, or a successor that
    ended without a result), the successor and its placement are sealed write-once
    per step, so a repeated or concurrent start reuses the same attempt and never
    re-rolls the harness.
    """

    original_attempt = str(partial["failed_source_attempt_id"])
    gap = str(partial["gap_leg_id"])
    try:
        with Path(f"{jobs}.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
            exact: list[tuple[list[str], dict[str, str]]] = []
            for line in lines:
                fields = line.split("\t")
                if len(fields) != 6:
                    continue
                metadata = parse_registry_metadata(fields[5])
                if metadata.get("attempt_id") == original_attempt:
                    exact.append((fields, metadata))
            if len(exact) != 1:
                raise BatchError(
                    "partial-continuation-gap-row-not-unique",
                    f"attempt_id={original_attempt}:rows={len(exact)}",
                )
            fields, metadata = exact[0]
            validate_attempt_metadata(metadata)
            expected = {
                "route_id": str(route["route_id"]),
                "route_node": gap,
                "batch_group": str(partial["source_group_id"]),
                "batch_manifest_sha256": source_manifest_digest,
                "batch_leg_sha256": source_leg_digests[original_attempt],
            }
            mismatches = [
                key for key, value in expected.items() if metadata.get(key) != value
            ]
            if (
                mismatches
                or fields[1] != "done"
                or metadata.get("note") == "completed-marker"
            ):
                raise BatchError(
                    "partial-continuation-gap-source-invalid",
                    ",".join(mismatches) or f"status={fields[1]}:note={metadata.get('note','')}",
                )
            if lineage is not None and lineage.get("seal") is not None and int(lineage["step"]) == 1:
                return lineage["seal"]  # an existing first successor, whoever sealed it, is the chain's step 1
            retry_attempt = _recovery_replacement_attempt(metadata)
            retry_claim_reused = bool(retry_attempt)
            if retry_claim_reused:
                replacement_attempt = retry_attempt
            else:
                replacement_attempt = stable_attempt_id(
                    route,
                    next(
                        node for node in route["nodes"]
                        if isinstance(node, dict) and node.get("id") == gap
                    ),
                    "",
                    "",
                    str(source_manifest["parent_attempt_id"]),
                    str(next(
                        member["harness"] for member in source_manifest["members"]
                        if member["route_node"] == gap
                    )),
                    int(next(
                        member["fallback_ordinal"] for member in source_manifest["members"]
                        if member["route_node"] == gap
                    )),
                    str(partial["replacement_leg_identity"]),
                )
            if replacement_attempt == original_attempt:
                raise BatchError("partial-continuation-replacement-attempt-reused")
            if lineage is not None and lineage.get("reassign") and not retry_claim_reused:
                return _seal_partial_successor(
                    jobs, partial, lines, lineage, gap_assignment, apply=apply,
                    first_attempt=replacement_attempt, base={
                        "schema_version": 1,
                        "continuation_id": str(partial.get("continuation_id") or ""),
                        "source_route_id": str(route["route_id"]),
                        "source_route_hash": str(route["route_hash"]),
                        "source_group_id": str(partial["source_group_id"]),
                        "source_batch_manifest_digest": source_manifest_digest,
                        "failed_source_attempt_id": original_attempt,
                        "gap_leg_id": gap,
                        "reused_peer_set_proof_digest": str(
                            partial["reused_peer_set_proof_digest"]
                        ),
                        "replacement_leg_identity": str(partial["replacement_leg_identity"]),
                    })
            seal = {
                "schema_version": 1,
                "continuation_id": str(partial.get("continuation_id") or ""),
                "source_route_id": str(route["route_id"]),
                "source_route_hash": str(route["route_hash"]),
                "source_group_id": str(partial["source_group_id"]),
                "source_batch_manifest_digest": source_manifest_digest,
                "failed_source_attempt_id": original_attempt,
                "gap_leg_id": gap,
                "reused_peer_set_proof_digest": str(
                    partial["reused_peer_set_proof_digest"]
                ),
                "replacement_leg_identity": str(partial["replacement_leg_identity"]),
                "replacement_attempt_id": replacement_attempt,
                "retry_claim_reused": retry_claim_reused,
            }
            if apply:
                identity = str(partial["replacement_leg_identity"]).split(":", 1)[1]
                _write_once_json(
                    jobs.parent / "recovery" / "partial-group" / f"{identity}.json",
                    seal,
                )
            return seal
    except OSError as exc:
        raise BatchError("batch-registry-unreadable", str(exc)) from exc
    except DispatchContractError as exc:
        raise BatchError("partial-continuation-gap-source-invalid", exc.detail) from exc


def parallel_slug(prefix: str, node_id: str) -> str:
    """Keep the node identity after truncation and avoid sanitized collisions."""

    safe_prefix = SAFE_SLUG.sub("-", prefix).strip("-") or "replica"
    safe_node = SAFE_SLUG.sub("-", node_id).strip("-") or "node"
    node_digest = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:8]
    node_component = f"{safe_node[:40]}-{node_digest}"
    prefix_limit = 120 - len(node_component) - 1
    return f"{safe_prefix[:prefix_limit]}-{node_component}"


# One-window callable compatibility.
replica_slug = parallel_slug


# Owner witnesses for this wrapper's reservations, held until the process
# exits: a wrapper that dies mid-launch leaves slots `reclaim` can prove free.
_RESERVATION_WITNESSES: list[object] = []


def reservation_owner_witness(governor_root: Path) -> list[str]:
    try:
        handle = create_witness(governor_root, "reservation")
    except (IdentityCaptureError, OSError):
        return []  # still admitted; the slot then waits for the age bound
    _RESERVATION_WITNESSES.append(handle)
    return ["--owner-witness", json.dumps(handle.binding(), sort_keys=True, separators=(",", ":"))]


def reserve_plain_slots(
    governor: Path,
    governor_root: Path,
    pending_legs: list[dict[str, object]],
    **_unused: object,
) -> list[str]:
    """All-or-nothing reservation of one plain dispatch slot per pending leg.

    A sub-session slice is not a route-leg replica batch, so it carries no
    `--batch-manifest` (that binds the caller to this process and to a leg
    manifest). The governor still grants every slot or none."""
    count = len(pending_legs)
    result = subprocess.run(
        [sys.executable, str(governor), "--root", str(governor_root), "reserve",
         "--class", "dispatch", "--count", str(count), "--pid", str(os.getpid()),
         *reservation_owner_witness(governor_root)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        payload = {}
    tokens = payload.get("tokens") if isinstance(payload, dict) else None
    if (
        result.returncode
        or not isinstance(tokens, list)
        or len(tokens) != count
        or not all(isinstance(token, str) and RESERVATION_TOKEN.fullmatch(token) for token in tokens)
    ):
        detail = (result.stderr or result.stdout).strip()[:512]
        raise BatchError("governor-reservation-refused", detail or "governor-reserve-failed")
    return tokens


def reserve_batch(
    governor: Path,
    governor_root: Path,
    pending_legs: list[dict[str, object]],
    *,
    manifest: dict[str, object],
    manifest_digest: str,
    peers: list[dict[str, str]] | None = None,
    source_manifest: dict[str, object] | None = None,
    continuation: dict[str, object] | None = None,
    replacement_seal: dict[str, object] | None = None,
) -> list[str]:
    count = len(pending_legs)
    encoded_manifest = json.dumps(manifest, separators=(",", ":"), sort_keys=True)
    result = subprocess.run(
        [
            sys.executable,
            str(governor),
            "--root",
            str(governor_root),
            "reserve",
            "--class",
            "dispatch",
            "--count",
            str(count),
            "--pid",
            str(os.getpid()),
            *reservation_owner_witness(governor_root),
            "--batch-manifest",
            encoded_manifest,
            *[
                value
                for leg in pending_legs
                for value in ("--batch-attempt-id", str(leg["attempt_id"]))
            ],
            *(
                ["--batch-peers-json", json.dumps(peers, separators=(",", ":"), sort_keys=True)]
                if peers is not None else []
            ),
            *(
                [
                    "--batch-source-manifest",
                    json.dumps(source_manifest, separators=(",", ":"), sort_keys=True),
                    "--batch-continuation",
                    json.dumps(continuation, separators=(",", ":"), sort_keys=True),
                    "--batch-replacement-seal",
                    json.dumps(replacement_seal, separators=(",", ":"), sort_keys=True),
                ]
                if source_manifest is not None
                and continuation is not None
                and replacement_seal is not None
                else []
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        payload = {}
    tokens = payload.get("tokens") if isinstance(payload, dict) else None
    valid_payload = (
        isinstance(payload, dict)
        and payload.get("class") == "dispatch"
        and payload.get("count") == count
        and payload.get("owner_pid") == os.getpid()
        and payload.get("batch_manifest_sha256") == manifest_digest
        and isinstance(tokens, list)
        and len(tokens) == count
        and all(isinstance(token, str) and RESERVATION_TOKEN.fullmatch(token) for token in tokens)
        and len(set(tokens)) == count
    )
    if result.returncode or not valid_payload:
        detail = (result.stderr or result.stdout).strip()[:512]
        typed = governor_entry_refusal(result.stdout) if result.returncode else None
        if typed:
            # The governor's entry (`frame_repository.process_entry`) refused
            # before reserving anything, with its own typed receipt and exit 65
            # (for example a replaced repository binding). Repeating the batch
            # repeats it, so it keeps that reason and 65 rather than reading as
            # a transient governor denial (75).
            raise BatchError(typed, detail or typed, exit_code=65)
        # AC 6/7: a capacity/budget shortfall is a full-N atomic admission
        # shortfall (typed reason), not a general governor denial. The batch
        # never partially admits (row 0 / model process 0) and never narrows
        # width by dropping an auxiliary leg.
        if any(
            marker in detail
            for marker in (
                "rolling model-worker start budget reached",
                "global model-worker cap reached",
                "class cap reached",
            )
        ):
            raise BatchError(
                "governor-atomic-admission-shortfall", detail or "atomic-reserve-failed"
            )
        raise BatchError("model-worker-governor-denied", detail or "atomic-reserve-failed")
    return tokens


def governor_entry_refusal(output: str) -> str | None:
    """The `reason=` of the governor's own last `check=failed` line receipt, if any."""
    lines = output.splitlines()
    starts = [index for index, line in enumerate(lines) if line == "check=failed"]
    for line in lines[starts[-1] + 1:] if starts else []:
        key, sep, value = line.partition("=")
        if sep and key == "reason":
            return value or None
    return None


def cancel_unclaimed(governor: Path, governor_root: Path, token: str) -> None:
    try:
        check = subprocess.run(
            [
                sys.executable,
                str(governor),
                "--root",
                str(governor_root),
                "reservation-check",
                "--token",
                token,
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return
    try:
        state = json.loads(check.stdout).get("state")
    except (AttributeError, ValueError):
        state = "invalid"
    if state != "unclaimed":
        return
    try:
        subprocess.run(
            [
                sys.executable,
                str(governor),
                "--root",
                str(governor_root),
                "cancel",
                "--token",
                token,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        pass


class BatchSignalRelay:
    """Keep wrapper groups owned and forward cancellation to every live leg."""

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen] = []
        self.received: list[int] = []
        self.previous: dict[int, object] = {}

    def __enter__(self) -> "BatchSignalRelay":
        for signum in (signal.SIGINT, signal.SIGTERM):
            self.previous[signum] = signal.getsignal(signum)
            signal.signal(signum, self._forward)
        return self

    def __exit__(self, *_exc: object) -> None:
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)

    def _forward(self, signum: int, _frame: object) -> None:
        self.received.append(signum)
        for proc in tuple(self.processes):
            if proc.poll() is not None:
                continue
            try:
                os.killpg(proc.pid, signum)
            except ProcessLookupError:
                pass

    def add(self, proc: subprocess.Popen) -> None:
        self.processes.append(proc)
        if self.received and proc.poll() is None:
            try:
                os.killpg(proc.pid, self.received[-1])
            except ProcessLookupError:
                pass


def stop_wrapper(proc: subprocess.Popen) -> None:
    """Boundedly stop only the wrapper whose collection contract failed."""

    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=0.5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def output_fields(value: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in value.splitlines() if "=" in line)


def _append_tail(buffer: bytearray, chunk: bytes) -> None:
    buffer.extend(chunk)
    if len(buffer) > OUTPUT_TAIL_BYTES:
        del buffer[:-OUTPUT_TAIL_BYTES]


def bounded_process_output(proc: subprocess.Popen) -> tuple[str, str]:
    """Drain both wrapper pipes while retaining only fixed-size UTF-8 tails."""

    stdout_stream = getattr(proc, "stdout", None)
    stderr_stream = getattr(proc, "stderr", None)
    if stdout_stream is None or stderr_stream is None:
        # Unit-test doubles have no real file descriptors; production Popen
        # always supplies both PIPE streams above.
        stdout, stderr = proc.communicate()
        return stdout[-OUTPUT_TAIL_BYTES:], stderr[-OUTPUT_TAIL_BYTES:]

    tails = {"stdout": bytearray(), "stderr": bytearray()}
    with selectors.DefaultSelector() as selector:
        selector.register(stdout_stream, selectors.EVENT_READ, "stdout")
        selector.register(stderr_stream, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            for key, _ in selector.select():
                chunk = os.read(key.fd, 8192)
                if chunk:
                    _append_tail(tails[str(key.data)], chunk)
                    continue
                selector.unregister(key.fileobj)
                key.fileobj.close()
    proc.wait()
    return (
        bytes(tails["stdout"]).decode("utf-8", errors="replace"),
        bytes(tails["stderr"]).decode("utf-8", errors="replace"),
    )


def collect_wrapper(
    item: tuple[dict[str, object], str, subprocess.Popen],
) -> tuple[dict[str, object], str, subprocess.Popen, str, str]:
    leg, token, proc = item
    stdout, stderr = bounded_process_output(proc)
    return leg, token, proc, stdout, stderr


def wrapper_result(
    leg: dict[str, object], proc: subprocess.Popen, stdout: str, stderr: str,
    *, completed_review: dict[str, object] | None = None, node: dict[str, object] | None = None,
) -> dict[str, object]:
    fields = output_fields(stdout + stderr)
    registered = fields.get("registered", "unknown")
    started = fields.get("started", "unknown")
    child_spawned = fields.get("child_spawned", "unknown")
    duplicate = fields.get("duplicate_attempt", "unknown")
    runtime_failure = fields.get("worker_failure", "-") not in {"", "-"}
    early_death = fields.get("early_death", "-") not in {"", "-"}
    launch_triplet = (registered, started, child_spawned, duplicate)
    receipt_valid = (
        proc.returncode == 0
        and fields.get("check") == "ok"
        and fields.get("adapter") == leg["adapter"]
        and fields.get("status") == "start"
        and fields.get("attempt_id") == leg["attempt_id"]
        and launch_triplet
        in {
            ("1", "1", "1", "0"),
            ("0", "0", "0", "1"),
        }
        and (not runtime_failure or (fields.get("worker_failure") == "completed-review-blocking"
                                     and completed_review is not None))
        and not early_death
    )
    if receipt_valid:
        launch_state = "started" if started == "1" else "existing"
        reason = "-"
    else:
        launch_state = "failed"
        reason = fields.get("reason", "invalid-wrapper-receipt")[:160]
    cleanup_diagnostics = [line.partition("=")[2][:4096]
                           for line in (stdout + stderr).splitlines()
                           if line.startswith("cleanup_diagnostics=")][-8:]
    return {
        **leg,
        "exit_code": proc.returncode,
        "registered": registered,
        "started": started,
        "child_spawned": child_spawned,
        "duplicate_attempt": duplicate,
        "check": fields.get("check", "invalid"),
        "launch_state": launch_state,
        "reason": reason,
        **({"detail": fields["detail"]} if fields.get("detail") else {}),
        **({"cleanup_diagnostics": cleanup_diagnostics} if cleanup_diagnostics else {}),
        **({"worker_failure": fields["worker_failure"]} if runtime_failure else {}),
        **({"review_verdict": "FAIL", "terminal_note": "completed-review-blocking",
            "review_artifact": completed_review.get("review_artifact", "")}
           if receipt_valid and runtime_failure and completed_review else {}),
        **{key: fields[key] for key in
           ("model_profile", "model", "model_source", "model_diversity", "model_diversity_from")
           if fields.get(key)},
        **({"model_hint": "differs"} if fields.get("model_hint") == "differs" else {}),
        **(_leg_tier_note(node, leg, fields) if receipt_valid else {}),
    }


def _leg_tier_note(node, leg, observed) -> dict[str, str]:
    """`tier_note` for a selected-top leg whose worker resolved below top (a harness whose config puts
    `top` on a lower tier, the same-harness pair included). ``observed`` is the exact attempt's own
    launch: the wrapper receipt of a leg started now, or the registry row of a leg reused as it is."""
    from model_profile import TIER_NOTE_KEY, tier_note  # reads nothing for a stage not selected at top
    note = tier_note(node, harness=observed.get("adapter") or observed.get("harness") or leg.get("adapter"),
                     observed=observed)
    return {TIER_NOTE_KEY: note} if note else {}


def _group_tier_fields(results) -> dict[str, str]:
    """The group ledger row's copy of its legs' notes: the one selected-top leg (`MAX_TOP_LEGS`) by its
    attempt id; {} when no realized leg has a note."""
    noted = [result for result in results
             if result.get("tier_note") and result.get("launch_state") in {"started", "existing"}]
    if len(noted) == 1:
        return {"tier_note": noted[0]["tier_note"], "attempt_id": str(noted[0].get("attempt_id") or "-")}
    return {"tier_note": "; ".join(f"{result.get('attempt_id')}: {result['tier_note']}" for result in noted)} \
        if noted else {}


def existing_leg_result(
    jobs: Path,
    leg: dict[str, object],
    route: dict[str, object],
    *,
    repo: str,
    parent: str,
    parent_attempt_id: str,
    parallel_group: str,
    declared_size: int,
    manifest_digest: str,
    leg_digest: str,
    agent_home: Path,
    replaced_attempt_id: str = "",
    prior_attempt_ids: frozenset[str] = frozenset(),
) -> dict[str, object] | None:
    """Classify one exact prior attempt before consuming governor capacity.

    ``None`` means the leg is absent or is an open registered-only row that still
    needs its one launch claim. An already claimed active leg and an exact
    completed-marker leg are safe idempotent results. Every other terminal or
    malformed exact row is a typed failure and can never be promoted to
    ``existing`` merely because the wrapper returned ``duplicate_attempt=1``.
    """

    try:
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BatchError("batch-registry-unreadable", str(exc)) from exc
    matches: list[tuple[list[str], dict[str, str]]] = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = parse_registry_metadata(fields[5])
        if metadata.get("attempt_id") == leg["attempt_id"]:
            matches.append((fields, metadata))
    if not matches:
        for line in lines:
            fields = line.split("\t")
            if len(fields) != 6:
                continue
            prior = parse_registry_metadata(fields[5])
            if (prior.get("route_id") == route["route_id"]
                    and prior.get("route_node") == leg["node"]
                    and prior.get("parent_attempt_id") == parent_attempt_id
                    and prior.get("batch_group") == parallel_group
                    and prior.get("attempt_id") not in prior_attempt_ids
                    and prior.get("attempt_id") != replaced_attempt_id):
                raise BatchError("batch-prior-binding-unproven", str(leg["node"]))
        return None
    if len(matches) != 1:
        raise BatchError(
            "batch-attempt-row-not-unique",
            f"attempt_id={leg['attempt_id']} rows={len(matches)}",
        )
    fields, metadata = matches[0]
    try:
        validate_attempt_metadata(metadata)
    except DispatchContractError as exc:
        raise BatchError("batch-attempt-row-invalid", exc.detail) from exc
    # The stable launch identity deliberately excludes the display prefix.  If
    # a retry uses a different --slug-prefix, keep the already registered
    # display slug so the wrapper also reuses the row-bound transcript paths.
    # The exact attempt id, route node, parent generation and fallback tuple
    # below remain the authority; a display alias must not turn that same
    # attempt into either a conflict or a second launch.
    leg["slug"] = fields[4]
    expected = {
        "attempt_id": str(leg["attempt_id"]),
        "route_id": str(route["route_id"]),
        "route_node": str(leg["node"]),
        "parent": parent,
        "parent_attempt_id": parent_attempt_id,
        "harness": str(leg["adapter"]),
        "child_harness": str(leg["adapter"]),
        "dispatch_depth": "2",
        "fallback_hop": str(leg["hop"]),
        "fallback_ordinal": str(leg["ordinal"]),
        "parallel_group": parallel_group,
        "replica_group": parallel_group,
        "reservation_kind": "parallel-batch",
        "batch_declared_size": str(declared_size),
        "batch_group": parallel_group,
        "batch_route_id": str(route["route_id"]),
        "batch_parent_attempt_id": parent_attempt_id,
        "batch_attempt_id": str(leg["attempt_id"]),
        "batch_route_node": str(leg["node"]),
        "batch_harness": str(leg["adapter"]),
        "batch_fallback_hop": str(leg["hop"]),
        "batch_fallback_ordinal": str(leg["ordinal"]),
        "batch_independence": str(leg["independence"]),
        "batch_assignment_sha256": str(leg["assignment_sha256"]),
        "batch_manifest_sha256": manifest_digest,
        "batch_leg_sha256": leg_digest,
    }
    mismatches = {
        key: (value, metadata.get(key, ""))
        for key, value in expected.items()
        if metadata.get(key) != value
    }
    if metadata.get("batch_admission_count") not in {"1", str(declared_size)}:
        mismatches["batch_admission_count"] = (
            f"1|{declared_size}", metadata.get("batch_admission_count", "")
        )
    if metadata.get("batch_admission_count") == "1":
        for key in ("batch_peer_count", "batch_peer_set_sha256"):
            if not metadata.get(key):
                mismatches[key] = ("partial-recovery-peer-proof", "")
        if metadata.get("batch_peer_count") != str(declared_size - 1):
            mismatches["batch_peer_count"] = (
                str(declared_size - 1), metadata.get("batch_peer_count", "")
            )
        proof = metadata.get("batch_peer_set_sha256", "")
        if not DIGEST.fullmatch(proof):
            mismatches["batch_peer_set_sha256"] = (
                "sha256:<64 lowercase hex>", proof
            )
    if (
        fields[2] != repo
        or os.path.realpath(fields[3]) != os.path.realpath(str(route["cwd"]))
        or mismatches
    ):
        detail = ";".join(
            f"{key}:expected={expected_value}:actual={actual_value}"
            for key, (expected_value, actual_value) in sorted(mismatches.items())
        )
        raise BatchError(
            "batch-attempt-identity-conflict",
            detail or f"attempt_id={leg['attempt_id']}",
        )

    claimed = metadata.get("launch_claimed")
    if fields[1] == "open" and claimed == "0":
        return None
    common = {
        **leg,
        "exit_code": 0,
        "registered": "0",
        "started": "0",
        "child_spawned": "0",
        "duplicate_attempt": "1",
    }
    # A reused leg says what its exact attempt ran, as the start that launched it did.
    noted = _leg_tier_note(next((candidate for candidate in route.get("nodes", [])
                                 if isinstance(candidate, dict) and candidate.get("id") == leg["node"]), None),
                           leg, metadata)
    if fields[1] in {"open", "running"} and claimed == "1":
        process = attempt_process_quiescence(metadata)
        if (
            process.state == "quiescent"
            and metadata.get("launch_fence") == "registry-v1"
            and metadata.get("launch_started") != "1"
            and not metadata.get("launch_outcome")
            and recover_unstarted_attempt(jobs, str(leg["attempt_id"]))
        ):
            return None
        if process.state != "live":
            return {
                **common,
                "exit_code": 70,
                "check": "failed",
                "launch_state": "failed",
                "reason": "existing-active-attempt-" + process.reason,
            }
        return {
            **common,
            "check": "ok",
            "launch_state": "existing",
            "reason": "existing-active-attempt",
            **noted,
        }
    if fields[1] == "done" and claimed == "1" and metadata.get("note") == "completed-review-blocking":
        # Identity above and the common terminal observer both have to agree;
        # neither a wrapper token nor a readable-looking path proves a result.
        from dispatch_attempt_policy import finished_verdict
        from dispatch_contract import evidence_digest, observe_terminal_review_failure
        from worker_bootstrap import attempt_outcome
        from review_source_subject import read_binding
        node = next((n for n in route.get("nodes", []) if n.get("id") == leg["node"]), None)
        try:
            outcome = attempt_outcome(route, metadata)
            artifact = Path(outcome["artifact"])
            if (not node or metadata.get("route_hash") != route.get("route_hash")
                    or not finished_verdict(fields[1], metadata)):
                raise ValueError("terminal-verdict-unverified")
            if read_binding(jobs, metadata, required=False) is None:
                if not metadata.get("review_input_digest"):
                    raise ValueError("review-subject-binding-missing")
                from review_input import read_binding as read_review_input
                read_review_input(jobs, metadata)
            observe_terminal_review_failure(route, node, str(leg["attempt_id"]), artifact,
                                            evidence_digest(artifact), lines)
        except (OSError, ValueError, KeyError, TypeError, DispatchContractError):
            return {**common, "exit_code": 70, "check": "failed", "launch_state": "failed",
                    "reason": "existing-terminal-review-unverified"}
        return {**common, "check": "ok", "launch_state": "existing",
                "reason": "existing-terminal-review", "review_verdict": "FAIL",
                "terminal_note": metadata["note"], "review_artifact": str(artifact), **noted}
    if (
        fields[1] == "done"
        and claimed == "1"
        and metadata.get("note") == "completed-marker"
    ):
        node = next(
            (
                candidate for candidate in route.get("nodes", [])
                if isinstance(candidate, dict) and candidate.get("id") == leg["node"]
            ),
            None,
        )
        marker_path = next(
            (
                candidate
                for candidate in (
                    root / "completion" / str(route["route_id"]) / f"{leg['node']}.json"
                    for root in dispatch_state_roots(agent_home, jobs)
                )
                if candidate.is_file()
            ),
            resolve_dispatch_state_root(agent_home, jobs)
            / "completion" / str(route["route_id"]) / f"{leg['node']}.json",
        )
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = None
        readiness_state = "unsettled"
        if (
            isinstance(node, dict)
            and isinstance(marker, dict)
            and completion_marker_is_current(route, node, marker_path, marker, jobs=jobs)
        ):
            readiness = completion_attempt_readiness(
                route, node, marker, jobs, registry_lines=lines
            )
            if readiness.state == "ready":
                return {
                    **common,
                    "check": "ok",
                    "launch_state": "existing",
                    "reason": "existing-completed-attempt",
                    **noted,
                }
            readiness_state = readiness.state
            terminal_reason = readiness.reason
        else:
            terminal_reason = "completion-marker-not-current"
        return {
            **common,
            "exit_code": 70,
            "check": "failed",
            "launch_state": "failed",
            "reason": "existing-completed-attempt-" + terminal_reason,
            "readiness_state": readiness_state,
        }
    return {
        **common,
        "exit_code": 70,
        "check": "failed",
        "launch_state": "failed",
        "reason": "existing-terminal-attempt-" + (metadata.get("note") or fields[1]),
    }


def current_completed_group_peers(jobs: Path, route: dict, nodes: list[dict], group: str,
                                  agent_home: Path, prompt_text: str) -> dict[str, dict]:
    """Find current legacy design owner-closures before charging pending legs.

    A solo route's review group (`one_shot_review_node_ids`) also reuses a leg that passed and whose
    pass still describes the current source: restarting the group for the legs that did not finish
    must not judge the same bytes again, since every judgment counts as a round of that leg's own
    lineage. A leg whose source changed since, that blocked, or that ended without a verdict is not
    reused, and no other kind of route reuses a pass this way.

    A leg the owner completed itself (`complete --inline`, after its two verdict-less rounds) is finished and
    owes no round while that completion describes the current content; beside it, in a group of any kind,
    every other leg that finished on that content is kept too."""
    design = route.get("capability") == "autopilot-design" and group == "visual-verify"
    from route_form import one_shot_review_node_ids
    solo_review = bool(nodes) and {str(node["id"]) for node in nodes} <= set(one_shot_review_node_ids(route))
    owner_completed = {str(node["id"]) for node in nodes
                       if DISPATCH_NODE.REVIEW_ROUND_CAP.current_completion(route, node, jobs, owner=True)}
    if not design and not solo_review and not owner_completed:
        return {}
    expected_assignment = "sha256:" + hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    try:
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise BatchError("batch-registry-unreadable", str(exc)) from exc
    rows_by_manifest: dict[str, list[tuple[list[str], dict[str, str]]]] = {}
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = parse_registry_metadata(fields[5])
        if (metadata.get("route_id") == route.get("route_id")
                and metadata.get("route_hash") == route.get("route_hash")
                and metadata.get("batch_group") == group
                and metadata.get("batch_manifest_sha256")):
            rows_by_manifest.setdefault(metadata["batch_manifest_sha256"], []).append((fields, metadata))
    if not rows_by_manifest:
        return {}
    node_ids = {str(node["id"]) for node in nodes}
    from recovery_history import RecoveryHistoryError, read_batch_input
    peers: dict[str, dict] = {}
    roots = dispatch_state_roots(agent_home, jobs)
    for digest, rows in rows_by_manifest.items():
        try:
            # A batch that started only the legs left beside a finished one holds just their rows.
            payload = read_batch_input(jobs, [metadata for _fields, metadata in rows], source_route=route,
                group=group, complete=design and not owner_completed, node_ids=node_ids)
            manifest, verified_digest, leg_digests = verify_manifest(payload["manifest"])
        except (RecoveryHistoryError, ReplicaBatchContractError, BatchError, KeyError, TypeError, ValueError):
            continue
        if verified_digest != digest or (manifest.get("parallel_group") or manifest.get("replica_group")) != group:
            continue
        def peer(fields, metadata, member, **more):
            return {"attempt_id": member["attempt_id"], "fields": fields, "metadata": metadata,
                    "manifest": manifest, "member": member, "manifest_digest": verified_digest,
                    "leg_digest": leg_digests[member["attempt_id"]], **more}

        for member in manifest["members"]:
            # The leg's last registered attempt keeps its seat in the group; the owner's completion finished it.
            own = [row for row in rows if row[1].get("attempt_id") == member["attempt_id"]]
            if member["route_node"] in owner_completed and len(own) == 1:
                peers[member["route_node"]] = peer(*own[0], member, owner_completed=True)
        if any(member.get("assignment_sha256") != expected_assignment
               for member in manifest.get("members", [])):
            continue
        row_by_attempt: dict[str, list[tuple[list[str], dict[str, str]]]] = {}
        for fields, metadata in rows:
            row_by_attempt.setdefault(str(metadata.get("attempt_id", "")), []).append((fields, metadata))
        for member in manifest.get("members", []):
            node_id = str(member.get("route_node", ""))
            attempt_id = str(member.get("attempt_id", ""))
            exact = row_by_attempt.get(attempt_id, [])
            if node_id not in node_ids or node_id in owner_completed or len(exact) != 1:
                continue
            fields, metadata = exact[0]
            if fields[1] != "done" or metadata.get("note") != "completed-marker":
                continue
            node = next(item for item in nodes if str(item["id"]) == node_id)
            marker_path = next((root / "completion" / str(route["route_id"]) / f"{node_id}.json"
                                for root in roots
                                if (root / "completion" / str(route["route_id"]) / f"{node_id}.json").is_file()),
                               resolve_dispatch_state_root(agent_home, jobs)
                               / "completion" / str(route["route_id"]) / f"{node_id}.json")
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if marker.get("attempt_id") != attempt_id:
                continue
            # Beside a leg its owner completed every finished leg stays; else design keeps an owner-closure, solo a PASS.
            owner_closed = owner_closure_shape(marker) is not None
            if (not (owner_completed or (design if owner_closed else solo_review))
                    or not (owner_closed or verdict_pass(metadata))):
                continue
            if not completion_marker_is_current(route, node, marker_path, marker, jobs=jobs):
                continue
            readiness = completion_attempt_readiness(route, node, marker, jobs, registry_lines=lines)
            if readiness.state != "ready":
                reason = {"draining": "prior-attempt-still-live",
                          "unverifiable": "prior-attempt-unverifiable",
                          "unsettled": "round-unsettled"}.get(readiness.state,
                                                                    "prior-attempt-not-ready")
                raise BatchError(reason, f"node={node_id}:attempt={attempt_id}:{readiness.reason}")
            existing = peers.get(node_id)
            candidate = peer(fields, metadata, member, owner_closed=owner_closed)
            if existing and existing["attempt_id"] != attempt_id:
                raise BatchError("batch-current-peer-ambiguous", node_id)
            peers[node_id] = candidate
    return peers


def batch_receipt(
    *,
    args: argparse.Namespace,
    lifecycle: str,
    independence: str,
    required_axes: list[str],
    realized_axes: list[str],
    degradation_reason: str,
    legs: list[dict[str, object]],
    results: list[dict[str, object]],
    admitted: int,
    interrupted_signal: int = 0,
    selection_diagnostics: dict[str, object] | None = None,
) -> tuple[dict[str, object], bool]:
    order = {str(leg["attempt_id"]): index for index, leg in enumerate(legs)}
    results.sort(key=lambda leg: order[str(leg["attempt_id"])])
    from model_profile import model_identity
    observed_identities = []
    for result in results:
        raw = result.get("model")
        identity = model_identity(raw) if isinstance(raw, str) else ""
        observed_identities.append(identity if identity != "-" else "")
    if (len(results) == 2 and all(observed_identities)
            and observed_identities[0] != observed_identities[1] and "model" not in realized_axes):
        realized_axes.append("model")
    if selection_diagnostics is not None:
        realized = {}
        for result in results:
            entry = {key: result.get(key, "-") for key in
                     ("model_profile", "model", "model_source", "model_diversity", "model_diversity_from")}
            if result.get("model_hint") == "differs":
                entry["model_hint"] = "differs"
            realized[str(result.get("node", result.get("route_node", "-")))] = entry
        selection_diagnostics["model_diversity_realized"] = realized
    started_count = sum(leg.get("launch_state") == "started" for leg in results)
    existing_count = sum(leg.get("launch_state") == "existing" for leg in results)
    success = (
        not interrupted_signal
        and len(results) == len(legs)
        and started_count + existing_count == len(legs)
    )
    if interrupted_signal:
        state = "interrupted"
    elif not success:
        state = "partial-failure"
    elif existing_count:
        state = "idempotent-existing" if not started_count else "idempotent-mixed"
    else:
        state = "launched"
    receipt = {
        "schema_version": 2,
        "state": state,
        "action": "start",
        # Mirror the direct start receipt at the batch boundary.  A freshly
        # launched batch is resumable only when every exact child wrapper
        # supplied the complete literal launch triplet; registry metadata and
        # aggregate counts are corroboration, never substitutes.
        "registered": int(
            success and all(leg.get("registered") == "1" for leg in results)
        ),
        "started": int(
            success and all(leg.get("started") == "1" for leg in results)
        ),
        "child_spawned": int(
            success and all(leg.get("child_spawned") == "1" for leg in results)
        ),
        "parallel_group": args.parallel_group,
        "replica_group": args.parallel_group,
        "independence": independence,
        "required_independence_axes": required_axes,
        "effective_required_independence_axes": effective_independence_axes(required_axes),
        "realized_independence_axes": realized_axes,
        "degradation_reason": degradation_reason,
        "concurrent_launch": int(started_count == len(legs)),
        "launch_lifecycle": lifecycle,
        "requested": len(legs),
        "admitted": admitted,
        "newly_started": started_count,
        "existing": existing_count,
        "legs": results,
        # fm M5 / alt M3 symmetry: `stage-dispatch-fallback.py` prints
        # `sole_gate=<value>` as a top-level receipt field, so a consumer must
        # be able to read the same key at the same level here instead of
        # digging into `selection_diagnostics`. A group with no sealed
        # harness_policy reports `not-applicable`, the same word the fallback
        # path uses (D8-①/④), never a silently optimistic "ok".
        "sole_gate": str(
            (selection_diagnostics or {}).get("sole_gate") or "not-applicable"
        ),
    }
    if any(result.get("review_verdict") == "FAIL" for result in results):
        receipt["review_verdict"] = "FAIL"
    if selection_diagnostics is not None:
        receipt["selection_diagnostics"] = selection_diagnostics
    if interrupted_signal:
        receipt["signal"] = interrupted_signal
    return receipt, success


def _bind_subdivision_sessions(
    manifest_sessions: list[dict[str, object]],
    nodes: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Bind each slice to its leg by declared key, never by list position (N1).

    `assign_harnesses` returns legs in `nodes` order while the manifest's session
    order is whatever its author wrote. Zipping the two by index means a manifest
    written in a different order silently hands a slice's `fixed_files` to the
    wrong leg -- a disjointness proof that no longer describes what will run.
    A count check cannot see this. Every session must therefore name its leg
    (`node`, or `leg_index` as the positional spelling), and a session that
    names neither is a typed refusal rather than an assumed position.
    """
    node_ids = [str(node["id"]) for node in nodes]
    bound: dict[str, dict[str, object]] = {}
    for offset, session in enumerate(manifest_sessions):
        declared = session.get("node")
        if declared is None:
            index = session.get("leg_index")
            if isinstance(index, bool) or not isinstance(index, int):
                raise BatchError(
                    "subdivision-manifest-session-leg-unbound",
                    f"session={session.get('subsession_id') or offset}",
                )
            if not 0 <= index < len(node_ids):
                raise BatchError(
                    "subdivision-manifest-session-leg-unknown",
                    f"leg_index={index}:legs={len(node_ids)}",
                )
            declared = node_ids[index]
        declared = str(declared)
        if declared not in node_ids:
            raise BatchError(
                "subdivision-manifest-session-leg-unknown",
                f"node={declared}",
            )
        if declared in bound:
            raise BatchError(
                "subdivision-manifest-session-leg-duplicate",
                f"node={declared}",
            )
        bound[declared] = session
    missing = [node_id for node_id in node_ids if node_id not in bound]
    if missing:
        raise BatchError(
            "subdivision-manifest-session-leg-unbound",
            f"legs={','.join(missing)}",
        )
    return [bound[node_id] for node_id in node_ids]


def _record_failed_legs(route, results, agent_home):
    """Record failed receipt legs once, after receipt assembly, without changing it."""
    paths = []
    for leg in results:
        if leg.get("check") != "failed" and leg.get("launch_state") != "failed":
            continue
        path = record_degradation(
            route_id=route.get("route_id"), route_node=leg.get("node"),
            route_hash=route.get("route_hash"), dispatch_depth=2,
            fallback_hop=leg.get("hop"), execution_surface="registered-headless",
            writer="dispatch-batch.py", kind="leg-failure",
            parallel_group=leg.get("parallel_group"),
            parallel_leg_index=leg.get("parallel_leg_index"),
            parallel_leg_count=leg.get("parallel_leg_count") or len(results),
            attempt_id=leg.get("attempt_id"), exit_code=leg.get("exit_code"),
            launch_state=leg.get("launch_state"), harness=leg.get("adapter") or leg.get("harness"),
            reason=leg.get("reason") or "leg-failure",
            detail=leg.get("detail") or "",
        )
        if path:
            paths.append(path)
    return paths[-1] if paths else None


def adopt_self_parent(args: argparse.Namespace, self_slug: str) -> None:
    """Use this session's own name as the parent.

    A ``--parent`` that differs from ``AGENT_DISPATCH_SELF_SLUG`` is a typo or
    a stale name; the session's own name is the one every leg is bound to, so
    it is used with one plain notice instead of a refusal.
    """
    if args.parent != self_slug:
        print(
            f"notice: --parent {args.parent} is not this session's name; "
            f"using {self_slug} (from AGENT_DISPATCH_SELF_SLUG).",
            file=sys.stderr, flush=True,
        )
        args.parent = self_slug


def _run_subdivision_batch_admission(args: argparse.Namespace, route: dict[str, object]) -> int:
    """SD-119 R4: dedicated admission surface for a node with no `parallel_group`
    membership (`SUBDIVISION_ADMISSION.has_route_leg_group` is false). Deliberately
    does not call `parallel_nodes` (A-1) -- the whole point is that the sole
    subdivision-permitted node never has 2..4 realized legs to find there.
    """

    node = SUBDIVISION_ADMISSION.route_node(route, args.parallel_group)
    agent_home = resolve_agent_home()
    jobs = resolve_global_registry(
        agent_home,
        str(args.jobs) if args.jobs else os.environ.get("AGENT_DISPATCH_JOBS"),
        2,
        args.action,
    ).path
    self_slug = os.environ.get("AGENT_DISPATCH_SELF_SLUG", "")
    parent_attempt = os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", "")
    if not self_slug or not parent_attempt:
        raise BatchError("parent-identity-mismatch", f"parent={args.parent} self={self_slug or '-'}")
    adopt_self_parent(args, self_slug)
    artifact_root = Path(
        os.environ.get("AGENT_ARTIFACT_ROOT", str(agent_home / ".agent_reports"))
    )
    governor = ROOT / "utilities" / "model-worker-governor.py"
    governor_root = resolve_model_governor_root(artifact_root)
    try:
        # F-3 narrowed by SD-103: only a non-worktree-base slice is refused
        # here -- see `raise_if_parallel_entry_fail_closed` in
        # subdivision_batch_admission.py.
        SUBDIVISION_ADMISSION.raise_if_parallel_entry_fail_closed(args.subdivision_manifest)
        admission = SUBDIVISION_ADMISSION.admit_batch(
            route=route, node=node, manifest_path=args.subdivision_manifest,
            governor=governor, governor_root=governor_root, reserve=reserve_plain_slots,
            jobs=args.jobs,
        )
    except SUBDIVISION_ADMISSION.SubdivisionAdmissionError as exc:
        print(json.dumps({
            "schema_version": 1,
            "state": "subdivision-batch-refused",
            "action": args.action,
            "parallel_group": args.parallel_group,
            "reason": exc.reason,
            "detail": exc.detail,
            "admitted_rows": 0,
            "admitted_models": 0,
            "next_action": _single_session_next_action(args, route),
        }, separators=(",", ":"), sort_keys=True))
        return 0
    if args.action == "dry-run":
        print(json.dumps({
            "schema_version": 1,
            "state": "subdivision-batch-admitted",
            "action": args.action,
            "registered": 0, "started": 0, "child_spawned": 0,
            "next_step": "dry run: nothing was registered or started; rerun with --start to launch",
            "parallel_group": args.parallel_group,
            "reservation_identity": admission.reservation_identity,
            "slice_count": len(admission.sessions),
        }, separators=(",", ":"), sort_keys=True))
        return 0
    results = SUBDIVISION_ADMISSION.start_admitted_batch(
        # start_admitted_batch performs only a subprocess-boundary precheck;
        # the adapter owns the actual jobs.log.lock terminal-claim fence.
        admission, parent=args.parent, jobs=jobs,
        governor_reservation_env=GOVERNOR_RESERVATION_ENV,
    )
    receipt = {
        "schema_version": 1,
        "state": "subdivision-batch-started",
        "action": args.action,
        "parallel_group": args.parallel_group,
        "reservation_identity": admission.reservation_identity,
        "slice_count": len(admission.sessions),
        "sessions": results,
    }
    if getattr(args, "slices", None):
        receipt["chain_manifest"] = str(args.subdivision_manifest)
        utility = worker_utility(os.environ.get("AGENT_HOME") or ROOT, "capability-route.py")
        receipt["next_command"] = (
            f"{utility} complete --route {args.route} "
            f"--node {args.parallel_group} --jobs {jobs} "
            f"--subsession-manifest {args.subdivision_manifest} --evidence <stage evidence>"
        )
    print(json.dumps(receipt, separators=(",", ":"), sort_keys=True))
    return 0 if all(row.get("started") for row in results) else 1


def _single_session_next_action(args: argparse.Namespace, route: dict[str, object]) -> str:
    return SUBDIVISION_ADMISSION.single_session_next_action(
        args.route, args.parallel_group, args.slug_prefix, args.parent
    )


def _single_session_receipt(
    args: argparse.Namespace, route: dict[str, object], reason: str, detail: str = "",
    *, ledger: bool = False,
) -> int:
    """The typed single-session descent of the one-command path. Every caller
    runs before admission: no slot is reserved, no row written, no child made."""

    if ledger:
        record_degradation(
            route_id=route.get("route_id"), route_node=args.parallel_group,
            route_hash=route.get("route_hash"), dispatch_depth=2,
            fallback_hop=None, execution_surface="registered-headless",
            writer="dispatch-batch.py", kind="degradation",
            reason="subdivision-disjointness-unproven",
            detail=f"{reason}:{detail}"[:512] if detail else reason,
        )
    receipt = {
        "schema_version": 2,
        "state": "single-session-required",
        "action": args.action,
        "parallel_group": args.parallel_group,
        "replica_group": args.parallel_group,
        "reason": reason,
        "next_action": _single_session_next_action(args, route),
    }
    if detail:
        receipt["detail"] = detail
    print(json.dumps(receipt, separators=(",", ":"), sort_keys=True))
    return 0


def _run_slices(args: argparse.Namespace, route: dict[str, object]) -> int:
    """One command from a plan's `slices` block to started parallel slices; any
    reason it cannot is the ordinary single-session descent (exit 0)."""

    try:
        slices = SUBDIVISION_ADMISSION.read_slices(args.slices)
    except StageSessionError as exc:
        reason, _, detail = str(exc).partition(":")
        return _single_session_receipt(args, route, reason, detail, ledger=True)
    if slices is None:
        return _single_session_receipt(args, route, "plan-declared-no-slices")
    if not os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"):
        return _single_session_receipt(args, route, "parent-attempt-id-absent")
    agent_home = resolve_agent_home()
    jobs = resolve_global_registry(
        agent_home,
        str(args.jobs) if args.jobs else os.environ.get("AGENT_DISPATCH_JOBS"),
        2,
        args.action,
    ).path
    chain_id = SUBDIVISION_ADMISSION.current_slice_chain_id(
        str(route.get("route_id") or ""), args.parallel_group, slices, Path(jobs),
    )
    manifest_path = (
        Path(jobs).parent / "subdivision" / str(route.get("route_id")) / f"{chain_id}.json"
    )
    try:
        SUBDIVISION_ADMISSION.plan_slices(
            route_path=args.route.resolve(), node_id=args.parallel_group,
            slices_path=Path(args.slices), output_path=manifest_path,
            worktree=args.worktree, jobs=Path(jobs),
        )
    except StageSessionError as exc:
        return _single_session_receipt(
            args, route, "subdivision-disjointness-unproven", str(exc), ledger=True
        )
    args.subdivision_manifest = manifest_path
    return _run_subdivision_batch_admission(args, route)



def leg_launch_brief(leg, leg_count, group):
    """The one line that says which leg reads the shared batch instruction.

    The owner writes one instruction for every leg of a parallel group. A node name inside it
    that is not the leg's own names a sibling's work. The sealed batch input and the assignment
    digest keep the owner's raw text byte for byte (the reservation, a resume and every adapter
    hash the same bytes); this line rides the unhashed recovery-brief channel, built from the leg
    alone so a resume or a reseal produces the same line. A single-leg batch has nothing to tell apart.
    """
    if leg_count < 2:
        return ""
    return (f"This leg is node `{leg['node']}` (parallel group `{group}`, "
            f"leg {leg.get('parallel_leg_index')}). The shared batch instruction applies to this node; "
            "a node name in it that is not yours names a sibling leg's work, not a reason to stop.")


def node_launch_command(*, route_path, leg, parent, prompt_text, reviewed_evidence, jobs,
                        parent_attempt, log_dir, lifecycle, qa):
    """The dispatch-node.py argv for one admitted leg.

    `--qa` is dispatch-node.py's own option and goes before the `--` separator: after it
    the flag is a protected adapter argument and the node refuses the launch
    (dispatch-generated-argument-override). Omitted when unset, so dispatch-node.py's
    wrapper derives it from --intensity (dispatch_mode_contract.resolve_qa)."""
    command = [
        sys.executable,
        str(ROOT / "utilities" / "dispatch-node.py"),
        "--route", str(route_path),
        "--node", str(leg["node"]),
        "--adapter", str(leg["adapter"]),
        "--action", "start",
        "--slug", str(leg["slug"]),
        "--parent", parent,
        "--prompt-text", prompt_text,
        *(["--reviewed-evidence", reviewed_evidence] if reviewed_evidence else []),
        "--attempt-id", str(leg["attempt_id"]),
        *( ["--producer-generation", str(leg["producer_generation"])]
           if leg.get("producer_generation") is not None else []),
        *( ["--pair-model-profile", str(leg["pair_model_profile"])]
           if leg.get("pair_model_profile") else []),
        "--jobs", str(jobs),
        *(["--qa", qa] if qa else []),
        "--",
        "--parent-attempt-id", parent_attempt,
        *(["--log-dir", str(log_dir)] if log_dir is not None else []),
        "--launch-lifecycle", lifecycle,
        "--fallback-hop", str(leg["hop"]),
        "--fallback-ordinal", str(leg["ordinal"]),
    ]
    return command

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", type=Path, help="default: this owner's current route")
    parser.add_argument("--parallel-group")
    parser.add_argument("--replica-group")
    parser.add_argument("--action", choices=("dry-run", "start"), default="dry-run")
    parser.add_argument("--start", dest="action", action="store_const", const="start",
                        help="same as --action start")
    parser.add_argument("--slug-prefix", help="default: the parent")
    parser.add_argument("--parent", help="default: this session's own name (AGENT_DISPATCH_SELF_SLUG)")
    parser.add_argument("--qa", default=None)
    parser.add_argument("--jobs", type=Path)
    parser.add_argument("--log-dir", type=Path)
    parser.add_argument(
        "--prompt-text",
        default=DEFAULT_PROMPT,
    )
    parser.add_argument("--allow-degraded-independence", action="store_true")
    parser.add_argument(
        "--subdivision-manifest",
        help="optional SD-103 parallel subdivision manifest; a disjointness "
        "violation falls back to a single session instead of raising",
    )
    parser.add_argument(
        "--slices",
        type=Path,
        help="plan .md with one `slices` block (or a JSON slice list): build, admit and "
        "start the parallel execute slices in one command; when it cannot, print the "
        "single-session receipt",
    )
    parser.add_argument(
        "--worktree",
        type=Path,
        help="with --slices: the route cwd or a linked worktree of the same repository "
        "(default: the caller's worktree when it qualifies, else the route cwd)",
    )
    parser.add_argument(
        "--continuation",
        type=Path,
        help="official partial_group_continuation authorizing one exact gap replacement",
    )
    from review_input import add_arguments, resolve_input, is_review_node
    add_arguments(parser)
    args = parser.parse_args(argv)
    if args.route is None:
        from owner_route_binding import OwnerRouteBindingError, default_owner_route_file
        try:
            args.route = Path(default_owner_route_file(args.jobs))
        except OwnerRouteBindingError as exc:
            print(f"check=failed\nreason={exc}\ndetail=name the route with --route\nchild_spawned=0")
            return 64
    args.parent = args.parent or os.environ.get("AGENT_DISPATCH_SELF_SLUG") or ""
    args.slug_prefix = args.slug_prefix or args.parent
    if args.parallel_group and args.replica_group and args.parallel_group != args.replica_group:
        parser.error("--parallel-group and --replica-group aliases must match")
    args.parallel_group = args.parallel_group or args.replica_group
    if not args.parallel_group:
        parser.error("one of --parallel-group or --replica-group is required")
    args.replica_group = args.parallel_group
    if args.action == "start" and select_launch_lifecycle() == FOREGROUND_SCOPED:
        # First line of a foreground start: the legs run inside this call.
        print(FOREGROUND_NOTICE, file=sys.stderr, flush=True)

    agent_home = None
    route: dict[str, object] = {}
    continuation_record: dict[str, object] | None = None
    partial: dict[str, object] | None = None
    partial_lineage: dict | None = None
    try:
        route_path = args.route.resolve()
        route = load_route(route_path, args.action)
        if (
            args.slices is not None
            and args.continuation is None
            and not SUBDIVISION_ADMISSION.has_route_leg_group(route, args.parallel_group)
        ):
            return _run_slices(args, route)
        if (
            getattr(args, "subdivision_manifest", None)
            and args.continuation is None
            and not SUBDIVISION_ADMISSION.has_route_leg_group(route, args.parallel_group)
        ):
            # SD-119 R4: the sole subdivision-permitted node (`execute`) never
            # has 2..4 realized `parallel_group` legs (A-1), so `parallel_nodes`
            # is never reached for this call -- the dedicated admission surface
            # is the only path in. A manifest bound to an existing SD-89 group
            # (has_route_leg_group true) keeps using the legacy path below
            # unchanged, so `test_g7_subdivision_manifest_session_count_must_
            # match_group_width` and friends see no behavior change.
            return _run_subdivision_batch_admission(args, route)
        nodes = parallel_nodes(route, args.parallel_group)
        if args.continuation is not None:
            continuation_record, partial = load_partial_continuation(
                args.continuation,
                route,
                args.parallel_group,
                args.action,
            )
            partial = {
                **partial,
                "continuation_id": continuation_record["continuation_id"],
            }
        if getattr(args, "subdivision_manifest", None):
            node = next(
                (candidate for candidate in nodes if candidate.get("id") == args.parallel_group),
                None,
            ) or nodes[0]
            def _record(route_id, route_node, detail):
                record_degradation(
                    route_id=route_id, route_node=route_node,
                    route_hash=route.get("route_hash"), dispatch_depth=2,
                    fallback_hop=None, execution_surface="registered-headless",
                    writer="dispatch-batch.py", kind="degradation",
                    reason="subdivision-disjointness-unproven",
                    detail=str(detail)[:512],
                )
            _manifest, _reason = validate_subdivision_or_fallback(
                args.subdivision_manifest, route=route, node=node, record=_record
            )
            args.subdivision_fallback = _reason is not None
            if args.subdivision_fallback:
                # G7: typed single-session descent. The manifest could not be
                # proven disjoint/in-scope (the fallback ledger row was already
                # recorded above); this admission never becomes a 2..4-way
                # replica batch. dispatch-batch.py's whole pipeline (build_manifest,
                # independence axes, quality-peer gating) is structurally a
                # 2..4-way contract, so a fallback exits here with a typed
                # receipt instead of forcing a 1-leg batch through it -- the
                # caller runs the node as one ordinary (non-batch) session.
                print(json.dumps({
                    "schema_version": 2,
                    "state": "single-session-required",
                    "action": args.action,
                    "parallel_group": args.parallel_group,
                    "replica_group": args.parallel_group,
                    "reason": "subdivision-disjointness-unproven",
                }, separators=(",", ":"), sort_keys=True))
                return 0
            else:
                manifest_sessions = _manifest["sessions"]
                if len(manifest_sessions) != len(nodes):
                    raise BatchError(
                        "subdivision-manifest-session-count-mismatch",
                        f"sessions={len(manifest_sessions)}:legs={len(nodes)}",
                    )
                args.subdivision_manifest_sessions = _bind_subdivision_sessions(
                    manifest_sessions, nodes
                )
                # anchor M3: the post-hoc diff-scope audit at the stage gate is
                # only slice attribution if it can subtract the worktree state
                # at admission. Record it here, keyed by manifest hash, so a
                # resumed admission recovers the original start state.
                ROUTE_MODULE.record_subdivision_baseline(
                    route, str(node["id"]), _manifest, jobs=args.jobs
                )
        parent_identity = DISPATCH_NODE.current_parent_identity()
        if parent_identity is None:
            raise BatchError("parent-runtime-identity-missing")
        agent_home = resolve_agent_home()
        jobs = resolve_global_registry(
            agent_home,
            str(args.jobs) if args.jobs else os.environ.get("AGENT_DISPATCH_JOBS"),
            2,
            args.action,
        ).path
        if partial is None and args.action == "start":
            continuation_record, partial = discover_unstarted_partial_group(
                jobs, route, nodes, args.parallel_group, route_file=args.route)
        producer_admission = {"managed": False, "generation": None,
                              "pending": False, "current_attempt_ids": {}}
        if partial is None:
            try:
                producer_admission = ROUTE_MODULE.producer_revision_admission(route, nodes, jobs)
            except ValueError as exc:
                raise BatchError(getattr(exc, "reason", str(exc)), str(exc)) from exc
        producer_managed = bool(producer_admission.get("managed"))
        producer_generation = (str(producer_admission["generation"])
                                if producer_managed else None)
        producer_current_attempt_ids = producer_admission.get("current_attempt_ids") or {}
        producer_historical_attempts = frozenset()
        if producer_managed and partial is None:
            producer_historical_attempts = producer_prior_attempt_ids(
                jobs, route, nodes, args.parallel_group,
                os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", ""), producer_generation,
                producer_current_attempt_ids,
            )
        if args.log_dir is not None:
            args.log_dir = validate_dispatch_log_dir(jobs, args.log_dir)
        args.review_inputs = {}
        current_group_peers = (current_completed_group_peers(
            jobs, route, nodes, args.parallel_group, agent_home, args.prompt_text)
            if partial is None else {})
        reusable_peers = current_group_peers

        def admit_pending(reusable, *, preview=False):
            # C-14: dispatch-node.py caps plan-check/impl-review/test rounds, but a
            # realized parallel_group leg bypasses that wrapper entirely -- check
            # every capped leg here too, before the atomic reservation, so one leg
            # over budget refuses the whole group (child 0), not just that leg.
            # SD-153: `admit_round` (budget half) is the one admission decision
            # every registered launch surface reads -- this pre-check and
            # dispatch-node.py's own admission (which the leg launch below still
            # goes through) must agree, so this no longer keeps its own
            # `len(prior)+1 > max_round` comparison.
            admissions, errors = {}, {}
            for capped_node in pending_round_admission_nodes(nodes, reusable):
                capped_node_id = str(capped_node["id"])
                if not DISPATCH_NODE.REVIEW_ROUND_CAP.is_round_capped_node(capped_node):
                    continue
                if capped_node_id in reusable:
                    # Exact current completion/readiness was proved above. It is
                    # already a completed group peer and owes no new verdict budget.
                    continue
                if partial is not None and capped_node_id != str(partial["gap_leg_id"]):
                    # The sealed PASS peers are historical inputs to the partial
                    # replacement; they do not need a fresh round admission.
                    continue
                admission_options = ({"record_auto_revisions": False}
                                     if preview or args.action == "dry-run" else {})
                admission = DISPATCH_NODE.admit_round(
                    route, capped_node, jobs,
                    owner_attempt_id=os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"),
                    reviewed_evidence=args.reviewed_evidence if is_review_node(capped_node) else None,
                    **admission_options,
                )
                admissions[capped_node_id] = admission
                budget = admission.budget
                choice = decide_continuation(route, action="round", node=capped_node, facts={"budget": budget})
                if not choice.allowed:
                    error = BatchError(choice.reason,
                        f"route_id={route['route_id']} route_node={capped_node_id} "
                        f"effective_intensity={route['effective_intensity']} "
                        f"round={budget.next_round} max_round={budget.cap}",
                        route_node=capped_node_id)
                    error.next_action, error.retry_when = choice.next_action, choice.retry_when
                    # Exhaustion can still return an exact successful group. All
                    # identity/input/readiness checks below must prove that replay
                    # before any reservation or input publication. Other refusals
                    # (especially live/unsettled) keep their original priority.
                    if (budget.state not in {"exhausted", "blocked-live", "review-correction-required"}
                            or (budget.state == "exhausted" and admission.requires_next_round)):
                        raise error
                    errors[capped_node_id] = error
            return admissions, errors

        def unfinished_for(admissions):
            return unfinished_batch_input(
                jobs, route, nodes, args.parallel_group,
                os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", ""), args.prompt_text,
                admissions, route_file=route_path,
                producer_managed=producer_managed,
                producer_generation=producer_generation,
                current_attempt_ids=producer_current_attempt_ids,
                finished={node_id: peer["attempt_id"] for node_id, peer in current_group_peers.items()})

        # A leg the owner completed itself can start no more: nothing below asks for its admission.
        owner_completed = {node_id: peer for node_id, peer in reusable_peers.items() if peer.get("owner_completed")}
        # A start beside nothing but design's old owner-closures keeps its own binding proof.
        keeps_finished = any(not peer.get("owner_closed") for peer in reusable_peers.values())
        resumed = None
        if keeps_finished:
            # Finished legs are kept only when no sealed batch of the group was left unfinished. A start cut short
            # (a member reserved but never claimed, or absent from the registry) is resumed first, whole: of its
            # members only a leg that finished before it, or that its owner completed, stays kept.
            def unfinished_probe(preview):
                return unfinished_for(admit_pending(owner_completed, preview=preview)[0])
            try:
                resumed = unfinished_probe(True)
            except (BatchError, DispatchContractError, DISPATCH_NODE.DispatchNodeError, ValueError, OSError,
                    subprocess.SubprocessError):
                # A preview that could not read the history has shown nothing: the real read looks for that batch
                # (its own failure is what `main` reports), and the passed legs stay reused when it finds none.
                resumed = unfinished_probe(False)
            if resumed is not None:
                digest = verify_manifest(resumed["manifest"])[1]
                reusable_peers = {node_id: peer for node_id, peer in reusable_peers.items()
                                  if node_id in owner_completed or peer["manifest_digest"] != digest}
        round_admissions, round_errors = admit_pending(reusable_peers)
        closure = {node_id: admission.closure_harness for node_id, admission in round_admissions.items()
                   if getattr(admission, "closure_harness", None)}
        closure_kw = {"closure_harnesses": closure} if closure else {}
        replay_budget_errors = []
        unfinished_input = (None if partial is not None or reusable_peers and resumed is None
                            else unfinished_for(round_admissions))
        for node_id, error in round_errors.items():
            admission = round_admissions[node_id]
            if unfinished_input is not None and args.action == "start":
                member = next(m for m in unfinished_input["manifest"]["members"]
                              if m["route_node"] == node_id)
                # Only an existing exact member may bypass fresh-round
                # exhaustion/live admission. Its process/readiness is checked
                # below; absent members still owe the common budget.
                if (member["attempt_id"] in admission.current_attempt_ids
                        and admission.budget.state in {"blocked-live", "exhausted", "review-correction-required"}
                        and (admission.budget.state == "blocked-live"
                             or not admission.requires_next_round)):
                    continue
            if (args.action == "start" and admission.budget.state == "exhausted"
                    and not admission.requires_next_round):
                replay_budget_errors.append(error)
            else:
                raise error
        next_generation = any(admission.requires_next_round
                              for admission in round_admissions.values())
        if unfinished_input is None and next_generation and replay_budget_errors:
            raise replay_budget_errors[0]
        # One admission-selected exclusion feeds both raw history readers.
        # Replay retains current physical members (and their original manifest).
        historical_batch_attempts = frozenset().union(*(
            admission.physical_attempt_ids - (
                frozenset(m["attempt_id"] for m in unfinished_input["manifest"]["members"])
                if unfinished_input is not None else
                # Beside kept legs every other leg starts anew, so each earlier attempt of it is history.
                frozenset() if next_generation or keeps_finished and reusable_peers
                else admission.current_attempt_ids)
            for admission in round_admissions.values()
        )) | producer_historical_attempts
        prior_input = unfinished_input or (None if partial is not None or reusable_peers else prior_batch_input(
            jobs, route, nodes, args.parallel_group,
            os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", ""), args.prompt_text,
            prior_attempt_ids=historical_batch_attempts,
            producer_managed=producer_managed,
            producer_generation=producer_generation,
            current_attempt_ids=producer_current_attempt_ids))
        if prior_input is not None:
            assignments = prior_batch_assignments(prior_input, route, nodes, parent_identity)
            independence = "persona"
            diagnostics = {"allocation_source": "sealed-launch-input", "degradation_cause": "",
                           "sole_gate": "not-applicable"}
        elif partial is not None:
            partial_input = partial_batch_input(jobs, route, nodes, partial)
            assignments = partial_source_assignments(
                jobs, route, nodes, partial, parent_identity
            )
            # Successful peers retain their sealed placement and consume no
            # fresh capacity. Reallocating the whole group could reject a dead
            # gap merely because its successful sibling's backend is now busy.
            families = sorted({adapter for _, adapter, _, _ in assignments})
            independence = "persona"
            diagnostics = {"families_considered": families, "usable_families": families,
                           "family_exclusions": {}, "capacity": {},
                           "degradation_cause": "", "sole_gate": "not-applicable",
                           "allocation_source": "sealed-source-manifest"}
            partial_lineage = partial_gap_lineage(jobs, partial, widened=args.continuation is None)
            if partial_lineage["widened"] and partial_lineage["end"] in {"live", "unverifiable"}:
                raise gap_wait_error(partial_lineage["end"], str(partial["gap_leg_id"]))
            sealed = partial_lineage["seal"]
            if partial_lineage["reassign"] and (sealed is None or "replacement_harness" in sealed):
                # The gap died on its harness, or a successor ended without a
                # result. Keep the peers on their realized tuples and place only
                # the gap again, without the harnesses it died on.
                gap_id = str(partial["gap_leg_id"])
                if sealed is not None:
                    gap_node = next(node for node in nodes if str(node["id"]) == gap_id)
                    selected = DISPATCH_NODE.resolve_checked_tuple(
                        route, gap_node, str(sealed["replacement_harness"]),
                        parent_identity=parent_identity)
                    placed = {gap_id: (str(sealed["replacement_harness"]),
                                       selected.fallback_hop, selected.ordinal)}
                else:
                    chosen, independence, diagnostics = assign_harnesses(
                        route, nodes, allow_degraded=args.allow_degraded_independence,
                        parent_identity=parent_identity, jobs=jobs,
                        recheck=args.action == "start",
                        fixed={str(node["id"]): (adapter, hop, ordinal)
                               for node, adapter, hop, ordinal in assignments
                               if str(node["id"]) != gap_id},
                        excluded={gap_id: {harness: partial_lineage["excluded_reasons"].get(harness, "")
                                           for harness in partial_lineage["excluded"]}}, **closure_kw)
                    placed = {gap_id: next((adapter, hop, ordinal)
                              for node, adapter, hop, ordinal in chosen
                              if str(node["id"]) == gap_id)}
                assignments = [
                    (node, *placed[str(node["id"])]) if str(node["id"]) in placed
                    else (node, adapter, hop, ordinal)
                    for node, adapter, hop, ordinal in assignments
                ]
                diagnostics = {**diagnostics, "allocation_source": "partial-gap-reassignment",
                               "gap_excluded_harnesses": partial_lineage["excluded"],
                               "gap_excluded_reasons": partial_lineage["excluded_reasons"],
                               "gap_successor_step": partial_lineage["step"]}
        elif reusable_peers and len(reusable_peers) == len(nodes):
            assignments = [
                (node, str(reusable_peers[str(node["id"])]["member"]["harness"]),
                 str(reusable_peers[str(node["id"])]["member"]["fallback_hop"]),
                 int(reusable_peers[str(node["id"])]["member"]["fallback_ordinal"]))
                for node in nodes
            ]
            independence = str(reusable_peers[str(nodes[0]["id"])]["manifest"].get("independence")
                               or "persona")
            diagnostics = {"allocation_source": "current-completion-group-reuse",
                           "degradation_cause": "", "sole_gate": "not-applicable",
                           "allocation": {}, "capacity": {}}
        elif reusable_peers:
            fixed = {
                node_id: (str(peer["member"]["harness"]),
                          str(peer["member"]["fallback_hop"]),
                          int(peer["member"]["fallback_ordinal"]))
                for node_id, peer in reusable_peers.items()
            }
            assignments, independence, diagnostics = assign_harnesses(
                route, nodes, allow_degraded=args.allow_degraded_independence,
                parent_identity=parent_identity, jobs=jobs, recheck=args.action == "start",
                fixed=fixed, **closure_kw,
            )
            diagnostics = {**diagnostics, "allocation_source": "current-completion-peer-reuse"}
        else:
            assignments, independence, diagnostics = assign_harnesses(
                route, nodes, allow_degraded=args.allow_degraded_independence,
                parent_identity=parent_identity, jobs=jobs, recheck=args.action == "start",
                **closure_kw,
            )
        self_slug = os.environ.get("AGENT_DISPATCH_SELF_SLUG", "")
        parent_attempt = os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", "")
        if not self_slug or not parent_attempt:
            raise BatchError("parent-identity-mismatch", f"parent={args.parent} self={self_slug or '-'}")
        adopt_self_parent(args, self_slug)
        from dispatch_contract import work_root_identity
        repo = work_root_identity(route["cwd"], route=route)
        resolve_live_parent_attempt(
            jobs,
            parent_slug=args.parent,
            repo=repo,
            worktree=str(route["cwd"]),
            expected_attempt_id=parent_attempt,
            expected_harness=parent_identity["parent_harness"],
            expected_transport=parent_identity["parent_transport"],
            expected_sandbox=parent_identity["parent_sandbox"],
        )
        gated_nodes = (
            {
                str(partial["gap_leg_id"])
            }
            if partial is not None
            else {str(node["id"]) for node, _, _, _ in assignments}
        )
        for node, _, _, _ in assignments:
            if str(node["id"]) not in gated_nodes:
                continue
            completion_marker_gate(
                str(route_path), str(node["id"]), args.action, agent_home, jobs,
                **({"attempt_id": next(m["attempt_id"] for m in unfinished_input["manifest"]["members"]
                                       if m["route_node"] == node["id"])}
                   if unfinished_input is not None else {}),
            )
    except (
        BatchError,
        DispatchContractError,
        DISPATCH_NODE.DispatchNodeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        reason = getattr(exc, "reason", "batch-validation-failed")
        detail = getattr(exc, "detail", str(exc))
        # M4: `degradation_reason` is the typed record of WHY a refusal happened
        # when the reason word alone does not say. AC 11's sole-gate refusal
        # raises `parallel-cross-harness-unavailable`, which reads as a shortage
        # of harness families; the sole-gate rule that actually refused it lived
        # only on the exception object and died here, leaving PRD 13.30.2's "no
        # silent path" with nothing typed anywhere in the cycle.
        extra = {"retry_when": exc.retry_when} if getattr(exc, "retry_when", "") else {}
        if reason in {"review-round-budget-exhausted", "review-verdictless-bound", "review-subject-unchanged"}:
            capped = next((n for n in nodes if n["id"] == getattr(exc, "route_node", None)), {})
            state = ("verdictless-bound" if reason == "review-verdictless-bound" else
                     "review-correction-required" if reason == "review-subject-unchanged" else "exhausted")
            extra.update(DISPATCH_NODE.review_budget_recovery_fields(capped.get("kind"), state, route=route, node=capped, jobs=jobs, route_file=args.route))
            if reason == "review-subject-unchanged":
                from worker_bootstrap import _lineage_rows, continuation_followup_fields, continuation_followup_text
                import review_round_cap
                try:
                    history = _lineage_rows(route, jobs)
                    facts = []
                    for candidate in nodes:
                        prior = review_round_cap.open_blocking_verdict(history.get(candidate["id"], ()), "review")
                        if prior:
                            data = continuation_followup_fields(route, candidate, prior, jobs, route_path)
                            if data:
                                facts.append(data)
                    if facts:
                        extra["recovery_hint"] = continuation_followup_text(facts)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
        # `ROUTE_STATE_REFUSAL_REASONS` membership, not literal reason
        # strings: the static guardian in `dispatch_completion_marker.test.py`
        # keeps the gate's own missing-dependency reason inside
        # `dispatch_contract.py` and the adapters' generic relay only.
        if reason in {
            "launch-runtime-root-mismatch",
            "launch-compatibility-tuple-required",
        } or reason in ROUTE_STATE_REFUSAL_REASONS:
            extra.update({
                "admitted": "0",
                "spawned": "0",
                "registered": "0",
                "started": "0",
                "child_spawned": "0",
            })
        # SD-154/B-2 (defect #2): a route-state refusal carries a supported
        # next action rather than descending toward inline. The review-budget
        # refusals above already have theirs from `review_budget_recovery_fields`.
        if reason in ROUTE_STATE_REFUSAL_REASONS and "next_action" not in extra:
            node_hint = getattr(exc, "route_node", None) or detail
            extra["next_action"] = getattr(exc, "next_action", None) or route_state_next_action(
                reason, detail, str(route_path), node_hint,
            )
        elif getattr(exc, "next_action", None) and "next_action" not in extra:
            extra["next_action"] = exc.next_action  # e.g. a same-command wait for a gap or its peer
        degradation_reason = getattr(exc, "degradation_reason", None)
        if degradation_reason:
            extra["degradation_reason"] = degradation_reason
        return fail(
            reason,
            78 if reason in PRELAUNCH_PROCESS_BLOCK_REASONS else 65,
            detail=detail,
            **extra,
        )

    lifecycle = select_launch_lifecycle()
    pair_profiles, pair_diagnostic = ({}, {"reason": "sealed-replay"})
    if prior_input is None and partial is None:
        pair_profiles, pair_diagnostic = _pair_model_proposals(
            assignments, route=route, source_root=ROOT, jobs=jobs)
    diagnostics["model_diversity_proposal"] = pair_diagnostic
    required_axes = list(nodes[0].get("parallel_independence_axes", ["perspective"]))
    effective_axes = effective_independence_axes(required_axes)
    realized_axes = []
    if len({adapter for _, adapter, _, _ in assignments}) >= 2:
        realized_axes.append("cross-harness")
    if len({str(node.get("model_profile")) for node, _, _, _ in assignments}) >= 2:
        realized_axes.append("model-profile")
    if len({str(node.get("perspective")) for node, _, _, _ in assignments}) == len(nodes):
        realized_axes.append("perspective")
    diagnostics["effective_required_independence_axes"] = effective_axes
    diagnostics["independence_axis_delta"] = [
        axis for axis in effective_axes if axis not in realized_axes
    ]
    degradation_reason = ""
    assignment_digest = "sha256:" + hashlib.sha256(
        args.prompt_text.encode("utf-8")
    ).hexdigest()
    manifest_sessions = getattr(args, "subdivision_manifest_sessions", None)
    legs = []
    for leg_index, (node, adapter, hop, ordinal) in enumerate(assignments):
        node_id = str(node["id"])
        slug = parallel_slug(args.slug_prefix, node_id)
        attempt_id = stable_attempt_id(
            route,
            node,
            slug,
            args.parent,
            parent_attempt,
            adapter,
            ordinal,
            review_round=(round_admissions[node_id].budget.next_round
                          if node_id in round_admissions else 1),
            producer_generation=producer_generation,
        )
        if prior_input is not None:
            attempt_id = next(member["attempt_id"] for member in prior_input["manifest"]["members"]
                              if member["route_node"] == node_id)
        leg = {
            "node": node_id,
            "adapter": adapter,
            "hop": hop,
            "ordinal": ordinal,
            "slug": slug,
            "attempt_id": attempt_id,
            "assignment_sha256": assignment_digest,
            "independence": independence,
            "model_profile": str(node.get("model_profile")),
            "perspective": str(node.get("perspective")),
            "parallel_leg_index": int(node.get("parallel_leg_index", leg_index)),
            "leg_class": str(node.get("leg_class") or "peer"),
            "auxiliary_check": (
                str(node["auxiliary_check"])
                if node.get("leg_class") == "auxiliary"
                else None
            ),
        }
        if producer_managed and partial is None:
            leg["producer_generation"] = producer_generation
        if node_id in pair_profiles:
            leg["pair_model_profile"] = pair_profiles[node_id]
        if "profile_selection" in node:
            leg.update({key: node[key] for key in ("profile_demand", "profile_selection")})
        if prior_input is not None:
            # Preserve the sealed assignment/model/persona record.  The live
            # tuple was separately admitted by prior_batch_assignments.
            member = next(member for member in prior_input["manifest"]["members"]
                          if member["route_node"] == node_id)
            for key in ("assignment_sha256", "model_profile", "perspective", "parallel_leg_index",
                        "leg_class", "auxiliary_check", "profile_selection", "profile_demand"):
                if key in member:
                    leg[key] = member[key]
                elif key in ("profile_selection", "profile_demand"):
                    leg.pop(key, None)
        if node_id in reusable_peers:
            peer = reusable_peers[node_id]
            member = peer["member"]
            leg.update({
                "attempt_id": peer["attempt_id"],
                "slug": peer["fields"][4],
                "assignment_sha256": member["assignment_sha256"],
                "model_profile": member["model_profile"],
                "perspective": member["perspective"],
                "parallel_leg_index": member["parallel_leg_index"],
                "leg_class": member["leg_class"],
                **({"auxiliary_check": member["auxiliary_check"]}
                   if member.get("leg_class") == "auxiliary" else {}),
                **({key: member[key] for key in ("profile_demand", "profile_selection")
                    if key in member}),
            })
        if manifest_sessions is not None:
            # G7: consume the validated SD-103 subdivision manifest instead of
            # discarding it -- each leg carries the exact sub-session identity
            # and disjoint fixed_files the admission check already proved safe.
            # N1: `_bind_subdivision_sessions` re-ordered the sessions onto
            # `nodes` by each session's declared `node`/`leg_index` key inside
            # the pre-launch gate, and `assignments` preserves `nodes` order --
            # so this index is leg identity, not an assumed manifest ordering.
            session = manifest_sessions[leg_index]
            leg["subsession_id"] = str(session["subsession_id"])
            leg["fixed_files"] = list(session["fixed_files"])
        legs.append(leg)
    source_manifest: dict[str, object] | None = None
    replacement_seal: dict[str, object] | None = None
    if partial is not None:
        source_attempts = {
            str(peer["node_id"]): str(peer["terminal_attempt_id"])
            for peer in partial["realized_peer_set"]
        }
        source_attempts[str(partial["gap_leg_id"])] = str(
            partial["failed_source_attempt_id"]
        )
        if set(source_attempts) != {str(leg["node"]) for leg in legs}:
            return fail(
                "partial-continuation-peer-set-incomplete",
                65,
                admitted=0,
                spawned=0,
            )
        for leg in legs:
            leg["attempt_id"] = source_attempts[str(leg["node"])]
        try:
            source_manifest, source_manifest_digest, source_leg_digests = verify_manifest(
                partial_input["manifest"])
            source_members = {member["route_node"]: member for member in source_manifest["members"]}
            for leg in legs:
                # assignment_sha256 identifies the original group input. The
                # Recovery context carries the current brief separately.
                leg["assignment_sha256"] = source_members[leg["node"]]["assignment_sha256"]
        except ReplicaBatchContractError as exc:
            return fail(
                "partial-continuation-source-manifest-invalid",
                65,
                detail=str(exc),
                admitted=0,
                spawned=0,
            )
        if (
            source_manifest_digest != partial.get("source_batch_manifest_digest")
            or partial.get("leg_manifest_digests") != {
                str(leg["node"]): source_leg_digests[str(leg["attempt_id"])]
                for leg in legs
            }
            or int(partial.get("original_group_cardinality", 0)) != len(legs)
        ):
            return fail(
                "partial-continuation-source-manifest-drift",
                65,
                admitted=0,
                spawned=0,
            )
        try:
            revalidate_partial_peers(route, nodes, partial)
            gap_assignment = next(
                (str(leg["adapter"]), str(leg["hop"]), int(leg["ordinal"]))
                for leg in legs if leg["node"] == partial["gap_leg_id"])
            replacement_seal = prepare_partial_replacement(
                jobs,
                route,
                partial,
                source_manifest,
                source_manifest_digest,
                source_leg_digests,
                apply=args.action == "start",
                lineage=partial_lineage,
                gap_assignment=gap_assignment,
            )
        except BatchError as exc:
            waits = {key: value for key in ("next_action", "retry_when")
                     if (value := getattr(exc, key, ""))}
            return fail(exc.reason, 65, detail=exc.detail, admitted=0, spawned=0, **waits)
        gap_leg = next(
            leg for leg in legs if leg["node"] == partial["gap_leg_id"]
        )
        gap_leg["attempt_id"] = replacement_seal["replacement_attempt_id"]

    # A launched original's successor reviews the original's sealed input.
    launched_source = (str(partial["failed_source_attempt_id"]) if partial is not None
                       and (partial_lineage or {}).get("widened")
                       and partial_lineage.get("source_death") in {"harness", "parent"} else None)
    if prior_input is not None:
        manifest, manifest_digest, leg_digests = verify_manifest(prior_input["manifest"])
        for leg in legs:
            leg["independence"] = str(manifest["independence"])
    else:
        manifest, manifest_digest, leg_digests = build_manifest(
            parallel_group=args.parallel_group,
            route_id=str(route["route_id"]),
            parent_attempt_id=parent_attempt,
            independence=independence,
            required_independence_axes=required_axes,
            realized_independence_axes=realized_axes,
            degradation_reason=degradation_reason,
            members=manifest_members(legs),
        )

    if args.action != "start":
        try:
            from review_input import is_review_node
            for review_node in nodes:
                if not is_review_node(review_node) or (partial and review_node["id"] != partial["gap_leg_id"]):
                    continue
                # Existing peers carry historical authority; a dry-run does not
                # launch them or upgrade their old registration contract.
                if prior_input is not None:
                    continue
                admission = round_admissions.get(review_node["id"])
                if args.action == "dry-run" and admission is not None and admission.reviewed_input is not None:
                    args.review_inputs[review_node["id"]] = admission.reviewed_input
                else:
                    resolve_input(route, review_node, jobs, args.reviewed_evidence, retry_of=launched_source)
        except DispatchContractError as exc:
            return fail(exc.reason, 65, detail=exc.detail, admitted=0, spawned=0)
        print(json.dumps({
            "schema_version": 2,
            "state": "validated",
            "action": args.action,
            "registered": 0, "started": 0, "child_spawned": 0,
            "next_step": "dry run: nothing was registered or started; rerun with --start to launch",
            "parallel_group": args.parallel_group,
            "replica_group": args.parallel_group,
            "independence": independence,
            "required_independence_axes": required_axes,
            "effective_required_independence_axes": effective_independence_axes(required_axes),
            "realized_independence_axes": realized_axes,
            "degradation_reason": degradation_reason,
            "launch_lifecycle": lifecycle,
            "legs": legs,
            "selection_diagnostics": diagnostics,
            **(
                {
                    "continuation_id": continuation_record["continuation_id"],
                    "replacement_attempt_id": replacement_seal["replacement_attempt_id"],
                    "reused_peer_count": len(legs) - 1,
                }
                if continuation_record is not None and replacement_seal is not None
                else {}
            ),
        }, separators=(",", ":"), sort_keys=True))
        return 0

    governor = ROOT / "utilities" / "model-worker-governor.py"
    artifact_root = Path(
        os.environ.get("AGENT_ARTIFACT_ROOT", str(agent_home / ".agent_reports"))
    )
    try:
        governor_root = resolve_model_governor_root(artifact_root)
    except DispatchContractError as exc:
        return fail(exc.reason, 73, detail=exc.detail, admitted=0, spawned=0)
    results: list[dict[str, object]] = []
    pending_legs: list[dict[str, object]] = []
    for leg in legs:
        peer = reusable_peers.get(str(leg["node"]))
        if peer is not None:
            results.append({
                **leg, "exit_code": 0, "registered": "0", "started": "0",
                "child_spawned": "0", "duplicate_attempt": "1", "check": "ok",
                "launch_state": "existing", "reason": "reused-current-completion",
            })
    try:
        for leg in legs:
            if str(leg["node"]) in reusable_peers:
                continue
            if partial is not None and leg["node"] != partial["gap_leg_id"]:
                results.append({
                    **leg,
                    "exit_code": 0,
                    "registered": "0",
                    "started": "0",
                    "child_spawned": "0",
                    "duplicate_attempt": "1",
                    "check": "ok",
                    "launch_state": "existing",
                    "reason": "reused-successful-peer",
                })
                continue
            existing = existing_leg_result(
                jobs,
                leg,
                route,
                repo=repo,
                parent=args.parent,
                parent_attempt_id=parent_attempt,
                parallel_group=args.parallel_group,
                declared_size=len(legs),
                manifest_digest=manifest_digest,
                leg_digest=leg_digests[str(leg["attempt_id"])],
                agent_home=agent_home,
                replaced_attempt_id=str(partial["failed_source_attempt_id"]) if partial else "",
                prior_attempt_ids=historical_batch_attempts | frozenset(
                    (partial_lineage or {}).get("prior_successors", ())),
            )
            if existing is None:
                pending_legs.append(leg)
            else:
                results.append(existing)
    except BatchError as exc:
        return fail(exc.reason, 73, detail=exc.detail, admitted=0, spawned=0)

    refusal = _changed_input_finished_refusal(jobs, route, args.route, results)
    if refusal is not None:
        return fail(refusal.reason, 65, detail=refusal.detail, next_action=refusal.next_action,
                    admitted="0", spawned="0", registered="0", started="0", child_spawned="0")

    # Exact readiness can change after the admission observation. Preserve
    # its refusal before considering the budget for absent/fresh work.
    if replay_budget_errors:
        for result in results:
            state = result.get("readiness_state")
            if state in {"draining", "unverifiable", "unsettled"}:
                reason = {"draining": "prior-attempt-still-live",
                          "unverifiable": "prior-attempt-unverifiable",
                          "unsettled": "round-unsettled"}[state]
                return fail(reason, 65 if state == "unsettled" else 78,
                            detail=f"{result['node']}:{result['attempt_id']}:{result['reason']}",
                            admitted=0, spawned=0)
    if replay_budget_errors and (pending_legs or len(results) != len(legs)
            or any(result.get("reason") != "existing-completed-attempt" for result in results)):
        error = replay_budget_errors[0]
        return fail(error.reason, 65, detail=error.detail, admitted=0, spawned=0,
                    next_action=error.next_action, retry_when=error.retry_when)

    if partial is not None and (
        len(pending_legs) > 1
        or any(leg["node"] != partial["gap_leg_id"] for leg in pending_legs)
    ):
        return fail(
            "partial-continuation-replacement-census-invalid",
            73,
            admitted=0,
            spawned=0,
        )

    # A stable failed attempt cannot be relaunched under the same identity. Do
    # not start an absent sibling and turn a prior terminal failure into a new
    # partial batch.
    if any(result.get("launch_state") == "failed" for result in results):
        for leg in pending_legs:
            results.append({
                **leg,
                "exit_code": 70,
                "child_spawned": "0",
                "duplicate_attempt": "0",
                "check": "failed",
                "launch_state": "failed",
                "reason": "batch-peer-terminal-attempt",
            })
        receipt, _ = batch_receipt(
            args=args,
            lifecycle=lifecycle,
            independence=independence,
            required_axes=required_axes,
            realized_axes=realized_axes,
            degradation_reason=degradation_reason,
            legs=legs,
            results=results,
            admitted=0,
            selection_diagnostics=diagnostics,
        )
        receipt["allocation_ledger"] = _persist_leg_allocations(
            agent_home, route, diagnostics, results, action=args.action
        ) or "-"
        receipt["degradation_ledger"] = _record_failed_legs(route, results, agent_home) or "-"
        print(json.dumps(receipt, separators=(",", ":"), sort_keys=True))
        return 70

    # Only actual new starts require current input. Completed/live peers retain
    # their sealed authority even after the reviewed file is edited or removed.
    try:
        from review_input import is_review_node
        for leg in pending_legs:
            review_node = next(node for node in nodes if node["id"] == leg["node"])
            if not is_review_node(review_node):
                continue
            candidate = resolve_input(route, review_node, jobs, args.reviewed_evidence,
                                      retry_of=launched_source)
            args.review_inputs[leg["node"]] = candidate
        if args.review_inputs:
            args.reviewed_evidence = next(iter(args.review_inputs.values()))["path"]
        if args.reviewed_evidence and not any(is_review_node(node) for node in nodes):
            # Optional and meaningless for a group with no plan/spec review: ignore it, do not refuse.
            print(f"reviewed_evidence_ignored={args.parallel_group}")
            args.reviewed_evidence = None
    except DispatchContractError as exc:
        return fail(exc.reason, 65, detail=exc.detail, admitted=0, spawned=0)

    try:
        from dispatch_replacement_batch import seal_launch_input
        if prior_input is None and pending_legs:
            seal_launch_input(jobs, args, route, manifest, manifest_digest)
    except (DispatchContractError, ReplicaBatchContractError) as exc:
        return fail(getattr(exc, "reason", "replacement-batch-input-invalid"),
                    65, detail=str(exc), admitted=0, spawned=0)

    # Replays preserve their original placement, but an unstarted exact leg
    # still owes current native hard-quota admission. Successful/live peers
    # require no spawn and therefore consume no fresh capacity (SD-157/160).
    from dispatch_capacity_evidence import active_limits
    from model_profile import top_model_pin
    if pending_legs:
        try:
            enabled = DISPATCH_NODE.current_launch_harnesses()
        except DISPATCH_NODE.DispatchNodeError as exc:
            return fail(exc.reason, 65, admitted=0, spawned=0, detail=str(exc.fields))
        policy_note = False
        for leg in pending_legs:
            node = next(n for n in nodes if n["id"] == leg["node"])
            pin = sealed_pin_harness(route, worker_type=node_pin_worker_type(node))
            admitted_pin = DISPATCH_NODE.ROUTE_AUTHORITY.harness_admitted(route, pin, node=node)
            if ((pin and pin not in enabled and not admitted_pin)
                    or (leg["adapter"] not in enabled
                        and not (leg["adapter"] == pin and admitted_pin))):
                return fail("explicit-adapter-disabled-by-user-policy", 65, admitted=0, spawned=0,
                            detail=f"node={leg['node']} harness={leg['adapter']}")
            policy_note |= leg["adapter"] not in enabled
        if policy_note:
            print("policy_note=disabled-since-admission", file=sys.stderr)
    for leg in pending_legs:
        node = next(n for n in nodes if n["id"] == leg["node"])
        pin = selection_pin(route, worker_type=node_pin_worker_type(node)) or {}
        models = {pin["harness"]: pin["model"]} if top_model_pin(pin, source_root=ROOT) else {}
        limits = active_limits(jobs, profile=leg.get("model_profile"), **({"models": models} if models else {}),
                               recheck=args.action == "start" and leg["adapter"] == "claude")
        if leg["adapter"] in limits:
            proof = limits[leg["adapter"]]
            return fail("batch-pending-hard-limit", 75, admitted=0, spawned=0,
                        detail=f"node={leg['node']} harness={leg['adapter']} quota-until-{proof['reset_epoch']}")

    tokens: list[str] = []
    processes: list[tuple[dict[str, object], str, subprocess.Popen]] = []
    with BatchSignalRelay() as relay:
        if pending_legs:
            try:
                peers = None
                if len(pending_legs) == 1:
                    existing_peers = [
                        result for result in results
                        if result.get("launch_state") == "existing"
                    ]
                    if len(existing_peers) != len(legs) - 1:
                        raise BatchError(
                            "parallel-partial-peer-set-missing",
                            f"existing={len(existing_peers)}",
                        )
                    peers = [
                        {
                            "agent_home": str(agent_home.resolve(strict=False)),
                            "attempt_id": str(existing_peer["attempt_id"]),
                            "jobs": str(jobs.resolve(strict=False)),
                            "route": str(route_path),
                        }
                        for existing_peer in existing_peers
                    ]
                tokens = reserve_batch(
                    governor,
                    governor_root,
                    pending_legs,
                    manifest=manifest,
                    manifest_digest=manifest_digest,
                    peers=peers,
                    source_manifest=source_manifest if partial is not None else None,
                    continuation=(
                        continuation_record if partial is not None else None
                    ),
                    replacement_seal=(
                        replacement_seal if partial is not None else None
                    ),
                )
            except BatchError as exc:
                if exc.reason == "governor-atomic-admission-shortfall":
                    # AC 6/7 ledger: the full-N atomic reservation failed with
                    # row 0 / model process 0 and no partial (width-narrowed)
                    # admission. The owner's bounded retry then closes the stage
                    # with the typed failure; this records the reason once.
                    record_degradation(
                        route_id=route.get("route_id"), route_node=args.parallel_group,
                        route_hash=route.get("route_hash"), dispatch_depth=2,
                        fallback_hop=None, execution_surface="registered-headless",
                        writer="dispatch-batch.py", kind="degradation",
                        reason="governor-atomic-admission-shortfall",
                        detail=str(exc.detail or "")[:512],
                    )
                return fail(
                    exc.reason,
                    exc.exit_code or 75,
                    detail=exc.detail,
                    admitted=0,
                    spawned=0,
                    existing=len(results),
                )

        for leg, token in zip(pending_legs, tokens):
            if relay.received:
                cancel_unclaimed(governor, governor_root, token)
                results.append({
                    **leg,
                    "exit_code": 128 + relay.received[-1],
                    "child_spawned": "0",
                    "duplicate_attempt": "0",
                    "check": "failed",
                    "launch_state": "failed",
                    "reason": "batch-interrupted-before-wrapper",
                })
                continue
            launch_prompt = args.prompt_text
            if partial is not None:
                original_prompt = partial_input["options"].get("prompt_text")
                if original_prompt is not None:
                    launch_prompt = original_prompt
                elif leg["assignment_sha256"] == "sha256:" + hashlib.sha256(DEFAULT_PROMPT.encode("utf-8")).hexdigest():
                    launch_prompt = DEFAULT_PROMPT
            command = node_launch_command(
                route_path=route_path, leg=leg, parent=args.parent,
                prompt_text=launch_prompt,
                reviewed_evidence=(args.review_inputs[leg["node"]]["path"]
                                   if leg["node"] in args.review_inputs else None),
                jobs=jobs, parent_attempt=parent_attempt, log_dir=args.log_dir,
                lifecycle=lifecycle, qa=args.qa,
            )
            env = {
                # This launches a depth-2 node (dispatch-node.py), which
                # always supplies its own --route via `command` above. An
                # inherited AGENT_OWNER_ROUTE_* triple (the calling owner's
                # own identity, per dispatch-owner.py) must not ride along:
                # the adapter wrapper rejects a node launch that carries an
                # owner route binding alongside an explicit route file.
                key: value
                for key, value in os.environ.items()
                if not key.startswith("AGENT_OWNER_ROUTE_")
                # Defense in depth only, not the fix: this blocks accidental
                # inheritance into the child's own environment. It does not
                # address the incident, since the override gate reads the
                # launcher's own environment, not the child's.
                and key != "AGENT_DISPATCH_ALLOW_NAMESPACED_SPAWN"
                and key != "AGENT_DISPATCH_RETRY_BRIEF"
            }
            env.update({
                GOVERNOR_RESERVATION_ENV: token,
                "AGENT_MODEL_GOVERNOR_ROOT": str(governor_root),
                "AGENT_DISPATCH_JOBS": str(jobs),
            })
            env.pop("AGENT_REVIEW_SOURCE_SUBJECT_DIGEST", None)
            admitted_subject = getattr(round_admissions.get(str(leg["node"])),
                                       "source_subject_digest", None)
            if admitted_subject:
                env["AGENT_REVIEW_SOURCE_SUBJECT_DIGEST"] = admitted_subject
            # Message content only: the original raw task still supplies the exact
            # reservation assignment digest in every adapter.
            leg_brief = leg_launch_brief(leg, len(legs), args.parallel_group)
            if partial is not None:
                env["AGENT_DISPATCH_RETRY_BRIEF"] = (
                    leg_brief + "\n\n" + args.prompt_text if leg_brief else args.prompt_text)
            elif leg_brief:
                env["AGENT_DISPATCH_RETRY_BRIEF"] = leg_brief
            try:
                proc = subprocess.Popen(
                    command,
                    cwd=ROOT,
                    env=env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                end_with_test(proc)
                relay.add(proc)
                processes.append((leg, token, proc))
            except OSError:
                cancel_unclaimed(governor, governor_root, token)
                results.append(
                    {
                        **leg,
                        "exit_code": 70,
                        "child_spawned": "0",
                        "duplicate_attempt": "0",
                        "check": "failed",
                        "launch_state": "failed",
                        "reason": "parallel-wrapper-spawn-failed",
                    }
                )

        if processes:
            with ThreadPoolExecutor(max_workers=len(processes)) as executor:
                futures = {
                    executor.submit(collect_wrapper, item): item
                    for item in processes
                }
                for future in as_completed(futures):
                    original_leg, token, proc = futures[future]
                    try:
                        leg, _, proc, stdout, stderr = future.result()
                        save_wrapper_evidence(jobs, leg, proc.returncode, stdout, stderr,
                                              log_dir=args.log_dir)
                        completed_review = None
                        if output_fields(stdout + stderr).get("worker_failure") == "completed-review-blocking":
                            checked = existing_leg_result(
                                jobs, leg, route, repo=repo, parent=args.parent,
                                parent_attempt_id=parent_attempt, parallel_group=args.parallel_group,
                                declared_size=len(legs), manifest_digest=manifest_digest,
                                leg_digest=leg_digests[str(leg["attempt_id"])], agent_home=agent_home,
                                replaced_attempt_id=str(partial["failed_source_attempt_id"]) if partial else "")
                            if checked and checked.get("review_verdict") == "FAIL":
                                completed_review = checked
                        result = wrapper_result(
                            leg, proc, stdout, stderr, completed_review=completed_review,
                            node=next((item for item in route.get("nodes") or ()
                                       if isinstance(item, dict) and item.get("id") == leg["node"]), None))
                        if result["launch_state"] == "existing":
                            checked = existing_leg_result(
                                jobs,
                                leg,
                                route,
                                repo=repo,
                                parent=args.parent,
                                parent_attempt_id=parent_attempt,
                                parallel_group=args.parallel_group,
                                declared_size=len(legs),
                                manifest_digest=manifest_digest,
                                leg_digest=leg_digests[str(leg["attempt_id"])],
                                agent_home=agent_home,
                                replaced_attempt_id=str(partial["failed_source_attempt_id"]) if partial else "",
                            )
                            if checked is None:
                                result.update(
                                    check="failed",
                                    launch_state="failed",
                                    reason="duplicate-attempt-row-unclaimed",
                                )
                            else:
                                result = checked
                        results.append(result)
                    except Exception as exc:  # retain a typed batch receipt
                        stop_wrapper(proc)
                        results.append({
                            **original_leg,
                            "exit_code": proc.returncode if proc.returncode is not None else 70,
                            "child_spawned": "unknown",
                            "duplicate_attempt": "unknown",
                            "check": "failed",
                            "launch_state": "failed",
                            "reason": "parallel-wrapper-collect-failed:" + type(exc).__name__,
                        })
                    finally:
                        cancel_unclaimed(governor, governor_root, token)

        interrupted_signal = relay.received[-1] if relay.received else 0

    receipt, success = batch_receipt(
        args=args,
        lifecycle=lifecycle,
        independence=independence,
        required_axes=required_axes,
        realized_axes=realized_axes,
        degradation_reason=degradation_reason,
        legs=legs,
        results=results,
        admitted=len(tokens),
        interrupted_signal=interrupted_signal,
        selection_diagnostics=diagnostics,
    )
    # This is an advisory projection outside the sealed delivery receipt.
    # Read the exact terminal rows, not the wrapper's failure token.
    if receipt.get("review_verdict") == "FAIL":
        try:
            from worker_bootstrap import continuation_followup_fields, continuation_followup_text
            by_attempt = {}
            for line in jobs.read_text(encoding="utf-8").splitlines():
                fields = line.split("\t")
                if len(fields) == 6:
                    meta = parse_registry_metadata(fields[5])
                    if meta.get("attempt_id"):
                        by_attempt.setdefault(meta["attempt_id"], []).append(meta)
            guidance = []
            for result in results:
                matches = by_attempt.get(str(result.get("attempt_id")), [])
                candidate = next((n for n in nodes if n.get("id") == result.get("node")), None)
                if len(matches) == 1 and candidate and result.get("review_verdict") == "FAIL":
                    facts = continuation_followup_fields(route, candidate, matches[0], jobs, route_path)
                    if facts and facts not in guidance:
                        guidance.append(facts)
            if guidance:
                receipt["continuation_followup"] = continuation_followup_text(guidance)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if not success and not interrupted_signal and receipt.get("review_verdict") != "FAIL":
        receipt.update(gap_continuation_fields(jobs, legs, results))
    if continuation_record is not None and replacement_seal is not None:
        receipt.update({
            "continuation_id": continuation_record["continuation_id"],
            "replacement_attempt_id": replacement_seal["replacement_attempt_id"],
            "reused_peer_count": len(legs) - 1,
            "original_group_cardinality": len(legs),
        })
    _persist_launched_degradation(agent_home, route, diagnostics, results)
    _persist_sole_gate_degradation(agent_home, route, diagnostics, results)
    receipt["allocation_ledger"] = _persist_leg_allocations(
        agent_home, route, diagnostics, results, action=args.action
    ) or "-"
    receipt["degradation_ledger"] = _record_failed_legs(route, results, agent_home) or "-"
    print(json.dumps(receipt, separators=(",", ":"), sort_keys=True))
    if interrupted_signal:
        return 128 + interrupted_signal
    return 0 if success else 70


if __name__ == "__main__":
    raise SystemExit(main())
