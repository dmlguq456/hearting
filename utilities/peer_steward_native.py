"""Peer steward: native session identity and settled native receipts.

Split out of `peer-steward.py`, which re-exports every name defined here.
"""
import datetime
import os
from pathlib import Path


import process_row
from dispatch_contract import process_namespace_identity
from peer_steward_base import (
    _interpret_payload, _UTILITIES_DIR,
)


_FLUSH_MAX_ROWS = 4
_FLUSH_ROW_TIMEOUT_S = 12
_FLUSH_STUCK_HOURS = 1.0


def _message_obligation_id(ref):
    return "message-" + ref


def _own_window_value(peer_address, row, pid):
    """The window value in a session's own environment, unless Claude's background daemon
    started it: that value is the one the daemon inherited from whichever window first
    started it, not one a window gave this session, so it is no hint of where it is."""
    try:
        if peer_address._service_hosted(pid):
            return None
    except Exception:
        return None
    env = row.get("env", {})
    return env.get("HERDR_PANE_ID") or env.get("TMUX_PANE")


def _own_window(peer_address, row, pid):
    """`_own_window_value` and the server that same environment names: `tmux:<socket>`, else its Herdr one."""
    import terminal_surface
    pane, env = _own_window_value(peer_address, row, pid), row.get("env", {})
    socket = terminal_surface.tmux_socket(env)
    return pane, ("tmux:" + socket if socket else None) if terminal_surface.is_tmux_pane(pane) else pane and peer_address._server_name(env)


def native_agent(harness, session_id, *, pane=None, server=None, census=None):
    """Return the existing agent-info shape from one exact native session.

    A shell attachment is preferred because it binds native PID birth and SID.
    The process census fallback (``census()``, one a runner pass shares) must yield exactly one matching runtime process.
    Missing, conflicting, or unreadable evidence is unknown, never absent.
    """
    if (harness not in {"claude", "codex", "opencode"}
            or not isinstance(session_id, str) or not session_id or session_id == "-"):
        return None
    try:
        import session_shell
        import peer_address
        binding, binding_reason = session_shell.exact_binding(harness, session_id)
        if binding_reason == "attachment-ambiguous":
            return None
        rows = (census or peer_address.native_sessions)()
        if binding is not None:
            pid = int(binding["native_pid"])
            birth = str(binding["native_start"])
            row = next((item for item in rows if item.get("pid") == pid
                        and item.get("harness") == harness and item.get("sid") == session_id), None)
            if row is None:
                return None
            # The same window value the census row below reads: a shell-attached
            # session in a Herdr window has HERDR_PANE_ID, not TMUX_PANE.
            pane, server = (pane, server) if pane else _own_window(peer_address, row, pid)
        else:
            matches = [item for item in rows if item.get("harness") == harness
                       and item.get("sid") == session_id]
            if len(matches) != 1:
                return None
            row = matches[0]
            pid = int(row["pid"])
            import pane_ownership
            proc = pane_ownership._process(pid)
            if not proc:
                return None
            birth = str(proc[5])
            pane, server = (pane, server) if pane else _own_window(peer_address, row, pid)
        import pane_ownership
        live = pane_ownership._process(pid)
        if not live or str(live[5]) != birth:
            return None
        namespace = process_namespace_identity(pid)
        if not namespace or namespace != process_namespace_identity():
            return None
        from terminal_surface import native_turn
        state = native_turn(harness, pid, session_id, marks := {})
        name = None
        try:
            from peer_steward_base import _from_name
            name = _from_name(harness, session_id)
        except Exception:
            pass
        cwd = process_row.cwd(pid, 2)
        agent = {"agent": harness, "agent_status": state, "agent_session": {"value": session_id},
                 "name": name or session_id[:8], "pane_id": pane or "-", "server": server, "pid": pid,
                 "pid_start": birth, "pid_namespace": namespace, "cwd": cwd, "turn_mark": marks.get("turn")}
        return {"result": {"type": "agent_info", "agent": agent}}
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, ImportError):
        return None


def end_observation():
    """A fresh per-pass reading of the live session holders for ``native_lifetime``.

    The reading is lazy and taken at most once per harness, so a pass that asks about
    many sessions scans the process table once instead of once per session. ``None``
    (collector unavailable) leaves each call to take its own reading.
    """
    try:
        tools = str(_UTILITIES_DIR.parent / "tools")
        if tools not in os.sys.path:
            os.sys.path.insert(0, tools)
        from fleet.collectors.steward import end_observation as fresh
        return fresh()
    except Exception:
        return None


def native_lifetime(harness, session_id, *, pid=None, pid_start=None, pid_namespace=None,
                    observation=None):
    """Return live/ended/unknown using exact process birth or complete native proof.

    ``observation`` is one pass's shared ``end_observation()``; without it the call
    takes its own reading.
    """
    if pid is not None and pid_start and pid_namespace:
        try:
            if pid_namespace != process_namespace_identity():
                return "unknown"
            from dispatch_contract import process_identity_disposition
            disposition = process_identity_disposition(int(pid), str(pid_start))
            return {"live": "live", "dead": "ended"}.get(disposition, "unknown")
        except (OSError, RuntimeError, TypeError, ValueError):
            return "unknown"
    if harness not in {"claude", "codex", "opencode"} or not session_id:
        return "unknown"
    try:
        tools = str(_UTILITIES_DIR.parent / "tools")
        if tools not in os.sys.path:
            os.sys.path.insert(0, tools)
        from fleet.collectors.steward import session_liveness
        options = {} if observation is None else {"observation": observation}
        state = session_liveness(harness, session_id, agents=(), **options)
        return state if state in {"live", "ended", "unknown"} else "unknown"
    except Exception:
        return "unknown"


def letter_lifetime(row, harness, session_id, native):
    """``native`` (``native_lifetime``) for an ordinary letter's recipient, or ``ended`` for a registered owner whose
    attempt is over: its transcript lies in its own worker home, so the native reading cannot tell. Requests and
    reports keep the native word."""
    if native != "unknown" or row.get("request"):
        return native
    try:
        from dispatch_owner_input import session_ended
        from dispatch_seat_handover import _default_jobs
        jobs = _default_jobs()
        return "ended" if jobs is not None and session_ended(jobs, harness, session_id) else native
    except Exception:  # noqa: BLE001 - a registry that cannot be read proves no end
        return native


def native_gone(harness, session_id, *, observation=None):
    """Whether a session whose end cannot be told is gone from this server: no process holds it
    under a complete reading and its conversation is not here under any name.

    A harness removes old transcripts itself, and with one goes the proof that its session
    ended, so what waits for that session would stay open for good. The caller decides how old
    that must be (``peer_obligations.undeliverable_due``).
    """
    observation = end_observation() if observation is None else observation
    try:
        # The complete reading first: a session somebody holds needs no second look.
        return (observation is not None and observation.gone(harness, session_id)
                and native_lifetime(harness, session_id, observation=observation) == "unknown")
    except Exception:
        return False


def _settle_claude_native_dispatch_receipt(root, storage_recipient, row,
                                          recipient_sid, record) -> bool:
    """Reuse only the exact Claude transcript bound to the registered cwd (``row`` is None for a notice).

    The record is addressed to its registered parent (`storage_recipient`). When
    the effective recipient moved on (a `/clear` or resume gave a new SID) the
    registered parent's own transcript is still the place its exact receipt
    marker lives, so it is read too; a result the parent already took is not
    delivered a second time to its successor. One the parent's model never answered
    holds the record only while that conversation is still its recipient.
    """
    metadata = row.metadata if row is not None else {}
    cwd = str(metadata.get("parent_cwd") or "")
    sessions = [recipient_sid]
    if storage_recipient and storage_recipient != recipient_sid:
        from dispatch_seat_handover import _registered_parent_harness
        if _registered_parent_harness(metadata) == "claude":
            sessions.append(storage_recipient)
    try:
        from dispatch_recipient_receipt import (
            conversation_evidence, legacy_claude_receipt_bindings, settle_native_receipt)
        for session_id in sessions:
            evidence = conversation_evidence("claude", session_id, record, storage_recipient, cwd=cwd)
            if evidence is not None:
                from dispatch_session_sweep import addressed_records
                candidates, _count = addressed_records(
                    Path(root), record.get("recipient_kind", ""), session_id)
                legacy = legacy_claude_receipt_bindings(
                    root, record.get("recipient_kind", ""), session_id,
                    candidates, evidence)
                binding = legacy.get((storage_recipient, record.get("delivery_id")))
                if binding is not None:
                    evidence = {**evidence,
                                "bindings": [*(evidence.get("bindings") or []), binding]}
            outcome = settle_native_receipt(
                root, storage_recipient, "claude", session_id, record, evidence,
                acked_by=f"native-receipt:claude:{session_id}")
            if _holds_back(outcome, root, storage_recipient, record, "claude", session_id):
                return True
        return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _holds_back(outcome, root, storage, record, harness, sid) -> bool:
    """Whether this look at ``sid``'s conversation keeps the record from being sent: its model has answered it, or
    it is there unanswered and that session is still the one to read it. After a hand-off the receiver reads it."""
    from dispatch_recipient_receipt import UNANSWERED, WAITING
    if not outcome.get("received") or outcome.get("reason") not in {UNANSWERED, WAITING}:
        return bool(outcome.get("received"))
    from dispatch_seat_handover import record_recipient_binding
    from dispatch_session_sweep import record_jobs
    return record_recipient_binding(record, storage, harness=harness,
                                    jobs=record_jobs(Path(root), record)) == (harness, sid)


def received_by_a_holder(root, storage, record, jobs) -> bool:
    """Whether this record must not be sent (again): a session that held its job has it. It is settled once that
    session's model has answered. A notice or a question is looked for in its present recipient's conversation and in
    those it may have reached before that one (``dispatch_seat_handover.notice_sessions``): a window can read it and
    close before anything settles it.

    The record is looked for where that session keeps its own, by its harness and not the asking carrier's: a
    receiver, of any harness, may look before the session that handed the route on does. A copy its Codex queue
    still holds unread is taken out first, so it is read by the receiver alone; one that queue let go of at this
    very moment counts as there, and the next look finds it read. What cannot be looked up proves nothing.
    """
    from dispatch_completion_join import JoinContractError, current_attempt_row
    from dispatch_seat_handover import (completion_recipient, job_sessions, notice_sessions, record_recipient_binding,
                                        supervision_owners)
    from dispatch_session_sweep import _recipient_harness, is_completion_record
    if not is_completion_record(record):
        try:
            from peer_read_context import PeerReadContext
            context = PeerReadContext()         # whose it is and was, from one look at the seats and the processes
            kept = _recipient_harness(record.get("recipient_kind") or "") or ""
            pair = record_recipient_binding(record, storage, jobs=jobs, harness=kept, read_context=context)
            if pair is None:
                return False
            if pair[0] != "codex" and _has_completion(root, storage, None, record, jobs, *pair):
                return True
            return any(_has_completion(root, storage, None, record, jobs, *one)
                       for one in sorted(notice_sessions(record, storage, kept, pair, jobs, read_context=context)))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return False
    try:
        row = current_attempt_row(Path(jobs), record["attempt_ids"][0])
    except JoinContractError:
        row = None
    if row is None:
        return False
    current = tuple(reversed(completion_recipient(row.metadata, jobs, status=row.status)))
    held = job_sessions(row.metadata, jobs)
    for harness, sid in held | {current} | supervision_owners(held):
        if harness == "codex" and (harness, sid) == current:
            continue  # its own courier and prompt settle that one
        try:
            if _has_completion(root, storage, row, record, jobs, harness, sid):
                return True
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            continue
    return False


def _has_completion(root, storage, row, record, jobs, harness, sid) -> bool:
    """``received_by_a_holder`` for one of those sessions."""
    import codex_queue_delivery
    import dispatch_pending_delivery as pending
    from dispatch_recipient_receipt import (
        MARKER_LINE_RE, MARKER_RE, SOURCE_BY_HARNESS, conversation_evidence, delivered_in,
        receipt_marker, settle_native_receipt)
    from dispatch_seat_handover import record_recipient_binding
    from peer_obligations import ObligationStore
    if harness == "claude":
        return _settle_claude_native_dispatch_receipt(root, storage, row, sid, record)
    if harness == "codex":
        from codex_queue_dispatch import resolve_queue_socket
        socket = resolve_queue_socket()
        texts = codex_queue_delivery.received_texts(socket, sid, record["delivery_id"])
        evidence = {"harness": harness, "session_id": sid, "source": SOURCE_BY_HARNESS[harness],
                    "bindings": delivered_in(texts, record, storage)}
        if evidence["bindings"] and (failed := codex_queue_delivery.unanswered_texts(socket, sid, record["delivery_id"])):
            evidence["bindings"] = delivered_in([text for text in texts if text not in failed], record, storage)
            evidence["unanswered"] = delivered_in(failed, record, storage)
    else:
        evidence = conversation_evidence(harness, sid, record, storage)
    outcome = settle_native_receipt(root, storage, harness, sid, record, evidence,
                                    acked_by=f"native-receipt:{harness}:{sid}")
    if _holds_back(outcome, root, storage, record, harness, sid):
        return True
    if harness != "codex":
        return False

    members_to_withdraw = {}
    prepared_withdrawals = {}

    def keeps(text):
        for named, _digest in MARKER_RE.findall(text):
            member = pending.read(root, storage, named) or {}
            if record_recipient_binding(member, storage, harness="codex", jobs=jobs) == ("codex", sid):
                return True
            if member and delivered_in([text], member, storage):
                members_to_withdraw[named] = member
        return False

    def prepare(item_id, client_id, text):
        unit_ids = [match.group(1) for line in text.splitlines()
                    if (match := MARKER_LINE_RE.fullmatch(line))]
        if not any(client_id == codex_queue_delivery.native_client_message_id(storage, unit_ids, batch=batch)
                   for batch in (False, True)):
            return True  # Other native carriers own their own transport evidence.
        acceptance_id = codex_queue_delivery.completion_queue_acceptance_id(sid, client_id)
        try:
            for named, member in members_to_withdraw.items():
                identity = pending.received_ack_identity(member, storage, named)
                prepared = pending.record_send_withdrawal(
                    root, storage, named, expected_identity=identity, queue_item_id=item_id, legacy_event_id=client_id,
                    source=codex_queue_delivery.COMPLETION_QUEUE_ACCEPTED, event_id=acceptance_id)
                if prepared is not None:
                    prepared_withdrawals[named] = (identity, item_id, acceptance_id, prepared)
            # The ledger writes can outlast a hand-back to this session.
            return all(record_recipient_binding(member, storage, harness="codex", jobs=jobs) not in (None, ("codex", sid))
                       for member in members_to_withdraw.values())
        except (OSError, pending.PendingDeliveryError):
            return False  # Keep the queue item recoverable if its withdrawal could not be recorded.

    out = codex_queue_delivery.take_back(
        socket, sid, receipt_marker(record, storage), keeps=keeps, before_delete=prepare)
    if out:  # The runner's duty that sent it has nothing on its way to that session now, should the job come back.
        for named, (identity, item_id, acceptance_id, prepared) in prepared_withdrawals.items():
            try:
                pending.record_send_withdrawal(
                    root, storage, named, expected_identity=identity, queue_item_id=item_id, prepared_event=prepared,
                    source=codex_queue_delivery.COMPLETION_QUEUE_ACCEPTED, event_id=acceptance_id)
            except (OSError, pending.PendingDeliveryError):
                pass  # The prepared state recovers through exact queue and history observation.
        store = ObligationStore(root)
        for duty in store.list(kinds={"registered-batch"}):
            ref = (duty.get("observation") or {}).get("transfer_ref")
            if ref and out == "delivery-peer-" + ref:
                store.forget_transfer(duty["id"], ref)
    return out is False


def settle_queued_notice(root, storage, record, sid) -> None:
    """Close a notice the completion courier put into a Codex window's own queue, once that conversation holds it.
    It went under its own delivery id, as the notice's text and its marker line."""
    import codex_queue_delivery
    from codex_queue_dispatch import resolve_queue_socket
    from dispatch_recipient_receipt import MARKER_LINE_RE, SOURCE_BY_HARNESS, receipt_marker, settle_native_receipt
    marker = receipt_marker(record, storage)
    texts = codex_queue_delivery.received_texts(resolve_queue_socket(), sid, record["delivery_id"], labelled=True)
    settle_native_receipt(root, storage, "codex", sid, record, {
        "harness": "codex", "session_id": sid, "source": SOURCE_BY_HARNESS["codex"],
        "bindings": MARKER_LINE_RE.findall(marker) if any(marker in text.split("\n") for text in texts) else [],
    }, acked_by=f"native-receipt:codex:{sid}")


def settle_received(jobs, attempt) -> None:
    """Settle a finished attempt's completion that one of its holders already has, as a hand-off does at once."""
    import dispatch_pending_delivery as pending
    from dispatch_completion_join import current_attempt_row
    row, root = current_attempt_row(Path(jobs), attempt), Path(jobs).parent
    if row is not None and row.metadata.get("delivery_id"):
        record = pending.read(root, row.metadata["parent_sid"], row.metadata["delivery_id"])
        if record is not None and record["state"] in pending.OPEN_STATES and record.get("attempts"):
            received_by_a_holder(root, row.metadata["parent_sid"], record, jobs)


def _closed_registered_route_outcome(row, jobs):
    """Read route closure only when the exact current row binding matches it."""
    if getattr(row, "status", None) != "done":
        return None
    metadata = row.metadata
    try:
        if (metadata.get("dispatch_depth") == "1"
                and metadata.get("worker_type") == "owner"):
            from owner_route_binding import OwnerRouteBinding, resolve_owner_route_lifecycle
            sealed = (metadata.get("owner_route_file"), metadata.get("owner_route_id"),
                      metadata.get("owner_route_hash"))
            if not all(sealed):
                return None
            binding, _status = resolve_owner_route_lifecycle(
                jobs, owner_attempt_id=row.attempt_id, sealed_binding=OwnerRouteBinding(*sealed))
            if binding is None:
                return None
            route_id, route_hash = binding.route_id, binding.route_hash
        else:
            route_id, route_hash = metadata.get("route_id"), metadata.get("route_hash")
        artifact_root = metadata.get("artifact_root")
        if (not isinstance(artifact_root, str) or not Path(artifact_root).is_absolute()
                or not route_id or not route_hash):
            return None
        from route_identity import route_id_from_hash
        if route_id_from_hash(route_hash) != route_id:
            return None
        import artifact_campaign
        import artifact_lifecycle
        root = Path(artifact_root).resolve()
        path = artifact_lifecycle.canonical_outcome_path(root, route_id)
        try:
            outcome, _raw = artifact_campaign.read_json(root, path)
        except artifact_campaign.CampaignError:
            return None
        closed_at = outcome.get("closed_at")
        if (outcome.get("route_id") != route_id or outcome.get("route_hash") != route_hash
                or not isinstance(closed_at, str) or not closed_at):
            return None
        datetime.datetime.fromisoformat(closed_at.replace("Z", "+00:00"))
        return {"route_id": route_id, "route_hash": route_hash, "closed_at": closed_at}
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, ImportError):
        return None




def _target_from_readiness_view(view, target):
    """Compatibility parser for old in-memory views; new watches do not call it."""
    if view is None or not isinstance(target, str) or not target:
        return "unknown", {"harness": "-", "session_id": "-", "name": target or "-",
                            "pane": "-"}, 4, "target-census-unavailable"
    matches = []
    for agent in getattr(view, "agents", ()):
        sid = (agent.get("agent_session") or {}).get("value")
        if target in {agent.get("name"), sid, agent.get("pane_id")}:
            matches.append(agent)
    if len(matches) != 1:
        return "unknown", {"harness": "-", "session_id": "-", "name": target,
                            "pane": "-"}, 4, "target-census-ambiguous"
    return _interpret_payload({"result": {"agent": matches[0]}}, target)
