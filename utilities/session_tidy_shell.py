"""A booked tidy in a Hearting shell window that has no Herdr or tmux pane to type into.

The shell already reads its native's composer and types a message only while the native rests
with an empty box and no unsettled key (`inject`: bracketed paste, then Enter, the person's keys
held in between). The booked /compact, and Claude's continue after it, go in through that same
request; the shell's backend reads the text from the booking itself (:func:`payload`), never
from the caller. Codex and OpenCode take their continue through their own carriers, as a pane
booking does.
"""
from __future__ import annotations

import time

import session_shell
import session_tidy as st
import session_tidy_clear as clear

# The host's own word for what holds its window (host.cjs ``status().hold``), in the tidy's words.
HOLD_REASON = {"draft": "draft", "input-unknown": "draft-unknown", "form": "form-open",
               "screen-large": "shell-screen-large", "busy": "not-idle-working"}
# A booked session the shell no longer attaches for this long is gone from its window; a host
# handing over to a newer release answers nothing for about 15 s.
GONE_AFTER_SEC = 60.0
WAIT_POLL_SEC = 1.0
ARRIVAL_SEC = 20.0


def target_name(harness: str, sid: str) -> str:
    return f"shell:{harness}:{sid}"


def attachment(harness, sid):
    """``(binding, "")`` for the one shell window still on this session, else ``(None, reason)``."""
    binding, _reason = session_shell.exact_binding(harness, sid)
    if binding is None:
        return None, "target-changed"
    if harness == "codex":
        # After a person's /new the attachment keeps the old SID until the next start hook.
        current = session_shell._codex_current_root(binding["native_pid"], binding["native_start"], sid)
        if not current:
            return None, "shell-no-answer" if current is None else "target-changed"
    return binding, ""


def _recorded_busy(binding, sid):
    """``working`` | ``blocked`` when the runtime's own record says so, else ``""``. As for a pane,
    the record comes first (Codex's counts a queued item) and the shell's reading fills in for one
    that is unknown."""
    from terminal_surface import native_turn
    state = native_turn(binding["harness"], binding["native_pid"], sid)
    return state if state in ("working", "blocked") else ""


def look(harness, sid):
    """``(reason, binding, status)``: ``""`` while the window takes typed input now."""
    binding, reason = attachment(harness, sid)
    if binding is None:
        return reason, None, {}
    busy = _recorded_busy(binding, sid)
    if busy:
        return f"not-idle-{busy}", binding, {}
    status = session_shell.control(binding, "status")
    state = status.get("state")
    if not status.get("ok"):
        reason = "shell-no-answer"
    elif status.get("unseen"):
        reason = "draft"                # a draft put away (Ctrl-S) still stands there
    elif state == "idle" and status.get("empty"):
        reason = ""
    elif state == "blocked":
        reason = "form-open"
    elif state in ("working", "submitting"):
        reason = "not-idle-working"
    elif status.get("focused"):
        reason = "shell-editor-open"
    else:
        reason = HOLD_REASON.get(status.get("hold"), "screen-unknown")
    return reason, binding, status


def wait_idle(harness, sid, timeout_ms, *, sleep=time.sleep) -> str:
    """``idle`` once the runtime's record and the shell both read the booked session's turn as
    ended, else why it never was."""
    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
    attached = time.monotonic()
    while True:
        binding, reason = attachment(harness, sid)
        now = time.monotonic()
        if binding is not None:
            attached = now
            status = session_shell.control(binding, "status")
            if status.get("ok") and status.get("state") == "idle" and not _recorded_busy(binding, sid):
                return "idle"
        elif now - attached >= GONE_AFTER_SEC:
            return reason
        if now >= deadline:
            return "timeout"
        sleep(min(WAIT_POLL_SEC, deadline - now))


def continue_reason(req):
    """Why the booked continue must wait or end, before the composer is read; None when it may go.

    The turn comes from the runtime's own record: a window that took /compact may report no
    later turn event of its own."""
    from terminal_surface import native_turn
    harness, new = req.get("harness"), str(req.get("new_session") or "")
    if not new or new == "-":
        return "new-session-unknown"
    card = clear.continue_card_reason(req)
    if card:
        return card
    binding, reason = attachment(harness, new)
    if binding is None:
        return reason
    state = native_turn(harness, binding["native_pid"], new)
    return None if state in ("idle", "done") else f"not-idle-{state}"


def _type(binding, status, req, kind, claim):
    """One request to type the booked text: ``("sent"|"refused"|"unknown", reason)``.

    ``refused`` is the host saying nothing reached the native; ``unknown`` may have typed."""
    token = str(claim.get("token") or "")
    answer = session_shell.control(
        binding, "inject", ref=f"tidy:{token}", epoch=status.get("epoch"),
        claim={"tidy": kind, "seat": req["seat"]["key"], "nonce": req["nonce"], "token": token})
    if answer.get("ok"):
        return "sent", ""
    if answer.get("not_started") is not True:
        return "unknown", "partial-send"
    reason = str(answer.get("reason") or "")
    if reason in ("unsupported-operation", "peer-claim-changed"):
        return "refused", "shell-host-outdated"      # a host that knows no tidy claim
    if reason in ("not-idle-empty", "input-changed", "control-unavailable", "control-too-large"):
        # The window moved between the look and the request.
        return "refused", HOLD_REASON.get(answer.get("hold"), "screen-unknown")
    return "refused", reason or "screen-unknown"


def payload(binding, claim, *, unseen=False) -> dict:
    """The host backend's answer for a booked tidy: the text, only while the booking still holds
    this exact claim and nothing was submitted since its card."""
    def refused(reason):
        return {"ok": False, "reason": reason}
    if unseen:
        return refused("draft")
    path = clear.reservation_path(str(claim.get("seat") or ""))
    req, _seat, why = clear._booking_at(path)
    if req is None:
        return refused(why)
    kind = claim.get("tidy")
    held = req.get("clear_claim" if kind == "compact" else "continued")
    if (req.get("nonce") != claim.get("nonce") or not isinstance(held, dict)
            or not claim.get("token") or held.get("token") != claim.get("token")):
        return refused("superseded")
    if kind == "compact":
        current, why = clear.validate_request(path, req["nonce"], _sending_claim=held)
        sid = str((current or {}).get("sid") or "")
    elif kind == "continue":
        current, why = clear.validate_continue(path, req["nonce"], _sending_claim=req)
        sid = str((current or {}).get("new_session") or "")
    else:
        return refused("superseded")
    if current is None:
        return refused(why)
    if (current.get("harness"), sid) != (binding["harness"], binding["sid"]):
        return refused("target-changed")
    return {"ok": True, "text": clear.COMPACT_COMMAND if kind == "compact" else clear.followup_text(current)}


def command(req, request_path, nonce, *, continuing) -> dict:
    """The booked /compact, or Claude's continue, into the shell window: looked at, claimed,
    looked at again, then typed once. The verdict has the pane path's fields."""
    word = "continued" if continuing else "cleared"
    harness = req.get("harness")
    sid = str((req.get("new_session") if continuing else req.get("sid")) or "")
    claim = None

    def result(outcome, reason="", new_session=""):
        fields = {word: outcome, "reason": reason, "new_session": new_session}
        if continuing and claim is not None:
            fields["claim_id"] = (claim.get("continued") or {}).get("claim_id", "")
        return fields

    def refused(why, claimed=None):
        waiting = why.startswith("not-idle-")
        if continuing:
            hold = clear.hold_continue_for_input(claimed, why)
            if hold:
                return result(hold, why if hold == "queued" else "superseded")
            if claimed is not None:
                clear.release_unsent_continue(claimed)
        return result("queued" if waiting else "skipped", why)

    if continuing:
        current, why = clear.validate_continue(request_path, nonce)
        if current is None:
            return result("skipped", why)
        why = clear.continue_card_reason(current) or look(harness, sid)[0]
        if why:
            return refused(why)
        claim, why = clear.claim_continue(request_path, nonce)
        if claim is None:
            return result("skipped", why)
        why, binding, status = look(harness, sid)
        if why:
            return refused(why, claim)
        outcome, why = _type(binding, status, claim, "continue", claim["continued"])
        if outcome == "refused":
            return refused(why, claim)
    else:
        seen = {}

        def ready(_current):
            seen["why"], seen["binding"], seen["status"] = look(harness, sid)
            return seen["why"]

        claim, why = clear.claim_clear(request_path, nonce, ready=ready)
        if claim is None:
            return result("queued" if why.startswith("not-idle-") else "skipped", why)
        if "first_offset" in claim["clear_claim"] and clear.compact_confirmed(claim):
            # Typing again after a dropped /compact: the session compacted after all.
            return result("true", new_session=sid)
        outcome, why = _type(seen["binding"], seen["status"], claim, "compact", claim["clear_claim"])
        if outcome == "refused":
            clear.release_refused_compact(claim["seat"]["key"], nonce, claim["clear_claim"])
            return result("queued" if why.startswith("not-idle-") else "skipped", why)
        if clear.compact_confirmed(st.read_json(request_path) or {}):
            return result("true", new_session=sid)
        # The session id stays; the helper waits (bounded) for the compaction evidence.
        return result("unverified", "compact-pending")

    if outcome == "unknown":
        return result("unverified", why)
    deadline = time.monotonic() + ARRIVAL_SEC
    while time.monotonic() < deadline:
        if st.read_prompt_seq(st.seat_from_dict(claim["seat"])) > int(claim.get("prompt_seq", 0)):
            return result("true")
        time.sleep(0.1)
    return result("unverified", "arrival-not-observed")
