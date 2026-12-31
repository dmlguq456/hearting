"""Peer steward: peer message rows, prompt results and what a window's screen shows.

Split out of `peer-steward.py`, which re-exports every name defined here.
"""
import errno
import json
import re
import time

from dispatch_contract import resolve_agent_home, resolve_dispatch_state_root

from peer_steward_base import (
    _plain, _screen_lines, _tmux_surface, peer_message,
)

_PEER_STATUS_MAX_ROWS = 20
_PEER_STATUS_MAX_THREADS = 8
_PEER_STATUS_RPC_TIMEOUT = 0.25
_PEER_STATUS_RPC_BUDGET = 1.0


def _peer_status_codex_observer():
    """Read-only Codex queue/turn observer, cached per thread within one status call.

    Nothing is resolved or connected until the first Codex row asks.
    """
    import codex_queue_delivery
    cache = {}
    state = {"endpoint": None, "error": None, "session": None, "deadline": None, "ready": False}

    def prepare():
        state["ready"] = True
        try:
            from codex_queue_dispatch import resolve_queue_socket
            state["endpoint"] = resolve_queue_socket()
        except Exception as exc:  # noqa: BLE001 - status never fails on observation
            state["error"] = getattr(exc, "reason", None) or type(exc).__name__
            return
        state["deadline"] = time.monotonic() + _PEER_STATUS_RPC_BUDGET
        state["session"] = codex_queue_delivery.DeliverySession(
            state["endpoint"], timeout=_PEER_STATUS_RPC_TIMEOUT, deadline=state["deadline"])

    def observe(thread_id):
        if thread_id in cache:
            return cache[thread_id]
        if not state["ready"]:
            prepare()
        if state["error"] is not None:
            outcome = (None, None, state["error"])
        elif len(cache) >= _PEER_STATUS_MAX_THREADS:
            outcome = (None, None, "observation-cap")
        else:
            try:
                queued = codex_queue_delivery.list_queue(
                    state["endpoint"], thread_id, timeout=_PEER_STATUS_RPC_TIMEOUT,
                    session=state["session"], deadline=state["deadline"])
                turn = codex_queue_delivery._latest_turn(
                    state["endpoint"], thread_id, timeout=_PEER_STATUS_RPC_TIMEOUT,
                    session=state["session"])
                outcome = (queued, turn, None)
            except Exception as exc:  # noqa: BLE001
                outcome = (None, None, getattr(exc, "reason", None) or type(exc).__name__)
        cache[thread_id] = outcome
        return outcome

    def close():
        if state["session"] is not None:
            state["session"].close()

    return observe, close


def _peer_recipient_state(row):
    """`bound` (an exact receiver), `retrying` (a registered name the runner looks up again), else `unresolved`.

    The runner looks a name-only row up again on every pass, and gives a new window its first input
    by the process it was sent to, before that window names a session. A window-bound row without
    that process, or one already refused (`target-identity-changed`, ambiguous), is not delivered."""
    if peer_message.pending_delivery_recipient(row) is not None:
        return "bound"
    if peer_message.pending_first_input_process(row) and not row.get("first_input_closed"):
        return "bound"
    receipt = row.get("receipt") or ""
    if (peer_message._unresolved_target(row.get("to")) and not row.get("bound_to")
            and receipt != "target-identity-changed" and "ambiguous" not in receipt):
        return "retrying"
    return "unresolved"


def _peer_status_rows(sid, harness, target=None):
    """The caller's own unreceived peer messages, newest 20, with read-only Codex facts."""
    if not sid or not harness:
        return [], 0
    sender = {"harness": harness, "session_id": sid}
    rows = [row for row in peer_message._pending_rows(sender=sender)
            if peer_message._same_transfer_session(row.get("from"), sender)]
    if target is not None:
        def matches(row):
            to = peer_message.pending_delivery_recipient(row) or row.get("to") or {}
            return target in (to.get("name"), to.get("pane_id"), to.get("session_id"),
                              f"{to.get('harness')}:{to.get('session_id')}")
        rows = [row for row in rows if matches(row)]
    rows.sort(key=lambda row: (row.get("created") or 0, row.get("ref") or ""))
    omitted = max(0, len(rows) - _PEER_STATUS_MAX_ROWS)
    rows = rows[omitted:]
    observe, close = _peer_status_codex_observer()
    now = time.time()
    result = []
    try:
        for row in rows:
            recipient = peer_message.pending_delivery_recipient(row) or row.get("to") or {}
            entry = {
                "ref": row["ref"],
                "to": {"harness": recipient.get("harness"),
                       "session_id": recipient.get("session_id"),
                       "name": recipient.get("name")},
                "state": row.get("state"), "receipt": row.get("receipt"),
                "age_s": max(0, int(now - (row.get("created") or now))),
                "steer": False,
                "confirming": _peer_recipient_state(row) == "retrying",
            }
            if recipient.get("harness") == "codex" and recipient.get("session_id"):
                entry["steer"] = bool(peer_message._codex_steer_eligible(row))
                queued, turn, reason = observe(recipient["session_id"])
                client_id = "delivery-peer-" + row["ref"]
                codex = {"queue": "unknown", "turn": None, "turn_id": None,
                         "hearting_items": None, "other_items": None, "reason": reason}
                if queued is not None:
                    owners = [item.get("clientUserMessageId") for item in queued]
                    hearting = sum(isinstance(o, str) and o.startswith("delivery-") for o in owners)
                    codex.update(queue="present" if client_id in owners else "absent",
                                 hearting_items=hearting, other_items=len(owners) - hearting)
                    status = turn.get("status") if isinstance(turn, dict) else None
                    turn_id = turn.get("id") if isinstance(turn, dict) else None
                    codex.update(turn=status if isinstance(status, str) else None,
                                 turn_id=turn_id if isinstance(turn_id, str) else None)
                entry["codex"] = codex
            result.append(entry)
    finally:
        close()
    return result, omitted


def _peer_status_line(entry):
    to = entry["to"]
    line = (f"peer-message ref={entry['ref']} to={to.get('harness') or '-'}:"
            f"{to.get('name') or to.get('session_id') or '-'} state={entry['state']} "
            f"receipt={entry['receipt'] or '-'} age={entry['age_s']}s "
            f"steer={'yes' if entry['steer'] else 'no'}")
    if entry.get("confirming"):
        line += " recipient=confirming"
    codex = entry.get("codex")
    if codex:
        line += (f" queue={codex['queue']} turn={codex['turn'] or '-'} "
                 f"turn_id={codex['turn_id'] or '-'} "
                 f"hearting={'-' if codex['hearting_items'] is None else codex['hearting_items']} "
                 f"other={'-' if codex['other_items'] is None else codex['other_items']}")
        if codex["reason"]:
            line += f" reason={codex['reason']}"
    return line


_PROMPT_VERIFY_TIMEOUT_MS = 8000      # bounded native /clear command invocation
# Queued is ordinary acceptance (exit 0); the printed `prompted=` word tells it from receipt.
_PROMPT_EXIT = {"true": 0, "failed": 1, "queued": 0, "unverified": 5}
_PROMPT_LEDGER_STATUS = {"true": "sent", "failed": "failed", "queued": "unknown", "unverified": "unknown"}


def _herdr_prompt_payload(stdout, stderr):
    for stream in (stdout, stderr):
        try:
            candidate = json.loads(stream)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(candidate, dict):
            return candidate
    return None


# `execve` failures happen before the child runs, so they typed nothing. Any
# other `OSError` (EPIPE/ECONNRESET on the pipe, an unknown errno) may have
# already delivered the prompt and must stay ambiguous.
_EXEC_NEVER_STARTED_ERRNOS = frozenset(
    value for value in (getattr(errno, name, None) for name in
                        ("ENOENT", "EACCES", "ENOTDIR", "ENOEXEC"))
    if value is not None)


def _tmux_prompt(target, text, *, wait, timeout_ms, start_aware=False):
    """`_herdr_prompt` for a tmux pane: one paste and Enter, then (``wait``) the turn start."""
    tmux = _tmux_surface(target)
    if tmux is None:
        return None, ({"error": {"code": "herdr-not-started"}} if start_aware else None)
    rc, payload = tmux.prompt(target, text)
    if rc is None:
        return None, (payload if start_aware else None)
    if rc != 0 or not wait:
        return rc, payload
    waited = tmux.wait_agent(target, ("working",), timeout_ms)
    if isinstance(waited, dict) and waited.get("result"):
        return 0, waited
    return 1, waited if isinstance(waited, dict) else {"error": {"code": "timeout"}}


_FORM_TOKENS = ("esctocancel", "entertoselect", "entertoconfirm", "doyouwanttoproceed",
                "tab/arrowkeys", "arrowkeystonavigate")
_CODEX_LOCATION_TOKENS = (
    "whereshouldthenewconversationrun", "whereshouldtheforkedconversationrun",
    "usecurrentgitworktree", "keepusingthecurrentworkingdirectory", "createnewgitworktree",
)
_NATIVE_TRUST_TOKENS = {
    "codex": ("trustthisfolder", "trustthisworkspace", "doyoutrustthisproject"),
    "claude": ("trustthisfolder", "trustthisproject", "doyoutrustthecontentsofthisfolder"),
    "opencode": ("trustthisfolder", "trustthisproject", "doyoutrustthisproject"),
}


def _blocking_screen(harness, lines, *, window=15):
    """Return the existing wait reason for a visibly active native form.

    Unknown/unreadable content is deliberately non-blocking. Codex's hook
    review is recognized only as the standalone top-origin TUI view; quoted
    transcript text and a composer following the quote are not a form.
    """
    if isinstance(lines, str):
        lines = _screen_lines(lines)
    if not isinstance(lines, (list, tuple)):
        return None
    rendered = []
    for line in lines:
        value = _plain(line) if isinstance(line, list) else str(line)
        rendered.append(value.rstrip())
    while rendered and not rendered[-1].strip():
        rendered.pop()
    meaningful = [line for line in rendered if line.strip()]
    if not meaningful:
        return None
    flat_bottom = "".join("".join(meaningful[-window:]).split()).lower()
    harness = str(harness or "").lower()
    if harness == "codex":
        normalized = ["".join(line.split()).lower() for line in meaningful]
        title = normalized[0].strip("─━│╭╮╰╯┌┐└┘")
        if title == "hooksneedreview" and len(normalized) > 1:
            # This dialog owns the top of the cleared TUI. Its rows may wrap
            # and may include progress/error text before the three options.
            count = re.fullmatch(r"\d+hooks?(?:isnew|arenew)orchanged\.?", normalized[1])
            option_rows = []
            for index, row in enumerate(normalized[2:], start=2):
                option_rows.append((index, re.sub(r"^(?:[❯›>])?(?:[123][.)])?", "", row)))
            labels = ("reviewhooks", "trustallandcontinue", "continuewithouttrusting")
            positions = []
            cursor = 0
            for label in labels:
                found = next((i for i in range(cursor, len(option_rows))
                              if option_rows[i][1].startswith(label)), None)
                positions.append(found)
                if found is not None:
                    cursor = found + 1
            if count and all(pos is not None for pos in positions):
                third = positions[-1]
                tail = "".join(row for _index, row in option_rows[third + 1:])
                # Only the wrapped parenthetical and the native keymap footer
                # may follow the final choice in the standalone view.
                tail = tail.replace("(hookswon'trun)", "")
                if (not tail or tail.startswith("won'trun)") or "entertoconfirm" in tail
                        or "enterselect" in tail or "escskip" in tail):
                    return "native-trust-wait"

        # The /new and /fork picker is a bottom-pane popup that replaces the
        # composer while open. A composer row (Codex `›`, or `❯`) below the
        # title means the title is a transcript quote, not the live popup.
        active_rows = normalized[-window:]
        menu_choices = ("usecurrentgitworktree", "keepusingthecurrentworkingdirectory",
                        "createnewgitworktree")

        def composer_row(row):
            return (row[:1] in ("›", "❯") and len(row) > 1
                    and not any(choice in row for choice in menu_choices))

        live_composer = composer_row(active_rows[-1])
        location_title = next((i for i, row in enumerate(active_rows)
                               if "whereshouldthenewconversation" in row
                               or "whereshouldtheforkedconversation" in row), None)
        if location_title is not None:
            area_rows = active_rows[location_title:]
            area = "".join(area_rows)
            if (not any(composer_row(row) for row in area_rows[1:])
                    and any(token in area for token in menu_choices)):
                return "form-open"
    else:
        live_composer = False
    if not live_composer and any(token in flat_bottom for token in _FORM_TOKENS):
        return "form-open"
    if any(token in flat_bottom for token in _NATIVE_TRUST_TOKENS.get(harness, ())):
        return "native-trust-wait"
    return None


def _codex_location_menu(lines):
    """Recognize Codex new/fork location forms after ANSI and line-wrap removal."""
    if isinstance(lines, str):
        lines = _screen_lines(lines)
    if not isinstance(lines, (list, tuple)):
        return False
    flat = "".join("".join(_plain(line) if isinstance(line, list) else str(line)
                          for line in lines).split()).lower()
    return any(token in flat for token in _CODEX_LOCATION_TOKENS)


def _selected_jobs_path():
    """Return the selected dispatch registry used by all readiness authority."""
    return resolve_dispatch_state_root(resolve_agent_home()) / "jobs.log"
