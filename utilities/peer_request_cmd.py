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
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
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


def _send(steward, label, body, recipient, seal, line, refs, on_prepared, ref=None, *, retry=None, **sender):
    """One sealed send through `cmd_prompt`. Returns ``(rc, outcome, ref, via, reason)``.

    ``ref`` is the transfer ref the request record reserved for this message."""
    ns = argparse.Namespace(target=label, text=body, body_file=None, body_stdin=False,
                            no_trailer=False, ref=list(refs))
    captured = io.StringIO()
    request = {"seal": seal, "line": line, "retry": retry}
    if ref is not None:
        request["ref"] = ref
    with contextlib.redirect_stdout(captured):
        rc = steward.cmd_prompt(ns, resolved_recipient=recipient, on_prepared=on_prepared,
                                request=request, **sender)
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
    if identity is None:
        # A request is bound to one exact session. An address Hearting cannot
        # resolve is refused, never kept pending under a guessed recipient.
        if reason == "target-name-not-found" and (pane := _started_pane(steward, me, args.target)):
            return _refuse("request=-", reason, 5, pane=pane,
                           hint="use-pane-address-instead-of-name")
        return _refuse("request=-", reason, 5)
    window = identity if identity["session_id"] is None else None
    sid = identity["session_id"] or pr.UNBOUND
    recipient = {"harness": identity["harness"], "session_id": sid}
    if recipient == me:
        return _refuse("request=-", "request-to-self")
    alias = lambda: steward.peer_message.peer_alias(recipient["harness"], sid)  # noqa: E731
    if routes:
        # The whole stream is checked here and again under the assignment locks.
        refused = _route_refusal(me, recipient, routes, reserve=lambda jobs, bindings:
                                _reserve_route(steward, me, recipient, jobs, bindings, body, args))
        if refused is not None:
            return refused
        body += _route_notes(me, alias(), routes)
    title = args.title or body.strip().splitlines()[0]
    label = args.rev or ""
    pair = None
    if other is not None:
        peer, reason = _resolve(steward, other)
        if peer is None or pr._same(peer, me) or pr._same(peer, recipient):
            return _refuse("request=-", reason or "discussion-peers-not-distinct", 5 if reason else 1)
        pair = dict(recipient=pr._identity(_endpoint(steward, peer)), address=pr.clean(other, 200),
                    digest=hashlib.sha256(body.encode()).hexdigest())
    record, reserved = pr.open_request(_endpoint(steward, me),
                                       {**recipient, "name": args.target} if window else _endpoint(steward, recipient),
                                       title=title, address=args.target, label=label,
                                       discussion=discussion, deadline=deadline, pair=pair, topic=getattr(args, "topic", None))
    if pair:
        return _paired_request(args, steward, me, record, body=body)
    pane = identity.get("pane") if recipient["harness"] == "codex" or window else None
    code = _send_handed_request(steward, me, recipient, record, reserved, body, label, routes, pane=pane,
                                discussion=discussion, window=window)
    if discussion and not record.get("topic") and pr.load(record["id"]):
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
        if who is None or pr._same(who, me):
            return _refuse("request=-", reason or "request-to-self", 5 if reason else 1)
        seats[name] = {"harness": who["harness"], "session_id": who["session_id"]}
        members.append((pr._name(_endpoint(steward, who)), who["harness"], G.session_model(who["harness"], who["session_id"])))
    title, until = args.title or body.strip().splitlines()[0], time.time() + pr.DISCUSSION_SECONDS
    sides = []                                     # (what was asked for, its endpoint, its `guest` where it is one)
    try:
        for name in names:
            guest = None
            if (harness := G.asked(name)) is not None:
                place = G.seat(harness, members)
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
    print("request=%s delivery=delivered to=%s harness=%s via=unit-route route=%s" % (
        record["id"], record["recipient"]["session_id"], record["recipient"]["harness"], record["guest"]["route"]))
    return 0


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


def _send_handed_request(steward, me, recipient, record, reserved, body, label, routes, *, pane=None, assigned=False,
                         discussion=False, window=None, **sender):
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
    if routes and not assigned:
        # Order: reserved request -> ownership row (checked again under the locks) -> seal.
        # Nothing is taken back afterwards: a send that fails says so (note=undelivered).
        import dispatch_seat_handover as handover
        try:
            assigned = bool(handover.record_route_assignment(
                me["harness"], me["session_id"], recipient["harness"], sid, routes, request=request_id))
        except (OSError, ValueError) as exc:
            pr.abort(request_id, reserved["ref"])
            return _route_refused(exc, routes)
    rc, outcome, ref, via, why = _send(steward, pane or _label(steward, recipient), body, window or recipient, seal,
                                       line, refs, commit, ref=reserved["ref"],
                                       retry=(record["title"], reserved["label"]) if not (routes or discussion) else None,
                                       **sender)
    moved = "".join(" route=%s holder=%s" % (route, alias()) for route in routes)
    if not committed:
        dropped = (pr._sealed(request_id, reserved) is False if record.get("route", {}).get("assigned_at")
                   else pr.abort(request_id, reserved["ref"]))
        if assigned:
            # A sealed request still arrives on its own (its ref); only an unsealed one needs sending again.
            note = "undelivered" if dropped or not ref else "queued ref=" + ref
            print("request=- delivery=refused reason=%s%s note=%s" % (why or "seal-failed", moved, note))
            return rc or 5
        return _refuse("request=-", why or "seal-failed", rc or 5)
    load_token = pr.recipient_load(recipient["harness"], recipient.get("session_id"))
    print("%s delivery=%s to=%s harness=%s via=%s reason=%s next=%s%s%s" % (
        "request=" + committed[0], _delivery(outcome), alias(),
        recipient["harness"], via or "-", why or "-", _next_hint(via, why), moved,
        (" " + load_token) if load_token else ""))
    return 0 if outcome in ("true", "queued") else rc


# --- route hand-off (request --route) ----------------------------------------

_ROUTE_NOTE_BYTES = 2048


def _reserved_routes(route):
    return {route["id"]: [route["route_hash"], route["node"]], **route.get("others", {})} if route else {}


def _route_refusal(me, recipient, routes, *, reserve):
    import dispatch_seat_handover as handover
    jobs = handover._default_jobs()
    parties = me["harness"], me["session_id"], recipient["harness"], recipient["session_id"]
    try:
        try:
            handover.check_route_assignment(*parties, routes, jobs)
        except handover.RouteAssignmentRefused as exc:
            if exc.args[0] != "route-running":
                raise
            bindings, _ = handover.check_route_assignment(*parties, routes, jobs, reserve=True)
            return reserve(jobs, bindings)
    except (OSError, ValueError, TypeError) as exc:
        return _route_refused(exc, routes)


def _reserve_route(steward, me, recipient, jobs, bindings, body, args):
    import dispatch_recipient_inbox as inbox
    from work_intent import ui_translator

    routes = {b["route"]: [b["hash"], b["node"]] for b in bindings}
    for request_id in pr._record_ids():
        pending = _reserved_routes(pr.reserved_route(pr.load(request_id)))
        if any(identity[0] == pending.get(route, [None])[0] for route, identity in routes.items()):
            return _refuse("request=-", "route-reserved", route=",".join(routes))
    record, _ = pr.open_request(_endpoint(steward, me), _endpoint(steward, recipient),
                                title=args.title or body.strip().splitlines()[0], address=args.target, label=args.rev or "")
    request_id = record["id"]
    with pr.request_lock(request_id):
        record = pr._load_for_update(request_id)
        if record["state"] != "preparing":
            return _refuse("request=" + request_id, "request-closed")
        inbox.bump_edge_generation(jobs.parent, edit=lambda state: state.setdefault("reserved_requests", []).append(request_id))
        first, *others = routes
        record["route"] = dict(id=first, route_hash=routes[first][0], node=routes[first][1],
                               body=body.encode()[:_ROUTE_NOTE_BYTES].decode("utf-8", "ignore"),
                               reserved_at=time.time(), others={key: routes[key] for key in others})
        pr._store(record)
    holder = steward.peer_message.peer_alias(recipient["harness"], recipient["session_id"])
    print(f"request={request_id} delivery=reserved to={holder} harness={recipient['harness']}"
          + "".join(f" route={route} holder={holder}" for route in routes))
    print(ui_translator()("handover.reserved", route=",".join(routes), holder=holder, request=request_id))
    return 0


def _route_refused(exc, routes, *, notice=False):
    """The refusal line, ending with what to do instead (``hint=``, en/ko catalog) when there is one."""
    import dispatch_seat_handover as handover
    if isinstance(exc, handover.RouteAssignmentRefused):
        word, named = exc.args[0], exc.args[1:]
    else:
        unreadable = isinstance(exc, (handover.RegistryUnreadable, TypeError))
        word, named = ("registry-unreadable" if unreadable else "handover-unrecorded"), ()
    try:
        import work_intent
        hint = {"hint": work_intent.ui_translator()("handover.refused." + word)}
    except Exception:  # noqa: BLE001 - an error word has no entry; the line stands alone
        hint = {}
    if notice:
        return word, hint.get("hint", word)
    return _refuse("request=-", word, 1, route=",".join(named or routes), **hint)


def _abort_handed_request(request_id, entry):
    pr.abort(request_id, entry["ref"])
    record = pr.load_settled(request_id)
    if record and record["state"] == "preparing":
        pr.cancel(request_id)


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


def _notify_handed_cancel(steward, me, record):
    request_id, cancel = record["id"], record["cancel"]
    if cancel["notice_ref"] or _handed_over(steward, record):
        return
    recipient = pr.current_recipient(record)
    if _recipient_ended(recipient):
        pr.set_cancel_notice(request_id, "", skipped="no-receiver")
        return
    revision = record["revisions"][-1]["n"] if record["revisions"] else 1
    body = "요청 %s 취소: %s" % (request_id, cancel["reason"] or record["title"])
    _send(steward, _label(steward, recipient), body, recipient, pr.request_seal(request_id, revision, "cancel"),
          pr.render_line(record, "cancel"), [pr.ref_for(request_id, revision, "cancel")],
          lambda ref: pr.set_cancel_notice(request_id, ref), sender=me)


def resolve_reservation(steward, jobs, latest, request_id):
    """True when the runner can retire this request's discovery hint."""
    import dispatch_seat_handover as handover
    import session_notice
    import unit_continue as UC
    from work_intent import ui_translator

    record = pr.load(request_id)
    route = pr.reserved_route(record, include_assigned=True)
    if not route and record and record["state"] == "cancelled":
        route = record.get("route")
    if not isinstance(route, dict) or not route.get("id"):
        return True
    routes = _reserved_routes(route)
    entry = next((item for item in pr._sending(record, "revision") if item["revision"] == 1), None)
    word, reason = "", route.get("note", "")
    if not route.get("assigned_at"):
        if not entry:
            return True
        word = "cancelled" if record["state"] == "cancelled" else "route-running"
        if word == "route-running" and all((turns := UC.chain(latest, rid, UC.OWNER))
                                         and turns[-1][1] not in handover.OPEN_ROW_STATUSES for rid in routes):
            sender, receiver = pr.current_requester(record), pr.current_recipient(record)
            parties = sender["harness"], sender["session_id"], receiver["harness"], receiver["session_id"]
            try:
                handover.check_route_assignment(*parties, routes, jobs, expected=routes)
                with pr.request_lock(request_id):
                    record = pr.load(request_id)
                    if pr.reserved_route(record) != route:
                        return False
                    handover.record_route_assignment(*parties, routes, jobs=jobs, request=request_id, expected=routes)
                    route = record["route"]
                    route["assigned_at"] = time.time()
                    pr._store(record)
            except handover.RouteAssignmentRefused as exc:
                word, reason = _route_refused(exc, routes, notice=True)
            except (OSError, ValueError, TypeError):
                if route.get("assigned_at"):
                    return False  # The next pass can recover the assign row.
                word = "route-finishing"
            else:
                word = ""
    if word and word not in {"route-running", "route-finishing"}:
        bindings = {(handover._jobs_key(jobs), rid, *identity) for rid, identity in routes.items()}
        if any(row.get("source") == "assign" and row.get("request") == request_id
               and bindings == {handover._lineage_identity_key(b) for b in row["bindings"]}
               for rows in handover.lineage_graph().ledger_rows.values() for row in rows):
            word, reason = "", "note=undelivered"
        elif word == "cancelled":
            return True
    kind, holder = "reserved", pr._name(record["recipient"])
    if word in {"route-running", "route-finishing"}:
        if time.time() - route["reserved_at"] < steward._FLUSH_STUCK_HOURS * 3600:
            return False
    elif word:
        if pr.reserved_route(pr.load(request_id)) != route:
            return False
        kind = "reserved-refused"
        _abort_handed_request(request_id, entry)
    else:
        kind = "fire"
        me, recipient = pr.current_requester(record), pr.current_recipient(record)
        holder = steward.peer_message.peer_alias(recipient["harness"], recipient["session_id"])
        if entry and not reason and not record["revisions"] and pr._sealed(request_id, entry) is not True:
            try:
                with contextlib.redirect_stdout(output := io.StringIO()):
                    rc = _send_handed_request(steward, me, recipient, record, entry, route["body"] + _route_notes(me, holder, routes),
                                              entry["label"], routes, assigned=True, sender=me)
                note = output.getvalue().partition(" note=")[2].strip()
                reason = ("note=" + note) if note else ("note=delivery-unconfirmed" if rc else "")
            except Exception:  # noqa: BLE001 - the ownership row is already durable
                reason = "note=undelivered"
        if reason and not route.get("note"):
            with pr.request_lock(request_id):
                current = pr._load_for_update(request_id)
                current["route"].update(assigned_at=route.get("assigned_at") or time.time(), note=reason)
                pr._store(current)
        if (current := pr.load_settled(request_id)) and current["state"] == "cancelled":
            _notify_handed_cancel(steward, me, current)
            kind = "cancelled-after"
    text = ui_translator()("handover." + kind, route=",".join(routes), holder=holder, request=request_id, reason=reason)
    old = record["requester"]
    try:
        session_notice.notify(old["harness"], old["session_id"], key=f"handover:{request_id}:{kind}",
                              subject="Route handover", text=text.strip(), jobs=jobs)
    except ValueError as exc:
        if kind not in {"fire", "cancelled-after"} or str(exc) != "notice-key-identity-conflict":
            raise
    if not word:
        if reason and entry:
            _abort_handed_request(request_id, entry)
        with pr.request_lock(request_id):
            if (current := pr.load(request_id)) and "route" in current:
                del current["route"]
                pr._store(current)
    return kind != "reserved"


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
    """The sender's session card: path, update time and how many of the person's words it keeps."""
    import time
    import dispatch_seat_handover as handover
    import session_card_format as card_format
    import session_tidy as st
    card = st.read_json(path := st.card_json_path(handover._assignment_seat(me["harness"], me["session_id"])))
    if not isinstance(card, dict) or not isinstance(card.get("body"), str):
        return ""
    quoted = [line for key, _title, text in card_format._sections(card["body"])
              if key == "user_request_quote" for line in text.splitlines() if line.strip()]
    items = [line for line in quoted if re.match(r"\s*(?:[-*•]|\d+[.)])\s", line)] or quoted
    when = time.strftime("%m-%d %H:%M", time.localtime(float(card.get("authored_at_epoch") or 0)))
    return "감독 카드: %s (갱신 %s · 사용자 요구 원문 발췌 %d건) — 이 흐름에 맞는 것만 따르세요" % (
        path, when, len(items))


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
    record = pr.load_settled(request_id)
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
                request_id, label=args.rev, digest=hashlib.sha256(body.encode()).hexdigest() if discussion else None,
                received=_receipts(steward, me) if discussion else None)
    except (OSError, ValueError) as exc:
        return _refuse(head, "request-incomplete" if isinstance(exc, OSError) else str(exc))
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
    record = pr.load_settled(request_id)
    if record is None:
        return _refuse(head, "request-unknown")
    if not pr._same(pr.current_requester(record), me):
        return _refuse(head, "not-the-requester")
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
        record = pr.load_settled(args.rq)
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
    discussion = pr.discussion_revision(record, revision)
    digest = hashlib.sha256(json.dumps([kind, result, args.remaining or "", args.artifact or "", body],
                                      ensure_ascii=False).encode()).hexdigest() if discussion else None
    try:
        # The report's number (and whether it is late) is fixed in this one locked
        # update; its message is sealed under exactly that number.
        record, reserved = pr.reserve_report(
            request_id, kind=kind, revision=revision, result=result,
            remaining=args.remaining or "", artifact=args.artifact or "",
            reporter=_endpoint(steward, me), digest=digest,
            received=_receipts(steward, me) if discussion else None)
    except pr.ReportRecipientChanged as exc:
        recipient = exc.recipient
        return _refuse(head, str(exc), recipient=f"{recipient['harness']}:{recipient['session_id']}")
    except ValueError as exc:
        return _refuse(head, str(exc))
    if reserved.get("reused"):
        return _reused(steward, "%s kind=%s revision=%d state=%s number=%d" % (
            head, kind, revision, record["state"], reserved["n"]), reserved["ref"])
    if discussion and kind != "partial":
        body = _discussion_answer(record, kind, result, args.remaining, args.artifact, detail)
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

    rc, outcome, ref, via, why = _send(steward, _label(steward, requester), body,
                                       requester, seal, line, refs, commit, ref=reserved["ref"])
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


def show(args, steward):
    me = _me(steward)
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
                    shown = "reserved" if pr.reserved_route(record) else (
                        "unconfirmed" if record["state"] == "preparing" else record["state"])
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
    record = pr.load_settled(args.rq)
    if record is None:
        print("request=%s reason=request-unknown" % args.rq)
        return 1
    if not _party(record, me):
        print("request=%s reason=not-a-party" % args.rq)
        return 1
    rows = _rows(steward, record)
    for line in pr.describe(record, rows=rows):
        print(line)
    if record["state"] == "preparing":
        if route := pr.reserved_route(record):
            from work_intent import ui_translator
            print(ui_translator()("handover.reserved", route=",".join(_reserved_routes(route)),
                                  holder=pr._name(record["recipient"]), request=record["id"]))
            return 0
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
