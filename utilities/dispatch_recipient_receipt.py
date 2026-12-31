#!/usr/bin/env python3
"""Bind native recipient evidence to the existing pending-delivery identity.

This module keeps receipt observation separate from receipt settlement. It
creates no durable seen state: each carrier re-reads its own native source and
uses ``ack_received`` to settle the exact record when the source proves receipt.

A receipt is proof once a reply of that conversation's model follows it. One that is
in the conversation with no reply after it yet (the turn is starting, or died on an
API error) is ``unanswered``: no carrier sends it there again and none closes it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import dispatch_pending_delivery as pending

MARKER_RE = re.compile(r"HEARTING_RECEIPT_V1\s+(delivery-[A-Za-z0-9._-]{1,128})\s+([0-9a-f]{64})")
# One complete marker line, the form every carrier appends (Codex queue recovery's fullmatch).
MARKER_LINE_RE = re.compile(r"HEARTING_RECEIPT_V1 (delivery-[A-Za-z0-9._-]{1,128}) ([0-9a-f]{64})")
_RUNTIME_COPY_END_RE = re.compile(
    r"\n\(runtime-from: [^\n]*; ref=[0-9a-f]{32}\)\s*(?:</pasted_content[^>\n]*>\s*)?\Z")
# What Claude Code writes for a command it runs itself (`/compact`, `!ls`): no prompt a turn takes.
_OWN_COMMAND_RE = re.compile(r"\s*<(?:command|local-command|bash)-")
OPENCODE_MARKER_LINE_RE = re.compile(
    r"(?m)^HEARTING_RECEIPT_V1 (delivery-[A-Za-z0-9._-]{1,128}) ([0-9a-f]{64})$"
)
MAX_CLAUDE_TRANSCRIPT_BYTES = 4 * 1024 * 1024
MAX_CLAUDE_TRANSCRIPT_WINDOWS = 8   # how many of those a reading ``since`` a moment takes at most
CLAUDE_STOP_FEEDBACK_PREFIX = "Stop hook feedback:"
# A Stop-hook notification block where a text begins (``match`` at a position), and the
# reminder Claude Code puts the hook's output in, right after it. Claude Code's block holds
# only its summary, in the words the hook's registration fixed (``rewakeSummary``, in the person's
# language), so the block is told by its shape: a background task's also names its ``<task-id>``.
# One holding a ``<result>`` or another notification tag is a different notification (a
# background agent's) whatever it quotes.
_BLOCK_BODY = r"(?:(?!</?task-notification>|<result>).)*?"
_LEADING_STOP_FEEDBACK_RE = re.compile(
    r"\s*<task-notification>(?:\s*<summary>[^<]*</summary>\s*|"
    + _BLOCK_BODY + r"<summary>Stop hook feedback</summary>" + _BLOCK_BODY + r")</task-notification>", re.DOTALL)
_LEADING_REMINDER_RE = re.compile(r"\s*<system-reminder>(?:(?!</system-reminder>).)*?</system-reminder>",
                                  re.DOTALL)
LEGACY_COMPLETION_RE = re.compile(
    r"Runtime owner completion receipt schema=2 state=(success|attention) "
    r"attempt_id=([^\s]+) armed=([^\s]+) status=([^\s]+) "
    r"row_revision=([0-9a-f]{64}) row_digest=([0-9a-f]{64}) "
    r"marker_current=1 quiescent=[01] owned_children=\d+ advanced=[01] "
    r"reason=([^\s]+) required_action=([^\s.]+)\."
)
# Added to a carrier's in-memory copy only: the stored immutable identity
# behind a view whose receipt the carrier projected (e.g. a settled parent close).
IDENTITY_KEY = "_immutable_identity"
# ``settle_native_receipt``'s reasons for a receipt no model reply follows yet: in the conversation, or in a prompt
# on its way there (``_waits_with_its_prompt``), which no turn has been given.
UNANSWERED, WAITING = "native-receipt-unanswered", "native-receipt-waits-with-its-prompt"
# The send source of what a Claude prompt hook added to a prompt (``_waits_with_its_prompt``).
PROMPT_SEND_SOURCE = "prompt-context-rendered"
# The hooks whose added context carries records. ``SessionStart`` only shows what the next prompt carries.
_CARRYING_HOOKS = frozenset({"UserPromptSubmit", "PostToolUse", "PostToolUseFailure"})
SOURCE_BY_HARNESS = {
    "claude": "claude-transcript",
    "codex": "codex-native-queue",
    "opencode": "opencode-session-messages",
}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def binding_digest(record: dict, storage_recipient: str) -> str:
    """Hash the complete immutable delivery identity, excluding lease state."""
    identity = pending.received_ack_identity(
        record, storage_recipient, record.get("delivery_id", ""))
    return identity_binding(identity)


def identity_binding(identity: dict) -> str:
    """Hash an immutable identity already carried across a delivery handoff."""
    return hashlib.sha256(_canonical(identity)).hexdigest()


def receipt_marker(record: dict, storage_recipient: str) -> str:
    """A transport annotation outside the canonical receipt payload.

    A carrier view whose receipt was projected in memory carries the stored
    identity under ``IDENTITY_KEY``; the marker binds that identity.
    """
    identity = record.get(IDENTITY_KEY)
    if isinstance(identity, dict) and identity.get("delivery_id") == record["delivery_id"]:
        return receipt_marker_for_identity(record["delivery_id"], identity)
    return (f"HEARTING_RECEIPT_V1 {record['delivery_id']} "
            f"{binding_digest(record, storage_recipient)}")


def receipt_marker_for_identity(delivery_id: str, identity: dict) -> str:
    """Render the marker for a previously handed-off immutable identity."""
    return f"HEARTING_RECEIPT_V1 {delivery_id} {identity_binding(identity)}"


def _delivery_heads() -> tuple[str, ...]:
    """Openings only Hearting's own delivery text starts with, each with its separator:
    every shipped ``delivery_context`` block header and its overflow pointer, the
    completion and gate envelopes, and the fixed first words of a needs-attention notice.
    The line that says to the person what happened stands above them (``_under_its_lines``)."""
    import dispatch_session_sweep as sweep
    import dispatch_supervision
    import human_gate_receipt
    import notice_text
    headers = (sweep.GATE_DELIVERY_HEADER, sweep.NOTICE_DELIVERY_HEADER,
               sweep.COMPLETION_DELIVERY_HEADER, sweep._PREVIOUS_GATE_DELIVERY_HEADER,
               sweep._SHIPPED_V440_GATE_DELIVERY_HEADER,
               sweep._PREVIOUS_NOTICE_DELIVERY_HEADER, sweep._PREVIOUS_COMPLETION_DELIVERY_HEADER,
               sweep._SHIPPED_COMPLETION_DELIVERY_HEADER, sweep._SHIPPED_NOTICE_DELIVERY_HEADER,
               sweep._LEGACY_COMPLETION_DELIVERY_HEADER, sweep.OVERFLOW_HEADER,
               "AGENT_HARNESS_COMPLETION_V1", human_gate_receipt.NATIVE_HEAD)
    headers += sweep.delivery_header_forms()
    return (tuple(header + "\n" for header in headers)
            + notice_text.forms("notice.header.supervision_attention", dispatch_supervision.NEEDS_ATTENTION_HEAD))


def _under_its_lines(text: str) -> str:
    """``text`` from its fixed heading on: less its first line, and the runs' own line a text of several kinds has next."""
    import notice_text
    return notice_text.under_first_line(notice_text.under_first_line(text))


def _bound_record(delivery_id: str, digest: str, storage_recipient: str, roots) -> tuple[Path, dict] | None:
    """``(state root, record)`` of the stored delivery a marker names."""
    for root in roots:
        try:
            record = pending.read(Path(root), storage_recipient, delivery_id)
            if record is not None and binding_digest(record, storage_recipient) == digest:
                return Path(root), record
        except (OSError, ValueError, TypeError, pending.PendingDeliveryError):
            continue
    return None


def _sent_notice_text(record: dict) -> str | None:
    """A session notice's native text: rendered from its stored receipt alone."""
    receipt = record.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("kind") != "notice":
        return None
    try:
        import dispatch_notice_receipt as notice_receipt
        return notice_receipt.native_text(receipt)
    except Exception:  # noqa: BLE001 - an unrenderable notice proves nothing
        return None


def bound_delivery_ids(text: str, storage_recipient: str, roots) -> list[str]:
    """Delivery ids when the whole of ``text`` is the Hearting delivery its markers name.

    The marker is the identity a receipt ACK proves (``settle_native_receipt``), but a
    person can paste it with words of their own, so the prompt as a whole must be what
    Hearting sent: every marker line outside the answers its records carry (a person's words,
    ``without_answer_text``) is complete (the Codex queue recovery's fullmatch), one ends the prompt, each binds to a record stored for this recipient, and the text
    above the last one opens with a fixed Hearting delivery heading, alone or under the very line
    Hearting puts above these records' text, or is exactly a session
    notice's native text (rendered from its stored receipt alone; other notices re-render
    from live registry state, so their fixed opening is the comparison). Anything else
    stays the person's prompt, one that opens with a line like Hearting's included.
    """
    if not isinstance(text, str) or "HEARTING_RECEIPT_V1" not in text or not storage_recipient:
        return []
    body = text.strip()
    above, _newline, last = body.rpartition("\n")
    if not above or MARKER_LINE_RE.fullmatch(last) is None:
        return []
    lines = [line for line in body.split("\n") if "HEARTING_RECEIPT_V1" in line]
    if len(lines) > 1:
        # 11-26: an answer the delivery's own records carry is the person's words; a marker line copied into it
        # (a piece of a session record) is neither one of the delivery's markers nor a break in it. One marker line
        # (an ordinary delivery: the one ending it) holds no answer's, and no answer is read (review 1861).
        named = {}
        for line in lines:
            found = MARKER_LINE_RE.fullmatch(line)
            if found and found.group(1) not in named:
                bound = _bound_record(found.group(1), found.group(2), storage_recipient, roots)
                if bound is not None:
                    named[found.group(1)] = bound[1]
        lines = [line for line in without_answer_text(body, named.values()).split("\n")
                 if "HEARTING_RECEIPT_V1" in line]
    matches = [MARKER_LINE_RE.fullmatch(line) for line in lines]
    if not matches or any(match is None for match in matches):
        return []
    ids = [match.group(1) for match in matches]
    if len(set(ids)) != len(ids):
        return []
    records = []
    for match in matches:
        record = _bound_record(match.group(1), match.group(2), storage_recipient, roots)
        if record is None:
            return []
        records.append(record)
    try:
        if _under_its_lines(body).startswith(heads := _delivery_heads()):
            import delivery_first_line
            if body.startswith(heads) or delivery_first_line.is_its_line(body, [(root, [one]) for root, one in records]):
                return ids
    except Exception:  # noqa: BLE001 - no heading to compare is no proof
        pass
    return ids if len(records) == 1 and above == _sent_notice_text(records[0][1]) else []


def delivered_in(texts, record: dict, storage_recipient: str) -> list[tuple[str, str]]:
    """This record's binding when one of ``texts`` is a Hearting delivery that carries its exact marker line."""
    marker, heads, own = receipt_marker(record, storage_recipient), _delivery_heads(), _sent_notice_text(record)
    return MARKER_LINE_RE.findall(marker) if any(
        marker in text.split("\n") and (text.startswith(heads) or _under_its_lines(text).startswith(heads)
                                        or own is not None and text.startswith(own + "\n"))
        for text in texts) else []


def without_answer_text(text: str, records) -> str:
    """``text`` less the answer each answer notice among ``records`` carries, as its delivery shows it.

    A written answer may hold anything the person put in it, a line with a receipt marker copied from a
    session record too (11-26). Only the exact answer a record is bound to is taken out, so the markers
    the delivery itself carries, and anything outside its answers, are read as before. The delivered
    text is never changed: this is what its readers look for markers in.
    """
    for record in records:
        receipt = record.get("receipt") if isinstance(record, dict) else None
        if not isinstance(receipt, dict) or "answer_binding" not in receipt:
            continue
        try:
            import session_notice
            answer = session_notice.consumer_text(receipt)
        except Exception:  # noqa: BLE001 - an answer that cannot be read is not taken out
            continue
        if answer:
            text = text.replace(answer, "")
    return text


def _delivery_part(text: Any) -> str:
    """``text`` from the first line a Hearting delivery opens at, or ``""``. A hook's context may hold a peer
    message above the delivery, and a pasted copy the runtime's paste wrapper."""
    if not isinstance(text, str) or "HEARTING_RECEIPT_V1" not in text:
        return ""
    lines = "\n" + text
    starts = [at for at in (lines.find("\n" + head) for head in _delivery_heads()) if at >= 0]
    return text[min(starts):] if starts else ""


def _typed_copy(text: Any) -> str:
    """The delivery a Hearting shell typed into the window: whole, and ending on the runner's own trailer."""
    part = _delivery_part(text)
    return part if _RUNTIME_COPY_END_RE.search(part) else ""


def _text_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(item.get("text", "") for item in value
                         if isinstance(item, dict) and item.get("type") in {"text", "input_text"}
                         and isinstance(item.get("text"), str))
    return ""


def _markers(texts: list[str]) -> list[tuple[str, str]]:
    return sorted({(match.group(1), match.group(2)) for text in texts for match in MARKER_RE.finditer(text)})


def _evidence(harness: str, session_id: str, source: str,
              texts: list[str]) -> dict[str, Any]:
    return {"harness": harness, "session_id": session_id, "source": source,
            "bindings": _markers(texts), "legacy_texts": list(texts)}


def _native_notification(value: Any) -> bool:
    return (isinstance(value, dict) and value.get("kind") == "task-notification")


def _stop_feedback_head(text: str) -> str:
    """The Stop-hook-feedback notifications a text begins with, each with its reminder.

    Claude Code puts the hook's output after the notification block (in the system
    reminder that follows it), the same text a user event holds. Only blocks at the
    top count: the text starts with one and the next directly follows it. A block or
    marker inside another notification (a background agent's ``<result>`` quoting a
    transcript) is that notification's content, never a receipt."""
    if not isinstance(text, str):
        return ""
    end = 0
    while True:
        block = _LEADING_STOP_FEEDBACK_RE.match(text, end)
        if block is None:
            return text[:end]
        end = block.end()
        reminder = _LEADING_REMINDER_RE.match(text, end)
        if reminder is not None:
            end = reminder.end()


def _stop_feedback_bindings(text: str) -> list[tuple[str, str]]:
    """Markers of the Stop-hook-feedback notifications a text begins with (``_stop_feedback_head``)."""
    return [(match.group(1), match.group(2)) for match in MARKER_RE.finditer(_stop_feedback_head(text))]


def _claude_turn_running(events: list, session_id: str) -> bool:
    """Whether the main conversation's last message is a tool call or its result.

    A turn that ended, was cut (Esc) or failed on an API error ends on text instead.
    """
    for event in reversed(events):
        if (not isinstance(event, dict) or event.get("type") not in {"user", "assistant"}
                or event.get("isSidechain") is True
                or event.get("sessionId", event.get("session_id")) != session_id):
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return isinstance(content, list) and any(
            isinstance(item, dict) and item.get("type") in {"tool_use", "tool_result"}
            for item in content)
    return False


def _claude_reply_id(event: Any, session_id: str) -> str | None:
    """The response a main-conversation ``assistant`` event is a piece of; ``None`` for anything else, the error or
    notice Claude Code writes in a reply's place included (``isApiErrorMessage``, model ``<synthetic>``)."""
    if (not isinstance(event, dict) or event.get("type") != "assistant" or event.get("isSidechain") is True
            or event.get("isApiErrorMessage") is True
            or event.get("sessionId", event.get("session_id")) != session_id):
        return None
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    return None if message.get("model") == "<synthetic>" else str(message.get("id") or id(event))


def claude_feedback_evidence(events: Any, session_id: str) -> dict[str, Any] | None:
    """Accept only this session's native transcript events that hold what Hearting put there.

    A Stop-hook notification that arrived while the model was working is attached
    to the running turn as a ``queued_command`` record instead of a user event;
    that record is the same native receipt. So are the context a prompt or tool hook
    added (``hook_additional_context``) and the copy a Hearting shell typed, at rest or while a turn ran.

    ``bindings`` are the receipts a later model reply follows, ``unanswered`` those none
    follows yet. A piece of a response that had begun before the receipt is no reply to it
    (a tool hook's context lands between two pieces of one response). ``replied_at`` is when
    the last response began and ``passed_at`` when the newest prompt before the last turn was taken, as the
    transcript has them.
    """
    if not isinstance(session_id, str) or not session_id or not isinstance(events, list):
        return None
    texts, waiting, replies, replied_at = [], [], set(), None
    passed_at, prompted_at, turn_over = "", "", True
    for event in events:
        turn_over = turn_over or isinstance(event, dict) and event.get("type") == "assistant" and not event.get("isSidechain")
        reply = _claude_reply_id(event, session_id)
        if reply is not None:
            if reply not in replies:
                replies.add(reply)
                texts += waiting
                waiting, replied_at = [], event.get("timestamp")
            continue
        if (isinstance(event, dict) and event.get("type") == "attachment"
                and event.get("sessionId", event.get("session_id")) == session_id):
            attachment = event.get("attachment")
            if (isinstance(attachment, dict) and attachment.get("type") == "queued_command"
                    and attachment.get("commandMode") == "task-notification"
                    and _native_notification(attachment.get("origin"))):
                head = _stop_feedback_head(attachment.get("prompt"))
                if head:
                    waiting.append(head)
            elif isinstance(attachment, dict) and attachment.get("type") == "queued_command":
                waiting += filter(None, [_typed_copy(_text_content(attachment.get("prompt")))])
            elif (isinstance(attachment, dict) and attachment.get("type") == "hook_additional_context"
                    and attachment.get("hookEvent") in _CARRYING_HOOKS):
                content = attachment.get("content")
                waiting += filter(None, map(_delivery_part, content if isinstance(content, list) else [content]))
            continue
        if not isinstance(event, dict) or event.get("type") != "user":
            continue
        if event.get("sessionId", event.get("session_id")) != session_id:
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else event.get("content")
        text = _text_content(content)
        if text and not (event.get("isMeta") or event.get("isCompactSummary") or _OWN_COMMAND_RE.match(text)):
            if turn_over:   # prompts written one after another were taken together
                passed_at, turn_over = prompted_at, False
            prompted_at = max(prompted_at, str(event.get("timestamp") or ""))
        legacy_feedback = event.get("summary") == "Stop hook feedback"
        # A Stop `block` reason Claude Code put in the conversation: the meta
        # user message it continues with, or keeps in history past its cap.
        stop_feedback = event.get("isMeta") is True and text.startswith(CLAUDE_STOP_FEEDBACK_PREFIX)
        native_notification = (
            isinstance(event.get("origin"), dict)
            and event["origin"].get("kind") == "task-notification"
            and event.get("promptSource") == "system"
            and event.get("turnOrigin") == "task_notification"
        )
        if native_notification and not (legacy_feedback or stop_feedback):
            # Only the Stop-hook notifications the turn's text begins with (not one quoted
            # in another notification's result).
            text = _stop_feedback_head(text)
        elif not (legacy_feedback or stop_feedback):
            text = _typed_copy(text)
        if text:
            waiting.append(text)
    # Marker-free feedback of older releases is matched by its text alone, wherever it stands.
    return {**_evidence("claude", session_id, "claude-transcript", texts + waiting),
            "bindings": _markers(texts), "unanswered": _markers(waiting), "replied_at": replied_at,
            "passed_at": passed_at,
            "turn_running": _claude_turn_running(events, session_id)}


def claude_prompt_bindings(prompt: Any, session_id: str = "") -> list[tuple[str, str]]:
    """Receipts in the prompt Claude Code is submitting: a Stop-hook notification's turn, or the copy a Hearting
    shell typed (its one-line window form stands for the text sealed with it).

    The prompt hooks run with that text before the transcript holds the user event, and the
    model reads it in the same request as their context.
    """
    if not isinstance(prompt, str):
        return []
    if prompt.lstrip().startswith("<task-notification>"):
        return _stop_feedback_bindings(prompt)
    if "\u21b3 " in prompt[:300] and "HEARTING_RECEIPT_V1" not in prompt:
        try:
            from peer_obligations import _delivery_peer_module
            prompt = _delivery_peer_module().expand_display_text(prompt, {"harness": "claude", "session_id": session_id})
        except Exception:  # noqa: BLE001 - it stays the person's prompt
            return []
    return _markers([_typed_copy(prompt)])


def utc_stamp(at: float) -> str:
    """``at`` (``time.time()``) as a transcript writes its times, so that the two compare as text."""
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _transcript_events(raw: bytes) -> list[dict]:
    events = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _claude_evidence_since(handle, size: int, session_id: str, since: float) -> dict[str, Any] | None:
    """``claude_feedback_evidence`` of the rows from ``since`` on, however far back that is.

    It reads on until a later turn has passed (``passed_at``) or the file ends; ``last_at`` is the newest row's
    time. ``None`` when neither comes within the bound: what was not read to there tells nothing."""
    stamp, low, high = utc_stamp(since), 0, size
    while high - low > MAX_CLAUDE_TRANSCRIPT_BYTES // 4:
        middle = (low + high) // 2
        handle.seek(middle)
        handle.readline()  # discard a possibly partial row
        at = ""
        while not at and (line := handle.readline()):
            at = str(next((event.get("timestamp") for event in _transcript_events(line)), None) or "")
        low, high = (middle, high) if at and at < stamp else (low, middle)
    handle.seek(low)
    if low:
        handle.readline()
    events: list[dict] = []
    for _window in range(MAX_CLAUDE_TRANSCRIPT_WINDOWS):
        raw = handle.read(MAX_CLAUDE_TRANSCRIPT_BYTES)
        raw += handle.readline()
        events += _transcript_events(raw)
        evidence = claude_feedback_evidence(events, session_id)
        if evidence is None or evidence["passed_at"] > stamp or len(raw) < MAX_CLAUDE_TRANSCRIPT_BYTES:
            return evidence and {**evidence, "last_at": max(
                (str(event.get("timestamp") or "") for event in events), default="")}
    return None


def claude_transcript_evidence(*, transcript_path: str | Path, session_id: str,
                               runtime_home: str, since: float | None = None) -> dict[str, Any] | None:
    """Read only the verified Claude session transcript's bounded tail.

    The path is the one Claude Code gave the hook; the session's current working
    folder is not consulted (the transcript stays where the session started, even
    after a ``cd``). The file itself proves it is this session's: a real file named
    ``<session_id>.jsonl`` under ``<runtime_home>/projects`` once symlinks resolve.
    Only actual user feedback events are eligible. A missing, foreign, partial,
    or unreadable transcript returns unknown (``None``), which leaves normal
    delivery fallback intact. ``since`` reads from that moment on instead of the
    tail (``_claude_evidence_since``), so that a receipt's absence means something.
    """
    try:
        if (not isinstance(session_id, str) or not session_id
                or session_id in {".", ".."} or any(ch in session_id for ch in "/\\")
                or any(ord(ch) < 32 for ch in session_id)
                or not isinstance(runtime_home, str) or not os.path.isabs(runtime_home)):
            return None
        projects = (Path(runtime_home) / "projects").resolve(strict=True)
        supplied = Path(transcript_path).resolve(strict=True)
        if (supplied.name != session_id + ".jsonl" or not supplied.is_file()
                or projects not in supplied.parents):
            return None
        size = supplied.stat().st_size
        with supplied.open("rb") as handle:
            if since is not None:
                return _claude_evidence_since(handle, size, session_id, since)
            if size > MAX_CLAUDE_TRANSCRIPT_BYTES:
                handle.seek(size - MAX_CLAUDE_TRANSCRIPT_BYTES)
                handle.readline()  # discard a possibly partial first event
            raw = handle.read(MAX_CLAUDE_TRANSCRIPT_BYTES + 1)
        return claude_feedback_evidence(_transcript_events(raw), session_id)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _opencode_user_texts(session_id: str) -> tuple[list[str], list[str]] | None:
    """This OpenCode session's user texts from its own store: those a model reply follows, and those none does yet.
    ``None`` when the store cannot be read. A reply is something the model wrote (text, reasoning, a tool call); a turn
    that ended in an API error leaves an assistant row with none."""
    from attempt_view import normalize_opencode_db_row
    from opencode_runtime import read_session_parts
    stored = read_session_parts(session_id)
    if stored.get("state") != "observed":
        return None
    answered, waiting = [], []
    for part in stored["parts"]:
        for event in normalize_opencode_db_row(part, stored["generation"]):
            if event["type"] == "user":
                waiting.append((event["part"].get("text") or "", part.get("created")))
            elif event["type"] == "tool_use" or event["type"] in {"text", "reasoning"} and event["part"].get("text"):
                # A V1 part belongs to a message; one begun before the user's text is no reply to it.
                made = part.get("created")
                after = [item for item in waiting if None in (made, item[1]) or made >= item[1]]
                answered += [text for text, _made in after]
                waiting = [item for item in waiting if item not in after]
    return answered, [text for text, _made in waiting]


def conversation_evidence(harness: str, session_id: str, record: dict, storage_recipient: str, *,
                          cwd: str = "", since: float | None = None) -> dict[str, Any] | None:
    """What a session's own stored conversation says of ``record``; ``None`` when it cannot be read.
    ``since``: a Claude transcript is read from that moment on, not its tail alone.

    ``cwd`` is the folder its registry row names; the transcript stays in the folder the session
    started in, so a route launched from a worktree is looked up by the session id instead."""
    if harness == "claude":
        from claude_project_dir import resolve_session_transcript
        runtime_home = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
        transcript, reason = resolve_session_transcript(
            session_id, cwd, expected_cwd=cwd, runtime_home=runtime_home) if os.path.isabs(cwd) else (None, None)
        if transcript is None and reason is None:
            from tidy_transcripts import locate_transcript
            transcript = locate_transcript("claude", session_id)
        return None if transcript is None else claude_transcript_evidence(
            transcript_path=transcript, session_id=session_id, runtime_home=runtime_home, since=since)
    texts = _opencode_user_texts(session_id) if harness == "opencode" else None
    return None if texts is None else {
        "harness": harness, "session_id": session_id, "source": SOURCE_BY_HARNESS[harness],
        **{key: delivered_in(part, record, storage_recipient) for key, part in zip(("bindings", "unanswered"), texts)}}


def opencode_messages_evidence(messages: Any, session_id: str,
                               expected_messages: Any = None) -> dict[str, Any] | None:
    """Translate only an exact expected carrier body in this session's native history.

    A marker is a correlation label, so its presence in arbitrary user text is
    not receipt evidence. Callers provide the exact body they handed to the
    native carrier and the identities that body was meant to carry.

    A body the handed rows show no model reply after is looked up in the session's own store
    (OpenCode 2 hands over its user messages alone); a store that cannot be read withholds nothing.
    """
    if not isinstance(session_id, str) or not session_id or not isinstance(messages, list):
        return None
    expected: dict[str, set[tuple[str, str]]] = {}
    if isinstance(expected_messages, list):
        for item in expected_messages:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            pairs = item.get("bindings")
            if not isinstance(text, str) or not isinstance(pairs, (list, tuple, set)):
                continue
            exact_lines = set(OPENCODE_MARKER_LINE_RE.findall(text))
            for pair in pairs:
                if (isinstance(pair, (list, tuple)) and len(pair) == 2
                        and isinstance(pair[0], str) and isinstance(pair[1], str)
                        and (pair[0], pair[1]) in exact_lines):
                    expected.setdefault(text, set()).add((pair[0], pair[1]))
    texts, answered, waiting, failed = [], [], [], False
    for row in messages:
        if not isinstance(row, dict):
            continue
        info = row.get("info")
        if not isinstance(info, dict) or info.get("sessionID") != session_id:
            continue
        if info.get("role") == "assistant":
            replied = any(isinstance(part, dict) and (part.get("type") == "tool" or part.get("type") in {
                "text", "reasoning"} and part.get("text")) for part in row.get("parts") or ())
            failed = bool(info.get("error")) and not replied
            if replied:
                answered, waiting = answered + waiting, []
        if info.get("role") != "user":
            continue
        message = row.get("message")
        text = (_text_content(message.get("content")) if isinstance(message, dict)
                else _text_content(row.get("parts")))
        if text in expected:
            texts.append(text)
            waiting.append(text)
    if waiting and not failed:
        stored = _opencode_user_texts(session_id)
        answered += [text for text in waiting if stored is None or text not in stored[1]]
        waiting = [text for text in waiting if text not in answered]
    bindings, unanswered = (sorted({pair for text in part for pair in expected[text]}) for part in (answered, waiting))
    return {"harness": "opencode", "session_id": session_id,
            "source": "opencode-session-messages", "bindings": bindings, "unanswered": unanswered,
            "legacy_texts": texts}


def codex_queue_evidence(*, endpoint: str | Path, session_id: str,
                         delivery_id: str, expected_message: str | tuple[str, ...],
                         timeout: float = 5.0, session: Any = None) -> dict[str, Any] | None:
    """Translate Codex's exact consumed client-message observation; a notice is asked for by its receipt markers."""
    try:
        import codex_queue_delivery
        turn = codex_queue_delivery._known_consumed(
            Path(endpoint), session_id, delivery_id, timeout=timeout,
            strict_history=True, expected_message=expected_message, session=session)
        if turn is None:
            return _evidence("codex", session_id, "codex-native-queue", [])
        items = turn.get("items")
        texts = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("type") == "userMessage":
                    texts.append(_text_content(item.get("content")))
        evidence = _evidence("codex", session_id, "codex-native-queue", texts)
        evidence["receiving_turn"] = {"thread_id": session_id, "turn_id": turn.get("id"),
                                      "status": turn.get("status")}
        return evidence
    except (OSError, ValueError, RuntimeError):
        return None


def codex_consumed_evidence(*, session_id: str, client_message_id: str,
                            confirmed_client_message_id: str,
                            expected_message: str) -> dict[str, Any] | None:
    """Translate the queue sender's exact ``consumed`` result.

    Callers pass the same client id and receipt markers (a line each) used by the strict
    native history check that produced ``status=consumed``. Queue acceptance alone
    must never call this translator.
    """
    if (not session_id or not client_message_id
            or confirmed_client_message_id != client_message_id
            or not isinstance(expected_message, str)):
        return None
    return _evidence("codex", session_id, "codex-native-queue", [expected_message])


def _legacy_completion_match(root: Path, storage: str, session_id: str,
                             record: dict, text: str) -> bool:
    matches = list(LEGACY_COMPLETION_RE.finditer(text))
    if len(matches) != 1 or record.get("recipient_kind") != "claude-parent-runtime":
        return False
    state, attempt_id, _armed, status, revision, row_digest, _reason, action = matches[0].groups()
    if (record.get("attempt_ids") != [attempt_id]
            or (record.get("row_revisions") or {}).get(attempt_id) != revision):
        return False
    receipt = record.get("receipt")
    if not isinstance(receipt, dict):
        return False
    children = receipt.get("children")
    if not isinstance(children, list) or len(children) != 1 or not isinstance(children[0], dict):
        return False
    child = children[0]
    if (child.get("attempt_id") != attempt_id or child.get("status") != status
            or child.get("required_action") != action
            or child.get("delivery_classification") != state
            or receipt.get("delivery_classification") != state):
        return False
    jobs_value = receipt.get("job_registry")
    if not isinstance(jobs_value, str) or not jobs_value:
        return False
    try:
        from dispatch_completion_join import (
            child_row_revision, current_attempt_row, pending_record_identity,
            unseal_delivery_receipt,
        )
        from dispatch_seat_handover import effective_parent, effective_parent_harness
        jobs = Path(jobs_value).expanduser().resolve(strict=True)
        if jobs.parent != Path(root).resolve():
            return False
        row = current_attempt_row(jobs, attempt_id)
        if (row is None or row.status != status
                or row.metadata.get("parent_sid") != storage
                or row.metadata.get("parent_completion_delivery") != record.get("recipient_kind")
                or row.metadata.get("delivery_id") != record.get("delivery_id")
                or row.metadata.get("delivery_receipt_digest") != record.get("receipt_digest")
                or row.metadata.get("delivery_row_revision") != revision
                or child_row_revision(row) != revision
                or hashlib.sha256(row.raw.encode("utf-8")).hexdigest() != row_digest
                or effective_parent(row.metadata, jobs) != session_id
                or effective_parent_harness(row.metadata, jobs) != "claude"):
            return False
        encoded = row.metadata.get("delivery_receipt_b64")
        if not isinstance(encoded, str) or unseal_delivery_receipt(encoded) != receipt:
            return False
        route_id, route_node, parent_attempt_id = pending_record_identity(row.metadata, jobs)
        identity = pending.received_ack_identity(record, storage, record["delivery_id"])
        return (identity.get("route_id") == route_id
                and identity.get("route_node") == route_node
                and identity.get("parent_attempt_id") == parent_attempt_id)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, pending.PendingDeliveryError):
        return False


def legacy_claude_receipt_bindings(root: str | Path, recipient_kind: str,
                                   session_id: str, records: list[dict],
                                   evidence: dict | None) -> dict[tuple[str, str], tuple[str, str]]:
    """Bind marker-free feedback only when one complete current record matches.

    New output always carries a marker. This read-only compatibility path is
    limited to native Stop feedback and requires unique full-record matching;
    partial attempts, stale rows and duplicate candidates remain unknown.
    """
    if (not isinstance(evidence, dict) or evidence.get("harness") != "claude"
            or evidence.get("source") != "claude-transcript"
            or evidence.get("session_id") != session_id):
        return {}
    texts = evidence.get("legacy_texts")
    if not isinstance(texts, list):
        return {}
    candidates = []
    for record in records:
        storage = record.get("_storage_key") or session_id
        if (record.get("recipient_kind") != recipient_kind
                or not isinstance(record.get("delivery_id"), str)):
            continue
        candidates.append((storage, record))
    result: dict[tuple[str, str], tuple[str, str]] = {}
    for text in texts:
        matches = []
        for storage, record in candidates:
            if recipient_kind != "claude-parent-runtime":
                continue
            if _legacy_completion_match(Path(root), storage, session_id, record, text):
                matches.append((storage, record))
                continue
            receipt = record.get("receipt")
            if not isinstance(receipt, dict) or receipt.get("kind") not in {
                    "supervision", "human-gate", "notice"}:
                continue
            try:
                from dispatch_session_sweep import _bounded_receipt_text
                import notice_text
                rendered = {_bounded_receipt_text(record, lang) for lang in notice_text.LANGUAGES}
                if receipt.get("kind") == "supervision":
                    from dispatch_supervision import CONTINUED_KEY, continue_for_parent
                    try:
                        continued = continue_for_parent(
                            record, session_id=session_id, recipient_kind=recipient_kind)
                    except (OSError, RuntimeError, TypeError, ValueError):
                        continued = None
                    if continued:
                        rendered.update(_bounded_receipt_text({**record, CONTINUED_KEY: continued}, lang)
                                        for lang in notice_text.LANGUAGES)
                if any(value and value in text for value in rendered):
                    matches.append((storage, record))
            except (KeyError, TypeError, ValueError, RuntimeError):
                continue
        unique = {(storage, record["delivery_id"]): (storage, record)
                  for storage, record in matches}
        if len(unique) != 1:
            continue
        (storage, delivery_id), (_storage, record) = next(iter(unique.items()))
        try:
            result[(storage, delivery_id)] = (
                delivery_id, binding_digest(record, storage))
        except (KeyError, TypeError, ValueError, pending.PendingDeliveryError):
            continue
    return result


def claimed_send_current(root, storage, record, claim_owner, harness, session, *, jobs=None,
                         claim_states=("claimed",)):
    """Fresh authority for a first write; historical receipt settlement is separate.

    Call after semantic/native work, for every actual output member. Parsed
    read contexts are deliberately not authority at the transport boundary.
    """
    from dispatch_seat_handover import record_for_session
    try:
        delivery_id = record["delivery_id"]
        identity = record.get(IDENTITY_KEY) or pending.received_ack_identity(record, storage, delivery_id)
        fresh = pending.read(Path(root), storage, delivery_id)
        if (fresh is None or pending.received_ack_identity(fresh, storage, delivery_id) != identity
                or fresh.get("state") not in claim_states or fresh.get("claim_owner") != claim_owner
                or not pending.claim_is_live(fresh)):
            return False
        if jobs is None:
            from dispatch_session_sweep import record_jobs
            jobs = record_jobs(Path(root), fresh)
            if jobs is None and (fresh.get("receipt") or {}).get("job_registry"):
                return False
        if not record_for_session(fresh, None, storage_key=storage,
                harness=harness, session=session, jobs=jobs):
            return False
        fence = pending.read_submission_fence(Path(root), storage, delivery_id,
            expected_identity=pending.submission_fence_identity(fresh, session))
        return fence is None or fence.get("state") == "not-accepted"
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return False


def release_unsubmitted_claim(root, storage, record, claim_owner, session, **kwargs):
    """Return only the unchanged owned first-write claim through the store CAS."""
    try:
        identity = record.get(IDENTITY_KEY) or pending.received_ack_identity(
            record, storage, record["delivery_id"])
        fresh = pending.read(Path(root), storage, record["delivery_id"])
        if (fresh is None or fresh.get("state") != "claimed"
                or fresh.get("claim_owner") != claim_owner
                or pending.received_ack_identity(fresh, storage, record["delivery_id"]) != identity):
            return None
        return pending.release_claim(Path(root), storage, record["delivery_id"],
            claim_owner=claim_owner,
            expected_identity=identity,
            unsubmitted_to=session, **kwargs)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None


def _waits_with_its_prompt(record: dict, evidence: dict) -> bool:
    """Whether this conversation's prompt hook put the record into a prompt that is not written yet.

    Claude Code runs that hook when a prompt is typed, or for one after another of those that waited together, and
    writes the prompts and what the hooks added only when it takes them: at a tool's end, or with the next turn
    (12-23: up to 25 minutes later). Until then the record is as good as there. A later prompt may pass the waiting
    one by a turn (6 of 11,690), and it is written in that turn or at its end: a second later turn without it shows
    that its prompt was dropped."""
    timeline = record.get(pending.TIMESTAMP_PROVENANCE_FIELD) or {}
    return (record.get("state") == "sent-ambiguous" and timeline.get("last_send_source") == PROMPT_SEND_SOURCE
            and str(timeline.get("last_send_event_id")).startswith(str(evidence.get("session_id")) + ":")
            and evidence.get("passed_at", "~") <= str(timeline.get("last_send_at_utc")))


def settle_native_receipt(root: str | Path, storage_recipient: str,
                          receiving_harness: str, receiving_session: str,
                          record: dict, evidence: dict | None, *,
                          acked_by: str) -> dict[str, Any]:
    """Return receipt observation and settlement independently.

    A write failure after exact receipt verification returns ``received=True``
    and ``settled=False`` so another carrier suppresses its send and a later
    natural pass can retry only the CAS. A receipt no model reply follows yet
    returns the same, for the same reasons. Identity changes remain unrecognized.
    """
    result = {"received": False, "settled": False, "reason": "native-receipt-absent"}
    delivery_id = record.get("delivery_id") if isinstance(record, dict) else None
    if not isinstance(delivery_id, str):
        result["reason"] = "delivery-identity-invalid"
        return result
    try:
        identity = pending.received_ack_identity(record, storage_recipient, delivery_id)
        if record.get("claim_authority") not in pending.CLAIM_AUTHORITIES:
            result["reason"] = "delivery-was-never-claimed"
            return result
        expected_source = SOURCE_BY_HARNESS.get(receiving_harness)
        if (not isinstance(evidence, dict) or not expected_source
                or evidence.get("harness") != receiving_harness
                or evidence.get("session_id") != receiving_session
                or evidence.get("source") != expected_source):
            result["reason"] = "native-evidence-unknown"
            return result
        bindings = evidence.get("bindings")
        expected_binding = (delivery_id, hashlib.sha256(_canonical(identity)).hexdigest())
        if not isinstance(bindings, (list, tuple, set)) or expected_binding not in bindings:
            if expected_binding in (evidence.get("unanswered") or ()):
                result.update(received=True, reason=UNANSWERED)
            elif _waits_with_its_prompt(record, evidence):
                result.update(received=True, reason=WAITING)
            return result
        current = pending.read(Path(root), storage_recipient, delivery_id)
        if current is None or pending.received_ack_identity(
                current, storage_recipient, delivery_id) != identity:
            result["reason"] = "delivery-identity-changed"
            return result
        result.update(received=True, reason="native-receipt-verified")
        try:
            settled = pending.ack_received(
                Path(root), storage_recipient, delivery_id,
                expected_identity=identity, acked_by=acked_by)
            result["settled"] = settled.get("state") == "acked"
            result["reason"] = ("native-receipt-settled" if result["settled"]
                                else "native-receipt-terminal")
        except OSError:
            result["reason"] = "native-receipt-ack-write-failed"
        except pending.PendingDeliveryError as exc:
            # A concurrent identity replacement is stale evidence; otherwise
            # the exact receipt remains valid even if the CAS needs recovery.
            latest = pending.read(Path(root), storage_recipient, delivery_id)
            if (latest is None or pending.received_ack_identity(
                    latest, storage_recipient, delivery_id) != identity):
                result.update(received=False, reason="delivery-identity-changed")
            else:
                result["reason"] = str(exc)
        return result
    except (OSError, ValueError, TypeError, pending.PendingDeliveryError):
        result["reason"] = "native-receipt-identity-unavailable"
        return result
