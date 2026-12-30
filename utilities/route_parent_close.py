"""The existing close's shared process cleanup, for every owner harness.

Intent and replay live in the existing workflow journal and attempt registry,
outside producer artifacts. The journal is not an artifact protection scheme.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

import dispatch_contract as DC
import process_row
import workflow_state as WS
from dispatch_attempt_policy import readable_result
from dispatch_registry_cache import registry_view
from runtime_observation import file_generation

NOTE = "cancelled-by-parent"
ACCEPTED_BY_PARENT = "accepted-by-parent"
OPEN = {"open", "running"}


def jobs_path(jobs=None):
    return Path(jobs) if jobs else DC.resolve_global_registry(
        DC.resolve_agent_home(), None, 0, "close").path


def requested(metadata):
    return metadata.get("parent_close_requested") == "1"


def intent(route, jobs=None):
    if not route.get("route_id") or not route.get("route_hash"):
        return None
    jobs = jobs_path(jobs)
    # Before the first dispatch there is no registry and no cancellation.
    if not jobs.exists():
        return None
    ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
    return ledger_intent(route, ledger)


def ledger_intent(route, ledger, *, journal=None):
    # ``journal``: entries the caller already read from this ledger, checked as that one read.
    entries = ledger.journal() if journal is None else journal
    return next((e["evidence"]["parent_close"] for e in entries
                 if e.get("route_hash") == route["route_hash"]
                 and isinstance(e.get("evidence"), dict)
                 and isinstance(e["evidence"].get("parent_close"), dict)), None)


def settled_result(route, ledger, *, journal=None):
    entries = ledger.journal() if journal is None else journal
    return next((entry["evidence"]["parent_close_result"] for entry in reversed(entries)
                 if entry.get("route_hash") == route["route_hash"]
                 and isinstance(entry.get("evidence"), dict)
                 and isinstance(entry["evidence"].get("parent_close_result"), dict)), None)


def row_requested(metadata, jobs, *, registry_rows=None):
    if requested(metadata):
        return True
    route = {"route_id": metadata.get("parent_close_route_id") or metadata.get("owner_route_id") or metadata.get("route_id"),
             "route_hash": metadata.get("parent_close_route_hash") or metadata.get("owner_route_hash") or metadata.get("route_hash")}
    value = intent(route, jobs) or _current_owner_intent(
        metadata, jobs, registry_rows=registry_rows)
    return bool(value and metadata.get("attempt_id") in value["attempts"])


def cancellation_settled(metadata, jobs):
    """Observe the whole close, without driving cleanup from a queue consumer.

    An individual terminal row can precede resource/process settlement. The
    existing journal, rather than removable producer artifacts, owns that end.
    None is ordinary work; False leaves the existing observer responsible.
    """
    route = {"route_id": metadata.get("parent_close_route_id") or metadata.get("owner_route_id") or metadata.get("route_id"),
             "route_hash": metadata.get("parent_close_route_hash") or metadata.get("owner_route_hash") or metadata.get("route_hash")}
    value = intent(route, jobs) or _current_owner_intent(metadata, jobs)
    if not requested(metadata) and not (value and metadata.get("attempt_id") in value["attempts"]):
        return None
    if not value or metadata.get("parent_close_settled") != "1":
        return False
    route = value["route"]
    result = settled_result(route, WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs))
    return bool(result and result.get("state") == "cancelled")


# A parent close normally marks the watched row, which changes jobs.log. This
# finite backstop keeps a close intent recorded only outside the registry
# (attachments and adopted advances) visible to an otherwise idle watcher.
CLOSE_INTENT_BACKSTOP_SECONDS = 30.0


class RegistryObservation:
    """Re-run registry judgments only when their inputs can have changed.

    The governed PID stays a per-interval ``/proc`` check. The watched row is
    re-read when the ``watched`` file's generation changes (jobs.log unless the
    caller names its route's ledger journal); the parent-close judgment re-runs
    when that row changes, when a watched journal changes (a close records its
    intent there before it marks any row), or when the close-intent backstop elapses.
    """

    def __init__(self, jobs: Path, attempt_id: str, read_attempt, *,
                 backstop: float = CLOSE_INTENT_BACKSTOP_SECONDS, watched: Path | None = None):
        self.jobs, self.attempt_id, self.backstop = jobs, attempt_id, backstop
        self.watched = jobs if watched is None else watched
        self.read_attempt = read_attempt
        self.generation = None
        self.status: str | None = None
        self.metadata: dict[str, str] = {}
        self.close_requested = False
        self.judged_at: float | None = None

    def refresh(self, *, force: bool = False):
        import dispatch_registry_cache
        with dispatch_registry_cache.registry_read_scope():
            return self._refresh_scoped(force=force)

    def _refresh_scoped(self, *, force: bool):
        try:
            generation = file_generation(self.watched)
        except FileNotFoundError:
            generation = "absent"   # nothing recorded yet; its creation is a change
        except OSError:
            generation = None
        row_changed = False
        intent_changed = self.watched != self.jobs and generation != self.generation
        if force or generation is None or generation != self.generation:
            self.generation = generation
            status, metadata = self.read_attempt(self.jobs, self.attempt_id)
            row_changed = (status, metadata) != (self.status, self.metadata)
            self.status, self.metadata = status, metadata
        now = time.monotonic()
        if (force or row_changed or intent_changed or self.judged_at is None
                or now - self.judged_at >= self.backstop):
            self.close_requested = row_requested(self.metadata, self.jobs)
            self.judged_at = now
        return self.status, self.metadata, self.close_requested


def _current_owner_intent(metadata, jobs, *, registry_rows=None):
    # Attachments and adopted advances leave launch rows unchanged. Resolve
    # their current owner before accepting an old child's late result.
    try:
        attempt = metadata.get("attempt_id")
        rows = _rows(Path(jobs), {attempt} if attempt else set(),
                     registry_rows=registry_rows)
    except (OSError, ValueError):
        return None  # Ordinary join owns its registry-shape refusal.
    current, seen = metadata, set()
    while current.get("worker_type") != "owner":
        parent = current.get("parent_attempt_id")
        if parent in seen or parent not in rows:
            return None
        seen.add(parent)
        current = rows[parent][1]
    import owner_route_binding as OWNER
    try:
        binding, _ = OWNER.resolve_owner_route_lifecycle(
            jobs, owner_attempt_id=current["attempt_id"], registry_rows=registry_rows)
    except OWNER.OwnerRouteBindingError:
        return None  # An unbound ordinary owner is not cancellation evidence.
    return intent({"route_id": binding.route_id, "route_hash": binding.route_hash}, jobs) if binding else None


def _rows(jobs, attempts=None, *, registry_rows=None):
    if not jobs.exists():
        return {}
    if registry_rows is not None:
        selected = [(list(fields), dict(metadata)) for fields, metadata in registry_rows]
        ids = [metadata.get("attempt_id") for _fields, metadata in selected
               if metadata.get("attempt_id")]
        if len(ids) != len(set(ids)):
            raise ValueError("parent-close-attempt-not-unique")
    else:
        view = registry_view(jobs)
        if view.has_duplicate_attempts:
            raise ValueError("parent-close-attempt-not-unique")
        if attempts is None:
            selected = ((list(record.fields), record.completion_metadata()) for record in view.records)
        else:
            pending = list(dict.fromkeys(attempts))
            seen = set()
            selected = []
            while pending:
                aid = pending.pop()
                if aid in seen:
                    continue
                seen.add(aid)
                candidates = view.completion_attempt_records(aid)
                if len(candidates) > 1:
                    raise ValueError("parent-close-attempt-not-unique")
                if not candidates:
                    continue
                record = candidates[0]
                metadata = record.completion_metadata()
                selected.append((list(record.fields), metadata))
                parent = metadata.get("parent_attempt_id")
                if parent not in (None, "", "-"):
                    pending.append(parent)
    rows = {}
    for fields, metadata in selected:
        aid = metadata.get("attempt_id")
        if aid:
            if aid in rows:
                raise ValueError("parent-close-attempt-not-unique")
            rows[aid] = (fields, metadata)
    return rows


def _owner(route, path, jobs, rows):
    import owner_route_binding as OWNER
    import route_authority as AUTH
    candidates = []
    cwd = str(Path(route["cwd"]).resolve())
    for aid, (fields, meta) in rows.items():
        if meta.get("worker_type") != "owner":
            continue
        if str(Path(fields[3]).resolve()) != cwd:
            continue
        # `start --route` registers its owner with the route's own keys (route_id/route_hash)
        # rather than an owner_route_* binding; with no current binding that row is this route's owner.
        launched = (not any(meta.get(k) for k in ("owner_route_file", "owner_route_id", "owner_route_hash"))
                    and (meta.get("route_id"), meta.get("route_hash")) == (route["route_id"], route["route_hash"]))
        relevant = (meta.get("owner_route_id") == route["route_id"]
                    or meta.get("owner_route_file") == str(path.resolve())
                    or route.get("owner_attempt_id") == aid)
        owned = AUTH.owns(meta, AUTH.default_parent_session_id(), jobs)
        if launched and not relevant:
            if fields[1] in OPEN and aid == os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"):
                continue  # the owner closing its own route finishes it; nothing to stop
            # Launch keys never move after an attachment/advance, so the current binding
            # decides first. Only two readings stop this owner: a clean current binding that
            # is exactly this route, or no binding record at all for it. Every other reading
            # (another route, a read error, any non-current status, known or future) stops nothing.
            try:
                binding, reason = OWNER.resolve_owner_route_lifecycle(jobs, owner_attempt_id=aid)
            except OWNER.OwnerRouteBindingError:
                continue
            if binding is None:
                stops = reason == "owner-route-binding-absent"
            else:
                stops = reason in OWNER.CURRENT_ROUTE_STATUSES and (
                    binding.route_id, binding.route_hash, binding.route_file) == (
                    route["route_id"], route["route_hash"], str(path.resolve()))
            if stops:
                if fields[1] in OPEN and not AUTH.require_known(owned, meta, jobs):
                    raise ValueError("parent-close-owner-not-owned")
                candidates.append((aid, fields, meta))
            continue
        if relevant and fields[1] in OPEN:
            # Only who holds this route's live owner changes the close; for it an unreadable
            # lineage is a wait. Another route's owner in the same folder is skipped as before.
            owned = AUTH.require_known(owned, meta, jobs)
        # Ordinary route-free owners and unrelated historical rows coexist in
        # this registry. Their absent/old binding is not current-route evidence.
        if (not owned or fields[1] not in OPEN) and not relevant:
            continue
        try:
            binding, reason = OWNER.resolve_owner_route_lifecycle(jobs, owner_attempt_id=aid)
        except OWNER.OwnerRouteBindingError as exc:
            if not owned:
                raise ValueError("parent-close-owner-not-owned") from exc
            raise ValueError("parent-close-current-owner-unobservable:" + str(exc)) from exc
        if not owned:
            if binding and (binding.route_id, binding.route_hash, binding.route_file) == (
                    route["route_id"], route["route_hash"], str(path.resolve())) and fields[1] in OPEN:
                raise ValueError("parent-close-owner-not-owned")
            continue
        if binding is None and reason == "owner-route-binding-absent":
            continue
        matches = binding and (binding.route_id, binding.route_hash, binding.route_file) == (
                route["route_id"], route["route_hash"], str(path.resolve()))
        if fields[1] in OPEN and (matches or relevant) and (
                not binding or "unresolvable" in reason or "conflict" in reason):
            raise ValueError("parent-close-current-owner-unobservable:" + reason)
        if matches:
            candidates.append((aid, fields, meta))
    active = [c for c in candidates if c[1][1] in OPEN]
    if len(active) > 1:
        raise ValueError("parent-close-current-owner-ambiguous")
    if not active:
        # A previously committed PASS wins over a later parent request.
        if any(DC.verdict_pass(c[2]) for c in candidates):
            return None, True
        return None, False
    aid, fields, meta = active[0]
    if aid == os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"):
        raise ValueError("parent-close-requires-parent")
    if os.environ.get("AGENT_DISPATCH_CHILD") == "1":
        # A dispatched worker is no session: it inherits its parent's session id,
        # which would let it close another route's live owner. Only the parent
        # closes a live owner's route, as for a one-attempt stop (_require_stopper).
        raise ValueError("parent-close-requires-parent")
    AUTH.require_owner(meta, AUTH.default_parent_session_id(), jobs, "parent-close-owner-not-owned")
    OWNER._owner_row_proof(fields, meta, route=route, environ={})
    return aid, False


def _owned_attempts(route, rows, owner):
    selected = {owner} if owner else set()
    while True:
        children = {aid for aid, (fields, meta) in rows.items()
                    if (meta.get("parent_attempt_id") in selected
                        and fields[2] == rows[owner][0][2]
                        and (fields[3] == rows[owner][0][3] or DC.is_linked_worktree_slice(meta)))
                    # A unit leg a worker started is below that worker wherever its route reads.
                    or meta.get("caller_attempt_id") in selected}
        if children <= selected:
            return selected
        selected |= children


# Stopping one attempt is Fleet's user kill (#675) run from `close`: the same typed
# cancellation, so every reader already treats it as a committed cancellation that
# neither retries nor advances.
STOP_NOTE = "fleet-kill"
STOP_EVIDENCE = {"failure_class": "cancelled", "classifier_source": "route-close-attempt-v1",
                 "reconcile_reason": "user-terminated"}


def _user_stopped(metadata):
    return metadata.get("note") == STOP_NOTE and metadata.get("failure_class") == "cancelled"


def _ancestors(rows, aid):
    """``aid``'s registered parent attempts, nearest first, and its depth-1 attempt's row."""
    chain, current, seen = [], rows[aid][1], set()
    while current.get("dispatch_depth") != "1":
        parent = current.get("parent_attempt_id")
        if parent in seen or parent not in rows:
            raise ValueError("parent-close-owner-not-owned")
        seen.add(parent)
        chain.append(parent)
        current = rows[parent][1]
    return chain, current


def _require_stopper(rows, aid, jobs):
    """Only a parent stops one attempt: the session that answers for its depth-1
    attempt (owner or frame leg), or an attempt above it for its own descendant.
    A dispatched worker is no session, so it stops only its own descendants.
    An unreadable lineage waits for the same command (``require_owner``)."""
    import route_authority as AUTH
    caller = os.environ.get("AGENT_DISPATCH_ATTEMPT_ID")
    if caller == aid:
        raise ValueError("parent-close-requires-parent")
    ancestors, root = _ancestors(rows, aid)
    if caller and caller in ancestors:
        return
    if os.environ.get("AGENT_DISPATCH_CHILD") == "1":
        raise ValueError("parent-close-requires-parent")
    AUTH.require_owner(root, AUTH.default_parent_session_id(), jobs, "parent-close-owner-not-owned")


def _known_resources(metadata, jobs, attempts):
    """Every known resource run, preserved exactly as route close preserves it; None when unread."""
    route = {"route_id": metadata.get("route_id") or metadata.get("owner_route_id"),
             "route_hash": metadata.get("route_hash") or metadata.get("owner_route_hash"), "nodes": []}
    path = Path(metadata.get("route_file") or metadata.get("owner_route_file") or os.devnull)
    try:
        return known_resources(route, path, jobs, set(attempts))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _drain_attempt(metadata, resources, grace, kill_wait):
    """TERM, then KILL after the grace, the attempt's own exact processes; True once none is left."""
    deadline, sent = time.monotonic() + grace + kill_wait, set()
    while True:
        try:
            processes, observed = _agent_processes(metadata, resources)
        except OSError:
            processes, observed = [], False
        if observed and not processes:
            return True
        if time.monotonic() >= deadline:
            return False
        escalated = time.monotonic() >= deadline - kill_wait
        for pid, start in processes:
            if (pid, start, escalated) not in sent:
                _signal(pid, start, signal.SIGKILL if escalated else signal.SIGTERM)
                sent.add((pid, start, escalated))
        time.sleep(0.02)


def _plan(jobs, rows, aid):
    """What stopping ``aid`` (and its registered descendants) still has to do, before any
    authority check or effect: ``work`` (open, or stopped with processes still observed),
    ``settle`` (stopped, nothing left running) and ``unknown`` (processes not observable,
    with whether the row is still open). A stop that already settled needs no parent."""
    attempts = _owned_attempts(None, rows, aid)
    work, settle, unknown = [], [], []
    # Children first: a stopped parent never leaves a running child behind it.
    for current in sorted(attempts - {aid}) + [aid]:
        fields, meta = rows[current]
        if fields[1] not in OPEN and not _user_stopped(meta):
            continue  # its own committed result stands
        resources = _known_resources(meta, jobs, attempts)
        try:
            # An open row is work whichever processes it has, so no run record is read before the
            # caller's authority is checked; only a stopped one asks which of them are a run's.
            processes, observed = ([], False) if resources is None else _agent_processes(
                meta, resources, registered=None if fields[1] in OPEN else _compute_run_registered)
        except OSError:
            processes, observed = [], False
        if not observed:
            unknown.append((current, fields[1] in OPEN))
        elif fields[1] in OPEN or processes:
            work.append((current, fields, meta, resources))
        else:
            settle.append(current)
    return work, settle, unknown


def _settle_stopped(jobs, aid):
    """Once nothing of it runs: its cleanup receipt, then its parent's notice (both idempotent)."""
    DC.resolve_attempt_cleanup(jobs, aid, apply=True)
    from dispatch_completion_join import materialize_after_terminal_close
    materialize_after_terminal_close(jobs, aid)


def _execute(jobs, work, settle, grace, kill_wait, evidence=None):
    stopped, pending = [], []
    for current, fields, meta, resources in work:
        if fields[1] in OPEN:
            # Committed before any signal, so a late result or launch cannot replace it. Only
            # the same open row closes: a result committed first, a route close that owns the
            # row, or a changed process identity leaves it untouched.
            identity = ("pid", "pid_start", "launch_claimed")
            closed = DC.close_attempt_row_if(
                jobs, current, STOP_NOTE,
                lambda fresh, meta=meta: all(DC.parse_registry_metadata(fresh[5]).get(key, "")
                                             == meta.get(key, "") for key in identity),
                evidence=dict(evidence or STOP_EVIDENCE))
            if not closed:
                fresh = _rows(jobs, {current}).get(current)
                if fresh and fresh[0][1] in OPEN:
                    pending.append(current)  # a route close owns it, or its process changed
                    continue
                if not (fresh and _user_stopped(fresh[1])):
                    continue  # a result committed first stands
        stopped.append(current)
        if _drain_attempt(meta, resources, grace, kill_wait):
            settle.append(current)
        else:
            pending.append(current)  # the same close again finishes it; nobody is told yet
    for current in settle:
        _settle_stopped(jobs, current)
    return stopped, pending


def stop_attempt(attempt_id, *, jobs=None, grace=0.3, kill_wait=0.5):
    """`close` naming one attempt that is not a route owner: stop exactly that attempt.

    Its route, owner and siblings keep running; its parent receives the cancelled
    result like any other child result once nothing of it runs. None for an owner,
    whose stop is the route close. Repeating the same close finishes a stop left pending.
    """
    jobs = jobs_path(jobs)
    rows = _rows(jobs)
    if attempt_id not in rows or rows[attempt_id][1].get("worker_type") == "owner":
        return None
    work, settle, unknown = _plan(jobs, rows, attempt_id)
    if work:
        _require_stopper(rows, attempt_id, jobs)
    stopped, pending = _execute(jobs, work, settle, grace, kill_wait)
    pending += [aid for aid, _open in unknown]
    fields, meta = _rows(jobs, {attempt_id})[attempt_id]
    return {"attempt_id": attempt_id, "route_id": meta.get("route_id"), "route_node": meta.get("route_node"),
            "route_closed": False, "worker_type": meta.get("worker_type", ""),
            "state": "termination-pending" if pending else "cancelled" if _user_stopped(meta) else "terminal",
            "status": fields[1], "note": meta.get("note", ""), "stopped_attempts": stopped,
            "pending_attempts": pending}


# A worker that ends leaves nothing running that it started: the called worker's result would reach no one.
CALLER_ENDED_EVIDENCE = {**STOP_EVIDENCE, "reconcile_reason": "caller-ended"}


def stop_called_workers(jobs, caller_attempt_id, *, grace=0.3, kill_wait=0.5):
    """The worker `caller_attempt_id` has ended: stop the unit workers it started that still run.

    Their results would reach no one, and a worker with no caller above it is left running by
    nothing else. Each is closed as the same typed cancellation a stop makes, with everything
    below it. A called worker that already ended stands; nothing here waits for a stopped one.
    Returns the attempts stopped (empty when it started none, or none still runs)."""
    return _stop_open(jobs, lambda _aid, meta: meta.get("caller_attempt_id") == caller_attempt_id, CALLER_ENDED_EVIDENCE,
                      grace, kill_wait)


PAST_END_EVIDENCE = {**STOP_EVIDENCE, "reconcile_reason": "run-until"}


def stop_past_end(jobs, attempt_id, *, grace=0.3, kill_wait=0.5):
    """The worker was opened to answer by a time that has passed (``--run-until``): the watcher stops it and what is below it, as the
    same typed cancellation. A result already committed stands. Returns the attempts stopped."""
    return _stop_open(jobs, lambda aid, _meta: aid == attempt_id, PAST_END_EVIDENCE, grace, kill_wait)


def _stop_open(jobs, chosen, evidence, grace, kill_wait):
    try:
        jobs = jobs_path(jobs)
        rows = _rows(jobs)
        called = [aid for aid, (fields, meta) in rows.items() if chosen(aid, meta) and (
            fields[1] in OPEN or evidence is PAST_END_EVIDENCE and _user_stopped(meta))]
        if not called:
            return []
        work, settle = [], []
        for aid in called:
            planned, settled, _unknown = _plan(jobs, rows, aid)
            work += [item for item in planned if item[0] not in {w[0] for w in work}]
            settle += settled
        stopped, _pending = _execute(jobs, work, settle, grace, kill_wait, evidence=evidence)
        return stopped
    except (OSError, ValueError, DC.DispatchContractError):
        return []   # a result already committed, or a registry that cannot be read, is left as it is


def explain_stop(receipt, translate):
    """Add the relaunch fact to a receipt of a frame leg that is actually stopped.

    It is an explanation, never ``next_step``: a main session follows ``next_step``
    first, and nothing is to be done now. A terminal or still-pending stop gets nothing.
    """
    if receipt.get("worker_type") == "frame" and receipt.get("state") == "cancelled":
        receipt["explanation"] = translate("route.close.stopped_leg_next")
    return receipt


def explain_pending(receipt, translate):
    """Add the way on to a parent close that is still terminating; it names existing commands only."""
    if receipt.get("state") == "termination-pending" and receipt.get("reason") == NOTE:
        receipt["next_step"] = translate("route.close.pending_next")
    return receipt


def stop_route_legs(route, *, jobs=None, grace=0.3, kill_wait=0.5):
    """Route close of a route whose running work is its frame legs: stop those legs first.

    Only a leg that still runs needs the parent, and every such leg's authority is
    checked before any leg is stopped. Legs already stopped hold nothing up.
    """
    jobs = jobs_path(jobs)
    if not jobs.exists():
        return None
    rows = _rows(jobs)
    plans = [(aid, _plan(jobs, rows, aid)) for aid, (fields, meta) in rows.items()
             if meta.get("worker_type") == "frame" and meta.get("dispatch_depth") == "1"
             and (meta.get("route_id"), meta.get("route_hash")) == (route["route_id"], route["route_hash"])
             and (fields[1] in OPEN or _user_stopped(meta))]
    for aid, (work, _settle, _unknown) in plans:
        if work:
            _require_stopper(rows, aid, jobs)
    stopped, pending = [], []
    for aid, (work, settle, unknown) in plans:
        done, waiting = _execute(jobs, work, settle, grace, kill_wait)
        stopped += done
        # A leg that may still run holds the record open; a stopped one does not.
        pending += waiting + [current for current, still_open in unknown if still_open]
    if not stopped and not pending:
        return None
    return {"state": "termination-pending" if pending else "cancelled", "reason": STOP_NOTE,
            "route_id": route["route_id"], "stopped_attempts": stopped, "pending_attempts": pending}


def _close_attempts(route, path, jobs, rows, stop_resources):
    """``(owner, attempts)`` this close would stop, or None when it stops nothing; refuses who may not."""
    owner, succeeded = _owner(route, path, jobs, rows)
    if succeeded:
        return None
    roots = [owner] if owner else []
    if not roots:
        # Frame and unit routes have no owner yet (or at all). An OPEN
        # unit leg finishes its route on its own, so a default close
        # claims it in the same journal before any signal; run and
        # stopped legs of a full stop keep the --stop-resources gate.
        identity = route["route_id"], route["route_hash"]
        worktree = Path(route["cwd"]).resolve()
        for aid, (fields, meta) in rows.items():
            is_frame_leg = meta.get("worker_type") == "frame"
            is_unit_leg = (route.get("capability") == "unit" and DC.finishes_route(meta)
                           and meta.get("worker_type") != "owner")
            if not (is_frame_leg or is_unit_leg):
                continue
            if (meta.get("dispatch_depth") != "1"
                    or (meta.get("route_id"), meta.get("route_hash")) != identity
                    or Path(fields[3]).resolve() != worktree):
                continue
            if fields[1] in OPEN:
                if is_unit_leg or stop_resources:
                    _require_stopper(rows, aid, jobs)
                    roots.append(aid)
            elif stop_resources and _user_stopped(meta):
                # A full stop also ends what a stopped leg left (its summary owner,
                # linked resources), so every leg needs its parent. Without the flag,
                # `stop_route_legs` closes stopped legs from any session.
                _require_stopper(rows, aid, jobs)
                roots.append(aid)
    if not roots:
        return None
    return owner, set().union(*(_owned_attempts(route, rows, aid) for aid in roots))


def request(route, path, *, jobs=None, stop_resources=False, summary=None, commit=None):
    """Serialize the intent with PASS and actual launch claims; no signal here."""
    jobs, path = jobs_path(jobs), Path(path)
    if not jobs.exists():
        return None
    ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
    with ledger.lock():
        existing = intent(route, jobs)
        if existing:
            return existing
        outcome = path.with_suffix(".outcome.json")
        if outcome.exists() and json.loads(outcome.read_text()).get("terminal_gate_proven") is True:
            return None
        # Authority first, then every file read, both before the registry lock: other work
        # registers and settles under it. Inside, the same judgment is made again on the
        # locked rows; a run started in between is found by `continue_close`, like a later one.
        chosen = _close_attempts(route, path, jobs, _rows(jobs), stop_resources)
        if chosen is None:
            return None
        registered = _registry_rows(route, jobs)
        runs = _route_runs(route, path, jobs, chosen[1])
        jobs.parent.mkdir(parents=True, exist_ok=True)
        with Path(str(jobs) + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = _rows(jobs)
            chosen = _close_attempts(route, path, jobs, rows, stop_resources)
            if chosen is None:
                return None
            owner, attempts = chosen
            value = {"route": route, "route_file": str(path.resolve()),
                     "owner_attempt_id": owner, "attempts": sorted(attempts),
                     "stop_resources": bool(stop_resources), "at": WS.now_iso(),
                     "summary": summary, "head_commit": commit}
            value["resources"] = _linked(route, path, jobs, attempts, registered, runs)
            # A finished run has nothing left to protect. Every pass reads the registries again,
            # so this copy only stands in for one that cannot be read later.
            value["protected_resources"] = [
                r for r in _known(registered) if r["row"].get("status") not in {"succeeded", "failed"}]
            # Capture escaped payloads before stopping their launcher or agent.
            value["resource_branches"] = resource_branches(value["resources"])
            value["workflow_processes"] = sorted(_workflow_processes(route, ledger)[0])
            value["observer_namespace"] = DC.process_namespace_identity()
            # The intent is durable before either the launch fence or any signal.
            ledger._append({"at": value["at"], "route_id": route["route_id"],
                            "route_hash": route["route_hash"], "actor": "parent-close",
                            "evidence": {"parent_close": value}})
            updates = {}
            for aid, (fields, meta) in rows.items():
                if aid in attempts and fields[1] in OPEN:
                    fields[5] = DC._updated_attempt_metadata(fields[5], {
                        "parent_close_requested": "1", "parent_close_route_id": route["route_id"],
                        "parent_close_route_hash": route["route_hash"],
                        "parent_close_stop_resources": str(int(stop_resources)),
                    })
                updates[aid] = "\t".join(fields)
            if rows:
                lines = []
                for line in jobs.read_text().splitlines():
                    fields = line.split("\t")
                    aid = DC.parse_registry_metadata(fields[5]).get("attempt_id") if len(fields) == 6 else None
                    lines.append(updates.get(aid, line))
                DC._atomic_registry_replace(jobs, lines)
            return value


_READERS = 32      # small files on a shared mount: waiting, not work


def _registry_rows(route, jobs):
    """Every run of the resource registries this machine indexes or this route's watches name,
    as ``(registry, run_id, row, held)``; ``held`` is a run a watch in this route's ledger names."""
    import resource_run_registry as RR
    registries, _ = RR.indexed_paths()
    ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
    armed_dir = ledger.root / "armed"
    named = set()
    for record in [*armed_dir.glob("*.json"), *armed_dir.glob("resource-runs/**/*.json")]:
        try:
            armed = json.loads(record.read_text())
        except (OSError, ValueError):
            continue
        # Position is ownership: a watch in this ledger holds its run even
        # though its own route fields may still name the route that recorded it.
        if armed.get("resource_registry"):
            registries.append(Path(armed["resource_registry"]))
            if armed.get("predecessor_kind") == "resource" and armed.get("predecessor_id"):
                named.add((str(Path(armed["resource_registry"])), armed["predecessor_id"]))

    def read(registry):
        try:
            return registry, json.loads(registry.read_text())
        except (OSError, ValueError):
            return registry, None

    with ThreadPoolExecutor(_READERS) as pool:
        found = list(pool.map(read, sorted(set(registries))))
    rows = []
    for registry, data in found:
        if isinstance(data, dict) and isinstance(data.get("runs"), dict):
            rows += [(str(registry), rid, run, (str(registry), rid) in named)
                     for rid, run in data["runs"].items() if isinstance(run, dict)]
    return rows


def _resource(registry, rid, run):
    return {"kind": "resource", "run_id": rid, "registry": registry, "row": {**run, "_registry": registry}}


def _known(registered):
    return [_resource(registry, rid, run) for registry, rid, run, _held in registered]


def known_resources(route, path, jobs, attempts):
    """What a stop must recognise as someone's run: every registered resource row.

    Compute runs are not listed. A stop meets one only as a process that carries its id, and
    `_agent_processes` then asks that one record (`_compute_run_registered`), so the answer
    covers every recorded run and does not cost more as records pile up."""
    return _known(_registry_rows(route, jobs))


def _took_over(route):
    """Only the successor of an owner-pin handoff holds runs another route started (`pin_handoff_holder`)."""
    return (route.get("continuation_contract_version") == 1
            and str(route.get("reason") or "").startswith("owner-pin-handoff:"))


def _holds(route, holder):
    return bool(holder.get("observed", True) and holder.get("inherited")
                and (holder.get("route_id"), holder.get("route_hash")) == (route["route_id"], route["route_hash"]))


def _handed_over_runs(route, path):
    """Compute runs the previous route's outcome kept: `pin_handoff_holder` moves no other one here.
    None when that list cannot be read, so that every record is asked."""
    try:
        outcome = json.loads(path.resolve().with_name(route["source_route_id"] + ".outcome.json").read_text())
        return {item["run_id"] for item in outcome["resources"] if item.get("kind") == "compute"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


_RUN_STAMP = re.compile(r"-(\d{8}-\d{6})(?=-|$)")      # `compute-hosts._run_id`
# What pathlib's own listing passes over: no such record, or one this user may not read.
_NO_RECORD = {errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP, errno.EACCES, errno.EPERM}


def _first_stamp(jobs, attempts):
    """The earliest folder time a run of these attempts can carry; "" when that is not known.

    A run starts after its attempt is registered. Its folder is named in the launching server's
    local time, so two days cover any time zone and an ordinary clock error."""
    try:
        rows = _rows(Path(jobs), attempts)
        first = min(datetime.fromisoformat(rows[aid][0][0].replace("Z", "+00:00")) for aid in attempts)
        return (first.astimezone() - timedelta(days=2)).strftime("%Y%m%d-%H%M%S")
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return ""


def _route_runs(route, path, jobs, attempts):
    """Compute runs recorded for this route, as ``(attempt_id, resource)``; None for a run it took over.

    Folder names alone rule out what started before ``attempts`` did. The rest are read side by
    side. A name with no single time in it is always read."""
    compute = _compute()
    try:
        config = compute.load_config()
    except compute.ConfigError:
        return []
    if compute._namespace_self(config):
        return []
    root = Path(config["run_root"])
    try:
        names = os.listdir(root)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []
    handed_over = _handed_over_runs(route, path) if _took_over(route) else set()
    first, own, route_file = _first_stamp(jobs, attempts), str(route["route_id"]).encode(), str(path.resolve())

    def worth_reading(name):
        stamps = _RUN_STAMP.findall(name)
        return handed_over is None or name in handed_over or len(stamps) != 1 or stamps[0] >= first

    def read(name):
        try:
            data = (root / name / "meta.json").read_bytes()
        except OSError as error:
            if error.errno in _NO_RECORD:
                return None
            raise
        asked = handed_over is None or name in handed_over
        if not asked and own not in data:
            return None
        try:
            meta = json.loads(data)
        except ValueError:
            return None
        provenance = (meta.get("provenance") if isinstance(meta, dict) else None) or {}
        binding = provenance.get("route") or {}
        exact = binding.get("route_id") == route["route_id"] and binding.get("route_file") == route_file
        return (name, provenance, exact) if exact or asked else None

    def resource(found):
        name, attempt = found
        state = compute._run_state(config, name)
        return attempt, {"kind": "compute", "run_id": name,
                         "state": "stopped" if state["stop_reason"] else state["state"],
                         "config": str(compute.config_path()), "record": str(root / name / "meta.json")}

    import dispatch_resource_wait as OWNER_RESOURCE
    with ThreadPoolExecutor(_READERS) as pool:
        runs = []
        for name, provenance, exact in filter(None, pool.map(read, filter(worth_reading, names))):
            if (handed_over is None or name in handed_over) and _holds(
                    route, OWNER_RESOURCE.compute_holder(provenance, run_id=name)):
                runs.append((name, None))
            elif exact:
                runs.append((name, provenance.get("attempt_id") or ""))
        return list(pool.map(resource, runs))


def _linked(route, path, jobs, attempts, registered, runs):
    import dispatch_resource_wait as OWNER_RESOURCE
    result, took_over = [], _took_over(route)
    route_file, nodes = str(path.resolve()), {n["id"] for n in route.get("nodes", [])}
    for registry, rid, run, held in registered:
        owner = run.get("owner_wait") or {}
        exact = not (run.get("route") != route_file
                or run.get("parent_attempt_id") not in attempts
                or run.get("jobs") not in {None, "", str(jobs)}
                or owner.get("route_hash", route["route_hash"]) != route["route_hash"]
                or run.get("node") not in nodes)
        if exact or held or took_over and _holds(route, OWNER_RESOURCE.resource_holder(run)):
            result.append(_resource(registry, rid, run))
    # compute-hosts already records route + starting attempt in each run's meta.
    return result + [found for attempt, found in runs if attempt is None or attempt in attempts]


def linked_resources(route, path, jobs, attempts, registered=None):
    """Discover existing run records, never GPU census or a project-name match."""
    return _linked(route, path, jobs, attempts,
                   _registry_rows(route, jobs) if registered is None else registered,
                   _route_runs(route, path, jobs, attempts))


def _compute_run_registered(run_id):
    """Whether compute-hosts recorded this run. OSError when its record cannot be read now."""
    if not run_id or run_id != os.path.basename(run_id) or run_id in {".", ".."}:
        return False
    compute = _compute()
    try:
        config = compute.load_config()
    except compute.ConfigError:
        return False
    if compute._namespace_self(config):
        return False
    try:
        return isinstance(json.loads((Path(config["run_root"]) / run_id / "meta.json").read_bytes()), dict)
    except ValueError:
        return False
    except OSError as error:
        if error.errno in _NO_RECORD:
            return False
        raise


def _compute():
    spec = importlib.util.spec_from_file_location("parent_close_compute", Path(__file__).with_name("compute-hosts.py"))
    compute = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compute)
    return compute


def _namespace_authoritative(run):
    current = DC.process_namespace_identity()
    return current is not None and run.get("pid_namespace", current) == current


def _own_processes():
    """``(pid, start, parent)`` of each live process; OSError or ValueError when one cannot be read."""
    if sys.platform == "darwin":
        listed = process_row.pids()
        if listed is None:
            raise OSError("process list unread")
        for pid in listed:
            found = process_row.row(pid)  # another user's process is never one of ours
            if found is not None and found["state"] != "Z":
                yield pid, found["start"], found["parent"]
        return
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            tail = (entry / "stat").read_text().rsplit(") ", 1)[1].split()
            if tail[0] != "Z":
                yield int(entry.name), tail[19], int(tail[1])
        except (FileNotFoundError, ProcessLookupError):
            continue


_RESOURCE_TAGS = (b"HEARTING_RESOURCE_RUN_ID=", b"HEARTING_RESOURCE_REGISTRY=")


class _ProcessWalk:
    """One reading of the process table and of each process's resource-run tag, shared by every branch asked of it."""

    def __init__(self):
        self.children, self.tagged, self.listed, self.tags_read = [], {}, True, True
        try:
            for child, start, parent in _own_processes():
                self.children.append((child, start, parent))
                try:
                    env = DC.process_environ(child)
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
                except (OSError, ValueError):
                    self.tags_read = False
                    continue
                tags = [[item[len(name):] for item in env if item.startswith(name)] for name in _RESOURCE_TAGS]
                for pair in ((rid, registry) for rid in tags[0] for registry in tags[1]):
                    self.tagged.setdefault(pair, set()).add((child, start))
        except (OSError, ValueError, IndexError):
            self.listed = False


def _branch(run, seeds=(), walk=None):
    """Exact root/descendant identities, including descendants in another group."""
    if not _namespace_authoritative(run):
        return set(), False
    selected = set()
    for pid, start in seeds:
        visible, actual, state = DC.process_observation(int(pid))
        if visible == "inaccessible":
            return selected, False
        if visible == "present" and actual == str(start) and state != "Z":
            selected.add((int(pid), str(start)))
    try:
        pid, start = int(run["pid"]), str(run["starttime"])
    except (KeyError, ValueError, TypeError):
        return selected, False
    visible, actual, state = DC.process_observation(pid)
    if visible == "inaccessible":
        return selected, False
    if visible == "present" and actual == start and state != "Z":
        selected.add((pid, start))
    walk = walk or _ProcessWalk()
    if run.get("run_id") and run.get("_registry"):
        selected |= walk.tagged.get((run["run_id"].encode(), run["_registry"].encode()), set())
        if not walk.tags_read:
            return selected, False
    if not walk.listed:
        return selected, False
    while True:
        parents = {p for p, _ in selected}
        descendants = {(p, s) for p, s, parent in walk.children if parent in parents} if parents else set()
        if descendants <= selected:
            return selected, True
        selected |= descendants


def resource_branches(resources):
    rows = [r for r in resources if r["kind"] == "resource"]
    walk = _ProcessWalk() if rows else None
    return {r["run_id"]: sorted(_branch(r["row"], walk=walk)[0]) for r in rows}


def _protected_records(resources):
    protected, walk = {}, None
    for resource in resources:
        if resource["kind"] != "resource":
            continue
        run = resource["row"]
        if not _namespace_authoritative(run):
            continue  # A foreign namespace's PID is never a local PID authority.
        walk = walk or _ProcessWalk()
        branch, _ = _branch(run, walk=walk)
        protected.update(dict.fromkeys(branch, resource))
        supervision = run.get("supervision") or {}
        if supervision.get("pid") and supervision.get("starttime"):
            watcher = (int(supervision["pid"]), str(supervision["starttime"]))
            if resource.get("parent_close_linked"):
                visible, actual, state = DC.process_observation(watcher[0])
                if visible == "present" and actual == watcher[1] and state != "Z":
                    protected[watcher] = resource
            else:
                protected.update(dict.fromkeys(
                    _branch({**run, "pid": watcher[0], "starttime": watcher[1]}, walk=walk)[0], resource))
    return protected


def _protected(resources):
    return set(_protected_records(resources))


def _workflow_processes(route, ledger, seeds=()):
    selected = set()
    for pid, start in seeds:
        visible, actual, state = DC.process_observation(int(pid))
        if visible == "inaccessible":
            return selected, False
        if visible == "present" and actual == str(start) and state != "Z":
            selected.add((int(pid), str(start)))
    claims = {key: row for key, row in ledger.claims().items()
              if row.get("route_id") == route["route_id"]}
    if not claims:
        return selected, True
    listed = (process_row.pids() if sys.platform == "darwin" else
              [int(entry.name) for entry in Path("/proc").iterdir() if entry.name.isdigit()])
    if listed is None:
        return selected, False
    for pid in listed:
        parent = None
        try:
            if sys.platform == "darwin":
                found = process_row.row(pid)
                if found is None:
                    continue  # another user's process, or one that ended
                parent = found["parent"]
            else:
                entry = Path("/proc") / str(pid)
                if entry.stat().st_uid != os.getuid():
                    continue
                parent = int((entry / "stat").read_text().rsplit(") ", 1)[1].split()[1])
            env = dict(item.split(b"=", 1) for item in DC.process_environ(pid) if b"=" in item)
            key = env.get(b"AGENT_WORKFLOW_CLAIM", b"").decode(errors="replace")
            claim = claims.get(key)
            if (claim and env.get(b"AGENT_WORKFLOW_ROUTE_ID") == route["route_id"].encode()
                    and env.get(b"AGENT_WORKFLOW_NODE") == str(claim["successor"]).encode()):
                visible, birth, state = DC.process_observation(pid)
                if visible == "inaccessible":
                    return selected, False
                if visible == "present" and state != "Z":
                    selected.add((pid, birth))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, ValueError, KeyError):
            # Unrelated same-user processes need not expose their environment.
            # Unreadability inside the exact captured branch remains pending.
            if pid in {p for p, _ in selected} or (
                    parent in {p for p, _ in selected}):
                return selected, False
            continue
    return selected, True


def _drain_workflow(value, ledger, resources, grace, kill_wait):
    namespace = DC.process_namespace_identity()
    if value.get("observer_namespace", namespace) != namespace:
        # The launching reaper may resume a close from another namespace.
        # With no workflow launch claims or saved PIDs, it has no separate
        # workflow processes to prove gone.
        return not value.get("workflow_processes") and not any(
            claim.get("route_id") == value["route"]["route_id"] for claim in ledger.claims().values())
    deadline, sent = time.monotonic() + grace + kill_wait, set()
    while True:
        processes, observed = _workflow_processes(value["route"], ledger, value.get("workflow_processes", []))
        if not observed:
            return False
        if not processes:
            # An empty set stays empty under subtraction; skip the /proc-wide
            # protected-record scan.
            return True
        processes -= _protected(resources)
        if not processes:
            return True
        escalated = time.monotonic() >= deadline - kill_wait
        for pid, birth in processes:
            if escalated or (pid, birth) not in sent:
                _signal(pid, birth, signal.SIGKILL if escalated else signal.SIGTERM)
                sent.add((pid, birth))
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _classify_agent_processes(meta, resources, *, terminal=False, registered=None):
    """Filter resource branches before selecting exact agent PID/start pairs.

    ``registered`` tells whether a compute run outside ``resources`` is recorded at all."""
    if meta.get("launch_claimed") == "0" and not meta.get("pid"):
        return [], True, {}
    identities = DC.authoritative_process_identities(meta)
    identity = identities[0] if identities else None
    if identity is None:
        return [], DC.attempt_process_quiescence(meta, terminal_receipt=terminal).state == "quiescent", {}
    visibility, actual, leader_state = DC.process_observation(identity.pid)
    if visibility == "inaccessible":
        return [], False, {}
    # Reuse is absence of the old leader, never authority over the new group.
    reused = visibility == "present" and actual != identity.expected_start
    group = (DC.ProcessGroupObservation("empty") if reused else
             DC.process_group_observation(identity.pid))
    # macOS shows no environment of an Apple program whose parent has ended. In the worker's own group
    # it is the worker's all the same: no process joins a group of another session, and every registered
    # run starts in a session of its own. A member with no start is another user's and stays unread.
    told = {(p, s) for p, s, state in group.members if s and state != "Z"} if sys.platform == "darwin" else set()
    tagged = DC.attempt_tagged_descendants(meta, told=told)
    members = {(p, s) for p, s, state in (*group.members, *tagged.members) if state != "Z"}
    if visibility == "present" and actual == identity.expected_start and leader_state != "Z":
        members.add((identity.pid, actual))
    ambiguous = {int(r["row"]["pid"]) for r in resources if r["kind"] == "resource"
                 and not _namespace_authoritative(r["row"]) and str(r["row"].get("pid", "")).isdigit()}
    if any(pid in ambiguous for pid, _ in members):
        if (visibility == "present" and actual == identity.expected_start
                and leader_state != "Z" and identity.pid not in ambiguous):
            return [(identity.pid, actual)], True, {}
        return [], False, {}  # An ambiguous resource cannot become an agent target.
    preserved = {pair: record for pair, record in _protected_records(resources).items()
                 if pair in members} if members else {}
    members -= preserved.keys()
    # Resource-run environment tags also identify a re-setsid branch.
    run_ids, asked = {r["run_id"] for r in resources}, {}
    compute_records = {r["run_id"]: r for r in resources if r["kind"] == "compute"}
    agents = []
    observed = group.state != "unverifiable" and tagged.state != "unverifiable"
    for pid, start in sorted(members, reverse=True):
        try:
            env = DC.process_environ(pid)
        except FileNotFoundError:
            continue
        except OSError:
            if (pid, start) not in told:
                observed = False
                continue
            env = []
        tag = b"HEARTING_COMPUTE_RUN_ID="
        tags = {item[len(tag):].decode(errors="surrogateescape") for item in env if item.startswith(tag)}
        matches = sorted(tags & run_ids)
        if not matches and registered:
            try:
                asked.update({rid: registered(rid) for rid in tags - asked.keys()})
            except OSError:
                observed = False  # its run could not be looked up: as unread as its environment
                continue
            matches = sorted(rid for rid in tags if asked[rid])
        if matches:
            # Keep cleanup's existing selection. Continuation preserves only a
            # registered compute record, never a resource-only ID used as a compute tag.
            for rid in matches:
                if rid in compute_records:
                    preserved[(pid, start)] = compute_records[rid]
                    break
            continue
        agents.append((pid, start))
    return agents, observed, preserved


def identity_unobservable(meta):
    """True once an open row's identity can never be had from this observer.

    The row names a namespace-local PID recorded from another PID namespace, no
    host mapping gives an authoritative identity, every PID namespace the row
    recorded has left the host (``namespace_gone``: nothing the attempt started
    can be running anywhere, so an environment denied here cannot be its
    descendant's), and a fresh, complete tag walk attributed nothing
    (``observer-namespace-mismatch``). That is an exact fact, not a read that
    may succeed next time: a recorded namespace still present (the child may
    share this observer's PID space with an environment it denies for now), an
    unverifiable namespace walk, a procfs read failure, a visible tagged
    process, or any identity keeps the ordinary answer. Nothing is signalled on
    the strength of this answer.
    """
    if DC.authoritative_process_identities(meta):
        return False
    current, recorded = DC.process_namespace_identity(), meta.get("pid_observer_ns", "")
    if not current or not recorded or current == recorded or meta.get("pid_scope") != "namespace-local":
        return False
    if DC.namespace_gone(meta) != "extinct":
        return False
    # A caller's shared snapshot may predate a process born meanwhile.
    with DC.process_table_scan_scope(fresh=True):
        probe = DC.attempt_tagged_descendants(meta)
    return probe.state == "unverifiable" and probe.reason == "observer-namespace-mismatch"


def unobservable_pending(result):
    """True when every attempt a pending close waits for is confirmed unobservable.

    Re-judging such a close only reproduces the same answer, so a watcher may
    stop asking. A close that also waits on a workflow, a resource, or an
    attempt whose identity can still be read is not covered.
    """
    pending = (result or {}).get("pending_attempts") or []
    return bool(pending) and (result or {}).get("state") == "termination-pending" \
        and set(pending) <= set(result.get("unobservable_attempts") or [])


def _agent_processes(meta, resources, *, terminal=False, registered=_compute_run_registered):
    """The attempt's own processes. A compute run's are never among them, whoever started the run."""
    agents, observed, _ = _classify_agent_processes(meta, resources, terminal=terminal, registered=registered)
    return agents, observed


def _close_attempt_processes(meta, resources, *, terminal, stop_resources):
    if not stop_resources:
        return _agent_processes(meta, resources, terminal=terminal)
    # Each signal and absence check needs a fresh /proc observation, even
    # when recovery is driven by a batch observer holding a shared snapshot.
    with DC.process_table_scan_scope(fresh=True):
        agents, observed = _agent_processes(meta, resources, terminal=terminal)
    # The detached summary owner is outside ordinary worker completion. Its
    # separate process identity is recorded by the same launch transaction.
    from dispatch_summary import owner_process_observation
    summary_state, summary = owner_process_observation(meta)
    if summary is not None and summary not in agents:
        agents.insert(0, summary)
    return agents, observed and summary_state != "unknown"


def owner_resources(meta, jobs):
    """Registered resources linked to one owner attempt, or None when unreadable."""
    import owner_route_binding as OWNER
    try:
        binding, _ = OWNER.resolve_owner_route_lifecycle(jobs, owner_attempt_id=meta["attempt_id"])
        if binding is None:
            return None
        _, route = OWNER._verified_binding(binding)
        return linked_resources(route, Path(binding.route_file), Path(jobs), {meta["attempt_id"]})
    except (OWNER.OwnerRouteBindingError, OSError, ValueError, KeyError, TypeError):
        return None


def _session_of(pid):
    try:
        return os.getsid(pid)
    except OSError:
        return None


def owner_consumer_session(meta, resources):
    """The governed process's session when it holds every unregistered owner process.

    Registered payloads run in sessions of their own. When they are running and
    nothing else of the owner is outside this session, stopping it leaves
    exactly the state consumer recovery restores.
    """
    identities = DC.authoritative_process_identities(meta)
    if not identities or not DC.attempt_scan_namespace_authority(meta):
        return None
    visibility, actual, state = DC.process_observation(identities[0].pid)
    if visibility != "present" or actual != identities[0].expected_start or state == "Z":
        return None
    session = _session_of(identities[0].pid)
    agents, observed, preserved = _classify_agent_processes(meta, resources)
    if (session is None or not observed or not preserved
            or any(_session_of(pid) != session for pid, _ in agents)):
        return None
    return session


def stop_owner_consumer(meta, resources, session, *, grace=2.0, kill_wait=1.0):
    """Stop one open owner's consumer session; nothing is cancelled or settled.

    The same attempt continues through consumer recovery, and only members of
    that session are signalled, so registered payloads keep running.
    """
    deadline = time.monotonic() + grace + kill_wait
    sent = set()
    while True:
        agents, _, _ = _classify_agent_processes(meta, resources)
        targets = [(pid, start) for pid, start in agents if _session_of(pid) == session]
        if not targets:
            # Its summary observer follows the stopped identity; the restored
            # consumer attaches its own.
            pid, start = meta.get("summary_owner_pid", ""), meta.get("summary_owner_pid_start", "")
            if pid.isdigit() and start:
                _signal(int(pid), start, signal.SIGTERM)
            return True
        if time.monotonic() >= deadline:
            return False
        escalated = time.monotonic() >= deadline - kill_wait
        for pid, start in targets:
            if (pid, start, escalated) not in sent:
                _signal(pid, start, signal.SIGKILL if escalated else signal.SIGTERM)
                sent.add((pid, start, escalated))
        time.sleep(0.05)


def owner_continuation_processes(meta, jobs):
    """Owner execution may end while its registered payloads keep running.

    Whole-attempt quiescence and cleanup retain their meaning. This observation
    grants no resource launch or signal authority and writes no run record.
    """
    proof = DC.attempt_process_quiescence(meta, terminal_receipt=True)
    if (meta.get("worker_type") != "owner" or jobs is None
            or proof.state != "live" or proof.reason != "attempt-descendant-live"):
        return proof, []
    governed = DC.attempt_governed_process_quiescence(meta)
    if governed.state != "quiescent":
        return governed, []
    if not DC.attempt_scan_namespace_authority(meta):
        return DC.ProcessQuiescence("unverifiable", "observer-namespace-mismatch"), []
    if DC.terminal_receipt_incomplete(meta):
        return DC.ProcessQuiescence("unverifiable", "post-exit-receipt-incomplete"), []
    resources = owner_resources(meta, jobs)
    if resources is None:
        # Without resource evidence, retain the already observed live residue.
        # Failed classification cannot grant continuation or erase that positive.
        return proof, []
    agents, observed, preserved = _classify_agent_processes(meta, resources)
    if agents:
        return DC.ProcessQuiescence("live", "attempt-descendant-live", agents[0][0]), []
    if not observed:
        return DC.ProcessQuiescence("unverifiable", "owner-process-unverifiable"), []
    remaining = DC.attempt_tagged_descendants(meta, preserved=set(preserved))
    if remaining.state == "populated":
        return DC.ProcessQuiescence("live", "attempt-descendant-live", remaining.members[0][0]), []
    if remaining.state != "empty":
        return DC.ProcessQuiescence("unverifiable", "attempt-descendant-unverifiable",
                                    blocker=getattr(remaining, "blocker", "")), []
    # Locations are recovery context, not another admission condition. Only
    # records with actually preserved positive identities appear in this list.
    records = {}
    for resource in preserved.values():
        pointer = {key: resource[key] for key in ("kind", "run_id", "registry", "record") if key in resource}
        records[(pointer["kind"], pointer["run_id"])] = pointer
    return DC.ProcessQuiescence("quiescent", "registered-resources-preserved"), [
        records[key] for key in sorted(records)]


def _signal(pid, start, signum):
    # Adjacent exact checks; no killpg that could include a preserved run.
    for _ in range(2):
        visibility, actual, state = DC.process_observation(pid)
        if visibility == "missing" or (visibility == "present" and (actual != start or state == "Z")):
            return
        if visibility != "present":
            return
    try:
        os.kill(pid, signum)
    except OSError:
        pass


def _non_resource_targets(meta, identity, candidates):
    # ``identity`` is None only for a pid-less row with no recorded leader
    # to anchor birth order to; the exact tagged census (and the exact
    # pid+start revalidation in ``_signal``) is the anchor then.
    expected_start = int(identity.expected_start) if identity is not None else 0
    targets = []
    for pid, start in candidates:
        if not start.isdigit() or int(start) < expected_start:
            continue
        try:
            env = DC.process_environ(pid)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if (f"{DC.ATTEMPT_DESCENDANT_ENV}={meta['attempt_id']}".encode() not in env
                or any(item.startswith((b"HEARTING_RESOURCE_RUN_ID=", b"HEARTING_RESOURCE_REGISTRY=",
                                        b"HEARTING_COMPUTE_RUN_ID=")) for item in env)):
            continue
        targets.append((pid, start))
    return targets


def reap_terminal_descendants(jobs, fields, *, grace=0.3, kill_wait=0.5):
    """Drain exact post-exit leftovers, retaining the parent-close resource policy.

    This is shared by the post-exit watcher and terminal reconcile. A result
    alone cannot stop a live leader, and a tag never grants group-wide signals.
    A pid-less never-launched row (no leader was ever claimed, e.g. a
    pre-launch probe timed out) has no identity to anchor to, but its probe
    can still leave a tagged setsid survivor; that exact tagged census is
    then the target set, still bounded and still resource-preserving.
    """
    from codex_dispatch_terminal import terminal_envelope_observed

    meta = DC.parse_registry_metadata(fields[5])
    if not DC.attempt_scan_namespace_authority(meta):
        return
    identities = DC.authoritative_process_identities(meta)
    identity = identities[0] if identities else None
    if identity is None and (meta.get("pid") or meta.get("pid_host")):
        # A leader was recorded but is not authoritative from here: keep
        # failing closed instead of guessing from the tag census alone.
        return
    if identity is not None:
        visible, birth, state = DC.process_observation(identity.pid)
        if visible == "inaccessible" or (visible == "present" and birth == identity.expected_start and state != "Z"):
            return
    route = {"route_id": meta.get("owner_route_id") or meta.get("route_id") or meta["attempt_id"],
             "route_hash": meta.get("owner_route_hash") or meta.get("route_hash", "")}
    path = Path(meta.get("owner_route_file") or meta.get("route_file") or fields[3])
    resources = known_resources(route, path, jobs, {meta["attempt_id"]})
    # The pid-less branch classifies against this one snapshot (the same
    # snapshot known_resources already took); recomputing it per pass only
    # re-walks every resource branch without new evidence.
    preserved_identities = (
        set(_protected_records(resources)) if identity is None else set())
    deadline, sent = time.monotonic() + grace + kill_wait, set()
    while True:
        current = _rows(jobs, {meta["attempt_id"]}).get(meta["attempt_id"])
        if current is None or current[0] != fields:
            return  # A successor/result writer changed the selected row.
        # A recorded leader that is provably gone (absent, a different birth
        # after pid reuse, or a zombie) cannot write more: its tagged
        # survivors are residue even on a still-open row with no terminal
        # envelope, which is exactly the hung-supervisor aftermath. A leader
        # that is present-alive or unreadable still blocks every signal.
        leader_gone = False
        if identity is not None:
            visible, birth, state = DC.process_observation(identity.pid)
            if visible == "inaccessible" or (visible == "present" and birth == identity.expected_start and state != "Z"):
                return
            leader_gone = True
        if fields[1] not in {"done", "killed", "cancelled"} and not leader_gone and not terminal_envelope_observed(meta.get("log_file")):
            return
        tagged = DC.attempt_tagged_descendants(meta)
        if tagged.state != "populated":
            return
        if identity is None:
            # No leader anchor exists, and _classify_agent_processes would
            # assume a never-launched row ran nothing -- the populated
            # tagged census just disproved that. Take the tagged members
            # minus the classified preserved resource identities; the env
            # resource filter in _non_resource_targets still applies.
            agents = [(pid, start) for pid, start, state in tagged.members
                      if state != "Z" and (pid, start) not in preserved_identities]
            observed = True
        else:
            # Reuse the complete parent-close decision, including uncertain
            # resource namespaces and branches born during this drain pass.
            agents, observed = _agent_processes(meta, resources)
        if not observed:
            return
        owned = set(agents)
        targets = _non_resource_targets(meta, identity, [
            (pid, start) for pid, start, state in tagged.members
            if state != "Z" and (identity is None or pid != identity.pid)
            and (pid, start) in owned])
        if not targets:
            return
        escalated = time.monotonic() >= deadline - kill_wait
        for pid, start in targets:
            if escalated or (pid, start) not in sent:
                _signal(pid, start, signal.SIGKILL if escalated else signal.SIGTERM)
                sent.add((pid, start))
        if time.monotonic() >= deadline:
            return
        time.sleep(0.05)


def stop_failed_launch(jobs, fields, *, grace=0.3, kill_wait=0.5):
    """Stop only the exact launch whose failure the wrapper just committed.

    Preserve resource branches and keep their governor alive. The ordinary
    post-exit resolver remains responsible for descendant receipts.
    """
    import resource_run_registry as RR
    meta = DC.parse_registry_metadata(fields[5])
    identities = DC.authoritative_process_identities(meta)
    if fields[1] != "done" or not identities or not DC.attempt_scan_namespace_authority(meta):
        return
    identity = identities[0]
    route = {"route_id": meta.get("owner_route_id") or meta.get("route_id") or meta["attempt_id"],
             "route_hash": meta.get("owner_route_hash") or meta.get("route_hash", "")}
    path = Path(meta.get("owner_route_file") or meta.get("route_file") or fields[3])
    deadline, sent = time.monotonic() + grace + kill_wait, set()
    while True:
        current = _rows(jobs, {meta["attempt_id"]}).get(meta["attempt_id"])
        if (current is None or current[0] != fields or not DC.attempt_scan_namespace_authority(meta)
                or DC.exact_process_group_signal_authority(identity.pid, identity.expected_start) != "authoritative"):
            return
        # Reuse the registry's existing typed diagnostics. An incomplete
        # inventory is not permission to turn a hidden resource into an agent.
        _, diagnostics = RR.scan()
        if any(item.get("blocking", True) for item in diagnostics):
            return "cleanup-resource-unverifiable"
        resources = known_resources(route, path, jobs, {meta["attempt_id"]})
        group = DC.process_group_observation(identity.pid)
        agents, observed = _agent_processes(meta, resources)
        if not observed or group.state == "unverifiable":
            return
        targets = _non_resource_targets(meta, identity, agents)
        if targets is None:
            return
        descendants = [pair for pair in targets if pair[0] != identity.pid]
        group_pairs = {(p, s) for p, s, state in group.members if state != "Z"}
        # Stop descendants first so the governor can reap/release normally.
        # A protected or unowned group member keeps its witness holder alive.
        targets = descendants or (targets if group_pairs <= set(targets) else [])
        if not targets:
            return
        escalated = time.monotonic() >= deadline - kill_wait
        for pid, start in targets:
            current = _rows(jobs, {meta["attempt_id"]}).get(meta["attempt_id"])
            if (current is None or current[0] != fields or not DC.attempt_scan_namespace_authority(meta)
                    or DC.exact_process_group_signal_authority(identity.pid, identity.expected_start) != "authoritative"):
                return
            if escalated or (pid, start) not in sent:
                _signal(pid, start, signal.SIGKILL if escalated else signal.SIGTERM)
                sent.add((pid, start))
        if time.monotonic() >= deadline:
            return
        time.sleep(0.05)


def _saved_branches(value, ledger):
    branches = {rid: {tuple(pair) for pair in pairs}
                for rid, pairs in value.get("resource_branches", {}).items()}
    for event in ledger.journal():
        if event.get("route_hash") != value["route"]["route_hash"]:
            continue
        for rid, pairs in (event.get("evidence") or {}).get("parent_close_resource_branches", {}).items():
            branches.setdefault(rid, set()).update(tuple(pair) for pair in pairs)
    return branches


def _resource_liveness(run):
    import resource_run_registry as RR
    if not _namespace_authoritative(run):
        return "termination-pending"
    live, _, reason = RR.classify_identity(run)
    if live in {"stale", "reaping"}:
        try:
            pid, start = int(run["pid"]), str(run["starttime"])
        except (KeyError, ValueError, TypeError):
            return "termination-pending"
        visible, actual, state = DC.process_observation(pid)
        if visible == "missing" or (visible == "present" and (actual != start or state == "Z")):
            return "exited"
        return "termination-pending"
    return live


def _save_branches(value, ledger, branches):
    with ledger.lock():
        prior = _saved_branches(value, ledger)
        merged = {rid: prior.get(rid, set()) | pairs for rid, pairs in branches.items()}
        if any(merged[rid] != prior.get(rid, set()) for rid in merged):
            ledger._append({"at": WS.now_iso(), "route_id": value["route"]["route_id"],
                "route_hash": value["route"]["route_hash"], "actor": "parent-close",
                "evidence": {"parent_close_resource_branches":
                    {rid: sorted(pairs) for rid, pairs in merged.items()}}})
    return merged


def _stop_resources(value, resources, protected_resources, ledger):
    import resource_file_wait as FILE_WAIT
    import resource_run_registry as RR
    target_ids = {(r["kind"], r["run_id"], r.get("registry")) for r in resources}
    foreign = _protected([r for r in protected_resources
        if (r["kind"], r["run_id"], r.get("registry")) not in target_ids])
    saved = _saved_branches(value, ledger)
    pending = set()
    for resource in resources:
        rid = resource["run_id"]
        if resource["kind"] == "compute":
            if resource["state"] != "running":
                continue
            try:
                subprocess.run([sys.executable, str(Path(__file__).with_name("compute-hosts.py")),
                    "stop", rid], capture_output=True, text=True, timeout=30,
                    env={**os.environ, "COMPUTE_HOSTS_CONFIG": resource["config"]})
            except (OSError, subprocess.TimeoutExpired):
                pending.add(rid)
            continue
        run = resource["row"]
        if FILE_WAIT.is_wait(run):
            continue  # nothing runs for it
        live = _resource_liveness(run)
        if live == "termination-pending":
            pending.add(rid)
            continue
        branch, observed = _branch(run, saved.get(rid, ()))
        branch -= foreign
        saved = _save_branches(value, ledger, {**saved, rid: saved.get(rid, set()) | branch})
        if not observed:
            pending.add(rid)
            continue
        # Reuse existing stop only when its group is entirely the selected
        # branch. Shared groups use the same exact TERM cleanup locally.
        pid, start = int(run["pid"]), str(run["starttime"])
        group = DC.process_group_observation(pid)
        group_pairs = {(p, s) for p, s, state in group.members if state != "Z"}
        if (live == "working" and group.state != "unverifiable" and group_pairs <= branch
                and DC.exact_process_group_signal_authority(pid, start) == "authoritative"):
            try:
                subprocess.run([sys.executable, str(Path(__file__).with_name("resource-runner.py")),
                    "--registry", resource["registry"], "stop", "--run-id", rid],
                    capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                pass
        deadline = time.monotonic() + 0.8
        term_sent = set()
        while True:
            branch, observed = _branch(run, saved.get(rid, ()))
            branch -= foreign
            saved = _save_branches(value, ledger, {**saved, rid: saved.get(rid, set()) | branch})
            if not observed:
                pending.add(rid)
                break
            if not branch:
                break
            escalated = time.monotonic() >= deadline - 0.5
            for member, birth in sorted(branch, reverse=True):
                if escalated or (member, birth) not in term_sent:
                    _signal(member, birth, signal.SIGKILL if escalated else signal.SIGTERM)
                    term_sent.add((member, birth))
            if time.monotonic() >= deadline:
                pending.add(rid)
                break
            time.sleep(0.02)
    return pending


@DC.process_table_scan_outside()      # a join inside an observer's pass reaches this
def continue_close(value, *, jobs=None, grace=0.3, kill_wait=0.5, attempt_id=None):
    """Same controller for close, join and post-exit recovery; bounded per pass.

    ``attempt_id``: the one attempt a recovery asks about. Once the close has
    settled, only that attempt's delivery is replayed; the close itself replays all."""
    jobs = jobs_path(jobs)
    route, path = value["route"], Path(value["route_file"])
    ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
    prior = settled_result(route, ledger)
    if prior:
        return _finish_close(value, prior, jobs, only=attempt_id)
    stop_resources = value["stop_resources"]
    registered = _registry_rows(route, jobs)
    resources = _resources_for_close(value, jobs, registered)
    protected = {(r["kind"], r["run_id"], r.get("registry")): r
                 for r in value.get("protected_resources", [])}
    protected.update({(r["kind"], r["run_id"], r.get("registry")): r
        for r in _known(registered)})
    protected.update({(r["kind"], r["run_id"], r.get("registry")):
        {**r, "parent_close_linked": True} for r in resources})
    protected_resources = list(protected.values())
    rows = _rows(jobs, set(value["attempts"]))
    pending = []
    unobservable = []
    # Reconstruct annotations after a crash between durable intent and registry.
    for aid in value["attempts"]:
        if aid not in rows:
            continue
        fields, meta = rows[aid]
        DC.validate_attempt_metadata(meta)
        if fields[1] not in OPEN and meta.get("parent_close_settled") == "1":
            continue
        if fields[1] in OPEN and not requested(meta):
            DC.annotate_attempt_row(jobs, aid, {
                "parent_close_requested": "1", "parent_close_route_id": route["route_id"],
                "parent_close_route_hash": route["route_hash"],
                "parent_close_stop_resources": str(int(value["stop_resources"]))})
            meta = _rows(jobs, {aid})[aid][1]
        deadline = time.monotonic() + grace + kill_wait
        sent = set()
        settled = False
        while True:
            try:
                processes, observed = _close_attempt_processes(
                    meta, protected_resources, terminal=fields[1] not in OPEN,
                    stop_resources=stop_resources)
            except OSError:
                processes, observed = [], False
            # An unreadable process can defer the proof of absence. Exact
            # targets already identified can still be stopped.
            if not observed and (not stop_resources or not processes):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
                continue
            if not processes:
                if fields[1] not in OPEN:
                    # Keep a child's earlier PASS/FAIL while remembering that
                    # its physical cleanup was also observed for this close.
                    DC.annotate_attempt_row(jobs, aid, {"parent_close_settled": "1"})
                    settled = True
                else:
                    never = DC.attempt_row_never_started(fields)
                    settled = DC.close_attempt_row_if(jobs, aid, NOTE,
                        lambda fresh: requested(DC.parse_registry_metadata(fresh[5])) and
                            _close_attempt_processes(DC.parse_registry_metadata(fresh[5]), protected_resources,
                                terminal=False, stop_resources=stop_resources) == ([], True),
                        evidence={"failure_class": "cancelled", "parent_close_settled": "1",
                                  **({"launch_outcome": "never-launched"} if never else {})})
                    if not settled:
                        current = _rows(jobs, {aid}).get(aid)
                        settled = bool(current and current[0][1] not in OPEN
                                       and current[1].get("parent_close_settled") == "1")
                if settled or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
                continue
            escalated = time.monotonic() >= deadline - kill_wait
            for pid, start in processes:
                key = (pid, start, escalated)
                if key not in sent:
                    _signal(pid, start, signal.SIGKILL if escalated else signal.SIGTERM)
                    sent.add(key)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        if not settled:
            pending.append(aid)
            # Nothing was signalled for this row and its identity cannot be had here.
            if fields[1] in OPEN and not sent and identity_unobservable(meta):
                unobservable.append(aid)
    if not _drain_workflow(value, ledger, protected_resources, grace, kill_wait):
        pending.append("workflow:" + route["route_id"])
    resource_pending = (_stop_resources(value, resources, protected_resources, ledger) if stop_resources else set())
    resources = _resources_for_close(value, jobs)
    resource_states = []
    import resource_file_wait as FILE_WAIT
    import resource_run_registry as RR
    for resource in resources:
        if resource["kind"] == "resource" and FILE_WAIT.is_wait(resource["row"]):
            live = "exited"
        elif resource["kind"] == "resource":
            live = RR.classify_identity(resource["row"])[0]
            if value["stop_resources"]:
                live = _resource_liveness(resource["row"])
                if resource["run_id"] in resource_pending:
                    live = "termination-pending"
        else:
            live = resource["state"]
        resource_states.append({"run_id": resource["run_id"], "kind": resource["kind"], "state": live,
                                "preserved": not value["stop_resources"]})
        if value["stop_resources"] and live in {"working", "reaping", "running", "termination-pending"}:
            pending.append("resource:" + resource["run_id"])
    if not pending and value.get("summary") != "owner-pin-handoff":
        FILE_WAIT.close(route, jobs)  # a pin handoff's successor goes on waiting
    if pending:
        return {"state": "termination-pending", "reason": NOTE, "pending_attempts": pending,
                "resources": resource_states,
                **({"unobservable_attempts": unobservable} if unobservable else {})}
    with ledger.lock():
        prior = settled_result(route, ledger)
        if prior:
            outcome = prior
        else:
            target = path.with_suffix(".outcome.json")
            existing = json.loads(target.read_text()) if target.exists() else {}
            if existing.get("terminal_gate_proven") is True:
                return existing
            _cancel_ledger(route, ledger)
            outcome = existing if existing.get("reason") == NOTE else {
                "schema_version": 4, "route_id": route["route_id"], "route_hash": route["route_hash"],
                "route_file": str(path), "cwd": route["cwd"], "capability": route["capability"],
                "effective_intensity": route["effective_intensity"], "closed_at": WS.now_iso(),
                "terminal_gate_proven": False, "state": "cancelled", "reason": NOTE,
                "disposition": "cancelled", "summary": value.get("summary"), "head_commit": value.get("head_commit"),
                "owner_attempt_id": value["owner_attempt_id"], "resources": resource_states,
                # The closing reader's own catalog verdict (`verify_route`), kept in the close intent.
                **({"registry_current": route["_registry_current"] is True}
                   if "_registry_current" in route else {})}
            WS._atomic_write(target, json.dumps(outcome, indent=2) + "\n")
            ledger._append({"at": WS.now_iso(), "route_id": route["route_id"],
                            "route_hash": route["route_hash"], "actor": "parent-close",
                            "evidence": {"parent_close_result": outcome}})
    return _finish_close(value, outcome, jobs)


def _finish_close(value, outcome, jobs, *, only=None):
    _finish_existing_cycle(value["route"], jobs=jobs)
    if value["stop_resources"]:
        from dispatch_completion_join import materialize_after_terminal_close
        attempts = set(value["attempts"]) if only is None else {only} & set(value["attempts"])
        for aid, (_fields, meta) in _rows(jobs, attempts).items():
            if aid in attempts and (meta.get("note") == NOTE or _user_stopped(meta)):
                materialize_after_terminal_close(jobs, aid)
    return outcome


SETTLED_NODE_STATES = {"STAGE_SUCCEEDED", "CANCELLED", "FAILED_TERMINAL"}


def _cancel_ledger(route, ledger, *, legal_only=False, reason=NOTE):
    """The ledger a parent's close leaves: every node not settled and the workflow CANCELLED.

    `legal_only`: a state the vocabulary does not let move to CANCELLED is left as it is (the COMPLETE an
    earlier turn of the route reached stays that turn's record) instead of refusing the close."""
    state = ledger.state()
    evidence = {"reason": reason}
    for node in route.get("nodes", []):
        previous = (state["nodes"].get(node["id"]) or {}).get("state")
        if previous not in SETTLED_NODE_STATES and not (
                legal_only and previous and not WS.can_transition(previous, "CANCELLED", ledger.registry_path)):
            ledger.record(node["id"], "CANCELLED", evidence=evidence, actor="parent-close")
    current = ledger.state()["workflow_state"]
    if current != "CANCELLED" and not (
            legal_only and not WS.can_transition(current, "CANCELLED", ledger.registry_path)):
        ledger.set_workflow_state("CANCELLED", evidence=evidence, actor="parent-close")


def _ended_owner(route, jobs):
    try:
        owners = [(fields, meta) for fields, meta in _rows(jobs).values()
                  if meta.get("worker_type") == "owner" and str(meta.get("dispatch_depth")) == "1"
                  and route["route_id"] in {meta.get("owner_route_id"), meta.get("route_id")}]
    except (OSError, ValueError):
        return None
    if not owners:
        return None
    fields, latest = owners[-1]
    status = fields[1]
    if (status in OPEN or DC.committed_outcome(status, latest) not in ENDED_WITHOUT_PASS
            or DC.terminal_conflict_pending(latest)):
        return None
    return latest


def ended_owner_has_result(route, *, jobs=None):
    """The latest owner ended with a committed FAIL or BLOCKED for this route revision."""
    latest = _ended_owner(route, jobs_path(jobs))
    if latest is None or not readable_result(latest):
        return False
    return (route["route_id"], route["route_hash"]) in (
        (latest.get("owner_route_id"), latest.get("owner_route_hash")),
        (latest.get("route_id"), latest.get("route_hash")),
    )


def finish_ended_owner_close(route, outcome, *, jobs=None):
    """The rest of a `close` that found no running owner to stop and does not prove the route's gate.

    The route's latest registered owner had already ended, and its end is a committed failure or
    cancellation (FAIL, BLOCKED, a format error, a death the runtime committed as `dead-*`, a stop): the ledger
    and the cycle end as the close
    of a running owner leaves them (`continue_close`): the ledger CANCELLED and the open cycle sealed
    `abandoned`, never `completed`. A proven close is the route's PASS and is not touched. Neither is a route
    whose latest owner ended PASS or whose end is not settled yet (a deferred completion, a terminal conflict
    under review, a row no outcome reads from), whose completion may still prove the gate and seal the cycle,
    nor one with no registered owner (inline or legacy work, whose later exact completion may still consume
    an unproven close), nor a cycle a continuation of this route writes into (its leaf route, `_finalize_route`,
    is not this one): that route's own close or completion finishes it. The same close run again finishes what
    a busy lock left (only while the cycle is still open; a sealed cycle is left as it is, and the ledger takes
    no second entry). Nothing here waits or refuses: the closure stands."""
    if outcome.get("terminal_gate_proven") is True:
        return False
    jobs = jobs_path(jobs)
    if _ended_owner(route, jobs) is None:
        return False
    cycle = _open_cycle(route)
    if cycle is None:
        return False     # already sealed (an earlier or concurrent close), or no cycle: nothing to finish
    if not _leaf_of(route, cycle):
        return False     # a continuation shares this cycle; its own end decides it
    if jobs.exists():
        import resource_file_wait as FILE_WAIT
        ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
        if outcome.get("summary") != "owner-pin-handoff":
            FILE_WAIT.close(route, jobs)
        reason = ACCEPTED_BY_PARENT if outcome.get("reason") == ACCEPTED_BY_PARENT else NOTE
        try:
            with ledger.lock():
                _cancel_ledger(route, ledger, legal_only=True, reason=reason)
        except (OSError, ValueError, WS.WorkflowStateError):
            pass
    return _finish_existing_cycle(route, jobs=jobs, lock_timeout=5.0)


# The committed ends (`dispatch_attempt_policy.committed_outcome`) a close seals abandoned.
ENDED_WITHOUT_PASS = {"failed", "cancelled"}


def _open_cycle(route):
    import artifact_producer as AP
    try:
        cycle = AP.route_cycle_for(Path(route["artifact_root"]), route)
    except (OSError, ValueError, AP.ProducerError):
        return None
    return cycle if cycle and cycle.get("state") == "open" else None


def _leaf_of(route, cycle):
    """Whether `route` is the route that finishes `cycle` (D-120's leaf: no continuation writes into it after it)."""
    import artifact_producer as AP
    try:
        return AP._finalize_route(Path(route["artifact_root"]), cycle)["route_id"] == route["route_id"]
    except (OSError, ValueError, KeyError, TypeError, AP.ProducerError):
        return False     # an unreadable lineage decides nothing; the cycle stays for the next close


def _finish_existing_cycle(route, *, jobs=None, lock_timeout=0.5):
    # This is ordinary producer closure, never a dependency on retaining its
    # files. Absence/deletion leaves the cancellation result fully replayable.
    import artifact_admission
    import artifact_producer as AP
    import dispatch_lock_order
    root = Path(route["artifact_root"])
    try:
        if verified_owner_pin_handoff_close(route, jobs=jobs):
            return False
        cycle = AP.route_cycle_for(root, route)
        if cycle and cycle.get("state") == "open":
            AP.finalize(root, cycle_id=cycle["cycle_id"], state="abandoned",
                        abandon_reason="operator-decision", lock_timeout=lock_timeout)
            return True
    except (OSError, ValueError, AP.ProducerError, artifact_admission.AdmissionBusy,
            dispatch_lock_order.LockOrderError):
        pass     # a busy or out-of-order lock leaves the cycle open; the same close run again finishes it
    return False


def _file_version(path):
    """File identity and version: a replace, truncation, rewrite or append changes it."""
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def verified_owner_pin_handoff_close(route, *, jobs=None):
    """Return durable owner-pin handoff evidence, including its successor when prepared.

    The summary is only a selector. Authority comes from the immutable route,
    its exact close intent/result, the cancelled owner row, and a recorded move
    of the owner pin away from that launch. A missing successor is a valid
    pending handoff because close precedes continuation publication.
    """
    try:
        import route_authority as AUTH
        import route_identity as RI
        import route_lineage as RL

        root = Path(route["artifact_root"]).resolve()
        route_id, route_hash = route.get("route_id"), route.get("route_hash")
        if not isinstance(route_id, str) or not isinstance(route_hash, str):
            return None
        path = RL.canonical_route_path(root, route_id)
        path.lstat()
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            return None
        sealed = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(sealed, dict) or sealed.get("route_id") != route_id
                or sealed.get("route_hash") != route_hash
                or RI.route_hash(sealed) != route_hash):
            return None

        jobs = jobs_path(jobs)
        ledger = WS.WorkflowLedger(route_id, route_hash, jobs=jobs)
        # One read of the journal answers every journal check below (intent, result,
        # their parent-close entries, workflow state) instead of one read per check.
        # Its file version is taken first and compared again before the proof stands.
        journal_version = _file_version(ledger.journal_path)
        journal = ledger.journal()
        close_intent = ledger_intent(sealed, ledger, journal=journal)
        result = settled_result(sealed, ledger, journal=journal)
        if (not isinstance(close_intent, dict) or not isinstance(result, dict)
                or close_intent.get("summary") != "owner-pin-handoff"
                or close_intent.get("route_file") != str(path)
                or close_intent.get("owner_attempt_id") != result.get("owner_attempt_id")
                or close_intent.get("route", {}).get("route_id") != route_id
                or close_intent.get("route", {}).get("route_hash") != route_hash
                or result.get("route_id") != route_id or result.get("route_hash") != route_hash
                or result.get("summary") != "owner-pin-handoff"
                or result.get("state") != "cancelled" or result.get("reason") != NOTE
                or result.get("terminal_gate_proven") is not False):
            return None
        if (not any(entry.get("actor") == "parent-close"
                    and (entry.get("evidence") or {}).get("parent_close") == close_intent
                    for entry in journal)
                or not any(entry.get("actor") == "parent-close"
                    and (entry.get("evidence") or {}).get("parent_close_result") == result
                    for entry in journal)):
            return None
        owner_attempt = close_intent.get("owner_attempt_id")
        attempts = close_intent.get("attempts")
        if (not isinstance(owner_attempt, str) or not isinstance(attempts, list)
                or owner_attempt not in attempts or result.get("owner_attempt_id") != owner_attempt):
            return None

        outcome_path = path.with_suffix(".outcome.json")
        outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        if (not isinstance(outcome, dict) or outcome.get("route_id") != route_id
                or outcome.get("route_hash") != route_hash
                or outcome.get("summary") != "owner-pin-handoff"
                or outcome.get("state") != "cancelled"
                or outcome.get("owner_attempt_id") != owner_attempt
                or outcome.get("terminal_gate_proven") is not False):
            return None

        rows = _rows(jobs, {owner_attempt})
        owner = rows.get(owner_attempt)
        if owner is None:
            return None
        fields, metadata = owner
        if (metadata.get("worker_type") != "owner" or fields[1] in OPEN
                or metadata.get("failure_class") != "cancelled"
                or metadata.get("parent_close_route_id") != route_id
                or metadata.get("parent_close_route_hash") != route_hash
                or metadata.get("parent_close_settled") != "1"
                or metadata.get("owner_route_id") != route_id
                or metadata.get("owner_route_hash") != route_hash
                or Path(metadata.get("owner_route_file", "")).resolve() != path
                or metadata.get("harness") not in AUTH.PIN_HARNESSES):
            return None

        workflow = ledger.read_only_state(entries=journal)
        if workflow.get("journal_unreadable") or workflow.get("workflow_state") != "CANCELLED":
            return None

        launch_harness = metadata["harness"]
        successor_path_value = result.get("successor_route")
        successor = None
        target_harness = AUTH.sealed_pin_harness(sealed, worker_type="owner")
        if successor_path_value:
            successor_path = Path(successor_path_value)
            if successor_path.resolve() != RL.canonical_route_path(root, successor_path.stem):
                return None
            successor_path.lstat()
            if (not successor_path.is_file() or successor_path.is_symlink()
                    or successor_path.resolve() != successor_path):
                return None
            successor = json.loads(successor_path.read_text(encoding="utf-8"))
            successor_pins = successor.get("selection_pins") if isinstance(successor, dict) else None
            sealed_owner_pin = (successor_pins or {}).get("owner") if isinstance(successor_pins, dict) else None
            target_harness = (sealed_owner_pin or {}).get("harness") if isinstance(sealed_owner_pin, dict) else None
            if (not isinstance(successor, dict)
                    or successor.get("route_id") != successor_path.stem
                    or RI.route_hash(successor) != successor.get("route_hash")
                    or successor.get("source_route_id") != route_id
                    or successor.get("source_route_hash") != route_hash
                    or target_harness not in AUTH.PIN_HARNESSES
                    or successor.get("reason") != f"owner-pin-handoff:{owner_attempt}:{target_harness}"
                    or successor.get("continuation_contract_version") != 1):
                return None
            lineage = RL.verified_route_lineage(successor, artifact_root=root, observe=True)
            if len(lineage) < 2 or lineage[1].get("route_id") != route_id:
                return None
            recorded_pins = result.get("handoff_pins")
            if (not isinstance(recorded_pins, dict)
                    or (recorded_pins.get("owner") or {}).get("harness") != target_harness
                    or result.get("successor_route") != str(successor_path)):
                return None

        changes = [row for row in AUTH.pin_changes(sealed)
                   if row.get("target") == "owner"
                   and (row.get("previous") or {}).get("harness") in (None, launch_harness)
                   and (row.get("pin") or {}).get("harness") == target_harness
                   and target_harness != launch_harness]
        close_at = datetime.fromisoformat(str(close_intent.get("at", "")).replace("Z", "+00:00"))
        # The writer proved its authority at record time
        # (`capability-route._change_pins`); a later seat handover must not
        # re-judge a pin the route's parent already recorded.
        changes = [row for row in changes
                   if isinstance(row.get("by"), dict)
                   and row["by"].get("harness") in AUTH.PIN_HARNESSES
                   and datetime.fromisoformat(str(row.get("at", "")).replace("Z", "+00:00")) <= close_at]
        if not target_harness or not changes:
            return None
        # The checks above judged the one journal read. A journal replaced, emptied or
        # appended to since then is not what they judged, so this pass proves nothing;
        # the next pass reads it afresh.
        if _file_version(ledger.journal_path) != journal_version:
            return None
        resources = result.get("resources", [])
        records = close_intent.get("resources", [])
        if any(not isinstance(items, list) or not all(isinstance(item, dict) for item in items)
               for items in (resources, records)):
            return None
        if any(item.get("kind") == "resource" and not isinstance(item.get("run_id"), str)
               for item in [*resources, *records]):
            return None
        return {"route": sealed, "route_file": str(path), "owner_attempt_id": owner_attempt,
                "launch_harness": launch_harness, "target_harness": target_harness,
                "successor": successor, "successor_route": str(successor_path_value or ""),
                "resources": resources, "resource_records": records}
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, AttributeError):
        return None


def handoff_keeps_resource_node(successor, node, kind="resource", *, resume=None):
    """The unfinished node still exists, including behind a reopened dependency."""
    nodes = {item["id"]: item for item in successor.get("nodes") or []}
    if node not in nodes or any(item.get("node_id") == node for item in successor.get("reused_nodes") or []):
        return False
    resume = resume or successor.get("resume_from_node")
    if resume == node:
        return True
    if kind != "resource" or nodes[node].get("kind") != "resource-runner" or resume not in nodes:
        return False
    from capability_route_markers import _downstream_node_ids
    return node in _downstream_node_ids(successor, resume)


def pin_handoff_holder(route_file, route_id, route_hash, node, run_id, *, kind="resource", jobs=None):
    """The route that now holds a run recorded under one route.

    Identity unless that route was closed by a verified owner-pin handoff whose
    result preserved this run and whose successor still needs this node. The
    execution can already exist while the successor reopens an earlier dependency.

    ``observed`` separates "nothing moved" from "could not look": an unclosed
    route, a close that is not an owner-pin handoff, a run that was not
    preserved, an unproven handoff, or a successor that resumes elsewhere is an
    observed identity. An unreadable or mismatched route file or outcome, a
    cycle, or any other failure returns the last proven address with
    ``observed: False`` and ``unobserved_reason``; callers must not read that as
    "no transfer".
    """
    if route_file and (not route_id or not route_hash):
        # A legacy registry row may omit its own route id. The sealed file it
        # names is the same address, so read that identity instead of guessing.
        try:
            sealed_identity = json.loads(Path(route_file).read_text(encoding="utf-8"))
            route_id = route_id or sealed_identity.get("route_id")
            route_hash = route_hash or sealed_identity.get("route_hash")
        except (OSError, ValueError, TypeError, AttributeError) as error:
            origin = {"route_file": route_file, "route_id": route_id, "route_hash": route_hash}
            return {**origin, "inherited": False, "origin": origin, "chain": [], "observed": False,
                    "unobserved_reason": "route-unreadable:" + type(error).__name__}
    origin = {"route_file": route_file, "route_id": route_id, "route_hash": route_hash}
    current = {"route_file": route_file, "route_id": route_id, "route_hash": route_hash,
               "inherited": False, "origin": origin, "chain": [],
               "observed": True, "unobserved_reason": None}
    if not route_file:
        return current

    def unobserved(reason):
        return {**current, "observed": False, "unobserved_reason": reason}

    def preserved(resources):
        return isinstance(resources, list) and any(
            isinstance(item, dict) and item.get("run_id") == run_id
            and item.get("kind") == kind and item.get("preserved") is True
            for item in resources)

    seen = set()
    try:
        while True:
            identity = (current["route_id"], current["route_hash"])
            if not all(identity) or not current["route_file"]:
                return unobserved("route-address-incomplete")
            if identity in seen:
                return unobserved("lineage-cycle")
            seen.add(identity)
            path = Path(current["route_file"])
            try:
                sealed = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError) as error:
                return unobserved("route-unreadable:" + type(error).__name__)
            if (not isinstance(sealed, dict) or sealed.get("route_id") != current["route_id"]
                    or sealed.get("route_hash") != current["route_hash"]):
                return unobserved("route-identity-mismatch")
            try:
                outcome = json.loads(path.with_suffix(".outcome.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                return current  # the route was never closed: nothing moved
            except (OSError, ValueError, UnicodeError) as error:
                return unobserved("outcome-unreadable:" + type(error).__name__)
            if not isinstance(outcome, dict):
                return unobserved("outcome-invalid")
            # Most rows end here: the cheap sidecar says this route kept nothing.
            if outcome.get("summary") != "owner-pin-handoff" or not preserved(outcome.get("resources")):
                return current
            proof = verified_owner_pin_handoff_close(sealed, jobs=jobs)
            successor = (proof or {}).get("successor")
            if not isinstance(successor, dict):
                return current
            if proof["route_file"] != str(path) or not preserved(proof["resources"]):
                return unobserved("handoff-resource-binding-mismatch")
            if not handoff_keeps_resource_node(successor, node, kind):
                return current
            resume = successor.get("resume_from_node")
            if resume != node:
                from capability_route_markers import _continuation_node_projection
                if not handoff_keeps_resource_node(sealed, node, kind, resume=resume):
                    return unobserved("handoff-resource-node-mismatch")
                source_node = WS.route_node(sealed, node)
                projected = _continuation_node_projection(source_node, successor.get("reused_nodes") or [])
                target_node = WS.route_node(successor, node)
                if any(projected.get(key) != target_node.get(key) for key in (
                        "kind", "completion_gate", "outputs", "continuation", "source_contract_hash",
                        "depends_on", "source_depends_on", "reused_dependencies")):
                    return unobserved("handoff-resource-node-mismatch")
            recorded = [item["row"] for item in proof["resource_records"]
                        if item.get("kind") == kind == "resource" and item.get("run_id") == run_id
                        and isinstance(item.get("row"), dict)]
            if recorded and not any(item.get("node") == node and item.get("route") == route_file
                                    for item in recorded):
                return current
            successor_file = proof.get("successor_route")
            current = {"route_file": successor_file,
                       "route_id": successor.get("route_id"),
                       "route_hash": successor.get("route_hash"),
                       "inherited": True, "origin": current["origin"],
                       "chain": [*current["chain"], {
                           "route_id": successor.get("route_id"),
                           "route_hash": successor.get("route_hash"),
                           "route_file": successor_file,
                           "owner_attempt_id": proof.get("owner_attempt_id"),
                           "resume_from_node": successor.get("resume_from_node"),
                       }],
                       "observed": True, "unobserved_reason": None}
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, AttributeError) as error:
        return unobserved("holder-unexpected:" + type(error).__name__)


def recover_attempt(jobs, metadata):
    route = {"route_id": metadata.get("parent_close_route_id") or metadata.get("owner_route_id") or metadata.get("route_id"),
             "route_hash": metadata.get("parent_close_route_hash") or metadata.get("owner_route_hash") or metadata.get("route_hash")}
    value = intent(route, jobs) or _current_owner_intent(metadata, jobs)
    return continue_close(value, jobs=jobs, attempt_id=metadata.get("attempt_id")) if value else None


def _resources_for_close(value, jobs, registered=None):
    recorded = {(r["kind"], r["run_id"]): r for r in value.get("resources", [])}
    current = linked_resources(value["route"], Path(value["route_file"]), jobs, set(value["attempts"]),
                               registered)
    recorded.update({(r["kind"], r["run_id"]): r for r in current})
    return list(recorded.values())


def latest_attempt(route, *, jobs=None):
    """The attempt whose result finishes this route: its latest one. None when it cannot be read."""
    try:
        return next((meta["attempt_id"] for _fields, meta in reversed(_rows(jobs_path(jobs)).values())
                     if DC.finishes_route(meta)
                     and route["route_id"] in {meta.get("owner_route_id"), meta.get("route_id")}), None)
    except (OSError, ValueError):
        return None


def close(route, path, *, jobs=None, stop_resources=False, summary=None, commit=None):
    value = request(route, path, jobs=jobs, stop_resources=stop_resources, summary=summary, commit=commit)
    return continue_close(value, jobs=jobs) if value else None
