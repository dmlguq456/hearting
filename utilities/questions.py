#!/usr/bin/env python3
"""Register a question, read the shared board, or answer the exact selected request.

``hearting run questions ask TEXT`` registers an explicit private message question
for this interactive caller and returns immediately. Fleet or a nonempty answer
in this session completes that question; with choices, only a choice number or a
choice's own wording typed in the session does, and any other prompt stays an
ordinary prompt. A Fleet answer awaiting delivery is not replaced by a later prompt.
Native approvals keep their own surface.

``hearting run questions`` lists the same board Fleet's QUESTIONS view shows (one
shared projection, one count): each wait's question, choices and recommended answer,
who answers it now, and whether it is current, older or ownerless. A steward relays
that summary with the recommendation to its person through its own native question
surface; it never answers on the person's behalf.

A question goes on with its seat: once the session that asked it has ended, the first one its seat was
handed on to that has not is its owner here, gets the answer and closes it (``human_wait_state.message_holder``).
With none left it stands on every open window's panel, and the window that answers it gets the answer
(``human_wait_state.open_to_every_window``).

``hearting run questions close ID`` withdraws one of this session's own questions: only that
id closes, every other question and draft stays. A question whose holder ended (ownerless) can
also be closed by another session or by a person at a shell; who
closed it stays on its record, and an answer it has not received yet is withdrawn with it. While
the end cannot be verified the close is refused as that. Nothing closes by itself. An answer the
person gave that never reached this session does not hold the close; the output shows it.

``hearting run questions ask TEXT --choice A --choice B --multi`` lets several be chosen
(12-11): ``answer ID --choice 1 --choice 3`` sends them, as the panel's popup and Fleet do,
and so do several numbers typed in the session ("1,3", "1 3").

``hearting run questions ask TEXT --about 3b9d8c8e`` says which page handed over with
``hearting show`` the question is about, by its id or name (repeat for several). Where Cairn is
set up, how the question stands goes there (``cairn_register.told``), so the page's card can say
it was answered in the session. A page that is not found leaves the question unasked; without a
Cairn setting the question is asked as ever and nothing is sent.

``hearting run questions answer ID ...`` sends the person's chosen answer through the
same selected-request path Fleet uses (``human_wait_state.submit_selected_response``):
S2 releases the route gate, S3 continues the blocked owner with a correction, S1 Codex
and OpenCode questions use their native reply. A wait without a reply surface (a Claude
native question, a legacy S4 marker) is reported with its reason and left for that session.
A registered question answered by the session that asked it (the person answered in that
conversation) just closes: the answer is not delivered back to that session.
A closed window's question answered by another session's command goes to that session; a
plain shell and Fleet, where no window would get the answer, leave it open and say so
(``human_wait_state.seen_from_no_window``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))

import human_wait_state as HWS  # noqa: E402

_CACHE_WAIT_SECONDS = 15.0
# The values of a sent answer its panel line shows: every one a several-choice answer can hold
# (eight choices and a note, 12-11; four before).
SENT_SHOWN = 9
_DELIVERED = {"applied", "received", "submitted"}
_KIND_LABEL = {"S1": "native question", "S2": "human gate", "S3": "blocked owner",
               "S4": "marked question"}
_OWNER_NOTE = {"successor": "successor", "none": "owner ended, no successor",
               "unknown": "owner unobserved"}


def _age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh" % (seconds // 3600)
    return "%dd %dh" % (seconds // 86400, seconds % 86400 // 3600)


def _late_board():
    """The last publication while a live producer's pass runs long, else None.

    Same rule as the panel's route rows (``late_route_view``): up to 600 seconds old, the
    producer's own idle cut. It only finds a question; an id it lacks may be newer than it,
    so it never counts as a complete observation."""
    view = HWS.cached_view(request=False, max_age=600.0)
    if view is None or not HWS._producer_running():
        return None
    return dict(view, complete=False)


def load_board(*, wait=None, wanted=None):
    """The shared projection Fleet reads, or None while it is unobserved.

    A missing or expired projection asks the existing producer for one pass and
    waits a bounded moment for its publication; it never computes a second view.
    ``wanted`` is the one id being answered: a marked question's (S4) own file says
    whether it is still open, so a late publication finds it at once. The other
    sources are read from the fresh projection, so they wait for it."""
    wait = _CACHE_WAIT_SECONDS if wait is None else wait
    deadline = time.monotonic() + max(0.0, wait)
    view = HWS.cached_view(request=True)
    if view is None and str(wanted or "").startswith("S4:"):
        # Only a question the late publication lists: one asked after it waits for the next
        # publication as before, instead of reading as a question that does not exist.
        late = _late_board()
        if late is not None and any(isinstance(item, dict) and item.get("id") == wanted
                                    for item in late.get("items") or ()):
            view = late
    while view is None and time.monotonic() < deadline:
        time.sleep(0.5)
        view = HWS.cached_view(request=False)
    return view


def _choice_label(choice):
    if isinstance(choice, dict):
        return str(choice.get("label") or choice.get("value") or "")
    return str(choice)


def _choice_value(choice):
    if isinstance(choice, dict):
        value = choice.get("value", choice.get("label"))
        return value if isinstance(value, str) else str(value)
    return str(choice)


def _registered(envelope):
    """A question a session registered with ``questions ask`` (its answer goes back as a message)."""
    return isinstance(envelope, dict) and (
        envelope.get("native_ref") or {}).get("transport") == "hearting-message-answer"


def _recommended(value, count):
    """A question's recommended choice index (0-based) or None; a several-choice question's several, a
    list (12-11). Anything out of range is no recommendation."""
    if type(value) is int:
        return value if 0 <= value < count else None
    if (isinstance(value, list) and value and len(set(value)) == len(value)
            and all(type(at) is int and 0 <= at < count for at in value)):
        return list(value)
    return None


def recommended_at(question, index):
    """Whether choice ``index`` (0-based) is recommended: the one, or one of a several-choice question's."""
    value = question.get("recommended") if isinstance(question, dict) else None
    return value == index if type(value) is int else isinstance(value, list) and index in value


def questions_of(envelope):
    """``[{id, question, choices, recommended}]`` from one selected request envelope.

    A registered question (``questions ask``) takes words beside its choices, as ``[value, text]`` or text
    alone (11-22): a native form keeps the schema's own ``is_other``. A question whose choices say
    something under their names also has ``descriptions`` (one per choice, ``""`` for none). One where
    several may be chosen (12-11) has ``multi: true`` and may recommend several (``recommended`` a list)."""
    registered = _registered(envelope)
    detail = envelope.get("detail") if isinstance(envelope, dict) else None
    listed = detail.get("questions") if isinstance(detail, dict) else None
    if isinstance(listed, list) and listed:
        out = []
        for question in listed:
            if not isinstance(question, dict) or question.get("id") is None:
                continue
            choices = question.get("choices") if isinstance(question.get("choices"), list) else []
            recommended = question.get("recommended")
            several = registered and question.get("multi") is True and bool(choices)
            row = {"id": str(question["id"]), "question": str(question.get("question") or ""),
                   "choices": choices,
                   "recommended": _recommended(recommended, len(choices)) if several else
                   recommended if type(recommended) is int and 0 <= recommended < len(choices) else None,
                   "free_text": bool(question.get("is_other", registered or not choices)) and not (
                       choices and (envelope.get("native_ref") or {}).get("transport") == "opencode-http-v2"
                       and question.get("field_type") != "multiselect"),
                   "secret": bool(question.get("is_secret"))}
            # 11-27 (design 가): each choice's words under its name, for the board to draw; only where one
            # has any, so a question without them reads exactly as before. Never part of an answer.
            if several:
                row["multi"] = True
            described = HWS.choice_descriptions(question)
            if any(described):
                row["descriptions"] = described
            out.append(row)
        return out
    question_id = envelope.get("question_id") if isinstance(envelope, dict) else None
    if question_id is None:
        return []
    text = detail.get("question") if isinstance(detail, dict) else detail
    choices = envelope.get("choices")
    if not isinstance(choices, list) and isinstance(detail, dict):
        choices = detail.get("choices")
    choices = choices if isinstance(choices, list) else []
    return [{"id": str(question_id), "question": str(text or ""), "choices": choices,
             "recommended": None, "free_text": registered or not choices}]


def _reference(item):
    owner = item.get("owner") or {}
    return {"id": item["id"], "harness": owner.get("harness"),
            "session_id": owner.get("session_id")}


def request_revision(envelope):
    """Bind a displayed choice to the original request, not a later refreshed form.

    This is a transient UI reference, not another question or answer store.
    Volatile observation times, drafts and receipt state do not change identity.
    """
    keys = ("harness", "session_id", "source", "kind", "request_id", "turn_id", "item_id",
            "question_id", "route_id", "gate_epoch", "native_ref", "detail", "choices")
    raw = json.dumps({key: envelope.get(key) for key in keys}, sort_keys=True,
                     ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def describe(item, *, now, detail=True, read_selected=None):
    """One board row for a person-facing relay: identity, timing, owner and question."""
    owner = item.get("owner") or {}
    row = {"id": item.get("id"), "source": item.get("source"),
           "kind": ("message question" if item.get("kind") == "message" else
                    _KIND_LABEL.get(item.get("source"), str(item.get("kind") or "wait"))),
           "since": item.get("since"), "age": _age(now - float(item.get("since") or now)),
           "state": item.get("fold") or ("older" if item.get("stale") else "current"),
           "owner": {"harness": owner.get("harness"), "session_id": owner.get("session_id")},
           "owner_state": item.get("owner_state") or "unknown",
           "registered_owner": item.get("registered_owner"),
           "route_id": item.get("route_id"), "cwd": item.get("cwd"),
           "project": os.path.basename(str(item.get("cwd") or "").rstrip("/")) or None}
    if not detail:
        return row
    reader = read_selected or HWS.read_selected_request
    envelope = reader(_reference(item)) if row["owner"]["harness"] else None
    if not isinstance(envelope, dict):
        row.update(questions=[], answerable=False, reason="no exact owner session binding")
        return row
    support = envelope.get("support") if isinstance(envelope.get("support"), dict) else {}
    row["revision"] = request_revision(envelope)
    row["questions"] = questions_of(envelope)
    row["answer_kind"] = "decision" if envelope.get("kind") == "approval" else "answers"
    row["answerable"] = envelope.get("state") == "open" and support.get("supported") is True
    reason = support.get("reason") or envelope.get("reason")
    if not row["answerable"] and reason:
        row["reason"] = str(reason)
    if envelope.get("state") != "open":
        row["request_state"] = envelope.get("state")
    if envelope.get("taker"):
        row["taker"] = envelope["taker"]
    sent = envelope.get("sent") if isinstance(envelope.get("sent"), dict) else None
    if sent:
        # The answer on its way, for the asking panel's one line (rule 5); a secret stays hidden.
        secret = {q.get("id") for q in row["questions"] if q.get("secret")}
        values = ([str(sent["decision"])] if isinstance(sent.get("decision"), str) else
                  ["•••" if qid in secret else str(value)
                   for qid, listed in (sent["answers"] if isinstance(sent.get("answers"), dict) else {}).items()
                   if isinstance(listed, list)
                   for value in listed][:SENT_SHOWN])
        row["sent"] = [value[:200] for value in values]
    return row


def _owner_text(row):
    owner = row["owner"]
    text = "%s %s" % (owner.get("harness") or "?", str(owner.get("session_id") or "?")[:8])
    note = _OWNER_NOTE.get(row["owner_state"])
    registered = row.get("registered_owner")
    if row["owner_state"] == "successor" and isinstance(registered, dict):
        note = "successor of %s" % str(registered.get("session_id") or "?")[:8]
    return text + (" (%s)" % note if note else "")


def render(board, rows, folded):
    counts = HWS.wait_counts(board.get("items") or ())
    observed = time.time() - float(board.get("observed_at") or time.time())
    head = "questions: %s current · %d older" % (
        counts["total"] if board.get("complete") else "?", counts["older"])
    if counts["ownerless"]:
        head += " (%d ownerless)" % counts["ownerless"]
    # Listed but not counted: a blocked owner is its parent agent's to answer, not a person's;
    # an answer the person sent is on its way (rule 5).
    current = [item for item in board.get("items") or () if isinstance(item, dict) and not item.get("stale")]
    agents = sum(1 for item in current if item.get("source") == "S3")
    if agents:
        head += " · %d blocked owner%s for the parent agent" % (agents, "" if agents == 1 else "s")
    sent = sum(1 for item in current if item.get("answer") == "sent")
    if sent:
        head += " · %d answer%s on the way" % (sent, "" if sent == 1 else "s")
    head += " · observed %s ago" % _age(observed) if observed >= 60 else " · observed now"
    if not board.get("complete"):
        head += " · observation incomplete"
    lines = [head]
    recommended_label = "recommended"
    for row in rows:
        place = " · " + row["project"] if row.get("project") else ""
        lines.append("%s  %s · %s%s · %s" % (row["id"], row["kind"], row["age"], place,
                                             _owner_text(row)))
        if row["state"] != "current":
            lines.append("  folded: %s" % row["state"])
        for index, question in enumerate(row.get("questions") or (), 1):
            prefix = "  q%d " % index if len(row["questions"]) > 1 else "  "
            body = question["question"] or "(question text is in that session)"
            body_lines = str(body).splitlines() or [""]
            lines.append(prefix + body_lines[0])
            continuation = " " * len(prefix)
            lines.extend(continuation + line for line in body_lines[1:])
            described = question.get("descriptions") or ()
            if question.get("multi"):
                lines.append(continuation + "(several may be chosen)")
            for number, choice in enumerate(question["choices"], 1):
                mark = ("  (" + recommended_label + ")"
                        if recommended_at(question, number - 1) else "")
                lines.append("      %d) %s%s" % (number, _choice_label(choice), mark))
                # The choice's words, under its name as the board draws them (a relay keeps them).
                if number <= len(described) and described[number - 1]:
                    lines.extend("         " + said for said in described[number - 1].splitlines())
        if row.get("answerable"):
            listed = row.get("questions") or ()
            if row.get("answer_kind") == "decision":
                how = "--decision approve|reject|defer"
            elif len(listed) > 1:
                how = "--choice N per question"
            elif listed and listed[0].get("multi") and not listed[0].get("secret"):
                how = "--choice N [--choice N ...] | --text-file FILE"
            elif listed and listed[0]["choices"] and not listed[0].get("secret"):
                how = "--choice N | --text-file FILE"
            else:
                # A file keeps free text (and any secret) out of the process list.
                how = "--text-file FILE"
            lines.append("  answer: hearting run questions answer %s %s" % (row["id"], how))
        elif row.get("request_state") == "submitted":
            # Rule 5 (11-14): the person's answer is on its way; nothing waits on them here.
            lines.append("  answer sent · waiting for its session to take it")
        elif row.get("reason"):
            lines.append("  answer in that session: %s" % row["reason"])
    for row in folded:
        lines.append("%s  %s · %s · %s · %s" % (row["id"], row["kind"], row["age"],
                                                row["state"], _owner_text(row)))
    return "\n".join(lines)


def _list(args):
    board = load_board()
    if board is None:
        print("questions: unknown · the shared answer-wait observation is not available yet",
              file=sys.stderr)
        return 3
    now = time.time()
    items = sorted((item for item in board.get("items") or () if isinstance(item, dict)),
                   key=lambda item: (bool(item.get("stale")), float(item.get("since") or 0)))
    current = [describe(item, now=now) for item in items if not item.get("stale")]
    folded = [describe(item, now=now, detail=args.all) for item in items if item.get("stale")]
    if args.json:
        print(json.dumps({"observed_at": board.get("observed_at"),
                          "complete": bool(board.get("complete")),
                          "counts": HWS.wait_counts(board.get("items") or ()),
                          "items": current + folded}, ensure_ascii=False, indent=1))
        return 0
    if args.all:
        print(render(board, current + folded, []))
    else:
        print(render(board, current, folded))
    return 0


def _find(board, wanted):
    """The wait with exactly this id. A prefix could name a newer wait (a re-raised gate
    keeps its route prefix) that the person never saw, so only the full id answers."""
    exact = [item for item in board.get("items") or ()
             if isinstance(item, dict) and item.get("id") == wanted]
    if exact:
        return exact[0], None
    closed = HWS.closed_question(wanted)
    if closed:
        return None, _closed_text(wanted, closed)
    return None, "no recorded question has exactly this id; history may be unavailable; copy the full id from the list"


def _closed_text(item_id, closed):
    status = closed.get("status", "closed")
    detail = " (reason unavailable)" if status == "closed" else ""
    stamp = closed.get("at")
    if isinstance(stamp, (int, float)):
        try:
            when = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            detail += ("; observed at " if closed.get("observed") else "; at ") + when
        except (ValueError, OverflowError, OSError):
            pass
    return f"{item_id} is closed: {status}{detail}"


def _answer_values(value):
    # Typed values (OpenCode booleans and numbers) pass unchanged; the shared
    # response check validates them against the native request.
    return list(value) if isinstance(value, list) else [value]


def build_response(envelope, *, choices=(), text=None, decision=None, answers=None):
    """The portable response for ``submit_selected_response``, or ``(None, reason)``."""
    if envelope.get("kind") == "approval":
        if decision not in {"approve", "reject", "defer"}:
            return None, "this is an approval: give --decision approve|reject|defer"
        return {"decision": decision}, None
    if decision is not None:
        return None, "--decision is only for approvals"
    questions = questions_of(envelope)
    if not questions:
        return None, "the request has no answerable question"
    if answers is not None:
        if not isinstance(answers, dict) or not answers:
            return None, "--answers-file must hold a JSON object of question id to answer"
        return {"answers": {str(key): _answer_values(value)
                            for key, value in answers.items()}}, None
    if text is not None:
        if len(questions) != 1:
            return None, "--text answers one question; this request has %d" % len(questions)
        return {"answers": {questions[0]["id"]: [text]}}, None
    if not choices:
        return None, "give --choice, --text, --text-file or --answers-file"
    if len(questions) == 1 and questions[0].get("multi") and len(choices) > 1:
        # Several of one question's choices (12-11): each once, sent in the question's order.
        question = questions[0]
        for number in choices:
            if not 1 <= number <= len(question["choices"]):
                return None, "choice %d is outside 1..%d for %s" % (
                    number, len(question["choices"]), question["id"])
        return {"answers": {question["id"]: [_choice_value(question["choices"][number - 1])
                                             for number in sorted(set(choices))]}}, None
    if len(choices) != len(questions):
        return None, "give one --choice per question (%d)" % len(questions) + (
            "; several only for a question where several may be chosen" if len(questions) == 1 else "")
    out = {}
    for question, number in zip(questions, choices):
        if not 1 <= number <= len(question["choices"]):
            return None, "choice %d is outside 1..%d for %s" % (
                number, len(question["choices"]), question["id"])
        out[question["id"]] = [_choice_value(question["choices"][number - 1])]
    return {"answers": out}, None


def _answer(args):
    board = load_board(wanted=args.id)
    if board is None:
        print("questions: unknown · the shared answer-wait observation is not available yet",
              file=sys.stderr)
        if closed := HWS.closed_question(args.id):
            print("questions: retained history · " + _closed_text(args.id, closed), file=sys.stderr)
        return 3
    item, error = _find(board, args.id)
    if item is None:
        print("questions: " + error, file=sys.stderr)
        return 2
    expected = getattr(args, "expected_owner", None)
    if expected is not None and _reference(item) != {"id": args.id, **expected}:
        print("questions: question owner changed", file=sys.stderr)
        return 2
    if not (item.get("owner") or {}).get("harness"):
        print("questions: %s has no exact owner session binding" % item["id"], file=sys.stderr)
        return 2
    envelope = HWS.read_selected_request(_reference(item))
    expected_revision = getattr(args, "expected_revision", None)
    if expected_revision is not None and request_revision(envelope) != expected_revision:
        print("questions: displayed request changed; review its current choices", file=sys.stderr)
        return 2
    recorder, taken_by = getattr(args, "recorder", None), getattr(args, "taken_by", None)
    if expected is None and HWS.seen_from_no_window(envelope).get("reason") == HWS.ASKER_CLOSED:
        # Its window is closed: the session running this command takes the answer, as a panel's window does.
        if recorder is None:
            print("questions: %s was asked by a window that is closed; answer it in an open window's panel, "
                  "and that window gets the answer" % item["id"], file=sys.stderr)
            return 2
        taken_by = recorder
    support = envelope.get("support") if isinstance(envelope.get("support"), dict) else {}
    if envelope.get("state") != "open" or support.get("supported") is not True:
        closed = HWS.closed_question(args.id)
        if closed and envelope.get("state") in {"applied", "cancelled", "expired"}:
            print("questions: " + _closed_text(args.id, closed), file=sys.stderr)
            return 2
        reason = support.get("reason") or envelope.get("reason") or envelope.get("state")
        print("questions: %s cannot be answered here (%s)" % (item["id"], reason), file=sys.stderr)
        return 2
    text = args.text
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8")
        if (envelope.get("native_ref") or {}).get("transport") != "hearting-message-answer":
            text = text.strip()
    answers = getattr(args, "answers", None)
    if args.answers_file:
        try:
            answers = json.loads(Path(args.answers_file).read_text(encoding="utf-8"))
        except ValueError:
            print("questions: --answers-file is not JSON", file=sys.stderr)
            return 1
    response, error = build_response(envelope, choices=args.choice or (), text=text,
                                     decision=args.decision, answers=answers)
    if response is None:
        print("questions: " + error, file=sys.stderr)
        return 1
    ref = dict(envelope)
    ref["id"] = item["id"]
    listed = questions_of(envelope)
    if len(listed) == 1:
        ref.setdefault("question_id", listed[0]["id"])
    # This command's own action id: a reply claimed first by Fleet or another
    # caller comes back with that caller's action and state, never as ours.
    action_id = uuid.uuid4().hex
    attachment = getattr(args, "answer_attachment", None)
    options = {"answer_attachment": attachment} if attachment is not None else {}
    # Only the command line names who records it; the panel calls here without one (a person's pick).
    if recorder is not None:
        options["recorded_by"] = recorder
    # The window that answers a closed window's question takes the answer.
    if taken_by is not None:
        options["taken_by"] = taken_by
    via = getattr(args, "via", None) or recorder and {"harness": recorder[0], "session_id": recorder[1], "opened": "command"}
    if via:
        options["via"] = via
    result = HWS.submit_selected_response(ref, response, action_id=action_id, **options)
    result = result if isinstance(result, dict) else {}
    state = result.get("state") or "unknown"
    outcome = result.get("result") if isinstance(result.get("result"), dict) else {}
    reason = outcome.get("reason") or result.get("reason")
    if response.get("decision") == "defer" and outcome.get("status") == "no-response-sent":
        verdict, code = "deferred", 0              # the person chose to wait; nothing sent
    elif result.get("action_id") == action_id and state in _DELIVERED:
        verdict, code = state, 0
    elif result.get("action_id") not in (None, action_id) or (
            state in _DELIVERED and result.get("action_id") != action_id):
        if ((envelope.get("native_ref") or {}).get("transport") == "hearting-message-answer"
                and state in {"submitted", "unknown"}):
            verdict, code = "claimed-elsewhere", 1
            reason = "an answer is already queued or unconfirmed; waiting for exact receipt"
        else:
            verdict, code = "answered-elsewhere", 1
            reason = "already answered by another caller (%s)" % state
    else:
        verdict, code = state, 1
    if args.json:
        print(json.dumps({"id": item["id"], "state": verdict, "request_state": state,
                          "reason": reason}, ensure_ascii=False))
    else:
        print("questions: %s %s%s" % (item["id"], verdict, " (%s)" % reason if reason else ""))
    return code


def _choice_description_args(choices, given):
    """``--choice-description N=WORDS`` as ``{choice value: words}`` (N counts the choices from 1), or None.

    Optional: a choice given none has none, and a question asked without any reads as it always did."""
    out = {}
    for raw in given:
        number, sep, words = str(raw).partition("=")
        if not sep or not number.strip().isascii() or not number.strip().isdigit() \
                or not 1 <= int(number) <= len(choices):
            raise ValueError("--choice-description takes N=WORDS, N a choice number 1..%d: %r"
                             % (len(choices), raw))
        value = choices[int(number) - 1]
        if value in out:
            raise ValueError("--choice-description: choice %d is given twice" % int(number))
        out[value] = words
    return out or None


def _caller():
    """This interactive session's ``(harness, sid, seat)``; a worker or an unproven seat is refused."""
    import session_tidy as tidy
    from dispatch_parent_completion import interactive_parent_identity
    if (tidy.is_worker() or os.environ.get("AGENT_SESSION_ROLE", "").lower()
            in {"owner", "worker", "auxiliary", "reviewer"}):
        raise ValueError("question-caller-is-worker")
    harness, sid = interactive_parent_identity()
    if harness not in {"claude", "codex", "opencode"} or not HWS._safe_native_ref(sid):
        raise ValueError("question-caller-unknown")
    seat = tidy.resolve_seat(harness, os.getcwd(), os.environ, sid)
    if not seat.key:
        raise ValueError("question-seat-unproven")
    return harness, sid, seat


def _recorder():
    """The interactive session running this command, or None when that cannot be told (a plain
    shell, a worker, an ambiguous caller): its answer is then delivered as any other."""
    try:
        return _caller()[:2]
    except Exception:  # noqa: BLE001 - not knowing who records only keeps the delivery
        return None


def _withdraw(item_id):
    """Close this session's own question, asked here or handed on with the seat, or an ownerless one
    for any session or a person.

    Anything else keeps the refusal the caller got before: a worker, an ambiguous caller, or a
    question another session may still take an answer for."""
    from dispatch_parent_completion import interactive_parent_identity
    try:
        harness, sid, seat = _caller()
        closed_by = {"actor": "session", "harness": harness, "session_id": sid}
        return HWS.close_message(harness, sid, seat.key, item_id)
    except ValueError as exc:
        if str(exc) == "question-caller-unknown" and not any(interactive_parent_identity()):
            closed_by = {"actor": "person"}
        elif str(exc) != "question-not-in-this-session":
            raise
        result = HWS.close_ownerless_message(item_id, closed_by)
        if result is None:
            raise
        return result


def _close(args):
    """Withdraw one question by its full id; every other stays open."""
    try:
        result = _withdraw(args.id)
    except (OSError, ValueError, RuntimeError) as exc:
        print("questions: " + str(exc), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print("questions: %s %s" % (result["id"], result["state"]) + (
            " (its answer is on the way; its receipt ends it)" if result["state"] == "submitted" else ""))
        if result.get("undelivered"):
            print("  " + HWS.ui_translator()("questions.undelivered", answer=", ".join(result["undelivered"])))
    return 0 if result["state"] == "cancelled" else 1


def _registrations(refs):
    """The Cairn registrations of the handed pages ``--about`` names; one that is not found is a ValueError."""
    if not refs:
        return None
    import page_delivery
    try:
        return page_delivery.registrations_of(refs)
    except page_delivery.ShowError as exc:
        raise ValueError("--about " + str(exc)) from None


def _tell(item_id):
    """What this command changed of a question about a handed page goes to Cairn now, not only at the next hook;
    nobody waits for it."""
    if item_id.startswith("S4:") and (HWS._find_message(item_id) or {}).get("about"):
        HWS.flush_message_decisions()


def _ask(args):
    import session_tidy as tidy
    try:
        harness, sid, seat = _caller()
        if (args.text is None) == (args.text_file is None):
            raise ValueError("give TEXT or --text-file, exclusively")
        text = Path(args.text_file).read_text(encoding="utf-8") if args.text_file else args.text
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
        from fleet.process_identity import current_launch_context
        launch = current_launch_context(harness, sid)
        incarnation = ({key: launch[key] for key in ("pid", "proc_start")} if launch else None)
        recommended = [number - 1 for number in args.recommend or ()]
        if len(recommended) > 1 and not args.multi:
            raise ValueError("give one --recommend; several only with --multi")
        value = HWS.register_message(harness, sid, seat, text,
            sequence=tidy.read_prompt_seq(seat), choices=args.choice or (),
            recommended=recommended if len(recommended) > 1 else recommended[0] if recommended else None,
            secret=args.secret, incarnation=incarnation, multi=args.multi, about=_registrations(args.about),
            descriptions=_choice_description_args(args.choice or (), args.choice_description or ()))
    except (OSError, ValueError, RuntimeError) as exc:
        print("questions: " + str(exc), file=sys.stderr)
        return 2
    if args.about:
        _tell(value["id"])
    # This very registration may already have ended at this prompt (closed, or answered): say its
    # end, never "waiting for an answer". A later prompt opens a new id.
    ended = value["lifecycle"] != "open"
    if args.json:
        print(json.dumps({"id": value["id"], "state": value["lifecycle"]}, ensure_ascii=False))
    elif ended:
        print("questions: %s %s (the same question already ended at this prompt; ask at a later "
              "prompt for a new one)" % (value["id"], value["lifecycle"]))
    else:
        print(value["id"])
        print(HWS.ui_translator()("questions.registered_choices" if args.choice
                                  else "questions.registered"))
    if not ended and not args.choice and not args.secret:  # agent-facing, apart from the person's notice
        print(HWS.ui_translator()("questions.no_choices_hint"), file=sys.stderr)
    return 1 if ended else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hearting run questions", allow_abbrev=False,
                                     description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", parser_class=argparse.ArgumentParser)
    listing = sub.add_parser("list", allow_abbrev=False, help="list waiting questions (default)")
    ask = sub.add_parser("ask", allow_abbrev=False, help="register a question in this session")
    ask.add_argument("text", nargs="?")
    ask.add_argument("--text-file")
    ask.add_argument("--choice", action="append",
                     help="one choice the person can pick (repeat); list what is to be chosen here, not in the text")
    ask.add_argument("--choice-description", action="append", metavar="N=WORDS",
                     help="words shown under choice N (1-based; repeat; optional)")
    ask.add_argument("--recommend", type=int, action="append",
                     help="the recommended choice's number (1-based; with --multi, repeat for several)")
    ask.add_argument("--multi", action="store_true",
                     help="several of the choices may be chosen (needs --choice)")
    ask.add_argument("--about", action="append", metavar="PAGE",
                     help="the page handed over with `hearting show` that this question is about: its id (as in "
                          "[3b9d8c8e]) or name (repeat for several). Where Cairn is set up, its card there can then "
                          "say that the question was answered in the session")
    ask.add_argument("--secret", action="store_true")
    ask.add_argument("--json", action="store_true")
    answer = sub.add_parser("answer", allow_abbrev=False,
                            help="send the person's chosen answer the existing way")
    close = sub.add_parser("close", allow_abbrev=False,
                           help="withdraw one of this session's own questions, or an ownerless one (only that id)")
    close.add_argument("id", help="the full question id")
    close.add_argument("--json", action="store_true")
    for target, default in ((parser, False), (listing, argparse.SUPPRESS)):
        target.add_argument("--json", action="store_true", default=default)
        target.add_argument("--all", action="store_true", default=default,
                            help="show question detail for older and ownerless waits too")
    answer.add_argument("id", help="the full question id from the list")
    picked = answer.add_mutually_exclusive_group(required=True)
    picked.add_argument("--choice", type=int, action="append",
                        help="1-based choice number; repeat once per question in list order, "
                        "or for each one chosen where several may be chosen")
    picked.add_argument("--text", help="free-text answer for a single question "
                        "(use --text-file for anything private)")
    picked.add_argument("--text-file", help="file holding the free-text answer")
    picked.add_argument("--decision", choices=("approve", "reject", "defer"))
    picked.add_argument("--answers-file", help="JSON object: question id -> answer(s)")
    answer.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "ask":
        return _ask(args)
    if args.command == "answer":
        args.recorder = _recorder()
    if args.command in ("answer", "close"):
        code = _answer(args) if args.command == "answer" else _close(args)
        _tell(args.id)
        return code
    return _list(args)


if __name__ == "__main__":
    raise SystemExit(main())
