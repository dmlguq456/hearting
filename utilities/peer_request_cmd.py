#!/usr/bin/env python3
"""`peer-steward.py request | report | show`: the commands over a peer request.

They send through the same sealed message and carrier as `prompt`
(`cmd_prompt` with a `request` seal), so delivery, obligations and wake-ups are
the existing ones, and the caller is the session `prompt` names
(`_current_session_identity`, the shared resolver). This module only decides
what a request's work state records and what its one-line message says.
``steward`` is the peer-steward module.

Order of record and seal (an individual record lock is never held while
a message is sealed or delivered): one locked update reserves the message in
the request record with its number and transfer ref; the message is sealed
under exactly those; the `on_prepared` callback applies the reservation before
any delivery attempt. A failed seal drops the reservation. A writer that dies
after the seal leaves a reservation the next read applies from the seal.

A session on another registered server is reached through ``peer_servers``: its letters are
sealed there under the refs reserved here, and its ``report`` and ``show`` run here, over this
record. A letter no answer confirmed keeps its reservation, and the same command run again is
that letter.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import peer_request as pr  # noqa: E402

_ID = re.compile(r"rq-[0-9a-f]{6}\Z")
_PROMPT_RESULT = re.compile(r"^prompted=(\S+)(.*)$", re.MULTILINE)


def _field(text, key):
    match = re.search(r"(?:^|\s)%s=(\S+)" % re.escape(key), text)
    return match.group(1) if match else ""


def _me(steward):
    sid, harness = steward._current_session_identity()
    if harness not in steward._PROMPT_HARNESSES or not steward.peer_message.usable_session_id(sid):
        return None
    return {"harness": harness, "session_id": sid}


def _endpoint(steward, who):
    if who.get("server"):
        return dict(who)  # named by its own server
    alias = steward.peer_message.peer_alias(who["harness"], who["session_id"])
    return {**who, "name": "" if alias == "[?]" else alias.strip("[]")}


def _read_body(args):
    if getattr(args, "body_file", None):
        with open(args.body_file, encoding="utf-8", errors="replace", newline="") as handle:
            return handle.read()
    if getattr(args, "body_stdin", False):
        return sys.stdin.read()
    return getattr(args, "text", None) or ""


def _refuse(head, reason, code=1, **extra):
    fields = " ".join("%s=%s" % item for item in extra.items())
    print("%s delivery=refused reason=%s%s" % (head, reason, (" " + fields) if fields else ""))
    return code


def _send(steward, label, body, recipient, seal, line, refs, on_prepared, ref=None, *, retry=None, sender=None):
    """One sealed send through `cmd_prompt`. Returns ``(rc, outcome, ref, via, reason)``.

    ``ref`` is the transfer ref the request record reserved for this message. ``sender``: the
    session on another registered server it comes from, when that is not this one."""
    ns = argparse.Namespace(target=label, text=body, body_file=None, body_stdin=False,
                            no_trailer=False, ref=list(refs))
    captured = io.StringIO()
    request = {"seal": seal, "line": line, "retry": retry}
    if ref is not None:
        request["ref"] = ref
    with contextlib.redirect_stdout(captured):
        rc = steward.cmd_prompt(ns, resolved_recipient=recipient, on_prepared=on_prepared,
                                request=request, **({"sender": sender} if sender else {}))
    output = captured.getvalue()
    match = None
    for match in _PROMPT_RESULT.finditer(output):
        pass
    outcome = match.group(1) if match else "unverified"
    rest = match.group(2) if match else ""
    return rc, outcome, _field(rest, "ref"), _field(rest, "via"), _field(rest, "reason")


def _label(steward, recipient):
    """The display address a sealed send carries: the recipient's tag, never a window address."""
    alias = steward.peer_message.peer_alias(recipient["harness"], recipient["session_id"])
    return alias if alias != "[?]" else recipient["session_id"][:8]


def _taker(steward, ref, recipient):
    """Who gets this message now: ``recipient``, or the supervisor of its ended seat."""
    with contextlib.suppress(OSError, ValueError):
        binding = steward.peer_message.pending_delivery_binding(_row(steward, ref) or {}) if ref else None
        if binding and binding.get("parked_from"):
            return binding["recipient"]
    return recipient


def _delivery(outcome):
    return "delivered" if outcome == "true" else "queued-not-delivered"


def _next_hint(via, reason):
    if via:
        return via
    return reason or "native-callback"


def _row(steward, ref):
    try:
        return steward.peer_message._read_pending(ref)
    except (OSError, ValueError):
        return None


def _rows(steward, record):
    refs = []
    for revision in record["revisions"]:
        refs.append(revision["transfer_ref"])
        refs.extend(revision.get("followups") or ())
    refs.extend(report.get("transfer_ref") for report in [*record["reports"], *(record.get("said") or ())])
    return {ref: _row(steward, ref) for ref in refs if ref}


def _received_by(row, sessions):
    """True when the revision's transfer row was received by one of ``sessions`` (exact receipt)."""
    if not row or row.get("state") != "received":
        return False
    receipt = row.get("exact_receiver_receipt")
    to = receipt.get("effective_recipient") if isinstance(receipt, dict) else None
    to = to or row.get("to")
    return isinstance(to, dict) and (to.get("harness"), to.get("session_id")) in sessions


def _revision_receipt_sessions(me):
    harness, sid = me["harness"], me["session_id"]
    return {(harness, sid), *pr._predecessors(harness, sid)}


def _receipts(steward, me):
    sessions = _revision_receipt_sessions(me)
    return lambda ref: _received_by(_row(steward, ref), sessions)


def _reused(steward, head, ref):
    row = _row(steward, ref)
    delivery = _delivery("true" if row["state"] == "received" else "queued") if row else "unconfirmed"
    print("%s delivery=%s ref=%s" % (head, delivery, ref))
    return 0


def _delivered_to(row, sessions):
    """True when the transfer row was handed to one of ``sessions`` (queued or received)."""
    if not row or row.get("state") not in ("queued", "received"):
        return False
    if row["state"] == "received":
        return _received_by(row, sessions)
    to = row.get("to") or {}
    return (to.get("harness"), to.get("session_id")) in sessions


def _handed_over(steward, record):
    """True when a revision or follow-up of the request was handed to the receiver.

    Read after the cancel is recorded, each row under its own pending lock: a
    carrier re-checks the cancel under that lock before it hands a row over, so
    a row still `pending` here is never handed over, and one that was is seen."""
    pm = steward.peer_message
    for ref in pr.message_refs(record):
        try:
            with pm.pending_lock(ref):
                row = pm._read_pending(ref)
        except (OSError, ValueError):
            return True  # unreadable: a notice is the safe side
        if row and row.get("state") in ("queued", "received", "unverified"):
            return True
    return False


# The harnesses whose start can name no session (Codex before its first message, OpenCode on its
# home route): only their start names get a window hint. A Claude start names its session.
_SESSIONLESS_STARTS = ("codex", "opencode")


def _started_pane(steward, me, name):
    import peer_address
    marker = steward.peer_message._steward_marker(me["harness"], me["session_id"])
    endpoint = peer_address.caller_endpoint(server=steward._HERDR_SESSION)
    panes = set()
    try:
        for entry in steward.peer_message.steward_evidence_targets(marker):
            if (entry.get("source"), entry.get("name")) != ("start", name) or entry.get("harness") not in _SESSIONLESS_STARTS:
                continue
            pane = peer_address.started_pane_address(entry, endpoint)
            if not pane:
                continue
            rows = peer_address.pane_sessions(pane, endpoint)
            if len(rows) != 1 or rows[0]["harness"] != entry["harness"]:
                continue
            sid, pid = rows[0]["sid"], rows[0]["pid"]
            start = steward._proc_start_ticks(pid) if not sid else None
            if (sid and sid == entry.get("session_id")) or (
                    not sid and not entry.get("session_id") and start
                    and entry.get("start_process") == [pid, start]):
                panes.add(pane)
    except (OSError, ValueError):
        return None
    return next(iter(panes)) if len(panes) == 1 else None


# --- a request whose other session is on another registered server ----------

def _no_crossing(names, what):
    """The refusal of a discussion or a route hand-off that names another server, else None."""
    import peer_servers
    server = next((there for name in names if (there := peer_servers.names_server(name))), "")
    if not server:
        return None
    if what == "discussion":
        peer_servers._say("notice.servers.no_discussion", "not sent: a discussion cannot go to another server ({server}) yet; "
                          "send a plain request", server=server)
    else:
        peer_servers._say("notice.servers.no_route", "not sent: a route cannot be handed to another server ({server}) yet; "
                          "send a plain request", server=server)
    return _refuse("request=-", what + "-to-another-server-unsupported", 5, server=server, hint="send-a-plain-request")


def _not_reached(head, answer, server, code=5):
    """The line and the words of a call that brought no confirmed answer back."""
    import peer_servers
    reason = str(answer.get("unanswered") or answer.get("reason") or "server-answer-unreadable")
    if peer_servers.never_arrived(answer):
        print("%s delivery=refused reason=%s server=%s" % (head, reason, server))
        peer_servers._say("notice.servers.not_sent", "not sent: {server} - {why}", server=server, why=peer_servers.words(reason))
    else:
        print("%s delivery=unconfirmed reason=%s server=%s" % (head, reason, server))
        peer_servers._say("notice.servers.unknown", "not confirmed: {server} - {why}. Run the same command again: if the message "
                          "did arrive, it does not go in twice", server=server, why=peer_servers.words(reason))
    return code


def _copy_kept(steward, me, record, body, seal, line, refs, ref):
    """The letter's text beside its record, for `show` here; the letter itself is sealed on the other server."""
    pm = steward.peer_message
    with contextlib.suppress(OSError, ValueError):
        if not pm._transfer_path(ref).exists():
            pm._prepare_peer_message(body, _endpoint(steward, me), record["recipient"], refs=refs,
                                     request={"seal": seal, "line": line, "ref": ref})


def _copy_dropped(steward, ref):
    pm = steward.peer_message
    for path in (pm._transfer_path(ref), pm._payload_path(ref)):
        with contextlib.suppress(OSError, ValueError):
            # destructive-ok: reason=this call's own reading copy of a letter that was never sealed on the other server; boundary=<peer-state-root>/peer-messages/{transfers,payloads}/<ref>
            path.unlink()


def _letter_there(steward, me, record, reserved, body):
    """Send one reserved letter to the receiving server and settle the record by its answer.

    ``(answer, True)``: it is held there. ``(answer, False)``: it is not, and its reservation is
    gone. ``(answer, None)``: nobody knows, and the reservation waits for the same command."""
    import peer_servers
    request_id, number, role = record["id"], reserved["revision"], reserved["role"]
    line = pr.render_line(peer_servers.as_read_there(record), role, revision=number, label=reserved.get("label", ""),
                          body_lines=len(body.splitlines()))
    seal = pr.request_seal(request_id, number, role)
    refs = [pr.ref_for(request_id, number, role)] + (["peer-request-seq:%d" % reserved["n"]] if role == "followup" else [])
    unsure = [entry["ref"] for entry in pr.unconfirmed(record) if entry.get("server") and entry["ref"] != reserved["ref"]]
    over = [ref for ref in pr.message_refs(record) if ref != reserved["ref"]] if role == "request" else []
    letter = (steward, me, record, body, seal, line, refs)
    _copy_kept(*letter, reserved["ref"])
    answer = peer_servers.carry_letter(*letter, reserved["ref"], label=reserved.get("label", ""), over=over, unsure=unsure)
    asked = "unanswered" not in answer and answer.get("prompted") != "unverified"
    if answer.get("prompted") in ("true", "queued") and answer.get("ref") and isinstance(answer.get("to"), dict):
        ref, held = answer["ref"], [one for one in answer.get("held") or () if isinstance(one, str)]
        was, to = record["recipient"], answer["to"]     # (its seat may have gone on there: the record names who took it)
        who = {"harness": to.get("harness"), "session_id": to.get("session_id"), "server": was["server"],
               "name": "%s@%s" % (to.get("tag") or str(to.get("session_id"))[:8], was["server"])}
        try:
            pr.heard(request_id, held=held, missing=[one for one in unsure if one not in held], answered=reserved["ref"],
                     sessions=[[was["harness"], was["session_id"]]], who=who if pr._endpoint(who) else None)
            pr.confirm(request_id, reserved["ref"], ref)
        except (OSError, ValueError):
            return {**answer, "prompted": "unverified", "reason": "request-incomplete"}, None  # held there, not yet noted here
        if ref != reserved["ref"]:
            _copy_dropped(steward, reserved["ref"])
            _copy_kept(*letter, ref)
        steward._record(to_harness=who["harness"], to_name=who["name"], to_session_id=who["session_id"], kind=pr._ROLE_KIND[role][0],
                        summary_text=line, ref=refs, status=steward._PROMPT_LEDGER_STATUS[answer["prompted"]], transfer_ref=ref,
                        receipt="server:%s:%s" % (was["server"], answer.get("reason")),
                        surface="codex-queue" if who["harness"] == "codex" else who["harness"] + "-native")
        return answer, True
    if asked or not reserved.get("again") and peer_servers.never_arrived(answer):
        pr.heard(request_id, missing=[reserved["ref"]])
        pr.abort(request_id, reserved["ref"])
        _copy_dropped(steward, reserved["ref"])
        return answer, False
    return answer, None


def _sent_there(head, answer, server, extra=""):
    """The ordinary answer line of a request, and the server it went to."""
    import peer_servers
    via, why, to = answer.get("via"), answer.get("reason"), answer["to"]
    via = "" if via == "-" else via
    print("%s delivery=%s%s to=[%s] harness=%s via=%s reason=%s next=%s%s server=%s" % (
        head, _delivery(answer["prompted"]), extra, to.get("tag") or "?", to["harness"], via or "-", why or "-",
        _next_hint(via, why), " " + answer["load"] if answer.get("load") else "", server))
    peer_servers.say_sent(answer, server)
    return 0


def _request_there(args, steward, me, identity, reason, body):
    """A new request to a session on another registered server, or None to go on here (``peer_servers.place``)."""
    import peer_servers
    placed = peer_servers.place(args.target, identity, reason)
    if placed is None:
        return None
    if "here" in placed:
        return request(argparse.Namespace(**{**vars(args), "target": placed["here"], "text": body, "body_file": None,
                                             "body_stdin": False}), steward)
    if "several" in placed:
        peer_servers.say_several("request=- delivery=refused", args.target, placed["several"])
        return 5
    server = placed.get("unregistered") or placed["server"]
    who, why = (None, "server-not-registered") if "unregistered" in placed else peer_servers.request_recipient(placed)
    if who is None:
        return _not_reached("request=-", {"reason": why, "prompted": "false"}, server)
    title, label = args.title or body.strip().splitlines()[0], args.rev or ""
    digest = hashlib.sha256(body.encode()).hexdigest()
    record, reserved = pr.unanswered(me, who, title=title, label=label, digest=digest) or pr.open_request(
        _endpoint(steward, me), who, title=title, address=args.target, label=label, digest=digest)
    answer, held = _letter_there(steward, me, record, reserved, body)
    if held:
        return _sent_there("request=" + record["id"], answer, server)
    if held is None and peer_servers.never_arrived(answer):
        # This run reached nobody, but an earlier one may have: the request keeps waiting for its answer.
        answer = {**answer, "prompted": "unverified"}
    return _not_reached("request=" + (record["id"] if held is None else "-"), answer, server)


def _revise_there(steward, me, record, reserved, body, head):
    import peer_servers
    server = record["recipient"]["server"]
    answer, held = _letter_there(steward, me, record, reserved, body)
    if held:
        n = reserved["n"]
        return _sent_there(head, answer, server, " revision=%d supersedes=%d" % (n, n - 1) if reserved["what"] == "revision"
                           else " followup=%d" % n)
    if held is None and peer_servers.never_arrived(answer):
        answer = {**answer, "prompted": "unverified"}
    return _not_reached(head, answer, server)


def _cancel_there(steward, me, record, head):
    """Tell the receiving server that this request is taken back. It says whether its window was owed a notice."""
    import peer_servers
    request_id, server = record["id"], record["recipient"]["server"]
    cancel, revision = record["cancel"], record["revisions"][-1]["n"] if record["revisions"] else 1
    ref = cancel.get("untold") or secrets.token_hex(16)
    answer = peer_servers.carry_letter(
        steward, me, record, "요청 %s 취소: %s" % (request_id, cancel.get("reason") or record.get("title", "")),
        pr.request_seal(request_id, revision, "cancel"), pr.render_line(peer_servers.as_read_there(record), "cancel"),
        [pr.ref_for(request_id, revision, "cancel")], ref, over=pr.message_refs(record))
    if answer.get("notice") not in ("not-needed", "no-receiver") and answer.get("prompted") not in ("true", "queued"):
        pr.set_cancel_notice(request_id, "", untold=ref)
        reason = str(answer.get("unanswered") or answer.get("reason") or "server-answer-unreadable")
        print("%s state=cancelled notice=unconfirmed reason=%s server=%s" % (head, reason, server))
        peer_servers._say("notice.servers.cancel_untold", "cancelled here, but {server} did not confirm it - {why}. "
                          "Run the same command again to tell it", server=server, why=peer_servers.words(reason))
        return 5
    held = [one for one in answer.get("held") or () if isinstance(one, str)]
    pr.heard(request_id, held=held, missing=[one for one in pr.message_refs(record) if one not in held])
    if answer.get("notice"):
        pr.set_cancel_notice(request_id, "", skipped="no-receiver" if answer["notice"] == "no-receiver" else "")
        print("%s state=cancelled notice=%s%s" % (
            head, answer["notice"], " reason=recipient-session-ended" if answer["notice"] == "no-receiver" else ""))
        return 0
    pr.set_cancel_notice(request_id, answer["ref"])
    print("%s state=cancelled notice=%s" % (head, _delivery(answer["prompted"])))
    return 0


def _report_there(steward, me, record, kind, result, remaining, artifact, body, revision):
    """Ask the server that keeps the request to record this report, once however often it is asked.

    This session's ledger keeps the ref of a report no answer confirmed, as it does a message's
    (``peer_servers._open_ref``); the same report again goes under it."""
    import peer_servers
    server, name = record["requester"]["server"], record["id"]
    text = "\n".join(("[요청 답 %s] 판 %d %s" % (name, revision, kind), result, remaining, artifact, body)).rstrip("\n")
    ref = peer_servers._open_ref(steward, me["session_id"], name, text) or secrets.token_hex(16)
    answer = peer_servers.ask_record(steward, me, record, "report", {
        "kind": kind, "result": result, "remaining": remaining, "artifact": artifact, "body": body, "rev": revision}, ref)

    def kept(status, receipt):
        steward._record(to_harness=record["requester"]["harness"], to_name=name, to_session_id=record["requester"]["session_id"],
                        kind="report", summary_text=text, ref=[pr.ref_for(name.partition("@")[0], revision, "report")],
                        status=status, receipt=receipt, transfer_ref=ref, surface="unresolved")

    if not isinstance(answer.get("text"), str):
        if not peer_servers.never_arrived(answer):
            kept("unknown", "%s%s:%s" % (peer_servers._UNCONFIRMED, server, answer.get("unanswered") or answer.get("reason")))
        return _not_reached("report=" + name, answer, server)
    pr.told(record, answer.get("state"))
    if answer.get("refused"):
        return _refuse("report=" + name, answer["refused"], server=server)
    print(answer["text"].rstrip("\n"))
    if answer["code"] == 0:
        kept(steward._PROMPT_LEDGER_STATUS["queued"], "server:%s:recorded" % server)
    return answer["code"]


def _show_there(args, steward, me, record):
    """What the server that keeps the request shows of it; None (said why) when it does not answer."""
    import peer_servers
    server = record["requester"]["server"]
    answer = peer_servers.ask_record(steward, me, record, "show", {"rev": args.rev, "report": args.report})
    if isinstance(answer.get("text"), str) and not answer.get("refused"):
        pr.told(record, answer.get("state"))
        print(answer["text"].rstrip("\n"))
        return answer["code"]
    reason = str(answer.get("refused") or answer.get("unanswered") or answer.get("reason") or "server-answer-unreadable")
    if answer.get("refused"):
        pr.told(record, answer.get("state"))
    if args.report is not None:  # a report is kept there alone
        print("request=%s body=unreadable reason=%s server=%s" % (record["id"], reason, server))
        return 1
    peer_servers._say("notice.servers.shown_here", "note: {server} did not show it ({why}); this is the letter kept here, without "
                      "the reports", server=server, why=peer_servers.words(reason))
    return None


# --- request ---------------------------------------------------------------

def _resolve(steward, target, me=None):
    """``(identity, reason)`` for a request's recipient.

    A window whose session its first input will make (OpenCode's home route) is
    ``{harness, session_id: None, pane, seat}`` for a plain request (``me`` given): it is sealed
    for that window and native, and the record takes the receiving session at first receipt
    (``peer_request.UNBOUND``). A start name the caller opened that window under finds it too."""
    import peer_address
    options = {}
    if me is not None:
        options = {"unselected": True, "started": steward._own_start_entries(me["harness"], me["session_id"])}
    identity, reason = peer_address.resolve(target, server=steward._HERDR_SESSION, **options)
    sid = steward.peer_message.usable_session_id((identity or {}).get("session_id"))
    if (identity is not None and not reason and me is not None and identity.get("session_id") is None
            and identity.get("harness") in steward._PROMPT_HARNESSES
            and steward._window_first_input(identity) is not None):
        return identity, None
    if identity is None or reason or identity.get("harness") not in steward._PROMPT_HARNESSES or not sid:
        return None, reason or "target-session-unresolved"
    return {**identity, "session_id": sid}, None


def request(args, steward):
    me = _me(steward)
    if me is None:
        return _refuse("request=-", "sender-unknown")
    other = getattr(args, "discuss_with", None)
    discussion = getattr(args, "discussion", False) or other is not None
    synthesis = getattr(args, "synthesis", False)
    existing = _ID.fullmatch(args.target or "")
    cancel = getattr(args, "cancel", False)
    deadline = getattr(args, "deadline", None)
    if (discussion and getattr(args, "route", None)) or (other is not None and existing):
        return _refuse("request=-", "discussion-needs-new-request")
    if synthesis and not existing:
        return _refuse("request=-", "discussion-needs-request-id")
    if deadline is not None and not discussion:
        return _refuse("request=-", "deadline-needs-discussion")
    if deadline is not None and deadline <= time.time():
        return _refuse("request=-", "deadline-past")
    if existing:
        if getattr(args, "route", None):
            return _refuse("request=%s" % args.target, "route-needs-new-request")
        if discussion or synthesis or cancel:
            record = pr.load(args.target)
            if record and pr.discussion_parent(record) and (not cancel or not pr.revision_of(record, 2)):
                return _paired_request(args, steward, me, record)
            if discussion or synthesis:
                return _refuse("request=-", "discussion-needs-new-request")
        if cancel:
            return _cancel(args, steward, me)
        return _revise(args, steward, me)
    if cancel:
        return _refuse("request=-", "cancel-needs-request-id")
    body = _read_body(args).rstrip("\n")
    if not body.strip():
        return _refuse("request=-", "empty-body")
    routes = list(dict.fromkeys(getattr(args, "route", None) or ()))
    if getattr(args, "topic", None):
        import discussion_guest
        if any(discussion_guest.asked(one) is not None for one in (args.target, other)):
            return _guest_round(args, steward, me, body)
    # A plain request may reach a window whose session its first input makes; a route hand-off
    # or a discussion names sessions from the start.
    identity, reason = _resolve(steward, args.target, None if routes or discussion else me)
    pane = _started_pane(steward, me, args.target) if identity is None and reason == "target-name-not-found" else None
    if not (routes or discussion or pane) and (code := _request_there(args, steward, me, identity, reason, body)) is not None:
        return code
    if identity is None:
        # A request is bound to one exact session. An address Hearting cannot
        # resolve is refused, never kept pending under a guessed recipient.
        if pane:
            return _refuse("request=-", reason, 5, pane=pane,
                           hint="use-pane-address-instead-of-name")
        if (routes or discussion) and (code := _no_crossing((args.target,), "route" if routes else "discussion")) is not None:
            return code
        return _refuse("request=-", reason, 5)
    window = identity if identity["session_id"] is None else None
    sid = identity["session_id"] or pr.UNBOUND
    recipient = {"harness": identity["harness"], "session_id": sid}
    if recipient == me:
        return _refuse("request=-", "request-to-self")
    alias = lambda: steward.peer_message.peer_alias(recipient["harness"], sid)  # noqa: E731
    if routes:
        # The whole stream is checked here and again under the assignment locks.
        refused = _route_refusal(me, recipient, routes)
        if refused is not None:
            return refused
        body += _route_notes(me, alias(), routes)
    title = args.title or body.strip().splitlines()[0]
    label = args.rev or ""
    pair = None
    if other is not None:
        peer, reason = _resolve(steward, other)
        if peer is None and (code := _no_crossing((other,), "discussion")) is not None:
            return code
        if peer is None or pr._same(peer, me) or pr._same(peer, recipient):
            return _refuse("request=-", reason or "discussion-peers-not-distinct", 5 if reason else 1)
        pair = dict(recipient=pr._identity(_endpoint(steward, peer)), address=pr.clean(other, 200),
                    digest=hashlib.sha256(body.encode()).hexdigest())
    record, reserved = pr.open_request(_endpoint(steward, me),
                                       {**recipient, "name": args.target} if window else _endpoint(steward, recipient),
                                       title=title, address=args.target, label=label,
                                       discussion=discussion, deadline=deadline, pair=pair, topic=getattr(args, "topic", None))
    if pair:
        code = _paired_request(args, steward, me, record, body=body)
        _topic_kept(record, me)
        return code
    pane = identity.get("pane") if recipient["harness"] == "codex" or window else None
    code = _send_handed_request(steward, me, recipient, record, reserved, body, label, routes, pane=pane,
                                discussion=discussion, window=window)
    if discussion and not _topic_kept(record, me) and not record.get("topic") and pr.load(record["id"]):
        _topic_next(record, me)
    return code


def _guest_round(args, steward, me, body):
    """A topic's round with a temporary member (12-22) in the place of one session, or of both: the ordinary discussion between two, or
    the one between three, whose record on that side is a read-only unit route's (``discussion_guest``).

    Everybody is known before anything starts, and the member runs before anything is sent: one that cannot be had opens nothing."""
    import discussion_guest as G
    names = [name for name in (args.target, args.discuss_with) if name is not None]
    seats, members = {}, [(pr._name(_endpoint(steward, me)), me["harness"], G.session_model(me["harness"], me["session_id"]))]
    for name in names:
        if G.asked(name) is not None:
            continue
        who, reason = _resolve(steward, name)
        if who is None and (code := _no_crossing((name,), "discussion")) is not None:
            return code
        if who is None or pr._same(who, me):
            return _refuse("request=-", reason or "request-to-self", 5 if reason else 1)
        seats[name] = {"harness": who["harness"], "session_id": who["session_id"]}
        members.append((pr._name(_endpoint(steward, who)), who["harness"], G.session_model(who["harness"], who["session_id"])))
    title, until = args.title or body.strip().splitlines()[0], time.time() + pr.DISCUSSION_SECONDS
    sides = []                                     # (what was asked for, its endpoint, its `guest` where it is one)
    try:
        for name in names:
            guest = None
            if (selection := G.asked(name)) is not None:
                harness, model = selection
                place = G.seat(harness, members, model=model)
                guest = {**G.start(place, title, body, members, until), **({"named": True} if harness else {})}
                members.append((G.endpoint(guest)["name"], guest["harness"], guest["model"]))
            sides.append((name, G.endpoint(guest) if guest else _endpoint(steward, seats[name]), guest))
        pair = None
        if len(sides) > 1:
            name, who, guest = sides[1]
            pair = dict(recipient=pr._identity(who), address=pr.clean(name, 200), digest=hashlib.sha256(body.encode()).hexdigest(),
                        **({"guest": guest} if guest else {}))
        name, who, guest = sides[0]
        record, reserved = pr.open_request(_endpoint(steward, me), who, title=title, address=name, discussion=True, deadline=until,
                                           pair=pair, topic=args.topic, guest=guest)
    except (OSError, ValueError) as exc:
        for _name, _who, guest in sides:
            if guest:
                G.close(guest)
        if isinstance(exc, G.Refused):
            print(G.t("discuss.guest.refused", why=exc))
        return _refuse("request=-", "temporary-member-unavailable" if isinstance(exc, G.Refused) else "request-incomplete")
    if pair:
        return _paired_request(args, steward, me, record, body=body)
    return _open_guest(steward, me, record, reserved, body)


def _open_guest(steward, me, record, reserved, body):
    """A temporary member's opening: its route was started with it, so its record says so and nothing is sent."""
    import discussion_guest as G
    G.open_side(_endpoint(steward, me), record, reserved, body,
                pr.render_line(record, "request", revision=1, body_lines=len(body.splitlines())))
    guest = record["guest"]
    print("request=%s delivery=delivered to=%s harness=%s via=unit-route route=%s%s" % (
        record["id"], record["recipient"]["session_id"], guest["harness"], guest["route"],
        " model=" + guest["model"] if guest.get("model_selector") else ""))
    return 0


def _topic_kept(record, me):
    """Whether the discussion just opened became the first round of a record this window keeps from here (``discuss.keep``), which says its
    own next step. It is shown and said only: what goes wrong here leaves the discussion as it was sent."""
    if record.get("topic"):
        return False
    with contextlib.suppress(Exception, SystemExit):
        import discuss
        return discuss.keep(record["id"], me["harness"], me["session_id"])
    return False


def _topic_next(record, me):
    """The next step of a discussion that is, or may be, a round of the topic this session keeps a record of (12-22); display only."""
    with contextlib.suppress(Exception):
        import discussion_rounds
        if line := discussion_rounds.next_line(record, (me["harness"], me["session_id"])):
            print(line)


def _open_pair(steward, me, records, body):
    import peer_address

    root = records[0]
    pair = root["discussion_pair"]
    if "summary" in pair:
        return _refuse("request=" + root["id"], "discussion-closed")
    if len(records) == 1:
        peer, _ = pr.open_request(root["requester"], pair["recipient"], title=root["title"],
                                  address=pair["address"], label=pair["label"], parent=root, guest=pair.get("guest"))
        records.append(peer)
    print("request=%s request=%s" % (root["id"], pair["id"]), flush=True)
    if not body:
        for record in records:
            if opening := pr.revision_of(record, 1):
                body = (steward.peer_message.read_peer_payload(opening["transfer_ref"]) or {}).get("body", "")
                break
    if hashlib.sha256(body.encode()).hexdigest() != pair["digest"]:
        return _refuse("request=" + root["id"], "discussion-opening-mismatch")
    code = 0
    for record in records:
        record = pr.load_settled(record["id"])
        if record["state"] == "preparing":
            entry = pr.unconfirmed(record)[0]
            if record.get("guest"):
                code = _open_guest(steward, me, record, entry, body) or code
                continue
            pane = record.get("address")
            if record["recipient"]["harness"] != "codex" or not peer_address.is_pane_address(pane):
                pane = None
            code = _send_handed_request(steward, me, record["recipient"], record, entry, body,
                                        entry["label"], (), pane=pane, discussion=True) or code
    if code:
        print("request=%s delivery=refused next=%s %s --discussion"
              % (root["id"], pr.REQUEST_COMMAND, root["id"]))
    return code


def _paired_request(args, steward, me, record, *, body=None):
    head = "request=" + record["id"]
    if not pr._same(pr.current_requester(record), me):
        return _refuse(head, "not-the-requester")
    try:
        with pr.discussion_lock(record):
            if getattr(args, "cancel", False):
                root = pr.load(pr.discussion_parent(record)) or {}
                records = pr.settle_discussion(record, stop=True)
                codes = [_cancel(argparse.Namespace(target=item["id"], reason=args.reason), steward, me)
                         for item in map(_guest_finished, records) if item["state"] in pr._OPEN_STATES + ("preparing",)
                         and not pr.revision_of(item, 2)]
                code = max(codes) if codes else _refuse(head, "request-closed")
                if "summary" not in root.get("discussion_pair", {}):
                    print(pr.discussion_summary_text(records[0]["discussion_pair"]["summary"]))
                return code
            body = _read_body(args).rstrip("\n") if body is None else body
            if getattr(args, "synthesis", False):
                if not body.strip() or len(body.encode()) > 16384:
                    return _refuse(head, "discussion-synthesis-body-invalid")
                root = pr.settle_discussion(record, summary=body)[0]
                if root["discussion_pair"]["summary"] != body:
                    return _refuse(head, "discussion-closed")
                print(head)
                return 0
            return _open_pair(steward, me, pr.settle_discussion(record), body)
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else ""
        return _refuse(head, reason if re.fullmatch(r"[a-z0-9-]+", reason) else "request-incomplete")


def _send_handed_request(steward, me, recipient, record, reserved, body, label, routes, *, pane=None,
                         discussion=False, window=None):
    """``window`` is the window-bound identity of a request to a window with no session yet
    (``_resolve``): its message is sealed for that window, and ``recipient`` is the record's
    (``peer_request.UNBOUND`` until the first receipt)."""
    sid = recipient["session_id"]
    alias = ((lambda: window["pane"]) if window else  # noqa: E731
             (lambda: steward.peer_message.peer_alias(recipient["harness"], sid)))
    request_id = record["id"]
    line = pr.render_line(record, "request", revision=1, label=label,
                          body_lines=len(body.splitlines()))
    seal = pr.request_seal(request_id, 1, "request")
    committed = []

    def commit(ref):
        confirmed = request_id
        if ref != reserved["ref"]:
            pr.abort(request_id, reserved["ref"])
            transfer = steward.peer_message._read_transfer_record(ref)
            if not transfer or not pr.valid_seal(transfer.get("request")):
                raise ValueError("request-transfer-missing")
            confirmed = transfer["request"]["id"]
        pr.confirm(confirmed, ref, ref)
        committed.append(confirmed)

    refs = [pr.ref_for(request_id, 1, "request")]
    if routes:
        # Order: reserved request -> ownership row (checked again under the locks) -> seal.
        # Nothing is taken back afterwards: a send that fails says so (note=undelivered).
        import dispatch_seat_handover as handover
        try:
            handover.record_route_assignment(
                me["harness"], me["session_id"], recipient["harness"], sid, routes, request=request_id)
        except (OSError, ValueError) as exc:
            pr.abort(request_id, reserved["ref"])
            return _route_refused(exc, routes)
    rc, outcome, ref, via, why = _send(steward, pane or _label(steward, recipient), body, window or recipient, seal,
                                       line, refs, commit, ref=reserved["ref"],
                                       retry=(record["title"], reserved["label"]) if not (routes or discussion) else None)
    moved = "".join(" route=%s holder=%s" % (route, alias()) for route in routes)
    if not committed:
        dropped = pr.abort(request_id, reserved["ref"])
        if routes:
            # A sealed request still arrives on its own (its ref); only an unsealed one needs sending again.
            note = "undelivered" if dropped or not ref else "queued ref=" + ref
            print("request=- delivery=refused reason=%s%s note=%s" % (why or "seal-failed", moved, note))
            return rc or 5
        return _refuse("request=-", why or "seal-failed", rc or 5)
    taker = _taker(steward, ref, recipient)
    load_token = pr.recipient_load(taker["harness"], taker.get("session_id"))
    print("%s delivery=%s to=%s harness=%s via=%s reason=%s next=%s%s%s" % (
        "request=" + committed[0], _delivery(outcome), alias() if taker is recipient else _label(steward, taker),
        taker["harness"], via or "-", why or "-", _next_hint(via, why), moved,
        (" " + load_token) if load_token else ""))
    return 0 if outcome in ("true", "queued") else rc


# --- route hand-off (request --route) ----------------------------------------

_ROUTE_NOTE_BYTES = 2048


def _route_refusal(me, recipient, routes):
    """None when every route can move now, else the printed refusal's exit code."""
    import dispatch_seat_handover as handover
    try:
        handover.check_route_assignment(me["harness"], me["session_id"], recipient["harness"],
                                        recipient["session_id"], routes, handover._default_jobs())
    except (OSError, ValueError, TypeError) as exc:
        return _route_refused(exc, routes)


def _route_refused(exc, routes):
    """One refusal line per route that cannot move, each ending with what to do instead (``hint=``, en/ko
    catalog) when there is one. An error that is no refusal says what it was (``detail=``)."""
    import dispatch_seat_handover as handover
    if not isinstance(exc, handover.RouteAssignmentRefused):
        unreadable = isinstance(exc, (handover.RegistryUnreadable, TypeError))
        return _refuse("request=-", "registry-unreadable" if unreadable else "handover-unrecorded", 1,
                       route=",".join(routes), detail=" ".join(str(exc).split()) or type(exc).__name__)
    for word, route in exc.args:
        try:
            import work_intent
            hint = {"hint": work_intent.ui_translator()("handover.refused." + word)}
        except Exception:  # noqa: BLE001 - the line stands alone
            hint = {}
        _refuse("request=-", word, 1, route=route or ",".join(routes), **hint)
    return 1


def _recipient_ended(recipient):
    """True only when no receiver stands behind ``recipient`` any more.

    Two proofs, both required: the lineage read confirms there is no successor
    (`session_successor` answers `("", "")`; an unreadable, forked or otherwise
    unresolved read raises instead -- `follow` left the request on the original
    session in exactly that case, so an ended original alone never proves the
    successor a `/clear` may have left behind is gone), and the runtime's own
    proof says the session ended (`peer_steward_native.native_lifetime`: the
    steward end receipt / process proof, herdr rows and the native census).
    Anything else -- a successor stands there, a read fails, live or unknown --
    queues the notice as before; at delivery the pending row re-follows the
    lineage and reaches a successor readable by then."""
    try:
        import dispatch_seat_handover as handover
        if handover.session_successor(recipient.get("session_id"),
                                      harness=recipient.get("harness")) != ("", ""):
            return False
        from peer_steward_native import native_lifetime
        return native_lifetime(recipient.get("harness"), recipient.get("session_id")) == "ended"
    except Exception:  # noqa: BLE001 -- unconfirmed successor or proof queues the notice (the safe side)
        return False


def _route_notes(me, holder, routes):
    """C: record facts about each handed route, at most 2 KB each, cut from the end; which instructions
    belong to this stream is the receiver's reading. A route that does not read cleanly adds no lines."""
    import dispatch_seat_handover as handover
    jobs = handover._default_jobs()
    rows = list(handover.latest_rows(jobs).values()) if jobs else []
    try:
        card = _card_line(me)
    except Exception:  # noqa: BLE001 - reference text never blocks the hand-off
        card = ""
    notes = []
    for route in routes:
        try:
            mine = [(status, meta) for status, meta in rows if handover.route_identity(meta)[0] == route]
            lines = _route_lines(route, mine) + [
                "이제 %s가 받음: 완료 · 주의 알림 · start/correct/close" % holder] + ([card] if card else [])
            notes.append("\n".join(lines).encode("utf-8")[:_ROUTE_NOTE_BYTES].decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            continue
    return "\n\n--- handed route (runtime) ---\n" + "\n\n".join(notes) if notes else ""


def _route_lines(route, mine):
    import dispatch_seat_handover as handover
    import work_intent
    from dispatch_terminal_commit import terminal_slot
    status, meta = [(state, m) for state, m in mine if m.get("dispatch_depth") == "1"][-1]   # its last turn
    doc = handover.route_document(meta)
    if doc is None:
        raise ValueError("route-record-mismatch")  # a file at that path for another route or generation
    intent, text = work_intent.route_intent(doc), work_intent.sealed_summary(meta, meta["attempt_id"])
    lines = ["route %s · %s · %s · stage %s" % (route, doc.get("capability") or "-", status, meta.get("route_node") or "-")]
    lines += ["[의도] " + intent["intent"][:160]] if intent.get("intent") else []
    lines += ['사용자 원문: "%s"' % intent["original"][:160]] if intent.get("original") else []
    path = terminal_slot(Path(doc["artifact_root"]), route, meta["attempt_id"]) / work_intent.SUMMARY_NAME
    artifact = next((item.split(":", 1)[1].strip() for item in text.splitlines() if item.startswith(("산출물:", "Artifact:"))), "-")
    return lines + ["마지막 완료 요약: %s · 산출물: %s" % (path, artifact) if text else "마지막 완료 요약: 없음"]


def _card_line(me):
    """The sender's session card: its path and update time."""
    import time
    import dispatch_seat_handover as handover
    import session_tidy as st
    card = st.read_json(path := st.card_json_path(handover._assignment_seat(me["harness"], me["session_id"])))
    if not isinstance(card, dict) or not isinstance(card.get("body"), str):
        return ""
    when = time.strftime("%m-%d %H:%M", time.localtime(float(card.get("authored_at_epoch") or 0)))
    return "감독 카드: %s (갱신 %s) — 이 흐름에 맞는 것만 따르세요" % (path, when)


def _guest_finished(record):
    """``record``, its temporary member stopped where it has one (12-22): the round is over, so nothing of it runs on."""
    if record.get("guest"):
        import discussion_guest
        return discussion_guest.finish(record)
    return record


def _guest_followup(steward, me, record, reserved, body):
    """The opener's follow-up to a temporary member: sealed as any other, and carried by the turn its route then takes."""
    import discussion_guest as G
    head = "request=" + record["id"]
    if not reserved.get("reused"):
        G.seal(record, reserved, body, _endpoint(steward, me), record["recipient"], pr.render_line(
            record, "followup", revision=1, body_lines=len(body.splitlines())))
        record, _applied = pr.confirm(record["id"], reserved["ref"], reserved["ref"])
    record, why = G.follow_up(record, reserved["ref"])
    if why:
        print("%s delivery=refused reason=temporary-member-out" % head)
        print(G.t("discuss.guest.lost", name=pr._name(record["recipient"]), why=why))
        return 1
    print("%s delivery=delivered followup=1 to=%s harness=%s via=unit-route ref=%s" % (
        head, record["recipient"]["session_id"], record["recipient"]["harness"], reserved["ref"]))
    return 0


def _revise(args, steward, me):
    request_id = args.target
    head = "request=%s" % request_id
    record = pr.received(request_id, me)
    if record is None or record["state"] == "preparing":
        return _refuse(head, "request-unknown" if record is None else "request-incomplete")
    if not pr._same(pr.current_requester(record), me):
        return _refuse(head, "not-the-requester")
    current = pr.current_revision(record)
    discussion = current is not None and pr.discussion_revision(record, current["n"])
    if record["state"] not in pr._OPEN_STATES and not discussion:
        return _refuse(head, "request-closed")
    body = _read_body(args).rstrip("\n")
    if not body.strip():
        return _refuse(head, "empty-body")
    if pr.discussion_parent(record):         # (a temporary member's ended turn is in its record before this one's turn is asked for)
        for item in pr.discussion_records(record):
            if item.get("guest"):
                pr.load_settled(item["id"])
    if record.get("guest") and args.rev and args.rev != current.get("label"):
        return _refuse(head, "temporary-member-answers-one-discussion")
    try:
        # The number (a new revision, or a follow-up's serial) is fixed in this one
        # locked update, and the message is sealed under exactly that number.
        with pr.discussion_lock(record):
            record, reserved = pr.reserve_message(
                request_id, label=args.rev,
                digest=hashlib.sha256(body.encode()).hexdigest() if discussion or record["recipient"].get("server") else None,
                received=_receipts(steward, me) if discussion else None)
    except (OSError, ValueError) as exc:
        return _refuse(head, "request-incomplete" if isinstance(exc, OSError) else str(exc))
    if record["recipient"].get("server"):
        return _revise_there(steward, me, record, reserved, body, head)
    if record.get("guest"):
        import discussion_guest
        code = _guest_followup(steward, me, record, reserved, body)
        _topic_next(pr.load_settled(record["id"]), me)
        discussion_guest.hosted()
        return code
    if reserved.get("reused"):
        return _reused(steward, "%s followup=%d" % (head, reserved["n"]), reserved["ref"])
    recipient = pr.current_recipient(record)
    role, number, label = reserved["role"], reserved["revision"], reserved.get("label", "")
    new_revision = reserved["what"] == "revision"
    seal = pr.request_seal(request_id, number, role)
    line = pr.render_line(record, role, revision=number, label=label,
                          body_lines=len(body.splitlines()))
    refs = [pr.ref_for(request_id, number, role)]
    if not new_revision:
        refs.append("peer-request-seq:%d" % reserved["n"])
    state = {}

    def commit(ref):
        pr.confirm(request_id, reserved["ref"], ref)
        state["n"] = number

    with contextlib.ExitStack() as sending:
        if new_revision:
            try:
                sending.enter_context(pr.discussion_lock(record))
            except OSError:
                with contextlib.suppress(OSError, ValueError):
                    pr.abort(request_id, reserved["ref"])
                return _refuse(head, "request-incomplete")
        rc, outcome, ref, via, why = _send(steward, _label(steward, recipient), body,
                                           recipient, seal, line, refs, commit, ref=reserved["ref"])
        if new_revision and pr.discussion_parent(record):
            with contextlib.suppress(OSError, ValueError):
                for item in pr.settle_discussion(record):
                    _guest_finished(item)
    if "n" not in state:
        pr.abort(request_id, reserved["ref"])
        return _refuse(head, why or "seal-failed", rc or 5)
    if new_revision and record.get("topic"):
        pr.load_settled(request_id)      # (a new revision ends the round this discussion was: its document says so)
    extra = (" revision=%d supersedes=%d" % (number, number - 1) if new_revision
             else " followup=%d" % reserved["n"])
    if pr.discussion_revision(record, number):
        extra += " ref=" + reserved["ref"]
    recipient = _taker(steward, ref, recipient)
    load_token = pr.recipient_load(recipient["harness"], recipient.get("session_id"))
    print("%s delivery=%s%s to=%s harness=%s via=%s reason=%s next=%s%s" % (
        head, _delivery(outcome), extra,
        steward.peer_message.peer_alias(recipient["harness"], recipient["session_id"]),
        recipient["harness"], via or "-", why or "-", _next_hint(via, why),
        (" " + load_token) if load_token else ""))
    return 0 if outcome in ("true", "queued") else rc


def say(steward, me, request_id, words, at=None):
    """The person's words, sent into an open discussion between its turns (12-22): ``(their ref or "", why not)``. To a temporary
    member at work nothing can be sent: they wait sealed in its record, and its next turn carries them (none after its last).

    One sealed message to the other session, by the same carrier; ``show`` prints it by time in both. It takes no turn and moves no
    deadline (:func:`peer_request.reserve_said`), and whether it was received is its own row's to say."""
    record = pr.load_settled(request_id)
    if record is None or not pr._same(pr.current_requester(record), me):
        return "", "request-unknown" if record is None else "not-the-requester"
    try:
        if record.get("guest") and pr.revision_of(record, 1)["followups"]:
            return "", "temporary-member-at-its-last-answer"
        record, reserved = pr.reserve_said(request_id, words, digest=hashlib.sha256(words.encode()).hexdigest(), at=at)
    except (OSError, ValueError) as exc:
        return "", "request-incomplete" if isinstance(exc, OSError) else str(exc)
    if reserved.get("reused"):
        return reserved["ref"], ""
    if record.get("guest"):
        import discussion_guest
        discussion_guest.seal(record, reserved, words, _endpoint(steward, me), record["recipient"],
                              pr.render_line(record, "said", words=words))
        pr.confirm(request_id, reserved["ref"], reserved["ref"])
        return reserved["ref"], ""
    recipient, sent = pr.current_recipient(record), []

    def commit(ref):
        pr.confirm(request_id, reserved["ref"], ref)
        sent.append(ref)

    _rc, _outcome, _ref, _via, why = _send(
        steward, _label(steward, recipient), words, recipient, pr.request_seal(request_id, 1, pr._SAID_SEAL),
        pr.render_line(record, "said", words=words),
        [pr.ref_for(request_id, 1, "said"), "peer-request-seq:%d" % reserved["n"]], commit, ref=reserved["ref"])
    if not sent:
        pr.abort(request_id, reserved["ref"])
        return "", why or "seal-failed"
    return sent[0], ""


def _cancel(args, steward, me):
    request_id = args.target
    head = "request=%s" % request_id
    record = pr.received(request_id, me)
    if record is None:
        return _refuse(head, "request-unknown")
    if not pr._same(pr.current_requester(record), me):
        return _refuse(head, "not-the-requester")
    if (record.get("cancel") or {}).get("untold"):
        return _cancel_there(steward, me, record, head)  # cancelled before; the other server never confirmed it
    if record["state"] not in pr._OPEN_STATES + ("preparing",):
        return _refuse(head, "request-closed")
    reason = args.reason or ""
    try:
        record = pr.cancel(request_id, reason=reason)
    except ValueError as exc:
        return _refuse(head, str(exc))
    if record.get("guest"):
        _guest_finished(record)
        print("%s state=cancelled notice=not-needed" % head)
        return 0
    if record["recipient"].get("server"):
        return _cancel_there(steward, me, record, head)
    # Whether a notice is owed is read only now that the cancel is recorded: a
    # carrier that had not handed a row over by now will not hand it over.
    if not _handed_over(steward, record):
        print("%s state=cancelled notice=not-needed" % head)
        return 0
    recipient = pr.current_recipient(record)
    if _recipient_ended(recipient):
        # No receiver stands behind this address any more (a confirmed
        # successor would already be `recipient`): queueing the notice would
        # leave it waiting in front of a closed session. The cancel itself is
        # recorded; the reply says why no notice follows.
        pr.set_cancel_notice(request_id, "", skipped="no-receiver")
        print("%s state=cancelled notice=no-receiver reason=recipient-session-ended" % head)
        return 0
    revision = record["revisions"][-1]["n"] if record["revisions"] else 1
    body = "요청 %s 취소: %s" % (request_id, reason or record.get("title", ""))
    line = pr.render_line(record, "cancel")
    sent = {}

    def commit(ref):
        pr.set_cancel_notice(request_id, ref)
        sent["ref"] = ref

    rc, outcome, ref, via, why = _send(
        steward, _label(steward, recipient), body, recipient,
        pr.request_seal(request_id, revision, "cancel"), line,
        [pr.ref_for(request_id, revision, "cancel")], commit)
    if "ref" not in sent:
        pr.set_cancel_notice(request_id, "", failed=why or "seal-failed")
        print("%s state=cancelled notice=refused reason=%s" % (head, why or "seal-failed"))
        return 0
    print("%s state=cancelled notice=%s" % (head, _delivery(outcome)))
    return 0


# --- report ----------------------------------------------------------------

def _open_received(me):
    return [record for record in pr.session_requests(me["harness"], me["session_id"])["in"]
            if record["state"] in pr._OPEN_STATES]


def _discussion_answer(record, kind, result, remaining, artifact, detail):
    revision = "%s 판 1" % record["id"]
    partial = pr.discussion_partial(record)
    evidence = [revision]
    if partial:
        evidence[0] += " 답 %d" % partial["n"]
    if pr.revision_of(record, 1)["followups"]:
        evidence.append(revision + " 추가 확인")
    if artifact:
        evidence.append(artifact)
    if kind == "reject":
        remaining = result
        result = partial["result"] if partial else ""
    summary = pr.discussion_summary(result, remaining, " · ".join(evidence))
    return summary + "\n\n" + detail if detail.strip() else summary


def report(args, steward):
    me = _me(steward)
    if me is None:
        return _refuse("report=-", "sender-unknown")
    if args.partial and args.reject is not None:
        return _refuse("report=-", "partial-and-reject")
    if args.rq:
        record = pr.received(args.rq, me)
        if record is None:
            return _refuse("report=%s" % args.rq, "request-unknown")
        if record["state"] == "preparing":
            return _refuse("report=%s" % args.rq, "request-incomplete")
        if not pr._same(pr.current_recipient(record), me):
            return _refuse("report=%s" % args.rq, "reporter-not-recipient")
    else:
        candidates = _open_received(me)
        if not candidates:
            return _refuse("report=-", "no-open-request")
        if len(candidates) > 1:
            print("report=- delivery=refused reason=request-ambiguous candidates=%s" % ",".join(
                record["id"] for record in candidates))
            return 1
        record = candidates[0]
    request_id = record["id"]
    head = "report=%s" % request_id
    kind = "partial" if args.partial else "reject" if args.reject is not None else "final"
    result = args.reject if kind == "reject" else (args.result or "")
    body = ""
    path = args.file or args.body_file
    if path:
        with open(path, encoding="utf-8", errors="replace", newline="") as handle:
            body = handle.read()
    elif args.body_stdin:
        body = sys.stdin.read()
    detail = body
    if not body.strip():
        pieces = [result, ("남은 것: " + args.remaining) if args.remaining else ""]
        body = "\n".join(piece for piece in pieces if piece)
    if not body.strip():
        return _refuse(head, "report-empty")
    if not result:
        result = body.strip().splitlines()[0]
    rows = _rows(steward, record)
    if args.rev is not None:
        revision = args.rev
    else:
        # The newest revision this session (or its confirmed predecessor) received; failing
        # that, the newest one delivered to it. A convenience only: the guidance's explicit
        # --rev is what separates a late report of an older revision.
        mine = _revision_receipt_sessions(me)
        received = [r["n"] for r in record["revisions"]
                    if _received_by(rows.get(r["transfer_ref"]), mine)]
        delivered = [r["n"] for r in record["revisions"]
                     if _delivered_to(rows.get(r["transfer_ref"]), mine)]
        if not received and not delivered:
            return _refuse(head, "report-revision-unreceived",
                           revisions=",".join(str(r["n"]) for r in record["revisions"]),
                           next="report %s --rev N" % request_id)
        revision = max(received or delivered)
    if record["requester"].get("server"):
        return _report_there(steward, me, record, kind, result, args.remaining or "", args.artifact or "", body, revision)
    return record_report(steward, me, record, kind, result, args.remaining, args.artifact, body, detail=detail, revision=revision)


def record_report(steward, me, record, kind, result, remaining, artifact, body, *, revision, detail="", ref=None, sender=None):
    """Record one report of ``me`` on a request kept here and send it to its requester; the answer lines.

    ``me`` on another registered server (``peer_servers``): ``sender`` is that session as its server
    names it, and ``ref`` the one it fixed, so the same report asked again is recorded once."""
    request_id = record["id"]
    head = "report=%s" % request_id
    discussion = pr.discussion_revision(record, revision)
    digest = hashlib.sha256(json.dumps([kind, result, remaining or "", artifact or "", body],
                                      ensure_ascii=False).encode()).hexdigest() if discussion else None
    try:
        # The report's number (and whether it is late) is fixed in this one locked
        # update; its message is sealed under exactly that number.
        record, reserved = pr.reserve_report(
            request_id, kind=kind, revision=revision, result=result,
            remaining=remaining or "", artifact=artifact or "",
            reporter=_endpoint(steward, me), digest=digest,
            received=_receipts(steward, me) if discussion else None, ref=ref)
    except pr.ReportRecipientChanged as exc:
        recipient = exc.recipient
        return _refuse(head, str(exc), recipient=f"{recipient['harness']}:{recipient['session_id']}")
    except ValueError as exc:
        return _refuse(head, str(exc))
    if reserved.get("reused") and ref:
        row = _row(steward, ref) or {}
        print("%s kind=%s revision=%d late=%s state=%s delivery=%s via=- reason=already-recorded next=- number=%d" % (
            head, kind, revision, str(bool(reserved["late"])).lower(), record["state"],
            _delivery("true" if row.get("state") == "received" else "queued"), reserved["n"]))
        return 0
    if reserved.get("reused"):
        return _reused(steward, "%s kind=%s revision=%d state=%s number=%d" % (
            head, kind, revision, record["state"], reserved["n"]), reserved["ref"])
    if discussion and kind != "partial":
        body = _discussion_answer(record, kind, result, remaining, artifact, detail)
    target = pr.revision_of(record, revision)
    number, late, role = reserved["n"], reserved["late"], reserved["role"]
    synthetic = {"n": number, "revision": revision, "kind": kind, "result": reserved["result"],
                 "late": late, "elapsed": max(0.0, reserved["at"] - (target.get("created") or reserved["at"]))}
    requester = pr.current_requester(record)
    line = pr.render_line(record, role, report=synthetic)
    seal = pr.request_seal(request_id, revision, role)
    refs = [pr.ref_for(request_id, revision, role), "peer-request-seq:%d" % number]
    state = {}

    def commit(ref):
        _record, state["report"] = pr.confirm(request_id, reserved["ref"], ref)

    rc, outcome, _ref, via, why = _send(steward, _label(steward, requester), body,
                                        requester, seal, line, refs, commit, ref=reserved["ref"], sender=sender)
    if "report" not in state:
        pr.abort(request_id, reserved["ref"])
        return _refuse(head, why or "seal-failed", rc or 5)
    after = pr.load_settled(request_id)
    applied = state["report"] or {}
    print("%s kind=%s revision=%d late=%s state=%s delivery=%s via=%s reason=%s next=%s number=%d%s" % (
        head, kind, revision, str(bool(applied.get("late", late))).lower(), after["state"],
        _delivery(outcome), via or "-", why or "-", _next_hint(via, why), number,
        " ref=" + reserved["ref"] if discussion else ""))
    # A transfer retry never repeats a report; running this command again does.
    if not discussion:
        print("report-again: running this command again sends report %d (a new report, not a retry)"
              % (number + 1))
    return 0 if outcome in ("true", "queued") else rc


# --- show ------------------------------------------------------------------

def _party(record, me):
    return any(pr._same(who, me) for who in (
        record["requester"], record["recipient"], pr.current_requester(record),
        pr.current_recipient(record)))


def _revision_parts(record, revision):
    number = revision["n"]
    opening = [("revision %d" % number, revision["transfer_ref"])]
    followups = [("followup %d" % (index + 1), ref) for index, ref in enumerate(revision["followups"])]
    if not pr.discussion_revision(record, number):
        return opening + followups
    replies = [report for report in record["reports"] if report["revision"] == number]
    partial = [("report %d" % r["n"], r["transfer_ref"]) for r in replies if r["kind"] == "partial"]
    final = [("report %d" % r["n"], r["transfer_ref"]) for r in replies if r["kind"] != "partial"]
    if not record.get("said"):
        return opening + partial + followups + final
    # 12-22: with the person's words among them all of it stands by time (a follow-up's is its event's, else its answer's before it).
    asked = [event["at"] for event in record.get("events") or () if event.get("event") == "followup" and event.get("revision") == number]
    at = {ref: when for (_name, ref), when in zip(followups, asked)}
    at.update({r["transfer_ref"]: r["at"] for r in replies})
    before = max([r["at"] for r in replies if r["kind"] == "partial"], default=revision["created"])
    said = [("said %d · the person's words, as said · %s" % (word["n"], time.strftime("%m-%d %H:%M", time.localtime(word["at"]))),
             word["transfer_ref"]) for word in record["said"]]
    at.update({word["transfer_ref"]: word["at"] for word in record["said"]})
    turns = opening + partial + followups + final + said
    return opening + sorted(turns[1:], key=lambda part: at.get(part[1], before))


def _show_discussion_next(steward, record, revision, me, *, report=None):
    if record["state"] not in pr._OPEN_STATES or revision["state"] != "current":
        return
    if pr._same(pr.current_requester(record), me):
        if (report is None or report == pr.discussion_partial(record)) and pr.discussion_followup_ready(
                record, revision, _receipts(steward, me)):
            print('next=%s %s "<추가 확인>"' % (pr.REQUEST_COMMAND, record["id"]))
    elif report is None and pr._same(pr.current_recipient(record), me):
        kinds = pr.discussion_report_kinds(record, revision, _receipts(steward, me))
        commands = pr.report_commands(record["id"], revision["n"])
        for kind in kinds:
            command = commands[kind]
            if kind == "final":
                command = pr.discussion_final_command(command)
            print("report-%s: %s" % (kind, command))


def _show_pair(steward, record, me, *, allow_next):
    records = pr.settle_discussion(record)
    pair = records[0]["discussion_pair"]
    if "summary" in pair:
        print(pr.discussion_summary_text(pair["summary"]))
    elif allow_next and len(records) == 2 and all(item["state"] in pr._CLOSED_STATES for item in records):
        print("next=" + pr.discussion_synthesis_command(record["id"]))
    elif allow_next and any(item["state"] in pr._CLOSED_STATES and not pr.discussion_partial(item) and not pr.guest_out(item)
                            for item in records):
        print("next=%s %s --cancel" % (pr.REQUEST_COMMAND, record["id"]))
    elif allow_next and pr.discussion_cross_ready(record, received := _receipts(steward, me)):
        for item in records:
            if item["state"] in pr._OPEN_STATES and pr.discussion_followup_ready(
                    item, pr.current_revision(item), received):
                print('next=%s %s "<추가 확인>"' % (pr.REQUEST_COMMAND, item["id"]))


def show(args, steward, *, me=None, there=None):
    """``me``: a session on another registered server that may read this request by that server's word
    (``peer_servers``); ``there``: the delivery states of the letters it holds, by ref."""
    me = me or _me(steward)
    if me is None:
        print("show reason=sender-unknown")
        return 1
    if not args.rq:
        listing = pr.session_requests(me["harness"], me["session_id"])
        count = 0
        for side, mark in (("in", "←"), ("out", "→")):
            for record in listing[side]:
                if record["state"] in pr._OPEN_STATES + ("preparing",) or args.all:
                    other = record["requester" if side == "in" else "recipient"]
                    shown = "unconfirmed" if record["state"] == "preparing" else record["state"]
                    if record["state"] != "preparing" and pr.unconfirmed(record):
                        shown += ",unconfirmed"
                    print("%s %s %s %s │ %s" % (mark, record["id"], shown,
                                                pr._name(other), record.get("title", "")))
                    if side == "in" and record["state"] in pr._OPEN_STATES:
                        revision = pr.current_revision(record)
                        if pr.discussion_revision(record, revision["n"]):
                            _show_discussion_next(steward, record, revision, me)
                        else:
                            print("  %s" % pr.report_commands(record["id"], revision["n"])["final"])
                    count += 1
        if not count:
            print("requests=none")
        return 0
    record = pr.received(args.rq, me)
    if record is None:
        print("request=%s reason=request-unknown" % args.rq)
        return 1
    if there is None and not _party(record, me):
        print("request=%s reason=not-a-party" % args.rq)
        return 1
    if record["requester"].get("server"):
        code = _show_there(args, steward, me, record)
        if code is not None:
            return code
    rows = _rows(steward, record)
    seen = record
    if me.get("server"):
        import peer_servers
        seen, rows = peer_servers.as_read_there(record), {**rows, **{ref: {"state": state} for ref, state in there.items()}}
    for line in pr.describe(seen, rows=rows):
        print(line)
    if record["state"] == "preparing":
        # Its first revision has no seal: shown, kept, and not readable yet.
        print("body=unreadable reason=request-incomplete")
        return 1
    report = None
    if args.report is not None:
        report = next((item for item in record["reports"] if item["n"] == args.report), None)
        if report is None:
            print("body=unreadable reason=report-unknown")
            return 1
        revision = pr.revision_of(record, report["revision"])
        refs = [("report %d" % report["n"], report["transfer_ref"])]
    else:
        revision = pr.revision_of(record, args.rev) if args.rev else pr.current_revision(record)
        if revision is None:
            print("body=unreadable reason=revision-unknown")
            return 1
        refs = _revision_parts(record, revision)
    discussion = revision and pr.discussion_revision(record, revision["n"])
    if not discussion and args.report is None and pr._same(pr.current_recipient(record), me) \
            and record["state"] in pr._OPEN_STATES:
        for kind, command in pr.report_commands(record["id"], revision["n"]).items():
            print("report-%s: %s" % (kind, command))
    status = 0
    for label, ref in refs:
        try:
            payload = steward.peer_message.read_peer_payload(ref)
            body = (payload or {}).get("body")
            if not isinstance(body, str):
                raise ValueError("peer-payload-missing")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            pr.note_body_unreadable(record["id"], str(exc))
            print("body=unreadable reason=%s part=%s" % (exc, label))
            status = 1
            continue
        print("--- %s (sealed body) ---" % label)
        print(body.rstrip("\n"))
        print("--- end ---")
    if pr.discussion_parent(record) and pr._same(pr.current_requester(record), me):
        with contextlib.suppress(OSError, ValueError), pr.discussion_lock(record):
            _show_pair(steward, record, me, allow_next=status == 0)
    elif discussion and status == 0:
        _show_discussion_next(steward, record, revision, me, report=report)
    if record.get("topic") and pr._same(pr.current_requester(record), me):
        _topic_next(record, me)
    return status
