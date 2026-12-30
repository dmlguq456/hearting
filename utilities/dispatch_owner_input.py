"""Durable owner input, consumed only by the existing execution supervisor.

This module owns admission and delivery receipts, never execution, retry or
completion policy. Files are private and serialized independently of jobs.lock.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import NamedTuple
import uuid

from dispatch_completion_join import JoinContractError, exact_attempt_row
from dispatch_contract import (dispatch_state_root, parse_registry_metadata, supervisor_lease_is_held,
                               supervisor_lease_path)
import route_authority


PLACEHOLDER_THREAD = "pending-native-session"
OWNER_ENDED = "owner-input-owner-not-live"
ROOT = Path(__file__).resolve().parents[1]


class InputError(ValueError):
    pass


def frame_input(route, text=None, request_id=None, *, jobs=None):
    """Retain pre-owner conditions on the existing frame, serialized with its decision."""
    import work_intent
    root, rid, rhash = work_intent.frame_reference(route)
    directory = root / ".runtime/framed-decision"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (rid + ".corrections.json")
    with (directory / (rid + ".lock")).open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if jobs is not None:
            # The frame may have started its owner while this correction waited
            # on the existing decision lock. Route that input to the owner now.
            import work_start
            import route_plan
            try:
                _root, _cycle, output = work_start._framed_cycle(route)
                decision = route_plan.read_record(output / route_plan.RECORD_RELATIVE)
                leg_id = ((decision.get("first_leg") or {}).get("route") or {}).get("route_id")
                owner = work_start._route_module().route_owner_attempt(leg_id, jobs) if leg_id else None
                if owner:
                    return {"redirect_owner": owner}
            except (OSError, ValueError):
                pass
        if path.is_symlink():
            raise InputError("frame-input-state-unsafe")
        value = json.loads(path.read_text()) if path.exists() else {
            "schema": "frame_route_input_v1", "route_id": rid, "route_hash": rhash, "requests": []}
        if (value.get("schema"), value.get("route_id"), value.get("route_hash")) != (
                "frame_route_input_v1", rid, rhash):
            raise InputError("frame-input-target-changed")
        duplicate = False
        if text is not None:
            if not text.strip() or len(text.encode()) > work_intent.FRAME_CORRECTION_INPUT_BYTES:
                raise InputError("correction-text-empty-or-oversized")
            digest = _digest(text)
            request_id = request_id or "input-" + _digest([rid, digest])[:32]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
                raise InputError("correction-id-invalid")
            old = next((item for item in value["requests"] if item["id"] == request_id), None)
            if old and old["digest"] != digest:
                raise InputError("correction-id-content-conflict")
            duplicate = old is not None
            if not old:
                value["requests"].append({"id": request_id, "digest": digest, "text": text,
                    "at": time.time(), "source_session": route_authority.correction_source_session()})
                _write(path, value)
        coverage = work_intent.frame_correction_coverage(work_intent.frame_correction_view(route))
        return {"delivery_coverage": coverage, "state": "frame-stored", "route_id": rid, "request_id": request_id, "duplicate": duplicate,
                "retained_corrections": len(value["requests"]), "delivery_timing": "interview-and-first-owner",
                "requests": [{k: v for k, v in item.items() if k != "text"} for item in value["requests"]],
                "applied": "not-verified", "next_step": "Conditions are retained on this frame, visible in its "
                    "Fleet detail, and included newest first within the interview and first owner task's delivery budget. "
                    "Truncated coverage links the full retained history. The frame keeps running."}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def target_identity(metadata):
    """Bind an input channel to the registry identity shown to its operator."""
    keys = ("attempt_id", "harness", "owner_route_id", "owner_route_hash",
            "route_id", "route_hash", "parent_sid", "supervisor_lease_nonce")
    return _digest({key: metadata.get(key, "") for key in keys})


def _target(jobs, attempt):
    row = exact_attempt_row(Path(jobs), attempt)
    meta = row.metadata
    if meta.get("worker_type") != "owner" or meta.get("dispatch_depth") != "1":
        error = InputError("correction-target-not-owner")
        if meta.get("worker_type") == "frame":
            # A frame leg has no owner to receive a correction; the runtime continues the leg.
            error.retry_when = ("A frame leg is continued by the runtime; run resume_command. "
                                "`capability-route close --route <this attempt id>` stops it alone.")
        else:
            error.retry_when = ("A correction reaches a route owner; `capability-route close --route "
                                "<this attempt id>` stops this attempt alone.")
        raise error
    return row, target_identity(meta)


def _require_live_target(jobs, row, target, expected):
    """Recheck a displayed owner without resolving its ID to a successor."""
    from dispatch_registry_cache import registry_view
    from dispatch_replacement import effective_attempts, source_binding

    meta = row.metadata
    if target != expected:
        raise InputError("owner-input-target-changed")
    if row.status not in {"open", "running"}:
        raise InputError(OWNER_ENDED)
    route_id = meta.get("owner_route_id") or meta.get("route_id")
    route_hash = meta.get("owner_route_hash") or meta.get("route_hash")
    route_file = Path(meta.get("owner_route_file") or meta.get("route_file") or "")
    try:
        route = json.loads(route_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise InputError("owner-input-target-changed") from exc
    if ((route.get("route_id"), route.get("route_hash")) != (route_id, route_hash)
            or route.get("owner_attempt_id") not in {None, "", "-", row.attempt_id}
            or (source_binding(jobs, meta)
                and effective_attempts(jobs, {row.attempt_id})[0] != {row.attempt_id})):
        raise InputError("owner-input-target-changed")
    for candidate in registry_view(Path(jobs)).route_alias_candidates(route_id):
        if candidate.order <= row.order or candidate.status not in {"open", "running"}:
            continue
        other = candidate.completion_metadata()
        if (other.get("worker_type") == "owner" and other.get("dispatch_depth") == "1"
                and other.get("launch_started") == "1" and other.get("attempt_id") != row.attempt_id
                and (other.get("owner_route_id") or other.get("route_id")) == route_id):
            raise InputError("owner-input-target-changed")


def _path(jobs, attempt):
    return supervisor_lease_path(jobs, attempt).with_suffix(".input.json")


@contextmanager
def _locked(jobs, attempt, *, create=False):
    path = _path(jobs, attempt)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    elif not os.path.lexists(path):
        # No state means no supervisor ever accepted input; do not create a lock for it.
        raise InputError("owner-input-unsupported")
    if not path.parent.exists():
        raise InputError("owner-input-unsupported")
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if path.is_symlink():
            raise InputError("owner-input-state-unsafe")
        value = json.loads(path.read_text()) if path.exists() else None
        if value is not None and (value.get("schema_version") != 1 or
                                  value.get("attempt_id") != attempt):
            raise InputError("owner-input-state-invalid")
        yield path, value
    finally:
        os.close(fd)


def _write(path, value):
    fd, name = tempfile.mkstemp(prefix=".owner-input-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _transition(item, state, **evidence):
    item.update(state=state, **evidence)
    item["events"].append({"state": state, "time": time.time(), **evidence})


def _preconsumer(value):
    """Registered state that no consumer has bound yet (no generation, placeholder thread)."""
    return "generation" not in value and value.get("thread_id") == PLACEHOLDER_THREAD


def _reachable(row, value, live):
    """A live consumer or a still-open row waiting for its first consumer can take input."""
    return live or (row.status in {"open", "running"} and _preconsumer(value))


def _bound(value, target):
    return (isinstance(value, dict) and value.get("target") == target
            and isinstance(value.get("generation"), str) and bool(value.get("generation"))
            and isinstance(value.get("thread_id"), str)
            and value.get("thread_id") not in {"", PLACEHOLDER_THREAD})


def _recovery_result(state, reason="", **evidence):
    result = {"consumer_recovery": state if state != "not-started" else "not-started:" + reason}
    result.update({key: value for key, value in evidence.items() if value not in (None, "")})
    return result


def _answers_blocked_owner(row, live, jobs=None):
    choice = route_authority.decide_continuation(action="owner-input", jobs=jobs,
        status=row.status, metadata=row.metadata, facts={"reachable": live})
    return choice.allowed and choice.state == "retained"


def _owner_phase(attempt, jobs=None):
    """The exact validated phase the attempt's supervisor recorded beside its lease (or at the supplied path)."""
    from dispatch_completion_join import read_supervisor_phase_state
    recorded = supervisor_lease_path(jobs, attempt).with_suffix(".json") if jobs is not None else None
    for path in (recorded, os.environ.get("AGENT_DISPATCH_COMPLETION_STATE_FILE")):
        try:
            state = read_supervisor_phase_state(Path(path), attempt) if path else None
        except (OSError, ValueError, TypeError):
            continue
        if state is not None:
            return state.phase
    return "unknown"


def bound_input_thread(jobs, attempt):
    """Return the native thread only for the exact open attempt's bound channel."""
    try:
        row, target = _target(jobs, attempt)
        with _locked(jobs, attempt) as (_, value):
            row, target = _target(jobs, attempt)
            if (row.status in {"open", "running"} and value is not None
                    and _bound(value, target)):
                return value["thread_id"]
    except (InputError, JoinContractError, OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _owner_waits_on_review(metadata):
    """Whether this owner parks on the review it starts and is woken again (the middle cell
    `solo·standard`: A and B), so another turn *is* guaranteed. Read from the route's nodes."""
    try:
        route = json.loads(Path(str(metadata.get("route_file") or "")).read_text(encoding="utf-8"))
        from route_form import one_shot_review_route
        return one_shot_review_route(route)
    except (OSError, ValueError, TypeError, ImportError):
        return False


# When an owner takes a queued text, by ``delivery_timing``.
TIMING_WORDS = {
    "active-turn": ("A queued correction goes into the owner's running turn when its current tool call "
                    "ends; with no call left, it waits for the next owner turn."),
    "phase-unavailable": ("Delivery timing is unknown because the exact owner phase is unavailable. "
                          "Queued corrections may wait for the next owner turn."),
    "next-owner-turn": ("Queued corrections are delayed until the next owner turn. "
                        "An owner parked on its children gets that turn at its next wait checkpoint, "
                        "within about 30 seconds, and the children keep running; an owner waiting only on "
                        "resources gets it within seconds. A serial sub-session chain starts no further "
                        "sub-session while a correction waits, so there it waits for the running sub-session."),
}
ONE_SHOT_WORDS = (" This is a one-shot owner: another turn is not guaranteed. "
                  "A next-owner-turn correction may remain undelivered when this turn ends.")


def _public(value, *, live=False, reachable=None, owner_phase=None, metadata=None, jobs=None):
    reachable = live if reachable is None else reachable
    phase = owner_phase or _owner_phase(value["attempt_id"], jobs)
    # A `-next-turn` transport hands nothing to a running turn: OpenCode, an owner started by an earlier
    # release, and a turn that only closes the work.
    in_turn = value["transport"].endswith("-active-turn")
    timing = ({"running-turn": "active-turn", "unknown": "phase-unavailable"}.get(phase, "next-owner-turn")
              if in_turn and live else "next-owner-turn")
    notice = (TIMING_WORDS[timing] + " A bound correction is never replayed after a sending or "
              "delivery-unknown receipt; consumer recovery requires the effective parent and "
              "positive quiescence evidence.")
    metadata = metadata or {}
    one_shot = (metadata.get("intensity") == "quick" or metadata.get("route_node") == "one-shot"
                ) and not _owner_waits_on_review(metadata)
    if one_shot:
        notice += ONE_SHOT_WORDS + " Delivery receipts do not verify that the correction was applied."
    return {"attempt_id": value["attempt_id"], "thread_id": value["thread_id"],
            "transport": value["transport"], "accepting": value["accepting"] and reachable,
            "supervisor_live": live, "owner_phase": phase,
            "delivery_timing": timing, "delivery_notice": notice,
            "one_shot": one_shot, "application_guaranteed": False,
            "requests": [{key: item[key] for key in item if key != "text"}
                         for item in value["requests"]],
            "applied": "not-verified",
            "next_step": "Inspect delivery receipts; do not replay an unknown send or restart the owner."}


def inspect(jobs, attempt):
    row, target = _target(jobs, attempt)
    with _locked(jobs, attempt) as (_, value):
        if value is None:
            raise InputError("owner-input-unsupported")
        if value["target"] != target:
            raise InputError("owner-input-target-changed")
        live = supervisor_lease_is_held(jobs, row.metadata)
        reachable = _reachable(row, value, live)
        result = _public(value, live=live, reachable=reachable, metadata=row.metadata, jobs=jobs)
        for item in result["requests"]:
            item["delivery_observation"] = (
                "delivery-unknown" if not reachable and item["state"] == "sending" else
                "undelivered" if not reachable and item["state"] == "queued" else item["state"])
        if not reachable:
            # Observation does not rewrite uncertain transport history.
            result["next_step"] = (
                "If this open owner's input is bound to its native thread, the route's effective "
                "parent can use normal start to restore the same attempt; inspect the exact delivery "
                "receipt and never replay a sending or delivery-unknown correction."
            )
        return result


def submit(jobs, attempt, text, request_id=None, unit=None, *, expected_live_target=None, runtime_notice=False,
           running_only=False):
    """Submit a correction, optionally restricted to the displayed live owner.

    ``running_only`` keeps nothing for an owner that has ended, also when it ended just now: an answer kept for
    its replacement is `capability-route correct`'s to give."""
    if not text.strip() or len(text.encode()) > 65536:
        raise InputError("correction-text-empty-or-oversized")
    row, target = _target(jobs, attempt)
    digest = _digest(text)
    request_id = request_id or "input-" + _digest([attempt, digest])[:32]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
        raise InputError("correction-id-invalid")
    moved = {}
    if expected_live_target is None:
        moved = move_parked_consumer(jobs, row, target, request_id)
        if (row.status in {"open", "running"} and not supervisor_lease_is_held(jobs, row.metadata)
                and "consumer_release_moved_from" not in moved):
            # Settlement takes the jobs lock before input admission takes its own
            # lock. Storage failures leave the same open row available for retry.
            from dispatch_completion_join import settle_finished_attempt
            settle_finished_attempt(Path(jobs), row)
    with _locked(jobs, attempt) as (path, value):
        if value is None:
            raise InputError("owner-input-unsupported")
        # Decide on the row as it is now, under the input lock: the owner may have
        # ended (BLOCKED) since the first read, and an answer must then be kept.
        row, target = _target(jobs, attempt)
        if value["target"] != target:
            raise InputError("owner-input-target-changed")
        if expected_live_target is not None:
            _require_live_target(jobs, row, target, expected_live_target)
        if running_only and row.status not in OPEN_STATES:
            raise InputError(OWNER_ENDED)
        duplicate_item = None
        for item in value["requests"]:
            if item["id"] == request_id:
                if item["digest"] != digest:
                    raise InputError("correction-id-content-conflict")
                duplicate_item = item
                break
        live = supervisor_lease_is_held(jobs, row.metadata)
        if expected_live_target is not None and not live:
            raise InputError(OWNER_ENDED)
        if duplicate_item is not None:
            result = {**_public(value, live=live, reachable=_reachable(row, value, live), metadata=row.metadata,
                                jobs=jobs),
                      "request_id": request_id, "duplicate": True,
                      **_retained_fields(duplicate_item)}
            queued = duplicate_item.get("state") == "queued"
        else:
            choice = route_authority.decide_continuation(action="owner-input", jobs=jobs,
                status=row.status, metadata=row.metadata,
                facts={"accepting": value["accepting"], "reachable": _reachable(row, value, live),
                       "bound": _bound(value, target), "lease_held": live,
                       "recoverable": False})
            if not choice.allowed:
                error = InputError("owner-input-unavailable-retain-correction")
                error.retry_when, error.next_action = choice.retry_when, choice.next_action
                raise error
            retain = choice.state == "retained"
            item = {"id": request_id, "digest": digest, "text": text, "events": [],
                    "source_session": route_authority.correction_source_session()}
            try:
                if not runtime_notice and not os.environ.get("AGENT_DISPATCH_ATTEMPT_ID") and route_authority.owns(
                        row.metadata, route_authority.caller_identity()[1], jobs) is True:
                    item["from_route_parent"] = True
            except (OSError, ValueError):
                pass
            # Read later by the main session's work-style record (memory_work_labels);
            # nothing here writes memory.
            item["route_id"] = row.metadata.get("owner_route_id") or row.metadata.get("route_id") or ""
            if unit:
                item["unit"] = unit
            if runtime_notice:
                item["runtime_notice"] = True   # the runtime's own words, never a person's correction
            _transition(item, "retained" if retain else "queued")
            value["requests"].append(item)
            _write(path, value)
            result = {**_public(value, live=live, reachable=_reachable(row, value, live), metadata=row.metadata,
                                jobs=jobs),
                      "request_id": request_id, "duplicate": False, **_retained_fields(item)}
            queued = not retain

        bound = _bound(value, target)
        pending_recovery = (queued and bound and row.status in {"open", "running"}
                            and not live)
        unresolved_pending = queued and not _reachable(row, value, live)
        if live and queued and bound and row.status in {"open", "running"}:
            result.update(_recovery_result("live"))
        elif queued and not bound and not live:
            # A never-bound channel is consumed by the first normal launch.
            pass
        elif not queued and duplicate_item is not None and duplicate_item.get("state") in {
                "sending", "delivery-unknown"}:
            result.update(_recovery_result("not-started", "delivery-unknown-no-replay"))

    # The input lock is deliberately released before any registry, process or
    # adapter work. The adapter transaction rechecks identity under jobs.lock.
    result.update(moved)
    if pending_recovery:
        result.update(recover_consumer(jobs, attempt))
    if (unresolved_pending and result.get("consumer_recovery") not in {"live", "respawned"}
            and unresolved(jobs, attempt)):
        materialize_unresolved(jobs, attempt)
    if result.get("consumer_recovery") == "awaiting-parent":
        result["next_step"] = (
            "The correction is stored once. The route's effective parent can use normal start "
            "to restore this same owner's consumer; do not start a replacement."
        )
    return result


# --- Letters: a native session address and the registered owner behind it ---------------------------------
#
# An address names a native session, these records an attempt. `supervisor-state/owner-sessions.index` lists
# `[attempt, native session]` for every owner, in binding order. Each supervisor adds the one it binds, and every pass
# of the obligation runner adds the owners an earlier release's supervisor bound. A send reads this one file; an ended
# owner's own record is opened by a send only while there is no index at all, once (`session_owner`).

OPEN_STATES = frozenset({"open", "running"})
_SESSION_INDEX = {}   # index path -> (its writing, its rows): a runner pass looks up many letters
_CAUGHT_UP = {}       # index path -> the registry generation and the writing it was last completed for


def _session_index(jobs):
    return dispatch_state_root(jobs) / "supervisor-state" / "owner-sessions.index"


def _indexed(path):
    """The index's rows, or None when there is none to read."""
    try:
        info = os.stat(path)
        stamp = info.st_ino, info.st_size, info.st_mtime_ns
        held = _SESSION_INDEX.get(path)
        if held is None or held[0] != stamp:
            rows = [(attempt, session) for attempt, session in json.loads(path.read_text())]
            held = _SESSION_INDEX[path] = stamp, rows
        return held[1]
    except (FileNotFoundError, ValueError, TypeError):
        return None


def _bound_session(jobs, attempt):
    """The native session this owner's input record names, None before one is bound."""
    session = correction_receipt(_path(jobs, attempt)).get("thread_id")
    return session if isinstance(session, str) and session != PLACEHOLDER_THREAD else None


def _owner_states(jobs, append_only=False):
    """`{attempt: status}` of the registered owners in registry order, and the registry generation read."""
    from dispatch_registry_cache import registry_view
    try:
        view = registry_view(Path(jobs), append_only=append_only)
    except FileNotFoundError:
        return {}, None
    return {attempt: record.status for attempt, record in view.answer_wait_owner_keyed()
            if isinstance(attempt, str)}, view.signature


def index_owner_sessions(jobs, *bound, append_only=False):
    """The index's rows with ``bound`` (`(attempt, session)`) added; without ``bound``, completed first.

    With no index yet, all earlier owners' input records are listed, once. After that only the registered owners the
    index lacks are read, and one that ended without a session is noted as such, so no record is read twice.
    ``append_only`` is `registry_view`'s."""
    path = _session_index(jobs)
    if not path.parent.is_dir():
        return []
    states, generation = ({}, None) if bound else _owner_states(jobs, append_only)
    if not bound and (written := _indexed(path)) is not None and (
            _CAUGHT_UP.get(path) == (generation, _SESSION_INDEX[path][0])):
        return written
    with open(str(path) + ".lock", "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        written = _indexed(path)
        rows = list(written or ())
        if written is None:
            for record in sorted(path.parent.glob("*.input.json"), key=lambda one: one.stat().st_mtime_ns):
                attempt = record.name.removesuffix(".input.json")
                if session := _bound_session(jobs, attempt):
                    rows.append((attempt, session))
        known = {attempt for attempt, _session in rows}
        for attempt, status in states.items():
            if attempt not in known and ((session := _bound_session(jobs, attempt)) or status not in OPEN_STATES):
                rows.append((attempt, session))
        rows += [row for row in bound if row not in rows]
        if rows != written:
            _write(path, rows)
        if not bound and _indexed(path) is not None:
            _CAUGHT_UP[path] = generation, _SESSION_INDEX[path][0]
    return rows


def _index_session(jobs, attempt, session):
    """Best effort: an owner the index lacks is still found from the registry (``session_owner``)."""
    if session and session != PLACEHOLDER_THREAD:
        try:
            index_owner_sessions(jobs, (attempt, session))
        except (OSError, ValueError, TypeError) as exc:
            sys.stderr.write(f"owner-session-index-pending attempt_id={attempt} reason={type(exc).__name__}\n")


class Owner(NamedTuple):
    attempt: str
    status: str
    metadata: dict
    session: str | None   # the native session it runs now

    @property
    def running(self):
        return self.status in OPEN_STATES


def owner_attempt(jobs, attempt):
    """The owner's registry row as it is now, from the archive once it moved there; None without one."""
    from dispatch_registry_cache import registry_view
    record, error = registry_view(Path(jobs)).completion_attempt(attempt)
    if error:
        return None
    if record is not None:
        return Owner(attempt, record.status, record.completion_metadata(), _bound_session(jobs, attempt))
    from dispatch_registry_archive import archived_rows
    for line in reversed(archived_rows(jobs, attempt)):
        fields = line.split("\t")
        metadata = parse_registry_metadata(fields[5]) if len(fields) == 6 else {}
        if metadata.get("attempt_id") == attempt:
            return Owner(attempt, fields[1], metadata, _bound_session(jobs, attempt))
    return None


def session_owner(jobs, harness, session):
    """The registered owner that ran this native session: the one running it, else the latest; None without one.

    Read from the index and, for an owner that runs under an earlier release's supervisor, its own input record. Only
    without any index are the ended owners' records read here: nothing else says whose a session of theirs was."""
    if not session:
        return None   # (an index row without a session is an owner that never had one)
    rows = _indexed(_session_index(jobs))
    if rows is None:
        rows = index_owner_sessions(jobs)
    states, known = _owner_states(jobs)[0], {attempt for attempt, _session in rows}
    late = [attempt for attempt, status in states.items() if status in OPEN_STATES and attempt not in known
            and _bound_session(jobs, attempt) == session]
    for attempt in late:
        _index_session(jobs, attempt, session)
    ran = {*late, *(attempt for attempt, held in rows if held == session)}
    order = {attempt: place for place, attempt in enumerate(states)}
    for attempt in sorted(ran, key=lambda one: (states.get(one) in OPEN_STATES, order.get(one, -1)), reverse=True):
        owner = owner_attempt(jobs, attempt)
        if owner is not None and owner.metadata.get("harness") == harness:
            return owner
    return None


def session_ended(jobs, harness, session):
    """Whether the registry says that the owner this session ran is over, or goes on in another session. The runner's
    question: it completes the index first."""
    index_owner_sessions(jobs)
    owner = session_owner(jobs, harness, session)
    return owner is not None and (not owner.running or owner.session not in (None, session))


def _letter_id(jobs, attempt, text):
    """One id while the same words wait for the owner; words it already took, sent again, are a new letter."""
    digest = _digest(text)
    over = [item for item in correction_receipt(_path(jobs, attempt)).get("requests", ())
            if item["digest"] == digest and item.get("state") in {"accepted", "turn-completed", "undelivered"}]
    return "letter-" + _digest([attempt, digest, len(over)])[:32]


def send_letter(jobs, owner, text):
    """Give a letter to this running owner on `capability-route correct`'s own path, or say why it is not taken.

    ``(owner, refusal, receipt)``: ``refusal`` is None with ``receipt`` from `submit`, else ``{"reason", "holder",
    "retry_when"}``, and then nothing was kept. A letter is for the session it names: unlike a correction it is not
    passed on to a replacement. `correct` takes a text from any session, a route handed on (`request --route`) only
    from its holder; the same judgment is asked here."""
    from work_start import handed_route_refusal
    if not owner.running:
        return owner, {"reason": OWNER_ENDED}, None
    route = owner.metadata.get("owner_route_id") or owner.metadata.get("route_id")
    refusal = handed_route_refusal(route, jobs) if route else None
    if refusal:
        return owner, refusal, None
    try:
        return owner, None, submit(jobs, owner.attempt, text, _letter_id(jobs, owner.attempt, text), running_only=True)
    except InputError as exc:
        if str(exc) == OWNER_ENDED:
            owner = owner_attempt(jobs, owner.attempt) or owner
        return owner, {"reason": str(exc), "retry_when": getattr(exc, "retry_when", "")}, None


def _respawn_adapter(harness):
    """The adapter's same-attempt recovery, or None when that adapter has none."""
    if harness not in {"claude", "codex", "opencode"}:
        return None
    adapter_path = ROOT / "adapters" / harness / "bin" / "dispatch-headless.py"
    if adapter_path.is_symlink() or not adapter_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(
        f"hearting_{harness}_dispatch_headless_recovery", adapter_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return getattr(module, "respawn_supervised_owner", None)


def _installed_release():
    import peer_obligations
    return peer_obligations.installed_release(ROOT)


def _consumer_release(metadata):
    """Release root of the exact governed consumer process, from its own argv."""
    from dispatch_contract import process_observation
    pid, start = metadata.get("pid", ""), metadata.get("pid_start", "")
    if not pid.isdigit() or not start:
        return None
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    visibility, actual, state = process_observation(int(pid))
    if visibility != "present" or actual != start or state == "Z":
        return None
    for raw in argv[1:3]:
        script = Path(os.fsdecode(raw))
        if (script.is_absolute() and script.name == "model-worker-governor.py"
                and script.parent.name == "utilities"):
            return script.parent.parent.resolve()
    return None


def move_parked_consumer(jobs, row, target, request_id, *, session=None, spawn=None, settle=2.0):
    """Stop a parked consumer of an earlier release so recovery restores it on this one.

    A consumer keeps the code it started with, including the resource launcher.
    After an install, the effective parent's next correction moves a parked
    consumer (no turn running, no input being sent, no launch pending) to the
    installed release: only its own session stops, registered payloads keep
    running, and the existing same-attempt recovery restores it. Anything that
    recovery could not restore leaves the consumer as it is.
    """
    from dispatch_completion_join import read_supervisor_phase_state
    from dispatch_contract import DispatchContractError
    import route_parent_close

    attempt = row.attempt_id
    try:
        metadata = dict(row.metadata)
        if (row.status not in {"open", "running"}
                or metadata.get("launch_claimed") != "1" or metadata.get("launch_started") != "1"
                or metadata.get("parent_close_requested") == "1"
                or route_parent_close.row_requested(metadata, jobs)
                or not supervisor_lease_is_held(jobs, metadata)):
            return {}
        installed = _installed_release()
        previous = _consumer_release(metadata)
        if (installed is None or previous is None or previous == installed
                or ROOT.resolve() != installed):
            return {}
        caller = session
        if caller is None:
            try:
                caller = route_authority.caller_identity()[1]
            except (DispatchContractError, OSError, ValueError, TypeError):
                caller = ""
        # Only the effective parent moves it; an unreadable lineage (unknown) moves
        # nothing now, and the next correction looks again.
        if route_authority.owns(metadata, caller, jobs) is not True:
            return {}
        lease_path = supervisor_lease_path(jobs, attempt)
        if metadata.get("supervisor_lease_file") != str(lease_path):
            return {}

        def parked(value):
            state = read_supervisor_phase_state(lease_path.with_suffix(".json"), attempt)
            return (state is not None and state.phase == "parked"
                    and _bound(value, target)
                    and (state.resource or {}).get("session_id") == value["thread_id"]
                    and not any(item.get("state") == "sending" or item.get("id") == request_id
                                for item in value["requests"]))

        resources = route_parent_close.owner_resources(metadata, jobs)
        if resources is None or any(
                (resource.get("row") or {}).get("launch_state") in {"queued", "claimed"}
                for resource in resources if resource.get("kind") == "resource"):
            return {}
        consumer_session = route_parent_close.owner_consumer_session(metadata, resources)
        if consumer_session is None:
            return {}
        spawn = spawn or _respawn_adapter(metadata.get("harness"))
        if spawn is None:
            return {}
        expected = (metadata.get("pid", ""), metadata.get("pid_start", ""))
        if spawn(jobs, attempt, expected_identity=expected,
                 check_only=True).get("state") != "ready":
            return {}
        with _locked(jobs, attempt) as (_, value):
            current, _ = _target(jobs, attempt)
            if (value is None or value.get("target") != target or not parked(value)
                    or (current.metadata.get("pid"), current.metadata.get("pid_start")) != expected):
                return {}
            # Holding the input lock keeps the old consumer from taking new input.
            stopped = route_parent_close.stop_owner_consumer(metadata, resources, consumer_session)
        deadline = time.monotonic() + settle
        while stopped and supervisor_lease_is_held(jobs, metadata) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not stopped or supervisor_lease_is_held(jobs, metadata):
            return {"consumer_release_move": "stop-incomplete", "consumer_release": str(previous)}
        return {"consumer_release_moved_from": str(previous)}
    except (InputError, JoinContractError, OSError, ValueError, KeyError, TypeError):
        return {}


def recover_consumer(jobs, attempt, *, session=None, spawn=None):
    """Restore a positively quiescent Codex input consumer on the same attempt."""
    from dispatch_contract import (
        attempt_governed_process_quiescence, supervisor_lease_is_held,
        supervisor_lease_path, DispatchContractError,
    )
    from dispatch_completion_join import read_supervisor_phase_state

    try:
        row, target = _target(jobs, attempt)
        with _locked(jobs, attempt) as (_, value):
            row, target = _target(jobs, attempt)
            if value is None or value.get("target") != target:
                return _recovery_result("not-started", "owner-input-target-changed")
            if row.status not in {"open", "running"}:
                return _recovery_result("not-started", "owner-not-open")
            if not _bound(value, target):
                return _recovery_result("not-started", "owner-input-not-bound")
            thread_id = value["thread_id"]
            queued = any(item.get("state") == "queued" for item in value.get("requests", []))
            accepting = value.get("accepting") is True
            metadata = dict(row.metadata)
        if not queued:
            return _recovery_result("not-started", "no-queued-correction")
        import route_parent_close
        if (metadata.get("parent_close_requested") == "1"
                or route_parent_close.row_requested(metadata, jobs)):
            return _recovery_result("not-started", "cancelled-by-parent")
        if supervisor_lease_is_held(jobs, metadata):
            return (_recovery_result("live") if accepting else
                    _recovery_result("not-started", "supervisor-live-not-accepting"))

        caller = session
        if caller is None:
            try:
                caller = route_authority.caller_identity()[1]
            except (DispatchContractError, OSError, ValueError, TypeError):
                caller = ""
        owned = route_authority.owns(metadata, caller, jobs)
        if owned is None:
            # Unknown is neither the parent nor another one: nothing is restored now and
            # the correction stays queued for the next start or correct (LOOP §4).
            # The receipt names when to run the same command again; consumer_* keys
            # sit beside the caller's own directive fields without replacing them.
            wait = route_authority.lineage_unreadable_wait(metadata, jobs)
            return _recovery_result("not-started", wait.reason, consumer_retry_when=wait.retry_when,
                                    consumer_detail=wait.detail)
        if not owned:
            return _recovery_result("awaiting-parent")
        if metadata.get("launch_claimed") != "1" or metadata.get("launch_started") != "1":
            return _recovery_result("not-started", "owner-launch-not-claimed")
        spawn = spawn or _respawn_adapter(metadata.get("harness"))
        if spawn is None:
            return _recovery_result("not-started", "consumer-respawn-unrealized-" +
                                    str(metadata.get("harness") or "unknown"))

        process = attempt_governed_process_quiescence(metadata)
        if process.state != "quiescent":
            return _recovery_result("not-started", "owner-process-" + process.state,
                                    detail=process.reason)
        try:
            continuation, preserved = route_parent_close.owner_continuation_processes(metadata, jobs)
        except (OSError, ValueError, KeyError, TypeError):
            return _recovery_result("not-started", "owner-continuation-unverifiable")
        if (continuation.state != "quiescent"
                or continuation.reason != "registered-resources-preserved"
                or not preserved):
            reason = (continuation.reason if continuation.state == "unverifiable"
                      else "owner-continuation-" + continuation.state)
            return _recovery_result("not-started", reason)

        lease_path = supervisor_lease_path(jobs, attempt)
        if metadata.get("supervisor_lease_file") != str(lease_path):
            return _recovery_result("not-started", "supervisor-lease-path-invalid")
        state = read_supervisor_phase_state(lease_path.with_suffix(".json"), attempt)
        resource_session = (state.resource or {}).get("session_id") if state else None
        if not resource_session or resource_session != thread_id:
            return _recovery_result("not-started", "owner-input-thread-mismatch")

        decision = route_authority.decide_continuation(
            action="owner-input", jobs=jobs, status=row.status, metadata=metadata,
            facts={"bound": True, "queued": True, "thread_match": True,
                   "lease_held": False, "caller_owns": True,
                   "harness": metadata.get("harness"), "respawn_realized": True,
                   "accepting": accepting, "reachable": False, "recoverable": True,
                   "process": process, "owner_continuation": continuation},
        )
        if not decision.allowed or decision.state != "recover":
            return _recovery_result("not-started", decision.reason or decision.detail or
                                    "owner-input-recovery-not-authorized")

        try:
            outcome = spawn(jobs, attempt,
                            expected_identity=(metadata.get("pid", ""), metadata.get("pid_start", "")))
        except DispatchContractError as exc:
            if exc.reason == "attempt-respawn-identity-changed":
                current, _ = _target(jobs, attempt)
                if (current.metadata.get("pid"), current.metadata.get("pid_start")) != (
                        metadata.get("pid"), metadata.get("pid_start")):
                    return _recovery_result("live") if supervisor_lease_is_held(
                        jobs, current.metadata) else _recovery_result("not-started", "consumer-respawn-raced")
            return _recovery_result("not-started", exc.reason, detail=exc.detail)
        except (OSError, ValueError, TypeError, ImportError) as exc:
            return _recovery_result("not-started", "consumer-respawn-" + type(exc).__name__)
        if not isinstance(outcome, dict):
            return _recovery_result("not-started", "consumer-respawn-result-invalid")
        recovery = outcome.get("consumer_recovery") or outcome.get("state")
        if recovery == "respawned":
            return _recovery_result("respawned",
                pid=outcome.get("pid"), pid_start=outcome.get("pid_start"),
                owner_identity_lineage=outcome.get("owner_identity_lineage"),
                launch_home=outcome.get("launch_home"),
                respawn_release=outcome.get("respawn_release"))
        reason = outcome.get("reason") or str(recovery or "consumer-respawn-not-started")
        if reason.startswith("not-started:"):
            reason = reason.split(":", 1)[1]
        return _recovery_result("not-started", reason,
                                detail=outcome.get("detail"),
                                launch_home=outcome.get("launch_home"),
                                respawn_release=outcome.get("respawn_release"))
    except (InputError, JoinContractError, OSError, ValueError, KeyError, TypeError) as exc:
        return _recovery_result("not-started", "consumer-recovery-" + type(exc).__name__)


def _retained_fields(item):
    if item["state"] != "retained":
        return {}
    return {"retained": True,
            "next_step": "The owner had ended; "
                "this answer is kept for it. Starting the route continues the work in a replacement "
                "owner that receives this answer first."}


# Input no owner turn consumed: kept for an ended owner, or queued/undelivered when the owner
# ended before its supervisor could hand it over. `delivery-unknown` may have been delivered.
UNCONSUMED_STATES = frozenset({"retained", "queued", "undelivered"})


def correction_receipt(path, unreadable=None):
    try:
        if path.is_symlink():
            raise ValueError("unsafe correction receipt")
        value = json.loads(path.read_text())
        if not isinstance(value.get("requests"), list) or any(
                not isinstance(item, dict) or not all(isinstance(item.get(key), str)
                    for key in ("id", "digest", "text")) for item in value["requests"]):
            raise ValueError("invalid correction requests")
        return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        if unreadable is not None:
            unreadable.add(str(path))
        return {}


def retained(jobs, attempt, *, full=False, unreadable=None):
    """Answers no owner turn consumed, oldest first. Read-only.

    Once the owner ended (BLOCKED, or a readable FAIL) these are the answers its continuation receives
    (dispatch_replacement 'corrected'), including one queued just before it ended."""
    value = correction_receipt(_path(jobs, attempt), unreadable)
    if value.get("schema_version") != 1 or value.get("attempt_id") != attempt:
        return []
    return [item if full else {key: item[key] for key in ("id", "digest", "text")}
            for item in value.get("requests", [])
            if item.get("state") in UNCONSUMED_STATES]


def correction_refs(path, items):
    return [[str(path), item["id"], item["digest"]] for item in items]


def unreadable_corrections(paths):
    return f"\nUnreadable correction records ({len(paths)}): {json.dumps(sorted(paths))}\n" if paths else ""


def child_correction_text(jobs, attempt, metadata, refs):
    unreadable, sources, rows, overflow = set(), {}, [], set()
    path = _path(jobs, attempt)
    current = correction_receipt(path, unreadable)
    if current.get("target") == target_identity(metadata) and current.get("attempt_id") == attempt:
        live = [item for item in current["requests"] if item.get("from_route_parent") is True
                and item.get("state") in ("accepted", "turn-completed")]
        refs = [*refs, *correction_refs(path, live)]
        sources[str(path)] = {(item["id"], item["digest"]): item for item in live}
    remaining = 32 * 1024  # Leave room in the native launch argument for the rest of the prompt.
    for source, request_id, digest in reversed(list(dict.fromkeys(map(tuple, refs)))):
        if source not in sources:
            value = correction_receipt(Path(source), unreadable)
            sources[source] = {(item["id"], item["digest"]): item for item in value.get("requests", [])}
        item = sources[source].get((request_id, digest))
        if item is None or _digest(item["text"]) != digest:
            unreadable.add(source)
            continue
        line = json.dumps({"id": request_id, "text": item["text"]}, ensure_ascii=False) + "\n"
        try:
            size = len(line.encode("utf-8"))
        except UnicodeError:
            unreadable.add(source)
            continue
        if size > remaining:
            overflow.add(source)
            remaining = 0
        else:
            rows.append(line)
            remaining -= size
    text = ("\n<owner-corrections>\nThe newest correction is last.\n" + "".join(reversed(rows))
            + "</owner-corrections>\n") if rows else ""
    if overflow:
        text += f"\nAdditional correction records: {json.dumps(sorted(overflow))}\n"
    return text + unreadable_corrections(unreadable)


# How often the owner-input decision ran for an owner that held a kept answer (``owner_decisions``)
# against how often there was nothing kept, so the decision could not change the result
# (``owner_decision_skips``).
_METRICS = {"owner_decisions": 0, "owner_decision_skips": 0}


def metrics_snapshot() -> dict:
    return dict(_METRICS)


def blocked_owner_answers(jobs, attempt):
    """The unconsumed answers of an owner that ended waiting for a person, read now; [] otherwise.

    The answer is ``retained()`` when the decision lets the kept answers through and ``[]`` when it
    does not, so with nothing kept it is ``[]`` whatever the decision says. The kept answers (this
    attempt's own ``.input.json``, read on every call) are therefore read first, and the decision
    (the supervisor lease probe and ``decide_continuation`` -> route verification) only runs for an
    owner that holds one.
    """
    try:
        row, _ = _target(jobs, attempt)
    except (InputError, JoinContractError, OSError, ValueError, KeyError):
        return []
    kept = retained(jobs, attempt)
    if not kept:
        _METRICS["owner_decision_skips"] += 1
        return []
    _METRICS["owner_decisions"] += 1
    if not _answers_blocked_owner(row, supervisor_lease_is_held(jobs, row.metadata), jobs):
        return []
    return kept


def initialize_owner_input(jobs, attempt, transport):
    """Open input admission for a registered owner before its consumer exists.

    Idempotent: an existing state is only identity-checked, never rewritten, except
    that a state no consumer has bound follows a relaunched row (same attempt, new
    lease nonce) so input queued before the relaunch is kept.
    """
    row, target = _target(jobs, attempt)
    if row.status not in {"open", "running"}:
        raise InputError("owner-input-unavailable-retain-correction")
    with _locked(jobs, attempt, create=True) as (path, value):
        if value is not None:
            if value["target"] != target:
                if not _preconsumer(value):
                    raise InputError("owner-input-target-changed")
                value["target"] = target
                _write(path, value)
            return
        _write(path, {"schema_version": 1, "attempt_id": attempt, "target": target,
                      "requests": [], "thread_id": PLACEHOLDER_THREAD,
                      "transport": transport, "accepting": True})


def _claim(path, value, mode, thread_id):
    """Take every queued correction for one send; the state names it `sending` before anything goes out."""
    items = [item for item in value["requests"] if item["state"] == "queued"]
    for item in items:
        _transition(item, "sending", mode=mode, thread_id=thread_id)
    if items:
        _write(path, value)
    return items


def hand_over_in_turn(session_id, write, *, deadline):
    """The queued corrections of the Claude owner whose tool call just ended, given to that running turn once.

    Called inside the owner's own process tree by its ``PostToolUse`` hook. Only the native session its
    supervisor bound takes them: a stage worker or a helper is another session, and the hook drops a
    subagent's call. ``write(text)`` prints the hook context, which Claude keeps beside the tool result and in
    the session's history, and returns once it is flushed. Claim, write and receipt share the input lock, so a
    hook stopped in between leaves ``sending``, which the supervisor closes as ``delivery-unknown`` and nothing
    sends again. Past ``deadline`` (``time.monotonic()``) nothing is claimed: it waits for the next call or turn.
    """
    jobs, attempt = os.environ["AGENT_DISPATCH_JOBS"], os.environ["AGENT_DISPATCH_ATTEMPT_ID"]
    row, target = _target(jobs, attempt)
    if not supervisor_lease_is_held(jobs, row.metadata):
        return False
    with _locked(jobs, attempt) as (path, value):
        if (not _bound(value, target) or value["thread_id"] != session_id or not value["accepting"]
                or not value["transport"].endswith("-active-turn")):
            return False
        text = OwnerInput.text([item for item in value["requests"] if item["state"] == "queued"])
        from dispatch_session_sweep import CLAUDE_CONTEXT_CHARS, overflow_pointer
        if len(text) > CLAUDE_CONTEXT_CHARS:   # Claude cuts a longer hook context itself
            text = overflow_pointer(text, path.parent.parent, CLAUDE_CONTEXT_CHARS)
        if not text or time.monotonic() >= deadline:
            return False
        items = _claim(path, value, "active-turn", session_id)
        write(text)
        for item in items:
            _transition(item, "accepted", thread_id=session_id)
        _write(path, value)
    return True


class OwnerInput:
    def __init__(self, jobs, attempt, thread_id, transport, emit):
        self.jobs, self.attempt, self.emit = Path(jobs), attempt, emit
        self.generation = uuid.uuid4().hex
        _, target = _target(jobs, attempt)
        with _locked(jobs, attempt, create=True) as (path, value):
            if value is not None and value["target"] != target and not _preconsumer(value):
                raise InputError("owner-input-target-changed")
            value = value or {"schema_version": 1, "attempt_id": attempt,
                              "target": target, "requests": []}
            value["target"] = target
            first_binding = _preconsumer(value)
            for item in value["requests"]:
                if item["state"] == "sending":
                    _transition(item, "delivery-unknown", reason="supervisor-restarted")
                elif (item["state"] == "queued" and value.get("thread_id") != thread_id
                      and not first_binding):
                    _transition(item, "undelivered", reason="owner-thread-changed")
            value.update(thread_id=thread_id, transport=transport, accepting=True,
                         generation=self.generation)
            _write(path, value)
        _index_session(jobs, attempt, thread_id)
        self.thread_id = thread_id
        self.active_turn = ""
        self.prepared = []
        self.inflight = {}
        self.next_poll = 0.0
        self.notify_unresolved()

    @contextmanager
    def state(self):
        with _locked(self.jobs, self.attempt) as (path, value):
            if value is None or value["generation"] != self.generation:
                raise InputError("owner-input-consumer-changed")
            yield path, value

    def reopen(self):
        with self.state() as (path, value):
            value["accepting"] = True
            _write(path, value)

    def closing_turn(self):
        """The turn that starts now only closes the work and can act on no correction: none is handed to it,
        and what arrives stays queued until ``close`` tells the sender it was not delivered."""
        with self.state() as (path, value):
            value["transport"] = value["transport"].replace("-active-turn", "-next-turn")
            _write(path, value)

    def bind_initial_thread(self, thread):
        if not thread or thread == self.thread_id:
            return
        if self.thread_id != PLACEHOLDER_THREAD:
            raise InputError("owner-input-thread-changed")
        with self.state() as (path, value):
            value["thread_id"] = thread
            _write(path, value)
        _index_session(self.jobs, self.attempt, thread)
        self.thread_id = thread

    def pending(self):
        with self.state() as (_, value):
            return any(item["state"] == "queued" for item in value["requests"])

    def take(self, mode):
        with self.state() as (path, value):
            return _claim(path, value, mode, self.thread_id)

    @staticmethod
    def text(items):
        if not items:
            return ""
        return ("\n<owner-corrections>\nUser corrections relayed by the parent/operator. "
                "Acknowledge what changes in the current work and preserve valid prior work; "
                "do not duplicate active children, forge completed gates, or widen permissions. "
                # core/WORKFLOW.md §0.4: a mid-run request is held against the approved scope first.
                "Hold each against the approved scope: work inside it continues. A new choice one opens "
                "that changes the result, cost, or compatibility is not applied silently: finish what does "
                "not depend on it and return only that choice, with its impact, options, and recommendation, "
                "on the blocker line of a BLOCKED final response. An answer to an open decision, or a "
                "restatement of what is already agreed, is no new choice.\n" +
                "\n".join(json.dumps({"id": i["id"], "text": i["text"]}, ensure_ascii=False)
                          for i in items) + "\n</owner-corrections>")

    def prepare(self, prompt):
        items = self.take("next-turn")
        self.prepared = [i["id"] for i in items]
        return prompt + self.text(items)

    def record(self, ids, state, **evidence):
        if not ids:
            return
        with self.state() as (path, value):
            for item in value["requests"]:
                if item["id"] in ids:
                    _transition(item, state, **evidence)
            _write(path, value)
        self.emit({"type": "dispatch.supervisor.input", "attempt_id": self.attempt,
                   "request_ids": ids, "state": state, **evidence})

    def started(self, turn):
        self.active_turn = turn
        self.record(self.prepared, "accepted", thread_id=self.thread_id, turn_id=turn)
        self.prepared = []

    def completed(self, turn):
        with self.state() as (_, value):
            # One a tool-end hook handed over carries no turn id: this is the turn that got it.
            ids = [i["id"] for i in value["requests"]
                   if i["state"] == "accepted" and i.get("turn_id", turn) == turn]
        self.record(ids, "turn-completed", turn_id=turn)
        self.active_turn = ""

    def tick(self, server):
        if not self.active_turn or self.inflight or time.monotonic() < self.next_poll:
            return
        self.next_poll = time.monotonic() + 0.2
        items = self.take("active-turn")
        if not items:
            return
        request = server.next_id
        server.next_id += 1
        self.inflight[request] = ([i["id"] for i in items], self.active_turn)
        server.send({"jsonrpc": "2.0", "id": request, "method": "turn/steer",
                     "params": {"threadId": self.thread_id, "expectedTurnId": self.active_turn,
                                "input": [{"type": "text", "text": self.text(items)}]}})

    def response(self, value):
        if value.get("id") not in self.inflight:
            return False
        ids, turn = self.inflight.pop(value["id"])
        if "error" in value:
            # Explicit rejection proves no delivery; retain for the next turn.
            self.record(ids, "queued", reason="native-steer-rejected")
            self.active_turn = ""
        elif value.get("result", {}).get("turnId") == turn:
            self.record(ids, "accepted", thread_id=self.thread_id, turn_id=turn)
        else:
            self.record(ids, "delivery-unknown", reason="native-steer-receipt-mismatch")
        return True

    def terminal_boundary(self):
        """Serialize last-input admission with closure, without rewriting results."""
        with self.state() as (path, value):
            if any(i["state"] == "queued" for i in value["requests"]):
                return False
            value["accepting"] = False
            _write(path, value)
            return True

    def close(self):
        try:
            with self.state() as (path, value):
                value["accepting"] = False
                for item in value["requests"]:
                    if item["state"] in {"queued", "sending"}:
                        _transition(item, "undelivered" if item["state"] == "queued" else "delivery-unknown",
                                    reason="supervisor-stopped")
                _write(path, value)
        except Exception as exc:
            # A receipt persistence fault cannot reverse committed execution.
            self.emit({"type": "dispatch.supervisor.input-notice-pending", "attempt_id": self.attempt,
                       "reason": type(exc).__name__})
        self.notify_unresolved()

    def notify_unresolved(self):
        materialize_unresolved(self.jobs, self.attempt)


def unresolved_revision(jobs, attempt):
    path = _path(jobs, attempt)
    if not path.exists() or path.is_symlink():
        return ""
    row, target = _target(jobs, attempt)
    live = supervisor_lease_is_held(jobs, row.metadata)
    with _locked(jobs, attempt) as (_, value):
        if value is None or value["target"] != target:
            return ""
        reachable = _reachable(row, value, live)
        items = [(i["id"], i["state"]) for i in value["requests"]
                 if i["state"] in {"delivery-unknown", "undelivered"}
                 or (not reachable and i["state"] in {"queued", "sending"})]
        return _digest(items) if items else ""


def unresolved(jobs, attempt):
    return bool(unresolved_revision(jobs, attempt))


def correction_after(jobs, attempt, began):
    """Observe a new correction without reading its text into a worker prompt."""
    path = _path(jobs, attempt)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    if value.get("attempt_id") != attempt:
        raise InputError("owner-input-state-invalid")
    return any(item.get("events") and item["events"][0]["time"] >= began
               for item in value["requests"])


def completion_corrections(jobs, attempt):
    """Count exact input receipts at completion; transport acceptance is not application."""
    try:
        _, target = _target(jobs, attempt)
        with _locked(jobs, attempt) as (_, value):
            if value is None or value.get("target") != target:
                return {}
            states = [item.get("state") for item in value["requests"]]
            return {"undelivered": sum(state in {"queued", "undelivered", "retained"} for state in states),
                    "unknown": sum(state in {"sending", "delivery-unknown"} for state in states)}
    except (InputError, JoinContractError, OSError, ValueError, KeyError, TypeError):
        return {}


def materialize_unresolved(jobs, attempt):
    """Reuse terminal-close and reconcile drivers after a supervisor crash."""
    try:
        if unresolved(jobs, attempt):
            from dispatch_supervision import materialize
            materialize(Path(jobs), {attempt}, reason="owner-input-undelivered")
    except Exception as exc:
        import sys
        sys.stderr.write(f"owner-input-notice-pending attempt_id={attempt} reason={type(exc).__name__}\n")
