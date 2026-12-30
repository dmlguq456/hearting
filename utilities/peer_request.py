#!/usr/bin/env python3
"""Peer requests: the work state of one session asking another for something.

Delivery and work are two different facts. The peer-message pending row says
whether a message reached the receiving session (`pending` -> `queued` ->
`received`); this module keeps the request's own record, `peer-request-v1`,
which says whether the work is open, partly answered, answered, rejected or
cancelled. A delivery receipt never changes the work state and the work state
never changes a delivery obligation, with one exception: a revision that was
superseded or cancelled before it was delivered is not sent (`withdrawn`).

A request is closed by an explicit final or reject report or by cancellation.
An opted-in discussion cancels at its deadline. Nothing here infers completion
from text, a first line or a route ending.

Records live beside the peer-message transfers:
``<peer-state-root>/peer-messages/requests/<id>.json`` (0600, atomic replace).
The record is the one source of truth. ``requests/index.json`` maps each
request id to its two sessions; it is a cache rebuilt from the record files
whenever it lacks one of them or names one that is gone, so a request is found
even when the index was never written, was cut short or is unreadable. Nothing
in it is ever cut for its count.

One message, one reservation. A revision, a follow-up or a report is first
written into the record as a reservation (``sending``) in one locked update
that also fixes its number and its transfer ref; the message is then sealed
under exactly that number and ref, and the reservation is applied (the
revision becomes current, the report closes the request, ...). If the writer
dies after the seal, the next ordinary read of the request - a list, `show`,
`report`, the runner's maintenance pass - finds the sealed transfer and
applies the reservation (`settle`): the seal is the evidence. A reservation
whose seal does not exist stays in the record, shown as not confirmed, in both
sessions' lists; it is never removed for that.

Between registered servers (``peer_servers``) the record stays on the requester's server
alone. Its other session is an endpoint with a ``server`` (:func:`follow` leaves that one to
its own server), and whether a letter was sealed there is that server's word (:func:`heard`).
The receiving server has the sealed letters only: a row whose sender has a ``server`` and
whose seal is a request's. What the asking server last said of the request stands on those
rows (``asked``), and :func:`load` reads them as a record named ``rq-…@<server>``.

Lock order: the discussion lock precedes the per-request lock and may span delivery.
Nothing seals or delivers under a per-request lock. A pending or seat lock holder
only reads request records (they are replaced atomically).
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

SCHEMA = "peer-request-v1"
REF_SCHEMA = "peer-request-ref-v1"
RETENTION_SECONDS = 14 * 86400  # the obligation retention (peer_obligations)
DISCUSSION_SECONDS = 30 * 60
_DISCUSSION_DEADLINE = "discussion-deadline"
_ID = re.compile(r"rq-[0-9a-f]{6}\Z")
# A request recorded on another registered server, as this one names it.
_ID_THERE = re.compile(r"(rq-[0-9a-f]{6})@([A-Za-z0-9][A-Za-z0-9._-]{0,63})\Z")
_SAFE = re.compile(r"[A-Za-z0-9._-]{1,160}\Z")
_HARNESSES = ("claude", "codex", "opencode")
_OPEN_STATES = ("open", "partial")
_CLOSED_STATES = ("final", "rejected", "cancelled")
_STATES = ("preparing",) + _OPEN_STATES + _CLOSED_STATES
_REVISION_STATES = ("current", "superseded", "cancelled")
_ROLES = ("request", "followup", "report", "late-report", "cancel")
# The person's words put into a discussion (12-22) are sealed under the read-only role every release knows: a process still on an older
# one moves a letter under a role it does not know out of the way, unsent, whenever it sends anything. Their ref and record say `said`.
_SAID_SEAL = "cancel"
_EVENT_LIMIT = 32
_MAX_RECORD_BYTES = 256 * 1024
_MAX_INDEX_BYTES = 16 * 1024 * 1024
INDEX_SCHEMA = "peer-request-index-v2"
_TITLE_LIMIT = 80
_RESULT_LIMIT = 120
_LOCK_WAIT_S = 10.0
# The receiving window's shell may carry no AGENT_HOME (OpenCode's service), so
# every printed command goes through the PATH launcher, which keeps a caller's
# AGENT_HOME (a worker's sealed release) and otherwise runs the installed one.
SHOW_COMMAND = "hearting run peer-steward show"
REPORT_COMMAND = "hearting run peer-steward report"
REQUEST_COMMAND = "hearting run peer-steward request"


def report_commands(request_id, revision):
    """The three report commands for one revision, ``--rev`` filled in (D8-2).

    A model uses them as written; the revision number is the one the line or body
    it just read belongs to, so a late report names its own revision."""
    base = "%s %s --rev %d" % (REPORT_COMMAND, request_id, revision)
    return {"final": base + ' --result "<one line>"',
            "partial": base + ' --partial --result "<one line>"',
            "reject": base + ' --reject "<reason>"'}


def discussion_final_command(command):
    """The final-answer command shared by receiver guidance and show."""
    remaining = _ui_text("peer.discussion.placeholder_remaining")
    evidence = _ui_text("peer.discussion.placeholder_evidence")
    return '%s --remaining "<%s>" --artifact "<%s>"' % (command, remaining, evidence)


def discussion_synthesis_command(request_id):
    """The synthesis command show prints for the opener (12-16: its placeholder says the first line is `결론: …`, the line
    the panel's discussion box reads as the conclusion; a guide only, any form is still taken)."""
    return '%s %s "<%s>" --synthesis' % (REQUEST_COMMAND, request_id, _ui_text("peer.discussion.placeholder_synthesis"))


# One table for the three places that read a message's kind. A sealed request
# role wins over the first line; the first line is the fallback for messages
# that carry no request field. (kind, read_only)
_ROLE_KIND = {
    "request": ("request", False),
    "followup": ("request", False),
    "report": ("report", True),
    "late-report": ("report", True),
    "cancel": ("notice", True),
}
# Longest prefix first: `[요청 답`, `[요청 취소` and `[요청 말씀` begin with `[요청 `.
_PREFIX_KIND = (
    ("[요청 답 ", ("report", True)),
    ("[요청 취소 ", ("notice", True)),
    ("[요청 말씀 ", ("notice", True)),
    ("[요청 ", ("request", False)),
    ("[steer]", ("steer", False)),
    ("[handoff]", ("handoff", False)),
    ("[gate]", ("gate-relay", False)),
    ("[report]", ("report", True)),
    ("[notice]", ("notice", True)),
)
READ_ONLY_PEER_PREFIXES = tuple(prefix for prefix, (_k, ro) in _PREFIX_KIND if ro)


# --- locations -------------------------------------------------------------

def _state_root():
    override = os.environ.get("AGENT_PEER_LEDGER_ROOT")
    if override:
        return Path(override)
    from dispatch_contract import stable_state_root
    return stable_state_root(os.environ)


def requests_dir(*, create=False):
    messages = _state_root() / "peer-messages"
    path = messages / "requests"
    if messages.is_symlink() or path.is_symlink():
        raise ValueError("peer-request-directory-symlink")
    if create:
        messages.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.mkdir(mode=0o700, exist_ok=True)
    return path


def _record_path(request_id, *, create=False):
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise ValueError("request-id-invalid")
    return requests_dir(create=create) / (request_id + ".json")


def record_path_shown(request_id):
    """:func:`_record_path` for a display that names many: a panel draw looks at their one directory once."""
    from runtime_observation import once_a_draw
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise ValueError("request-id-invalid")
    return "%s/%s.json" % (once_a_draw("requests-dir", requests_dir), request_id)


def index_path(*, create=False):
    """The index file (a cache of each request's two sessions; see the module text)."""
    return requests_dir(create=create) / "index.json"


# --- file primitives -------------------------------------------------------

_LOCKS_HELD = []  # lock names this process holds now (test observation, lock order)


@contextlib.contextmanager
def request_lock(key):
    """Exclusive lock for one request id (or the index). Waits, never spins."""
    directory = requests_dir(create=True)
    path = directory / (".lock-" + key)
    deadline = time.monotonic() + _LOCK_WAIT_S
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        _LOCKS_HELD.append(key)
        try:
            yield
        finally:
            _LOCKS_HELD.remove(key)
    finally:
        os.close(fd)


def _read_json(path, *, limit=_MAX_RECORD_BYTES):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError("peer-request-file-unsafe")
        try:
            return json.loads(handle.read(limit + 1))
        except RecursionError as exc:
            # Treat a decoder depth failure like other malformed JSON.
            raise ValueError("peer-request-json-too-deep") from exc


def _atomic_write(path, payload):
    tmp = path.with_name(".tmp-%s-%s" % (path.name, secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _valid_record(record, request_id):
    return (isinstance(record, dict) and record.get("schema") == SCHEMA
            and record.get("id") == request_id and record.get("state") in _STATES
            and isinstance(record.get("revisions"), list)
            and isinstance(record.get("reports"), list)
            and isinstance(record.get("sending", []), list)
            and _endpoint(record.get("requester")) and _endpoint(record.get("recipient")))


def _endpoint(value):
    return (isinstance(value, dict) and value.get("harness") in _HARNESSES
            and isinstance(value.get("session_id"), str) and bool(_SAFE.fullmatch(value["session_id"])))


# A request to a window with no session yet (OpenCode's home route) names its recipient session
# as this until the session its first input makes has received it (``_first_receiver``). No
# send path takes it as a session (``peer_message.usable_session_id``).
UNBOUND = "-"


# Why a window request no session received was closed (``_age_pass``, ``close_unreceived``).
UNRECEIVED_EXPIRY = "만료: 받은 세션 없음"
WINDOW_ENDED = "받을 창의 OpenCode가 끝남"


def unbound(record):
    """True while a window request's recipient session is not known yet."""
    return record["recipient"].get("session_id") == UNBOUND


def close_unreceived(request_id, reason=WINDOW_ENDED):
    """End a window request no session received once its window can no longer take it.

    Its native ended, or its home round ended without it (a person opened a session there
    first): the request is cancelled with ``reason`` and its requester told once. A request
    already received, or closed, is left as it is."""
    try:
        with request_lock(request_id):
            fresh = _settled_for_update(request_id)
            if fresh["state"] not in _OPEN_STATES or not unbound(fresh):
                return None
            _cancel_locked(fresh, reason, time.time(), deadline=True)
            _store(fresh)
    except (OSError, ValueError):
        return None
    _age_notice(fresh, reason, word="닫힘")
    return fresh


def _first_receiver(record):
    """The session that received a window request's first revision, as a recipient endpoint.

    Its sealed row was bound to that window and its native; the native's own receipt bound
    it to the session it made (``peer-message`` receive). None until then."""
    first = revision_of(record, 1)
    if first is None:
        return None
    try:
        peer_message = _peer_message_module()
        row = peer_message._read_pending(first["transfer_ref"])
        bound = peer_message.pending_delivery_recipient(row) if (row or {}).get("state") == "received" else None
        if (not bound or bound.get("harness") != record["recipient"]["harness"]
                or not _SAFE.fullmatch(str(bound.get("session_id") or "")) or bound["session_id"] == UNBOUND):
            return None
        alias = peer_message.peer_alias(bound["harness"], bound["session_id"])
    except Exception:  # noqa: BLE001 - an unread row keeps the request on its window
        return None
    return {"harness": bound["harness"], "session_id": bound["session_id"],
            "name": "" if alias == "[?]" else alias.strip("[]")}


def load(request_id):
    """The validated record (also one whose first revision is not confirmed), or None.

    Read only: it never settles, so it is safe under a pending or seat lock."""
    if isinstance(request_id, str) and _ID_THERE.fullmatch(request_id):
        return _record_there(request_id)
    try:
        record = _read_json(_record_path(request_id))
    except (OSError, ValueError):
        return None
    return record if _valid_record(record, request_id) else None


def _load_for_update(request_id):
    record = _read_json(_record_path(request_id))
    if not _valid_record(record, request_id):
        raise ValueError("request-unknown")
    return record


def _store(record):
    record["updated"] = time.time()
    _atomic_write(_record_path(record["id"], create=True), record)


def _event(record, what, **fields):
    events = record.setdefault("events", [])
    events.append(dict(fields, at=time.time(), event=what))
    del events[:-_EVENT_LIMIT]


# --- index -----------------------------------------------------------------

def _key(endpoint):
    server = endpoint.get("server")
    return "%s:%s%s" % (endpoint["harness"], endpoint["session_id"], "@" + server if server else "")


def _record_ids():
    """Every request id that has a record file (the source of truth for the index)."""
    try:
        names = os.listdir(requests_dir())
    except (OSError, ValueError):
        return set()
    return {name[:-5] for name in names if name.endswith(".json") and _ID.fullmatch(name[:-5])}


def _index_data():
    try:
        data = _read_json(index_path(), limit=_MAX_INDEX_BYTES)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pair(value):
    return isinstance(value, list) and len(value) == 2 and all(isinstance(k, str) for k in value)


def _index_kept(part, read):
    """``read()`` of the index file, which a drawing panel does again only when that file changed."""
    from runtime_observation import current_draw, kept_read
    if current_draw() is None:
        return read()
    try:
        path = str(index_path())
    except (OSError, ValueError):
        return read()
    return kept_read(("request-index", part), [path], read, also=_read_json, keep=bool)


def _index_load():
    def read():
        parties = _index_data().get("parties")
        if not isinstance(parties, dict):
            return {}
        return {request_id: pair for request_id, pair in parties.items()
                if isinstance(request_id, str) and _ID.fullmatch(request_id) and _pair(pair)}
    return dict(_index_kept("parties", read))


def _index_store(parties, there=None):
    """``there`` (:func:`_there_load`) is kept as the file has it unless it is given."""
    if there is None:
        there = _there_load()
    _atomic_write(index_path(create=True), {"schema": INDEX_SCHEMA, "parties": parties,
                                            **({"there": there} if there is not None else {})})


def _index_record(record):
    """Add one request to the index right after its record is published (a hint only)."""
    with request_lock("index"):
        parties = _index_load()
        parties[record["id"]] = [_key(record["requester"]), _key(record["recipient"])]
        _index_store(parties)


def _index():
    """``{id: [requester key, recipient key]}`` for every record on disk.

    The record files are read for any id the index lacks, and ids whose record is
    gone are dropped; the corrected index is written back. A request's two sessions
    never change after it is created, so a cached pair stays right; the one exception,
    a window request taking its receiving session (``settle``), rewrites its entry."""
    parties, ids = _index_load(), _record_ids()
    if ids == set(parties):
        return {**parties, **requests_there()}
    with contextlib.suppress(OSError, ValueError):
        with request_lock("index"):
            parties, ids = _index_load(), _record_ids()
            changed = False
            for request_id in set(parties) - ids:
                del parties[request_id]
                changed = True
            for request_id in sorted(ids - set(parties)):
                record = load(request_id)
                if record is not None:
                    parties[request_id] = [_key(record["requester"]), _key(record["recipient"])]
                    changed = True
            if changed:
                _index_store(parties)
        return {**parties, **requests_there()}
    # The index could not be locked or written: answer from the records alone.
    for request_id in set(parties) - ids:
        del parties[request_id]
    for request_id in ids - set(parties):
        record = load(request_id)
        if record is not None:
            parties[request_id] = [_key(record["requester"]), _key(record["recipient"])]
    return {**parties, **requests_there()}


# --- requests recorded on another registered server --------------------------
#
# The same index file names, for each request whose letters are here, its two sessions and those
# letters' refs (``there``). It is as much a cache as the rest: without it (an older release wrote
# the file) the pending rows are read once and it is written again.

def server_of(row):
    """The registered server that keeps the request of this letter, or ``""``: its record is here,
    or the row is no letter of the asking side. A report comes to the server that has the record."""
    seal, sender = (row or {}).get("request"), (row or {}).get("from")
    server = sender.get("server") if isinstance(sender, dict) else None
    return server if isinstance(server, str) and valid_seal(seal) and not seal["role"].endswith("report") else ""


def _there_load():
    """``{"rq-…@server": {"parties": [requester key, recipient key], "refs": [...]}}``, or None: not in the file."""
    def read():
        there = _index_data().get("there")
        if not isinstance(there, dict):
            return None
        return {name: entry for name, entry in there.items()
                if isinstance(name, str) and _ID_THERE.fullmatch(name) and isinstance(entry, dict)
                and _pair(entry.get("parties")) and isinstance(entry.get("refs"), list)}
    return _index_kept("there", read)


def _there_add(there, row):
    """Name one letter in ``there``; whether that changed it. The newest request letter says who its two sessions are."""
    name = "%s@%s" % (row["request"]["id"], server_of(row))
    entry = there.get(name)
    if entry is not None and row["ref"] in entry["refs"]:
        return False
    parties = [_key(row["from"]), _key(row["to"])]
    if entry is None:
        there[name] = {"parties": parties, "refs": [row["ref"]]}
    else:
        entry["refs"].append(row["ref"])
        if row["request"]["role"] == "request":
            entry["parties"] = parties
    return True


def _there_scan():
    """Every letter of another server's request among the pending rows, oldest first."""
    rows = []
    pending = requests_dir().parent / "pending"
    with contextlib.suppress(OSError):
        for entry in os.scandir(pending):
            if not re.fullmatch(r"[0-9a-f]{32}\.json", entry.name):
                continue
            with contextlib.suppress(OSError, ValueError):
                raw = Path(entry.path).read_bytes()
                if b'"server"' in raw and REF_SCHEMA.encode() in raw:
                    row = json.loads(raw)
                    if server_of(row) and _endpoint(row.get("to")) and _endpoint(row["from"]):
                        rows.append(row)
    there = {}
    for row in sorted(rows, key=lambda row: row.get("created") or 0):
        _there_add(there, row)
    return there


def _there(*, repair=True):
    there = _there_load()
    if there is None:
        there = _there_scan()
        if repair:
            with contextlib.suppress(OSError, ValueError), request_lock("index"):
                _index_store(_index_load(), there)
    return there


def requests_there(*, repair=True):
    """``{"rq-…@server": [requester key, recipient key]}`` of the requests whose letters are here.
    ``repair=False``: a display read that writes nothing."""
    try:
        return {name: entry["parties"] for name, entry in _there(repair=repair).items()}
    except (OSError, ValueError):
        return {}


def note_letter(ref, *, over=(), title="", label="", state="open"):
    """A letter of another server's request is sealed here: ``(row, letters it found of over)``.

    The row keeps what that server says of the request (``asked``) and the index names it. The
    letters ``over`` that this one replaces or takes back are marked so: one that was not handed
    to its session yet is not sent any more (:func:`withdrawn`). Run again it changes nothing."""
    row = _mark_letter(ref, {"title": clean(title, _TITLE_LIMIT), "label": clean(label, 80), "state": state})
    if not server_of(row):
        raise ValueError("request-letter-unknown")
    with request_lock("index"):
        there = _there_load()
        if there is None:
            there = _there_scan()
        if _there_add(there, row) or _there_load() is None:
            _index_store(_index_load(), there)
    return row, close_letters(over, "cancelled" if row["request"]["role"] == "cancel" else "superseded", like=row)


def _mark_letter(ref, asked, *, heard=False):
    """``heard``: the server said so now, whether or not it is news (:func:`keeps_history` counts from its last word)."""
    peer_message = _peer_message_module()
    with peer_message.pending_lock(ref, wait_until=time.monotonic() + _LOCK_WAIT_S / 2):
        row = peer_message._read_pending(ref)
        if row and (heard or {key: (row.get("asked") or {}).get(key) for key in asked} != asked):
            row = dict(row, asked={**(row.get("asked") or {}), **asked, "at": time.time()})
            peer_message._save_pending(row)
        return row


def close_letters(refs, state, *, like):
    """Mark the letters ``refs`` of the request that ``like`` is a letter of; the rows that are here."""
    found = []
    for ref in refs:
        with contextlib.suppress(OSError, ValueError):
            row = _peer_message_module()._read_pending(ref)
            if row and server_of(row) == server_of(like) and row["request"]["id"] == like["request"]["id"]:
                found.append(_mark_letter(ref, {"state": state}) or row)
    return found


def _letter_over(row):
    return (row.get("asked") or {}).get("state") in ("superseded", "cancelled")


def _letters(name):
    """The rows of one request's letters here, oldest first; the ones the seven-day history dropped are left out."""
    entry = _there(repair=False).get(name)
    rows = []
    for ref in (entry or {}).get("refs") or ():
        with contextlib.suppress(OSError, ValueError):
            row = _peer_message_module().drawn_pending(ref)[0]
            if row and server_of(row) == _ID_THERE.fullmatch(name)[2]:
                rows.append(row)
    return entry, rows


def _record_there(name):
    """What the sealed letters here say of a request on another server, as a record to read, never to write.

    Its state is what that server last said; its reports are there alone."""
    try:
        entry, rows = _letters(name)
    except (OSError, ValueError):
        return None
    opened = sorted((row for row in rows if row["request"]["role"] == "request"), key=lambda row: row["request"]["revision"])
    if not opened:
        return None
    newest, server = opened[-1], server_of(opened[-1])
    asked, sender = newest.get("asked") or {}, newest["from"]
    state = asked.get("state") if asked.get("state") in _OPEN_STATES + _CLOSED_STATES else "open"
    harness, _, sid = entry["parties"][1].partition(":")
    alias = _peer_message_module().peer_alias(harness, sid).strip("[]")
    updated = max([row["created"] for row in rows] + [(row.get("asked") or {}).get("at") or 0 for row in rows])
    revisions = []
    for row in opened:
        number = row["request"]["revision"]
        revisions.append({"n": number, "label": (row.get("asked") or {}).get("label") or "", "transfer_ref": row["ref"],
                          "created": row["created"],
                          "state": "superseded" if row is not newest else "cancelled" if state == "cancelled" else "current",
                          "followups": [one["ref"] for one in rows if one["request"]["role"] == "followup"
                                        and one["request"]["revision"] == number]})
    return {"schema": SCHEMA, "id": name, "title": asked.get("title") or "", "created": opened[0]["created"], "updated": updated,
            "requester": {"harness": sender["harness"], "session_id": sender["session_id"], "server": server,
                          "name": "%s@%s" % (sender.get("tag") or sender.get("name") or sender["session_id"][:8], server)},
            "recipient": {"harness": harness, "session_id": sid, "name": "" if alias == "?" else alias},
            "address": "", "state": state, "revisions": revisions, "reports": [], "events": [], "sending": [],
            "cancel": {"at": asked.get("at"), "reason": "", "notice_ref": None} if state == "cancelled" else None}


def received(request_id, me):
    """The request ``request_id`` (``rq-…``, or ``rq-…@<server>``) as session ``me`` may name it.

    A record of this server is itself. One that is not here, or not ``me``'s, may be another
    server's whose letter is here: ``me``'s first, else any (its reader is then told it is not
    the recipient). None: nobody here has heard of it."""
    record = load_settled(request_id)
    if record is not None and (record["requester"].get("server") or any(_same(follow(record[side]), me)
                                                                       for side in ("requester", "recipient"))):
        return record
    if isinstance(request_id, str) and _ID.fullmatch(request_id):
        names = [name for name in requests_there() if name.startswith(request_id + "@")]
        if not names and record is None:
            # Its letter may be here with the writer stopped before the index named it.
            with contextlib.suppress(OSError, ValueError), request_lock("index"):
                there = _there_scan()
                names = [name for name in there if name.startswith(request_id + "@")]
                if names:
                    _index_store(_index_load(), there)
        found = [one for one in map(load, names) if one is not None]
        record = next((one for one in found if _same(current_recipient(one), me)), record or next(iter(found), None))
    return record


def letters_held(record, me):
    """``({ref: delivery state}, sessions)`` of the letters here of a request on another server.

    ``sessions`` are those ``me`` stands for: the ones the letters were sealed for, and every session its
    seat went through, since the record there may name any of them. Only the session that holds the
    request now stands for anybody; an earlier window that reads it again takes nobody's place."""
    _entry, rows = _letters(record["id"])
    sessions = []
    if _same(current_recipient(record), me):
        sessions = [(row["to"]["harness"], row["to"]["session_id"]) for row in rows]
        sessions += [(record["recipient"]["harness"], record["recipient"]["session_id"]), *_predecessors(me["harness"], me["session_id"])]
    return {row["ref"]: row["state"] for row in rows}, [list(one) for one in dict.fromkeys(sessions)]


def told(record, state):
    """The server that keeps ``record`` answered: its newest letter here takes the state it named."""
    if state in _OPEN_STATES + _CLOSED_STATES and record["revisions"] and (
            state != record["state"] or state in _OPEN_STATES):  # (a closed one keeps the time it closed)
        with contextlib.suppress(OSError, ValueError):
            _mark_letter(record["revisions"][-1]["transfer_ref"], {"state": state}, heard=True)


def keeps_history(row, now):
    """Whether a received letter of a still open request on another server stays past the seven-day history.

    That server asks again or closes within days; one it said nothing about for the retention
    period of a closed record goes like any other row."""
    asked = row.get("asked")
    return (bool(server_of(row)) and isinstance(asked, dict) and asked.get("state") in _OPEN_STATES
            and type(asked.get("at")) in (int, float) and now - asked["at"] < RETENTION_SECONDS)


def _prune_there():
    """Drop from the index the requests none of whose letters is here any more."""
    pending = requests_dir().parent / "pending"
    gone = lambda entry: not any((pending / (str(ref) + ".json")).exists() for ref in entry["refs"])  # noqa: E731
    if any(gone(entry) for entry in _there().values()):
        with request_lock("index"):
            _index_store(_index_load(), {name: entry for name, entry in _there(repair=False).items() if not gone(entry)})


# --- identity following (N3) ------------------------------------------------

def follow(endpoint, *, read_context=None):
    """The session now answerable for ``endpoint``: a confirmed successor or itself.

    Only the lineage Hearting already confirms moves a request. A read that fails
    (unreadable, forked, unresolved) leaves it on the original session: it is
    neither moved to a guessed session nor treated as lost. A session on another registered
    server is that server's to follow (it says who took its place: :func:`heard`).
    """
    harness, sid = endpoint["harness"], endpoint["session_id"]
    if endpoint.get("server"):
        return {key: endpoint[key] for key in ("harness", "session_id", "server", "name") if key in endpoint}
    try:
        import dispatch_seat_handover as handover
        new_sid, new_harness = handover.session_successor(
            sid, harness=harness, read_context=read_context)
    except Exception:  # noqa: BLE001 - an unconfirmed observation never moves the request
        return {"harness": harness, "session_id": sid}
    if new_sid and new_harness in _HARNESSES and _SAFE.fullmatch(new_sid):
        return {"harness": new_harness, "session_id": new_sid}
    return {"harness": harness, "session_id": sid}


def current_recipient(record):
    return follow(record["recipient"])


def current_requester(record):
    return follow(record["requester"])


def _same(left, right):
    return all((left.get(key) or None) == (right.get(key) or None) for key in ("harness", "session_id", "server"))


@contextlib.contextmanager
def _request_lineage(read_context):
    """Use compact rows only in a request-local pass if the display has no graph."""
    needs_graph = getattr(read_context, "needs_pinned_lineage_graph", None)
    if needs_graph is None or getattr(read_context, "compact_lineage", False) or not needs_graph():
        yield read_context
        return
    from peer_read_context import PeerReadContext

    relations = PeerReadContext(compact_lineage=True)
    with relations.pinned_lineage():
        yield relations


def _predecessors(harness, sid, *, read_context=None):
    """Qualified sessions whose confirmed endpoint is ``(harness, sid)``."""
    with _request_lineage(read_context) as context:
        return _find_predecessors(harness, sid, context)


def _find_predecessors(harness, sid, read_context):
    try:
        import dispatch_seat_handover as handover
        from peer_read_context import PeerReadContext
        context = read_context or PeerReadContext(compact_lineage=True)
        with getattr(context, "pinned_lineage", contextlib.nullcontext)():
            graph = (handover._pass_lineage_graph(context, reuse_compact=getattr(context, "compact_lineage", False))
                     if read_context is not None
                     else handover.lineage_graph(read_context=context))
            return [(old_harness, old_sid) for old_harness, old_sid in handover.seats_before(graph.seat_edges, (harness, sid))
                    if old_harness in _HARNESSES and _SAFE.fullmatch(old_sid)
                    and _same(follow({"harness": old_harness, "session_id": old_sid}, read_context=context),
                              {"harness": harness, "session_id": sid})]
    except Exception:  # noqa: BLE001
        return []


# --- reservations: number and ref first, seal second, apply third -----------

def _reservation(record, what, role, revision, number, **fields):
    record["seq"] = int(record.get("seq") or 0) + 1
    entry = {"at": time.time(), **fields, "seq": record["seq"], "what": what, "role": role, "revision": int(revision),
             "n": int(number), "ref": fields.get("ref") or secrets.token_hex(16)}
    if what != "report" and record["recipient"].get("server"):
        entry["server"] = record["recipient"]["server"]  # sealed there, not here
    record.setdefault("sending", []).append(entry)
    return entry


def _sending(record, what=None):
    return [entry for entry in record.get("sending") or ()
            if isinstance(entry, dict) and (what is None or entry.get("what") == what)]


def _latest_revision(record):
    """``(n, label)`` of the newest revision that exists: applied, or sealed and about
    to be. A reservation without a seal is not a revision (nothing went to the recipient)."""
    entries = [(r["n"], r.get("label", "")) for r in record["revisions"]]
    entries += [(r["n"], r.get("label", "")) for r in _sending(record, "revision")
                if _sealed(record["id"], r) is True]
    return max(entries) if entries else (0, "")


def _sealed(request_id, entry):
    """Is the transfer sealed under ``entry`` there? ``True``: it is. ``False``: the
    record is confirmed absent (or is not this seal). ``None``: could not be read
    (permission, timeout, a damaged file): unknown is never treated as absent. A letter to
    another registered server is there or not by that server's word (:func:`heard`)."""
    if entry.get("server"):
        return entry.get("held")
    ref = entry.get("ref")
    if not isinstance(ref, str) or not re.fullmatch(r"[0-9a-f]{32}", ref):
        return False
    try:
        transfer = _read_json(requests_dir().parent / "transfers" / (ref + ".json"))
    except (OSError, ValueError):
        return None
    return (isinstance(transfer, dict) and transfer.get("message_id") == ref
            and transfer.get("request") == request_seal(request_id, entry["revision"], entry["role"]))


def _apply(record, entry, transfer_ref=None):
    """Apply one reservation to ``record``; return what it became (None: not yet)."""
    ref = transfer_ref or entry["ref"]
    what = entry["what"]
    if what == "revision":
        number = entry["n"]
        newer = any(r["n"] > number for r in record["revisions"])
        state = "cancelled" if record["state"] == "cancelled" else "superseded" if newer else "current"
        if state == "current":
            for revision in record["revisions"]:
                if revision.get("state") == "current":
                    revision["state"] = "superseded"
                    if discussion_revision(record, revision["n"]):
                        record["state"] = "open"
        applied = _revision(number, entry.get("label", ""), ref, state=state)
        record["revisions"].append(applied)
        record["revisions"].sort(key=lambda r: r["n"])
        if record["state"] == "preparing":
            record["state"] = "open"
        _event(record, "opened" if number == 1 else "revised", revision=number)
    elif what == "followup":
        applied = revision_of(record, entry["revision"])
        if applied is None:
            return None  # its revision is not applied yet; the next settle does both in order
        if ref not in applied["followups"]:
            applied["followups"].append(ref)
        if "discussion_digest" in entry:
            applied["discussion_digest"] = entry["discussion_digest"]
        _event(record, "followup", revision=entry["revision"])
    elif what == "report":
        target = revision_of(record, entry["revision"])
        if target is None:
            return None
        anchor = discussion_parent(record) if target["n"] == 1 else None
        pair = (load(anchor) or {}).get("discussion_pair", {}) if anchor else {}
        late = bool(entry.get("late") or target.get("state") != "current"
                    or record["state"] in _CLOSED_STATES or "summary" in pair)
        started = target.get("created") or record["created"]
        applied = {"n": entry["n"], "revision": entry["revision"], "kind": entry["kind"],
                   "result": entry.get("result", ""), "remaining": entry.get("remaining", ""),
                   "artifact": entry.get("artifact", ""), "transfer_ref": ref,
                   "reporter": entry.get("reporter"), "at": entry["at"],
                   "elapsed": max(0.0, entry["at"] - started), "late": late}
        if "discussion_digest" in entry:
            applied["discussion_digest"] = entry["discussion_digest"]
        record["reports"].append(applied)
        record["reports"].sort(key=lambda r: r["n"])
        if not late:
            record["state"] = {"partial": "partial", "final": "final", "reject": "rejected"}[entry["kind"]]
        _event(record, "report", report=entry["n"], report_kind=entry["kind"], late=late)
    elif what == "said":
        applied = {"n": entry["n"], "transfer_ref": ref, "at": entry["at"], "text": entry.get("text", ""), "digest": entry.get("digest")}
        record.setdefault("said", []).append(applied)
        _event(record, "said", said=entry["n"])
    else:
        return None
    record["sending"] = [other for other in _sending(record) if other.get("ref") != entry["ref"]]
    return applied


def _applied(record, entry_ref, transfer_ref):
    """What an already-applied reservation became (a retry of the same confirm)."""
    for revision in record["revisions"]:
        if revision.get("transfer_ref") in (entry_ref, transfer_ref):
            return revision
        if transfer_ref in revision.get("followups", ()) or entry_ref in revision.get("followups", ()):
            return revision
    for report in [*record["reports"], *(record.get("said") or ())]:
        if report.get("transfer_ref") in (entry_ref, transfer_ref):
            return report
    return None


def _settle_locked(record, *, known=None, transfer_ref=None, now=None):
    """Apply every reservation whose seal exists, oldest first. ``known`` is a
    reservation its own writer just sealed (as ``transfer_ref``)."""
    changed, result = False, None
    for entry in sorted(_sending(record), key=lambda e: e.get("seq", 0)):
        mine = entry.get("ref") == known
        if mine or _sealed(record["id"], entry) is True:
            applied = _apply(record, entry, transfer_ref if mine else None)
            if applied is not None:
                changed = True
                if entry.get("server") and not mine:
                    # Confirmed by the other server's word while its own sender still waits for an
                    # answer: that command run again is this letter, not a second one (:func:`_again`).
                    record.setdefault("unheard", []).append(entry)
                if mine:
                    result = applied
    # A revision reservation below an applied one that has no seal (its writer died, or
    # has not sealed yet) is closed as superseded. Unknown (unreadable) is left as it is.
    newest = max([r["n"] for r in record["revisions"]] + [0])
    for lower in _sending(record, "revision"):
        if lower["n"] < newest and _sealed(record["id"], lower) is False:
            record["revisions"].append(dict(_revision(lower["n"], lower.get("label", ""),
                                                      lower["ref"], state="superseded"),
                                            unsealed=True))
            record["revisions"].sort(key=lambda r: r["n"])
            record["sending"] = [o for o in _sending(record) if o.get("ref") != lower["ref"]]
            changed = True
    now = time.time() if now is None else now
    if _discussion_due(record, now):
        _cancel_locked(record, _DISCUSSION_DEADLINE, now, deadline=True)
        changed = True
    if unbound(record) and (receiver := _first_receiver(record)):
        record["recipient"] = _identity(receiver)
        # A reminder claimed while no session had it reminded no one: the clock starts again at
        # this receipt (the stored record's `updated`), so its session gets the ordinary three days
        # and one reminder before it expires.
        record.pop("reask", None)
        _event(record, "received-by", session_id=receiver["session_id"])
        changed = True
        # The index is never taken before a request lock, so it may be taken under one.
        with contextlib.suppress(OSError, ValueError):
            _index_record(record)
    return changed, result


def take_place(seal, ended, supervisor, server=""):
    """The supervisor that received a message of this request for one of its two sessions, ended with no successor, takes
    that session's place in the record: it answers the request, or reads the answer, from then on. Best effort: the
    receipt already stands. ``server`` (:func:`server_of`): its record is there, and the letters here name who has it."""
    if server:
        with contextlib.suppress(OSError, ValueError), request_lock("index"):
            there = _there(repair=False)
            if entry := there.get("%s@%s" % (seal["id"], server)):
                entry["parties"][1] = _key(supervisor)
                _index_store(_index_load(), there)
        return
    role = "requester" if seal["role"].endswith("report") else "recipient"
    with contextlib.suppress(OSError, ValueError), request_lock(seal["id"]):
        record = _load_for_update(seal["id"])
        if not _same(follow(record[role]), follow(ended)) or _same(record[role], supervisor):
            return
        record[role] = _identity(supervisor)
        _event(record, "received-by", session_id=supervisor["session_id"], supervisor_of=ended["session_id"])
        _store(record)
        with contextlib.suppress(OSError, ValueError):
            _index_record(record)


def _needs_settlement(record, now):
    return _sending(record) or _discussion_due(record, now) or (unbound(record) and record["revisions"])


def _nothing_to_settle(record):
    """For a drawing panel: whether :func:`settle` would leave ``record`` as it stands, because all it waits for is the session
    that receives its window request (:func:`_first_receiver`) and its row is not received."""
    from runtime_observation import current_draw
    if (current_draw() is None or not unbound(record) or _sending(record) or _guest_open(record) or record.get("topic")
            or _discussion_due(record, time.time())):
        return False
    try:
        first = revision_of(record, 1)
        return first is None or (_peer_message_module().drawn_pending(first["transfer_ref"])[0] or {}).get("state") != "received"
    except Exception:  # noqa: BLE001 - settle then says so itself
        return False


def settle(request_id, *, now=None):
    """Finish interrupted confirmations, then apply the discussion deadline.

    A window request whose first revision has been received takes its receiving session here."""
    record = _guest_settled(load(request_id))
    if record is None or not _needs_settlement(record, time.time() if now is None else now):
        return _round_noted(record)
    try:
        with request_lock(request_id):
            record = _load_for_update(request_id)
            changed, _result = _settle_locked(record, now=now)
            if changed:
                _store(record)
    except (OSError, ValueError):
        record = load(request_id)
    return _round_noted(record)


def _guest_open(record):
    return bool(record and record.get("guest")) and not record["guest"].get("over")


def _guest_settled(record):
    """``record``, once the ended turn of a discussion's temporary member (``guest``, 12-22) is in it as that member's answer
    (``discussion_guest.settle``; no lock is held). What cannot be read now is read by the next settlement."""
    if _guest_open(record):
        with contextlib.suppress(Exception):
            import discussion_guest
            return discussion_guest.settle(record)
    return record


def _round_noted(record):
    """``record``. A discussion that is a round of a topic (``topic``, 12-22) is written into that topic's document here, where its
    settlement already is, whenever the document does not hold it as it stands (``discussion_rounds.note``; no lock of the request is
    held). A document that cannot be written changes nothing of the request: the next settlement, `show` or runner pass writes it."""
    if record and record.get("topic"):
        with contextlib.suppress(Exception):
            import discussion_rounds
            return discussion_rounds.note(record)
    return record


def mark_topic(request_id, *, field="topic", **fields):
    """Set fields of a discussion's ``topic`` (its document, its round, what of it is written), or of its ``guest``. No activity: its
    times stay."""
    with request_lock(request_id):
        record = _load_for_update(request_id)
        record[field] = {**(record.get(field) or {}), **fields}
        _atomic_write(_record_path(request_id), record)
        return record


def load_settled(request_id):
    """:func:`load` after :func:`settle` (never while a pending or seat lock is held)."""
    try:
        return settle(request_id)
    except ValueError:
        return None


def confirm(request_id, reserved_ref, transfer_ref=None):
    """After a reservation's message is sealed: apply it. ``(record, applied)``.

    Earlier reservations whose seals exist are applied first, in order. A retry
    (already applied) returns what it became; nothing else is written."""
    with request_lock(request_id):
        record = _load_for_update(request_id)
        if not any(entry.get("ref") == reserved_ref for entry in _sending(record)):
            applied = _applied(record, reserved_ref, transfer_ref)
            if applied is None:
                raise ValueError("reservation-unknown")
            return record, applied
        _changed, applied = _settle_locked(record, known=reserved_ref, transfer_ref=transfer_ref)
        _store(record)
        return record, applied


def heard(request_id, *, held=(), missing=(), sessions=(), who=None, answered=None):
    """What the other registered server says of this request's letters: the record, settled by it.

    ``held`` it has, ``missing`` it has not: its word is the evidence a seal here would be, so a
    reservation nobody could confirm is applied or closed by the ordinary rules. ``who`` holds
    letters sealed for ``sessions`` there: when the recipient is one of them, ``who`` has taken its
    place by that server's own lineage, and the record names it from now on. ``answered``: the
    letter whose sender has its answer now."""
    with request_lock(request_id):
        record = _load_for_update(request_id)
        marked = False
        for entry in _sending(record):
            if entry.get("server") and (entry["ref"] in held or entry["ref"] in missing):
                entry["held"], marked = entry["ref"] in held, True
        changed, _result = _settle_locked(record)
        if any(entry["ref"] == answered for entry in record.get("unheard") or ()):
            record["unheard"] = [entry for entry in record["unheard"] if entry["ref"] != answered]
            marked = True
        recipient = record["recipient"]
        if (who is not None and recipient.get("server") and not _same(recipient, who)
                and [recipient["harness"], recipient["session_id"]] in sessions):
            record["recipient"] = _identity({**who, "server": recipient["server"]})
            _event(record, "received-by", session_id=who["session_id"])
            changed = True
            with contextlib.suppress(OSError, ValueError):
                _index_record(record)
        if changed or marked:
            _store(record)
        return record


def abort(request_id, reserved_ref):
    """Drop a reservation whose seal failed. A new request with nothing else is removed.

    A reservation whose seal exists is never dropped: the message is sealed, so the
    next ordinary access finishes it (:func:`settle`)."""
    with request_lock(request_id):
        try:
            record = _read_json(_record_path(request_id))
        except (OSError, ValueError):
            return False
        if not _valid_record(record, request_id):
            return False
        mine = [e for e in _sending(record) if e.get("ref") == reserved_ref]
        if not mine or any(_sealed(request_id, e) is not False for e in mine):
            return False  # sealed, or not known to be absent: kept for the next access
        if record["state"] == "preparing" and discussion_parent(record):
            mine[0]["ref"] = secrets.token_hex(16)
            _store(record)
            return True  # Keep both request IDs even if one opening could not seal.
        record["sending"] = [e for e in _sending(record) if e.get("ref") != reserved_ref]
        if record["state"] == "preparing" and not record["revisions"] and not record["sending"]:
            with contextlib.suppress(OSError):
                _record_path(request_id).unlink()
            return True
        _store(record)
        return True


# --- creation and revisions -------------------------------------------------

def open_request(requester, recipient, *, title, address="", label="", discussion=False, deadline=None,
                 pair=None, parent=None, topic=None, guest=None, digest=None):
    """Write a new request with revision 1 reserved: ``(record, reservation)``. ``digest``: its
    text's, by which the same command run again finds it (:func:`unanswered`).

    It is listed for both sessions at once (as not confirmed until its seal exists)."""
    if not (_endpoint(requester) and _endpoint(recipient)):
        raise ValueError("request-endpoint-invalid")
    directory = requests_dir(create=True)
    for _attempt in range(1 if parent else 8):
        request_id = parent["discussion_pair"]["id"] if parent else "rq-" + secrets.token_hex(3)
        now = time.time()
        record = {"schema": SCHEMA, "id": request_id, "title": clean(title, _TITLE_LIMIT),
                  "created": now, "updated": now,
                  "requester": _identity(requester), "recipient": _identity(recipient),
                  "address": clean(address, 200), "state": "preparing",
                  "revisions": [], "reports": [], "cancel": None, "events": [], "sending": []}
        if topic:
            record["topic"] = topic      # the document this discussion is a round of, as its opener said (12-22)
        if guest:
            record["guest"] = guest      # its other side is a temporary member, a read-only unit route (12-22, `discussion_guest`)
        if discussion:
            record["discussion_deadline"] = now + DISCUSSION_SECONDS
            if deadline is not None:
                record["discussion_deadline"] = min(deadline, record["discussion_deadline"])
        entry = _reservation(record, "revision", "request", 1, 1, label=clean(label, 80), **({"digest": digest} if digest else {}))
        if pair:
            peer_id = "rq-" + secrets.token_hex(3)
            if peer_id == request_id or _record_path(peer_id).exists():
                continue
            record["discussion_pair"] = dict(pair, id=peer_id, label=entry["label"])
        if parent:
            record["discussion_parent"] = parent["id"]
            record["discussion_deadline"] = parent["discussion_deadline"]
        if _publish_new(directory / (request_id + ".json"), record):
            with contextlib.suppress(OSError, ValueError):
                _index_record(record)
            return record, entry
    raise ValueError("request-id-exhausted")


def unanswered(requester, recipient, *, title, label, digest):
    """``(record, reservation)`` of this same request to another server when no answer said whether it arrived, else None.

    The command run again is that request, not a new one: its number and its letter's ref stay. The
    reservation is marked ``again``: a run that reaches nobody says nothing of the one before it."""
    for record in session_requests(requester["harness"], requester["session_id"])["out"]:
        if _same(record["recipient"], recipient) and record["title"] == clean(title, _TITLE_LIMIT):
            entry = _again(record, label, digest)
            if entry is not None and (entry["what"], entry["n"]) == ("revision", 1):
                return record, entry
    return None


def _again(record, label, digest):
    """The letter to another server that this same command sent before and heard no answer to, else None.

    One its server confirmed since is waited for as long as a message is (a day), and no longer than until
    the asking session takes in a report on it: from then on it knows, and the same words are a new one."""
    def known(entry):
        for report in record["reports"]:
            if report["revision"] == entry["revision"] and report["at"] >= entry["at"]:
                with contextlib.suppress(OSError, ValueError):
                    if (_peer_message_module()._read_pending(report["transfer_ref"]) or {}).get("state") == "received":
                        return True
        return False
    waiting = _sending(record) + [entry for entry in record.get("unheard") or ()
                                  if entry["at"] >= time.time() - 86400 and not known(entry)]
    for entry in waiting:
        if entry.get("server") and entry.get("digest") == digest and (
                label is None and entry["what"] == "followup" or label is not None and clean(label, 80) == entry.get("label", "")):
            return dict(entry, again=True)
    return None


def _publish_new(path, record):
    """Create ``path`` with ``record`` at once (never a half-written file); False if taken."""
    tmp = path.with_name(".tmp-%s-%s" % (path.name, secrets.token_hex(4)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def reserve(requester, recipient, *, title, address="", label=""):
    """The id of a new request whose revision 1 is reserved (see :func:`open_request`)."""
    return open_request(requester, recipient, title=title, address=address, label=label)[0]["id"]


def _identity(endpoint):
    return {"harness": endpoint["harness"], "session_id": endpoint["session_id"],
            "name": clean(endpoint.get("name") or "", 80),
            **({"server": endpoint["server"]} if endpoint.get("server") else {})}


def commit_open(request_id, transfer_ref, *, label=None):
    """Confirm revision 1 of a new request as sealed under ``transfer_ref``."""
    record = load(request_id)
    if record is None:
        raise ValueError("request-unknown")
    first = next((e for e in _sending(record, "revision") if e.get("n") == 1), None)
    if first is None:
        raise ValueError("request-not-preparing")
    if label is not None:
        with request_lock(request_id):
            current = _load_for_update(request_id)
            for entry in _sending(current, "revision"):
                if entry.get("n") == 1:
                    entry["label"] = clean(label, 80)
            _store(current)
    return confirm(request_id, first["ref"], transfer_ref)[0]


def _revision(number, label, transfer_ref, state="current"):
    return {"n": number, "label": clean(label, 80), "transfer_ref": transfer_ref,
            "created": time.time(), "state": state, "followups": []}


def current_revision(record):
    for revision in reversed(record["revisions"]):
        if revision.get("state") == "current":
            return revision
    return record["revisions"][-1] if record["revisions"] else None


def revision_of(record, number):
    for revision in record["revisions"]:
        if revision.get("n") == number:
            return revision
    return None


# Only the opening revision opts in. A new label starts an ordinary revision.
def discussion_revision(record, number):
    return number == 1 and type(record.get("discussion_deadline")) in (float, int)


def in_discussion(seal):
    """Whether a sealed request message is a discussion's: its words are between the sessions it names."""
    record = load(seal["id"]) if valid_seal(seal) else None
    return bool(record and (discussion_parent(record) or discussion_revision(record, seal["revision"])))


def _discussion_due(record, now):
    return (discussion_revision(record, 1) and now >= record["discussion_deadline"]
            and record["state"] in _OPEN_STATES + ("preparing",)
            and (not record["revisions"] or current_revision(record)["n"] == 1))


def _discussion_reports(record):
    return [report for report in record["reports"] + _sending(record, "report")
            if report["revision"] == 1]


def _discussion_followup(record, target):
    if target and target["followups"]:
        return {"ref": target["followups"][0], "n": 1,
                "discussion_digest": target.get("discussion_digest")}
    return next((entry for entry in _sending(record, "followup") if entry["revision"] == 1), None)


def discussion_partial(record):
    return next((report for report in record["reports"] if report["revision"] == 1
                 and report["kind"] == "partial" and not report.get("late")), None)


def discussion_followup_ready(record, target, received):
    partial = discussion_partial(record)
    return (partial is not None and not _discussion_followup(record, target)
            and all(report["kind"] == "partial" for report in _discussion_reports(record))
            and received(partial["transfer_ref"]))


def discussion_report_kinds(record, target, received):
    reports = _discussion_reports(record)
    if not received(target["transfer_ref"]) or any(report["kind"] != "partial" for report in reports):
        return ()
    if not reports:
        return ("partial", "reject") if discussion_parent(record) else ("partial", "final", "reject")
    if not reports[0].get("transfer_ref"):
        return ()
    followup = _discussion_followup(record, target)
    if not followup:
        return ("reject",)
    return ("final", "reject") if received(followup["ref"]) else ()


def discussion_summary(result, remaining, evidence):
    return "결론: %s\n남은 이견: %s\n근거: %s" % (result or "-", remaining or "-", evidence or "-")


# A summary nobody wrote is stored as who and which step, never as a sentence: each reader words it in its own language.
# (An older record's `summary` is the sentence itself and is read as it stands.)
_SUMMARY_PARTS = ("result", "remaining", "evidence")


def _unanswered(endpoint, reason=None):
    """A session without a final answer: what it said instead (a refusal), else the step it did not take."""
    return {"who": _name(endpoint), **({"stage": "final"} if reason is None else {"text": reason})}


def _automatic_summary(result, remaining, evidence):
    return {key: [item for item in items if item] for key, items in zip(_SUMMARY_PARTS, (result, remaining, evidence))}


def discussion_summary_parts(summary, text=None):
    """``{"result", "remaining", "evidence"}`` of an automatic summary in the reader's language; ``"-"``: none."""
    text = text or _ui_text

    def word(item):
        if not isinstance(item, dict):
            return str(item)
        if "who" in item:
            said = item["text"] if "text" in item else text("fleet.session_panel.request_state_" + item["stage"])
            return "[%s] %s" % (item["who"], said)
        return text("fleet.session_panel.discussion_evidence_report", id=item["id"], revision=1, n=item["n"])
    return {key: " · ".join(word(item) for item in summary.get(key) or ()) or "-" for key in _SUMMARY_PARTS}


def discussion_summary_text(summary, text=None):
    """A stored summary as lines: a written one (or an older record's) as it stands, an automatic one worded here."""
    if not isinstance(summary, dict):
        return summary
    text = text or _ui_text
    parts = discussion_summary_parts(summary, text)
    return "\n".join("%s %s" % (text("fleet.session_panel.discussion_" + key), parts[key]) for key in _SUMMARY_PARTS)


def discussion_parent(record):
    anchor = record.get("discussion_parent") or (record["id"] if record.get("discussion_pair") else None)
    return anchor if isinstance(anchor, str) and _ID.fullmatch(anchor) else None


def discussion_lock(record):
    anchor = discussion_parent(record)
    return request_lock("discussion-" + anchor) if anchor else contextlib.nullcontext()


def discussion_records(record, *, known=None):
    """Read the linked records, reusing validated snapshots supplied by a display read."""
    known = known or {}
    anchor = discussion_parent(record)
    root = known.get(anchor) or load(anchor)
    if not root or not (pair := root.get("discussion_pair")):
        return []
    peer = known.get(pair["id"]) or load(pair["id"])
    if (peer and peer.get("discussion_parent") == root["id"] and record["id"] in (root["id"], peer["id"])
            and peer["requester"] == root["requester"] and peer["recipient"] == pair["recipient"]
            and peer.get("discussion_deadline") == root["discussion_deadline"]):
        return [root, peer]
    return [root] if record["id"] == root["id"] else []


def guest_out(record):
    """Whether a discussion's temporary member (12-22) could not answer: it is out, and the discussion goes on with who is left."""
    return bool(record and record.get("guest")) and record["state"] == "rejected"


def discussion_cross_ready(record, received):
    records = discussion_records(record)
    return (len(records) == 2 and "summary" not in records[0]["discussion_pair"]
            and all(guest_out(item) or item["state"] != "cancelled"
                    and not any(e["n"] > 1 for e in _sending(item, "revision") + item["revisions"])
                    and (partial := discussion_partial(item)) and received(partial["transfer_ref"])
                    for item in records))


def _pair_summary(records):
    result, remaining, evidence = [], [], []
    for record in records:
        replies = [r for r in record["reports"] if r["revision"] == 1 and not r["late"]]
        answer = next((r for r in reversed(replies) if r["kind"] != "reject"), {})
        last = replies[-1] if replies else {}
        result.append(answer.get("result"))
        if last.get("kind") != "final":
            remaining.append(_unanswered(record["recipient"], last["result"] if last.get("kind") == "reject" else None))
        remaining.append(answer.get("remaining"))
        evidence.extend({"id": record["id"], "n": r["n"]} for r in replies)
    if len(records) == 1:
        remaining.append(_unanswered(records[0]["discussion_pair"]["recipient"]))
    return _automatic_summary(result, remaining, evidence)


def settle_discussion(record, *, now=None, summary=None, stop=False):
    """Settle both records and close the shared first revision under discussion_lock."""
    now = time.time() if now is None else now
    records = [settle(item["id"], now=now) for item in discussion_records(record)]
    if not records or not all(records):
        raise ValueError("discussion-unknown")
    root = records[0]
    if "summary" in root["discussion_pair"]:
        return records
    if stop or now >= root["discussion_deadline"] or any(_latest_revision(item)[0] > 1 for item in records):
        summary = _pair_summary(records)
    elif summary is not None and (len(records) != 2 or any(item["state"] not in _CLOSED_STATES for item in records)):
        raise ValueError("discussion-incomplete")
    if summary is not None:
        with request_lock(root["id"]):
            root = _load_for_update(root["id"])
            root["discussion_pair"].update(summary=summary, summary_at=now)
            _store(root)
        records[0] = _round_noted(root)
    return records


def _settled_for_update(request_id, *, now=None):
    record = _load_for_update(request_id)
    changed, _ = _settle_locked(record, now=now)
    if changed:
        _store(record)
    return record


def reserve_message(request_id, *, label=None, digest=None, received=None):
    """Reserve the requester's next message: ``(record, reservation)``.

    A label that differs from the newest revision's makes a new revision (number
    fixed here, under the lock); otherwise it is a follow-up of the newest one."""
    with request_lock(request_id):
        record = _settled_for_update(request_id)
        if record["state"] == "preparing":
            raise ValueError("request-incomplete")
        newest, newest_label = _latest_revision(record)
        target = revision_of(record, newest)
        if received and discussion_parent(record) and newest > 1:
            if label is None or label == revision_of(record, 1)["label"]:
                raise ValueError("discussion-closed")
        discussion = discussion_revision(record, newest) and (label is None or label == newest_label)
        fields = {"digest": digest} if record["recipient"].get("server") and digest else {}
        if fields and (entry := _again(record, label, digest)):
            return record, entry
        if discussion:
            previous = _discussion_followup(record, target)
            if previous and digest and previous.get("discussion_digest") == digest:
                return record, dict(previous, reused=True, revision=newest)
        if record["state"] not in _OPEN_STATES:
            raise ValueError("request-closed")
        if label is not None and label != newest_label:
            # Every send has its own reservation and ref, the next number above every
            # applied and reserved revision. An earlier reservation without a seal is
            # never taken over: it is closed as superseded when a newer revision applies.
            top = max([r["n"] for r in record["revisions"]]
                      + [e["n"] for e in _sending(record, "revision")] + [0])
            entry = _reservation(record, "revision", "request", top + 1, top + 1,
                                 label=clean(label, 80), **fields)
        elif discussion:
            if previous:
                raise ValueError("discussion-followup-used")
            if not received or not discussion_followup_ready(record, target, received):
                raise ValueError("discussion-partial-unreceived")
            if discussion_parent(record) and not discussion_cross_ready(record, received):
                raise ValueError("discussion-partial-unreceived")
            entry = _reservation(record, "followup", "followup", newest, 1,
                                 label=newest_label, discussion_digest=digest)
        else:
            serial = (len(target["followups"]) if target else 0) + len(
                [e for e in _sending(record, "followup") if e.get("revision") == newest]) + 1
            entry = _reservation(record, "followup", "followup", newest, serial,
                                 label=newest_label, **fields)
        _store(record)
        return record, entry


def reserve_said(request_id, words, *, digest, at=None):
    """Reserve the person's words for an open discussion (12-22): ``(record, reservation)``. ``at``: when they were said, the same in
    each record of a discussion between three.

    They take no turn: no slot of the answers or the follow-up is used, the state and the deadline stay. The same words with nothing
    said between are the same saying (its ref comes back, ``reused``)."""
    with request_lock(request_id):
        record = _settled_for_update(request_id)
        if (record["state"] not in _OPEN_STATES or not discussion_revision(record, 1) or _latest_revision(record)[0] != 1):
            raise ValueError("request-closed")
        # (words whose command stopped before they were sealed never went: said again, they are sent)
        record["sending"] = [e for e in _sending(record) if not (
            e.get("what") == "said" and e.get("digest") == digest and _sealed(request_id, e) is False)]
        said = [*(record.get("said") or ()), *_sending(record, "said")]
        if said and said[-1].get("digest") == digest and (
                "transfer_ref" not in said[-1] or (record["events"] or [{}])[-1].get("event") == "said"):
            return record, dict(said[-1], reused=True, ref=said[-1].get("transfer_ref") or said[-1]["ref"])
        entry = _reservation(record, "said", _SAID_SEAL, 1, max([item["n"] for item in said] + [0]) + 1,
                             text=clean(words, 200), digest=digest, **({"at": at} if at else {}))
        _store(record)
        return record, entry


def is_said(request_id, ref):
    """Whether the sealed message ``ref`` is the person's words put into this discussion (its seal alone reads as a notice)."""
    with contextlib.suppress(OSError, ValueError):
        record = load(request_id) or {}
        return any(ref in (word.get("transfer_ref"), word.get("ref")) for word in [*(record.get("said") or ()), *_sending(record, "said")])
    return False


class ReportRecipientChanged(ValueError):
    """The reporting session lost the request before a new report was reserved."""

    def __init__(self, recipient):
        super().__init__("recipient-handed-over")
        self.recipient = recipient


def reserve_report(request_id, *, kind, revision, result="", remaining="", artifact="",
                   reporter=None, digest=None, received=None, at=None, ref=None):
    """Reserve one report: ``(record, reservation)``; its number is fixed here. ``at``: when the answer was given, where it was
    not now (a temporary member's, read after its turn ended). ``ref``: the one another registered server fixed for a report
    of its session; one that is here already is that report, whatever became of the answer to it.

    The report belongs to the revision it answers. A report for a revision that is
    no longer current, or for a request already closed, is `late`: once applied it
    is kept on that revision and changes neither the request state nor the newest
    result. A partial report keeps the request open. A discussion has one partial
    and one terminal slot, counting both reserved and sealed reports.
    """
    if kind not in ("partial", "final", "reject"):
        raise ValueError("report-kind-invalid")
    with request_lock(request_id):
        record = _settled_for_update(request_id, now=at)
        if record["state"] == "preparing":
            raise ValueError("request-incomplete")
        for known in [*record["reports"], *_sending(record, "report")] if ref else ():
            if ref in (known.get("transfer_ref"), known.get("ref")):
                role = "late-report" if known.get("late") else "report"
                return record, dict(known, ref=ref, role=role, reused="transfer_ref" in known)
        target = revision_of(record, revision)
        if target is None:
            raise ValueError("revision-unknown")
        discussion = discussion_revision(record, revision)
        if discussion:
            previous = next((report for report in _discussion_reports(record)
                             if (report["kind"] == "partial") == (kind == "partial")), None)
            if previous:
                if digest and previous.get("discussion_digest") == digest:
                    return record, dict(previous, reused=True,
                                        ref=previous.get("transfer_ref") or previous["ref"])
                raise ValueError("discussion-report-used")
            if (record.get("cancel") or {}).get("deadline"):
                raise ValueError("request-closed")
            if not received or kind not in discussion_report_kinds(record, target, received):
                raise ValueError("discussion-report-out-of-turn")
        late = target.get("state") != "current" or record["state"] in _CLOSED_STATES
        number = max([r["n"] for r in record["reports"]] + [e["n"] for e in _sending(record, "report")]
                     + [0]) + 1
        if reporter is not None:
            if not _endpoint(reporter):
                raise ValueError("reporter-not-recipient")
            # This is the admission boundary for a new report. The caller may
            # have observed a different recipient before entering the lock.
            recipient = current_recipient(record)
            if not _same(recipient, reporter):
                raise ReportRecipientChanged(recipient)
        entry = _reservation(record, "report", "late-report" if late else "report", revision, number,
                             kind=kind, result=clean(result, _RESULT_LIMIT),
                             remaining=clean(remaining, 400), artifact=clean(artifact, 300),
                             reporter=_identity(reporter) if reporter is not None else None,
                             late=late, **({"at": at} if at else {}), **({"ref": ref} if ref else {}))
        if discussion:
            entry["discussion_digest"] = digest
        _store(record)
        return record, entry


def cancel(request_id, *, reason=""):
    """Cancel the open work. Every non-superseded revision becomes `cancelled`;
    a revision still reserved is cancelled when it is applied."""
    with request_lock(request_id):
        record = _settled_for_update(request_id)
        if record["state"] not in _OPEN_STATES + ("preparing",):
            raise ValueError("request-closed")
        _cancel_locked(record, reason, time.time())
        _store(record)
    return _round_noted(record)


def _cancel_locked(record, reason, now, *, deadline=False):
    target = current_revision(record)
    cancellation = {"at": now, "reason": clean(reason, 200), "notice_ref": None}
    if deadline:
        cancellation["deadline"] = True
    if discussion_revision(record, target["n"] if target else 1):
        partial = discussion_partial(record) or {}
        cancellation["summary"] = _automatic_summary(
            [partial.get("result")], [partial.get("remaining") or _unanswered(record["recipient"])],
            [{"id": record["id"], "n": partial["n"]}] if partial else [])
    for revision in record["revisions"]:
        if revision.get("state") == "current":
            revision["state"] = "cancelled"
    record["state"] = "cancelled"
    record["cancel"] = cancellation
    _event(record, "cancelled")


def set_cancel_notice(request_id, notice_ref, *, failed="", skipped="", untold=""):
    """``untold``: the ref of the word to another registered server that it did not answer; the
    cancel command run again sends that one (``peer_request_cmd``)."""
    with request_lock(request_id):
        record = _load_for_update(request_id)
        if record.get("cancel") is None:
            return record
        record["cancel"].pop("untold", None)
        if untold:
            record["cancel"]["untold"] = untold
        if notice_ref:
            record["cancel"]["notice_ref"] = notice_ref
            record["cancel"].pop("notice_skipped", None)
        if skipped:
            record["cancel"]["notice_skipped"] = clean(skipped, 120)
        if failed:
            _event(record, "cancel_notice_failed", reason=clean(failed, 120))
        _store(record)
        return record


def note_body_unreadable(request_id, reason):
    """The one thing `show` writes: that the sealed body could not be read."""
    try:
        with request_lock(request_id):
            record = _load_for_update(request_id)
            _event(record, "body_unreadable", reason=clean(reason, 120))
            _store(record)
    except (OSError, ValueError):
        pass


def message_refs(record):
    """Every transfer ref of the requester's messages (revisions, follow-ups, reserved ones)."""
    refs = []
    for revision in record["revisions"]:
        refs.append(revision.get("transfer_ref"))
        refs.extend(revision.get("followups") or ())
    refs.extend(word.get("transfer_ref") for word in record.get("said") or ())
    refs.extend(e.get("ref") for e in _sending(record) if e.get("what") in ("revision", "followup", "said"))
    return [ref for ref in refs if isinstance(ref, str) and ref]


def unconfirmed(record):
    """The reservations of ``record`` whose seal is not there (yet): what is not confirmed."""
    return _sending(record)


# --- reads -----------------------------------------------------------------

def session_requests(harness, sid, *, read_context=None, only=None, closed_within=None):
    """``{"out": [...], "in": [...]}`` for a session, including its confirmed
    predecessors' requests, read from the records (the index only narrows which).

    Every request of the session is in it, however many there are; an interrupted
    confirmation is finished here first (:func:`settle`). A request whose first
    revision has no seal stays listed (state `preparing`, not confirmed).
    The panel can share its lineage observation for the display filters here.
    ``only``: a set of request ids; no other record is read (and it is this
    session's all the same, or left out). ``closed_within``: a request closed longer ago than
    these seconds is left out."""
    with _request_lineage(read_context) as context:
        return _session_requests(harness, sid, context, only, closed_within)


def _session_requests(harness, sid, read_context, only=None, closed_within=None):
    predecessors = _find_predecessors(harness, sid, read_context)
    if read_context is None:
        # One lineage observation answers for every request of this listing.
        from peer_read_context import PeerReadContext
        context = PeerReadContext(compact_lineage=True)
        with context.pinned_lineage():
            return _listed_requests(harness, sid, predecessors, context, only, closed_within)
    return _listed_requests(harness, sid, predecessors, read_context, only, closed_within)


class _LongClosed(tuple):
    """Of a request closed longer ago than a listing shows, only its two sessions."""


def _listed_record(request_id, closed_within, directory):
    """:func:`load`, which a drawing panel does again only when the record's file changed
    (``runtime_observation.KeptReads``); of a request it does not list, it keeps no record."""
    from runtime_observation import current_draw, kept_read

    def read():
        record = load(request_id)
        if closed_within is None or record is None or record["state"] not in _CLOSED_STATES:
            return record
        now, updated = time.time(), record.get("updated") or 0
        if (type(updated) not in (int, float) or now - updated <= closed_within
                or _guest_open(record) or _needs_settlement(record, now)):
            return record
        return _LongClosed((_key(record["requester"]), _key(record["recipient"])))
    if current_draw() is None or directory is None or not _ID.fullmatch(request_id):
        return read()
    return kept_read(("request", request_id, closed_within), [os.path.join(directory, request_id + ".json")], read, also=load)


def _listed_requests(harness, sid, predecessors, read_context, only, closed_within=None):
    keys = {f"{h}:{s}" for h, s in [(harness, sid), *predecessors]}
    me = {"harness": harness, "session_id": sid}
    out, received, followed = [], [], {}
    try:
        directory = str(requests_dir())
    except (OSError, ValueError):
        directory = None

    def followed_to_me(endpoint):
        # One lineage observation answers here, so a session's records ask it once.
        key = _key(endpoint)
        if key not in followed:
            followed[key] = _same(follow(endpoint, read_context=read_context), me)
        return followed[key]
    for request_id, (requester_key, recipient_key) in sorted(_index().items()):
        if requester_key not in keys and recipient_key not in keys or only is not None and request_id not in only:
            continue
        record = _listed_record(request_id, closed_within, directory)
        if isinstance(record, _LongClosed):
            if record == (requester_key, recipient_key):
                continue
            record = load(request_id)       # its index entry is put right below
        if (record is not None and (_guest_open(record) or _needs_settlement(record, time.time()))
                and not _nothing_to_settle(record)):
            record = load_settled(request_id)
        if record is None:
            continue
        actual = [_key(record["requester"]), _key(record["recipient"])]
        if actual != [requester_key, recipient_key]:
            # The record wins over a wrong index entry, which is put right here.
            requester_key, recipient_key = actual
            with contextlib.suppress(OSError, ValueError):
                with request_lock("index"):
                    parties = _index_load()
                    parties[request_id] = actual
                    _index_store(parties)
        if requester_key in keys and followed_to_me(record["requester"]):
            out.append(record)
        if recipient_key in keys and followed_to_me(record["recipient"]):
            received.append(record)
    key = lambda record: (record["state"] not in _OPEN_STATES + ("preparing",),  # noqa: E731
                          -record.get("updated", 0))
    return {"out": sorted(out, key=key), "in": sorted(received, key=key)}


def withdrawn(row):
    """True when a still-undelivered request row belongs to a revision that was
    superseded or cancelled: it must not be sent. Delivered rows are never undone.

    Read only (a carrier calls it under its pending lock): a cancelled request,
    a revision marked superseded or cancelled, or a newer applied revision
    withdraws it. A letter from another registered server was marked when that server said so."""
    if not isinstance(row, dict) or row.get("state") != "pending":
        return False
    if (row.get("from") or {}).get("server"):
        return bool(server_of(row)) and row["request"]["role"] != "cancel" and _letter_over(row)
    for ref in row.get("refs") or ():
        parsed = parse_ref(ref)
        if parsed is None or parsed["role"] not in ("request", "followup", "said"):
            continue
        record = load(parsed["id"])
        if record is None:
            continue
        # (12-22: words a discussion ended before they arrived are not sent after it; its topic's next round carries them)
        if _revision_withdrawn(record, parsed) or (parsed["role"] == "said" and record["state"] in _CLOSED_STATES):
            return True
    return False


def _revision_withdrawn(record, parsed, *, require_parent=False):
    """Check withdrawal against the same snapshot used to verify the seal."""
    if record["state"] == "cancelled":
        return True
    if discussion_revision(record, parsed["revision"]) and _discussion_due(record, time.time()):
        return True
    if parsed["role"] == "followup" and parsed["revision"] == 1 and (anchor := discussion_parent(record)):
        root = record if anchor == record["id"] else load(anchor)
        if require_parent and root is None:
            return True
        if root and "summary" in root.get("discussion_pair", {}):
            return True
    revision = revision_of(record, parsed["revision"])
    if revision is not None and revision.get("state") in ("superseded", "cancelled"):
        return True
    if any(r["n"] > parsed["revision"] for r in record["revisions"]):
        return True
    return False


def _ledger_sent(row):
    """Whether the request ledger sent this row by itself: its re-ask or its closure notice.

    A follow-up someone wrote carries its sealed ``request`` field; the re-ask only the
    follow-up ref. A closure notice is the one its automatically closed record names."""
    if row.get("request") is not None:
        return False
    if any((parse_ref(ref) or {}).get("role") == "followup" for ref in row.get("refs") or ()):
        return True
    named = re.match(r"요청 (rq-[0-9a-f]{6}) ", row.get("text") or "")
    cancel = (load(named[1]) or {}).get("cancel") if named else None
    return (isinstance(cancel, dict) and cancel.get("deadline") is True
            and cancel.get("notice_ref") == row.get("ref"))


def suppress_sender_delay_notice(row, *, overdue=False):
    """Whether this row needs no new "still pending delivery" warning.

    Nobody wrote it (:func:`_ledger_sent`), or the request it carries as the original got an answer (a report on the original does not
    answer a follow-up), or its requester withdrew it. For the ``overdue`` one-hour warning
    only, also a row the recipient's native I/O already took (``queued`` with
    ``handed_over_at``; an ``unverified`` write is not known to have arrived, and a Codex queue
    held behind an interrupted turn still waits): a cancelled delivery still warns about it.
    Reads the request once, without settling it under the caller's pending lock. Suppress only
    a new warning: none of these is a receipt.
    """
    if not row or row.get("state") not in ("pending", "queued", "unverified"):
        return False
    if (overdue and row["state"] == "queued" and type(row.get("handed_over_at")) in (int, float)
            and not codex_queue_hold(row)):
        return True
    if _ledger_sent(row):
        return True
    seal = row.get("request")
    if not valid_seal(seal) or seal["role"] not in ("request", "followup"):
        return False
    number, role = seal["revision"], seal["role"]
    if ref_for(seal["id"], number, role) not in row.get("refs", ()):
        return False
    if server_of(row):
        return _letter_over(row)
    try:
        record = load(seal["id"])
        if not record:
            return False
        revision = revision_of(record, number)
        if not revision:
            return False
        if role == "request":
            if revision.get("transfer_ref") != row["ref"]:
                return False
        else:
            followups = revision.get("followups")
            if not isinstance(followups, list) or row["ref"] not in followups:
                return False
        if role == "request" and any(report.get("revision") == number and report["at"] >= row["created"]
                                     for report in record["reports"]):
            return True  # Answered: the recipient has it.
        if row["state"] != "pending" or record["state"] != "cancelled" or revision.get("state") != "cancelled":
            return False
        cancel = record.get("cancel")
        if not isinstance(cancel, dict) or type(cancel.get("at")) not in (int, float):
            return False
        if "deadline" not in cancel:
            return True  # The requester withdrew this work.
        # Automatic closure must have recorded a separate notice to the requester.
        ref = cancel.get("notice_ref")
        return (cancel["deadline"] is True and isinstance(ref, str) and ref != row["ref"]
                and bool(re.fullmatch(r"[0-9a-f]{32}", ref)))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False  # An unreadable request cannot suppress a warning.


def current_transfer(row):
    """Read-only proof for opening a new request or follow-up delivery.

    The transfer can be visible before confirm applies its reservation. In
    particular a follow-up can still be in sending on an existing revision.
    A missing proof holds the row and is never evidence of cancellation.
    """
    seal, ref = row["request"], row["ref"]
    number, role = seal["revision"], seal["role"]
    if ref_for(seal["id"], number, role) not in row.get("refs", ()):
        return False
    if server_of(row):
        return not _letter_over(row)  # its record is on that server; the sealed letter is the proof here
    record = load(seal["id"])
    if record is None or _revision_withdrawn(record, seal, require_parent=True):
        return False
    # The sender may have sealed a replacement but not confirmed it yet.
    # Only a definitely unsealed reservation leaves the older send eligible.
    # This temporary hold must not make withdrawn() cancel the old duty.
    for entry in _sending(record, "revision"):
        if entry["n"] > number and _sealed(record["id"], entry) is not False:
            return False
    revision = revision_of(record, number)
    if revision is not None:
        if revision.get("state") != "current":
            return False
        if role == "request":
            return revision.get("transfer_ref") == ref
        followups = revision.get("followups")
        if not isinstance(followups, list):
            return False
        if ref in followups:
            return True
    elif role == "followup":
        return False
    kind = "revision" if role == "request" else "followup"
    return any(entry.get("role") == role and entry.get("revision") == number
               and entry.get("ref") == ref for entry in _sending(record, kind))


def ref_for(request_id, revision, role):
    return "peer-request:%s:%d:%s" % (request_id, revision, role)


def parse_ref(ref):
    if not isinstance(ref, str) or not ref.startswith("peer-request:"):
        return None
    parts = ref.split(":")
    if (len(parts) != 4 or not _ID.fullmatch(parts[1]) or not parts[2].isdigit()
            or parts[3] not in (*_ROLES, "said")):
        return None
    return {"id": parts[1], "revision": int(parts[2]), "role": parts[3]}


def request_seal(request_id, revision, role):
    """The `request` field sealed into the transfer record."""
    if role not in _ROLES:
        raise ValueError("request-role-invalid")
    return {"schema": REF_SCHEMA, "id": request_id, "revision": int(revision), "role": role}


def valid_seal(seal):
    return (isinstance(seal, dict) and seal.get("schema") == REF_SCHEMA
            and isinstance(seal.get("id"), str) and bool(_ID.fullmatch(seal["id"]))
            and type(seal.get("revision")) is int and seal.get("role") in _ROLES
            and set(seal) == {"schema", "id", "revision", "role"})


def delivery_ref_refs(row):
    """Every request ref a pending row names."""
    return [p for p in (parse_ref(r) for r in row.get("refs") or ()) if p]


def message_kind(text="", transfer=None):
    """``(kind, read_only)``: the sealed request role first, then the first line.

    One answer for the ledger kind, the Codex follow-through pass and the Claude
    record hook. A sealed handoff transfer is a handoff whatever its card's first
    line says. Ordinary messages stay steer."""
    seal = (transfer or {}).get("request") if isinstance(transfer, dict) else None
    if valid_seal(seal):
        return _ROLE_KIND[seal["role"]]
    if isinstance(transfer, dict) and transfer.get("handoff") is not None:
        return "handoff", False
    first = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    for prefix, answer in _PREFIX_KIND:
        if first.startswith(prefix):
            return answer
    return "steer", False


# --- retention --------------------------------------------------------------

def prune(now=None, *, examine=64):
    """Remove records closed for more than the retention period. An open request, or
    one not yet confirmed (`preparing`), is never removed for its age: it stays until it
    is cancelled. Returns the removed ids.
    A removed record leaves the index by itself (the index follows the files)."""
    now = time.time() if now is None else now
    with contextlib.suppress(OSError, ValueError):
        _prune_there()
    try:
        directory = requests_dir()
        names = sorted(name for name in os.listdir(directory)
                       if name.endswith(".json") and _ID.fullmatch(name[:-5]))
    except (OSError, ValueError):
        return []
    removed = []
    for name in names[:examine]:
        request_id = name[:-5]
        record = load(request_id)
        if record is None:
            continue
        stamp = record.get("updated") or record.get("created") or now
        if record["state"] not in _CLOSED_STATES or now - stamp < RETENTION_SECONDS:
            continue
        with contextlib.suppress(OSError, ValueError):
            with request_lock(request_id):
                current = load(request_id)
                if (current is None or current["state"] not in _CLOSED_STATES
                        or now - (current.get("updated") or stamp) < RETENTION_SECONDS):
                    continue
                _record_path(request_id).unlink()
                removed.append(request_id)
    return removed


# One clock for open and partial requests, including those whose recipient retired.
REASK_AFTER_SECONDS = 3 * 86400
EXPIRE_AFTER_REASK_SECONDS = 2 * 86400


def _peer_message_module():
    """Load the hyphen-named courier the same way the harness does."""
    import importlib.util
    path = Path(__file__).resolve().parent / "peer-message.py"
    existing = sys.modules.get("peer_message")
    if existing is not None and Path(getattr(existing, "__file__", "")).resolve() == path.resolve():
        return existing
    spec = importlib.util.spec_from_file_location("peer_message", str(path))
    if spec is None or spec.loader is None:
        raise ImportError("peer-message-unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _age_send(body, sender, recipient, refs=()):
    """Send one plain peer message through the existing courier; return its ref or ""."""
    peer_message = _peer_message_module()
    import peer_obligations
    _text, ref = peer_message.prepare_peer_message(
        body, sender, recipient, defer=True, refs=list(refs))
    row = peer_message._read_pending(ref)
    if row is not None:
        identity = {"server": row.get("server") or "default",
                    "pane": (recipient or {}).get("pane_id") or "",
                    "harness": (recipient or {}).get("harness") or "",
                    "session_id": (recipient or {}).get("session_id") or ""}
        target = ("%s:%s" % (identity["harness"], identity["session_id"])
                  if identity["session_id"] else str(recipient.get("name") or ""))
        peer_obligations.ObligationStore().create(
            "message-" + ref, "message", identity,
            {"ref": ref, "body_digest": row.get("body_sha256"), "target": target,
             "from": row.get("from") or {}, "to": row.get("to") or {},
             "refs": list(row.get("refs") or [])})
        with contextlib.suppress(OSError, ValueError):
            peer_obligations.ensure_normal_runner()
    return ref


def _notice_sender(record):
    """Who an expiry notice comes from: the recipient session, or, for a window request no session
    received, the window itself (an address with no session id, as its delay notice names it)."""
    recipient = record["recipient"]
    if unbound(record):
        return {"harness": recipient["harness"], "session_id": None, "name": recipient.get("name") or None}
    if recipient.get("server"):
        tag = (recipient.get("name") or "").partition("@")[0]
        return {"harness": recipient["harness"], "session_id": recipient["session_id"], "name": None,
                "server": recipient["server"], "tag": tag if re.fullmatch(r"[0-9a-f]{2}", tag) else ""}
    return recipient


def send_notice(body, sender, recipient, refs=()):
    """One plain notice through the existing courier (its own message duty); its ref or ""."""
    return _age_send(body, sender, recipient, refs)


def _age_notice(record, reason, *, word="만료"):
    request_id = record["id"]
    sender = current_requester(record)
    from peer_request_cmd import _recipient_ended
    if _recipient_ended(sender):
        set_cancel_notice(request_id, "", skipped="no-receiver")
        return
    body = "요청 %s %s: %s (%s)" % (request_id, word, clean(record.get("title"), _TITLE_LIMIT), reason)
    try:
        ref = _age_send(body, _notice_sender(record), sender)
    except (OSError, ValueError):
        ref = ""
    if ref:
        set_cancel_notice(request_id, ref)
    else:
        set_cancel_notice(request_id, "", failed="send-failed")


def _age_pass(record, now):
    """Settle sealed replies before claiming a reminder or cancelling under the same lock.

    A window request no session has received yet ages on the same clock: there is no session
    to remind, so its reminder is only claimed, and it expires as any other with its requester told."""
    if record is None or record["state"] not in _OPEN_STATES:
        return None
    request_id = record["id"]
    with request_lock(request_id):
        fresh = _settled_for_update(request_id)
        if fresh["state"] not in _OPEN_STATES:
            return None
        # A missing seal is an unconfirmed reservation. An unreadable or just
        # published one still needs settlement before the clock may act.
        # (A letter another server never confirmed waits for its command to be run again, not for a seal.)
        if any(not entry.get("server") and _sealed(request_id, entry) is not False for entry in _sending(fresh)):
            return None
        reports, revisions = len(fresh["reports"]), len(fresh["revisions"])
        reask = fresh.get("reask") if isinstance(fresh.get("reask"), dict) else None
        waiting = reask and (reports, revisions) == (reask["reports"], reask["revisions"])
        if waiting:
            if (now - float(reask.get("at") or now) < EXPIRE_AFTER_REASK_SECONDS
                    or fresh["updated"] != record["updated"]):
                return None
            reason = UNRECEIVED_EXPIRY if unbound(fresh) else "만료: 되묻기 뒤에도 답 없음"
            _cancel_locked(fresh, reason, now, deadline=True)
        else:
            updated = float(fresh.get("updated") or fresh.get("created") or now)
            if now - updated < REASK_AFTER_SECONDS:
                if reask:
                    # Clearing a reminder is not activity. Keep the reply's timestamp.
                    del fresh["reask"]
                    _atomic_write(_record_path(request_id), fresh)
                return None
            claim = {"at": now, "reports": reports, "revisions": revisions}
            fresh["reask"] = claim
            _event(fresh, "reasked")
        _store(fresh)
    if waiting:
        _age_notice(fresh, reason)
        if fresh["recipient"].get("server"):
            import peer_servers
            peer_servers.take_back_later(_peer_message_module(), fresh, message_refs(fresh))
        return "expired"
    record = fresh
    if unbound(record):
        return None  # no session received it: nothing to remind; the clock runs on to its expiry
    revision = current_revision(record)
    line = render_line(record, "followup", revision=revision["n"] if revision else 1)
    body = line + "\n\n3일 동안 답이 없어 한 번 되묻습니다. 계속 진행해 주세요."
    refs = [ref_for(record["id"], revision["n"], "followup")] if revision else []
    try:
        if record["recipient"].get("server"):
            import peer_servers
            ref = peer_servers.send_later(_peer_message_module(), current_requester(record), record["recipient"], body, refs)
        else:
            ref = _age_send(body, current_requester(record), current_recipient(record), refs)
    except (OSError, ValueError):
        ref = ""
    if ref:
        with request_lock(record["id"]):
            fresh = _load_for_update(record["id"])
            if fresh.get("reask") == claim:
                fresh["reask"]["ref"] = ref
                _store(fresh)
    return "reasked"


def maintain(now=None):
    """Settle confirmations and discussion deadlines, age open requests, then prune."""
    now = time.time() if now is None else now
    settled = 0
    reasked = 0
    expired = 0
    for request_id in sorted(_record_ids()):
        record = load(request_id)
        if record is not None and (_guest_open(record) or _needs_settlement(record, now)):
            after = settle(request_id, now=now)
            if after is not None and (len(_sending(after)) < len(_sending(record))
                                      or after["state"] != record["state"]):
                settled += 1
            record = after or record
        else:
            record = _round_noted(record)
        if (pair := (record or {}).get("discussion_pair")) and "summary" not in pair:
            with contextlib.suppress(OSError, ValueError), discussion_lock(record):
                records = settle_discussion(record, now=now)
                record = next((item for item in records if item["id"] == request_id), record)
        with contextlib.suppress(OSError, ValueError, KeyError):
            outcome = _age_pass(record, now)
            if outcome == "reasked":
                reasked += 1
                record = load(request_id) or record
            elif outcome == "expired":
                expired += 1
                record = load(request_id) or record
    return {"settled": settled, "pruned": len(prune(now)), "reasked": reasked, "expired": expired}


def recipient_load(harness, sid):
    """One send-time load token for the recipient: ``load="open N · live"``.

    Open/partial requests addressed to this session (including inherited
    ones) plus the same native-lifetime word the other send paths use. Any
    read failure, an unknown lifetime, or a sid-less pane target yields ""
    -- the send line simply carries no token (DESIGN-SESSION-LOAD-AWARE-1214).
    """
    if not harness or not sid or sid == UNBOUND:
        return ""
    try:
        from peer_steward_native import native_lifetime
        life = native_lifetime(harness, sid)
        if life not in ("live", "ended"):
            return ""
        received = session_requests(harness, sid)["in"]
        open_n = sum(1 for record in received if record.get("state") in _OPEN_STATES)
    except Exception:  # noqa: BLE001 - a display token never costs the send
        return ""
    return 'load="open %d · %s"' % (open_n, life)


def load_any(request_id):
    """Same as :func:`load` (kept for retention readers)."""
    return load(request_id)


# --- rendering ---------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def clean(text, limit):
    """Single-line display text: no control characters, `│` becomes `|`, cut at ``limit``."""
    value = _CONTROL.sub(" ", str(text or "")).replace("│", "|").strip()
    return value if len(value) <= limit else value[:max(0, limit - 1)].rstrip() + "…"


def elapsed_text(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return "%ds" % seconds
    if seconds < 90 * 60:
        return "%dm" % round(seconds / 60)
    if seconds < 48 * 3600:
        return "%dh" % round(seconds / 3600)
    return "%dd" % round(seconds / 86400)


def _name(endpoint):
    return endpoint.get("name") or endpoint["session_id"][:8]


def render_line(record, role, *, revision=None, label="", report=None, body_lines=0, words=""):
    """The one line a conversation window gets. The sealed body is not in it."""
    request_id = record["id"]
    title = clean(record.get("title"), _TITLE_LIMIT)
    requester, recipient = _name(record["requester"]), _name(record["recipient"])
    if role in ("request", "followup"):
        parts = ["[요청 %s] [%s] → [%s]" % (request_id, requester, recipient), title]
        # 12-16: a discussion says so, with its deadline (the head stays `[요청 `: the kind is read from it).
        if discussion_revision(record, revision or 1):
            with contextlib.suppress(OverflowError, OSError, ValueError):
                parts.append("토론 · 마감 %s" % time.strftime("%H:%M", time.localtime(record["discussion_deadline"])))
        if revision and (label or revision > 1):
            parts.append(("판 %d %s" % (revision, clean(label, 80))).strip())
        if role == "followup":
            parts.append("추가 확인")
        if body_lines:
            parts.append("본문 %d줄" % body_lines)
        parts.append("열기: %s %s" % (SHOW_COMMAND, request_id))
        return " │ ".join(part for part in parts if part)
    if role in ("report", "late-report"):
        late = ""
        if report and report.get("late"):
            rev = revision_of(record, report["revision"])
            late = " 판 %d(%s)" % (report["revision"], "대체됨" if rev and rev.get("state") == "superseded"
                                    else "취소됨" if rev and rev.get("state") == "cancelled" else "닫힘")
        kind = (report or {}).get("kind")
        label = {"partial": "일부", "final": "최종", "reject": "거절"}.get(kind, "")
        parts = ["[요청 답 %s%s] [%s]" % (request_id, late, recipient), title,
                 ("늦은 답 " if late else "") + label]
        if report:
            if report.get("result"):
                parts.append(report["result"])
            parts.append(elapsed_text(report.get("elapsed") or 0))
            parts.append("본문: %s %s --report %d" % (SHOW_COMMAND, request_id, report["n"]))
        return " │ ".join(part for part in parts if part)
    if role == "said":
        return " │ ".join(["[요청 말씀 %s] [%s] → [%s]" % (request_id, requester, recipient), title,
                          "사용자 말씀 「%s」" % clean(words, 200), "열기: %s %s" % (SHOW_COMMAND, request_id)])
    if role == "cancel":
        parts = ["[요청 취소 %s] [%s]" % (request_id, requester), title]
        reason = (record.get("cancel") or {}).get("reason")
        if reason:
            parts.append("이유 " + reason)
        return " │ ".join(parts)
    raise ValueError("request-role-invalid")


# What a held row waits for, in the person's words: the receiving host's `hold` (session_shell._hold)
# and a window outside the shell. The last two are the words a sent answer uses (session_block).
_HOLD_WORDS = {"awaiting-native-callback": ("peer.delivery.hold_awaiting_native_callback",),
               "busy": ("peer.delivery.hold_busy",), "form": ("peer.delivery.hold_form",),
               "draft": ("peer.delivery.hold_draft",), "paste": ("peer.delivery.hold_paste",),
               "input-unknown": ("peer.delivery.hold_input_unknown",),
               "unsettled": ("peer.delivery.hold_unsettled",), "screen-large": ("peer.delivery.hold_screen_large",),
               "old-shell-large": ("peer.delivery.hold_old_shell_large",),
               "unobserved": ("peer.delivery.hold_unobserved",),
               "old-shell": ("session_shell.upgrade_pending", "fleet.session_block.wait_old_shell"),
               "no-shell": ("fleet.session_block.wait_no_shell",)}
_CODEX_HOLD_WORDS = {"draft": _HOLD_WORDS["draft"], "form": _HOLD_WORDS["form"],
                     "screen-unknown": ("peer.delivery.hold_screen_unknown",),
                     "user-queue": ("peer.delivery.hold_user_queue",),
                     "start-refused": ("peer.delivery.hold_start_refused",)}


def codex_queue_hold(row):
    """The reason a queued Codex message is still waiting after an interrupted turn."""
    if not row or row.get("state") != "queued":
        return ""
    target = row.get("bound_to") or row.get("to") or {}
    prefix = "native-queue-held-interrupted:"
    receipt = str(row.get("receipt") or "")
    if target.get("harness") == "codex" and receipt.startswith(prefix):
        return receipt[len(prefix):] or "screen-unknown"
    return ""


def _ui_text(key, /, **fields):
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleet.config import ui_text
    return ui_text(key, **fields)


def hold_words(row, text=None):
    """Why delivery still waits, in words; "" when nothing is known.

    ``text`` is the caller's own ``ui_text`` (the panel and Fleet pass theirs, so the words and the language are one
    reading); without it the catalog is read here, as `peer-steward show` does."""
    row = row or {}
    if reason := codex_queue_hold(row):
        keys = _CODEX_HOLD_WORDS.get(reason, _CODEX_HOLD_WORDS["screen-unknown"])
    elif row.get("state") == "pending":
        keys = _HOLD_WORDS.get(str((row.get("held") or {}).get("reason") or ""), ())
    else:
        return ""
    return " · ".join((text or _ui_text)(key) for key in keys)


def delivery_word(row):
    """The delivery column from the pending row: awaiting delivery (and why) / sent / delivered / seen."""
    state = (row or {}).get("state")
    key = {"pending": "peer.delivery.waiting", "unverified": "peer.delivery.sent",
           "queued": "peer.delivery.queued", "received": "peer.delivery.seen"}.get(state)
    if codex_queue_hold(row):
        key = "peer.delivery.waiting"
    if key is None:
        return ""
    return " · ".join(part for part in (_ui_text(key), hold_words(row)) if part)


def _delivery_there(record, revision):
    """The delivery column of a letter whose row is on another server: held there, or seen (it was answered)."""
    server = record["recipient"].get("server")
    if not server:
        return ""
    if any(report["revision"] == revision["n"] for report in record["reports"]):
        return _ui_text("peer.delivery.seen")
    return _ui_text("peer.delivery.there", server=server)


def describe(record, *, rows=None, now=None):
    """Plain summary lines for `show`; ``rows`` maps a transfer ref to its pending row."""
    now = time.time() if now is None else now
    rows = rows or {}
    lines = ["request=%s state=%s title=%s" % (record["id"], record["state"], record.get("title", ""))]
    lines.append("from=%s to=%s" % (_name(record["requester"]), _name(record["recipient"])))
    for revision in record["revisions"]:
        line = "revision=%d state=%s label=%s delivery=%s" % (
            revision["n"], revision["state"], revision.get("label", ""),
            delivery_word(rows.get(revision["transfer_ref"])) or _delivery_there(record, revision) or "-")
        if revision.get("unsealed") and (record["recipient"].get("server") or _sealed(record["id"], {
                "ref": revision["transfer_ref"], "revision": revision["n"], "role": "request"}) is not True):
            line += " unconfirmed reason=no-seal"  # closed as superseded; nothing was ever sent
        lines.append(line)
    for report in record["reports"]:
        lines.append("report=%d kind=%s revision=%d late=%s elapsed=%s result=%s remaining=%s" % (
            report["n"], report["kind"], report["revision"], str(report["late"]).lower(),
            elapsed_text(report.get("elapsed") or 0), report.get("result", ""), report.get("remaining", "")))
    for word in record.get("said") or ():
        lines.append("said=%d at=%s delivery=%s" % (word["n"], time.strftime("%H:%M", time.localtime(word["at"])),
                                                    delivery_word(rows.get(word["transfer_ref"])) or "-"))
    if record.get("cancel"):
        lines.append("cancelled reason=%s%s" % (record["cancel"].get("reason", ""),
                                                 " notice=no-receiver" if record["cancel"].get("notice_skipped") else ""))
        if record["cancel"].get("summary"):
            lines.extend(discussion_summary_text(record["cancel"]["summary"]).splitlines())
    for entry in _sending(record):
        # Reserved, and its sealed message is not there: not confirmed, never dropped.
        what = {"revision": "revision=%d" % entry["n"],
                "followup": "followup revision=%d" % entry["revision"], "said": "said=%d" % entry["n"],
                "report": "report=%d kind=%s revision=%d" % (entry["n"], entry.get("kind"),
                                                            entry["revision"])}.get(entry.get("what"))
        if what:
            lines.append("%s state=unconfirmed reason=no-seal" % what)
    lines.append("updated=%s ago" % elapsed_text(now - record.get("updated", now)))
    return lines
