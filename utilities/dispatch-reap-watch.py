#!/usr/bin/env python3
"""Seal a namespace-portable drain receipt for one detached dispatch attempt."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gc
from pathlib import Path
import sys
import time

from dispatch_contract import (
    ATTEMPT_DESCENDANT_PROOF,
    ATTEMPT_DESCENDANT_RESIDUE_PROOF,
    GROUP_REAP_PROOF,
    orphan_unobservable,
    DispatchContractError,
    annotate_attempt_row,
    launched_attempt_identity,
    annotate_attempt_row_if,
    attempt_scan_namespace_authority,
    attempt_process_quiescence,
    attempt_tagged_descendants,
    close_attempt_row_if,
    parent_completion_window,
    parse_registry_metadata,
    process_group_observation,
    process_namespace_identity,
    process_start_ticks,
    foreground_review_eligible,
    _foreground_outcome_values_from_pipe,
    _terminal_cleanup_values,
)
from codex_dispatch_terminal import terminal_envelope_observed
from dispatch_completion_join import (
    JoinContractError,
    _route_free_review_row,
    _route_free_support_row,
    apply_exact_route_free_review_classification,
    apply_exact_route_free_support_classification,
    classify_exact_route_free_review_outcome,
    classify_exact_route_free_support_outcome,
    close_reaped_child,
    exact_attempt_row,
    materialize_after_terminal_close,
)
from dispatch_degradation import record_degradation
from dispatch_registry_cache import clear_cache, registry_view
from dispatch_supervisor_terminal import missing_result_terminal
from dispatch_contract import launched_attempt_identity


def attempt_record(
    jobs: Path, attempt_id: str
) -> tuple[list[str], dict[str, str]] | None:
    # The watcher polls this for the life of its owner; read the one row through
    # the shared generation view instead of parsing every historical row.
    try:
        view = registry_view(jobs)
    except OSError:
        return None
    if not view._prefix_reuse_eligible:
        return _attempt_record_from_text(jobs, attempt_id)
    rows = view.select_rows(attempt_id=attempt_id)
    if not rows:
        return None
    fields, _metadata = rows[-1]
    return list(fields), parse_registry_metadata(fields[5])


def _attempt_record_from_text(
    jobs: Path, attempt_id: str
) -> tuple[list[str], dict[str, str]] | None:
    found = None
    try:
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = parse_registry_metadata(fields[5])
        if metadata.get("attempt_id") == attempt_id:
            found = (fields, metadata)
    return found


def attempt_metadata(jobs: Path, attempt_id: str) -> dict[str, str]:
    record = attempt_record(jobs, attempt_id)
    return record[1] if record is not None else {}


def exact_binding(
    metadata: dict[str, str], args: argparse.Namespace, raw_pipe: str | None = None
) -> bool:
    detached = bool(
        metadata
        and metadata.get("attempt_id") == args.attempt_id
        and metadata.get("pid") == str(args.pid)
        and metadata.get("pid_start") == args.pid_start
        and metadata.get("pgid") == str(args.pgid)
        and args.pgid == args.pid
        and metadata.get("launch_lifecycle") == "detached"
        and metadata.get("pid_observer_ns")
        and metadata.get("pid_ns") == metadata.get("pid_observer_ns")
    )
    if detached:
        return True
    if not foreground_review_eligible(
        metadata,
        expected_attempt_id=args.attempt_id,
        expected_pid=args.pid,
        expected_pid_start=args.pid_start,
        expected_pgid=args.pgid,
    ):
        return False
    try:
        return _foreground_outcome_values_from_pipe(
            raw_pipe if raw_pipe is not None else ",".join(
                f"{key}={value}" for key, value in metadata.items()
            )
        ) is not None
    except DispatchContractError:
        return False


def record_missing_result_degradation(
    metadata: dict[str, str], args: argparse.Namespace
) -> None:
    """Best-effort SD-93 evidence for one reaper-owned leg close."""

    try:
        record_degradation(
            route_id=metadata.get("route_id") or metadata.get("batch_route_id"),
            route_node=metadata.get("route_node")
            or metadata.get("batch_route_node"),
            route_hash=metadata.get("route_hash"),
            dispatch_depth=2,
            fallback_hop=metadata.get("fallback_hop")
            or metadata.get("batch_fallback_hop"),
            execution_surface="registered-headless",
            writer="dispatch-reap-watch.py",
            kind="leg-failure",
            jobs=args.jobs,
            parallel_group=metadata.get("parallel_group")
            or metadata.get("batch_group"),
            parallel_leg_index=metadata.get("parallel_leg_index")
            or metadata.get("batch_parallel_leg_index"),
            parallel_leg_count=metadata.get("parallel_leg_count")
            or metadata.get("batch_declared_size"),
            attempt_id=metadata.get("attempt_id") or args.attempt_id,
            fallback_ordinal=metadata.get("fallback_ordinal")
            or metadata.get("batch_fallback_ordinal"),
            harness=metadata.get("harness") or metadata.get("batch_harness"),
            leg_class=metadata.get("leg_class"),
            reason="dead-missing-result",
        )
    except BaseException:
        # SD-93d: observability must never change dispatch state or outcome.
        return


def residue_terminal_basis(fields: list[str], metadata: dict[str, str]) -> str:
    """Name the semantic terminal evidence that makes tagged survivors residue.

    A terminal registry status (someone already closed the row with evidence)
    or the worker's own final runtime envelope both mean the worker declared
    itself finished; anything still carrying its tag afterwards is a leftover.
    Without either, survivors keep their veto -- the worker may still be
    writing its output. Sealing additionally requires the governed process
    group to be empty or to hold only tagged survivors: an untagged live
    member of the governed group is not residue and keeps the drain waiting
    (at the backed-off interval).
    """

    if fields[1] not in {"open", "running"}:
        return "registry-terminal"
    if terminal_envelope_observed(metadata.get("log_file")):
        return "terminal-envelope"
    return ""


def watch(args: argparse.Namespace) -> int:
    initial = attempt_record(args.jobs, args.attempt_id)
    metadata = initial[1] if initial is not None else {}
    if not exact_binding(metadata, args, initial[0][5] if initial else None):
        return 65
    if (
        process_namespace_identity() != metadata.get("pid_observer_ns")
        or not attempt_scan_namespace_authority(metadata)
    ):
        return 69
    selected_identity = launched_attempt_identity(initial[0])
    selected_log_file = metadata.get("log_file", "")

    from route_parent_close import (
        CLOSE_INTENT_BACKSTOP_SECONDS, RegistryObservation, recover_attempt, stop_called_workers, stop_past_end,
    )

    def read_attempt(jobs, attempt_id):
        row = attempt_record(jobs, attempt_id)
        return (row[0][1], row[1]) if row is not None else (None, {})

    # Owners already have the orphan watcher to drive a pending close. A
    # depth-1 frame or unit leg has this watcher in its launch namespace.
    observes_close = metadata.get("dispatch_depth") == "1" and (
        metadata.get("worker_type") == "frame" or metadata.get("capability") == "unit")
    observer = None
    if observes_close:
        # Its route's ledger records a parent close before any row is marked, and it
        # changes far less often than a busy registry, which is re-read only then.
        from workflow_state import WorkflowLedger
        journal = (WorkflowLedger(metadata["route_id"], metadata.get("route_hash", ""), jobs=args.jobs).journal_path
                   if metadata.get("route_id") else None)
        observer = RegistryObservation(args.jobs, args.attempt_id, read_attempt, watched=journal)
    else:
        # This wait looks only at the process, so the registry view the first read built
        # goes back to the system; the reads after the worker ends build a current one.
        from peer_obligations import release_freed_memory
        clear_cache()
        gc.collect()
        release_freed_memory(min_interval=0.0)
    closing = False
    recheck = args.parent_recheck_interval
    while True:
        ended = process_start_ticks(args.pid) != args.pid_start
        if observer is not None:
            # An ended worker is judged once more: a close recorded as it ended is still this watcher's.
            _status, metadata, closing = observer.refresh(force=closing or ended)
            if closing:
                outcome = recover_attempt(args.jobs, metadata)
                if outcome and outcome.get("state") == "cancelled":
                    break
                # A close that stays pending is looked at again less and less often,
                # at least once per close-intent backstop.
                time.sleep(recheck)
                recheck = min(recheck * 2, max(args.parent_recheck_interval, CLOSE_INTENT_BACKSTOP_SECONDS))
                continue
        if ended:
            break
        if 0 < getattr(args, "run_until", 0) <= time.time():
            # Opened to answer by a time: past it the worker is stopped as a cancel stops it, and looked at again until it is gone.
            stop_past_end(args.jobs, args.attempt_id)
            time.sleep(recheck)
            recheck = min(recheck * 2, max(args.parent_recheck_interval, CLOSE_INTENT_BACKSTOP_SECONDS))
            continue
        time.sleep(args.interval)

    # The worker has ended: a unit worker it started that still runs would report to no one.
    stop_called_workers(args.jobs, args.attempt_id)

    # SD-OPEN-47 (H7-a): the post-exit drain loop used to rescan every
    # `/proc/<pid>/environ` at the launch interval (0.2 s) for as long as any
    # tagged process lived, which for a worker-spawned background shell meant
    # forever at ~25% CPU. The scan interval now backs off, and tagged residue
    # that outlives the grace after the attempt already holds semantic
    # terminal evidence is sealed as a typed residue receipt instead of being
    # waited on without bound.
    drain_started = time.monotonic()
    drain_interval = args.interval
    descendant_proof: dict[str, str] = {
        "attempt_descendant_proof": ATTEMPT_DESCENDANT_PROOF,
    }
    while True:
        record = attempt_record(args.jobs, args.attempt_id)
        if record is None:
            return 65
        fields, metadata = record
        if not exact_binding(metadata, args, fields[5]):
            return 65
        group = process_group_observation(args.pgid)
        descendants = attempt_tagged_descendants(metadata)
        if group.state == "unverifiable" or descendants.state == "unverifiable":
            # A process exiting mid-scan, or an unrelated one this user cannot
            # read that outlives the grace, reads as unverifiable. Keep looking,
            # at most once per close-intent backstop, so the receipt still follows.
            basis = residue_terminal_basis(fields, metadata)
            if (basis and group.state == "empty" and orphan_unobservable(descendants)
                    and time.monotonic() - drain_started >= args.residue_grace):
                # Every process that can be told from another is gone and the worker declared
                # itself finished. What is left may be anybody's: it is named, never signalled.
                descendant_proof.update({
                    "attempt_descendant_residue": "unattributed:"
                    + descendants.blocker.removeprefix("blocker_pid="),
                    "attempt_descendant_residue_basis": basis,
                })
                break
            time.sleep(drain_interval)
            drain_interval = min(drain_interval * 2, max(args.drain_interval_max, CLOSE_INTENT_BACKSTOP_SECONDS))
            continue
        if group.state == "empty" and descendants.state == "empty":
            break
        tagged_pids = {pid for pid, _start, _state in descendants.members}
        group_live = {pid for pid, _start, state in group.members if state != "Z"}
        # Residue may also sit inside the governed group (`nohup cmd &` without
        # setsid); it is residue all the same when every live group member
        # carries the tag (review finding 11).
        group_is_residue = group.state == "empty" or (
            group.state == "populated" and group_live <= tagged_pids
        )
        if group_is_residue and descendants.state == "populated":
            basis = residue_terminal_basis(fields, metadata)
            # The leader is already proven gone (this loop only runs after it
            # ended): its tagged survivors are residue even before any
            # terminal row/envelope exists, so the reap may proceed on that
            # evidence alone. Sealing a residue receipt below still requires
            # the original terminal basis.
            leader_gone = process_start_ticks(args.pid) != args.pid_start
            if (basis or leader_gone) and time.monotonic() - drain_started >= args.residue_grace:
                from route_parent_close import reap_terminal_descendants
                reap_terminal_descendants(args.jobs, fields)
                group = process_group_observation(args.pgid)
                descendants = attempt_tagged_descendants(metadata)
                if group.state == "empty" and descendants.state == "empty":
                    break
                tagged_pids = {pid for pid, _start, _state in descendants.members}
                group_live = {pid for pid, _start, state in group.members if state != "Z"}
                # An unverifiable rescan is looked at again like the scan at the top of the loop, so the receipt follows.
                if group.state == "unverifiable" or descendants.state != "populated" or not group_live <= tagged_pids:
                    time.sleep(drain_interval)
                    continue
                if not basis:
                    # Reaped on leader-gone evidence but survivors remain:
                    # look again instead of sealing a residue receipt that
                    # has no terminal basis.
                    time.sleep(drain_interval)
                    continue
                members = list(descendants.members)
                descendant_proof = {
                    "attempt_descendant_proof": ATTEMPT_DESCENDANT_RESIDUE_PROOF,
                    # Bounded: the row is re-read by every registry parser
                    # (review finding 10); the count carries the rest.
                    "attempt_descendant_residue": ";".join(
                        f"{pid}:{start}" for pid, start, _state in members[:16]
                    ),
                    "attempt_descendant_residue_count": str(len(members)),
                    "attempt_descendant_residue_basis": basis,
                    "attempt_descendant_residue_at": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                }
                break
        time.sleep(drain_interval)
        drain_interval = min(args.drain_interval_max, drain_interval * 2)

    drain_values = {
        "launch_outcome": "governed-process-group-drained",
        "group_reap_proof": GROUP_REAP_PROOF,
        "group_reap_pgid": str(args.pgid),
        **descendant_proof,
        "attempt_descendant_observer_ns": metadata["pid_observer_ns"],
    }
    # This is the first drain writer for a result closed before process exit.
    # Bind full cleanup to the final drain fields in this same exact-row CAS.
    drain_values.update(_terminal_cleanup_values({**metadata, **drain_values}))
    annotated = annotate_attempt_row_if(
        args.jobs, args.attempt_id, drain_values,
        lambda current: exact_binding(parse_registry_metadata(current[5]), args, current[5])
                        and launched_attempt_identity(current) == selected_identity,
        statuses=frozenset({"open", "running", "done", "killed", "cancelled"}),
    )
    if not annotated:
        return 65
    row = exact_attempt_row(args.jobs, args.attempt_id)
    if _route_free_support_row(row):
        try:
            classification = classify_exact_route_free_support_outcome(
                row, jobs=args.jobs, expected_attempt_id=args.attempt_id,
                expected_pid=args.pid, expected_pid_start=args.pid_start,
                expected_pgid=args.pgid,
                quiescence=attempt_process_quiescence(row.metadata),
                expected_log_file=selected_log_file,
                selected_identity=selected_identity,
            )
            result = apply_exact_route_free_support_classification(
                row, jobs=args.jobs, classification=classification,
                selected_identity=selected_identity, expected_log_file=selected_log_file,
                expected_pid=args.pid, expected_pid_start=args.pid_start, expected_pgid=args.pgid,
            )
            current = exact_attempt_row(args.jobs, args.attempt_id)
            if (current.status not in {"done", "killed", "cancelled"}
                    or launched_attempt_identity(current.raw.split("\t")) != selected_identity):
                print("support-completion-apply-failed: " + (result or "terminal-row-unverified"), file=sys.stderr)
                return 65
            if current.status == "done":
                materialize_after_terminal_close(args.jobs, args.attempt_id)
            return 0
        except (DispatchContractError, JoinContractError, OSError, ValueError):
            return 65
    if _route_free_review_row(row):
        try:
            quiescence = attempt_process_quiescence(row.metadata)
            classification = classify_exact_route_free_review_outcome(
                row,
                jobs=args.jobs,
                expected_attempt_id=args.attempt_id,
                expected_pid=args.pid,
                expected_pid_start=args.pid_start,
                expected_pgid=args.pgid,
                quiescence=quiescence,
            )
            failure = apply_exact_route_free_review_classification(
                row, jobs=args.jobs, classification=classification
            )
            # A successful process drain is not a committed terminal row.
            # Re-read even after success, allowing an exact concurrent close
            # but never treating a CAS or I/O refusal as watcher completion.
            current = exact_attempt_row(args.jobs, args.attempt_id)
            if (current.status not in {"done", "killed", "cancelled"}
                    or launched_attempt_identity(current.raw.split("\t"))
                    != launched_attempt_identity(row.raw.split("\t"))):
                print("review-completion-apply-failed: " + (failure or "terminal-row-unverified"), file=sys.stderr)
                return 65
            if failure:
                materialize_after_terminal_close(args.jobs, args.attempt_id)
        except (DispatchContractError, JoinContractError, OSError):
            return 65
        return 0
    # The drain proof is the last moment at which the detached watcher has
    # exact process authority.  If no semantic terminal envelope exists and
    # the row is still open, close the residue as typed missing-result.
    # A concurrently written result always wins this fallback, and F-1
    # additionally defers the close while an exact live parent conductor
    # still owns delivery of `capability-route.py complete` for this row.
    record = attempt_record(args.jobs, args.attempt_id)
    if record is None:
        return 0
    if record[0][1] not in {"open", "running"}:
        # The row was closed while the governed process was still alive (a depth-1
        # owner's supervisor closes its own row). The completion record of such a
        # result is made by the carrier that waits for that execution once the
        # process is gone and the result is approved (`ensure_completion_record`),
        # not by this watcher.
        return 0
    if terminal_envelope_observed(record[1].get("log_file")):
        # Detached registered workers cannot write their own marker after
        # exit.  This wrapper-launched watcher owns the durable drain
        # receipt, so it also performs the exact evidence-backed closure
        # before any supervisor may resume the parent.
        if record[1].get("route_file") and record[1].get("route_node"):
            try:
                row = exact_attempt_row(args.jobs, args.attempt_id)
                reason = close_reaped_child(row, jobs=args.jobs)
                if reason.startswith("completion-"):
                    close_reaped_child(row, jobs=args.jobs, refused_before=True)
            except JoinContractError:
                return 65
        return 0

    fields, metadata = record
    expected = dict(metadata)
    window = parent_completion_window(args.jobs, fields, metadata)
    if window.deferred:
        annotate_attempt_row_if(
            args.jobs,
            args.attempt_id,
            {
                "reap_close_deferred": window.source,
                "reap_close_deferred_at": datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
            },
            lambda current_fields: exact_binding(
                parse_registry_metadata(current_fields[5]), args
            ),
        )
        while True:
            time.sleep(args.parent_recheck_interval)
            record = attempt_record(args.jobs, args.attempt_id)
            if record is None:
                return 65
            fields, metadata = record
            if not exact_binding(metadata, args, fields[5]):
                return 65
            if fields[1] not in {"open", "running"}:
                return 0  # the conductor's complete won the race
            if terminal_envelope_observed(metadata.get("log_file")):
                return 0  # semantic terminal evidence takes precedence
            if not parent_completion_window(args.jobs, fields, metadata).deferred:
                break

    def still_missing_result(current_fields):
        current = parse_registry_metadata(current_fields[5])
        return bool(
            current_fields[1] in {"open", "running"}
            and current.get("pid") == expected.get("pid")
            and current.get("pid_start") == expected.get("pid_start")
            and current.get("pgid") == expected.get("pgid")
            and not terminal_envelope_observed(current.get("log_file"))
            and not parent_completion_window(
                args.jobs, current_fields, current
            ).deferred
        )

    # One classifier decides what "no result" means: a plain dead-missing-
    # result for every harness but OpenCode, or -- when the attempt's exact
    # session binds to one session-scoped ERROR line in the OpenCode server
    # log -- a typed capacity/auth close with capacity_log evidence attached.
    terminal = missing_result_terminal(
        {**metadata, "worktree": fields[3], "started_at": fields[0]}
    )
    closed = close_attempt_row_if(
        args.jobs,
        args.attempt_id,
        terminal.note,
        still_missing_result,
        evidence=terminal.evidence(),
    )
    if closed:
        materialize_after_terminal_close(args.jobs, args.attempt_id)
        record_missing_result_degradation(metadata, args)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    from dispatch_contract import inherited_jobs_argument
    parser.add_argument("--jobs", type=Path, **inherited_jobs_argument())
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--pid-start", required=True)
    parser.add_argument("--pgid", type=int, required=True)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--run-until", type=float, default=0, help="the time (epoch seconds) this worker is stopped at; 0: none")
    parser.add_argument("--parent-recheck-interval", type=float, default=1.0)
    parser.add_argument(
        "--drain-interval-max",
        type=float,
        default=2.0,
        help="ceiling for the post-exit drain rescan backoff (seconds)",
    )
    parser.add_argument(
        "--residue-grace",
        type=float,
        default=30.0,
        help=(
            "seconds after leader exit before tagged survivors of an attempt "
            "that already holds terminal evidence are sealed as residue"
        ),
    )
    args = parser.parse_args(argv)
    if args.pid <= 0 or args.pgid <= 0 or args.interval <= 0:
        parser.error("--pid, --pgid, and --interval must be positive")
    if args.parent_recheck_interval <= 0:
        parser.error("--parent-recheck-interval must be positive")
    if args.drain_interval_max < args.interval or args.residue_grace < 0:
        parser.error(
            "--drain-interval-max must be >= --interval and --residue-grace >= 0"
        )
    args.jobs = args.jobs.resolve()
    result = watch(args)
    # Every drain, receipt and delivery obligation of this attempt is settled by
    # now. The tail is where an expired per-attempt home is retired, so no user
    # command is needed; it can never change this watcher's own outcome.
    # The home pass also carries the bounded seven-day prune of settled
    # delivery records (worker_home_retention._sweep, under its DUE gate), so
    # this tail runs no second prune.
    try:
        from worker_home_retention import sweep_best_effort
        sweep_best_effort(args.jobs)
    except Exception:  # noqa: BLE001
        pass
    try:
        from dispatch_log_retention import sweep_best_effort
        sweep_best_effort(args.jobs)
    except Exception:  # noqa: BLE001 -- independent best-effort retention
        pass
    try:
        from reusable_runtime_retention import sweep_best_effort
        sweep_best_effort(args.jobs)
    except Exception:  # noqa: BLE001 -- independent best-effort retention
        pass
    try:
        # Settled history leaves the live registry for the dispatch archive, at most every few hours.
        from dispatch_registry_archive import sweep_best_effort
        sweep_best_effort(args.jobs)
    except Exception:  # noqa: BLE001 -- independent best-effort retention
        pass
    return result


if __name__ == "__main__":
    raise SystemExit(main())
