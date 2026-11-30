"""The Fleet owner-note editor and its view of the shared correction receipt."""
from dataclasses import dataclass, field, replace
from pathlib import Path
import time
import uuid

from ..config import ui_text
from .grid import cell_width, clip_cells


@dataclass(frozen=True)
class Target:
    route: str
    jobs: str
    attempt: str
    harness: str
    identity: str


@dataclass(frozen=True)
class Draft:
    target: Target
    request_id: str = field(default_factory=lambda: "fleet-" + uuid.uuid4().hex)
    text: str = field(default="", repr=False)
    cursor: int = 0


@dataclass(frozen=True)
class Receipt:
    target: Target
    request_id: str
    state: str = "pending"
    at: str = ""
    reason: str = ""


def _input_api():
    from .timeline import _utility
    return _utility("dispatch_owner_input")


def target_for(jobs, metadata, record):
    """Use the selected registry owner and its verified route projection."""
    meta = metadata or {}
    route = meta.get("owner_route_id") or meta.get("route_id")
    route_hash = meta.get("owner_route_hash") or meta.get("route_hash")
    if (not jobs or not meta.get("attempt_id") or not meta.get("supervisor_lease_nonce")
            or (meta.get("worker_type"), meta.get("dispatch_depth")) != ("owner", "1")
            or meta.get("attempt_schema_version") != "2"
            or meta.get("harness") not in {"claude", "codex", "opencode"}
            or not route or not route_hash or record.get("route_id") != route
            or record.get("route_hash") != route_hash):
        return None
    return Target(route, str(jobs), meta["attempt_id"], meta["harness"],
                  _input_api().target_identity(meta))


def receipt_for(state, route):
    return next((receipt for receipt in getattr(state, "owner_receipts", ())
                 if receipt.target.route == route), None)


def set_receipt(state, receipt):
    others = tuple(item for item in state.owner_receipts if item.target.route != receipt.target.route)
    return replace(state, owner_receipts=(*others, receipt))


def edit(state, key):
    from .state import question_char_after, question_char_before, question_line_end, question_line_start

    draft = state.owner_note
    text, cursor = draft.text, draft.cursor
    if key in ("escape", "esc"):
        return replace(state, owner_note=None), ()
    if key in ("enter", "\n"):
        if not text.strip():
            return state, ()
        receipt = Receipt(draft.target, draft.request_id)
        return set_receipt(replace(state, owner_note=None), receipt), (("owner-note.submit", receipt, text),)
    if key in ("left", "right", "home", "end", "text-start", "text-end"):
        move = {"left": question_char_before, "right": question_char_after,
                "home": question_line_start, "end": question_line_end,
                "text-start": question_line_start, "text-end": question_line_end}[key]
        cursor = move(text, cursor)
    elif key == "backspace":
        start = question_char_before(text, cursor)
        text, cursor = text[:start] + text[cursor:], start
    elif key == "delete":
        text = text[:cursor] + text[question_char_after(text, cursor):]
    elif key == "newline" or str(key).startswith(("text:", "paste-part:")):
        added = "\n" if key == "newline" else key.split(":", 1)[1]
        text, cursor = text[:cursor] + added + text[cursor:], cursor + len(added)
        if len(text.encode("utf-8")) > 65536:
            return state, ()
    return replace(state, owner_note=replace(draft, text=text, cursor=cursor)), ()


def run_action(effect, model):
    """Translate one explicit submit or selected refresh to the existing correct API."""
    kind, receipt, *args = effect
    target = receipt.target
    jobs = Path(target.jobs)
    api = _input_api()
    submitting = kind == "owner-note.submit"
    try:
        if submitting:
            row = next((row for row in getattr(model, "routes", ()) if row.get("id") == target.route), {})
            current = row.get("owner_note_target")
            if current is not None and current != target:
                return replace(receipt, state="undelivered", reason="changed")
            observation = api.submit(jobs, target.attempt, args[0], receipt.request_id,
                                     expected_live_target=target.identity)
        else:
            observation = api.inspect(jobs, target.attempt)
    except api.InputError as exc:
        if submitting:
            changed = str(exc) in {"owner-input-target-changed", "correction-target-not-owner"}
            return replace(receipt, state="undelivered", reason="changed" if changed else "")
        return replace(receipt, state="unconfirmed")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # A storage error can follow admission. Only a later read may resolve it.
        return replace(receipt, state="unconfirmed")
    return _observe(receipt, observation)


def _observe(receipt, observation):
    request = next((item for item in observation.get("requests", ())
                    if item.get("id") == receipt.request_id), None)
    if request is None:
        return replace(receipt, state="undelivered")
    seen = request.get("delivery_observation", request.get("state"))
    if seen in {"accepted", "turn-completed"}:
        events = request.get("events", ())
        event = next((item for item in reversed(events) if item.get("state") == "accepted"),
                     events[-1] if events else {})
        try:
            when = time.strftime("%H:%M", time.localtime(event["time"]))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return replace(receipt, state="unconfirmed")
        return replace(receipt, state="received", at=when)
    state = {"queued": "pending", "sending": "pending", "undelivered": "undelivered",
             "delivery-unknown": "unknown"}.get(seen, "unconfirmed")
    return replace(receipt, state=state)


def latest_receipt(target):
    """Restore the latest Fleet receipt for the displayed attempt."""
    try:
        observation = _input_api().inspect(Path(target.jobs), target.attempt)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
    request = next((item for item in reversed(observation["requests"])
                    if item["id"].startswith("fleet-")), None)
    if request is not None:
        return _observe(Receipt(target, request["id"]), observation)
    return None


def word(name, **fields):
    return ui_text("fleet.owner_note." + name, **fields)


def status(receipt):
    if receipt is None:
        return ()
    state = "unknown" if receipt.state == "unconfirmed" else receipt.state
    key = {"pending": "lvl_y", "received": "done", "undelivered": "lvl_r", "unknown": "dim"}[state]
    suffix = word("changed") if receipt.reason == "changed" else ""
    return ((word(state, time=receipt.at) + suffix, key),)


def draw_popup(grid, draft):
    from .pages import _outline
    from .state import question_answer_row, question_answer_rows, question_shown_text

    width, height = min(64, grid.cols - 4), min(9, grid.rows - 4)
    if width < 10 or height < 6:
        return
    x, y = (grid.cols - width) // 2, (grid.rows - height) // 2
    right = x + width - 2
    for line in range(y, y + height):
        grid.fill(x, x + width, line, " ", tint=236)
    _outline(grid, x, y, width, height, "line")
    title = f" {word('action')} · {draft.target.harness} · {draft.target.attempt[:12]} "
    grid.put(x + 2, y, clip_cells(title, width - 4), "hdr_key", limit=right)
    timing = word("active_turn" if draft.target.harness == "codex" else "next_turn")
    grid.put(x + 2, y + 1, clip_cells(timing, width - 4), "dim", tint=236, limit=right)
    body = question_shown_text(draft.text)
    rows = question_answer_rows(body, width - 5)
    active = question_answer_row(rows, draft.cursor)
    count = height - 4
    offset = max(0, active - count + 1)
    for index, (start, end) in enumerate(rows[offset:offset + count], start=offset):
        line = y + 2 + index - offset
        grid.put(x + 2, line, body[start:end], "soft", tint=236, limit=right)
        if index == active:
            caret = x + 2 + cell_width(body[start:draft.cursor])
            grid.put(caret, line, body[draft.cursor:draft.cursor + 1].replace("\n", "") or "▏",
                     "chip_on", tint=236, limit=right)
    grid.put(x + 2, y + height - 2, "Enter · Esc", "dim", tint=236, limit=right)
