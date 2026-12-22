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


def ended(record):
    """``(how, at)`` once the discussion this record opened as is over (``final``, ``rejected``, ``revised``, ``deadline``, ``cancelled``),
    else None. A later revision is an ordinary request again: the discussion ended when it came."""
    closing = next((r for r in _answers(record) if r["kind"] in ("final", "reject") and not r.get("late")), None)
    if closing:
        return ("final" if closing["kind"] == "final" else "rejected"), closing["at"]
    later = [revision["created"] for revision in record["revisions"] if revision["n"] > 1]
    if later:
        return "revised", min(later)
    cancel = record.get("cancel")
    return (("deadline" if cancel.get("deadline") else "cancelled"), cancel["at"]) if cancel else None


def _steps(record):
    """``[(when, "[83] 여는 글 · …")]``: each message's gist by time, the person's words aside (they stand as said, above)."""
    opener, other = pr._name(record["requester"]), pr._name(record["recipient"])
    word = lambda key: t("fleet.session_panel." + key)  # noqa: E731
    line = lambda who, *parts: "[%s] %s" % (who, " · ".join(part for part in parts if part))  # noqa: E731
    first, out = pr.revision_of(record, 1), []
    out.append((record["created"], line(opener, word("discussion_opening"), _gist(first["transfer_ref"]) if first else "")))
    asked = [event["at"] for event in record.get("events") or () if event.get("event") == "followup" and event.get("revision") == 1]
    for ref, at in zip((first or {}).get("followups") or (), asked):
        out.append((at, line(opener, word("discussion_followup"), _gist(ref))))
    for report in _answers(record):
        kind = {"partial": "request_state_partial", "final": "request_state_final"}.get(report["kind"], "request_report_reject")
        rest = report.get("remaining") and "%s %s" % (word("discussion_remaining"), report["remaining"])
        out.append((report["at"], line(other, word("request_late") if report.get("late") else "", word(kind), report["result"],
                                       rest if report["kind"] == "partial" else "")))
    return sorted(out, key=lambda step: step[0])


def facts(record, *, rows=None, steps=True):
    """What :func:`fleet.discussion_record.write_round` takes, from the request record alone. ``rows`` are delivery rows already read."""
    topic, over = record["topic"], ended(record)
    read = (rows or {}).get if rows is not None else _row
    replies = [r for r in _answers(record) if not r.get("late")]
    answer = next((r for r in reversed(replies) if r["kind"] == "final"), None)
    first = pr.revision_of(record, 1)
    letter = read(first["transfer_ref"]) if first else None
    opened = bool(replies) or (letter or {}).get("state") == "received"
    said = [{"at": word["at"], "text": R.exact(body(word["transfer_ref"])) or word.get("text", ""),
             "gone": _gone(read(word["transfer_ref"])), "ref": word["transfer_ref"]}
            for word in record.get("said") or ()]
    carried = set(topic.get("carried") or ())
    how, at = over or ("", None)
    # Words go on to the next round only while no letter with them is on its way: each is sent to the other session once. One that was
    # found gone stays so (its delivery row is not kept for ever).
    missed = {R.word_key(word["at"], word["text"]) for word in said if not word["gone"]} | (set() if opened or _gone(letter) else carried)
    missed = missed & set(topic["missed"] if "missed" in topic else missed) if over else set()
    why = "" if how in ("", "final") else t("discuss.round.end." + how)
    reason = (next((r["result"] for r in replies if r["kind"] == "reject"), "") if how == "rejected"
              else (record.get("cancel") or {}).get("reason", "") if how == "cancelled" else "")
    partial = pr.discussion_partial(record) or {}
    evidence = [t("fleet.session_panel.discussion_evidence_report", id=record["id"], revision=1, n=r["n"]) for r in replies]
    return {"n": topic["round"], "request": record["id"], "at": record["created"], "until": at,
            "deadline": record["discussion_deadline"], "who": [pr._name(record["requester"]), pr._name(record["recipient"])],
            "carried": carried, "said": said, "opened": opened,
            "missed": missed,
            "result": R.one_line(answer["result"]) if how == "final" and answer else "",
            "unsettled": why + (": " + reason if reason else ""),
            "dissent": R.one_line((answer or partial).get("remaining") or "", 900) if over else "",
            "basis": " · ".join([*evidence, *(r["artifact"] for r in replies if r.get("artifact"))]) if over else "",
            "steps": ["%s %s" % (R._short(when, record["created"]), line) for when, line in _steps(record)] if steps else []}


def _noted(record):
    """What of a round the document should hold: its opening and the words put in while it runs, everything once it ended (an answer that
    came after the end too)."""
    over, said = ended(record), len(record.get("said") or ())
    return "%s:%d:%d" % (over[0], len(record["reports"]), said) if over else "open:%d" % said


def note(record, again=False):
    """``record``, after its round is written into the topic's document where the document does not hold it as it stands. Written once for one
    end, however often it is settled; ``OSError`` or ``ValueError`` in the document's way leaves it for the next settlement. ``again``: the
    words left for the next round are looked at once more (a letter that was just being sent when the round ended did go)."""
    if not pr.discussion_revision(record, 1) or not pr.revision_of(record, 1):
        return record
    stamp = _noted(record)
    kept = record["topic"].get("noted") == stamp
    if kept and not (again and record["topic"].get("missed")):
        return record
    try:
        told = facts(record)
        if kept and told["missed"] == set(record["topic"]["missed"]):
            return record
        R.write_round(record["topic"]["record"], told, wait=LOCK_SECONDS)
        return pr.mark_topic(record["id"], noted=stamp, **({"missed": sorted(told["missed"])} if told["until"] else {}))
    except (OSError, ValueError):
        return record


def next_line(record, caller):
    """The one next step the opener's ``request`` and ``show`` end with, or ``""``: once a round ended, what to tell the person; for a
    discussion opened beside an open record without a word whose it is, how to name it (nothing is taken for a round by itself)."""
    if record.get("topic"):
        return t("discuss.next.concluded", n=record["topic"]["round"]) if ended(record) else ""
    found = R.mine(*caller) if pr.discussion_revision(record, 1) and not pr.discussion_parent(record) else None
    return t("discuss.next.unnamed", title=found["title"], request=record["id"]) if found and found["state"] == "open" else ""


def written(record):
    return record["topic"].get("noted") == _noted(record)


def of(harness, sid, path):
    """This session's request records that are rounds of the document ``path``, the first round first (settled, and written where owed)."""
    mine = [record for record in pr.session_requests(harness, sid)["out"]
            if isinstance(record.get("topic"), dict) and _same_file(record["topic"].get("record"), path)]
    return sorted((note(record, again=True) for record in mine), key=lambda record: record["topic"]["round"])


def _same_file(left, right):
    return isinstance(left, str) and (left == right or os.path.realpath(left) == os.path.realpath(right))


def join(request_id, path, number, caller):
    """An existing discussion of this session's becomes round ``number`` of the document ``path``: ``(record, why not)``."""
    record = pr.load_settled(request_id)
    if record is None:
        return None, "request-unknown"
    if not pr.discussion_revision(record, 1) or not pr.revision_of(record, 1):
        return None, "not-a-discussion"
    if pr.discussion_parent(record):
        return None, "three-session-discussion"
    if not pr._same(pr.current_requester(record), {"harness": caller[0], "session_id": caller[1]}):
        return None, "not-the-opener"
    if record.get("topic"):
        return (record, "") if _same_file(record["topic"].get("record"), path) else (None, "another-topic")
    if path:
        record = note(pr.mark_topic(request_id, record=path, round=number, carried=[]))
    return record, ""


def live(views, discussions):
    """``(path, steps=False) -> {request id: round}`` for the panel, from the request views it already read (``session_shell._request_views``)
    and the discussions it worded from them (``session_panel.discussion_rows``): :func:`facts` with whether it runs, the two numbers and
    whose turn is next (``faces``, ``next``), what the other session has not received yet (``late``) and each word's delivery (``heard``)."""
    worded = {row["id"]: row for row in discussions or ()}

    def round_of(view, steps):
        record, rows = view["record"], view.get("rows") or {}
        one = {**facts(record, rows=rows, steps=steps), "running": ended(record) is None}
        row = worded.get(record["id"])
        if row:
            plain = lambda end, name: {"tag": end["tag"], "key": end["key"], "name": name}  # noqa: E731
            one["faces"] = [plain(row["opener"], one["who"][0]), *(plain(end, one["who"][1]) for end in row["members"])]
            one["next"] = [plain(end, "") for end in (row["next"] or {}).get("who") or ()]
            one["late"] = [(plain(end, ""), end["delivery"]["head"]) for end in row["members"] if (end.get("delivery") or {}).get("head")]
        if steps:
            one["timed"] = [(at, "%s %s" % (R._short(at, record["created"]), line)) for at, line in _steps(record)]
        opening = rows.get(pr.revision_of(record, 1)["transfer_ref"])
        word = lambda row: True if (row or {}).get("state") == "received" else pr.delivery_word(row)  # noqa: E731
        one["heard"] = {R.word_key(said["at"], said["text"]): word(rows.get(said["ref"])) for said in one["said"]}
        one["heard"].update({key: True if one["opened"] else word(opening) for key in one["carried"]})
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
