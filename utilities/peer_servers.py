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

An arrival is delivered on its server or refused. Only when a server does not let this one in (its
ssh takes no key of ours, or its host key is not known here) is the first other server on the
registered list asked, once, to put the same question to it (``pass``): that one enters with its
own access, keeps nothing and passes nothing further, and the sender stays who it is.

A request crosses the same way (``peer_request_cmd``): its letters are sealed on the receiving
server under the refs its record fixed, and that record stays on the requester's server alone.
``report`` and ``show`` typed where the letters are ask that server once, which runs its own
command over its own record and answers with what it printed. A server whose release does not
know these is told apart before anything is sealed there.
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
import peer_request  # noqa: E402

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
# How long the runner's own notice is one child's to bring, before the next one may: a search and a send, each perhaps
# by way of a third server.
FOLLOW_SECONDS = 90
# Only what is open now is used: no password prompt, no host key accepted or rewritten.
SSH_OPTIONS = ("-T", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", "ConnectTimeout=%d" % CONNECT_SECONDS)
ARRIVE_COMMAND = ('PATH="$HOME/.local/bin:$PATH"; export PATH; '
                  "exec hearting run peer-steward __arrive")
_ANSWER = "hearting-peer-answer: "
_ASKED_BYTES = 4 * 1024 * 1024
# What only a release that knows it answers (requests from other servers, moved windows and their supervision); an
# older one refuses the word.
_REQUEST_OPS = ("request", "report", "show", "supervise", "came")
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
    "hearting-too-old": "the Hearting on that server has to be updated first",
    "too-large": "the text is too long to go to another server",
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
_NOT_LET_IN = frozenset(("ssh-not-open", "ssh-host-key-unknown"))  # the two that another server's access can answer
_MAYBE_ARRIVED = frozenset(("server-no-answer", "server-answer-unreadable", "connection-lost"))
_HOSTS = []
_NOTICES = []  # the children :func:`_start_call` started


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
    """The other server's answer to one bounded call, or ``{"unanswered": <reason>}``."""
    answer = _ask(host, asked, seconds)
    return answer.get("unanswered") in _NOT_LET_IN and _through(host, asked, seconds) or answer


def _through(host, asked, seconds, more=CONNECT_SECONDS + BACK_SECONDS):
    """The answer the first other registered server brings from ``host``; None when it did not ask there."""
    others = servers()[1]
    server = next((name for name, one in others.items() if one == host), None)
    between = next((name for name in others if name != server), None)
    if server is None or between is None:
        return None
    answer = _ask(others[between], {"schema": 1, "op": "pass", "address": server, "asked": asked, "seconds": seconds},
                  seconds + more)
    passed = answer.get("passed")
    if not isinstance(passed, dict):
        passed = answer if answer.get("unanswered") in _MAYBE_ARRIVED else None
    elif passed.get("unanswered") in _NOT_LET_IN:
        passed = None  # neither gets in: the sender's own reason is the one to say
    if passed and asked["op"] != "find":
        _say("notice.servers.through", "note: this server cannot enter {server} itself, so it went through {between}",
             server=server, between=between)
    return passed


def _pass_on(asked):
    """Put another server's question to the registered server it names and bring the answer back."""
    if asked["asked"]["op"] not in ("find", "send", *_REQUEST_OPS):
        raise ValueError("op")
    return {"passed": _ask(servers()[1][asked["address"]], asked["asked"], min(_number(asked["seconds"]), SEND_SECONDS))}


def _ask(host, asked, seconds):
    text = json.dumps(asked)
    if len(text) >= _ASKED_BYTES:
        return {"unanswered": "too-large"}
    try:
        done = _hosts_module().remote(host, ARRIVE_COMMAND, timeout=seconds, input=text, options=SSH_OPTIONS)
    except OSError:
        return {"unanswered": "server-unreachable"}  # no ssh program here
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith(_ANSWER):
            try:
                answer = json.loads(line[len(_ANSWER):])
            except ValueError:
                break
            if not isinstance(answer, dict):
                return {"unanswered": "server-answer-unreadable"}
            if asked["op"] in _REQUEST_OPS and answer.get("reason") == "arrival-refused:ValueError":
                return {"unanswered": "hearting-too-old"}
            return answer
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


def names_session(target):
    """Whether this address is a session's number or id, which says nothing of a window that holds it."""
    return isinstance(target, str) and _SESSION_ADDRESS.fullmatch(target) is not None


def place(target, identity, reason, *, sessions=None):
    """Where a send to ``target`` goes when this server's own answer does not settle it, by one rule for
    a message and a request. ``identity``, ``reason``: what this server's records said of it.

    None keeps that local answer: the session is here, the address is ambiguous or unreadable here or
    names a window of this server, no other server is registered, or none knows it. Else one of
    ``{"here": address}`` (its ``@<server>`` is this one), ``{"unregistered": name}``,
    ``{"several": [(typed, session)]}`` and ``{"server", "host", "address", "expect", "found", "own"}``.
    ``sessions``: the live sessions here, when the caller has just read them."""
    session = None
    if identity is not None and not reason:
        if not identity.get("session_id") or not names_session(target):
            return None  # a name or a window was found on a session that is live here
        session = [identity["harness"], identity["session_id"]]
        if peer_address.presence(*session, **({} if sessions is None else {"sessions": sessions})) != "absent":
            return None
    elif reason not in _NOT_HERE or not isinstance(target, str) or not target:
        return None
    own, others = servers()
    address, server = split_address(target, (own, *others))
    if server and server == own:
        return {"here": address}
    if server:
        return {"server": server, "host": others[server], "address": address, "expect": None, "found": None, "own": own}
    head, sep, named = target.rpartition("@")
    if session is None and sep and _NEVER_A_NAME.fullmatch(head) and _SERVER.fullmatch(named):
        return {"unregistered": named}
    if not others or peer_address.is_pane_address(target):
        return None  # a window number means this server's window, with a session in it yet or not
    found, without = _search(others, target, session)
    crowded = [name for name, why in without.items() if why.endswith("-ambiguous")]
    moved = [row for row in found if session == [row[1].get("harness"), row[1].get("session_id")]]
    if len(moved) == 1 or session is None and len(found) == 1 and not crowded:
        server, there = (moved or found)[0]
        silent = {name: why for name, why in without.items() if why not in _NOT_HERE | {"target-session-ended"}}
        if silent:
            _say("notice.servers.not_asked", "note: found on {server}; not asked: {others}", server=server, others=_reasons(silent))
        return {"server": server, "host": others[server], "address": target, "own": own, "found": there,
                "expect": [there.get("harness"), there.get("session_id")]}
    if found:
        choices = [(_typed(there, name), there) for name, there in found]
        choices += [("%s@%s" % (target.strip("[]"), name), {"name": "(several there)"}) for name in crowded]
        if session is not None:
            choices.insert(0, ("%s@%s" % (target.strip("[]"), own or "?"), None))
        return {"several": choices}
    if session is None:
        _say("notice.servers.nowhere", "note: not on this server; other servers: {others}", others=_reasons(without))
    return None


def say_several(head, target, choices):
    """``head`` and the addresses to choose from; nothing was sent."""
    print("%s reason=target-on-several-servers target=%s choices=%s" % (head, target, ",".join(typed for typed, _there in choices)))
    _say("notice.servers.several", "not sent: {target} is on more than one server. Send again to one of:\n{choices}",
         target=target, choices="\n".join("  %s%s" % (typed, "" if there is None else "  " + " ".join(
             str(there[key]) for key in ("harness", "name") if there.get(key))) for typed, there in choices))


def prompt(steward, args, body, identity, reason, *, from_identity, from_name, sessions=None):
    """Send ``body`` to a session on another registered server, or None to go on here (:func:`place`)."""
    placed = place(args.target, identity, reason, sessions=sessions)
    if placed is None:
        return None
    if "here" in placed:
        return steward.cmd_prompt(argparse.Namespace(**{
            **vars(args), "target": placed["here"], "text": body, "body_file": None, "body_stdin": False, "here": True}))
    if "unregistered" in placed:
        return _not_sent(steward, args, body, "server-not-registered", placed["unregistered"], from_identity, from_name)
    if "several" in placed:
        say_several("prompted=false", args.target, placed["several"])
        steward._prompt_failure_ledger(args.target, "target-on-several-servers", [], ref=args.ref,
                                       kind=steward._prompt_message_kind(body), from_identity=from_identity,
                                       from_name=from_name)
        return 5
    return _send(steward, args, body, placed["server"], placed["host"], placed["address"], placed["expect"], placed["own"],
                 from_identity=from_identity, from_name=from_name)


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
    say_sent(answer, server)
    return steward._PROMPT_EXIT[outcome]


def say_sent(answer, server):
    if answer["prompted"] == "true":
        _say("notice.servers.taken", "arrived: that session on {server} has taken ref={ref}", server=server, ref=answer["ref"])
    else:
        _say("notice.servers.carried", "sent: {server} holds the message and delivers it once that session can take input. "
             "Nothing to resend (ref={ref})", server=server, ref=answer["ref"])
    if answer.get("back") not in (None, "open"):
        _say("notice.servers.no_way_back", "note: no way back - {server} cannot reach this server ({why}); a reply or a "
             "non-delivery notice from there will not arrive", server=server, why=words(str(answer.get("back"))))


# --- requests: the server that keeps the record ----------------------------

def request_recipient(placed):
    """``(endpoint, reason)`` of the session a new request to ``placed`` (:func:`place`) names there.

    Asked before a record is opened: a release that takes no requests from other servers is named
    here, and nothing of the request is on either server."""
    server, found = placed["server"], placed["found"]
    if found is None:
        answer = ask(placed["host"], {"schema": 1, "op": "find", "address": placed["address"], "session": None}, FIND_SECONDS)
        found = answer.get("found")
        if not isinstance(found, dict):
            return None, str(answer.get("unanswered") or answer.get("reason") or "server-answer-unreadable")
    if found.get("requests") is not True:
        return None, "hearting-too-old"
    who = {"harness": found.get("harness"), "session_id": found.get("session_id"), "server": server,
           "name": "%s@%s" % (found.get("tag") or found.get("name") or str(found.get("session_id"))[:8], server)}
    return (who, "") if peer_request._endpoint(who) else (None, "server-answer-unreadable")


def as_read_there(record):
    """``record`` with its two sessions named as its receiving server's reader knows them."""
    requester, recipient = record["requester"], record["recipient"]
    return dict(record, requester=dict(requester, name="%s@%s" % (peer_request._name(requester), servers()[0] or socket.gethostname())),
                recipient=dict(recipient, name=peer_request._name(recipient).partition("@")[0]))


def carry_letter(steward, me, record, body, seal, line, refs, ref, *, label="", over=(), unsure=()):
    """Ask the receiving server to seal one letter of ``record`` under ``ref``; its answer.

    ``over``: the letters this one replaces or takes back. ``unsure``: those whose arrival nobody
    confirmed; the answer's ``held`` names the ones of both that are there."""
    recipient = record["recipient"]
    own, others = servers()
    host = others.get(recipient["server"])
    if host is None:
        return {"unanswered": "server-not-registered"}
    sid, harness = me["session_id"], me["harness"]
    return ask(host, {"schema": 1, "op": "request", "address": "%s:%s" % (recipient["harness"], recipient["session_id"]),
                      "to": [recipient["harness"], recipient["session_id"]], "request": seal, "line": line, "body": body,
                      "refs": list(refs), "ref": ref, "over": list(over), "unsure": list(unsure),
                      "title": record.get("title") or "", "label": label,
                      "state": record["state"] if record["state"] in ("partial", "cancelled") else "open",
                      "from": _envelope(steward, harness, sid, steward._from_name(harness, sid), "", own)}, SEND_SECONDS)


def never_arrived(answer):
    """Whether ``answer`` (:func:`ask`) proves that this call sealed nothing there."""
    return str(answer.get("unanswered") or "") not in _MAYBE_ARRIVED and answer.get("prompted") != "unverified"


def ask_record(steward, me, record, op, asked, ref=None):
    """Ask the server that keeps ``record`` (a request whose letters are here) to run ``op`` on it for ``me``."""
    own, others = servers()
    host = others.get(record["requester"]["server"])
    if host is None:
        return {"unanswered": "server-not-registered"}
    held, sessions = peer_request.letters_held(record, me)
    return ask(host, {"schema": 1, "op": op, "address": record["id"], "id": record["id"].partition("@")[0], "held": held,
                      "sessions": sessions, "ref": ref, "asked": asked,
                      "from": _envelope(steward, me["harness"], me["session_id"],
                                        steward._from_name(me["harness"], me["session_id"]), "", own)}, SEND_SECONDS)


def _start_call(ref, server, asked, **more):
    """One bounded call to another server in a child of its own, tried once; nobody waits for it."""
    child = subprocess.Popen([sys.executable, str(_HERE / "peer-steward.py"), "__server-notice"],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    end_with_test(child)
    _NOTICES[:] = [one for one in _NOTICES if one.poll() is None] + [child]
    with contextlib.suppress(OSError):
        child.stdin.write(json.dumps({"ref": ref, "server": server, "asked": asked, **more}).encode())
        child.stdin.close()


def _later(peer_message, sender, recipient, asked):
    ref = secrets.token_hex(16)
    known = argparse.Namespace(peer_message=peer_message)
    _start_call(ref, recipient["server"], {
        "schema": 1, "address": "%s:%s" % (recipient["harness"], recipient["session_id"]), "ref": ref, **asked,
        "from": _envelope(known, sender["harness"], sender["session_id"], None, "", servers()[0])})
    return ref


def send_later(peer_message, sender, recipient, body, refs):
    """The request ledger's own reminder to a session on another server: one plain message; its ref."""
    return _later(peer_message, sender, recipient, {"op": "send", "expect": None, "body": body, "refs": list(refs)})


def take_back_later(peer_message, record, refs):
    """Tell the receiving server that this server closed ``record`` by itself; no window hears of it there."""
    _later(peer_message, record["requester"], record["recipient"], {
        "op": "request", "to": [record["recipient"]["harness"], record["recipient"]["session_id"]], "quiet": True,
        "request": peer_request.request_seal(record["id"], 1, "cancel"), "line": "-", "body": "-", "refs": [],
        "over": list(refs), "unsure": [], "title": record.get("title") or "", "label": "", "state": "cancelled"})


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
    why = "open" if done.returncode == 0 else _why(done)
    if why in _NOT_LET_IN:  # the sender waits for this: well within its own limit, whatever the server in between does
        answer = _through(host, {"schema": 1, "op": "find", "address": "-"}, BACK_SECONDS, BACK_SECONDS)
        return why if not answer or "unanswered" in answer else "open"
    return why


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
    if reason == "target-session-ended" and any(ref.startswith("peer-request:") for ref in refs):
        # The asking server's reminder of a request goes where the request itself does.
        harness, _, sid = asked["address"].partition(":")
        later = peer_request.follow({"harness": harness, "session_id": sid})
        if peer_address.presence(later["harness"], later["session_id"]) == "present":
            identity, reason = later, None
    if identity is not None and asked.get("expect") not in (None, [identity["harness"], identity["session_id"]]):
        identity, reason = None, "target-identity-changed"
    if identity is None:
        return {"prompted": "false", "reason": reason}
    return _seal_here(steward, sender, identity, body, refs, say, transfer_ref=ref)


def _seal_here(steward, sender, identity, body, refs, say, **sealed):
    """Seal one message of ``sender`` for the session ``identity`` here, with its delivery duty, and answer."""
    printed = io.StringIO()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        back = pool.submit(_way_back, sender["server"])
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
            # Sealed for the session itself: a number that has moved on is no claim to the old one's message.
            exact = "%s:%s" % (identity["harness"], identity["session_id"])
            steward.cmd_prompt(argparse.Namespace(target=exact, text=body, body_file=None, body_stdin=False,
                                                  no_trailer=False, ref=refs),
                               resolved_recipient=identity, sender=sender, **sealed)
        line = next((one for one in reversed(printed.getvalue().splitlines()) if one.startswith("prompted=")), "")
        fields = dict(item.split("=", 1) for item in line.split() if "=" in item)
        row = steward.peer_message._read_pending(fields["ref"]) if fields.get("ref") else None
        if row is None or not steward.peer_message._same_transfer_session(_recipient(steward, row), identity):
            return {"prompted": "unverified", "reason": fields.get("reason") or "peer-pending-unavailable"}
        answer = _held(steward, row, fields["reason"], fields.get("via", "-"), _shown(steward, identity))
        if load := re.search(r'load="[^"]*"', line):
            answer["load"] = load[0]
        say(answer)
        return {**answer, "back": back.result()}


# --- the receiving server: a request's letter, and what is asked of a record kept here ---

def _hex_refs(value):
    if not isinstance(value, list) or len(value) > 512 or any(not isinstance(ref, str) or not _REF.fullmatch(ref) for ref in value):
        raise ValueError("refs")
    return value


def _take_letter(steward, asked, say):
    """Seal one letter of a request that the asking server keeps, or mark what it takes back."""
    message, sender, seal = steward.peer_message, _sender(steward, asked["from"]), asked["request"]
    body, line, ref, refs = asked["body"], asked["line"], asked["ref"], asked["refs"]
    over, unsure = _hex_refs(asked["over"]), _hex_refs(asked["unsure"])
    if (not sender["session_id"] or not peer_request.valid_seal(seal) or seal["role"] not in ("request", "followup", "cancel")
            or not all(isinstance(text, str) and text.strip() for text in (body, line)) or not _hex_refs([ref])
            or not isinstance(refs, list) or any(not isinstance(one, str) or len(one) > 512 for one in refs)):
        raise ValueError("letter")
    like = {"from": sender, "request": seal}
    here = [row["ref"] for one in dict.fromkeys(over + unsure) if (row := message._read_pending(one))
            and peer_request.server_of(row) == sender["server"] and row["request"]["id"] == seal["id"]]
    view = peer_request.load("%s@%s" % (seal["id"], sender["server"]))
    who = peer_request.current_recipient(view) if view else peer_request.follow(
        dict(zip(("harness", "session_id"), _session_pair(asked["to"]))))
    if seal["role"] == "cancel":
        import peer_request_cmd
        rows = peer_request.close_letters(over, "cancelled", like=like)
        if asked.get("quiet") or not any(row["state"] in ("queued", "received", "unverified") for row in rows):
            return {"notice": "not-needed", "held": here}
        if message._read_pending(ref) is None and peer_request_cmd._recipient_ended(who):
            return {"notice": "no-receiver", "held": here}

    def noted(sealed_ref):
        row = message._read_pending(sealed_ref)
        peer_request.note_letter(sealed_ref, over=over if seal["role"] == "request" else (), title=asked["title"], label=asked["label"],
                                 state=((row or {}).get("asked") or {}).get("state") or asked["state"])

    row = message._read_pending(ref)
    if row is not None:
        if row.get("request") != seal or row["from"].get("server") != sender["server"] or row.get(
                "source_sha256") != hashlib.sha256(body.rstrip("\n").encode("utf-8")).hexdigest():
            raise ValueError("ref")
        noted(ref)  # a stop right after its sealing left this undone
        answer = _held(steward, row, "already-held", "-", _shown(steward, _recipient(steward, row)))
        if answer["prompted"] == "false":
            peer_request.close_letters([ref], "cancelled", like=like)
        return {**answer, "held": here}
    if seal["role"] == "request" and seal["revision"] == 1:
        who, reason = _here(steward, asked["address"], _session_pair(asked["to"]))
        if who is None:
            return {"prompted": "false", "reason": reason, "held": here}
    if message._transfer_path(ref).exists():
        ref = secrets.token_hex(16)  # its first sealing stopped halfway; the answer names the ref it has now
    return {**_seal_here(steward, sender, {key: who[key] for key in ("harness", "session_id")}, body, refs,
                         lambda answer: say({**answer, "held": here}),
                         request={"seal": seal, "line": line, "ref": ref}, on_prepared=noted), "held": here}


def _record_asked(steward, asked):
    """Run ``report`` or ``show`` on a record of this server for the session there that holds its letters.

    The refs of the letters are the proof: this server fixed them, and only the server they were
    sealed on can name them. Which of its sessions holds them now is that server's to say."""
    import peer_request_cmd
    sender, request_id, states = _sender(steward, asked["from"]), asked["id"], asked["held"]
    held = _hex_refs(list(states))
    if not set(states.values()) <= {"pending", "queued", "unverified", "received"}:
        raise ValueError("held")
    given, sessions = asked["asked"], [_session_pair(one) for one in asked["sessions"]]
    record = peer_request.load_settled(request_id)
    if (record is None or not record["recipient"].get("server") or not sender["session_id"]
            or not set(held) & set(peer_request.message_refs(record))):
        # Only a record that is surely gone ends the letters there; one that could not be read now says nothing.
        gone = record is None and not peer_request._record_path(request_id).exists()
        return {"code": 1, "refused": "request-unknown" if gone or record else "request-unreadable", "text": "",
                "state": "cancelled" if gone else ""}
    server = record["recipient"]["server"]
    me = {"harness": sender["harness"], "session_id": sender["session_id"], "server": server,
          "name": "%s@%s" % (sender["tag"] or sender["session_id"][:8], server)}
    record = peer_request.heard(request_id, held=held, sessions=sessions, who=me)
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
        if asked["op"] == "show":
            code = peer_request_cmd.show(argparse.Namespace(rq=request_id, rev=_number(given["rev"]), report=_number(given["report"]),
                                                            all=False), steward, me=me, there=states)
        else:
            texts = [given[key] for key in ("kind", "result", "remaining", "artifact", "body")]
            if any(not isinstance(text, str) for text in texts) or not _hex_refs([asked["ref"]]):
                raise ValueError("report")
            code = peer_request_cmd.record_report(steward, me, record, *texts, revision=_number(given["rev"]),
                                                  ref=asked["ref"], sender=sender)
    return {"code": code, "text": printed.getvalue(), "state": (peer_request.load(request_id) or record)["state"]}


def _number(value):
    if value is not None and type(value) is not int:
        raise ValueError("number")
    return value


def arrive(steward):
    """``peer-steward __arrive``: answer one call from another server; its last line is the answer."""
    def say(answer):
        with contextlib.suppress(OSError, ValueError):  # the caller may be gone; what is held stays held
            print(_ANSWER + json.dumps(answer), flush=True)

    asked = None
    try:
        asked = json.loads(sys.stdin.buffer.read(_ASKED_BYTES))
        if not isinstance(asked, dict) or not isinstance(asked.get("address"), str) or not asked["address"]:
            raise ValueError("address")
        if asked.get("op") == "send":
            answer = _deliver(steward, asked, say)
        elif asked.get("op") == "find":
            identity, reason = _here(steward, asked["address"], _session_pair(asked.get("session")))
            answer = {"found": {**_shown(steward, identity), "requests": True}} if identity else {"reason": reason}
        elif asked.get("op") == "request":
            answer = _take_letter(steward, asked, say)
        elif asked.get("op") in ("report", "show"):
            answer = _record_asked(steward, asked)
        elif asked.get("op") == "supervise":
            _session_pair(asked["steward"])
            steward.supervision_arrives(asked)
            answer = {"supervised": True}
        elif asked.get("op") == "came":
            import session_tidy
            for harness, sid, when, line in asked["came"]:
                _session_pair([harness, sid])
                session_tidy.write_notice(session_tidy.Seat("project", "", harness=harness, sid=sid), line, level="done",
                                          author_harness=harness, author_sid=sid, notice_id="came:" + when)
            answer = {"came": True}
        elif asked.get("op") == "pass":
            answer = _pass_on(asked)
        else:
            raise ValueError("op")
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        # (`ValueError` is an older release's word for an op it does not know: these ops say their own.)
        op = asked.get("op") if isinstance(asked, dict) else None
        answer = {"prompted": "unverified" if op in _REQUEST_OPS and isinstance(exc, OSError) else "false",
                  "reason": "arrival-refused:" + (op if op in _REQUEST_OPS else type(exc).__name__)}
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
    _start_call(row["ref"], sender["server"], asked)


def own_name():
    """This server as the others know it."""
    return servers()[0] or socket.gethostname()


def follow_window(peer_message, window, body, root, storage, identity):
    """Bring the notice ``identity`` of what the runner claimed for ``window``, ``(harness, session id)``, to the server
    it went on to (``session_move``), found as a message typed to its old address finds it (:func:`place`).

    A child asks (:func:`_start_call`), so nothing else the runner hands over waits for that server. The record is
    received once that server holds the text. Without that answer the claim runs out after ``FOLLOW_SECONDS``, and the
    runner's next look sends the same words under the same ref, the record's own: they go in once (:func:`_taken`)."""
    ref = hashlib.sha256(identity["delivery_id"].encode("utf-8")).hexdigest()[:32]
    known = argparse.Namespace(peer_message=peer_message)
    _start_call(ref, None, {
        "schema": 1, "op": "send", "address": "%s:%s" % window, "expect": list(window), "body": body, "ref": ref,
        "refs": [], "from": _envelope(known, "runtime", None, "Hearting runtime", "", own_name())},
        claimed={"root": str(root), "storage": storage, "identity": identity})


def _follow(asked, claimed):
    """The child of :func:`follow_window`."""
    import dispatch_pending_delivery as pending
    placed = place(asked["address"], dict(zip(("harness", "session_id"), asked["expect"])), None) or {}
    answer = ask(placed["host"], asked, SEND_SECONDS) if "host" in placed else {}
    # ("delivery-given-up": it is there, and that session finds it at its next prompt.)
    if answer.get("prompted") in ("true", "queued") or answer.get("reason") == "delivery-given-up":
        pending.ack_received(Path(claimed["root"]), claimed["storage"], claimed["identity"]["delivery_id"],
                             expected_identity=claimed["identity"],
                             acked_by="held-on-%s:%s" % (placed["server"], asked["address"]))


def server_notice(steward):
    """``peer-steward __server-notice``: the child ``tell_sender`` or ``follow_window`` started."""
    told = json.loads(sys.stdin.buffer.read())
    if "claimed" in told:
        _follow(told["asked"], told["claimed"])
        return 0
    host = servers()[1].get(told["server"])
    answer = ask(host, told["asked"], SEND_SECONDS) if host else {"unanswered": "server-not-registered"}
    outcome = answer.get("unanswered") or "%s:%s" % (answer.get("prompted"), answer.get("reason"))
    message = steward.peer_message
    with contextlib.suppress(OSError, ValueError), message.pending_lock(told["ref"]):
        row = message._read_pending(told["ref"])
        if row:
            message._save_pending(dict(row, sender_notice_receipt="server-notice:" + str(outcome)[:160]))
    return 0
