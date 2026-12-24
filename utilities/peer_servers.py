#!/usr/bin/env python3
"""Peer messages between the user's registered servers: one bounded ssh call each way.

``peer-steward prompt`` looks an address up on this server first and, when no session here
answers to that number, name or session id, asks the other servers in the compute-host
inventory (``compute-hosts.yaml``, read through ``compute-hosts.py``). ``<address>@<server>``
names one server and asks only that one. A window address (``w1:p1``, ``%0``) crosses only that
way: every server numbers its own windows, so the same one elsewhere is another window.

The receiving server does everything it does for a message sent there: ``peer-steward
__arrive`` resolves the address in its own records, seals the message with the sender's
server beside its name, and keeps the delivery duty and the exact receipt. It answers once it
holds the message; its runner delivers it, however long the window takes. Nothing is kept
for a message that did not get there. The address, the body and the sender travel as JSON on
standard input, never on a command line, and no file path, key or login crosses.

The sender fixes each message's ref. When no answer says whether a message arrived, its ledger
row keeps that ref, and the same command run again sends the same ref (``_open_ref``): a server
that holds it already says what became of it and takes nothing in twice (``_taken``).

An arrival is delivered on its server or refused; it is never sent on to a third one.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import hashlib
import importlib.util
import io
import json
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import notice_text  # noqa: E402
import peer_address  # noqa: E402

try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test  # noqa: E402
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child

# Every call to another server ends within one of these, whatever that server does.
CONNECT_SECONDS = 4
FIND_SECONDS = 8
SEND_SECONDS = 15
BACK_SECONDS = 4
# Only what is open now is used: no password prompt, no host key accepted or rewritten.
SSH_OPTIONS = ("-T", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", "ConnectTimeout=%d" % CONNECT_SECONDS)
ARRIVE_COMMAND = ('PATH="$HOME/.local/bin:$PATH"; export PATH; '
                  "exec hearting run peer-steward __arrive")
_ANSWER = "hearting-peer-answer: "
_ASKED_BYTES = 256 * 1024
_SERVER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TAG = re.compile(r"[0-9a-f]{2}")
_REF = re.compile(r"[0-9a-f]{32}")
# How a ledger row says that nobody knows whether its message arrived, and how long the same
# text sent again is that message rather than a new one.
_UNCONFIRMED = "server-unconfirmed:"
AGAIN_SECONDS = 86400
# Local answers that say "no session here has this address"; every other reason stays local.
_NOT_HERE = frozenset(("target-name-not-found", "fleet-tag-not-found", "target-pane-unresolved",
                       "target-not-found"))
_SESSION_ADDRESS = re.compile(r"\[[0-9a-fA-F]{2}\]|[0-9a-fA-F]{2}|(?:claude|codex|opencode):\S+")
_NEVER_A_NAME = re.compile(r"(?:\[[0-9a-fA-F]{2}\]|(?:claude|codex|opencode):[^\s@]+)\s*")
_WORDS = {
    "server-unreachable": "that server is off or cannot be reached",
    "server-no-answer": "no answer in time",
    "connection-lost": "the connection broke off",
    "ssh-not-open": "ssh to it is not open",
    "ssh-host-key-unknown": "its ssh host key is not known",
    "no-hearting-there": "Hearting is not installed there",
    "hearting-too-old": "its Hearting does not take messages from other servers yet",
    "server-answer-unreadable": "its answer could not be read",
    "server-not-registered": "that server is not registered",
    "no-such-session": "no session has that address there",
    "target-session-ended": "that session has ended there",
    "delivery-given-up": "that session ended before it took this message, so its delivery was given up; "
                         "change the text to send a new one",
}
# What ssh, or the proxy command it connects through, says last when it never ran the command
# there. Any other failed call leaves open whether the text arrived.
_NEVER_RAN = (
    ("ssh-not-open", re.compile(r": Permission denied \(|Too many authentication failures")),
    ("ssh-host-key-unknown", re.compile(r"^Host key verification failed", re.M)),
    ("server-unreachable", re.compile(r"^(?:[\w.-]+: (?:connect to host |Could not resolve hostname )|"
                                      r"kex_exchange_identification: |banner exchange: |"
                                      r"Connection timed out during banner exchange)", re.M)),
)
_MAYBE_ARRIVED = frozenset(("server-no-answer", "server-answer-unreadable", "connection-lost"))
_HOSTS = []


def _hosts_module():
    if not _HOSTS:
        spec = importlib.util.spec_from_file_location("_peer_compute_hosts", _HERE / "compute-hosts.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _HOSTS.append(module)
    return _HOSTS[0]


def servers():
    """``(own name, {other name: host})`` of the registered servers; ``("", {})`` without an inventory."""
    hosts = _hosts_module()
    try:
        registered = hosts.load_config()["hosts"]
    except (hosts.ConfigError, OSError):
        return "", {}
    own, others = "", {}
    for name, host in registered.items():
        if not _SERVER.fullmatch(str(name)):
            continue
        if hosts.is_self(host):
            own = own or str(name)
        else:
            others[str(name)] = host
    return own, others


def split_address(target, names):
    """``(address, server)`` of ``<address>@<server>``, else ``(target, "")``: only a registered
    server's name is one, so a session name that merely holds an ``@`` stays a name."""
    address, sep, server = target.rpartition("@")
    named = next((name for name in names if name and name.casefold() == server.casefold()), "")
    return (address.strip(), named) if sep and address.strip() and named else (target, "")


def names_server(target):
    """The other registered server an ``<address>@<server>`` names, else ``""``."""
    return split_address(target, tuple(servers()[1]))[1] if isinstance(target, str) and "@" in target else ""


def _why(done):
    """The named reason a call brought no answer back."""
    error = (done.stderr or "").strip()
    if done.returncode == 255:
        if error.splitlines()[-1:] == ["timed out"]:
            return "server-no-answer"
        said = "\n".join(error.splitlines()[-2:])
        return next((reason for reason, line in _NEVER_RAN if line.search(said)), "connection-lost")
    if done.returncode in (126, 127) or "no utility named" in error:
        return "no-hearting-there"
    return "hearting-too-old" if "invalid choice" in error else "server-answer-unreadable"


def ask(host, asked, seconds):
    """One bounded call. The other server's answer, or ``{"unanswered": <reason>}``."""
    try:
        done = _hosts_module().remote(host, ARRIVE_COMMAND, timeout=seconds, input=json.dumps(asked),
                                      options=SSH_OPTIONS)
    except OSError:
        return {"unanswered": "server-unreachable"}  # no ssh program here
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith(_ANSWER):
            try:
                answer = json.loads(line[len(_ANSWER):])
            except ValueError:
                break
            return answer if isinstance(answer, dict) else {"unanswered": "server-answer-unreadable"}
    return {"unanswered": _why(done)}


def words(reason):
    """A reason in the user's language; an unlisted one stays as its own name."""
    if reason in _NOT_HERE:
        reason = "no-such-session"
    english = _WORDS.get(reason)
    return notice_text.text("notice.servers." + reason.replace("-", "_"), english) if english else reason


def _say(key, english, **fields):
    """A line for the reader on stderr; stdout keeps the one ``prompted=`` line."""
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(notice_text.text(key, english, **fields) + "\n")
        sys.stderr.flush()


# --- the sending server ----------------------------------------------------

def _typed(found, server):
    """The address to type for a session found on ``server`` (no brackets: zsh globs them)."""
    tag = str(found.get("tag") or "")
    return "%s@%s" % (tag if _TAG.fullmatch(tag) else "%s:%s" % (found.get("harness"), found.get("session_id")), server)


def _search(others, address, session):
    """``([(server, found)], {server: reason})`` from asking every other server at once."""
    asked = {"schema": 1, "op": "find", "address": address, "session": session}
    found, without = [], {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(others))) as pool:
        answers = pool.map(lambda item: (item[0], ask(item[1], asked, FIND_SECONDS)), others.items())
        for server, answer in answers:
            if isinstance(answer.get("found"), dict):
                found.append((server, answer["found"]))
            else:
                without[server] = str(answer.get("unanswered") or answer.get("reason") or "no-such-session")
    return found, without


def _reasons(without):
    return ", ".join("%s (%s)" % (server, words(reason)) for server, reason in without.items())


def prompt(steward, args, body, identity, reason, *, from_identity, from_name):
    """Send ``body`` to a session on another registered server, or None to go on here.

    None keeps every local result: the session is here, the address is ambiguous or unreadable
    here or names a window of this server, no other server is registered, or none knows it."""
    session = None
    if identity is not None and not reason:
        if not identity.get("session_id") or not _SESSION_ADDRESS.fullmatch(args.target):
            return None  # a name or a window was found on a session that is live here
        session = [identity["harness"], identity["session_id"]]
        if peer_address.presence(*session) != "absent":
            return None
    elif reason not in _NOT_HERE or not isinstance(args.target, str) or not args.target:
        return None
    own, others = servers()
    address, server = split_address(args.target, (own, *others))
    send = lambda name, to, expect=None: _send(  # noqa: E731
        steward, args, body, name, others[name], to, expect, own, from_identity=from_identity, from_name=from_name)
    if server and server == own:
        return steward.cmd_prompt(argparse.Namespace(**{
            **vars(args), "target": address, "text": body, "body_file": None, "body_stdin": False, "here": True}))
    if server:
        return send(server, address)
    head, sep, named = args.target.rpartition("@")
    if session is None and sep and _NEVER_A_NAME.fullmatch(head) and _SERVER.fullmatch(named):
        return _not_sent(steward, args, body, "server-not-registered", named, from_identity, from_name)
    if not others or peer_address.is_pane_address(args.target):
        return None  # a window number means this server's window, with a session in it yet or not
    found, without = _search(others, args.target, session)
    crowded = [name for name, why in without.items() if why.endswith("-ambiguous")]
    moved = [row for row in found if session == [row[1].get("harness"), row[1].get("session_id")]]
    if len(moved) == 1 or session is None and len(found) == 1 and not crowded:
        server, there = (moved or found)[0]
        silent = {name: why for name, why in without.items() if why not in _NOT_HERE | {"target-session-ended"}}
        if silent:
            _say("notice.servers.not_asked", "note: found on {server}; not asked: {others}", server=server, others=_reasons(silent))
        return send(server, args.target, [there.get("harness"), there.get("session_id")])
    if found:
        choices = [(_typed(there, name), there) for name, there in found]
        choices += [("%s@%s" % (args.target.strip("[]"), name), {"name": "(several there)"}) for name in crowded]
        if session is not None:
            choices.insert(0, ("%s@%s" % (args.target.strip("[]"), own or "?"), None))
        print("prompted=false reason=target-on-several-servers target=%s choices=%s"
              % (args.target, ",".join(typed for typed, _there in choices)))
        _say("notice.servers.several", "not sent: {target} is on more than one server. Send again to one of:\n{choices}",
             target=args.target, choices="\n".join("  %s%s" % (typed, "" if there is None else "  " + " ".join(
                 str(there[key]) for key in ("harness", "name") if there.get(key))) for typed, there in choices))
        steward._prompt_failure_ledger(args.target, "target-on-several-servers", [], ref=args.ref,
                                       kind=steward._prompt_message_kind(body), from_identity=from_identity,
                                       from_name=from_name)
        return 5
    if session is None:
        _say("notice.servers.nowhere", "note: not on this server; other servers: {others}", others=_reasons(without))
    return None


def _not_sent(steward, args, body, reason, server, from_identity, from_name):
    steward._prompt_failure_ledger(args.target, reason, [], ref=args.ref, kind=steward._prompt_message_kind(body),
                                   from_identity=from_identity, from_name=from_name)
    print("prompted=false reason=%s target=%s server=%s" % (reason, args.target, server))
    _say("notice.servers.not_sent", "not sent: {server} - {why}", server=server, why=words(reason))
    return 5


def _open_ref(steward, sid, typed, body):
    """The ref of this session's last send of this text to this address when no answer said whether
    it arrived, else None. Read from the session's own ledger; a confirmed send ends it, so the
    same words sent on purpose later are a new message."""
    digest = hashlib.sha256(body.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8", "replace")).hexdigest()
    since = time.time() - AGAIN_SECONDS
    paths = [steward.peer_message._ledger_path(sid, time.gmtime(when)) for when in (time.time(), since)]
    for path in dict.fromkeys(paths):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if digest not in line:
                continue
            with contextlib.suppress(AttributeError, KeyError, TypeError, ValueError):
                row = json.loads(line)
                if row["body_sha256"] == digest and row["to"].get("name") == typed:
                    still_open = (str(row["delivery"].get("receipt")).startswith(_UNCONFIRMED)
                                  and row["ts"] >= time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since)))
                    return row.get("transfer_ref") if still_open else None
    return None


def _envelope(steward, harness, sid, name, project, own):
    """The sender as the other server shows it: this server's own tag and name for the session."""
    _harness, alias, shown = steward.peer_message._sender_display_parts(harness, sid, name)
    return {"harness": harness, "session_id": sid or None, "name": shown or None, "project": project or "",
            "tag": alias.strip("[]") if alias != "[?]" else "", "server": own or socket.gethostname()}


def _send(steward, args, body, server, host, address, expect, own, *, from_identity, from_name):
    sid, harness, project = from_identity
    typed, kind = "%s@%s" % (address, server), steward._prompt_message_kind(body)
    ref = _open_ref(steward, sid, typed, body) or secrets.token_hex(16)
    answer = ask(host, {"schema": 1, "op": "send", "address": address, "expect": expect, "body": body,
                        "ref": ref, "refs": list(args.ref or ()),
                        "from": _envelope(steward, harness, sid, from_name, project, own)}, SEND_SECONDS)
    outcome, to = answer.get("prompted"), answer.get("to")
    if outcome not in ("true", "queued") or not isinstance(to, dict) or not answer.get("ref"):
        reason = str(answer.get("unanswered") or answer.get("reason") or "server-answer-unreadable")
        if reason not in _MAYBE_ARRIVED and outcome != "unverified":
            return _not_sent(steward, args, body, reason, server, from_identity, from_name)
        steward._record(to_harness="unknown", to_name=typed, kind=kind, summary_text=body, ref=args.ref, status="unknown",
                        receipt="%s%s:%s" % (_UNCONFIRMED, server, reason), from_identity=from_identity,
                        from_name=from_name, transfer_ref=ref, surface="unresolved")
        print("prompted=unverified reason=%s target=%s server=%s ref=%s" % (reason, args.target, server, ref))
        _say("notice.servers.unknown", "not confirmed: {server} - {why}. Run the same command again: if the message "
             "did arrive, it does not go in twice", server=server, why=words(reason))
        return 5
    reason, harness = str(answer.get("reason") or ""), str(to.get("harness"))
    steward._record(to_harness=harness, to_name=typed, to_session_id=to.get("session_id"), kind=kind,
                    summary_text=body, ref=args.ref, status=steward._PROMPT_LEDGER_STATUS[outcome],
                    receipt="server:%s:%s" % (server, reason), from_identity=from_identity, from_name=from_name,
                    transfer_ref=answer["ref"], surface="codex-queue" if harness == "codex" else harness + "-native")
    print("prompted=%s target=%s to_harness=%s to_alias=[%s] kind=%s ref=%s via=%s reason=%s server=%s"
          % (outcome, typed, harness, to.get("tag") or "?", kind, answer["ref"], answer.get("via") or "-", reason, server))
    if outcome == "true":
        _say("notice.servers.taken", "arrived: that session on {server} has taken ref={ref}", server=server, ref=answer["ref"])
    else:
        _say("notice.servers.carried", "sent: {server} holds the message and delivers it once that session can take input. "
             "Nothing to resend (ref={ref})", server=server, ref=answer["ref"])
    if answer.get("back") not in (None, "open"):
        _say("notice.servers.no_way_back", "note: no way back - {server} cannot reach this server ({why}); a reply or a "
             "non-delivery notice from there will not arrive", server=server, why=words(str(answer.get("back"))))
    return steward._PROMPT_EXIT[outcome]


# --- the receiving server --------------------------------------------------

def _way_back(server):
    """``open``, or why this server cannot reach the sender's."""
    host = servers()[1].get(server)
    if host is None:
        return "server-not-registered"
    try:
        done = _hosts_module().remote(host, "true", timeout=BACK_SECONDS, options=SSH_OPTIONS)
    except OSError:
        return "server-unreachable"
    return "open" if done.returncode == 0 else _why(done)


def _here(steward, address, session):
    """``(identity, reason)`` of the one live session at ``address`` on this server."""
    if session is not None and peer_address.presence(*session) == "present":
        return {"harness": session[0], "session_id": session[1]}, None
    identity, reason = steward._resolve_address_name(address, server=steward._HERDR_SESSION)
    if identity is None or reason:
        return None, reason or "target-not-found"
    if not steward.peer_message.usable_session_id(identity.get("session_id")):
        return None, "target-session-unresolved"
    if peer_address.presence(identity["harness"], identity["session_id"]) == "absent":
        return None, "target-session-ended"
    return identity, None


def _shown(steward, identity):
    harness, sid = identity["harness"], identity["session_id"]
    _harness, alias, name = steward.peer_message._sender_display_parts(harness, sid, steward._from_name(harness, sid))
    return {"harness": harness, "session_id": sid, "tag": alias.strip("[]") if alias != "[?]" else "", "name": name}


def _session_pair(value):
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) != 2 or value[0] not in peer_address.HARNESSES
            or not isinstance(value[1], str) or not value[1]):
        raise ValueError("session")
    return value


def _sender(steward, value):
    """The sender the other server named, cut down to what a sealed sender may hold."""
    clean, usable = steward.peer_message._clean_display, steward.peer_message.usable_session_id
    harness, server, tag = value.get("harness"), value.get("server"), value.get("tag") or ""
    if not isinstance(server, str) or not _SERVER.fullmatch(server) or tag and not _TAG.fullmatch(str(tag)):
        raise ValueError("sender")
    sid = usable(value.get("session_id")) if harness in peer_address.HARNESSES else None
    return {"harness": harness if sid else "unknown", "session_id": sid, "server": server, "tag": tag if sid else "",
            "name": clean(value.get("name"))[:120] or None, "project": clean(value.get("project"))[:200]}


def _duty(steward, row):
    """The duty that delivers ``row`` here, made now when a stopped arrival left none."""
    return (steward.peer_obligations.ObligationStore().get(steward._message_obligation_id(row["ref"]))
            or steward._schedule_message_obligation(row, "%s:%s" % (row["to"]["harness"], row["to"]["session_id"])))


def _taken(steward, ref, body):
    """``(row, ref)``: the message this server already holds under ``ref``, else None and the ref a
    new one may use. One its session ended without taking and one cut off before it was held wait
    for nobody: the address is asked again."""
    message = steward.peer_message
    row = message._read_pending(ref) if ref else None
    if row is None:
        return None, ref if ref and not message._transfer_path(ref).exists() else None
    if row.get("source_sha256") != hashlib.sha256(body.rstrip("\n").encode("utf-8")).hexdigest():
        raise ValueError("ref")
    to = _recipient(steward, row)
    if row["state"] != "received" and peer_address.presence(to["harness"], to["session_id"]) == "absent":
        return None, None
    return row, ref


def _recipient(steward, row):
    return steward.peer_message.pending_delivery_recipient(row) or row["to"]


def _held(steward, row, reason, via, to):
    """The answer for a message this server holds: taken by its session, or its duty's to deliver."""
    if row["state"] == "received":
        return {"prompted": "true", "reason": "already-received", "ref": row["ref"], "via": via, "to": to}
    duty = _duty(steward, row)
    if duty is None:
        return {"prompted": "unverified", "reason": "delivery-duty-unavailable"}
    if duty["state"] == "cancelled":
        # The session was opened again. It can still find this one at its next prompt, so a second
        # copy could reach it twice; nobody else delivers it.
        return {"prompted": "false", "reason": "delivery-given-up"}
    return {"prompted": "queued", "reason": reason, "ref": row["ref"], "via": via, "to": to}


def _deliver(steward, asked, say):
    """Hold one message and answer. ``say`` sends the answer as soon as the message is held; the one
    returned adds the way back, whose look can take its whole limit."""
    sender, body, refs, ref = _sender(steward, asked["from"]), asked["body"], asked.get("refs") or [], asked.get("ref")
    if (not isinstance(body, str) or not isinstance(refs, list) or len(refs) > 64
            or any(not isinstance(ref, str) or len(ref) > 512 for ref in refs)
            or ref is not None and not (isinstance(ref, str) and _REF.fullmatch(ref))):
        raise ValueError("message")
    row, ref = _taken(steward, ref, body)
    if row is not None:
        return _held(steward, row, "already-held", "-", _shown(steward, _recipient(steward, row)))
    identity, reason = _here(steward, asked["address"], _session_pair(asked.get("expect")))
    if identity is not None and asked.get("expect") not in (None, [identity["harness"], identity["session_id"]]):
        identity, reason = None, "target-identity-changed"
    if identity is None:
        return {"prompted": "false", "reason": reason}
    printed = io.StringIO()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        back = pool.submit(_way_back, sender["server"])
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
            # Sealed for the session itself: a number that has moved on is no claim to the old one's message.
            exact = "%s:%s" % (identity["harness"], identity["session_id"])
            steward.cmd_prompt(argparse.Namespace(target=exact, text=body, body_file=None, body_stdin=False,
                                                  no_trailer=False, ref=refs),
                               resolved_recipient=identity, sender=sender, transfer_ref=ref)
        line = next((one for one in reversed(printed.getvalue().splitlines()) if one.startswith("prompted=")), "")
        fields = dict(item.split("=", 1) for item in line.split() if "=" in item)
        row = steward.peer_message._read_pending(fields["ref"]) if fields.get("ref") else None
        if row is None or not steward.peer_message._same_transfer_session(_recipient(steward, row), identity):
            return {"prompted": "unverified", "reason": fields.get("reason") or "peer-pending-unavailable"}
        answer = _held(steward, row, fields["reason"], fields.get("via", "-"), _shown(steward, identity))
        say(answer)
        return {**answer, "back": back.result()}


def arrive(steward):
    """``peer-steward __arrive``: answer one call from another server; its last line is the answer."""
    def say(answer):
        with contextlib.suppress(OSError, ValueError):  # the caller may be gone; what is held stays held
            print(_ANSWER + json.dumps(answer), flush=True)

    try:
        asked = json.loads(sys.stdin.buffer.read(_ASKED_BYTES))
        if not isinstance(asked, dict) or not isinstance(asked.get("address"), str) or not asked["address"]:
            raise ValueError("address")
        if asked.get("op") == "send":
            answer = _deliver(steward, asked, say)
        elif asked.get("op") == "find":
            identity, reason = _here(steward, asked["address"], _session_pair(asked.get("session")))
            answer = {"found": _shown(steward, identity)} if identity else {"reason": reason}
        else:
            raise ValueError("op")
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        answer = {"prompted": "false", "reason": "arrival-refused:" + type(exc).__name__}
    say(answer)
    return 0


# --- the non-delivery notice, back to the sender's server ------------------

def tell_sender(steward, row, body):
    """Start the one bounded call that brings a non-delivery notice to the sender's server.

    A child of its own, so the runner does not wait for another server. It is tried once: the
    row already says its sender was told, and what came of it is kept in the row's
    ``sender_notice_receipt``."""
    sender = row["from"]
    to = row.get("bound_to") or row.get("to") or {}
    asked = {"schema": 1, "op": "send", "address": "%s:%s" % (sender["harness"], sender["session_id"]), "body": body,
             "refs": ["delay-notice:" + row["ref"], row["ref"]],
             "from": _envelope(steward, to.get("harness"), to.get("session_id"),
                               steward._from_name(to.get("harness"), to.get("session_id")), "", servers()[0])}
    child = subprocess.Popen([sys.executable, str(_HERE / "peer-steward.py"), "__server-notice"],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    end_with_test(child)
    _NOTICES[:] = [one for one in _NOTICES if one.poll() is None] + [child]
    with contextlib.suppress(OSError):
        child.stdin.write(json.dumps({"ref": row["ref"], "server": sender["server"], "asked": asked}).encode())
        child.stdin.close()


_NOTICES = []


def server_notice(steward):
    """``peer-steward __server-notice``: the child ``tell_sender`` started."""
    told = json.loads(sys.stdin.buffer.read())
    host = servers()[1].get(told["server"])
    answer = ask(host, told["asked"], SEND_SECONDS) if host else {"unanswered": "server-not-registered"}
    outcome = answer.get("unanswered") or "%s:%s" % (answer.get("prompted"), answer.get("reason"))
    message = steward.peer_message
    with contextlib.suppress(OSError, ValueError), message.pending_lock(told["ref"]):
        row = message._read_pending(told["ref"])
        if row:
            message._save_pending(dict(row, sender_notice_receipt="server-notice:" + str(outcome)[:160]))
    return 0
