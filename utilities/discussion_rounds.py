#!/usr/bin/env python3
"""A topic's rounds (12-22): what a discussion between sessions comes to, told from its request record and written into the topic's document.

The person: "토론을 계속 하나로 이어가는 기능을 만들자. 내가 도중에 의견을 개진할수도 있잖아 이렇게. 주제는 어쨌든 하나인데". The topic is the
record of ``hearting run discuss`` (``fleet.discussion_record``), and a round is one ordinary discussion between two sessions
(``peer_request``) whose opener named it as this topic's: its request record carries ``topic`` (``record``: the document's path, ``round``,
``carried``: the keys of the waiting words its opening took along, ``noted``: what of it the document already holds, ``missed``: the keys
of the words that go on to the next round). Nothing here opens,
answers or ends a discussion, and none is taken for a round because a document happens to be open.

:func:`note` is called where a discussion is settled anyway (``peer_request.settle``, ``cancel`` and the runner's pass), so an end is written
by whoever settles it, and a document that could not be written is written by the next of them. It says nothing a record does not hold: a round
that closed without a final answer is written so, with how it ended.

A round may have a third voice (12-22, the person: "3자 토론으로 확장개진 가능한가??"): the discussion between three, whose first record alone
carries ``topic``. Its two records are read as one round (:func:`_records`): each word reached the round once everybody has it, and its
conclusion is the opener's synthesis; an end without one is written so. A side may be a temporary member (``guest``, ``discussion_guest``).
"""
from __future__ import annotations

import functools
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _path in (str(HERE), str(HERE.parent / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import peer_request as pr  # noqa: E402
from fleet import discussion_record as R  # noqa: E402
from fleet.config import ui_text as t  # noqa: E402

LOCK_SECONDS = 2.0       # how long a settlement waits for another writer of the documents before it leaves this to the next one


@functools.lru_cache(maxsize=256)
def _sealed_body(ref):
    return str((pr._peer_message_module().read_peer_payload(ref) or {}).get("body") or "")


def body(ref):
    """The sealed text of one message, ``""`` where it cannot be read (a sealed text never changes, so one that was read is kept)."""
    try:
        return _sealed_body(ref)
    except Exception:  # noqa: BLE001 - a missing payload leaves its line without its gist
        return ""


def _row(ref):
    try:
        return pr._peer_message_module()._read_pending(ref)
    except Exception:  # noqa: BLE001 - an unread row is no receipt
        return None


def _gone(row):
    """Whether a letter is past taking back: the other session has it, or its own queue does and it is read there later. One that still
    waits here is not sent once its discussion ended (``peer_request.withdrawn``)."""
    return (row or {}).get("state") in ("queued", "unverified", "received")


def _gist(ref):
    return pr.clean(next((line for line in body(ref).splitlines() if line.strip()), ""), 120)


def _answers(record):
    return [report for report in record["reports"] if report["revision"] == 1]


def _records(record, known=None):
    """The request records of a round: the one between two, or the two of a discussion between three (the root first)."""
    return (pr.discussion_records(record, known=known) or [record]) if pr.discussion_parent(record) else [record]


def settled(record):
    """``record`` as it stands once whatever ended its round is in it (the deadline of a discussion between three is settled on both)."""
    if record is None or not pr.discussion_parent(record) or not record.get("topic"):
        return record
    try:
        with pr.discussion_lock(record):
            return pr.settle_discussion(record)[0]
    except (OSError, ValueError):
        return record


def _revised(records):
    return [revision["created"] for record in records for revision in record["revisions"] if revision["n"] > 1]


def ended(record, records=None):
    """``(how, at)`` once the discussion this record opened as is over (``final``, ``rejected``, ``out``: its temporary member could not
    answer, ``revised``, ``deadline``, ``cancelled``; between three also ``unwritten``: nobody wrote the synthesis), else None. A later
    revision is an ordinary request again: the discussion ended when it came."""
    if pr.discussion_parent(record):
        return _ended_three(record, records or _records(record))
    closing = next((r for r in _answers(record) if r["kind"] in ("final", "reject") and not r.get("late")), None)
    if closing:
        return ("final" if closing["kind"] == "final" else "out" if pr.guest_out(record) else "rejected"), closing["at"]
    later = _revised([record])
    if later:
        return "revised", min(later)
    cancel = record.get("cancel")
    return (("deadline" if cancel.get("deadline") else "cancelled"), cancel["at"]) if cancel else None


def _ended_three(root, records):
    pair = root.get("discussion_pair") or {}
    if "summary" not in pair:
        return None
    at = pair.get("summary_at") or root["updated"]
    if isinstance(pair["summary"], str):
        return "final", at
    if later := _revised(records):
        return "revised", min(later)
    if all(any(r["kind"] in ("final", "reject") for r in _answers(record) if not r.get("late")) for record in records):
        return "unwritten", at
    stopped = [record["cancel"] for record in records if record.get("cancel")]
    return "cancelled" if stopped and not any(cancel.get("deadline") for cancel in stopped) else "deadline", at


def _synthesis(record):
    """What the opener's written synthesis says, ``{"result", "remaining", "evidence"}``, {} without one: its label lines, else its first
    sentence, else its first line (``fleet.session_panel``'s reading, the box's own). Nothing is made up: ``-`` stays no conclusion."""
    summary = (record.get("discussion_pair") or {}).get("summary")
    if not isinstance(summary, str):
        return {}
    from fleet.session_panel import _summary_parts
    parts = _summary_parts(summary)
    first = next((line.strip("#*- ") for line in summary.splitlines() if any(c.isalnum() for c in line)), "")
    result = parts.get("result") or parts.get("synthesis") or first
    return {key: "" if value == "-" else value for key, value in {**parts, "result": result}.items()}


def _steps(record, records=None):
    """``[(when, "[83] 여는 글 · …")]``: each message's gist by time, the person's words aside (they stand as said, above)."""
    records = records or _records(record)
    opener, three = pr._name(record["requester"]), len(records) > 1
    word = lambda key: t("fleet.session_panel." + key)  # noqa: E731
    line = lambda who, *parts: "[%s] %s" % (who, " · ".join(part for part in parts if part))  # noqa: E731
    first, out = pr.revision_of(record, 1), []
    out.append((record["created"], line(opener, word("discussion_opening"), _gist(first["transfer_ref"]) if first else "")))
    for one in records:
        first, other = pr.revision_of(one, 1), pr._name(one["recipient"])
        asked = [event["at"] for event in one.get("events") or () if event.get("event") == "followup" and event.get("revision") == 1]
        for ref, at in zip((first or {}).get("followups") or (), asked):
            out.append((at, line(opener, word("discussion_followup") + (" → [%s]" % other if three else ""), _gist(ref))))
        for report in _answers(one):
            kind = {"partial": word("request_state_partial"), "final": word("request_state_final")}.get(
                report["kind"], t("discuss.guest.silent") if one.get("guest") else word("request_report_reject"))
            rest = report.get("remaining") and "%s %s" % (word("discussion_remaining"), report["remaining"])
            out.append((report["at"], line(other, word("request_late") if report.get("late") else "", kind, report["result"],
                                           rest if report["kind"] == "partial" else "")))
    if written := _synthesis(record):
        out.append((ended(record, records)[1], line(opener, word("discussion_synthesis"), written["result"])))
    return sorted(out, key=lambda step: step[0])


def facts(record, *, rows=None, steps=True, records=None):
    """What :func:`fleet.discussion_record.write_round` takes, from the request records alone. ``rows`` are delivery rows already read."""
    records = records or _records(record)
    topic, over = record["topic"], ended(record, records)
    read = (rows or {}).get if rows is not None else _row
    received = lambda ref: (read(ref) or {}).get("state") == "received"  # noqa: E731
    replies = [(one, r) for one in records for r in _answers(one) if not r.get("late")]
    answer = next((r for _one, r in reversed(replies) if r["kind"] == "final"), None) if len(records) == 1 else None
    here = [one for one in records if not pr.guest_out(one)]        # (a member that could not answer is owed nothing more)
    letter = lambda one: (pr.revision_of(one, 1) or {}).get("transfer_ref")  # noqa: E731
    opened = lambda one: any(owner is one for owner, _r in replies) or received(letter(one))  # noqa: E731
    said = {}
    for one in records:
        for word in one.get("said") or ():
            text = R.exact(body(word["transfer_ref"])) or word.get("text", "")
            known = said.setdefault(R.word_key(word["at"], text), {"at": word["at"], "text": text, "refs": {}})
            known["refs"].setdefault(one["id"], []).append(word["transfer_ref"])
    for word in said.values():
        word["lacking"] = [one["id"] for one in here if not any(map(received, word["refs"].get(one["id"]) or ()))]
        word["gone"] = bool(here) and all(any(_gone(read(ref)) for ref in word["refs"].get(one["id"]) or ()) for one in here)
    carried = set(topic.get("carried") or ())
    how, at = over or ("", None)
    # Words go on to the next round only while somebody in it has no letter with them on its way: each is sent to a session once. One that
    # was found gone stays so (its delivery row is not kept for ever).
    all_opened = bool(here) and all(map(opened, here))
    sent = bool(here) and all(opened(one) or _gone(read(letter(one))) for one in here)
    missed = {key for key, word in said.items() if not word["gone"]} | (set() if sent else carried)
    missed = missed & set(topic["missed"] if "missed" in topic else missed) if over else set()
    synthesis = _synthesis(record)
    result = synthesis.get("result", "") if len(records) > 1 else (answer or {}).get("result", "") if how == "final" else ""
    why = "" if how in ("", "final") and (result or not over) else t("discuss.round.end." + ("none" if how == "final" else how))
    reason = (next((r["result"] for _one, r in replies if r["kind"] == "reject"), "") if how in ("rejected", "out")
              else next((one["cancel"]["reason"] for one in records if (one.get("cancel") or {}).get("reason")
                         and not one["cancel"].get("deadline")), "") if how == "cancelled" else "")
    if len(records) == 1:
        dissent = (answer or pr.discussion_partial(record) or {}).get("remaining") or ""
    elif synthesis:
        dissent = synthesis.get("remaining", "")
    else:                        # (what each last said is still disputed, as it said it)
        last = {one["id"]: r for one, r in replies if r["kind"] != "reject"}
        dissent = " · ".join("[%s] %s" % (pr._name(one["recipient"]), last[one["id"]]["remaining"]) for one in records
                             if (last.get(one["id"]) or {}).get("remaining"))
    evidence = [t("fleet.session_panel.discussion_evidence_report", id=one["id"], revision=1, n=r["n"]) for one, r in replies]
    return {"n": topic["round"], "request": record["id"], "at": record["created"], "until": at,
            "deadline": record["discussion_deadline"],
            "who": [pr._name(record["requester"]), *(pr._name(one["recipient"]) for one in records),
                    *([pr._name(record["discussion_pair"]["recipient"])] if record.get("discussion_pair") and len(records) == 1 else [])],
            "carried": carried, "said": [*said.values()], "opened": all_opened,
            "missed": missed,
            "result": R.one_line(result),
            "unsettled": why + (": " + reason if reason else ""),
            "dissent": R.one_line(dissent, 900) if over else "",
            "basis": " · ".join(part for part in dict.fromkeys([synthesis.get("evidence", ""), *evidence, *(
                r["artifact"] for _one, r in replies if r.get("artifact"))]) if part) if over else "",
            "steps": ["%s %s" % (R._short(when, record["created"]), line) for when, line in _steps(record, records)] if steps else []}


def _noted(record, records=None):
    """What of a round the document should hold: its opening and the words put in while it runs, everything once it ended (an answer that
    came after the end too)."""
    records = records or _records(record)
    over, said = ended(record, records), sum(len(one.get("said") or ()) for one in records)
    return "%s:%d:%d" % (over[0], sum(len(one["reports"]) for one in records), said) if over else "open:%d" % said


def note(record, again=False):
    """``record``, after its round is written into the topic's document where the document does not hold it as it stands. Written once for one
    end, however often it is settled; ``OSError`` or ``ValueError`` in the document's way leaves it for the next settlement. ``again``: the
    words left for the next round are looked at once more (a letter that was just being sent when the round ended did go)."""
    if not pr.discussion_revision(record, 1) or not pr.revision_of(record, 1):
        return record
    records = _records(record)
    stamp = _noted(record, records)
    kept = record["topic"].get("noted") == stamp
    if kept and not (again and record["topic"].get("missed")):
        return record
    try:
        told = facts(record, records=records)
        if kept and told["missed"] == set(record["topic"]["missed"]):
            return record
        R.write_round(record["topic"]["record"], told, wait=LOCK_SECONDS)
        return pr.mark_topic(record["id"], noted=stamp, **({"missed": sorted(told["missed"])} if told["until"] else {}))
    except (OSError, ValueError):
        return record


def turn(record):
    """The one thing the opener does next in a round that runs, in words, or "" while an answer is awaited (and for the ordinary discussion
    between two sessions, whose `show` says it)."""
    records = _records(record)
    guest = any(one.get("guest") for one in records)
    if ended(record, records) or not guest and len(records) == 1 and not record.get("discussion_pair"):
        return ""
    if len(records) > 1 and all(one["state"] in pr._CLOSED_STATES for one in records):
        return t("discuss.next.synthesis", n=record["topic"]["round"], command=pr.discussion_synthesis_command(record["id"]))
    left = [one for one in records if one["state"] in pr._OPEN_STATES]
    owed = [one for one in left if pr.discussion_partial(one) and not pr.revision_of(one, 1)["followups"]]
    if not owed or any(not pr.discussion_partial(one) for one in left):
        return ""
    return t("discuss.next.cross" if len(records) > 1 and len(left) > 1 else "discuss.next.once_more", n=record["topic"]["round"], commands=" · ".join(
        '[%s] %s %s "<%s>"' % (pr._name(one["recipient"]), pr.REQUEST_COMMAND, one["id"], t("discuss.round.excerpt")) for one in owed))


def next_line(record, caller):
    """The one next step the opener's ``request`` and ``show`` end with, or ``""``: once a round ended, what to tell the person; for a
    discussion opened beside an open record without a word whose it is, how to name it (nothing is taken for a round by itself)."""
    if not record.get("topic") and pr.discussion_parent(record) not in (None, record["id"]):
        record = pr.load(pr.discussion_parent(record)) or record       # (the second record of a discussion between three)
    if record.get("topic"):
        return t("discuss.next.concluded", n=record["topic"]["round"]) if ended(record) else turn(record)
    from dispatch_seat_handover import seats_moved
    found = R.mine(*caller, seats_moved()) if pr.discussion_revision(record, 1) and not pr.discussion_parent(record) else None
    return t("discuss.next.unnamed", title=found["title"], request=record["id"]) if found and found["state"] == "open" else ""


def written(record):
    return record["topic"].get("noted") == _noted(record)


def of(harness, sid, path):
    """This session's request records that are rounds of the document ``path``, the first round first (settled, and written where owed)."""
    mine = [record for record in pr.session_requests(harness, sid)["out"]
            if isinstance(record.get("topic"), dict) and _same_file(record["topic"].get("record"), path)]
    return sorted((note(settled(record), again=True) for record in mine), key=lambda record: record["topic"]["round"])


def _same_file(left, right):
    return isinstance(left, str) and (left == right or os.path.realpath(left) == os.path.realpath(right))


def join(request_id, path, number, caller):
    """An existing discussion of this session's becomes round ``number`` of the document ``path``: ``(record, why not)``."""
    record = pr.load_settled(request_id)
    if record is not None and pr.discussion_parent(record) not in (None, record["id"]):
        record = pr.load_settled(pr.discussion_parent(record))        # (either id of a discussion between three names it)
    if record is None:
        return None, "request-unknown"
    if not pr.discussion_revision(record, 1) or not pr.revision_of(record, 1):
        return None, "not-a-discussion"
    if not pr._same(pr.current_requester(record), {"harness": caller[0], "session_id": caller[1]}):
        return None, "not-the-opener"
    if record.get("topic"):
        return (record, "") if _same_file(record["topic"].get("record"), path) else (None, "another-topic")
    if path:
        record = note(settled(pr.mark_topic(record["id"], record=path, round=number, carried=[])))
    return record, ""


def heard(records, lacking, faces=None):
    """True once everybody has a word, else who has not: a session "not yet", a temporary member "with its next turn"."""
    tags = [end["tag"] for end in (faces or [])[1:]] or [pr._name(one["recipient"]) for one in records]
    return True if not lacking else " ".join(
        t("discuss.guest.next_turn" if one.get("guest") and one["state"] in pr._OPEN_STATES and not pr.revision_of(one, 1)["followups"]
          else "discuss.said_not_yet", name="[%s]" % tag) for one, tag in zip(records, tags) if one["id"] in lacking)


def live(views, discussions):
    """``(path, steps=False) -> {request id: round}`` for the panel, from the request views it already read (``session_shell._request_views``)
    and the discussions it worded from them (``session_panel.discussion_rows``): :func:`facts` with whether it runs, the two numbers and
    whose turn is next (``faces``, ``next``), what the other session has not received yet (``late``) and each word's delivery (``heard``)."""
    worded = {row["id"]: row for row in discussions or ()}
    read = {view["record"]["id"]: view for view in views or () if view.get("side") == "out"}

    def round_of(view, steps):
        record = view["record"]
        records = _records(record, {key: other["record"] for key, other in read.items()})
        rows = {ref: row for one in records for ref, row in ((read.get(one["id"]) or {}).get("rows") or {}).items()}
        one = {**facts(record, rows=rows, steps=steps, records=records), "running": ended(record, records) is None}
        row = worded.get(record["id"])
        if row:
            plain = lambda end, name: {"tag": end["tag"], "key": end["key"], "name": name}  # noqa: E731
            one["faces"] = [plain(row["opener"], one["who"][0]), *(plain(end, name) for end, name in zip(row["members"], one["who"][1:]))]
            one["next"] = [plain(end, "") for end in (row["next"] or {}).get("who") or ()]
            one["turn"] = (row["next"] or {}).get("key") or ""
            one["late"] = [(plain(end, ""), end["delivery"]["head"]) for end in row["members"] if (end.get("delivery") or {}).get("head")]
            one["late"] += [(plain(end, ""), "%s · %s" % (t("discuss.guest.silent"), next(
                r["result"] for r in _answers(member) if r["kind"] == "reject"))) for end, member in zip(row["members"], records)
                if pr.guest_out(member)]
        if steps:
            one["timed"] = [(at, "%s %s" % (R._short(at, record["created"]), line)) for at, line in _steps(record, records)]
        word = lambda row: True if (row or {}).get("state") == "received" else pr.delivery_word(row)  # noqa: E731
        if len(records) == 1 and not record.get("guest"):
            opening = rows.get(pr.revision_of(record, 1)["transfer_ref"])
            one["heard"] = {R.word_key(said["at"], said["text"]): word(rows.get(said["refs"][record["id"]][-1])) for said in one["said"]}
            one["heard"].update({key: True if one["opened"] else word(opening) for key in one["carried"]})
            return one
        one["heard"] = {R.word_key(said["at"], said["text"]): heard(records, said["lacking"], one.get("faces")) for said in one["said"]}
        one["heard"].update({key: True if one["opened"] else "" for key in one["carried"]})
        return one

    def told(path, steps=False):
        out = {}
        for view in views or ():
            record = view["record"]
            topic = record.get("topic")
            if view.get("side") != "out" or not isinstance(topic, dict) or not _same_file(topic.get("record"), path):
                continue
            try:
                if pr.revision_of(record, 1):
                    out[record["id"]] = round_of(view, steps)
            except Exception:  # noqa: BLE001 - a display read never stops the panel: an odd record leaves its round to the document
                continue
        return out
    return told
