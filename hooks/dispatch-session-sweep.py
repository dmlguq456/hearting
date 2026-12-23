#!/usr/bin/env python3
"""SD-111 P4 -- Claude carrier 2: durable-session-activation sweep.

Registered on ``SessionStart`` and ``UserPromptSubmit`` only (never ``Stop``,
§13.33.1-(5) / the 2026-07-10 measurement, CC #38651).

2026-08-29 decision (supersedes the A-21 "surface nothing" slice for Claude,
PRD correction pending): this carrier now DELIVERS. Claude is
measured-unsupported for a session-generation proof, so the claim is made
without one and the accepted trade is bounded at-least-once re-delivery over
never-delivered. For every record addressed to this session that is pending
or lease-expired, one bounded receipt line is injected as
``additionalContext``. A real UserPromptSubmit holds what it rendered until the
transcript shows a model reply after it (a turn can die unread of a usage limit), and
acknowledges at once only where no transcript can be read;
SessionStart only shows what this conversation does not hold yet and reconnects the
existing courier, since startup context does not itself start inference. The Claude
Code `asyncRewake` hook only wakes an idle session on exit code 2 and its exit-0
output waits for the next user interaction, so this sweep is the path that
guarantees a completion is seen at the latest on the user's next prompt.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

# The pass deadline starts before the module-level contract/sweep imports: under
# load their import time is part of the configured prompt-hook budget.
_STARTED_NS = time.monotonic_ns()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utilities"))
from dispatch_contract import dispatch_state_roots, resolve_agent_home  # noqa: E402
from dispatch_recipient_receipt import PROMPT_SEND_SOURCE  # noqa: E402
from dispatch_session_sweep import (  # noqa: E402
    ACTION_BUDGET_SECONDS,
    CLAUDE_CONTEXT_CHARS,
    activate,
    ack_delivered,
    claude_hook_evidence,
    claude_receipt_observer,
    fit_inline,
    hold_stop_sends,
    release_claims,
    replaced_session_notices,
    settle_replaced_session_notices,
    settle_stop_sends,
    request_obligation_reconciliation,
    sweep_deliver,
)

RECIPIENT_KIND = "claude-parent-runtime"
SESSION_GENERATION = "unsupported"


def _session_id(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get("session_id")
    return value if isinstance(value, str) and value else None


def _event_name(payload: object) -> str:
    if isinstance(payload, dict):
        value = payload.get("hook_event_name")
        if isinstance(value, str) and value:
            return value
    return "UserPromptSubmit"


def _pass_start_ns() -> int:
    """The pre-import start for the real hook process, call time for importers.

    A test imports this module once and runs cases minutes later; charging that
    whole gap to one simulated pass would make every later case look expired.
    """
    return _STARTED_NS if __name__ == "__main__" else time.monotonic_ns()


def main() -> int:
    # One pass-wide deadline for discovery and claiming inside the configured
    # 10 s prompt hook; the rest is the reserve for rendering and ACK of what
    # the pass holds. It is derived from the pre-import start so import time is
    # charged too.
    deadline_ns = _pass_start_ns() + int(ACTION_BUDGET_SECONDS * 1_000_000_000)
    try:
        payload = json.load(sys.stdin)
    except (OSError, json.JSONDecodeError):
        return 0
    session_id = _session_id(payload)
    if session_id is None:
        return 0
    try:
        return _process_session(payload, session_id, deadline_ns)
    finally:
        # The hook owns one detached request after delivery work. This covers
        # empty context, SessionStart, workers, and root-resolution failures.
        request_obligation_reconciliation(lifecycle_root=Path(__file__).resolve().parents[1])


def _process_session(payload: object, session_id: str, deadline_ns: int | None = None) -> int:
    if deadline_ns is None:
        deadline_ns = _pass_start_ns() + int(ACTION_BUDGET_SECONDS * 1_000_000_000)
    try:
        agent_home = resolve_agent_home()
        roots = dispatch_state_roots(agent_home)
    except Exception:  # noqa: BLE001 -- fail-open, never block the session
        return 0
    seen: set[Path] = set()
    batches: list[tuple[Path, list[dict]]] = []
    received: list[dict] = []
    receipt_observer = (claude_receipt_observer(payload, session_id)
                        if _event_name(payload) == "UserPromptSubmit" else None)
    from dispatch_notice_state import NoticeReadContext
    notice_context = NoticeReadContext()
    observed = receipt_observer(None, None, None) if receipt_observer else None
    # Claude Code runs this hook for every prompt and notification it takes from its queue
    # at a tool boundary, before the transcript shows any of them. Such a prompt follows the
    # tool boundary's rule: the asyncRewake sends a completion, and this turn's Stop carries
    # one it did not deliver. Carrying it here showed the queued wake's completion twice.
    turn_running = bool((observed or {}).get("turn_running"))
    # A turn a notification opens takes every notification that waited with it, and each one's
    # prompt hook runs before the transcript shows the next. A completion the rewake hook has
    # claimed may be the next one, so it is left to that turn as at a tool boundary (2026-12-23).
    notified = (_event_name(payload) == "UserPromptSubmit"
                and str(payload.get("prompt") or "").lstrip().startswith("<task-notification>"))
    resumed = False
    if _event_name(payload) == "SessionStart" and (observed := claude_hook_evidence(payload, session_id)):
        resumed = payload.get("source") == "resume"
        if resumed:
            # The process that would have taken a prompt still waiting is gone, and what its hook added with it.
            observed = {**observed, "passed_at": "~"}
    if _event_name(payload) == "UserPromptSubmit" or resumed:
        # The previous turn's Stop blocks: ACK what the transcript holds, owe
        # the rest again (Claude Code may have overridden a block at its cap).
        try:
            settle_stop_sends(session_id, roots, RECIPIENT_KIND, observed,
                              new_prompt=not turn_running, deadline_ns=deadline_ns)
        except Exception:  # noqa: BLE001 -- they wait for their lease
            pass
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        if time.monotonic_ns() >= deadline_ns:
            # The pass budget is spent. Rendering and ACK still run for what
            # this pass already holds; later roots stay pending for the next prompt.
            break
        if not Path(root).is_dir():
            # A read-only fallback root (legacy <agent-home>/.dispatch) that
            # does not exist holds nothing to sweep; touching it would create it.
            continue
        try:
            if _event_name(payload) == "SessionStart":
                records = activate(root, RECIPIENT_KIND, session_id, request_recovery=False,
                                   notice_context=notice_context, **({"evidence": observed} if observed else {}))
            else:
                records, _entries = sweep_deliver(
                    root, RECIPIENT_KIND, session_id,
                    notice_context=notice_context, deadline_ns=deadline_ns, received_out=received,
                    defer_completions=turn_running, defer_woken=notified,
                    **({"receipt_observer": receipt_observer} if receipt_observer else {}))
        except Exception:  # noqa: BLE001 -- fail-open (§13.33.1-(3))
            continue
        if records:
            batches.append((root, records))
    # Gate notices reach the session here too (SD-123 (8)(b) carrier 2): whether the
    # `asyncRewake` hook process survives an interrupt or a compaction is unmeasured
    # (SD-OPEN-29/32), so the next prompt is the required fallback.
    #
    # The same activation also reconnects retained registered-batch observers:
    # lock-guarded, completed duties are never replayed and the original
    # assignment is never relaunched. The common request below is the single
    # recovery entry for this hook invocation.
    from dispatch_registry_cache import registry_read_scope
    with registry_read_scope():
        # Rendering happens after the claims and is not an authority decision:
        # one observation covers the delivery text and every followup.
        # Claude Code shows at most CLAUDE_CONTEXT_CHARS of one hook context
        # inline (PG-47): only the leading records whose text fits whole are
        # shown and ACKed; the rest are handed back pending for this turn's Stop
        # (peer-message-record.py stop) or the next prompt.
        context, batches, rest = fit_inline(batches, CLAUDE_CONTEXT_CHARS)
    prompt = _event_name(payload) == "UserPromptSubmit"
    unread = {delivery_id for delivery_id, _digest in (observed or {}).get("unanswered") or ()}
    if notified and (woken := [record for record in received if record.get("delivery_id") in unread]):
        # A notification woke this turn and is in its own prompt: received, and owed its
        # follow-through like a carried record (PG-44). A typed prompt owes nothing for them,
        # nor does this turn for one an earlier turn's model answered.
        _note_turn_received(payload, session_id, [(None, woken)])
    if rest and prompt:
        release_claims(session_id, rest, RECIPIENT_KIND, reason="claude-prompt-context-over-limit")
    # A plain `/clear` leaves the earlier session's completion with no recipient. One notice line per
    # such completion joins this prompt's context when it fits whole; the rest wait for the next prompt.
    # The notices are collected whole before any line joins the context, so a failure while collecting
    # leaves the context exactly as the ordinary delivery built it. A completion the earlier session's
    # wake already put into this conversation (its exact receipt is in this transcript) needs no line:
    # it is ACKed as received here.
    candidate_notices = []
    evidence = None
    if prompt:
        try:
            evidence = receipt_observer(None, None, None) if receipt_observer else None
            candidate_notices = list(replaced_session_notices(
                roots, session_id, deadline_ns=deadline_ns, evidence=evidence))
        except Exception:  # noqa: BLE001 -- fail-open: a notice never blocks the prompt
            candidate_notices = []
    received_notices = [notice for notice in candidate_notices if notice.received]
    if received_notices:
        try:
            settle_replaced_session_notices(received_notices, session_id=session_id, evidence=evidence)
        except Exception:  # noqa: BLE001
            pass
    shown_notices = []
    for notice in (notice for notice in candidate_notices if not notice.received):
        joined = f"{context}\n{notice.line}" if context else notice.line
        if len(joined) > CLAUDE_CONTEXT_CHARS:
            break
        context = joined
        shown_notices.append(notice)
    if not context:
        return 0
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": _event_name(payload),
                    "additionalContext": context,
                }
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        flush=True,
    )
    sys.stdout.flush()
    if prompt:
        if observed is not None:
            hold_stop_sends(session_id, batches, RECIPIENT_KIND, source=PROMPT_SEND_SOURCE)
        else:   # nothing could show the reply later, so waiting for it would only show these again
            for root, records in batches:
                try:
                    ack_delivered(root, session_id, records, acked_by=f"session-sweep:{session_id}")
                except Exception:  # noqa: BLE001
                    pass
        _note_turn_received(payload, session_id, batches)
        if shown_notices:
            try:
                settle_replaced_session_notices(shown_notices)
            except Exception:  # noqa: BLE001
                pass
    return 0


def _note_turn_received(payload: object, session_id: str, batches) -> None:
    """Tell the shared follow-through state what this prompt showed (PG-44).

    The same per-turn record Codex's prompt bridge keeps; Claude's Stop
    (``peer-message-record.py stop``) applies the one pass. Keyed by Claude's
    ``prompt_id``; fail-soft. ``batches`` holds the ordinary records the prompt showed. A prompt
    that showed none (only a previous-session notice line, which is information and owes no
    action) records nothing, as before the notice existed: ``note_received`` would otherwise
    start this turn's state with nothing in it.
    """
    try:
        turn = payload.get("prompt_id") if isinstance(payload, dict) else None
        if not isinstance(turn, str) or not turn or str(payload.get("agent_id") or "").strip():
            return
        records = [record for _root, rows in batches for record in rows]
        if not records:
            return
        import codex_turn_carrier as carrier
        carrier.note_received(session_id, turn, carrier.owed_items(records),
                              rendered=[str(record.get("delivery_id")) for record in records])
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    raise SystemExit(main())
