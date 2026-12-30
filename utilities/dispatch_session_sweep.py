#!/usr/bin/env python3
"""SD-111 P4: carrier 2 -- durable-session-activation sweep, fail-closed.

One portable function, three harness carriers. Every harness this cycle
measured `session_generation_supported = "0"` (§3.5 -- Claude
`measured-unsupported`, Codex `unproven`, OpenCode `documented-only`), so
:func:`sweep` always calls :func:`dispatch_pending_delivery.claim` with
``require_generation_proof=True`` and is refused with
``pending-delivery-generation-unproven`` on every real record it finds. That
refusal -- not a successful claim -- is this package's observable output
(plan §7 A-21: "fixture-measured / live-unproven").

No blocking vocabulary anywhere in this module. A caller never receives an
exception from :func:`sweep`; every failure mode (unreadable directory,
corrupt record, lock contention) is swallowed and folded into ``"refused"``.
Enumeration is bounded to the caller's own key and the confirmed predecessor
keys returned by ``storage_recipients`` (O(addressed records), §13.33.1-(3));
this module never scans unrelated session directories and never reads ``jobs.log``.
"""

from __future__ import annotations

import functools
import json
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_pending_delivery as pending_delivery  # noqa: E402
import notice_text  # noqa: E402
from dispatch_recipient_receipt import IDENTITY_KEY  # noqa: E402

SWEEP_LEASE_SECONDS = 30.0
LOG_FILENAME = "dispatch-session-sweep.log"


def request_obligation_reconciliation(*, lifecycle_root: str | Path | None = None) -> None:
    """Ask the common recovery entry to reconnect observers without holding a hook."""
    try:
        import peer_obligations
        root = lifecycle_root or Path(__file__).resolve().parents[1]
        peer_obligations.request_obligation_recovery(lifecycle_root=root)
    except Exception:
        pass


def _append_self_instrumentation(
    root: Path, elapsed_ns: int, entry_count: int, claimed_count: int
) -> None:
    """SD-OPEN-12 observation only -- never a gate (§12-3). No threshold, no
    warning, no block; a write failure here is swallowed like every other
    failure mode in this module."""

    try:
        root_path = Path(root)
        if not root_path.is_dir():
            # Never materialize a root just to log into it: the read-order
            # includes the legacy agent-home/.dispatch tree, and creating
            # `<release>/.dispatch/logs/` on every prompt made every
            # superseded release un-prunable (delta-digest-mismatch).
            return
        from dispatch_observation_log import append_record
        append_record(root_path, LOG_FILENAME, {
            "ts_ns": time.time_ns(),
            "elapsed_ns": elapsed_ns,
            "entries": entry_count,
            "claimed": 1 if claimed_count else 0,
        })
    except OSError:
        pass


DELIVER_LEASE_SECONDS = 120.0
# The claim owner `dispatch-owner-rewake.py` puts on a completion before it sends; a reclaim clears it.
CLAUDE_WAKE_OWNER = "claude-async-rewake:"
# Claude cancels a prompt hook at 10 s and then nothing reaches the turn or is acked,
# so the same records come back on every prompt. Records not reached within this
# budget stay pending for the next prompt instead.
DELIVER_BUDGET_SECONDS = 6.0
# One pass-wide deadline covers discovery and claiming inside the configured
# 10 s prompt hook; no new work starts after it. Rendering and ACK of what the
# pass already holds run after it, so the remaining 4 s is their reserve under
# load (HOOK-LATENCY 7-4; 8 s left 2 s and was decided down on 2026-11-04).
# The OpenCode carrier's `deliver` is the exception: its helper runs under a
# 30 s limit (hearting-guards.js carrierCommand), so the expectations rebuild
# and the claim pass each get this budget there (about 12 s in all).
ACTION_BUDGET_SECONDS = 6.0
STORAGE_KEY = "_storage_key"     # added to a returned copy only: the directory a record is stored under


def _retry_context(recipient_kind: str, session_id: str,
                   storage_key: str, record: dict) -> str:
    """Stable evidence for this recipient and durable delivery target."""

    return ":".join(str(value or "") for value in (
        recipient_kind, session_id, storage_key, record.get("recipient_digest"),
        record.get("session_generation"), record.get("session_generation_supported"),
        record.get("delivery_id"), record.get("receipt_digest"),
    ))


HUMAN_GATE_PREFIX = "human-gate:"
NOTICE_CONTEXT_KEY = "_notice_read_context"


def is_human_gate_record(record: object) -> bool:
    """True when this record is a SD-123 (8) gate notice rather than an attempt
    completion. The two need different instructions -- one is harvested, the
    other is released -- and they are told apart by the `required_action`
    vocabulary alone, so no field was added to the record schema."""

    if not isinstance(record, dict):
        return False
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    if receipt.get("kind") == "human-gate":
        return True  # the strict gate receipt a Codex owner raises (human_gate_receipt)
    children = receipt.get("children") if isinstance(receipt.get("children"), list) else []
    return any(
        isinstance(child, dict)
        and str(child.get("required_action", "")).startswith(HUMAN_GATE_PREFIX)
        for child in children
    )


def is_completion_record(record: object) -> bool:
    """True for an attempt completion: not a notice, supervision alert or gate."""

    if not isinstance(record, dict) or is_human_gate_record(record):
        return False
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    return receipt.get("kind") not in {"supervision", "notice", "human-gate"}


def _bounded_receipt_text(record: dict, lang: str | None = None) -> str:
    """One bounded line per pending record for `additionalContext`; never the
    receipt body, transcript, or artifact contents (SD-111 receipt policy).

    A gate record renders its gate name and the artifact **path** (carried in
    `reason`). Without that the recipient would learn a gate is open and not
    what to look at -- contract (a) names the path as part of the record, so
    rendering it is the contract, not decoration.
    """

    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    if receipt.get("kind") == "supervision":
        from dispatch_supervision import CONTINUED_KEY, render_text
        from dispatch_notice_state import NoticeReadContext
        context = record.get(NOTICE_CONTEXT_KEY)
        return render_text(receipt, continued=record.get(CONTINUED_KEY),
            notice_context=context if isinstance(context, NoticeReadContext) else None,
            lang=lang) + _timestamp_note(record)
    if receipt.get("kind") == "human-gate":
        return (f"delivery_id={record.get('delivery_id', '-')} route_id={receipt.get('route_id', '-')} "
                f"route_file={receipt.get('route_file', '-')} attempt_id={receipt.get('owner_attempt_id', '-')} "
                f"required_action={HUMAN_GATE_PREFIX}{receipt.get('gate', '-')} "
                f"gate={receipt.get('gate', '-')} artifact={receipt.get('artifact_path', '-')}")
    if receipt.get("kind") == "notice":
        from session_notice import render_text
        return render_text(receipt)
    children = receipt.get("children") if isinstance(receipt.get("children"), list) else []
    parts = []
    for child in children:
        if not isinstance(child, dict):
            continue
        action = str(child.get("required_action", "-"))
        if action.startswith(HUMAN_GATE_PREFIX):
            parts.append(
                f"attempt_id={child.get('attempt_id', '-')} required_action={action} "
                f"gate={action[len(HUMAN_GATE_PREFIX):] or '-'} "
                f"artifact={child.get('reason', '-')}"
            )
            continue
        parts.append(
            f"attempt_id={child.get('attempt_id', '-')} status={child.get('status', '-')} "
            f"required_action={action} "
            f"classification={child.get('delivery_classification', '-')}"
        )
    return (
        f"delivery_id={record.get('delivery_id', '-')} route_id={record.get('route_id', '-')} "
        f"route_node={record.get('route_node', '-')} attempts={record.get('attempts', 0)} "
        + " ".join(parts)
    ) + _supervised_line(record, lang)


def _supervised(record: dict, storage_key: str, jobs, taker: tuple) -> dict:
    """The mark of a completion ``taker`` gets as the supervisor of the session that held its job, or of a run's end
    notice it gets as the supervisor of the session that started the run, else ``{}``."""
    from dispatch_completion_join import JoinContractError, current_attempt_row
    from dispatch_seat_handover import supervised_end, supervised_from
    if storage_key == taker[1]:
        return {}
    if not is_completion_record(record):
        return supervised_end(record, taker)
    if jobs is None:
        return {}
    try:
        row = current_attempt_row(Path(jobs), record["attempt_ids"][0])
        return supervised_from(row.metadata, jobs, taker) if row is not None else {}
    except (JoinContractError, OSError, ValueError, TypeError, KeyError, IndexError):
        return {}


def _supervised_line(record: dict, lang: str | None = None) -> str:
    """Whose completion or run's end this was, under the receipt line of one its supervisor gets."""
    from dispatch_seat_handover import SUPERVISED_KEY
    ended = record.get(SUPERVISED_KEY)
    return "\n  " + notice_text.text(
        "notice.completion.supervised", "This was for {ended}, which has ended with no successor session; you get it as"
        " its supervisor. It gives you no authority over that job.", lang, ended=ended) if ended else ""


def _timestamp_note(record: dict) -> str:
    timeline = record.get("timestamp_provenance")
    if not isinstance(timeline, dict):
        return " Timing provenance is unknown for this legacy notice; do not infer its original send time."
    def value(key):
        result = timeline.get(key)
        return result if isinstance(result, str) and result else "unknown"
    return (" Timing (UTC wall clock; monotonic lease values remain separate): notice record materialized "
            + value("record_materialized_at_utc") + "; first observed send "
            + value("first_send_at_utc") + "; latest observed send " + value("last_send_at_utc")
            + "; exact receipt " + value("receive_at_utc") + "; observed sends="
            + str(timeline.get("observed_send_count", "unknown")) + ", redeliveries="
            + str(timeline.get("observed_redelivery_count", "unknown")) + "; materializer="
            + value("record_materialized_source") + "; first-send source="
            + value("first_send_source") + "; latest-send source=" + value("last_send_source")
            + "; receipt source=" + value("receive_source") + ". Missing legacy values stay unknown.")


def _recipient_harness(recipient_kind: str) -> str | None:
    for harness in ("claude", "codex", "opencode"):
        if recipient_kind.startswith(harness):
            return harness
    return None


class AddressedRecords(list):
    """The records discovery reached, plus whether the bounded scan finished.

    ``complete=False`` means the pass time budget ran out. Delivery keeps what
    it reached and leaves the rest pending; nothing publishes a partial scan as
    a current inbox.

    ``settle_only`` are the open records of the same scopes this session does not
    hold now: it neither takes nor sends them, but a receipt in its own native
    record still settles one it received before its route was handed on.
    """

    __slots__ = ("complete", "stale_inbox", "settle_only")

    def __init__(self, items=(), *, complete: bool = True, stale_inbox: bool = False):
        super().__init__(items)
        self.complete = complete
        self.stale_inbox = stale_inbox
        self.settle_only = list(getattr(items, "settle_only", ()))


def _inbox_root(root: Path) -> Path:
    """The dispatch root inboxes live under for one read root."""
    try:
        import dispatch_recipient_inbox as inbox
        return Path(inbox.dispatch_inbox_root(jobs=Path(root) / "jobs.log"))
    except Exception:  # noqa: BLE001 - derived discovery never owns the pass
        return Path(root)


def _directory_identity(path: Path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


def _record_mtime_ns(root: Path, storage_key: str, delivery_id: str):
    try:
        info = os.lstat(pending_delivery.record_path(root, storage_key, delivery_id))
    except (OSError, pending_delivery.PendingDeliveryError):
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return info.st_mtime_ns


def _scope_entries(root: Path, storage_key: str) -> list[tuple[str, str]]:
    try:
        directory = pending_delivery.record_directory(root, storage_key)
        return [(storage_key, path.stem) for path in sorted(directory.glob("delivery-*.json"))
                if path.is_file() and not path.is_symlink()]
    except (OSError, pending_delivery.PendingDeliveryError):
        return []


def _scope_entries_newest_first(root: Path, storage_key: str) -> list[tuple[str, str]]:
    """Scope entries ordered by record mtime, newest first.

    A stale pass may be cut by the shared deadline. The previous inbox's named
    records are read first; the remaining directory entries follow newest
    first so a record created after publication is reached before an old
    sorted prefix of terminal records.
    """
    try:
        directory = pending_delivery.record_directory(root, storage_key)
        entries = []
        for path in directory.iterdir():
            if not path.name.startswith("delivery-") or path.suffix != ".json":
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                continue
            entries.append((info.st_mtime_ns, path.name, path.stem))
    except (OSError, pending_delivery.PendingDeliveryError):
        return []
    entries.sort(reverse=True)
    return [(storage_key, stem) for _mtime_ns, _name, stem in entries]


def _read_addressed(
    root: Path,
    recipient_kind: str,
    session_id: str,
    harness: str,
    candidates,
    *,
    read_context,
    deadline_ns: int | None,
):
    """Read the candidate records this session currently answers for.

    ``candidates`` are ``(storage_key, delivery_id)`` discovery hints from the
    inbox or the session's own scopes. Authority is always re-read per record
    through ``record_for_session``; a hint never substitutes for it.
    """
    from dispatch_seat_handover import record_for_session

    addressed = AddressedRecords()
    open_entries: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str]] = set()
    count = 0
    complete = True
    # One discovery pass observes one registry generation; the effect group
    # below opens its own scope because a claim is an effect boundary.
    with _registry_read_scope():
        for storage_key, delivery_id in candidates:
            if (storage_key, delivery_id) in seen:
                continue
            seen.add((storage_key, delivery_id))
            if deadline_ns is not None and time.monotonic_ns() >= deadline_ns:
                complete = False
                break
            try:
                record = pending_delivery.read(root, storage_key, delivery_id)
            except (OSError, pending_delivery.PendingDeliveryError):
                continue
            count += 1
            if not record or record.get("state") not in pending_delivery.OPEN_STATES:
                continue
            if not (record.get("recipient_kind") == recipient_kind or storage_key != session_id):
                continue
            # The inbox names every open record in the recipient's scopes; each
            # pass still re-reads authority below before it hands one over.
            mtime_ns = _record_mtime_ns(root, storage_key, delivery_id)
            if mtime_ns is not None:
                open_entries.append((storage_key, delivery_id, mtime_ns))
            try:
                holds = record_for_session(record, None, session=session_id, harness=harness,
                                           storage_key=storage_key, jobs=record_jobs(root, record),
                                           read_context=read_context)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                holds = False
            (addressed if holds else addressed.settle_only).append({**record, STORAGE_KEY: storage_key})
    return addressed, open_entries, count, complete


def _inbox_payload(root: Path, session_id: str, harness: str, scopes, open_entries,
                   *, edge_generation: int, folded_edge_digest, inbox_root: Path | None = None) -> dict:
    """Describe the exact open-record set and the scopes that can change it.

    ``edge_generation`` is read by the caller before it enumerated ``scopes`` and
    ``folded_edge_digest`` digests the edges of that same observation (the
    scopes' own, or the previous inbox's for a stale republish). Nothing here
    reads the lineage graph. Publication is refused when the generation moved
    since the caller's capture, so old scopes never carry a newer edge key.
    """
    import dispatch_recipient_inbox as inbox

    generation_root = inbox_root if inbox_root is not None else root
    identities = {}
    storage_keys = [session_id]
    candidates = []
    for storage_key, allowed in scopes:
        if storage_key not in storage_keys:
            storage_keys.append(storage_key)
        try:
            attempts = sorted(str(item) for item in (allowed or ()))
        except TypeError:
            attempts = []
        candidates.append({"storage_key": storage_key, "attempts": attempts})
    for storage_key in storage_keys:
        try:
            directory = pending_delivery.record_directory(root, storage_key)
        except pending_delivery.PendingDeliveryError:
            continue
        # Record every candidate scope, including one that does not exist yet.
        # `is_current` then requires an absent directory to still be absent, so
        # a record created there after publication invalidates the inbox.
        identities[str(directory)] = _directory_identity(directory)
    if inbox.read_edge_generation(generation_root) != edge_generation:
        raise OSError("lineage-generation-changed")
    return {
        "edge_generation": edge_generation,
        "folded_edge_digest": folded_edge_digest,
        "dir_identities": identities,
        "delivery_ids": [{"storage_key": storage_key, "delivery_id": delivery_id,
                          "mtime_ns": mtime_ns}
                         for storage_key, delivery_id, mtime_ns in open_entries],
        "candidates": candidates,
        "observed_at_ns": time.time_ns(),
    }


def scopes_edge_digest(scopes) -> str:
    """Digest of the lineage observation ``scopes`` were enumerated from.

    Raises when the scopes carry no observation, so such a set is never
    published (a digest from a later graph would hide a newer edge).
    """
    import dispatch_recipient_inbox as inbox

    edges = getattr(scopes, "edges", None)
    if edges is None:
        raise OSError("scopes-without-lineage-observation")
    return inbox.edge_digest(edges)


def addressed_records(root: Path, recipient_kind: str, session_id: str, *, read_context=None,
                      deadline_ns: int | None = None) -> tuple[list[dict], int]:
    """Read this session's open notices from the derived inbox, never globally.

    A current inbox names exactly the open records to open (``delivery_ids``).
    A stale inbox keeps its previous names plus the session's own scope and
    leaves the global recomputation to the existing obligation runner. Only the
    one-time prefill (no inbox yet) derives the scopes once, within the pass
    deadline, and publishes them; a partial prefill is never published.
    """
    from dispatch_seat_handover import storage_recipients
    from peer_read_context import PeerReadContext
    import dispatch_recipient_inbox as inbox

    read_context = read_context or PeerReadContext(compact_lineage=True)
    harness = _recipient_harness(recipient_kind) or ""
    if not Path(root).is_dir():
        # A read-only fallback root that does not exist holds nothing to sweep;
        # discovery must not materialize it (or its derived inbox directory).
        return AddressedRecords(complete=True), 0
    inbox_root = _inbox_root(root)
    canonical = inbox_root == Path(root).resolve(strict=False)
    recorded = inbox.read_inbox(inbox_root, harness, session_id) if harness else None
    current = False
    if recorded is not None:
        try:
            current = inbox.is_current(recorded, inbox_root)
        except (OSError, ValueError, TypeError):
            current = False

    if current:
        candidates = [(item["storage_key"], item["delivery_id"])
                      for item in recorded["delivery_ids"]]
        # A scope directory that did not exist when the inbox was written cannot
        # be compared by identity; read the session's own directory until it is
        # recorded. Once recorded, its identity detects create/delete and the
        # named ids cover modification.
        try:
            own_directory = str(pending_delivery.record_directory(root, session_id))
        except pending_delivery.PendingDeliveryError:
            own_directory = ""
        if own_directory and own_directory not in recorded["dir_identities"]:
            candidates.extend(_scope_entries(root, session_id))
        addressed, _open, count, complete = _read_addressed(
            root, recipient_kind, session_id, harness, candidates,
            read_context=read_context, deadline_ns=deadline_ns)
        return AddressedRecords(addressed, complete=complete), count

    # No current inbox. Reuse what a previous inbox named, every scope
    # directory it recorded, and always add the session's own scope. A new
    # record under a cleared predecessor's key changes only that directory, so
    # naming its scope is what keeps the next completion visible. This is still
    # only the session's share; a missing or stale inbox never recomputes
    # globally and never calls `storage_recipients`. Read the previous inbox's
    # named records first, then the newest scope entries: a pass cut by the
    # deadline must reach a record created after publication instead of an old
    # sorted prefix of terminal records.
    stale_scopes = []
    if recorded is not None:
        seen_scopes = set()
        for item in recorded.get("candidates") or ():
            storage_key = item.get("storage_key") if isinstance(item, dict) else None
            if (not isinstance(storage_key, str) or not storage_key
                    or storage_key in seen_scopes):
                continue
            seen_scopes.add(storage_key)
            attempts = item.get("attempts") if isinstance(item.get("attempts"), list) else []
            stale_scopes.append((storage_key, tuple(attempts)))
        if session_id not in seen_scopes:
            stale_scopes.append((session_id, ()))
    prefill = recorded is None and harness and canonical
    candidates = []
    if recorded is not None:
        candidates.extend(
            (item["storage_key"], item["delivery_id"])
            for item in recorded.get("delivery_ids") or ()
            if isinstance(item, dict) and isinstance(item.get("storage_key"), str)
            and item["storage_key"] and isinstance(item.get("delivery_id"), str)
            and item["delivery_id"])
    if not prefill:
        for storage_key, _allowed in stale_scopes:
            candidates.extend(_scope_entries_newest_first(root, storage_key))
        candidates.extend(_scope_entries_newest_first(root, session_id))

    if prefill:
        # Capture the edge generation before enumerating scopes: an edge writer
        # that completes after this point makes the final recheck refuse the
        # publication instead of stamping old scopes with its newer generation.
        edge_generation = inbox.read_edge_generation(inbox_root)
        with _registry_read_scope():
            scopes = storage_recipients(
                session_id, harness=harness, read_context=read_context,
                deadline_ns=deadline_ns if deadline_ns is not None
                else time.monotonic_ns() + int(DELIVER_BUDGET_SECONDS * 1_000_000_000))
            complete_scopes = bool(getattr(scopes, "complete", True))
            scoped_candidates = []
            for storage_key, _allowed in scopes:
                scoped_candidates.extend(_scope_entries(root, storage_key))
        if session_id not in {key for key, _allowed in scopes}:
            # An unreadable full enumeration still leaves the session's own
            # scope deliverable (its records need no lineage authority).
            candidates.extend(_scope_entries(root, session_id))
        candidates.extend(scoped_candidates)
        addressed, open_entries, count, complete = _read_addressed(
            root, recipient_kind, session_id, harness, candidates,
            read_context=read_context, deadline_ns=deadline_ns)
        complete = complete and complete_scopes
        if complete and open_entries is not None:
            try:
                payload = _inbox_payload(
                    root, session_id, harness, scopes, open_entries,
                    edge_generation=edge_generation,
                    folded_edge_digest=scopes_edge_digest(scopes), inbox_root=inbox_root)
                inbox.write_inbox(inbox_root, harness, session_id, payload)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                pass
        return AddressedRecords(addressed, complete=complete,
                                stale_inbox=not complete), count

    addressed, open_entries, count, complete = _read_addressed(
        root, recipient_kind, session_id, harness, candidates,
        read_context=read_context, deadline_ns=deadline_ns)
    # Reading order is a deadline concern only; the returned order stays the
    # previous scope-then-record-name order so batch grouping and rendering do
    # not change just because a stale pass read the newest entries first.
    scope_rank = {key: index for index, (key, _allowed) in enumerate(stale_scopes)}
    addressed.sort(key=lambda record: (
        scope_rank.get(record.get(STORAGE_KEY), len(scope_rank)), record["delivery_id"]))
    open_entries.sort(key=lambda item: (
        scope_rank.get(item[0], len(scope_rank)), item[1]))
    if complete and recorded is not None:
        # The pass observed the whole share. Republish only under the inbox's own
        # edge generation and its own folded edge digest: this pass never read
        # the lineage graph, so it cannot vouch for edges newer than the scopes
        # it re-read. A missed generation bump therefore stays visible to the
        # runner's digest comparison, which repairs the session.
        try:
            recorded_generation = recorded.get("edge_generation")
            if (isinstance(recorded_generation, int) and not isinstance(recorded_generation, bool)
                    and inbox.read_edge_generation(inbox_root) == recorded_generation):
                payload = _inbox_payload(
                    root, session_id, harness, stale_scopes, open_entries,
                    edge_generation=recorded_generation,
                    folded_edge_digest=recorded.get("folded_edge_digest"),
                    inbox_root=inbox_root)
                inbox.write_inbox(inbox_root, harness, session_id, payload)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            pass
    return AddressedRecords(addressed, complete=complete, stale_inbox=recorded is not None), count


def _registry_read_scope():
    from dispatch_registry_cache import registry_read_scope
    return registry_read_scope()



def activate(root: Path, recipient_kind: str, session_id: str, *,
             request_recovery: bool = True, notice_context=None,
             deadline_ns: int | None = None, evidence: dict | None = None) -> list[dict]:
    """Retain this session's duties and request maintenance from its existing runner.

    Returns the records its start may show: none that ``evidence``, the session's own conversation, holds already or
    is about to (:func:`dispatch_recipient_receipt.settle_native_receipt`)."""
    records, _ = addressed_records(root, recipient_kind, session_id, deadline_ns=deadline_ns)
    from peer_obligations import retain_ordinary_notice, retain_registered_completion
    for record in records:
        jobs = record_jobs(root, record)
        if jobs is None:
            continue
        if (record.get("receipt") or {}).get("kind") == "notice":
            try:
                retain_ordinary_notice(jobs, record)
            except (OSError, ValueError, RuntimeError):
                continue
            continue
        for attempt in record.get("attempt_ids") or []:
            try:
                retain_registered_completion(jobs, attempt, session_id, recipient_kind)
            except (OSError, ValueError):
                continue
    if recipient_kind == "opencode-turn":
        # An OpenCode execution has no native hook to retain its runner duty at
        # arm time, and one launched before this retention existed has none
        # either. Activation is the moment this session next meets the runner,
        # so retain the duty for every still-open or closed row a predecessor
        # scope of this session owns; the runner then makes any missing record
        # through the shared creator and follows the confirmed successor.
        jobs = root / "jobs.log"
        if jobs.is_file():
            try:
                from dispatch_contract import parse_registry_metadata
                from dispatch_registry_cache import registry_view
                from dispatch_seat_handover import storage_recipients
                parent_sids = {session_id}
                try:
                    for storage_key, _allowed in storage_recipients(
                            session_id, harness="opencode", deadline_ns=deadline_ns):
                        if isinstance(storage_key, str) and storage_key:
                            parent_sids.add(storage_key)
                except (OSError, ValueError, TypeError, RuntimeError, KeyError):
                    pass
                latest: dict[str, tuple[int, dict]] = {}
                view = registry_view(jobs)
                for parent_sid in parent_sids:
                    for record in view.completion_parent_records(parent_sid):
                        metadata = parse_registry_metadata(record.fields[5])
                        attempt_id = metadata.get("attempt_id")
                        if attempt_id and metadata.get("parent_completion_delivery") == recipient_kind:
                            if attempt_id not in latest or record.order > latest[attempt_id][0]:
                                latest[attempt_id] = (record.order, metadata)
                for attempt_id, (_order, _metadata) in latest.items():
                    try:
                        retain_registered_completion(jobs, attempt_id, session_id, recipient_kind)
                    except (OSError, ValueError, RuntimeError):
                        continue
            except (OSError, ValueError, TypeError, RuntimeError, KeyError):
                pass
    if request_recovery:
        _reconcile_canonical_dispatch_state(root)
    from dispatch_notice_state import NoticeReadContext, notice_is_current
    notice_context = notice_context or NoticeReadContext()
    from dispatch_recipient_receipt import settle_native_receipt
    harness = _recipient_harness(recipient_kind) or ""
    visible = []
    for record in records:
        if evidence is not None and settle_native_receipt(
                root, record.get(STORAGE_KEY) or session_id, harness, session_id, record, evidence,
                acked_by=f"native-receipt:{harness}:{session_id}")["received"]:
            continue
        try:
            if not notice_is_current(record, jobs=record_jobs(root, record), notice_context=notice_context):
                continue
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            pass  # Unknown is still pending; activation never claims, rejects, or ACKs what it shows.
        visible.append({**record, NOTICE_CONTEXT_KEY: notice_context})
    return visible


def carrier_view(root: Path, record: dict, storage_key: str, identity: dict, *, notice_context=None) -> dict:
    """The bound in-memory copy a carrier renders for one stored record.

    The same parent-close projection as the original claim applies, so a
    re-rendered or reconstructed body matches what that claim sent. An
    unreadable registry keeps the stored view; a pending close still raises.
    """
    from dispatch_notice_state import project_parent_close
    from dispatch_notice_state import NoticeReadContext
    view = {**record, STORAGE_KEY: storage_key, IDENTITY_KEY: identity,
            NOTICE_CONTEXT_KEY: notice_context or NoticeReadContext()}
    try:
        project_parent_close(root, view, jobs=record_jobs(root, record))
    except (OSError, ValueError):
        pass
    return view


def _reconcile_canonical_dispatch_state(root: Path) -> None:
    """Request recovery without putting global settlement ahead of delivery."""
    try:
        from peer_obligations import request_dispatch_reconciliation
        request_dispatch_reconciliation(root)
    except Exception:
        pass


def record_jobs(root: Path, record: dict, *, observed_jobs=None) -> Path | None:
    """Use the receipt, observed registry, then canonical selection, preserving its filename."""
    from dispatch_contract import resolve_agent_home, resolve_global_registry
    receipt = record.get("receipt") or {}
    raw = receipt.get("job_registry")
    try:
        if (record.get("receipt") or {}).get("kind") == "notice":
            state_root = Path(root).resolve(strict=True)
            import session_notice
            for value in record.get("lineage", []):
                if not isinstance(value, str) or not value.startswith(session_notice.LINEAGE_PREFIX):
                    continue
                try:
                    stored = json.loads(value[len(session_notice.LINEAGE_PREFIX):])
                    raw_jobs = stored.get("jobs") if isinstance(stored, dict) else None
                    candidate = Path(raw_jobs).expanduser() if isinstance(raw_jobs, str) else None
                    if (candidate and candidate.is_absolute() and not candidate.is_symlink()
                            and candidate.resolve(strict=False).parent == state_root):
                        return candidate.resolve(strict=False)
                except (OSError, ValueError, TypeError):
                    continue
            return state_root / "jobs.log"
        if isinstance(raw, str) and raw:
            jobs = Path(raw).expanduser()
        else:
            jobs = (Path(observed_jobs) if observed_jobs is not None else
                    resolve_global_registry(resolve_agent_home(), None, 0, "read").path)
        if jobs.is_symlink():
            return None
        jobs = jobs.resolve(strict=True)
        if not jobs.is_file() or jobs.parent != Path(root).resolve():
            return None
        return jobs
    except (OSError, RuntimeError, ValueError):
        return None


def retain_receiving_turn(batches: list[tuple[Path, list[dict]]], session_id: str,
                          receiving_turn: dict | None, *,
                          request_context: str | None = None) -> set[tuple[str, str]]:
    """Persist exact completion/turn ownership before a Codex prompt is ACKed.

    Returned keys identify records that the hook may ACK after successful
    rendering. Non-completion notices need no follow-through duty.
    """
    ackable: set[tuple[str, str]] = set()
    for root, records in batches:
        for record in records:
            delivery_id = record.get("delivery_id")
            receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
            children = receipt.get("children")
            if not isinstance(children, list):
                if isinstance(delivery_id, str):
                    ackable.add((str(root), delivery_id))
                continue
            attempt_ids = record.get("attempt_ids")
            if (not isinstance(attempt_ids, list) or not attempt_ids
                    or not isinstance(delivery_id, str) or receiving_turn is None):
                continue
            receipt_attempts = {child.get("attempt_id") for child in children
                                if isinstance(child, dict)}
            if any(attempt not in receipt_attempts for attempt in attempt_ids):
                continue
            jobs = record_jobs(root, record)
            if jobs is None:
                continue
            from peer_obligations import retain_registered_completion
            retained = True
            for attempt in attempt_ids:
                try:
                    if not retain_registered_completion(
                            jobs, attempt, session_id, record.get("recipient_kind", ""),
                            delivery_record=record, receiving_turn=receiving_turn,
                            request_context=request_context):
                        retained = False
                        break
                except (OSError, ValueError, RuntimeError):
                    retained = False
                    break
            if retained:
                ackable.add((str(root), delivery_id))
    return ackable


def sweep_deliver(
    root: Path, recipient_kind: str, session_id: str, *, now_ns: int | None = None,
    native_evidence: dict | None = None, receipt_observer=None,
    notice_context=None, deadline_ns: int | None = None, read_context=None,
    select=None, defer_completions: bool = False, defer_woken: bool = False,
    received_out: list | None = None,
) -> tuple[list[dict], int]:
    """Claude carrier 2 -- deliver, not merely refuse (2026-08-29 decision,
    supersedes the A-21 "surface nothing" slice for Claude).

    Claims every record addressed to ``session_id`` that is ``pending`` or
    whose lease (``claimed``/``sent-ambiguous``) has expired, WITHOUT a
    generation proof: Claude is measured-unsupported for that proof, and the
    accepted trade is at-least-once delivery on a real prompt. Expired claims
    remain recoverable; the carrier emits at most once per prompt. The caller then
    holds each record its context showed (:func:`hold_stop_sends`) until a model
    reply follows it: the inference that would read an ``additionalContext`` can
    still die on an API error.

    ``select``, when given, is a predicate on an addressed record: a record it
    rejects is not claimed here and stays with its existing carriers.

    ``defer_completions`` (a Claude tool boundary): a registered completion is settled
    when the transcript already shows it received, but never claimed or carried here.
    The asyncRewake sends it; the turn's Stop and the next prompt carry what it did
    not deliver. ``defer_woken`` (a turn a Claude notification opened) keeps that rule for
    the completions the rewake hook has claimed, sent or not; one it has not is carried here.
    ``received_out`` collects the records the receipt observer showed
    received, so the caller can count them for the turn's follow-through (PG-44).

    Returns ``(claimed_records, entry_count)``; never raises.
    """

    now = time.monotonic_ns() if now_ns is None else now_ns
    start_ns = time.monotonic_ns()
    limit_ns = start_ns + int(DELIVER_BUDGET_SECONDS * 1_000_000_000)
    if deadline_ns is not None:
        limit_ns = min(limit_ns, int(deadline_ns))

    def over_budget() -> bool:
        return time.monotonic_ns() > limit_ns

    from dispatch_notice_state import NoticeReadContext
    from dispatch_seat_handover import record_for_session
    from peer_read_context import PeerReadContext
    notice_context = notice_context or NoticeReadContext()
    # One discovery context for the whole pass; the post-claim effect section
    # opens its own per group (a claim is an effect boundary).
    discovery_context = read_context or PeerReadContext(compact_lineage=True)
    claimed: list[dict] = []
    addressed, entry_count = addressed_records(
        root, recipient_kind, session_id, read_context=discovery_context,
        deadline_ns=deadline_ns)
    settle_only = addressed.settle_only
    addressed = [{**record, NOTICE_CONTEXT_KEY: notice_context} for record in addressed]
    from dispatch_recipient_receipt import WAITING, settle_native_receipt
    harness = ("claude" if recipient_kind.startswith("claude") else
               "codex" if recipient_kind.startswith("codex") else
               "opencode" if recipient_kind.startswith("opencode") else "")
    legacy_bindings_by_evidence: dict[int, tuple[dict, dict]] = {}
    visited_batch_ids: set[str] = set()
    observed_evidence: dict[int, dict] = {}

    def currently_addressed(record, storage_key, context=None):
        from dispatch_seat_handover import record_for_session
        # Authority is re-read per record; the inbox and the enumeration scopes
        # are discovery hints, never permission. Outside the effect group this
        # call is its own one-record discovery scope; inside it, the group's
        # scope is already active and this is a no-op.
        with _registry_read_scope():
            return record_for_session(
                record, None, session=session_id, harness=harness,
                storage_key=storage_key, jobs=record_jobs(root, record),
                read_context=context or discovery_context)

    def settle_observed(record):
        evidence = native_evidence
        if receipt_observer is not None:
            try:
                evidence = receipt_observer(root, record.get(STORAGE_KEY) or session_id, record)
            except Exception:
                evidence = None
        if isinstance(evidence, dict):
            observed_evidence[id(evidence)] = evidence
        return settle_evidence(record, evidence)

    def settle_evidence(record, evidence):
        if harness == "claude" and isinstance(evidence, dict):
            key = id(evidence)
            cached = legacy_bindings_by_evidence.get(key)
            if cached is None or cached[0] is not evidence:
                try:
                    from dispatch_recipient_receipt import legacy_claude_receipt_bindings
                    bindings = legacy_claude_receipt_bindings(
                        root, recipient_kind, session_id, addressed, evidence)
                except Exception:
                    bindings = {}
                legacy_bindings_by_evidence[key] = (evidence, bindings)
            storage = record.get(STORAGE_KEY) or session_id
            legacy_binding = legacy_bindings_by_evidence[key][1].get(
                (storage, record.get("delivery_id")))
            if legacy_binding is not None:
                evidence = {**evidence,
                            "bindings": [*(evidence.get("bindings") or []), legacy_binding]}
        try:
            return settle_native_receipt(
                root, record.get(STORAGE_KEY) or session_id, harness, session_id,
                record, evidence,
                acked_by=f"native-receipt:{harness}:{session_id}")
        except Exception:
            return {"received": False, "settled": False,
                    "reason": "native-receipt-unknown"}

    def unsubmitted(record, storage_key):
        fence = pending_delivery.read_submission_fence(
            root, storage_key, record["delivery_id"], expected_identity=
            pending_delivery.submission_fence_identity(record, session_id))
        return fence is None or fence.get("state") == "not-accepted"

    def release_group(records, storage_key, claim_owner, identities):
        for member in records:
            member_id = member["delivery_id"]
            try:
                fresh = pending_delivery.read(root, storage_key, member_id)
                if (fresh is not None and fresh.get("state") == "claimed"
                        and fresh.get("claim_owner") == claim_owner
                        and pending_delivery.received_ack_identity(
                            fresh, storage_key, member_id) == identities[member_id]
                        and unsubmitted(fresh, storage_key)):
                    pending_delivery.release_claim(root, storage_key, member_id,
                        claim_owner=claim_owner, expected_identity=identities[member_id])
            except (OSError, pending_delivery.PendingDeliveryError):
                pass

    for record in settle_only:
        settle_observed(record)
    # The session's own records, then the records of a cleared predecessor at the same pane
    # that the seat handover bound to it. Those stay stored (and acked) under the registered
    # parent; only the receiving session differs.
    for current in addressed:
        if "answer_binding" in (current.get("receipt") or {}):
            # Message answers use the retained peer courier on every harness:
            # its exact consumed envelope owns completion. A context-only sweep
            # must not turn an answer into an ordinary runtime prompt or ACK.
            continue
        if current.get("delivery_id") in visited_batch_ids:
            continue
        if select is not None and not select(current):
            continue
        # The budget stops a pass only after it has claimed something: the
        # first record is attempted even when the budget is already spent
        # reaching it (expectations, settled or held records ahead), so a
        # pass under repeated load still makes minimal progress. Records
        # not reached stay pending for the next pass; which records claim
        # when reached is unchanged.
        if claimed and over_budget():
            break
        storage_key = current[STORAGE_KEY]
        delivery_id = current["delivery_id"]
        observed_evidence.clear()
        seen = settle_observed(current)
        if seen["received"]:
            if received_out is not None and seen["reason"] != WAITING:
                received_out.append(current)
            continue
        if is_completion_record(current) and (defer_completions or defer_woken and str(
                current.get("claim_owner") or "").startswith(CLAUDE_WAKE_OWNER)):
            continue
        if not currently_addressed(current, storage_key):
            continue
        state = current.get("state")
        if state in {"claimed", "sent-ambiguous"}:
            try:
                pending_delivery.reclaim(root, storage_key, delivery_id, now_ns=now)
            except pending_delivery.PendingDeliveryError:
                continue
        elif state != "pending":
            continue
        claim_owner = (
            f"session-sweep:{recipient_kind}:{os.getpid()}:{time.monotonic_ns()}"
        )
        receipt = current.get("receipt") or {}
        standalone_notice = receipt.get("kind") == "notice"
        jobs = record_jobs(root, current)
        if jobs is None and not receipt.get("job_registry") and not standalone_notice:
            continue
        try:
            from dispatch_notice_state import resolve_delivery_batch
            batch = resolve_delivery_batch(jobs, current, recipient_key=storage_key,
                                           delivery_root=root) if jobs is not None else None
            batch_ids = tuple(batch.get("delivery_ids", ())) if batch else ()
            if batch and batch.get("held"):
                visited_batch_ids.update(batch.get("member_delivery_ids", ()))
                continue
            if (batch and len(batch_ids) > 1
                    and over_budget()):
                continue
            group_claims = pending_delivery._claim_ready_batch_snapshot(
                root, storage_key, delivery_id, claim_owner=claim_owner,
                lease_seconds=DELIVER_LEASE_SECONDS, require_generation_proof=False,
                jobs=jobs, retry_context=_retry_context(recipient_kind, session_id, storage_key, current),
                seed=current, batch=batch,
            )
        except pending_delivery.PendingDeliveryError:
            continue
        group_ids = {member.get("delivery_id") for member in group_claims}
        visited_batch_ids.update(group_ids)
        group_identities = {member["delivery_id"]: pending_delivery.received_ack_identity(
            member, storage_key, member["delivery_id"]) for member in group_claims}
        # Check elapsed at the group boundary. A group that crossed the
        # six-second carrier budget while claiming is released as a whole.
        if len(group_claims) > 1 and over_budget():
            release_group(group_claims, storage_key, claim_owner, group_identities)
            continue
        group_output = []
        group_ok = True
        authority_changed = False
        from dispatch_notice_state import keep_claim
        with _registry_read_scope():
            # One effect context and one pinned registry generation per group.
            effect_context = PeerReadContext(compact_lineage=True)
            for record in group_claims:
                member_id = record["delivery_id"]
                expected_identity = group_identities[member_id]
                try:
                    if not record_for_session(
                            record, None, session=session_id, harness=harness,
                            storage_key=storage_key, jobs=jobs, read_context=effect_context):
                        group_ok = False
                        break
                    if not keep_claim(root, storage_key, member_id, record, claim_owner, jobs=jobs,
                                      notice_context=notice_context):
                        group_ok = False
                        break
                except OSError:
                    group_ok = False
                    break
                fresh = pending_delivery.read(root, storage_key, member_id)
                if (fresh is None or pending_delivery.received_ack_identity(
                        fresh, storage_key, member_id) != expected_identity
                        or fresh.get("claim_owner") != claim_owner
                        or settle_observed({**fresh, STORAGE_KEY: storage_key})["received"]):
                    group_ok = False
                    break
                final = pending_delivery.read(root, storage_key, member_id)
                if (final is None or pending_delivery.received_ack_identity(
                        final, storage_key, member_id) != expected_identity
                        or final.get("claim_owner") != claim_owner):
                    group_ok = False
                    break
                if not currently_addressed(final, storage_key, effect_context):
                    group_ok = False
                    authority_changed = True
                    break
                from dispatch_supervision import CONTINUED_KEY, continue_for_parent
                continued = continue_for_parent(record, session_id=session_id,
                                                recipient_kind=recipient_kind)
                group_output.append({**record, STORAGE_KEY: storage_key, IDENTITY_KEY: expected_identity,
                                     NOTICE_CONTEXT_KEY: notice_context,
                                     **_supervised(record, storage_key, jobs, (harness, session_id)),
                                     **({CONTINUED_KEY: continued} if continued else {})})
            # A later native snapshot can contain an earlier member's exact receipt,
            # even when its claim/recipient changed or the ACK write must be retried.
            # Reuse this group's observations without starting another native read
            # mid-check. A later unavailable/empty snapshot cannot undo exact proof.
            for member in group_claims:
                member_id = member["delivery_id"]
                try:
                    fresh = pending_delivery.read(root, storage_key, member_id)
                    if (fresh is None or pending_delivery.received_ack_identity(
                            fresh, storage_key, member_id) != group_identities[member_id]):
                        group_ok = False
                        continue
                    if any(settle_evidence({**fresh, STORAGE_KEY: storage_key}, evidence)["received"]
                           for evidence in observed_evidence.values()):
                        group_ok = False
                except (OSError, pending_delivery.PendingDeliveryError):
                    group_ok = False
            # Every native observation and continuation above can change any member.
            # Validate the whole group here; no native callback or continuation may
            # intervene between these current checks and handing out the group.
            if group_ok:
                for member in group_claims:
                    member_id = member["delivery_id"]
                    try:
                        final = pending_delivery.read(root, storage_key, member_id)
                        if (final is None or pending_delivery.received_ack_identity(
                                final, storage_key, member_id) != group_identities[member_id]
                                or final.get("state") != "claimed"
                                or final.get("claim_owner") != claim_owner
                                or not pending_delivery.claim_is_live(final)
                                or not unsubmitted(final, storage_key)):
                            group_ok = False
                            break
                        if not currently_addressed(final, storage_key, effect_context):
                            group_ok = False
                            authority_changed = True
                            break
                    except (OSError, pending_delivery.PendingDeliveryError):
                        group_ok = False
                        break
        if len(group_claims) > 1 and over_budget():
            group_ok = False
        if not group_ok:
            if len(group_claims) == 1 and not authority_changed:
                continue  # Preserve the established singleton recovery lease.
            release_group(group_claims, storage_key, claim_owner, group_identities)
            continue
        claimed.extend(group_output)
    elapsed_ns = time.monotonic_ns() - start_ns
    _append_self_instrumentation(root, elapsed_ns, entry_count, len(claimed))
    return claimed, entry_count


# One line: a notice may be a run's end, a resumed route or a steward check, so it keeps
# only what the bootstrap does not already say (report a run's metrics against the plan).
NOTICE_DELIVERY_HEADER = (
    "Hearting notice. Act only where a line's required_action asks for it; for a run, report "
    "metrics, trend and elapsed/ETA against the plan, or say they are unavailable."
)
# The notice header v4.32.4 shipped (frozen; receipt recovery only).
_SHIPPED_NOTICE_DELIVERY_HEADER = (
    "Hearting notice about work you started (a paused route resumed, a remote run ended). "
    "Report observed metrics, trend, and elapsed or ETA against the criteria and plan; state when unavailable. "
    "Act only where a line's required_action asks for it. "
    "Do not start a separate harness-scheduled re-invocation, Monitor, dispatch-wait, or a polling loop."
)


GATE_DELIVERY_HEADER = (
    "Hearting human gate awaiting your decision (SD-123/129). Read the named artifact "
    "(an interview file or a frame summary) and show the [방향 확인] card in your reply. The gate's "
    "questions are already on the Hearting question board (the panel, Fleet and "
    "`hearting run questions`), where the person answers them; do not ask them again through "
    "another tool. The answer releases the gate; the owner is waiting on `await-release` or has "
    "paused at the gate, and the release continues the work either way. An answer the person "
    "gives in conversation is recorded with `workflow-supervisor.py release --route <route file> "
    "--gate <name> --decision proceed|revise|stop "
    "[--answers <file from frame_interview.py answers-template>]`. "
    "Do not start a separate harness-scheduled re-invocation, Monitor, dispatch-wait, or a polling loop."
)
# The gate header v4.40 shipped (receipt recovery only).
_SHIPPED_V440_GATE_DELIVERY_HEADER = (
    "Hearting human gate awaiting your decision (SD-123/129). Read the named artifact "
    "(an interview file or a frame summary), put the [방향 확인] card and every interview "
    "question to the user through AskUserQuestion -- one topic at a time, in plain words, "
    "recommended answer first -- then record the answer with `workflow-supervisor.py "
    "release --route <route file> --gate <name> --decision proceed|revise|stop "
    "[--answers <file from frame_interview.py answers-template>]`. The owner is waiting on "
    "`await-release` or has paused at the gate; the release continues the work either way. "
    "Do not start a separate harness-scheduled re-invocation, Monitor, dispatch-wait, or a polling loop."
)
# One line: following required_action, keeping open work and not building a wait are
# the adapter bootstrap's rules already; the header names the delivery and points at them.
COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery. Act on each required_action; keep failures, unfinished work "
    "and questions; no polling."
)
# The header v4.32.4 shipped (frozen; receipt recovery only).
_SHIPPED_COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery. Follow required_action/next-action receipt; "
    "inspect-recovery: diagnostic. runtime-v1 finalizes. Tracked-Workflow Continuation. "
    "Keep new failures/conflicts, unfinished work, questions; no extra "
    "harness-scheduled calls/Monitor/dispatch-wait/polling."
)
# Frozen headers from the previous short rendering; receipt recovery only.
_PREVIOUS_NOTICE_DELIVERY_HEADER = (
    "Hearting notice about work you started (a paused route resumed, a remote run ended). "
    "Report observed metrics, trend, and elapsed or ETA against the criteria and plan; state when unavailable. "
    "Act only where a line's required_action asks for it. "
    "Do not start Monitor, dispatch-wait, or a polling loop."
)
_PREVIOUS_GATE_DELIVERY_HEADER = (
    "Hearting human gate awaiting your decision (SD-123/129). Read the named artifact "
    "(an interview file or a frame summary), put the [방향 확인] card and every interview "
    "question to the user through AskUserQuestion -- one topic at a time, in plain words, "
    "recommended answer first -- then record the answer with `workflow-supervisor.py "
    "release --route <route file> --gate <name> --decision proceed|revise|stop "
    "[--answers <file from frame_interview.py answers-template>]`. The owner is waiting on "
    "`await-release` or has paused at the gate; the release continues the work either way. "
    "Do not start Monitor, dispatch-wait, or a polling loop."
)
_PREVIOUS_COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery. Follow required_action; inspect-recovery is diagnostic. "
    "Follow route's next-action receipt; runtime-v1 owners close/finalize. "
    "Tracked-Workflow Continuation. Keep new failures/conflicts, unfinished work, questions; "
    "no Monitor/dispatch-wait/polling."
)
_LEGACY_COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery (SD-111 durable pending records for this session). "
    "Follow each receipt's required_action. advance-completed confirms that attempt's "
    "completion: read its exact result and perform already approved parent review/follow-through "
    "this turn or its existing registered continuation. Receipt, queue consumption and ACK are not execution. "
    "On the first user-facing close of material work, explain what changed and why, observed before/after, "
    "checks actually run (including reused, skipped, and unrun checks), applicable commit/PR/deployment/serving, "
    "and limits or remaining work; do not invent deployment or operating results. Follow the owning "
    "route's next-action receipt for any remaining stages. Runtime-v1 owners have "
    "runtime-owned close/finalize; a closed route needs no restart. "
    "inspect-recovery is a runtime diagnostic, not a request for a user decision. "
    "For other unresolved actions use the exact checked recovery surface. "
    "An automatic repeat of the same exact result or cleanup-only notice after follow-through was handled "
    "does not repeat the action or request a new user ACK; preserve new failures, conflicts, unfinished work, "
    "and direct user questions. "
    "Do not start Monitor, dispatch-wait, or a polling loop."
)
# Exact first lines the immediately previous release shipped for a completed
# runtime-v1 owner, keyed like dispatch_completion_join.RUNTIME_V1_FOLLOWUP_PREFIXES
# by whether runtime summaries follow. Receipt recovery only.
_PREVIOUS_RUNTIME_V1_FOLLOWUP_PREFIXES = {
    True: ("Original request/format apply. Review result; do approved follow-through or existing "
           "continuation. First close: show the runtime summary below to the person first, as written; "
           "then add what it does not show of changes/why, before/after, checks run/reused/skipped/unrun, "
           "commit/PR/deployment/serving, limits. No harvest/restart/manual finalize. "
           "Receipt/ACK isn't execution; handled exact repeats need no ACK."),
    False: ("Original request/format apply. Review result; do approved follow-through or existing "
            "continuation. First close: changes/why, before/after, checks run/reused/skipped/unrun, "
            "commit/PR/deployment/serving, limits. No harvest/restart/manual finalize. "
            "Receipt/ACK isn't execution; handled exact repeats need no ACK."),
}
# The follow-up the short first close shipped just before the decision wording
# (ask for at most one decision), same current headers. Receipt recovery only.
_SHORT_RUNTIME_V1_FOLLOWUP_PREFIXES = {
    True: ("Original request/format apply. Review the result and continue approved work or its existing "
           "continuation. First close: give the result in one or two sentences; preserve any important "
           "remaining failure, unfinished work, or user-impacting limit; ask for at most one decision the "
           "person must make; and point to the detailed record. Keep the runtime summary below as agent "
           "context and record; do not reproduce it for the person.  No harvest/restart/manual finalize. "
           "Receipt/ACK isn't execution; handled exact repeats need no ACK."),
    False: ("Original request/format apply. Review the result and continue approved work or its existing "
            "continuation. First close: give the result in one or two sentences, preserve any important "
            "remaining failure, unfinished work, or user-impacting limit, ask for at most one necessary "
            "decision, and point to the detailed record.  No harvest/restart/manual finalize. "
            "Receipt/ACK isn't execution; handled exact repeats need no ACK."),
}
# The follow-up the decision wording shipped just before the recommended next step was
# limited to reversible work, same current headers. Receipt recovery only.
_DECISION_RUNTIME_V1_FOLLOWUP_PREFIXES = {
    True: ("Original request/format apply. Review the result and continue approved work or its existing "
           "continuation. First close: give the result in one or two sentences; preserve any important "
           "remaining failure, unfinished work, or user-impacting limit; ask only what only the person can "
           "decide and state a recommended in-scope next step (such as fixing and re-testing) as proceeding; "
           "and point to the detailed record. Keep the runtime summary below as agent context and record; "
           "do not reproduce it for the person.  No harvest/restart/manual finalize. "
           "Receipt/ACK isn't execution; handled exact repeats need no ACK."),
    False: ("Original request/format apply. Review the result and continue approved work or its existing "
            "continuation. First close: give the result in one or two sentences, preserve any important "
            "remaining failure, unfinished work, or user-impacting limit, ask only what only the person can "
            "decide, state a recommended in-scope next step (such as fixing and re-testing) as proceeding, "
            "and point to the detailed record.  No harvest/restart/manual finalize. "
            "Receipt/ACK isn't execution; handled exact repeats need no ACK."),
}
_LEGACY_RUNTIME_V1_FOLLOWUP = (
    "The requested work is complete, including its declared stages and runtime workflow/route/cycle settlement. "
    "Continue and complete the original user task itself, preserving every explicit content and output-format "
    "requirement from that request; this receipt supplements the task and does not replace it with a receipt-only response. "
    "Read the exact result and perform the already approved parent review/follow-through in this turn, "
    "or run its existing registered continuation. On the first user-facing close, explain what changed and why, "
    "the observed before/after, checks actually run (including reused, skipped, and unrun checks), applicable "
    "commit/PR/deployment/serving state, and limits or remaining work. Do not invent deployment or operating "
    "results. Receipt, queue consumption and ACK are not execution. No harvest, route restart, or manual "
    "finalization is required. An automatic repeat of this exact result or a cleanup-only notice after the "
    "follow-through is handled does not call for the same action or a new user ACK; preserve a new failure, "
    "conflict, unfinished work, or direct user question."
)


def _previous_opencode_delivery_body(text: str, *, legacy_completion: bool = False) -> str:
    """Restore only renderer-owned block headers, keeping receipt content exact."""
    from dispatch_recipient_receipt import OPENCODE_MARKER_LINE_RE
    headers = {
        GATE_DELIVERY_HEADER: _PREVIOUS_GATE_DELIVERY_HEADER,
        NOTICE_DELIVERY_HEADER: _PREVIOUS_NOTICE_DELIVERY_HEADER,
        COMPLETION_DELIVERY_HEADER: (_LEGACY_COMPLETION_DELIVERY_HEADER if legacy_completion
                                     else _PREVIOUS_COMPLETION_DELIVERY_HEADER),
    }
    blocks = []
    previous = None
    for block in text.split("\n\n"):
        header, separator, body = block.partition("\n")
        # Gate/notice blocks end at their last receipt marker. Blank lines inside
        # a receipt or follow-up do not turn payload text into another header.
        if previous is None or OPENCODE_MARKER_LINE_RE.fullmatch(previous.rsplit("\n", 1)[-1]):
            header = headers.get(header, header)
        blocks.append(header + separator + body)
        previous = block
    return "\n\n".join(blocks)


def _replace_runtime_v1_followups(text: str, roots: list[Path], records: list[dict],
                                  frozen: dict[bool, str]) -> str:
    """Swap each record's exact current follow-up prefix for a frozen shipped one."""
    from dispatch_completion_join import RUNTIME_V1_FOLLOWUP_PREFIXES
    for root, record in zip(roots, records):
        follow = _followup(root, record, include_provider_failure=False, lang="en")
        for has_summary, prefix in RUNTIME_V1_FOLLOWUP_PREFIXES.items():
            if has_summary in frozen and follow.startswith(prefix):
                text = text.replace(follow, frozen[has_summary] + follow[len(prefix):], 1)
                break
    return text


def _shipped_headers(text: str) -> str:
    """The same body under the block headers v4.32.4 shipped, and the gate header v4.40 shipped (receipt recovery only)."""
    from dispatch_recipient_receipt import OPENCODE_MARKER_LINE_RE
    shipped = {COMPLETION_DELIVERY_HEADER: _SHIPPED_COMPLETION_DELIVERY_HEADER,
               NOTICE_DELIVERY_HEADER: _SHIPPED_NOTICE_DELIVERY_HEADER,
               GATE_DELIVERY_HEADER: _SHIPPED_V440_GATE_DELIVERY_HEADER}
    blocks, previous = [], None
    for block in text.split("\n\n"):
        header, separator, body = block.partition("\n")
        if (header in shipped
                and (previous is None
                     or OPENCODE_MARKER_LINE_RE.fullmatch(previous.rsplit("\n", 1)[-1]))):
            header = shipped[header]
        blocks.append(header + separator + body)
        previous = block
    return "\n\n".join(blocks)


def _previous_runtime_v1_completion_body(text: str, roots: list[Path], records: list[dict]) -> str:
    """The immediately previous body: same headers, previous follow-up wording."""
    return _replace_runtime_v1_followups(text, roots, records, _PREVIOUS_RUNTIME_V1_FOLLOWUP_PREFIXES)


def _legacy_opencode_completion_body(text: str, roots: list[Path], records: list[dict]) -> str:
    """Render the exact previous full body for receipt recovery only."""
    return _replace_runtime_v1_followups(
        _previous_opencode_delivery_body(text, legacy_completion=True), roots, records,
        {False: _LEGACY_RUNTIME_V1_FOLLOWUP})


def _followup(root: Path, record: dict, *, include_provider_failure: bool = True, ignore_answer: bool = False,
              legacy_refusal_tail: bool = False, lang: str | None = None) -> str:
    """The exact next handle for one completion record (the queue carrier's text); never raises."""
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    if receipt.get("kind") in {"supervision", "notice"} or not isinstance(receipt.get("children"), list):
        return ""
    try:
        from dispatch_completion_join import completion_followup_text
        jobs = record_jobs(root, record)
        if jobs is None:
            return ""
        return completion_followup_text(receipt, jobs=str(jobs), include_provider_failure=include_provider_failure,
                                        ignore_answer=ignore_answer, legacy_refusal_tail=legacy_refusal_tail,
                                        lang=lang)
    except Exception:  # noqa: BLE001 -- the bounded receipt line still reaches the parent
        return ""


# `compute-hosts` leads a run's ended notice with the experiment catalog name when the run has one
# (`{name}: run … ended with exit …`); the name is optional here so a named notice is folded and
# recognized like an unnamed one.  The observation summary `compute-hosts` appends (`; 마지막 …` with a metric,
# `; 지표 없음 …` without) is skipped up to the closing `read it with` phrase, so a run that carries metrics
# is named by its catalog name too, not by its run id.  A notice with the `exit_code`/`host` fields is judged
# by them; this pattern then only reads its name, and judges a notice written before the fields.
_COMPUTE_RUN_NOTICE_RE = re.compile(
    r"^(?:(?P<name>[^\n]+?): )?run (?P<run_id>[A-Za-z0-9_-]+) on (?P<host>[A-Za-z0-9_.-]+) "
    r"ended with exit (?P<exit>[0-9]+)(?: \([^()\n]*\))?"
    r"(?:; started by attempt [^;\n]+ in route [^;\n]+)?"
    r"(?:; (?:마지막|지표 없음)[^\n]*?)?"
    r"; read it with: compute-hosts tail (?P<tail>[A-Za-z0-9_-]+)$"
)


def _compute_run_notice(record: dict) -> dict | None:
    """Classify only the canonical, fully self-identifying compute-run notice.

    A notice that carries the `exit_code` field (`session_notice.RUN_FIELDS`) is judged by its
    key and fields alone: the run from the key, how and where it ended from `exit_code` and `host`,
    so its words may change and a field wins over the text it disagrees with. The text then only
    gives the catalog name the notice leads with, when it still reads that way. An older notice
    without the fields is read from its text exactly as before."""
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    receipt_key = receipt.get("key")
    if (receipt.get("kind") != "notice" or not isinstance(receipt_key, str)
            or receipt_key.split(":", 1)[0] != "compute-run"
            or receipt.get("subject") not in {"compute run", "compute run, quiet"}):
        return None
    match = _COMPUTE_RUN_NOTICE_RE.fullmatch(receipt.get("text", ""))
    if "exit_code" in receipt:
        run_id, host, code = (receipt_key.split(":") + [""])[1], receipt.get("host"), receipt["exit_code"]
        if (not re.fullmatch(r"[A-Za-z0-9_-]+", run_id) or type(code) is not int
                or not isinstance(host, str) or not host):
            return None
        catalog = (match.group("name") or "") if match and match.group("run_id") == run_id else ""
    else:
        if not match or match.group("tail") != match.group("run_id"):
            return None
        run_id, host, code = match.group("run_id"), match.group("host"), int(match.group("exit"))
        catalog = match.group("name") or ""
    original_key = f"compute-run:{run_id}"
    if receipt_key != original_key:
        from harness_capabilities import HARNESSES, parent_completion
        harness = next((name for name in HARNESSES
            if parent_completion(name).get("carrier") == record.get("recipient_kind")), None)
        storage = record.get(STORAGE_KEY)
        if not harness or not storage or receipt_key != f"{original_key}:{harness}:{storage}":
            return None
        try:
            import session_notice
            session_notice.pending_lineage(record, harness, storage)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return None
    identity = re.fullmatch(r"(?P<host>.+)-(?P<stamp>[0-9]{8}-[0-9]{6})(?:-(?P<label>.*))?", run_id)
    if not identity or identity.group("host") != host:
        return None
    return {"host": host, "stamp": identity.group("stamp"),
            "label": identity.group("label") or "", "exit": code,
            "run_id": run_id, "name": catalog}


_EXPERIMENT_FINAL_KEY_RE = re.compile(r"^experiment:(?P<run_id>[^:]+):final(?::|$)")
_STATUS_EXIT_FALLBACK = "status={status}; exit={exit}"


def _status_exit_forms() -> list:
    """Every language's `status=…; exit=…` key as ``(template, regex)``, read from the UI catalog.

    The producer writes this key from ``resource.key.status`` in the notice's own language, so the
    words come from that one catalog entry (a new language or a changed word is followed, not copied
    here). An unreadable catalog leaves the English form alone; a delivery never fails over it."""
    templates = [_STATUS_EXIT_FALLBACK]
    try:
        entry = json.loads((Path(__file__).resolve().parents[1] / "tools" / "i18n" / "messages.json")
                           .read_text(encoding="utf-8"))["messages"]["resource.key.status"]
        templates += [value for value in entry.values()
                      if isinstance(value, str) and value not in templates
                      and 0 <= value.find("{status}") < value.find("{exit}")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    forms = []
    for template in templates:
        head, rest = template.split("{status}", 1)
        middle, tail = rest.split("{exit}", 1)
        word = "[^;,\\s]+"
        # A space in the template is any run of spaces, as the key was always read (`;\s*exit=`).
        pattern = "".join((re.escape(head), word, re.escape(middle), word, re.escape(tail))).replace("\\ ", "\\s*")
        forms.append((template, re.compile(pattern)))
    return forms


_STATUS_EXIT_FORMS = _status_exit_forms()


def _utc_epoch(value) -> float | None:
    """Parse the existing UTC wall-clock provenance; ``None`` stays unknown."""
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime, timezone
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def _experiment_run_state(root: Path, record: dict, cache: dict):
    """The runner's public state for this experiment notice, only when newer.

    The hook path reads this one small published file; it never opens a run
    registry or a notice record to refresh a body. Anything it cannot resolve
    leaves the notice's own text unchanged (unknown is never folded).
    """
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    key = receipt.get("key")
    if not isinstance(key, str):
        return None
    match = _EXPERIMENT_FINAL_KEY_RE.match(key)
    if not match:
        return None
    import dispatch_recipient_inbox as inbox
    inbox_root = _inbox_root(root)
    if inbox_root not in cache:
        cache[inbox_root] = inbox.read_run_states(inbox_root)
    payload = cache[inbox_root]
    runs = payload.get("runs") if isinstance(payload, dict) else None
    run = runs.get(match.group("run_id")) if isinstance(runs, dict) else None
    if not isinstance(run, dict):
        return None
    generated = payload.get("generated_at")
    if not isinstance(generated, (int, float)) or isinstance(generated, bool):
        return None
    provenance = record.get("timestamp_provenance")
    materialized = _utc_epoch(provenance.get("record_materialized_at_utc")
                              if isinstance(provenance, dict) else None)
    if materialized is not None and float(generated) < materialized:
        return None
    if not isinstance(run.get("status"), str) or not run["status"]:
        return None
    return run


def _refreshed_notice_text(root: Path, record: dict, cache: dict) -> str | None:
    """Rewrite only ``status=…; exit=…`` for this render; never the record."""
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    text = receipt.get("text")
    if not isinstance(text, str):
        return None
    run = _experiment_run_state(root, record, cache)
    # Only the one `status=…; exit=…` the producer writes: a catalog name in front of it may
    # hold the same words, and then which one is the run's own cannot be told from the text.
    # The same holds across languages: the key of every language together must appear exactly once.
    found = [(template, pattern) for template, pattern in _STATUS_EXIT_FORMS if pattern.search(text)]
    if run is None or len(found) != 1 or len(found[0][1].findall(text)) != 1:
        return None
    template, pattern = found[0]
    exit_code = run.get("exit_code")
    exit_text = "None" if exit_code is None else str(exit_code)
    return pattern.sub(lambda _match: template.format(status=run["status"], exit=exit_text), text, count=1)


def _notice_text(root: Path, record: dict, cache: dict | None = None) -> str:
    """The bounded notice line, with the runner's newer public state if any."""
    from session_notice import render_text
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    if "answer_binding" in receipt:
        from session_notice import QUESTION_KEY, consumer_text
        return record.get(QUESTION_KEY, "") + consumer_text(receipt)
    original = render_text(receipt)
    refreshed = _refreshed_notice_text(root, record, {} if cache is None else cache)
    if refreshed is None or refreshed == receipt.get("text"):
        return original
    return f"{receipt.get('subject', '')}: {refreshed} (required_action={receipt.get('required_action', '')})"


def _render_context(batches: list[tuple[Path, list[dict]]]) -> str:
    """Render delivery text after the claims under one registry observation.

    Rendering is not an authority decision; the followups are projections of
    the same post-claim state, so they share one pass scope instead of opening
    one full registry read each.
    """
    from dispatch_registry_cache import registry_read_scope

    with registry_read_scope():
        return delivery_context(batches)


def _notice_run(record: dict) -> tuple[str, str]:
    """`(run id, short name)` for a routine line: the run id from a compute run's notice or the
    notice key, and the catalog name a compute run's notice leads with (else the run id)."""
    run = _compute_run_notice(record)
    if run:
        return run["run_id"], run["name"] or run["run_id"]
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    parts = str(receipt.get("key") or "").split(":")
    if len(parts) > 2 and parts[0] in {"experiment", "compute-run"} and parts[1]:
        return parts[1], parts[1]
    name = str(receipt.get("subject") or "notice")
    return str(record.get("delivery_id") or name), name


def _ends_run(record: dict) -> bool:
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    key = str(receipt.get("key") or "")
    return _EXPERIMENT_FINAL_KEY_RE.match(key) is not None or key.startswith("compute-run:")


def _overtaken(records) -> set[int]:
    """The notices, by `id`, that tell of a run on its way when its end came with them: "it has been running for two
    hours" above "it ended" would tell the person the opposite of the text. No other notice stands in for one."""
    ended = {_notice_run(record)[0] for record in records if _ends_run(record)}
    return {id(record) for record in records if not _ends_run(record) and _notice_run(record)[0] in ended}


def _event(record: dict) -> str:
    """What a run's notice tells of, whichever part of it this is: its key less the part and the recipient."""
    key = str((record.get("receipt") or {}).get("key") or record.get("delivery_id") or id(record))
    return key.rsplit(":", 3)[0] if key.startswith("experiment:") else key


ROUTINE_NAMES_SHOWN = 3
# The same experiment attention posted again at a periodic checkpoint (`resource_progress`).
_ATTENTION_CHECKPOINT_KEY_RE = re.compile(r"^experiment:[^:]+:attention-checkpoint:")


def delivery_header_forms() -> tuple[str, ...]:
    """Every language's block header and overflow pointer, for a reader of sent text."""
    return tuple(form for key, english in (
        ("notice.header.gate", GATE_DELIVERY_HEADER), ("notice.header.notice", NOTICE_DELIVERY_HEADER),
        ("notice.header.completion", COMPLETION_DELIVERY_HEADER), ("notice.header.overflow", OVERFLOW_HEADER))
        for form in notice_text.forms(key, english))


def _notice_layout(notice_records: list[tuple[Path, dict]], lang: str | None = None) -> dict:
    """Where each notice goes in a delivery: `(0, …)` needs attention and is shown first,
    `(1, …)` keeps its own line, `(2, position)` is folded into the one routine line.

    Routine notices (an experiment's normal checkpoint or end, a compute run's exit 0) fold
    when there are two or more, or when one is quiet (a short or metric-less normal end, a
    metric-less checkpoint): a quiet notice never gets a line of its own. A single routine
    notice that carries a value keeps its own line, as before.

    A run's failure or attention in the same delivery outranks its routine notices, whatever
    order they arrived in: a failed end outranks every routine notice of that run, and an
    attention (new, changed or re-posted) outranks its normal checkpoints. Such a routine
    notice is not counted or named on the routine line; its receipt marker rides under that
    run's first attention entry (`attached`). Only a normal end after an attention still
    counts: an end is the run's last word.
    """
    import session_notice
    kinds = {id(record): session_notice.classify(record.get("receipt"))
             for _root, record in notice_records}
    run_of = {id(record): _notice_run(record)[0] for _root, record in notice_records}

    def key_of(record):
        receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
        return str(receipt.get("key") or "")

    def flags(record):
        return (kinds[id(record)] == session_notice.ATTENTION
                or _ATTENTION_CHECKPOINT_KEY_RE.match(key_of(record)) is not None)

    failed = {run_of[id(record)] for _root, record in notice_records
              if kinds[id(record)] == session_notice.ATTENTION and _ends_run(record)}
    flagged = {run_of[id(record)] for _root, record in notice_records if flags(record)}
    routine, held = [], []
    for root, record in notice_records:
        if kinds[id(record)] != session_notice.ROUTINE:
            continue
        run = run_of[id(record)]
        outranked = run in failed or (run in flagged and not _ends_run(record))
        (held if outranked else routine).append((root, record))
    fold = len(routine) >= 2 or any(session_notice.is_quiet(record.get("receipt"))
                                    for _root, record in routine)

    def order(pair):
        run_id, name = _notice_run(pair[1])
        # A catalog name first (it says what the run is), then bare run ids.
        return (name == run_id, name, run_id, str(pair[1].get("delivery_id", "")))

    folded = sorted(routine, key=order) if fold else []
    held_ids = {id(record) for _root, record in held}
    places: dict[int, tuple] = {}
    for position, (_root, record) in enumerate(folded):
        places[id(record)] = (2, position)
    for _root, record in notice_records:
        if id(record) in places or id(record) in held_ids:
            continue
        receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
        places[id(record)] = (0 if kinds[id(record)] == session_notice.ATTENTION else 1,
                              str(receipt.get("text", "")),
                              str(record.get("delivery_id", "")))
    # The person's answers take the places answers hold, in the order they were given, as the
    # courier picked them (`session_notice.in_answered_order`); every other place stays.
    answers = sorted((record for _root, record in notice_records
                      if isinstance(record.get("receipt"), dict) and "answer_binding" in record["receipt"]),
                     key=lambda record: places[id(record)])
    for place, record in zip([places[id(record)] for record in answers],
                             session_notice.in_answered_order(answers)):
        places[id(record)] = place
    attached: dict[int, list[tuple[Path, dict]]] = {}
    for root, record in held:
        host = min((other for _other_root, other in notice_records
                    if flags(other) and run_of[id(other)] == run_of[id(record)]),
                   key=lambda other: places[id(other)])
        places[id(record)] = (*places[id(host)], 1, str(record.get("delivery_id", "")))
        attached.setdefault(id(host), []).append((root, record))
    for members in attached.values():
        members.sort(key=lambda pair: places[id(pair[1])])
    line = ""
    if folded:
        ended, checkpoints, quiet, runs = set(), set(), set(), set()
        names: list[str] = []
        for _root, record in folded:
            receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
            run_id, name = _notice_run(record)
            key = str(receipt.get("key") or "")
            (checkpoints if session_notice.EXPERIMENT_CHECKPOINT_KEY.match(key) else ended).add(run_id)
            runs.add(run_id)
            if session_notice.is_quiet(receipt):
                quiet.add(run_id)
            if name not in names:
                names.append(name)
        checkpoints -= ended  # a run that also ended is counted once, as ended
        lang = lang or notice_text.language()

        def words(key, english, **fields):
            return notice_text.text(key, english, lang, **fields)

        counts = []
        if ended:
            counts.append(words("notice.routine.ended", "{count} ended normally", count=len(ended)))
        if checkpoints:
            counts.append(words("notice.routine.running", "{count} still running normally",
                                count=len(checkpoints)))
        shown = ", ".join(names[:ROUTINE_NAMES_SHOWN])
        more = len(names) - ROUTINE_NAMES_SHOWN
        line = words(
            "notice.routine.line", "Routine, nothing to do ({runs}): {counts}{quiet} -- {shown}{more}",
            runs=(words("notice.routine.run", "{count} run", count=1) if len(runs) == 1
                  else words("notice.routine.runs", "{count} runs", count=len(runs))),
            counts=", ".join(counts),
            quiet=(words("notice.routine.quiet", " ({count} short or without metrics)", count=len(quiet))
                   if quiet else ""),
            shown=shown,
            more=words("notice.routine.more", " and {count} more", count=more) if more > 0 else "")
    return {"places": places, "routine": folded, "routine_line": line, "attached": attached}


def delivery_context(batches: list[tuple[Path, list[dict]]], *, first_line: bool = True,
                     lang: str | None = None, **options) -> str:
    """The one text a parent receives for its delivered records, whichever runtime carries it.

    ``batches`` pairs each state root with the records claimed there. Gate notices are
    answered, completions are consumed, so they get separate instructions. Headings are in ``lang``
    (default: the declared language); receipt lines are the same bytes in every language.
    Its first line tells the person what happened (`delivery_first_line`); without ``first_line`` it is
    the text under that line, as releases before it sent the whole. ``options``: an earlier release's
    wording, for a reader of sent text (``COMPLETION_MATCH_VARIANTS``).
    """
    from dispatch_registry_cache import registry_read_scope
    with registry_read_scope():         # the text and its line read the registry once
        text = _delivery_text(batches, lang=lang, **options)
        return _under_its_line(batches, text, lang) if first_line else text


def _delivery_text(batches: list[tuple[Path, list[dict]]], *, include_provider_failure: bool = True,
                   ignore_answer: bool = False, legacy_refusal_tail: bool = False,
                   lang: str | None = None) -> str:

    lang = lang or notice_text.language()
    gate_lines: list[tuple[str, str]] = []
    notice_records: list[tuple[Path, dict]] = []
    lines: list[tuple[str, str]] = []
    followups: list[str] = []
    run_state_cache: dict = {}
    from dispatch_recipient_receipt import receipt_marker

    def bound_text(root, record):
        text = _bounded_receipt_text(record, lang)
        storage_key = record.get(STORAGE_KEY)
        if not isinstance(storage_key, str) or not storage_key:
            return text
        try:
            return text + "\n" + receipt_marker(record, storage_key)
        except (KeyError, TypeError, ValueError, pending_delivery.PendingDeliveryError):
            return text

    def bound_notice_text(root, record):
        text = _notice_text(root, _without_headline(record), run_state_cache) + _supervised_line(record, lang)
        storage_key = record.get(STORAGE_KEY)
        if not isinstance(storage_key, str) or not storage_key:
            return text
        try:
            return text + "\n" + receipt_marker(record, storage_key)
        except (KeyError, TypeError, ValueError, pending_delivery.PendingDeliveryError):
            return text

    for root, records in batches:
        for record in records:
            if is_human_gate_record(record):
                gate_lines.append((str(record.get("delivery_id", "")), bound_text(root, record)))
                continue
            if (record.get("receipt") or {}).get("kind") == "notice":
                notice_records.append((root, record))
                continue
            text = bound_text(root, record)
            lines.append((str(record.get("delivery_id", "")), text))
            follow = _followup(root, record, include_provider_failure=include_provider_failure,
                               ignore_answer=ignore_answer, legacy_refusal_tail=legacy_refusal_tail,
                               lang=lang)
            if follow and follow not in followups:
                followups.append(follow)
    blocks: list[str] = []
    if gate_lines:
        blocks.append(notice_text.text("notice.header.gate", GATE_DELIVERY_HEADER, lang) + "\n" + "\n".join(
            f"- {line}" for _delivery_id, line in sorted(gate_lines)))
    if notice_records:
        layout = _notice_layout(notice_records, lang)
        attention: list[tuple[tuple, str]] = []
        individual: list[tuple[tuple, str]] = []
        held = {id(record) for members in layout["attached"].values() for _root, record in members}
        for root, record in notice_records:
            place = layout["places"][id(record)]
            if place[0] == 2 or id(record) in held:
                continue
            text = bound_notice_text(root, record)
            # A routine notice this run's failure or attention outranks: its receipt only.
            for other_root, other in layout["attached"].get(id(record), ()):
                text += "".join("\n" + line for line in bound_notice_text(other_root, other).splitlines()
                                if line.startswith("HEARTING_RECEIPT_V1 "))
            (attention if place[0] == 0 else individual).append((place, text))
        notice_lines: list[str] = []
        if attention:
            notice_lines.append(notice_text.text(
                "notice.needs_attention", "Needs attention ({count}), shown first:", lang, count=len(attention)))
            notice_lines.extend(f"- {line}" for _key, line in sorted(attention))
            if individual or layout["routine"]:
                notice_lines.append(notice_text.text("notice.other", "Other notices:", lang))
        notice_lines.extend(f"- {line}" for _key, line in sorted(individual))
        if layout["routine"]:
            markers = []
            for root, record in layout["routine"]:
                text = bound_notice_text(root, record)
                markers.extend(line for line in text.splitlines()
                               if line.startswith("HEARTING_RECEIPT_V1 "))
            # Whose they were, once per ended session, under the one line they share.
            whose = dict.fromkeys(_supervised_line(record, lang) for _root, record in layout["routine"])
            notice_lines.append("- " + layout["routine_line"] + "".join(whose)
                                + "".join("\n" + marker for marker in markers))
        # What the person in front of the window reads first: what happened, before what the agent is told of it.
        # The newest of what needs a look, else the newest; never a run that goes well where the one that needs
        # the look has no line of its own.
        silent = held | _overtaken([record for _root, record in notice_records])
        told = [(layout["places"].get(id(record), (3,))[0], record) for _root, record in notice_records
                if id(record) not in silent]
        runs = {_notice_run(record)[0] for _rank, record in told}
        to_look = {_notice_run(record)[0] for rank, record in told if rank == 0}
        rank, _newest, first = min(((rank, -(record.get("created_at_ns") or 0), _headline(record))
                                    for rank, record in told if _headline(record)), default=(0, 0, ""))
        if rank and to_look:
            first = ""
        if first and len(runs) > 1:
            first = notice_text.text(
                "notice.headline.batch", "Hearting notices — {count}, {attention} to look at: {headline}", lang,
                count=len(runs), attention=len(to_look), headline=_headline_words(first))
        if notice_lines:
            blocks.append((first + "\n" if first else "")
                          + notice_text.text("notice.header.notice", NOTICE_DELIVERY_HEADER, lang)
                          + "\n" + "\n".join(notice_lines))
    if lines:
        blocks.append(notice_text.text("notice.header.completion", COMPLETION_DELIVERY_HEADER, lang)
                      + "\n" + "\n".join(
            f"- {line}" for _delivery_id, line in sorted(lines))
                      + "".join("\n" + follow for follow in followups))
    return "\n\n".join(blocks)


def _under_its_line(batches, text: str, lang: str | None = None) -> str:
    """``text`` of these records under the line that says what happened."""
    import delivery_first_line
    return notice_text.with_first_line(delivery_first_line.first_line(batches, text, lang), text)


def _headline(record: dict) -> str:
    """A run notice's first line (`session_notice.HEADLINE`), as its producer worded it; "" for any other."""
    value = (record.get("receipt") or {}).get("headline")
    return value if isinstance(value, str) else ""


def _headline_words(headline: str) -> str:
    """The same line less the opening it is known by, for a line that says elsewhere whose it is."""
    return next((headline[len(opening):] for opening in notice_text.forms("notice.headline.opening", "Hearting notice — ")
                 if headline.startswith(opening)), headline)


def _without_headline(record: dict) -> dict:
    return {**record, "receipt": {key: value for key, value in record["receipt"].items() if key != "headline"}} \
        if _headline(record) else record


MOVED_TEXT_CHARS = 12_000       # it is kept on the runner's duty, whose record has its own limit


def moved_delivery_text(root: Path, record: dict, server: str, *, lang: str | None = None) -> str:
    """:func:`delivery_context` of one record for a window that went on to another server; ``server`` is this one,
    where the work is. It names no command that works only here, and says so last."""
    from dispatch_recipient_receipt import receipt_marker
    from dispatch_supervision import CONTINUED_KEY

    lang = lang or notice_text.language()
    receipt, rest = record["receipt"], ""
    if is_completion_record(record):
        from dispatch_completion_join import moved_followup_text
        head = notice_text.text("notice.header.completion", COMPLETION_DELIVERY_HEADER, lang)
        rest = moved_followup_text(receipt, jobs=str(record_jobs(root, record) or ""), lang=lang)
    else:
        head = notice_text.text("notice.header.notice", NOTICE_DELIVERY_HEADER, lang)
    if receipt.get("kind") == "supervision":
        of = {"attempt": receipt["owner_attempt_id"], "server": server, "reason": receipt["reason"]}
        line = (notice_text.text("notice.moved.goes_on", "{attempt} stopped on {server} ({reason}) and goes on by itself.",
                                 lang, **of) if record.get(CONTINUED_KEY) else
                notice_text.text("notice.moved.attention", "{attempt} needs a look on {server}: {reason}.", lang, **of))
    else:
        line = _bounded_receipt_text({**_without_headline(record), "attempts": 1}, lang)
    if is_human_gate_record(record):
        rest = notice_text.text(
            "notice.moved.gate", "It waits for the person's answer on {server}: in the panel or Fleet there, "
            "or with `hearting run questions`.", lang, server=server)
    if len(rest) > MOVED_TEXT_CHARS:
        rest = rest[:MOVED_TEXT_CHARS] + " …"
    where = notice_text.text(
        "notice.moved.where", "This work is on {server}, which this window has left: commands that name it work only "
        "there. Give what is left to fix or to do as new work.", lang, server=server)
    text = "\n".join(filter(None, [head, "- " + line, receipt_marker(record, record[STORAGE_KEY]), rest, where]))
    return _under_its_line([(root, [record])], text, lang)


def split_carried(batches: list[tuple[Path, list[dict]]], text: str) -> tuple[list, set[int], str]:
    """Split claimed batches against ``text``, the input that opened this turn.

    A record whose exact receipt line ``text`` carries, as a Hearting delivery, is already in front
    of the model. Returns ``(fresh, carried, missing)``: the batches still to render, ``id()`` of each
    carried record, and the block heading and follow-up lines of the carried ones that ``text``
    lacks. A carried record's own line, summary and receipt marker are never among them.
    """
    from dispatch_recipient_receipt import delivered_in
    from dispatch_registry_cache import registry_read_scope

    have, lang = set(text.splitlines()), notice_text.language()
    fresh: list[tuple[Path, list[dict]]] = []
    carried: set[int] = set()
    said: list[str] = []
    with registry_read_scope():
        for root, records in batches:
            rest = []
            for record in records:
                try:
                    held = bool(delivered_in([text], record, record.get(STORAGE_KEY)))
                except (KeyError, TypeError, ValueError, pending_delivery.PendingDeliveryError):
                    held = False
                if not held:
                    rest.append(record)
                    continue
                carried.add(id(record))
                if is_human_gate_record(record):
                    said.append(notice_text.text("notice.header.gate", GATE_DELIVERY_HEADER, lang))
                elif (record.get("receipt") or {}).get("kind") == "notice":
                    said += [notice_text.text("notice.header.notice", NOTICE_DELIVERY_HEADER, lang),
                             _supervised_line(record, lang)]
                else:
                    said += [notice_text.text("notice.header.completion", COMPLETION_DELIVERY_HEADER, lang),
                             _supervised_line(record, lang), _followup(root, record, lang=lang)]
            if rest:
                fresh.append((root, rest))
    missing = dict.fromkeys(line for part in said for line in part.splitlines()
                            if line.strip() and line not in have)
    return fresh, carried, "\n".join(missing)


def _answer_line(body: str, t) -> str:
    """One answer as one short line: its first line, cut, and how many lines were left out."""
    lines = [line.strip() for line in str(body).splitlines() if line.strip()]
    first = lines[0] if lines else ""
    first = first if len(first) <= 120 else first[:119].rstrip() + "…"
    return first + (t("delivery_line.more_lines", count=len(lines) - 1) if len(lines) > 1 else "")


SECRET_ANSWER_LINE = "•••"  # the panel's own one-line form of a secret value (questions.py)


def _answered_question_info(binding):
    """``(secret, head)`` for the question this answer belongs to, from its recorded signal.

    ``head`` is that question's short first text for the window line's parenthesis, cut at a
    fixed width; it is ``None`` exactly when the answer is hidden (secret or not plainly
    readable as ordinary), so a doubtful question never shows its text either."""
    try:
        import human_wait_state as waits
        path = waits._signal_path(binding)
        signal = waits._read(path) if path is not None else None
        if (not signal or signal.get("id") != binding.get("request_id")
                or signal.get("harness") != binding.get("harness")
                or signal.get("session_id") != binding.get("session_id")):
            return True, None
        first = signal["detail"]["questions"][0]
        if first.get("is_secret") is not False:
            return True, None
        text = " ".join(str(first.get("question") or (signal.get("detail") or {}).get("title") or "").split())
        return False, (text[:24].rstrip() + "…" if len(text) > 24 else text) or None
    except Exception:  # noqa: BLE001 -- not readable: hide
        return True, None


def _answered_question_secret(binding) -> bool:
    """Whether the question this answer belongs to was asked as a secret one.

    Read from the question's own recorded signal (its ``is_secret``, the same field the panel line
    and the answer record follow). Anything not plainly ``False`` (the signal gone, unreadable, of
    another request, or without the field) counts as secret: a doubtful answer is hidden."""
    return _answered_question_info(binding)[0]


def answered_line(binding, t) -> str:
    """The window's line for an answer; a secret question's answer never reaches it."""
    import human_wait_state as waits
    if _answered_question_secret(binding):
        return t("delivery_line.answered", answer=SECRET_ANSWER_LINE)
    shown, question_head = _answer_line(waits.message_answer_body(binding), t), _answered_question_info(binding)[1]
    return t("delivery_line.answered", answer=f"{shown} ({question_head})" if question_head else shown)


def delivery_holds_secret_answer(batches: list[tuple[Path, list[dict]]]) -> bool:
    """Whether the delivery carries the answer to a question asked as a secret one (or one whose
    secrecy cannot be read: :func:`_answered_question_secret` hides a doubtful one). Its body then
    reaches the person's window only as the sealed ``•••`` line; a delivery that gets no such line
    shows the window a pointer to its private copy instead (peer-message ``private_body``)."""
    for _root, records in batches:
        for record in records:
            receipt = record.get("receipt") if isinstance(record, dict) else None
            if (isinstance(receipt, dict) and "answer_binding" in receipt
                    and _answered_question_secret(receipt["answer_binding"])):
                return True
    return False


def delivery_display_text(batches: list[tuple[Path, list[dict]]]) -> str | None:
    """What the person's window shows for the delivery ``delivery_context(batches)`` renders.

    One ``↳`` line per record (equal lines of different records: one line ending `` ×N``): a
    question answer (``↳ 질문에 답함: <답>``) or a finished runtime-v1 work (``↳ 작업 끝: <작업> — <결과> (<걸린 시간>)``, every word read back from
    the work's own completion summary). The agent still receives ``delivery_context``'s whole
    text beside it. ``None`` when any record has no such short form (a human gate, a
    supervision or run notice, a completion without a summary): the whole delivery then goes
    out in its full form, so nothing the person has to decide is shortened away.
    A run notice that says what happened in one line (`_headline`) shows that line, for every part of it; one its
    run's end overtook shows none."""
    try:
        import work_intent
        from dispatch_registry_cache import registry_read_scope
        t = work_intent.ui_translator()
        answers: list[tuple[tuple, str]] = []
        works: list[tuple[tuple, str]] = []
        notices = [record for _root, records in batches for record in records
                   if (record.get("receipt") or {}).get("kind") == "notice" and "answer_binding" not in record["receipt"]]
        overtaken, told = _overtaken(notices), {_event(record) for record in notices if _headline(record)}
        with registry_read_scope():
            for root, records in batches:
                for record in records:
                    delivery_id = record.get("delivery_id")
                    # A record with no delivery id cannot be told from another: never merge it.
                    ident = (str(root), str(delivery_id) if delivery_id not in (None, "")
                             else f"no-delivery-id-{len(answers) + len(works)}-{id(record)}")
                    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
                    if is_human_gate_record(record) or receipt.get("kind") == "supervision":
                        return None
                    if receipt.get("kind") == "notice":
                        if "answer_binding" not in receipt:
                            if id(record) in overtaken:
                                continue
                            if _headline(record):
                                works.append((ident, "↳ " + _headline_words(_headline(record))))
                            elif _event(record) not in told:
                                return None
                            continue
                        answers.append((ident, answered_line(receipt["answer_binding"], t)))
                        continue
                    lines = [work_intent.completion_line(summary, t)
                             for summary in work_intent.split_completion_summaries(_followup(root, record))]
                    if not lines or any(line is None for line in lines):
                        return None
                    works.extend((ident, line) for line in lines)
        # The same record listed twice is one line; different records with the same line (two
        # questions both answered "네") stay visible as `<line> ×N`, so the person sees every one.
        owners: dict[str, list[tuple]] = {}
        for ident, line in answers + works:
            if ident not in owners.setdefault(line, []):
                owners[line].append(ident)
        shown = [line + (f" ×{len(idents)}" if len(idents) > 1 else "") for line, idents in owners.items()]
        return "\n".join(shown) if 0 < len(shown) <= 12 else None
    except Exception:  # noqa: BLE001 -- a delivery with no short form is sent in full
        return None


# Native inline limit on one hook context string, measured 2026-11-10 (PG-47).
# Claude Code (hooks reference, "JSON output"): additionalContext is capped at
# 10,000 characters; past it the text goes to a file and Claude sees the path
# and a 2,000-character preview, and is not asked to read the file (a burst of
# 20 notices: 15.2 KB, 18 never seen). Codex (codex-rs/hooks/src/output_spill.rs
# DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT = 2_500 approximate tokens of 4 bytes): past
# it the middle is elided and saved to a file (the same burst: 3,894 tokens,
# 7 never seen). Each budget keeps a small margin under its limit.
CLAUDE_CONTEXT_CHARS = 9_500
CODEX_CONTEXT_BYTES = 9_600
OVERFLOW_DIRNAME = "delivery-text"
OVERFLOW_HEADER = ("Hearting delivery too large to show inline. Its full text is in the file "
                   "below; read that file now before acting on this delivery.")


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _render_keys(batches) -> dict[int, tuple]:
    """Each record's place in the text :func:`delivery_context` renders for ``batches``.

    The same order the renderer uses: gates by delivery id, then notices (attention
    first, then the others by receipt text and delivery id, then the one routine
    line), then completions by delivery id. Keyed by ``id(record)``.
    """
    keys: dict[int, tuple] = {}
    notice_records: list[tuple[Path, dict]] = []
    for root, records in batches:
        for record in records:
            delivery_id = str(record.get("delivery_id", ""))
            receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
            if is_human_gate_record(record):
                keys[id(record)] = (0, delivery_id)
            elif receipt.get("kind") == "notice":
                notice_records.append((root, record))
            else:
                keys[id(record)] = (2, delivery_id)
    layout = _notice_layout(notice_records)
    for _root, record in notice_records:
        keys[id(record)] = (1, *layout["places"][id(record)])
    return keys


def _units(batches) -> list[tuple[Path, list[dict]]]:
    """Split claimed batches into the units that are rendered and ACKed together.

    Members of one sealed batch share their group claim owner, so a unit never
    splits a batch; every other record is its own unit. Units come in the order
    the whole text renders them (:func:`_render_keys`, a unit at its first
    member), so a split delivers the same sequence as one whole rendering.
    """
    units: list[tuple[Path, list[dict]]] = []
    index: dict[tuple, int] = {}
    for root, records in batches:
        for record in records:
            owner = record.get("claim_owner")
            key = ((str(root), str(owner)) if isinstance(owner, str) and owner
                   else (str(root), "delivery", str(record.get("delivery_id"))))
            if key in index:
                units[index[key]][1].append(record)
            else:
                index[key] = len(units)
                units.append((root, [record]))
    try:
        keys = _render_keys(batches)
        units.sort(key=lambda unit: min(keys[id(record)] for record in unit[1]))
    except (KeyError, TypeError, ValueError):  # an unorderable record keeps arrival order
        pass
    return units


def _batches(units) -> list[tuple[Path, list[dict]]]:
    merged: list[tuple[Path, list[dict]]] = []
    for root, records in units:
        if merged and merged[-1][0] == root:
            merged[-1][1].extend(records)
        else:
            merged.append((root, list(records)))
    return merged


def overflow_pointer(text: str, root: Path, max_size: int, *, measure=len,
                     keep_last_lines: int = 0) -> str:
    """A text over the inline limit as a head excerpt plus the path of its whole copy.

    The first line and the receipt markers stay inline, so the recipient still sees what it is
    consuming; the body it cannot see inline is one ``Read`` away instead of
    silently cut by the runtime. Without a writable copy the whole text is
    returned unchanged (the runtime's own spill is then the only fallback).
    """
    try:
        directory = Path(root) / OVERFLOW_DIRNAME
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / (hashlib.sha256(text.encode("utf-8")).hexdigest()[:32] + ".txt")
        if not path.exists():
            temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
            temporary.write_text(text, encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
    except OSError:
        return text
    lines = text.splitlines()
    markers = [line for line in lines if line.startswith("HEARTING_RECEIPT_V1 ")]
    if keep_last_lines > 0:
        markers.extend(line for line in lines[-keep_last_lines:] if line not in markers)
    tail = f"\n[... {len(text)} characters in all; full text: {path}]\n" + "\n".join(markers)
    body = notice_text.under_first_line(text)
    header = text[:len(text) - len(body)] + notice_text.text("notice.header.overflow", OVERFLOW_HEADER)
    head_budget = max(0, max_size - measure(header + "\n") - measure(tail))
    head = body[:head_budget]
    while head and measure(head) > head_budget:
        head = head[:max(0, len(head) - max(1, (measure(head) - head_budget) // 3 + 1))]
    return header + "\n" + head + tail


def fit(batches, render, max_size: int, *, measure=len):
    """Choose the leading units whose full rendering fits ``max_size``.

    Returns ``(text, chosen_batches, rest_batches)``. The text is never cut:
    only what it contains whole is ACKed, and the rest stays pending for the
    next boundary. The first unit is always chosen so a single large receipt
    still moves; :func:`fit_inline` handles that unit for a hard native limit.
    The first line of a delivery takes no record's room: it goes on where it fits.
    """
    units = _units(batches)
    if not units:
        return "", [], []
    lined = render is delivery_context
    if lined:
        render = functools.partial(delivery_context, first_line=False)

    def finished(text, chosen):
        shown = _under_its_line(chosen, text) if lined else text
        return shown if measure(shown) <= max_size or measure(text) > max_size else text

    whole = render(_batches(units))
    if measure(whole) <= max_size or len(units) == 1:
        return finished(whole, _batches(units)), _batches(units), []
    best_n, best_text = 1, render(_batches(units[:1]))
    lo, hi = 2, len(units) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        text = render(_batches(units[:mid]))
        if measure(text) <= max_size:
            best_n, best_text, lo = mid, text, mid + 1
        else:
            hi = mid - 1
    chosen = _batches(units[:best_n])
    return finished(best_text, chosen), chosen, _batches(units[best_n:])


def fit_inline(batches, max_size: int, *, measure=len, render=None):
    """``fit`` for a native hook context with a hard inline limit.

    Same choice as :func:`fit`; a first unit that alone is over the limit is
    shown as :func:`overflow_pointer` so nothing is ACKed while cut. When that
    whole copy cannot be saved, or the pointer text is still over the limit,
    the unit is not returned for ACK: it goes to ``rest`` (pending) and the
    units after it are fitted in its place.
    """
    render = render or delivery_context
    text, chosen, rest = fit(batches, render, max_size, measure=measure)
    if not text or measure(text) <= max_size or not chosen:
        return text, chosen, rest
    root = chosen[0][0]
    pointer = overflow_pointer(text, root, max_size, measure=measure)
    if pointer != text and measure(pointer) <= max_size:
        return pointer, chosen, rest
    units = _units(chosen + rest)
    if len(units) < 2:
        return "", [], _batches(units)
    text, chosen, rest = fit_inline(_batches(units[1:]), max_size, measure=measure,
                                    render=render)
    return text, chosen, _batches(units[:1]) + rest


def release_claims(session_id: str, batches, recipient_kind: str, *, reason: str) -> None:
    """Return this process's own sweep claims on records it did not ACK.

    A tool boundary comes far more often than a prompt, so a boundary carrier
    hands back at once what it claimed but will not ACK (or did not fit whole)
    instead of holding other carriers off for the claim lease. A distinct
    reason per release keeps the courier retry delay at its base, so the next
    boundary claims them again at once.
    """
    owner_prefix = f"session-sweep:{recipient_kind}:{os.getpid()}:"
    for root, records in batches:
        for record in records:
            delivery_id = record.get("delivery_id")
            storage = record.get(STORAGE_KEY) or session_id
            if not isinstance(delivery_id, str) or not delivery_id:
                continue
            try:
                fresh = pending_delivery.read(root, storage, delivery_id)
                owner = (fresh or {}).get("claim_owner")
                if (fresh is None or fresh.get("state") != "claimed"
                        or not isinstance(owner, str) or not owner.startswith(owner_prefix)):
                    continue
                pending_delivery.release_claim(
                    root, storage, delivery_id, claim_owner=owner,
                    failure_reason=f"{reason}:{time.time_ns()}",
                    expected_identity=pending_delivery.received_ack_identity(
                        fresh, storage, delivery_id))
            except Exception:  # noqa: BLE001 - an unreleased claim only waits for its lease
                continue


# The send source a Claude Stop `block` reason leaves on each record it showed.
CLAUDE_STOP_SEND_SOURCE = "claude-stop-block"
# The send source a tool hook's context leaves; a prompt hook's is ``PROMPT_SEND_SOURCE``.
TOOL_SEND_SOURCE = "tool-context-rendered"
# A handed-back record is claimable again after the courier retry base delay.
STOP_RELEASE_SETTLE_SECONDS = pending_delivery.COURIER_RETRY_BASE_SECONDS


def claude_hook_evidence(payload, session_id: str):
    """This session's native Claude receipts at a hook call, or ``None`` (unknown).

    Reads the transcript the hook payload names, checked by the file itself and
    not by recomputing its place from the session's current folder; nothing else
    (a later call, a tool run, another hook's block) counts as a receipt.
    """
    if not isinstance(payload, dict):
        return None
    transcript_path = payload.get("transcript_path", payload.get("transcriptPath"))
    if not isinstance(transcript_path, str):
        return None
    from dispatch_recipient_receipt import claude_transcript_evidence
    evidence = claude_transcript_evidence(
        transcript_path=transcript_path, session_id=session_id,
        runtime_home=os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"))
    if evidence and payload.get("hook_event_name") == "Stop" and payload.get("last_assistant_message"):
        # The turn ended on this reply, which the transcript may not hold yet; a turn an API error ends runs no Stop.
        evidence = {**evidence, "bindings": sorted({*evidence["bindings"], *evidence["unanswered"]}), "unanswered": []}
    return evidence


def claude_receipt_observer(payload, session_id: str):
    """A ``sweep_deliver`` receipt observer for one Claude hook call, or ``None``.

    Re-reads the transcript only when it changed (size and mtime). On a prompt that
    is itself a delivery (a Stop-hook notification's turn, a copy the shell typed), that
    prompt's receipts count too: the model is about to read it with this hook's context.
    """
    if not isinstance(payload, dict):
        return None
    transcript_path = payload.get("transcript_path", payload.get("transcriptPath"))
    if not isinstance(transcript_path, str):
        return None
    from dispatch_recipient_receipt import claude_prompt_bindings
    prompt = claude_prompt_bindings(payload.get("prompt"), session_id)
    cache = {"signature": object(), "evidence": None}

    def observe(_root=None, _storage=None, _record=None):
        try:
            info = Path(transcript_path).stat()
            signature = (info.st_size, info.st_mtime_ns)
        except OSError:
            signature = None
        if signature != cache["signature"]:
            try:
                evidence = claude_hook_evidence(payload, session_id)
            except (OSError, RuntimeError, TypeError, ValueError):
                evidence = None
            if prompt and isinstance(evidence, dict):
                evidence = {**evidence, "unanswered": sorted({*evidence["unanswered"], *prompt})}
            cache.update(signature=signature, evidence=evidence)
        return cache["evidence"]

    return observe


def hold_stop_sends(session_id: str, batches, recipient_kind: str, *,
                    source: str = CLAUDE_STOP_SEND_SOURCE) -> None:
    """Keep what a flushed Stop `block` reason, or a prompt or tool hook's context, showed open until it is taken.

    Claude Code may override a block and end the turn (its consecutive-Stop
    cap), and the turn may die before the model replies (a usage limit), so printing
    is not the model reading it. Each shown record
    stays this process's open claim as ``sent-ambiguous`` with ``source`` as its
    send source and the session in its send event; :func:`settle_stop_sends` ACKs it
    once the session's native record holds its receipt and a reply after it, or hands it
    back at a new prompt that finds it in no conversation. A record that cannot be held
    is handed back pending now (shown twice rather than marked unseen received).
    """
    owner_prefix = f"session-sweep:{recipient_kind}:{os.getpid()}:"
    for root, records in batches:
        for record in records:
            delivery_id = record.get("delivery_id")
            storage = record.get(STORAGE_KEY) or session_id
            if not isinstance(delivery_id, str) or not delivery_id:
                continue
            try:
                fresh = pending_delivery.read(root, storage, delivery_id)
                owner = (fresh or {}).get("claim_owner")
                if (fresh is None or fresh.get("state") != "claimed"
                        or not isinstance(owner, str) or not owner.startswith(owner_prefix)):
                    continue
                identity = pending_delivery.received_ack_identity(fresh, storage, delivery_id)
                event_id = session_id + ":" + hashlib.sha256((delivery_id + "\0" + owner).encode("utf-8")).hexdigest()[:32]
                pending_delivery.record_send(root, storage, delivery_id, source=source,
                                             event_id=event_id, expected_identity=identity)
                pending_delivery.mark_sent_ambiguous(root, storage, delivery_id, claim_owner=owner,
                                                     expected_identity=identity)
            except Exception:  # noqa: BLE001 - not held: hand it back pending
                release_claims(session_id, [(root, [record])], recipient_kind,
                               reason="claude-stop-hold-failed")


def settle_stop_sends(session_id: str, roots, recipient_kind: str, evidence, *,
                      new_prompt: bool = False, deadline_ns: int | None = None) -> int:
    """Settle the records an earlier Stop `block` or hook context showed; returns how many.

    A record is ACKed only when its exact receipt and a model reply after it are in
    ``evidence``, this session's native Claude record read at this boundary: the model read
    it. One without the reply stays held. A record not found there stays held within the turn and is
    looked for again at the next boundary; at a new prompt (``new_prompt``) it
    is handed back pending so this boundary shows it again. One a prompt's context showed is
    handed back at any boundary once that prompt is known to be dropped; until then it waits there.
    """
    from dispatch_recipient_receipt import PROMPT_SEND_SOURCE, settle_native_receipt
    settled = released = 0
    for root in dict.fromkeys(roots):
        if deadline_ns is not None and time.monotonic_ns() >= deadline_ns:
            break
        if not Path(root).is_dir():
            continue
        try:
            records, _count = addressed_records(Path(root), recipient_kind, session_id,
                                                deadline_ns=deadline_ns)
        except Exception:  # noqa: BLE001 - left for the lease
            continue
        for record in records:
            source = (record.get(pending_delivery.TIMESTAMP_PROVENANCE_FIELD) or {}).get("last_send_source")
            if (record.get("state") != "sent-ambiguous"
                    or source not in {CLAUDE_STOP_SEND_SOURCE, TOOL_SEND_SOURCE, PROMPT_SEND_SOURCE}):
                continue
            storage = record.get(STORAGE_KEY) or session_id
            delivery_id = record["delivery_id"]
            try:
                if settle_native_receipt(root, storage, "claude", session_id, record, evidence,
                                         acked_by=f"native-receipt:claude:{session_id}")["received"]:
                    settled += 1
                elif new_prompt or source == PROMPT_SEND_SOURCE and evidence is not None:
                    pending_delivery.release_claim(
                        root, storage, delivery_id, claim_owner=record.get("claim_owner"),
                        failure_reason=f"claude-stop-not-received:{time.time_ns()}",
                        expected_identity=pending_delivery.received_ack_identity(
                            record, storage, delivery_id))
                    released += 1
            except (pending_delivery.PendingDeliveryError, KeyError, OSError):
                continue
    if released:
        # Wait out the retry base delay once so this same boundary shows them.
        time.sleep(STOP_RELEASE_SETTLE_SECONDS)
    return settled + released


def _opencode_expected_message(text: str, identities: list[tuple[str, dict]]) -> dict:
    """Bind an exact rendered OpenCode body to its handed-off identities."""
    from dispatch_recipient_receipt import identity_binding, receipt_marker_for_identity
    lines = set(text.splitlines()) if isinstance(text, str) else set()
    bindings = []
    for delivery_id, identity in identities:
        try:
            marker = receipt_marker_for_identity(delivery_id, identity)
            if marker in lines:
                bindings.append((delivery_id, identity_binding(identity)))
        except (KeyError, TypeError, ValueError):
            continue
    return {"text": text, "bindings": bindings}


def _opencode_native_user_texts(messages, session_id: str) -> list[str]:
    """Read only the native same-session user bodies used for candidate selection."""
    if not isinstance(messages, list):
        return []
    texts = []
    for row in messages:
        if not isinstance(row, dict):
            continue
        info = row.get("info")
        if (not isinstance(info, dict) or info.get("sessionID") != session_id
                or info.get("role") != "user"):
            continue
        message = row.get("message")
        content = (message.get("content") if isinstance(message, dict)
                   else row.get("parts"))
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(item["text"] for item in content
                              if isinstance(item, dict)
                              and item.get("type") in {"text", "input_text"}
                              and isinstance(item.get("text"), str))
        else:
            text = ""
        if text:
            texts.append(text)
    return texts


def _opencode_historical_attempts(native_text: str, record: dict) -> int | None:
    """Read a displayed historical claim count only when it could belong to this record."""
    if (record.get("receipt") or {}).get("kind") in {"supervision", "human-gate", "notice"}:
        return record.get("attempts")
    delivery_id = record.get("delivery_id")
    display = _bounded_receipt_text(record).split()
    if (not isinstance(delivery_id, str) or len(display) < 4
            or display[0] != f"delivery_id={delivery_id}"
            or not display[1].startswith("route_id=")
            or not display[2].startswith("route_node=")
            or not display[3].startswith("attempts=")):
        return record.get("attempts")

    lines = []
    for line in native_text.splitlines():
        fields = line.split()
        if (len(fields) >= 4 and fields[0] == "-"
                and fields[1] == f"delivery_id={delivery_id}"
                and fields[2].startswith("route_id=")
                and fields[3].startswith("route_node=")):
            lines.append(fields)
    if len(lines) != 1:
        return None
    counts = [field[len("attempts="):] for field in lines[0][4:]
              if field.startswith("attempts=")]
    current = record.get("attempts")
    if (len(counts) != 1 or not counts[0].isascii() or not counts[0].isdigit()
            or type(current) is not int or current < 1
            or record.get("claim_authority") not in pending_delivery.CLAIM_AUTHORITIES):
        return None
    historical = int(counts[0])
    if historical < 1 or historical > current:
        return None
    return historical


def _opencode_prior_delivery_bodies(rendered: str, members: list[tuple[Path, dict]]) -> set[str]:
    """Older shipped variants of the body without provider failure lines."""
    roots, records = map(list, zip(*members))
    from dispatch_completion_join import SHIPPED_RUNTIME_V1_FOLLOWUP_PREFIXES, previous_harvest_wording

    previous = _previous_runtime_v1_completion_body(rendered, roots, records)
    variants = {rendered, previous, _previous_opencode_delivery_body(previous),
                _legacy_opencode_completion_body(rendered, roots, records)}
    variants.update(_replace_runtime_v1_followups(rendered, roots, records, frozen)
        for frozen in (_SHORT_RUNTIME_V1_FOLLOWUP_PREFIXES, _DECISION_RUNTIME_V1_FOLLOWUP_PREFIXES,
                       SHIPPED_RUNTIME_V1_FOLLOWUP_PREFIXES))
    # Everything shipped up to v4.32.4 went out under that release's block headers.
    variants.update(_shipped_headers(text) for text in tuple(variants) if text)
    if any((record.get("receipt") or {}).get("reason") == "workflow-completion-pending"
           for record in records):
        # Recover the previous wording from the same stored diagnosis.
        # Receipt markers alone never authorize an arbitrary native body.
        variants.update(text.replace("The last recorded closure refusal is ", "The latest closure refusal is ")
            .replace("No recorded refusal is available.", "No current refusal record is available.")
            .replace("The last recorded checkpoint is ", "The current checkpoint is ")
            for text in tuple(variants))
    # Each form as the previous release wrote an open-row harvest line (the Codex wrapper path).
    variants.update(previous_harvest_wording(text) for text in tuple(variants) if text)
    return variants


def _opencode_delivery_expectations(roots: list[Path], recipient_kind: str,
                                    session_id: str, messages=None, *, notice_context=None,
                                    deadline_ns: int | None = None) -> list[dict]:
    """Rebuild only batches named by native markers and verify their exact body.

    Markers select candidate records; the rendered body and each current immutable
    identity must still match. This recognizes an older batch after unrelated
    pending records arrive, a member is ACKed, or its displayed claim count advances.
    Historical counts are accepted only within the record's already-claimed range.
    """
    from dispatch_recipient_receipt import OPENCODE_MARKER_LINE_RE, identity_binding, without_answer_text
    from dispatch_seat_handover import record_for_session, storage_recipients
    from peer_read_context import PeerReadContext
    read_context = PeerReadContext()
    from dispatch_notice_state import NoticeReadContext
    notice_context = notice_context or NoticeReadContext()

    by_id: dict[str, list[tuple[Path, dict]]] = {}
    candidate_ids = set()
    native_rows = []
    for text in _opencode_native_user_texts(messages, session_id):
        markers = OPENCODE_MARKER_LINE_RE.findall(text)
        if not markers:
            continue
        native_rows.append((text, markers))
        candidate_ids.update(delivery_id for delivery_id, _digest in markers)

    if not candidate_ids:
        # No marker named a batch: the discovery below would only repeat the
        # claim pass's own enumeration, at full lineage cost, on every tick.
        return []

    for root in roots:
        records, _count = addressed_records(root, recipient_kind, session_id,
                                            read_context=read_context, deadline_ns=deadline_ns)
        for record in (*records, *records.settle_only):
            delivery_id = record.get("delivery_id")
            if delivery_id in candidate_ids:
                by_id.setdefault(delivery_id, []).append((root, record))

    # Open records are already enumerated above. Look up only marker-selected
    # terminal records so an ACKed member can validate the old complete batch.
    harness = _recipient_harness(recipient_kind)
    recipients = storage_recipients(session_id, harness=harness, read_context=read_context,
                                    deadline_ns=deadline_ns)
    for delivery_id in candidate_ids - by_id.keys():
        for root in roots:
            for storage, allowed in recipients:
                try:
                    record = pending_delivery.read(root, storage, delivery_id)
                    if (record is None or record.get("state") != "acked"
                            or (record.get("recipient_kind") != recipient_kind if storage == session_id else
                                not record_for_session(record, allowed, session=session_id, harness=harness,
                                                       storage_key=storage, jobs=record_jobs(root, record),
                                                       read_context=read_context))):
                        continue
                    by_id.setdefault(delivery_id, []).append(
                        (root, {**record, STORAGE_KEY: storage}))
                except (OSError, ValueError, pending_delivery.PendingDeliveryError):
                    continue

    expected, seen = [], set()
    for native_text, markers in native_rows:
        # 11-26: a marker line inside an answer its records carry is the person's words, not a member (one marker
        # line, an ordinary delivery, holds no answer's: no answer is read for it, review 1861).
        if native_text.count("HEARTING_RECEIPT_V1") > 1:
            named = [record for delivery_id, _digest in markers for _root, record in by_id.get(delivery_id, ())]
            markers = OPENCODE_MARKER_LINE_RE.findall(without_answer_text(native_text, named))
        if not markers or len({delivery_id for delivery_id, _digest in markers}) != len(markers):
            continue
        selected, identities, valid = [], [], True
        for delivery_id, digest in markers:
            matches = []
            for root, record in by_id.get(delivery_id, ()):
                storage = record.get(STORAGE_KEY) or session_id
                try:
                    identity = pending_delivery.received_ack_identity(
                        record, storage, delivery_id)
                    if identity_binding(identity) == digest:
                        matches.append((root, record, identity))
                except (KeyError, TypeError, ValueError,
                        pending_delivery.PendingDeliveryError):
                    continue
            if len(matches) != 1:
                valid = False
                break
            root, record, identity = matches[0]
            historical_attempts = _opencode_historical_attempts(native_text, record)
            if historical_attempts is None:
                valid = False
                break
            try:
                rendered_record = carrier_view(
                    root, {**record, "attempts": historical_attempts,
                           **_supervised(record, record.get(STORAGE_KEY) or session_id, record_jobs(root, record),
                                         (harness, session_id))},
                    record.get(STORAGE_KEY) or session_id, identity, notice_context=notice_context)
            except (OSError, ValueError, RuntimeError):
                valid = False
                break
            selected.append((root, rendered_record))
            identities.append((delivery_id, identity))
        if not valid:
            continue
        grouped_selected: dict[Path, list[dict]] = {}
        for root, record in selected:
            grouped_selected.setdefault(root, []).append(record)
        batches = list(grouped_selected.items())
        rendered = delivery_context(batches)
        if not rendered:
            continue
        if native_text != rendered:
            # Before failure kinds were rendered, the same immutable receipt was sent
            # with this exact body. Compare whole messages under the existing bindings.
            from dispatch_completion_join import COMPLETION_MATCH_VARIANTS, with_sent_wordings
            # Every variant in every language it may have been sent in is an exact match
            # candidate, with the text under its first line or, from a release before that line, alone:
            # the conversation holds the whole either way. The prior-delivery derivations are built from the
            # English no-provider-line legacy body: earlier releases sent English only.
            sent = {native_text, notice_text.under_first_line(native_text)}
            exact = (form for language in notice_text.LANGUAGES for options in COMPLETION_MATCH_VARIANTS
                     for form in with_sent_wordings((delivery_context(batches, lang=language, first_line=False, **options),)))
            if not any(form in sent for form in exact) and native_text not in _opencode_prior_delivery_bodies(
                    delivery_context(batches, lang="en", first_line=False, **COMPLETION_MATCH_VARIANTS[1]), selected):
                continue
        candidate = _opencode_expected_message(native_text, identities)
        key = (candidate["text"], tuple(candidate["bindings"]))
        if candidate["bindings"] and key not in seen:
            seen.add(key)
            expected.append(candidate)
    return expected


def ack_delivered(root: Path, session_id: str, records: list[dict], *, acked_by: str) -> int:
    """Ack the records whose bounded receipt was injected; returns the count.

    A record a handover bound to this session is acked under the registered parent it is stored under."""

    acked = 0
    acknowledged: list[dict] = []
    from dispatch_recipient_receipt import PROMPT_SEND_SOURCE
    for record in records:
        try:
            storage = record.get(STORAGE_KEY) or session_id
            delivery_id = record["delivery_id"]
            try:
                event_id = hashlib.sha256((delivery_id + "\0" + acked_by).encode("utf-8")).hexdigest()
                pending_delivery.record_send(root, storage, delivery_id,
                    source=PROMPT_SEND_SOURCE, event_id=event_id)
            except (pending_delivery.PendingDeliveryError, OSError):
                pass  # Timestamp observation is advisory; it never withholds an exact ACK.
            updated = pending_delivery.ack(root, storage, delivery_id, acked_by=acked_by)
            acked += 1
            if (isinstance(updated, dict)
                    and updated.get("recipient_kind") == "codex-native-queue"):
                acknowledged.append({**updated, STORAGE_KEY: storage})
        except (pending_delivery.PendingDeliveryError, KeyError, OSError):
            continue
    if acknowledged and len(acknowledged) == len(records):
        retire_queue_copies(root, session_id, [
            (record.get(STORAGE_KEY) or session_id, record) for record in acknowledged])
    return acked


def retire_queue_copies(root: Path, session_id: str, acknowledged: list[tuple[str, dict]]) -> None:
    """Remove the Codex queue's waiting copies of records this session was just acked for.

    ``acknowledged`` holds ``(storage key, acked record)``. Call it with every ACK lock
    released: it makes queue RPCs. ``session_id`` is the exact thread that received the
    results; other harnesses' records have no queue copy. Best effort, bounded, silent."""
    by_storage: dict[str, list[dict]] = {}
    for storage, record in acknowledged:
        if record.get("recipient_kind") == "codex-native-queue":
            by_storage.setdefault(storage, []).append(record)
    if not by_storage:
        return
    try:
        import codex_queue_delivery
        from codex_queue_dispatch import resolve_queue_socket
        endpoint = resolve_queue_socket()
        deadline = time.monotonic() + 1.5
        with codex_queue_delivery.DeliverySession(
                endpoint, timeout=1.0, deadline=deadline) as session:
            for storage, seeds in by_storage.items():
                # Its unread queue copy may still be in the thread that handed the work on.
                for thread in dict.fromkeys((session_id, storage)):
                    codex_queue_delivery.retire_acked_completion(
                        root, endpoint, thread, seeds, storage,
                        timeout=1.0, deadline=deadline, session=session,
                    )
    except Exception:  # noqa: BLE001 - queue retirement never changes ACK outcome.
        pass


# A plain `/clear` starts another session in the same runtime and pane. The completion record of
# work the earlier session started stays stored under that session, and no handover makes the new
# one its recipient. This notice tells the new session once that such a completion exists; it grants
# no task, and the record then expires as `recipient-session-replaced`. A record the earlier
# session's wake already carried gets a neutral line instead, and when that wake's exact receipt is
# in this session's own transcript the record is ACKed as received here, with no line at all. Only
# a session a plain `/clear` started in the earlier one's place reads it: after a `/resume`, select
# or fork the earlier session may come back, and its own prompt then takes the completion.
REPLACED_NOTICE_PREFIX = "previous_session_completion:"
REPLACED_SESSION_LOOKBACK = 8
REPLACED_SCOPE_ENTRIES = 64
_REPLACED_NOTICE_TAIL = "you may tell the person in one line"
REPLACED_REPORT_PATH_CHARS = 240
# What the line says about the record depends on what is known of its send: never sent (`pending`),
# sent by a carrier (`sent-ambiguous`), or taken by a carrier whose lease lapsed before it recorded a
# send (`claimed`), where whether it reached any session is unknown.
_REPLACED_NOTICE_ENDINGS = {
    "pending": f"(notice only; this session holds no task from it; {_REPLACED_NOTICE_TAIL})",
    "sent-ambiguous": ("(already carried once to an earlier session; this line neither adds to nor "
                       f"cancels that receipt; {_REPLACED_NOTICE_TAIL})"),
    "claimed": ("(a carrier took it once and whether it reached any session is unknown; this line "
                f"neither adds to nor cancels it; {_REPLACED_NOTICE_TAIL})"),
}


class ReplacedSessionNotice(NamedTuple):
    root: Path
    jobs: Path
    metadata: dict
    record: dict
    line: str
    binding: tuple
    received: bool = False


def _notice_value(value, limit: int = 96) -> str:
    text = re.sub(r"[^A-Za-z0-9._:/@+-]", "_", str(value or "")) or "-"
    return text[:limit]


def _replaced_report_path(row) -> str:
    """The report path the runtime sealed for this attempt's route close, or "".

    The same value the sealed completion summary names as its artifact (`owner-envelope.json`
    `primary_path` in the attempt's terminal slot, found the way `work_intent.sealed_summary`
    finds that summary). Only an existing file whose absolute path fits one line whole, with no
    whitespace or control character, is named, and only from an envelope that names no other owner
    attempt; anything else, or any failure to read, names none."""
    try:
        meta = row.metadata
        route_file = meta.get("owner_route_file") or meta.get("route_file")
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        from dispatch_terminal_commit import terminal_slot
        slot = terminal_slot(Path(route["artifact_root"]), route["route_id"], row.attempt_id)
        envelope = json.loads((slot / "owner-envelope.json").read_text(encoding="utf-8"))
        primary = envelope["primary_path"]
        if envelope.get("owner_attempt_id", row.attempt_id) != row.attempt_id:
            return ""  # sealed for another attempt: the slot rule changed under this reader
        if (isinstance(primary, str) and len(primary) <= REPLACED_REPORT_PATH_CHARS
                and os.path.isabs(primary) and re.fullmatch(r"[^\s\x00-\x1f\x7f]+", primary)
                and Path(primary).is_file()):
            return primary
    except Exception:  # noqa: BLE001 - the line is the same without it
        pass
    return ""


def _replaced_notice_line(record: dict, row, previous_sid: str) -> str:
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    classification = receipt.get("delivery_classification")
    if not classification:
        classification = next((child.get("delivery_classification")
                               for child in receipt.get("children") or []
                               if isinstance(child, dict) and child.get("attempt_id") == row.attempt_id), "")
    return (f"{REPLACED_NOTICE_PREFIX} route_id={_notice_value(record.get('route_id'))} "
            f"route_node={_notice_value(record.get('route_node'))} "
            f"attempt_id={_notice_value(row.attempt_id)} status={_notice_value(row.status)} "
            f"classification={_notice_value(classification)} "
            f"previous_session={_notice_value(previous_sid, 8)} "
            + (f"report={report} " if (report := _replaced_report_path(row)) else "")
            + _REPLACED_NOTICE_ENDINGS.get(record.get("state"), _REPLACED_NOTICE_ENDINGS["claimed"]))


def _receipt_shown_here(evidence, session_id: str, record: dict, storage_recipient: str) -> bool:
    """Whether this session's own native transcript holds the record's exact receipt marker, answered yet or not."""
    if (not isinstance(evidence, dict) or evidence.get("harness") != "claude"
            or evidence.get("session_id") != session_id):
        return False
    from dispatch_recipient_receipt import binding_digest
    bindings = {tuple(item) for key in ("bindings", "unanswered") for item in evidence.get(key) or ()
                if isinstance(item, (list, tuple))}
    return (record.get("delivery_id"), binding_digest(record, storage_recipient)) in bindings


def replaced_session_notices(roots, session_id: str, *, env=None, deadline_ns: int | None = None,
                             limit: int = 3, evidence=None) -> list[ReplacedSessionNotice]:
    """Completions of the sessions a plain `/clear` replaced in this pane, which this runtime can no
    longer deliver.

    Read-only, but for one receipt: a completion the earlier session's model had already answered when
    `/clear` came is settled here instead of told again. The earlier sessions are the ones
    `session_tidy.plain_clear_predecessors` reads from the pane's seat ledger: this session must have started with `source == "clear"`, and the walk
    goes back while each replaced session started with `clear` too; a `resume`, `select`, `fork` or
    `startup` start (or anything else) ends it, because that session may come back and take its own
    completions. Nothing is written to the ledger or to any lineage. A record qualifies only when it is still
    open, addressed to such a session, and exactly the completion its owner row names (digest,
    delivery id and intent), the row records this very runtime (`runtime_ancestry_binding` of this
    process), and no handover moved the recipient. Anything else, including a pane-less terminal,
    yields nothing. A record a carrier holds under a live lease is left to that carrier. One a
    carrier already took gets the neutral line, or is ``received`` (no line) when ``evidence``, this
    session's native transcript, holds its exact receipt marker."""
    import dispatch_contract_process as process
    import dispatch_seat_handover as handover
    import session_tidy

    def spent() -> bool:
        return deadline_ns is not None and time.monotonic_ns() >= deadline_ns

    if spent():
        return []
    seat = handover.pane_seat(os.environ if env is None else env, "claude", session_id)
    if seat is None:
        return []
    with session_tidy.seat_ledger_readonly_scope():
        earlier = session_tidy.plain_clear_predecessors(
            session_tidy.physical_seat(seat), "claude", session_id, limit=REPLACED_SESSION_LOOKBACK)
    binding = None
    found: list[ReplacedSessionNotice] = []
    unique_roots = tuple(dict.fromkeys(Path(root) for root in roots if Path(root).is_dir()))
    for previous_sid in earlier:
        for root in unique_roots:
            for _key, delivery_id in _scope_entries_newest_first(Path(root), previous_sid)[:REPLACED_SCOPE_ENTRIES]:
                if spent() or len(found) >= limit:
                    return found
                try:
                    record = pending_delivery.read(Path(root), previous_sid, delivery_id)
                    if (not isinstance(record, dict) or record.get("state") not in pending_delivery.OPEN_STATES
                            or record.get("recipient_kind") != "claude-parent-runtime"):
                        continue
                    if record.get("state") == "claimed" and pending_delivery.claim_is_live(record):
                        continue  # a carrier holds it right now; its own send settles it
                    attempts = record.get("attempt_ids") or []
                    jobs = record_jobs(Path(root), record)
                    if len(attempts) != 1 or jobs is None:
                        continue
                    # Loaded only once an open completion of an earlier session exists: the common
                    # prompt has none, and this module is the heavier import.
                    from dispatch_completion_join import current_attempt_row, is_recorded_parent_runtime
                    from dispatch_recipient_receipt import (
                        UNANSWERED, WAITING, conversation_evidence, settle_native_receipt)
                    row = current_attempt_row(jobs, attempts[0])
                    meta = row.metadata if row is not None else {}
                    if (row is None or row.status != "done" or meta.get("parent_sid") != previous_sid
                            or meta.get("delivery_intent") != "1"
                            or meta.get("delivery_id") != record.get("delivery_id")
                            or meta.get("delivery_receipt_digest") != record.get("receipt_digest")):
                        continue
                    if binding is None:
                        binding = process.runtime_ancestry_binding(os.getpid()) or ()
                    if not is_recorded_parent_runtime(meta, binding):
                        continue
                    if handover.effective_parent(meta, jobs) != previous_sid:
                        continue
                    carried = record.get("state") != "pending"
                    if carried:
                        read = settle_native_receipt(
                            Path(root), previous_sid, "claude", previous_sid, record,
                            conversation_evidence("claude", previous_sid, record, previous_sid,
                                                  cwd=str(meta.get("parent_cwd") or "")),
                            acked_by=f"native-receipt:claude:{previous_sid}")
                        if read["received"] and read["reason"] not in {UNANSWERED, WAITING}:
                            continue
                    received = carried and _receipt_shown_here(evidence, session_id, record, previous_sid)
                    found.append(ReplacedSessionNotice(
                        Path(root), jobs, dict(meta), record,
                        "" if received else _replaced_notice_line(record, row, previous_sid),
                        tuple(binding), received))
                except Exception:  # noqa: BLE001 - one unreadable record never blocks the prompt
                    continue
    return found


def settle_replaced_session_notices(items, *, session_id: str = "", evidence=None) -> int:
    """Settle the exact records of shown or received notices; returns how many settled.

    A shown notice's record expires (called after the line was rendered and flushed). A received
    one is ACKed through the shared native-receipt check against ``evidence`` for ``session_id``.
    A refused settlement (the runtime, recipient or record changed meanwhile) leaves the record
    open, so a later prompt looks at it again."""
    from dispatch_completion_join import expire_pending_for_replaced_recipient
    from dispatch_recipient_receipt import settle_native_receipt

    settled = 0
    for item in items:
        try:
            if item.received:
                outcome = settle_native_receipt(
                    item.root, item.metadata["parent_sid"], "claude", session_id, item.record,
                    evidence, acked_by=f"native-receipt:claude:{session_id}")
                settled += bool(outcome.get("settled"))
                continue
            result = expire_pending_for_replaced_recipient(
                item.jobs, item.metadata, item.record, attempt_id=item.metadata["attempt_id"],
                runtime_binding=item.binding)
        except Exception:  # noqa: BLE001
            continue
        settled += result == "expired"
    return settled


def sweep(
    root: Path,
    recipient_kind: str,
    session_id: str,
    session_generation: str,
    *,
    delivery_ids=None,
) -> tuple[str, int]:
    """Enumerate this session's own ``recipient_digest`` directory and try to
    claim every open record found in it, always demanding generation proof.

    ``delivery_ids`` narrows that enumeration to the ids a current derived
    inbox named; without it the session's own directory is the enumeration.
    Returns ``(outcome, entry_count)`` where ``outcome`` is ``"claimed"`` when
    at least one record was actually claimed and ``"refused"`` otherwise
    (including the "nothing here" / "directory unreadable" cases -- those are
    not distinguished because a foreign session and an empty own session must
    look identical from the outside, §13.33.1-(6)). Never raises.

    ``session_generation`` is accepted, not consulted: the record's identity
    (its ``recipient_digest``, computed from ``session_id`` alone -- the same
    formula the P2 writer and carrier 1 already use) does not depend on it,
    and ``require_generation_proof=True`` is unconditional below regardless
    of what this caller believes its own generation is. It is kept in the
    signature so a future generation-proof harness (§9 R-8, not adopted this
    cycle) has a call site to extend without a signature break.
    """

    start_ns = time.monotonic_ns()
    entries: list[Path] = []
    claimed = 0
    settled_batch_ids: set[str] = set()
    try:
        directory = pending_delivery.record_directory(root, session_id)
        if delivery_ids is None:
            entries = sorted(
                p for p in directory.glob("delivery-*.json") if p.is_file()
            )
        else:
            entries = [directory / f"{delivery_id}.json" for delivery_id in
                       dict.fromkeys(str(item) for item in delivery_ids)
                       if isinstance(delivery_id, str) and delivery_id.startswith("delivery-")]
            entries = [path for path in entries if path.is_file() and not path.is_symlink()]
        for entry in entries:
            delivery_id = entry.stem
            if delivery_id in settled_batch_ids:
                continue
            claim_owner = (
                f"session-sweep:{recipient_kind}:{os.getpid()}:{time.monotonic_ns()}"
            )
            record = pending_delivery.read(root, session_id, delivery_id)
            jobs = record_jobs(root, record) if record is not None else None
            if jobs is None and record is not None and not (record.get("receipt") or {}).get("job_registry"):
                continue
            try:
                group = pending_delivery.claim_ready_batch(
                    root,
                    session_id,
                    delivery_id,
                    claim_owner=claim_owner,
                    lease_seconds=SWEEP_LEASE_SECONDS,
                    require_generation_proof=True,
                    jobs=jobs,
                    retry_context=_retry_context(recipient_kind, session_id, session_id, record),
                )
            except pending_delivery.PendingDeliveryError:
                continue
            settled_batch_ids.update(member["delivery_id"] for member in group)
            claimed += len(group)
    except OSError:
        pass
    elapsed_ns = time.monotonic_ns() - start_ns
    _append_self_instrumentation(root, elapsed_ns, len(entries), claimed)
    return ("claimed" if claimed else "refused", len(entries))


def _state_roots() -> list[Path]:
    from dispatch_contract import dispatch_state_roots, resolve_agent_home
    return [Path(root) for root in dict.fromkeys(dispatch_state_roots(resolve_agent_home()))
            if Path(root).is_dir()]


def _lineage_generation_key(graph):
    """One comparable observation identity for full and compact graphs.

    The full read records each ledger's readable-bytes digest; the compact read
    intentionally does not. Both describe the same file generation in the first
    seven fields, so the comparison normalizes on those.
    """
    generation = getattr(graph, "generation", None)
    if not isinstance(generation, tuple) or len(generation) != 3:
        return None
    location, files, directory = generation
    try:
        files = tuple(tuple(item)[:7] for item in files)
    except TypeError:
        return None
    return (location, files, directory)


def _recipients_view(roots: list[Path], session_id: str, recipient_kind: str) -> dict:
    """The OpenCode tick's bounded look: a current inbox, else one computation.

    The legacy-cache key is the inbox's edge generation and folded edge digest,
    never a sessions-ledger file signature. On a cache miss one bounded scope
    enumeration runs; an incomplete enumeration is never published, and the
    previous inbox (or the session's own scope) answers this tick instead.
    """
    import dispatch_recipient_inbox as inbox
    from dispatch_seat_handover import lineage_graph, storage_recipients
    from peer_read_context import PeerReadContext

    if not roots:
        return {"generation": "", "digests": [], "delivery_ids": []}
    root = roots[0]
    inbox_root = _inbox_root(root)
    recorded = inbox.read_inbox(inbox_root, "opencode", session_id)

    def inbox_view(payload):
        digests = sorted({hashlib.sha256(item["storage_key"].encode("utf-8")).hexdigest()
                          for item in payload["candidates"]
                          if isinstance(item.get("storage_key"), str) and item["storage_key"]})
        return {"generation": f"{payload['edge_generation']}:{payload.get('folded_edge_digest') or ''}",
                "digests": digests,
                "delivery_ids": [item["delivery_id"] for item in payload["delivery_ids"]]}

    if recorded is not None and inbox.is_current(recorded, inbox_root):
        view = inbox_view(recorded)
        # The session's own scope may have appeared after the inbox was written.
        try:
            own_directory = str(pending_delivery.record_directory(root, session_id))
        except pending_delivery.PendingDeliveryError:
            own_directory = ""
        if own_directory and own_directory not in recorded["dir_identities"]:
            known = set(view["delivery_ids"])
            view["delivery_ids"] = [*view["delivery_ids"], *(
                delivery_id for _storage, delivery_id in _scope_entries(root, session_id)
                if delivery_id not in known)]
        return view

    read_context = PeerReadContext(compact_lineage=True)
    deadline_ns = time.monotonic_ns() + int(DELIVER_BUDGET_SECONDS * 1_000_000_000)
    # Capture the edge generation before the graph and scope reads, so a writer
    # that completes later makes the publication recheck refuse; old scopes
    # never publish under a new generation.
    edge_generation = inbox.read_edge_generation(inbox_root)
    graph = lineage_graph(read_context=read_context)
    generation = hashlib.sha256(json.dumps(graph.generation, separators=(",", ":")).encode()).hexdigest()
    scopes = storage_recipients(session_id, harness="opencode",
                                read_context=read_context, deadline_ns=deadline_ns)
    digests = sorted({hashlib.sha256(storage.encode("utf-8")).hexdigest()
                      for storage, _allowed in scopes})
    # The compact builder returns a graph without seeding the full-read cache,
    # so object identity can never prove that discovery saw one observation.
    # Compare the observation identity itself against a fresh readable graph
    # (the compact path stays inside that graph's own normalized generation).
    current = _lineage_generation_key(lineage_graph())
    expected = _lineage_generation_key(graph)
    if current is None or expected is None or current != expected:
        raise OSError("lineage-observation-changed")
    if not bool(getattr(scopes, "complete", True)):
        _reconcile_canonical_dispatch_state(root)
        if recorded is not None:
            return inbox_view(recorded)
        return {"generation": generation, "digests": digests, "delivery_ids": []}

    candidates = []
    for storage_key, _allowed in scopes:
        candidates.extend(_scope_entries(root, storage_key))
    _addressed, open_entries, _count, complete = _read_addressed(
        root, recipient_kind, session_id, "opencode", candidates,
        read_context=read_context, deadline_ns=deadline_ns)
    if complete:
        try:
            payload = _inbox_payload(
                root, session_id, "opencode", scopes, open_entries,
                edge_generation=edge_generation,
                folded_edge_digest=scopes_edge_digest(scopes), inbox_root=inbox_root)
            inbox.write_inbox(inbox_root, "opencode", session_id, payload)
            return inbox_view(payload)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            pass
    return {"generation": generation, "digests": digests,
            "delivery_ids": [delivery_id for _storage, delivery_id, _mtime in open_entries]}


def main(argv: list[str] | None = None) -> int:
    """A runtime carrier's steps for one session's records, as JSON on stdout.

    ``roots`` names the state roots; ``deliver`` claims what is owed to the session and renders it; the carrier then
    hands the text to its runtime and answers ``ack`` (taken) or ``release`` (not
    taken, so the next pass claims it again), passing ``deliver``'s records on stdin.
    """
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("action", choices=("roots", "recipients", "activate", "deliver", "ack", "release", "settle"))
    parser.add_argument("--recipient-kind", default="")
    parser.add_argument("--session", default="")
    args = parser.parse_args(argv)
    deadline_ns = time.monotonic_ns() + int(ACTION_BUDGET_SECONDS * 1_000_000_000)
    if args.action == "roots":
        # Where this runtime's records live, so a carrier can look before it asks.
        print(json.dumps([str(root) for root in _state_roots()]))
        return 0
    if not args.session:
        parser.error("--session is required")
    if args.recipient_kind not in pending_delivery.RECIPIENT_KINDS:
        parser.error(f"unknown recipient kind {args.recipient_kind}")
    from dispatch_notice_state import NoticeReadContext
    notice_context = NoticeReadContext()
    if args.action == "recipients":
        if args.recipient_kind != "opencode-turn":
            parser.error("recipients is an internal OpenCode carrier action")
        print(json.dumps(_recipients_view(_state_roots(), args.session, args.recipient_kind)))
        return 0
    if args.action == "settle":
        try:
            handed = json.load(sys.stdin)
        except (ValueError, TypeError):
            handed = {}
        from dispatch_recipient_receipt import opencode_messages_evidence, settle_native_receipt
        requested = handed.get("records")
        roots = _state_roots()
        allowed_roots = {Path(root).resolve() for root in roots}
        targets = []
        requested_complete, unavailable_ids = True, set()
        if isinstance(requested, list):
            for item in requested:
                if not isinstance(item, dict):
                    requested_complete = False
                    continue
                try:
                    root = Path(item["root"]).resolve()
                    storage, delivery_id = item["storage_key"], item["delivery_id"]
                    if (root not in allowed_roots or not isinstance(storage, str) or not storage
                            or not isinstance(delivery_id, str) or not delivery_id):
                        requested_complete = False
                        if isinstance(delivery_id, str):
                            unavailable_ids.add(delivery_id)
                        continue
                    targets.append((root, storage, delivery_id, item))
                except (KeyError, TypeError, OSError, RuntimeError):
                    requested_complete = False
                    continue
        else:
            for root in roots:
                records, _count = addressed_records(root, args.recipient_kind, args.session,
                                                    deadline_ns=deadline_ns)
                targets.extend((root, r.get(STORAGE_KEY) or args.session,
                                r["delivery_id"], None) for r in records)
        expected_messages = []
        if isinstance(requested, list):
            text = handed.get("text")
            if isinstance(text, str):
                identities = []
                # The exact native body includes every original member, even
                # when one root is no longer admitted. Only admitted targets
                # may be read/ACKed; their historical proof is still usable.
                for item in requested:
                    if not isinstance(item, dict):
                        continue
                    delivery_id = item.get("delivery_id")
                    identity = item.get("immutable_identity")
                    if (isinstance(delivery_id, str) and isinstance(identity, dict)
                            and identity.get("delivery_id") == delivery_id):
                        identities.append((delivery_id, identity))
                expected = _opencode_expected_message(text, identities)
                if expected["bindings"]:
                    expected_messages.append(expected)
            expected_messages.extend(_opencode_delivery_expectations(
                roots, args.recipient_kind, args.session, handed.get("messages"), notice_context=notice_context,
                deadline_ns=deadline_ns))
        else:
            supplied = handed.get("expected_native_messages")
            if isinstance(supplied, list):
                for item in supplied:
                    if (not isinstance(item, dict) or not isinstance(item.get("text"), str)
                            or item.get("carrier") != args.recipient_kind
                            or item.get("recipient_sid") != args.session
                            or not all(isinstance(item.get(key), str) and item[key]
                                       for key in ("delivery_id", "storage_recipient", "claim_owner",
                                                   "duty_id", "jobs", "attempt_id"))
                            or not item["duty_id"].startswith("registered-batch-")
                            or item["claim_owner"] != "retained-rewake:" + item["duty_id"]
                            or not Path(item["jobs"]).is_absolute()):
                        continue
                    for root, storage, delivery_id, _handed_record in targets:
                        if (storage != item["storage_recipient"]
                                or delivery_id != item["delivery_id"]):
                            continue
                        try:
                            current = pending_delivery.read(root, storage, delivery_id)
                            if (current is None
                                    or current.get("state") not in pending_delivery.OPEN_STATES):
                                continue
                            identity = pending_delivery.received_ack_identity(
                                current, storage, delivery_id)
                            expected = _opencode_expected_message(
                                item["text"], [(delivery_id, identity)])
                            if expected["bindings"]:
                                expected_messages.append(expected)
                        except (OSError, KeyError, TypeError, ValueError,
                                pending_delivery.PendingDeliveryError):
                            continue
                        break
        evidence = opencode_messages_evidence(
            handed.get("messages"), args.session, expected_messages)
        received_ids, unknown_ids, settled_count = set(), set(unavailable_ids), 0
        remaining_context, remaining_handoffs = [], []
        for root, storage, delivery_id, handed_record in targets:
            try:
                current = pending_delivery.read(root, storage, delivery_id)
                if current is None:
                    if isinstance(requested, list):
                        unknown_ids.add(delivery_id)
                    continue
                original_identity = None
                original_owner = None
                if isinstance(requested, list):
                    original_identity = (handed_record or {}).get("immutable_identity")
                    original_owner = (handed_record or {}).get("claim_owner")
                    live_identity = pending_delivery.received_ack_identity(
                        current, storage, delivery_id)
                    if (not isinstance(original_identity, dict)
                            or live_identity != original_identity):
                        unknown_ids.add(delivery_id)
                        continue
                outcome = settle_native_receipt(
                    root, storage, "opencode", args.session, current, evidence,
                    acked_by=f"native-receipt:opencode:{args.session}")
                if outcome["received"]:
                    received_ids.add(delivery_id)
                    settled_count += int(outcome["settled"])
                elif isinstance(requested, list):
                    fresh = pending_delivery.read(root, storage, delivery_id)
                    if (fresh is None
                            or pending_delivery.received_ack_identity(
                                fresh, storage, delivery_id) != original_identity
                            or fresh.get("state") != "claimed"
                            or fresh.get("claim_owner") != original_owner
                            or not pending_delivery.claim_is_live(fresh)):
                        unknown_ids.add(delivery_id)
                        continue
                    try:
                        view = carrier_view(root, fresh, storage, original_identity, notice_context=notice_context)
                    except (OSError, ValueError, RuntimeError):
                        unknown_ids.add(delivery_id)
                        continue
                    item = dict(handed_record or {})
                    item.update(root=str(root), storage_key=storage, delivery_id=delivery_id)
                    remaining_context.append((root, [view]))
                    remaining_handoffs.append(item)
            except (OSError, KeyError, TypeError, pending_delivery.PendingDeliveryError):
                if isinstance(requested, list) and isinstance(handed_record, dict):
                    unknown_ids.add(delivery_id)
                continue
        # Receipt settlement above precedes authority admission. Every original
        # unreceived member must still be current after all views/observations.
        if isinstance(requested, list):
            from dispatch_recipient_receipt import claimed_send_current, release_unsubmitted_claim
            for root, storage, delivery_id, item in targets:
                if delivery_id in received_ids:
                    continue
                original = {"delivery_id": delivery_id,
                            IDENTITY_KEY: (item or {}).get("immutable_identity")}
                if not claimed_send_current(root, storage, original,
                        (item or {}).get("claim_owner"), "opencode", args.session):
                    unknown_ids.add(delivery_id)
            if unknown_ids or not requested_complete:
                for root, storage, delivery_id, item in targets:
                    if delivery_id not in received_ids:
                        release_unsubmitted_claim(root, storage,
                            {"delivery_id": delivery_id,
                             IDENTITY_KEY: (item or {}).get("immutable_identity")},
                            (item or {}).get("claim_owner"), args.session)
                remaining_context, remaining_handoffs = [], []
        print(json.dumps({"received_ids": sorted(received_ids), "settled_count": settled_count,
                          "unknown_ids": sorted(unknown_ids),
                          "text": _render_context(remaining_context),
                          "records": remaining_handoffs},
                         ensure_ascii=False), flush=True)
        return 0
    if args.action in {"activate", "deliver"}:
        batches = []
        try:
            handed = json.load(sys.stdin) if args.action == "deliver" else {}
        except (ValueError, TypeError):
            handed = {}
        from dispatch_recipient_receipt import opencode_messages_evidence
        try:
            roots = _state_roots()
            native_evidence = (opencode_messages_evidence(
                handed.get("messages"), args.session,
                _opencode_delivery_expectations(roots, args.recipient_kind, args.session,
                                                handed.get("messages"), notice_context=notice_context,
                                                deadline_ns=deadline_ns))
                               if args.action == "deliver" else None)
            # The expectations rebuild above is preparation, not the claim pass:
            # under load it can spend the action budget before discovery starts,
            # and every tick then claimed nothing (measured 2026-12-13: OpenCode
            # runtime notices waited ~2 days behind `nothing-claimed` ticks).
            # The claim pass gets its own budget measured from here.
            # Only the OpenCode carrier calls `deliver` under its 30 s limit; any
            # other caller keeps the single pass-wide deadline.
            sweep_deadline_ns = (time.monotonic_ns() + int(ACTION_BUDGET_SECONDS * 1_000_000_000)
                                 if args.action == "deliver" and args.recipient_kind == "opencode-turn"
                                 else deadline_ns)
            for root in roots:
                if args.action == "activate":
                    records = activate(root, args.recipient_kind, args.session,
                                       request_recovery=False, notice_context=notice_context,
                                       deadline_ns=deadline_ns)
                else:
                    records, _entries = sweep_deliver(
                        root, args.recipient_kind, args.session,
                        native_evidence=native_evidence, notice_context=notice_context,
                        deadline_ns=sweep_deadline_ns)
                if records:
                    batches.append((root, records))
            import session_notice
            print(json.dumps({
                "text": _render_context(batches),
                "records": [{"root": str(root), "storage_key": record.get(STORAGE_KEY) or args.session,
                             "delivery_id": record["delivery_id"], "claim_owner": record.get("claim_owner"),
                             "immutable_identity": record.get(IDENTITY_KEY)
                             or pending_delivery.received_ack_identity(
                                 record, record.get(STORAGE_KEY) or args.session, record["delivery_id"]),
                             # A quiet notice to a supervising session opens no idle turn of its
                             # own; the carrier keeps it for the session's next natural turn.
                             "waits": session_notice.waits_for_next_delivery(
                                 record, "opencode", record.get(STORAGE_KEY) or args.session)}
                            for root, records in batches for record in records],
            }, ensure_ascii=False), flush=True)
        finally:
            if args.action == "activate":
                request_obligation_reconciliation(lifecycle_root=Path(__file__).resolve().parents[1])
        return 0
    try:
        handed = json.load(sys.stdin).get("records") or []
    except (ValueError, AttributeError):
        handed = []
    done = 0
    for item in handed:
        try:
            root, key, delivery_id = Path(item["root"]), item["storage_key"], item["delivery_id"]
            if args.action == "ack":
                done += ack_delivered(root, args.session, [{"delivery_id": delivery_id, STORAGE_KEY: key}],
                                      acked_by=f"{args.recipient_kind}:{args.session}")
            else:
                from dispatch_recipient_receipt import release_unsubmitted_claim
                release_unsubmitted_claim(root, key,
                    {"delivery_id": delivery_id, IDENTITY_KEY: item.get("immutable_identity")},
                    item["claim_owner"], args.session)
                done += 1
        except (KeyError, TypeError, OSError, pending_delivery.PendingDeliveryError):
            continue
    print(json.dumps({"action": args.action, "count": done}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
