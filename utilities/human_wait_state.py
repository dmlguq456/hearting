"""Private S4 question sources and the shared exact selected-response boundary."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import threading
import fcntl
import math
import uuid
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime
import ipaddress
import socket
from decimal import Decimal, InvalidOperation
import urllib.error
import urllib.parse
import urllib.request
try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test
except ImportError:  # a partial tree without it (e.g. a fixture release): no record
    def end_with_test(child):
        return child


_MARKER = re.compile(r"^\s*\[(?:답변 필요|결정 필요)\]\s*(.*)$")
_MAX_QUESTION = 160
_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:@/+\-=]{1,256}$")
_SAFE_ROUTE_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_CACHE_MAX_BYTES = 2 * 1024 * 1024
# A route record's values for the first screen of its page (the leg band and the head's first words, `live._panel_route_record`):
# the first to go where the route details would outweigh their share of the cache.
_PANEL_PICTURE_KEYS = frozenset({"bands", "head_repo", "session_tag"})
_DISPLAY_TTL = 180.0
_REQUEST_TTL = 60.0
# While a display wants routes the producer starts its next pass early on a change instead of
# waiting out the 30 second cadence (a fallback that always remains; a wake never removes a pass,
# it only shortens the sleep before one). Local sources wake it by kernel notification
# (tools.fleet.native_events: the registry, a worker's stream, an S4 signal, an S1 state file, a
# process ending). A file on a network mount raises no notification for another host's write, so
# the registry and the route files are stat'ed every _REGISTRY_WAKE_SECONDS. A wake starts the pass
# no sooner than _REGISTRY_MIN_GAP after the previous one ended, and never sooner than that pass
# took, so busy sources cost at most half of one core.
# A working worker writes a line into its stream every second or two, all the while it works, so for a
# stream alone the pass rests longer: _STREAM_REST times what the last one took, up to _STREAM_GAP seconds.
# Anything else that changes in that time still starts the pass at once.
_REGISTRY_WAKE_SECONDS = 1.0
_REGISTRY_MIN_GAP = 0.5
_STREAM_REST = 7
_STREAM_GAP = 10.0
_ROUTE_DEMAND_LIMIT = 64
_ROUTE_DEMAND_MAX_BYTES = 32 * 1024
_ROUTE_DEMAND_TTL = 600.0
_SELECTED_DRAFT_MAX = 4096
_SELECTED_RESPONSE_MAX = 256
# Exact waits whose completion already took them out of the published views. A row leaves
# once a collection that started after it is published; the bound only guards a clock
# that went back.
_SETTLED_WAITS_MAX = 256
_SELECTED_STATES = frozenset(("open", "submitted", "received", "applied",
                              "cancelled", "expired", "unknown"))
_SELECTED_ENTRY_KEYS = frozenset(("identity", "selected_id", "draft", "state", "action_id",
                                  "response", "result", "updated_at", "message_binding",
                                  "source_terminal", "transport_settled", "answer_attachment"))
# The one age rule for every answer-wait source (S1-S4): a wait this old folds out of
# the current count. Age never removes a wait; only evidence does (answered, route
# closed, replaced by a later attempt, native request ended). User decision
# 2026-10-26: elapsed time never answers or closes an unanswered question.
OLDER_AFTER = 72 * 3600
OWNER_STATES = ("live", "successor", "none", "unknown")
# Why a window may not take a closed window's question on: the asking one is open, or its end cannot be told now.
ASKER_OPEN, ASKER_UNVERIFIED = "question-asker-open", "question-asker-unverified"
# No record of its answer could be made for the window that took it on: nothing went, and the question stands again.
ANSWER_NOT_MADE = "answer-not-made"
# Why Fleet or a plain shell does not answer a closed window's question: neither is a window that could take it.
ASKER_CLOSED = "question-asker-closed"


def ui_translator():
    """The shared UI-text catalog (English by default, Korean when declared).

    A notification never fails over its words: without a readable catalog it names the key.
    """
    try:
        import importlib.util
        path = Path(__file__).resolve().parents[1] / "tools" / "i18n" / "ui_text.py"
        spec = importlib.util.spec_from_file_location("ui_text", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.translator()
    except Exception:  # noqa: BLE001 -- a missing or broken catalog must not stop a reminder
        return lambda message, /, **fields: message.rsplit(".", 1)[-1].replace("_", " ")


def wait_fold(since, now, *, owner_state=None):
    """Why a wait is not current: ``"ownerless"``, ``"older"``, or ``None`` (current).

    ``ownerless`` needs a proven owner exit with no lineage successor; an unobserved
    owner stays ``unknown`` and current. An unreadable timestamp is not old."""
    if owner_state == "none":
        return "ownerless"
    try:
        age = float(now) - float(since)
    except (TypeError, ValueError, OverflowError):
        return None
    return "older" if math.isfinite(age) and age >= OLDER_AFTER else None


def open_to_every_window(item, now):
    """Whether this published wait stands on every open window's panel (12-29, the person: "열려 있는 모든 창에 보이고,
    답을 고른 창이 받기"): a registered question whose asking window is proved closed with nobody its seat went on to
    (``ownerless``), until it is as old as any wait that folds."""
    return (item.get("source") == "S4" and item.get("kind") == "message" and item.get("fold") == "ownerless"
            and wait_fold(item.get("since"), now) is None)


def person_wait(item):
    """Whether this wait is a person's to answer: every wait but a blocked owner (S3) and one
    whose answer the person already sent.

    A blocked owner takes its correction from its parent agent
    (``owner-correction-native-parent-context-required``), not from a person. Every other wait
    holds its session until a person answers it, wherever the answer is given (the panel, a
    Claude native request in its own window, a marker question in that session's input), so
    every surface counts it (11-14). Once the person's answer is recorded and on its way
    (``answer: sent``, from the existing answer record) it has left the person's hands: no
    surface counts it while it travels, and a failed delivery counts it again.
    """
    return (isinstance(item, dict) and str(item.get("source") or "") != "S3"
            and item.get("answer") != "sent")


def wait_counts(items):
    """The single count every surface shows: current, folded (older), and ownerless.

    Every wait a person must answer counts, wherever it is answered (``person_wait``); a
    blocked owner, its parent agent's to answer, stays listed and uncounted.
    """
    current = folded = ownerless = 0
    for item in items:
        if not person_wait(item):
            continue
        if item.get("stale") in (True, "older"):
            folded += 1
            ownerless += item.get("fold") == "ownerless"
        else:
            current += 1
    return {"total": current, "older": folded, "ownerless": ownerless}


# The answer record's states while the person's answer travels to its session (rule 5, 11-14).
_ANSWER_IN_TRANSIT = frozenset(("submitted", "received"))


def _answers_in_transit(selected, observed_at=None):
    """Wait ids whose person's answer is recorded and on its way: the existing answer record
    (``selected_responses``) holds its action in ``submitted`` or ``received`` and its source
    has not ended. A failed delivery leaves these states (``unknown``, ``expired``, ...).

    An applied action (a human gate, a native request answered from the panel or Fleet) keeps
    its mark until a collection observed after it is published (review 1633, follow-up 1):
    the wait leaves no count before that collection drops it; what that collection still
    lists is current again. A message question's completion ends its source, so it is gone."""
    def marked(entry):
        if entry.get("state") in _ANSWER_IN_TRANSIT:
            return True
        return entry.get("state") == "applied" and (
            observed_at is None or entry.get("updated_at", 0) >= observed_at)
    return {entry["selected_id"] for entry in (selected or {}).values()
            if isinstance(entry, dict) and isinstance(entry.get("selected_id"), str)
            and entry.get("action_id") and not entry.get("source_terminal") and marked(entry)}


def _entry_taker(entry):
    """``(harness, session id)`` of the window that took a closed window's question on by answering it
    (``_submit_message``), or None. It is kept inside the claimed answer, so whoever claims first is the one, an answer
    given back leaves nobody, and an earlier release still reads the record."""
    response = entry.get("response") if isinstance(entry, dict) and entry.get("action_id") else None
    taker = response.get("taker") if isinstance(response, dict) else None
    if (not isinstance(taker, dict) or taker.get("harness") not in {"claude", "codex", "opencode"}
            or not _safe_native_ref(taker.get("session_id"))):
        return None
    return taker["harness"], taker["session_id"]


def _mark_answers(projection, sent, *, private=True):
    """Mark the published waits whose answer is on its way and recount (rule 5, 11-14).

    A marked wait stays listed (Fleet shows it as sent, the panel as one dim line), leaves
    every count and this session's wait index; nothing else in the projection changes. The private
    view also names the window that took a closed window's question on (``taker``): its panel shows the line.
    """
    items = [row for row in projection.get("items") or () if isinstance(row, dict)]
    takers = {entry.get("selected_id"): taker for entry in (projection.get("selected_responses") or {}).values()
              if (taker := _entry_taker(entry))} if private else {}
    for row in items:
        row.pop("taker", None)
        if row.get("id") in sent:
            row["answer"] = "sent"
            if row["id"] in takers:
                row["taker"] = dict(zip(("harness", "session_id"), takers[row["id"]]))
        else:
            row.pop("answer", None)
    counts = wait_counts(items)
    projection.update(total=counts["total"], older=counts["older"], ownerless=counts["ownerless"])
    if private:
        projection["stale_total"] = counts["older"]
        by_session = {}
        for row in items:
            owner = row.get("owner") or {}
            if owner.get("harness") and owner.get("session_id") and not row.get("stale") and person_wait(row):
                by_session.setdefault(str(owner["harness"]) + "\0" + str(owner["session_id"]), []).append(
                    str(row.get("id") or ""))
        projection["by_session"] = by_session
    return projection


def _republish_answer_marks(projection):
    """After the answer record changed: the private projection (written by the caller) and
    the Fleet view say the same at once. Best effort; the next collection writes the same."""
    sent = _answers_in_transit(projection.get("selected_responses"), projection.get("observed_at"))
    _mark_answers(projection, sent)
    try:
        fleet = _read_fleet_file()
        if fleet is not None:
            before = [row.get("answer") for row in fleet["items"] if isinstance(row, dict)]
            _mark_answers(fleet, sent, private=False)
            if before != [row.get("answer") for row in fleet["items"] if isinstance(row, dict)]:
                _write(_fleet_cache_path(), fleet)
    except (OSError, ValueError, TypeError):
        pass
    return projection


def state_root() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(xdg) / "hearting" / "human-waits"


# Set only inside the detached producer: the root it was started for.
_producer_root = None


def _make_private_dir(path: Path) -> None:
    """Create ``path`` (and parents), except that a producer whose own state root has
    since been removed stops instead of recreating it: the root's owner deleted it."""
    if _producer_root is not None and not _producer_root.is_dir():
        raise FileNotFoundError("answer-wait state root is gone")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def _chmod_private(path, mode: int = 0o700, meta=None) -> None:
    """``chmod`` only when the mode differs.

    The producer watches this directory by kernel notification; a ``chmod`` raises an
    attribute event on it even when the mode is already right, so every cache write or
    display demand would wake the producer for its own bookkeeping.
    """
    try:
        current = stat.S_IMODE((meta if meta is not None else os.lstat(path)).st_mode)
    except OSError:
        current = None
    if current != mode:
        os.chmod(path, mode)


def _path(seat_key: str) -> Path:
    digest = hashlib.sha256(str(seat_key).encode("utf-8")).hexdigest()
    return state_root() / (digest + ".json")


def _session_signal_path(value):
    identity = [value.get("harness"), value.get("session_id"), value["seat_key"]]
    return _path("S4-session:" + json.dumps(identity, ensure_ascii=False, separators=(",", ":")))


# A record's `origin`: its session only wrote this question in a reply (``reply_question``). It is the
# session's question like any other until the person speaks there or the session registers the matter itself.
REPLY_ORIGIN = "reply"
_QUESTIONS_SUFFIX = ".questions.json"
_TERMINAL_QUESTIONS_KEPT = 32


class _QuestionPath(type(Path())):
    """A session's message-question file, addressed at one question id.

    ``_read`` of it is that one row, so ``_read(_signal_path(value))`` reads a message
    question by its id wherever it lives (an earlier release's slot or the session's file)."""
    question_id = None


def _questions_path(harness, session_id, item_id=None):
    """One file per harness and session id holds its message questions: ``{id: S4 record}``."""
    raw = json.dumps([harness, session_id], ensure_ascii=False, separators=(",", ":"))
    path = _QuestionPath(state_root() / (hashlib.sha256(("S4-questions:" + raw).encode("utf-8"))
                                         .hexdigest() + _QUESTIONS_SUFFIX))
    path.question_id = item_id
    return path


def _question_row_ok(item_id, row, owner):
    """A row every reader can use: its id, owner, seat, prompt, time, state, and the one question
    its detail holds (what lookup, registration and the panel read)."""
    detail = row.get("detail") if isinstance(row, dict) else None
    first = detail.get("questions") if isinstance(detail, dict) else None
    first = first[0] if isinstance(first, list) and first else None
    return bool(isinstance(row, dict) and row.get("schema_version") == 1 and row.get("source") == "S4"
                and row.get("mode") == "message" and row.get("id") == item_id
                and isinstance(row.get("question"), str) and row.get("seat_key")
                and isinstance(row.get("since"), (int, float))
                and type(row.get("sequence")) is int and row["sequence"] >= 0
                and isinstance(row.get("lifecycle"), str)
                and isinstance(first, dict) and isinstance(first.get("question"), str)
                and isinstance(first.get("choices"), list)
                and (row.get("harness"), row.get("session_id")) == owner)


class PanelQuestionReads:
    """Share observations within one panel draw or answer-wait pass. Callers treat loaded values as read-only."""

    def __init__(self, lineage):
        self.lineage = lineage
        self._files = {}

    def read(self, loader, path):
        key = (loader, path)
        if key not in self._files:
            self._files[key] = self._kept(loader, path)
        return self._files[key]

    @staticmethod
    def _kept(loader, path):
        """The last draw's value while this file (and who may open its folder) is the same."""
        from runtime_observation import kept_read, path_generation
        try:
            folder = path_generation(path.parent)
        except OSError:
            return loader(path)
        # (the folder's own times move with every lock file in it: only which folder it is counts)
        return kept_read(("question-file", loader, path), [os.fspath(path)], lambda: loader(path),
                         also=folder and (*folder[:2], *folder[5:]))


def _display_read(loader, path, display_reads):
    return loader(path) if display_reads is None else display_reads.read(loader, path)


def _read_questions_file(path):
    """The file's questions by id: ``{}`` when it is absent, ``None`` when it is present but
    cannot be read whole (its questions are then unknown, never "none"), including a file whose
    harness and session id are not those of its own address."""
    try:
        meta = os.lstat(path)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        value = (json.loads(path.read_text(encoding="utf-8"))
                 if stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                 and not stat.S_IMODE(meta.st_mode) & 0o077 else None)
        rows = value.get("questions") if (isinstance(value, dict) and value.get("schema_version") == 1
                                          and value.get("source") == "S4-questions") else None
        owner = (value.get("harness"), value.get("session_id")) if isinstance(rows, dict) else None
        if (owner is None or Path(path).name != _questions_path(*owner).name
                or not all(_question_row_ok(item_id, row, owner) for item_id, row in rows.items())):
            return None
        return rows
    except (OSError, ValueError, TypeError):
        return None


_QUESTIONS_OWNER_PREFIX = re.compile(
    rb'^\s*\{\s*"schema_version"\s*:\s*1\s*,\s*"source"\s*:\s*"S4-questions"\s*,'
    rb'\s*"harness"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"session_id"\s*:\s*"((?:[^"\\]|\\.)*)"')
_QUESTIONS_OWNER_PREFIX_BYTES = 64 * 1024


def _questions_file_owner(path, size):
    """The ``(harness, session_id)`` a questions file claims, or None when it cannot be told.

    The writer emits both fields at the head of the object, so a bounded prefix decides the
    owner at any file size; below the old read cap a whole parse decides files written any
    other way. Raises OSError when the file cannot be read at all."""
    with open(path, "rb") as stream:
        prefix = stream.read(min(size, _QUESTIONS_OWNER_PREFIX_BYTES))
    match = _QUESTIONS_OWNER_PREFIX.match(prefix)
    if match:
        try:
            owner = (json.loads(b'"' + match.group(1) + b'"'),
                     json.loads(b'"' + match.group(2) + b'"'))
        except ValueError:
            owner = None
        if owner is not None and all(isinstance(part, str) and part for part in owner):
            return owner
    if size > _CACHE_MAX_BYTES:
        return None
    with open(path, "rb") as stream:
        raw = stream.read(_CACHE_MAX_BYTES + 1)
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if isinstance(value, dict):
        owner = (value.get("harness"), value.get("session_id"))
        if all(isinstance(part, str) and part for part in owner):
            return owner
    return None


def _quarantine_broken_questions_file(path):
    """Move this session's own unreadable questions file aside and say so in one line.

    The caller holds ``_cache_write_lock`` — the lock every writer of this file takes — so
    the judgement, the kept name and the move are one step; right before the address is
    removed the file is proved again to be the same (dev, inode) still unreadable, and the
    kept name is claimed exclusively (a link, never an overwrite of an earlier kept file;
    where hard links are unsupported, an exclusive empty placeholder claimed the same way
    and the move is a replace onto it instead).
    Returns the kept path, or None when the file is absent, still readable, another
    session's, its owner cannot be told at this size, or it could not be read at all (one
    failed read proves nothing and must not discard a store). The kept file is never
    deleted or rewritten; the address is left absent so the next writer starts a fresh
    empty store."""
    if _read_questions_file(path) is not None:
        return None
    try:
        meta = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(meta.st_mode) or Path(path).is_symlink():
        return None
    identified = (meta.st_dev, meta.st_ino)
    try:
        owner = _questions_file_owner(path, meta.st_size)
    except OSError:
        return None
    if owner is not None and Path(path).name != _questions_path(*owner).name:
        return None  # another session's file at this address: not ours to move
    if owner is None and meta.st_size > _CACHE_MAX_BYTES:
        return None  # the owner cannot be told to the end at this size: leave it alone
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    kept = None
    placeholder = False
    claimed = identified
    suffix = 1
    while kept is None:
        name = (path.name + ".broken-" + stamp if suffix == 1
                else "%s.broken-%s-%d" % (path.name, stamp, suffix))
        candidate = path.with_name(name)
        try:
            os.link(path, candidate)
        except FileExistsError:
            suffix += 1
            continue
        except OSError:
            # This filesystem has no hard links (sshfs/FUSE, FAT, some NAS/CIFS):
            # claim the name exclusively with an empty placeholder instead — the
            # same suffix retry, so an earlier kept file is still never overwritten
            # — and move onto it with os.replace below, under this same lock.
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                suffix += 1
                continue
            except OSError:
                return None
            try:
                held_meta = os.fstat(fd)
                claimed = (held_meta.st_dev, held_meta.st_ino)
            except OSError:
                pass  # the claim check below then refuses: fail closed, path intact
            finally:
                os.close(fd)
            placeholder = True
        kept = candidate
    still_judged = False
    if _read_questions_file(path) is None:
        try:
            current = os.lstat(path)
            kept_meta = os.lstat(kept)
            still_judged = ((current.st_dev, current.st_ino) == identified
                            and (kept_meta.st_dev, kept_meta.st_ino) == claimed)
        except OSError:
            still_judged = False
    if not still_judged:
        # Drop the name claimed above. A link's name was just created by that link
        # alone; a placeholder is dropped only while it is still the placeholder
        # claimed above, never a file since put at that name by someone else.
        with suppress(OSError):
            if not placeholder:
                os.unlink(kept)
            else:
                kept_meta = os.lstat(kept)
                if (kept_meta.st_dev, kept_meta.st_ino) == claimed:
                    os.unlink(kept)
        return None
    try:
        if placeholder:
            os.replace(path, kept)
        else:
            os.unlink(path)
    except OSError:
        return None
    print("questions: unreadable question file %s kept aside as %s; "
          "continuing with a fresh empty store" % (path.name, kept.name), file=sys.stderr)
    return kept


def _question_files():
    try:
        return sorted(state_root().glob("*" + _QUESTIONS_SUFFIX))
    except OSError:
        return []


def message_questions(harness, session_id, seat_key=None):
    """``(questions by id, state)`` of this session: the one source every reader and writer uses.

    ``state`` is ``"ok"``, or ``"unknown"`` when the session's file cannot be read. The file is
    read once; with ``seat_key`` the one record an earlier release kept at that seat
    (``_slot_path``) joins unless the file has its id, so an older writer never replaces a row."""
    rows = _read_questions_file(_questions_path(harness, session_id))
    if rows is None:
        return {}, "unknown"
    if seat_key:
        slot = _slot_path({"harness": harness, "session_id": session_id, "seat_key": seat_key})
        old = _read(slot) if slot is not None else None
        if (old and old.get("mode") == "message" and old["id"] not in rows
                and (old.get("harness"), old.get("session_id")) == (harness, session_id)):
            rows[old["id"]] = old
    return rows, "ok"


def seat_open_messages(harness, session_id, seat_key):
    """The open message questions this session asked at this seat, oldest first, or ``None``
    when the session's file cannot be read. One whose chosen answer is on its way is still
    open here; ``message_answer_pending`` tells it apart."""
    rows, state = message_questions(harness, session_id, seat_key)
    if state != "ok":
        return None
    return sorted((row for row in rows.values()
                   if row.get("lifecycle") == "open" and row.get("seat_key") == seat_key),
                  key=lambda row: (row["since"], row["id"]))


def _write_message(signal, fresh=None):
    """Persist one message question at its address: an earlier release's record in its own slot,
    any other as a row of its session's file, the whole file replaced at once. The short store
    lock serializes writers of one session; callers hold the seat lock and not that one.
    Registration passes ``fresh``: called under that lock, it returns the new records, which join
    the session's file (``signal`` names it) in this one replacement; none, nothing is written."""
    path = _questions_path(signal["harness"], signal["session_id"]) if fresh else _signal_path(signal)
    if not isinstance(path, _QuestionPath):
        _write_signal_source(signal)
        return
    with _cache_write_lock():
        rows = _read_questions_file(path)
        if rows is None:
            _quarantine_broken_questions_file(path)
            rows = _read_questions_file(path)
            if rows is None:
                raise OSError("question-storage-unreadable")
        added = fresh() if fresh else [signal]
        if not added:
            return
        rows.update((value["id"], value) for value in added)

        # The newest ended rows by when they ended; one whose decision record is still owed
        # (``_queue_message_decision``) stays until it is queued, one Cairn has yet to hear of until it has.
        ended = sorted((row for row in rows.values() if row.get("lifecycle") != "open"),
                       key=lambda row: (stands_since(row), row["id"]))
        for row in ended[:-_TERMINAL_QUESTIONS_KEPT]:
            completion = row.get("completion") or {}
            if (not completion.get("answer") or completion.get("decision_queued")) and not _owed_to_cairn(row):
                del rows[row["id"]]
        _write(path, {"schema_version": 1, "source": "S4-questions", "harness": signal["harness"],
                      "session_id": signal["session_id"], "questions": rows})


def stands_since(row):
    """When this question came to stand as it does: when it ended, else when it was asked."""
    end = row.get("completion") or row.get("closed")
    at = end.get("at") if isinstance(end, dict) else None
    return at if isinstance(at, (int, float)) else row["since"]


def _amend_message(signal, change):
    """``change(row)`` on this question's row as it stands now, under its seat lock."""
    import session_tidy as tidy
    with tidy.seat_lock(signal["seat_key"]):
        current = _read(_signal_path(signal))
        if current and current.get("id") == signal["id"]:
            change(current)
            _write_message(current)


def _question_key(record):
    """What makes two message questions the same: text up to line endings and edge spaces,
    choice values in order, answer form, secrecy and whether several may be chosen (`multi`; a
    record without it, as every earlier one, takes one) — not the recommendation or choice words."""
    question = record["detail"]["questions"][0]
    text = str(question.get("question") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return (text, tuple(question.get("choices") or ()), bool(question.get("is_other")),
            bool(question.get("is_secret")), question.get("multi") is True)


def _seat_signal_paths(seat_key, signal_id=None):
    """Legacy seat-only callers may resolve a single source, never pick a session."""
    result = []
    for path in state_root().glob("*.json"):
        signal = _read(path)
        if not signal or signal.get("seat_key") != seat_key:
            continue
        scoped = _session_signal_path(signal)
        if path != scoped and os.path.lexists(scoped):
            continue
        if signal_id is None or signal.get("id") == signal_id:
            result.append(path)
    return result


def _signal_path(value, *, write=False, display_reads=None):
    """Where ``value``'s S4 record is read: a message question (a record, binding or envelope
    naming its id) by that id (``_QuestionPath``) unless an earlier release's slot holds that
    very id; a body-display marker or a bare seat at its slot (``_slot_path``)."""
    item_id = value.get("request_id") if "request_id" in value else (
        value.get("id") if value.get("mode") == "message" else None)
    if (write or not isinstance(item_id, str) or not item_id.startswith("S4:")
            or not value.get("harness") or not value.get("session_id")):
        return _slot_path(value, write=write, display_reads=display_reads)
    path = _questions_path(value["harness"], value["session_id"], item_id)
    rows = _display_read(_read_questions_file, path, display_reads)
    if rows is None or item_id in rows or not value.get("seat_key"):
        return path
    slot = _slot_path(value, display_reads=display_reads)
    return slot if slot is not None and (_read(slot, display_reads=display_reads) or {}).get("id") == item_id else path


def _slot_path(value, *, write=False, display_reads=None):
    """Same private store and public address; the source slot belongs to a SID.

    A new exact-session slot supersedes its legacy seat-only copy. Reads never
    migrate files and never fall back from an unreadable new slot to old data.
    """
    if value.get("harness") and value.get("session_id"):
        scoped = _session_signal_path(value)
        if write or os.path.lexists(scoped):
            return scoped
        legacy = _path(value["seat_key"])
        old = _read(legacy, display_reads=display_reads)
        if old and all(old.get(key) == value.get(key)
                       for key in ("harness", "session_id", "seat_key")):
            return legacy
        return scoped
    if write:
        return _path(value["seat_key"])
    matches = _seat_signal_paths(value["seat_key"], value.get("id"))
    return matches[0] if len(matches) == 1 else None


def _retire_legacy_signal(value):
    legacy = _path(value["seat_key"])
    old = _read(legacy)
    if old and all(old.get(key) == value.get(key)
                   for key in ("harness", "session_id", "seat_key")):
        legacy.unlink()


def _write_signal_source(value):
    # Persist the exact source before retiring its own legacy copy. Interrupted
    # migration remains readable; a later normal write/removal finishes it.
    path = _signal_path(value, write=True)
    _write(path, value)
    if path != _path(value["seat_key"]):
        try:
            _retire_legacy_signal(value)
        except OSError:
            pass  # The durable new slot already masks this legacy copy.


def _remove_signal_source(value, path):
    if isinstance(path, _QuestionPath):
        raise OSError("message-question-is-closed-not-removed")
    if path != _path(value["seat_key"]):
        _retire_legacy_signal(value)
    path.unlink()


def _cache_path() -> Path:
    return state_root() / "projection.json"


def _fleet_cache_path() -> Path:
    return state_root() / "fleet.json"


def _read_fleet_file():
    """The published Fleet view, or None when it is absent or not this owner's private file."""
    path = _fleet_cache_path()
    meta = os.lstat(path) if path.exists() else None
    fleet = (json.loads(path.read_text(encoding="utf-8"))
             if meta and stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
             and not stat.S_IMODE(meta.st_mode) & 0o077 and meta.st_size <= _CACHE_MAX_BYTES else None)
    return (fleet if isinstance(fleet, dict) and fleet.get("schema_version") == 1
            and isinstance(fleet.get("items"), list) else None)


@contextmanager
def _cache_write_lock():
    root = state_root()
    _make_private_dir(root)
    meta = os.lstat(root)
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
        raise OSError("answer-wait directory is not private owner state")
    _chmod_private(root, 0o700, meta)
    # The producer holds .projection.lock for its whole lifetime. Cache writes
    # and selected-action claims need a separate short transaction lock.
    fd = os.open(root / ".cache-write.lock", os.O_CREAT | os.O_RDWR |
                 getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_cache_file(*, display_reads=None):
    return _display_read(_read_projection_file, _cache_path(), display_reads)


def _read_projection_file(path):
    try:
        parent = os.lstat(path.parent)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or stat.S_IMODE(parent.st_mode) & 0o077):
            return None
        meta = os.lstat(path)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) & 0o077 or meta.st_size > _CACHE_MAX_BYTES):
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) and value.get("schema_version") == 3 else None


def _write_cache_value(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _CACHE_MAX_BYTES:
            return False
        _write(_cache_path(), value)
        return True
    except (OSError, ValueError, TypeError):
        return False


def record_closed_question(item_id, status="closed", *, at=None):
    """Body-free diagnostic history, never used by wait publication or answer authority."""
    if (not isinstance(item_id, str) or len(item_id) > 512
            or status not in {"answered", "cancelled", "expired", "replaced", "closed"}):
        return False
    try:
        with _cache_write_lock():
            value = _read_cache_file()
            if value is None and _cache_path().exists():
                return False
            value = value or {"schema_version": 3, "observed_at": 0, "items": [],
                              "by_session": {}, "complete": False}
            history = value.get("closed_questions") or {}
            history[item_id] = {"status": status, "at": time.time() if at is None else at}
            value["closed_questions"] = dict(sorted(history.items(),
                key=lambda row: row[1].get("at", 0))[-_SELECTED_RESPONSE_MAX:])
            return _write_cache_value(value)
    except (OSError, ValueError, TypeError):
        return False


def _find_message(item_id, harness=None, session_id=None, *, display_reads=None):
    """The message question with this id in any session (sessions' files first), or None."""
    if harness and session_id:
        path = _questions_path(harness, session_id)
        row = (_display_read(_read_questions_file, path, display_reads) or {}).get(item_id)
        if row:
            return row
    for path in _question_files():
        row = (_display_read(_read_questions_file, path, display_reads) or {}).get(item_id)
        if row:
            return row
    for path in state_root().glob("*.json"):
        signal = _read(path, display_reads=display_reads) if re.fullmatch(r"[0-9a-f]{64}", path.stem) else None
        if signal and signal.get("mode") == "message" and signal.get("id") == item_id:
            return signal
    return None


def closed_question(item_id):
    """Read exact retained evidence only. Absence is not proof a question never existed."""
    if not isinstance(item_id, str):
        return None
    projection = _read_cache_file() or {}
    source_closed = None
    if item_id.startswith("S4:"):
        signal = _find_message(item_id) or {}
        if signal.get("lifecycle") == "open":
            return None
        if signal.get("lifecycle") in {"answered", "cancelled"}:
            source_closed = {"status": signal["lifecycle"],
                             "at": (signal.get("completion") or signal.get("closed") or {}).get("at")}
    if item_id.startswith("S1:"):
        from tools.fleet import interaction
        parts = item_id.split(":")
        if len(parts) == 4:
            current = interaction.read_wait(parts[2], parts[1])
            if current and str(int(current["waiting_since"] * 1000)) == parts[3]:
                return None  # the same display id can be open again; diagnostics grant no authority
    overlay = projection.get("selected_responses", {})
    if _valid_selected_overlay(overlay):
        entries = [entry for entry in overlay.values() if entry.get("selected_id") == item_id]
        latest = max(entries, key=lambda row: row["updated_at"], default=None)
        if latest and latest["state"] == "open":
            return None
        if source_closed:
            return source_closed
        if latest:
            result = latest.get("result") or {}
            status = {"applied": "answered", "cancelled": "cancelled", "expired": "expired"}.get(latest["state"])
            if result.get("status") == "replaced":
                status = "replaced"
            if status:
                return {"status": status, "at": latest["updated_at"], "observed": True}
    if source_closed:
        return source_closed
    return (projection.get("closed_questions") or {}).get(item_id)


def _clean(value: str) -> str:
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value))
    value = " ".join("".join(ch for ch in value if ch >= " " and ch != "\x7f").split())
    return value[:_MAX_QUESTION]


def _safe_native_ref(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value)
    return value if _SAFE.fullmatch(value) else None


def _safe_request_id(value):
    """Validate a JSON-RPC request id without collapsing int and string ids."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _SAFE_REQUEST_ID.fullmatch(value):
        return value
    return None


def _same_request_id(left, right):
    return (type(left) is type(right) and _safe_request_id(left) == left
            and _safe_request_id(right) == right and left == right)


def marked_question(text: str) -> str | None:
    """Return a short marked line outside fenced code, never infer from tone."""
    if not isinstance(text, str):
        return None
    fence = None
    lines = text.splitlines()
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[0]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        match = _MARKER.match(line)
        if match:
            return _clean(match.group(1)) or _clean(line.strip())
    return None


def _write(path: Path, value: dict) -> None:
    _make_private_dir(path.parent)
    meta = os.lstat(path.parent)
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
        raise OSError("answer-wait directory is not private owner state")
    _chmod_private(path.parent, 0o700, meta)
    fd, name = tempfile.mkstemp(prefix=".wait-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def signal_value(harness: str, session_id: str, seat_key: str, text: str, *,
                 sequence: int = 0, now: float | None = None) -> dict | None:
    """Build a validated private signal without writing or notifying."""
    question = marked_question(text)
    if (not question or harness not in {"claude", "codex", "opencode"}
            or not _SAFE.fullmatch(str(session_id)) or not seat_key):
        return None
    moment = time.time() if now is None else float(now)
    generation = max(0, int(sequence))
    item_id = hashlib.sha256((harness + "\0" + session_id + "\0" + seat_key +
                              "\0" + question + "\0" + str(generation)).encode()).hexdigest()
    prior = _read(_signal_path({"harness": harness, "session_id": session_id, "seat_key": seat_key}))
    if prior and prior.get("id") == "S4:" + item_id and prior.get("question") == question:
        moment = float(prior.get("since", moment))
    value = {"schema_version": 1, "id": "S4:" + item_id, "source": "S4",
             "harness": harness, "session_id": session_id, "seat_key": str(seat_key),
             "question": question, "since": moment, "sequence": generation}
    return value


def _message_ref(signal):
    return {"transport": "hearting-message-answer", "signal_id": signal["id"],
            "seat_key": signal["seat_key"], "sequence": signal["sequence"],
            "incarnation": signal.get("incarnation")}


def _message_envelope(signal):
    return {"harness": signal["harness"], "session_id": signal["session_id"],
            "request_id": signal["id"], "selected_id": signal["id"],
            "id": signal["id"], "turn_id": None, "question_id": "message-response",
            "kind": "question", "source": "S4", "native_ref": _message_ref(signal),
            "detail": signal["detail"], "since": signal["since"]}


def _prune_selected(overlay, needed=1):
    """Called only under the selected lock; never discard an unresolved draft/claim.

    These flags are written by the source owner, not inferred from cache age.
    Native/workflow entries without settlement evidence are deliberately kept.
    """
    count = max(0, len(overlay) + needed - _SELECTED_RESPONSE_MAX)
    candidates = sorted((key for key, entry in overlay.items()
                         if entry.get("source_terminal") is True
                         and entry.get("transport_settled") is True
                         and entry.get("state") in {"received", "applied", "cancelled", "expired"}
                         and not entry.get("draft")),
                        key=lambda key: (overlay[key]["updated_at"], key))
    for key in candidates[:count]:
        del overlay[key]
    return len(overlay) + needed <= _SELECTED_RESPONSE_MAX


def choice_descriptions(question):
    """Each choice's own words under its name, in choice order (`""` for none): what the board draws.

    11-27 (the person: "답변 선지가 클로드 네이티브 질문창이 좀 더 상세하네?", design 가): an object choice's
    `description`, else its `means`, then its `scope_note` on its own line unless already said; a registered
    question's plain choices, its optional `choice_descriptions` (`{choice value: words}`). Display only."""
    if not isinstance(question, dict):
        return []
    choices = question.get("choices") if isinstance(question.get("choices"), list) else []
    given = question.get("choice_descriptions")
    given = given if isinstance(given, dict) else {}
    out = []
    for choice in choices:
        if isinstance(choice, dict):
            words = next((value for value in (choice.get("description"), choice.get("means"))
                          if isinstance(value, str) and value.strip()), "")
        else:
            words = given.get(choice) if isinstance(choice, str) else None
        # The asker's lines stay (spaces made one, an empty line left out).
        said = ("\n".join(" ".join(line.split()) for line in words.splitlines() if line.strip())
                if isinstance(words, str) else "")
        note = " ".join(choice.get("scope_note").split()) if (
            isinstance(choice, dict) and isinstance(choice.get("scope_note"), str)) else ""
        if note and note not in " ".join(said.split()):
            said = said + "\n" + note if said else note
        out.append(said)
    return out


def _message_choice_descriptions(choices, descriptions):
    """The registered record's `choice_descriptions`: each given choice's words, in choice order, the
    empty ones left out (None when none is left: the record then reads as it always did)."""
    if descriptions is None:
        return None
    if (not isinstance(descriptions, dict) or any(key not in choices for key in descriptions)
            or any(not isinstance(value, str) for value in descriptions.values())):
        raise ValueError("question-choice-descriptions-invalid")
    kept = {choice: descriptions[choice].strip() for choice in choices
            if descriptions.get(choice, "").strip()}
    return kept or None


def _message_detail(item):
    """One question's record ``detail`` (``register_message``'s arguments in a dict), or ValueError
    naming what does not fit: text, choices, recommendation, descriptions or size.

    12-11 (the person: "복수선택 옵션도 가능하게"): ``multi`` (several may be chosen) needs choices and
    is kept as ``multi: true``; such a question may recommend several (a list of choice indexes, kept
    as one index when it is one). A question that takes one is written exactly as before."""
    text, choices, recommended = item.get("text"), item.get("choices", ()), item.get("recommended")
    multi = item.get("multi") is True
    if not isinstance(text, str) or not text.strip():
        raise ValueError("question-text-empty")
    if (not isinstance(choices, (list, tuple)) or len(choices) > 8
            or any(not isinstance(choice, str) or not choice.strip() for choice in choices)
            or len(set(choices)) != len(choices)):
        raise ValueError("question-choices-invalid")
    if multi and not choices:
        raise ValueError("question-multi-needs-choices")
    if multi and isinstance(recommended, (list, tuple)):
        if (not recommended or len(set(recommended)) != len(recommended)
                or any(type(at) is not int or not 0 <= at < len(choices) for at in recommended)):
            raise ValueError("question-recommendation-invalid")
        recommended = sorted(recommended) if len(recommended) > 1 else recommended[0]
    elif recommended is not None and (type(recommended) is not int
                                      or not 0 <= recommended < len(choices)):
        raise ValueError("question-recommendation-invalid")
    described = _message_choice_descriptions(list(choices), item.get("descriptions"))
    question = {"id": "message-response", "question": text, "choices": list(choices),
                "recommended": recommended, "is_secret": bool(item.get("secret")), "is_other": True,
                "required": True}
    if multi:
        question["multi"] = True
    if described:
        question["choice_descriptions"] = described
    detail = {"questions": [question]}
    if len(json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 4096:
        raise ValueError("question-detail-too-large")
    return detail


def register_message(harness, session_id, seat, text, *, sequence, choices=(),
                     recommended=None, secret=False, cwd=None, incarnation=None, replace=None,
                     descriptions=None, multi=False, about=None):
    """Register one explicit question on the caller's current prompt, without waiting.

    A different question is added beside this session's other open ones under its own id; it
    closes none of them. The same question still open (``_question_key``), or this very
    registration again, returns that record (its id, time and answer). The atomic write of the
    session's question file is the registration; an answer record is made when an answer or
    draft comes. ``replace`` is accepted and has no effect (an earlier release replaced).
    `descriptions` (`{choice value: words}`, optional) are the words the board draws under those
    choices (`choice_descriptions`); they count toward the record's size and are never part of an answer.
    `multi`: several of the choices may be chosen (``_message_detail``).
    `about`: the handed pages it is about (``page_delivery.registrations_of``), kept on its row and no part of its
    id; the same question still open takes those it did not have."""
    return register_messages(harness, session_id, seat, [
        {"text": text, "choices": choices, "recommended": recommended, "secret": secret,
         "descriptions": descriptions, "multi": bool(multi), "about": about}], sequence=sequence, cwd=cwd,
        incarnation=incarnation)[0]


def _window_number(harness, session_id):
    """The number this window has as it asks: once it closed, the number is free for another window. None when unknown."""
    try:
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        from tools.fleet.session_tags import assigned_tag
        return assigned_tag(harness, session_id)
    except Exception:  # noqa: BLE001 -- an unread number never holds a question back
        return None


def register_messages(harness, session_id, seat, items, *, sequence, cwd=None, incarnation=None,
                      origin=None, open_only=False):
    """Register several questions at once on the caller's current prompt: their records, in order.

    ``items`` hold ``register_message``'s question arguments (``text``, ``choices``,
    ``recommended``, ``secret``, ``descriptions``, ``multi``) and may add ``same``: more ``_question_key``
    values that are that question (an earlier release's text of it). One item that does not fit
    fails them all before anything is written. Then each item is this very registration again
    (its record, ended or not; with ``open_only`` the oldest same one open comes first and an
    ended one fails them all, ``question-already-ended``) or the same question still open, else a
    new record. None new is all, under the seat lock alone; else it is decided again on the rows
    read under the lock that writes them, and the new ones are written in one replacement of the
    session's file, so they appear together. Every new record carries ``origin`` when given
    (``"native-question-tool"``: an intercepted native question call). With ``REPLY_ORIGIN`` nothing is
    registered (``[]``) on a prompt that already has a question of the session's own; a question the
    session registers itself is always its own record, and takes back the one a reply had raised for it."""
    import session_tidy as tidy
    if (tidy.is_worker() or os.environ.get("AGENT_SESSION_ROLE", "").lower()
            in {"owner", "worker", "auxiliary", "reviewer"}):
        raise ValueError("question-caller-is-worker")
    if (harness not in {"claude", "codex", "opencode"}
            or _safe_native_ref(session_id) != session_id or not seat.key
            or type(sequence) is not int or sequence < 0):
        raise ValueError("question-caller-unknown")
    details = [_message_detail(item) for item in items]
    if not details:
        raise ValueError("question-text-empty")
    if incarnation is not None and (not isinstance(incarnation, dict)
            or set(incarnation) != {"pid", "proc_start"}
            or type(incarnation["pid"]) is not int or incarnation["pid"] <= 1
            or not str(incarnation["proc_start"]).isdigit()):
        raise ValueError("question-caller-incarnation-invalid")
    now, values = time.time(), []
    for index, (item, detail) in enumerate(zip(items, details)):
        raw = json.dumps([harness, session_id, seat.key, sequence, detail, incarnation]
                         + ([origin] if origin == REPLY_ORIGIN else []), ensure_ascii=False, separators=(",", ":"))
        value = {"schema_version": 1, "mode": "message", "source": "S4",
                 "id": "S4:" + hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                 "harness": harness, "session_id": session_id, "seat_key": seat.key,
                 "sequence": sequence, "question": item["text"], "detail": detail,
                 "since": now + index / 1e6,          # the board keeps the items' order
                 "lifecycle": "open", "cwd": str(cwd or os.getcwd()), "incarnation": incarnation}
        if origin:
            value["origin"] = origin
        if item.get("about"):
            value["about"] = list(item["about"])
        values.append(value)
    if number := _window_number(harness, session_id):
        for value in values:
            value["window"] = number          # (no part of its id: the same question asked again stays the same)
    found, added, raised = [], [], []
    order = (lambda row: (row["since"], row["id"])) if open_only else (lambda row: row["since"])

    def fresh(read=None):
        rows, state = read or message_questions(harness, session_id, seat.key)
        if state != "ok":
            raise OSError("question-storage-unreadable")
        del found[:], added[:], raised[:]
        if origin == REPLY_ORIGIN:
            if any(row["sequence"] == sequence and row.get("origin") != REPLY_ORIGIN for row in rows.values()):
                return added
        else:       # its own registration: one a reply raised is no record of it
            raised.extend(row for row in rows.values()
                          if row.get("origin") == REPLY_ORIGIN and row.get("lifecycle") == "open")
            rows = {key: row for key, row in rows.items() if row.get("origin") != REPLY_ORIGIN}
        for item, value in zip(items, values):
            keys = {_question_key(value), *item.get("same", ())}
            same = rows.get(value["id"])
            if open_only or not same:
                same = next((row for row in sorted(rows.values(), key=order) if row.get("lifecycle") == "open"
                             and _question_key(row) in keys), None) or same
            if same and open_only and same.get("lifecycle") != "open":
                raise ValueError("question-already-ended")
            if not same:
                rows[value["id"]] = same = value
                added.append(value)
            elif same.get("lifecycle") == "open":
                had = {page["registration_id"] for page in same.get("about", ())}
                more = [page for page in value.get("about", ()) if page["registration_id"] not in had]
                if more:
                    same["about"] = [*same.get("about", ()), *more]
                    added.append(same)
            found.append(same)
        return added

    with tidy.seat_lock(seat.key):
        if tidy.read_prompt_seq(seat) != sequence:
            raise ValueError("question-prompt-changed")
        read = message_questions(harness, session_id, seat.key)
        if read[1] != "ok":
            with _cache_write_lock():
                _quarantine_broken_questions_file(_questions_path(harness, session_id))
            read = message_questions(harness, session_id, seat.key)
        if read[1] != "ok":
            raise ValueError("question-storage-unreadable")
        if fresh(read):                 # none new: what was read is the answer, without the store lock
            _write_message(values[0], fresh)
        # An explicit question owns its prompt: this session's body-display marker leaves (it
        # shared the question's slot, which the question used to overwrite).
        slot = _slot_path(values[0]) if added else None
        marker = _read(slot) if slot is not None else None
        if (marker and marker.get("mode") != "message"
                and (marker.get("harness"), marker.get("session_id")) == (harness, session_id)):
            with suppress(OSError):
                _remove_signal_source(marker, slot)
    if added:
        _publish_registered(added)
        _request_producer()
    if raised:
        from reply_question import same_matter
        for row in raised:
            if any(_question_key(row) == _question_key(own) or same_matter(row, own) for own in found):
                with suppress(OSError, ValueError, TypeError):      # it stays open beside the registered one
                    _withdraw_message(row["id"], row, {"actor": "registered"})
    return found


def close_message(harness, session_id, seat_key, item_id):
    """The asking session withdraws one of its questions, while it still holds it: ``{id, state}``.

    Only that id becomes ``cancelled``, under its seat lock, and a draft of it goes with it. One
    already answered or closed returns that end state; one whose chosen answer is on its way, or
    whose answer record cannot be read, stays for that answer's own receipt (``submitted``).
    An answer that this session's conversation already holds closes the question as answered; one
    that never arrived does not hold it, and comes back as ``undelivered`` (its values, a secret
    one as ``•••``).
    No other question or draft is touched. The caller must hold neither this seat's
    seat lock nor ``_cache_write_lock`` (both are non-reentrant flocks)."""
    import session_tidy as tidy
    rows, state = message_questions(harness, session_id, seat_key)
    if state != "ok":
        if seat_key:
            with tidy.seat_lock(seat_key):
                with _cache_write_lock():
                    _quarantine_broken_questions_file(_questions_path(harness, session_id))
        else:
            with _cache_write_lock():
                _quarantine_broken_questions_file(_questions_path(harness, session_id))
        rows, state = message_questions(harness, session_id, seat_key)
    if state != "ok":
        raise ValueError("question-storage-unreadable")
    if item_id not in rows or message_holder(rows[item_id]) not in (None, (harness, session_id)):
        raise ValueError("question-not-in-this-session")
    missed = _missed_answer(_settle_sent_answer(rows[item_id], (harness, session_id)))
    result = _withdraw_message(item_id, rows[item_id], {"actor": "asker"})
    if missed is None or result["state"] != "cancelled":
        return result
    values = [str(value) for listed in (missed.get("answers") or {}).values() for value in listed]
    secret = rows[item_id]["detail"]["questions"][0].get("is_secret")
    return {**result, "undelivered": ["•••"] if secret else values}


def _settle_sent_answer(row, holder):
    """This question's answer record, after one look for a sent answer whose receipt never came
    (``peer_obligations.settle_handed_answer``). Best effort: what cannot be told stays as it is."""
    import dispatch_pending_delivery as pending
    from peer_obligations import ObligationStore, answer_duty, settle_handed_answer
    envelope = _message_envelope(row)
    try:
        entry = _selected_entry(envelope)
        if entry and entry.get("state") == "submitted":
            for root, record in _answer_deliveries(entry.get("message_binding")):
                store = ObligationStore(root)
                if record.get("state") == "sent-ambiguous" and (duty := answer_duty(store, record)):
                    settle_handed_answer(store, duty, record, row["session_id"], holder=holder, resend=False)
            entry = _selected_entry(envelope)
        return entry
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, pending.PendingDeliveryError):
        return None


def close_ownerless_message(item_id, closed_by):
    """A session that did not ask, or a person at a shell, withdraws a question: ``{id, state}``, or
    ``None`` when it is another session's.

    The session that holds the question now (``message_holder``; the one that took it on, ``answer_taker``) closes it as
    its own. Anyone closes one nobody can take an answer for: ownerless as the board reads it, its holder proved ended
    (``settled_liveness``). An unread lineage or an unobserved holder is not ownerless; with
    nobody proved live that is its own refusal (``question-owner-unverified``), not an answer about
    whose question it is. ``closed_by`` is kept on the question's record."""
    row = _find_message(item_id) if isinstance(item_id, str) else None
    if not row or row.get("mode") != "message":
        return None
    liveness = settled_liveness()
    try:
        taker = answer_taker(row)
    except OSError:
        taker = None        # (what cannot be read of its answer keeps the question: ``_withdraw_message``)
    holder = message_holder(dict(zip(("harness", "session_id"), taker)) if taker else row, liveness=liveness)
    if holder and holder == (closed_by.get("harness"), closed_by.get("session_id")):
        return _withdraw_message(item_id, row, closed_by)
    state = liveness(*(holder or (row["harness"], row["session_id"])))
    if state == "live":
        return None
    if not holder or state != "ended":
        raise ValueError("question-owner-unverified (cannot tell whether the asking session has ended; "
                         "try again shortly)")
    return _withdraw_message(item_id, row, closed_by, ownerless=True)


def _withdraw_message(item_id, row, closed_by, *, ownerless=False, seat_locked=False):
    """Cancel one open question under its seat lock (``seat_locked``: the caller holds it), unless its
    answer is already on the way.

    ``ownerless``: nobody is left to take that answer, so one not yet received goes with its
    question and its delivery is ended. A received one stays for its own receipt."""
    import session_tidy as tidy
    deliveries = []
    with nullcontext() if seat_locked else tidy.seat_lock(row["seat_key"]):
        signal = _read(_signal_path(row))
        if not signal:
            raise ValueError("question-storage-unreadable")
        if signal.get("lifecycle") != "open":
            return {"id": item_id, "state": signal.get("lifecycle")}
        envelope = _message_envelope(signal)
        entry, known = _selected_lookup(envelope)
        if not known:
            return {"id": item_id, "state": "submitted"}
        if (entry or {}).get("action_id"):
            if not ownerless or entry.get("state") not in {"submitted", "unknown"}:
                return {"id": item_id, "state": "submitted"}
            deliveries = _answer_deliveries(entry.get("message_binding"))
            if any(record.get("state") == "acked" for _root, record in deliveries):
                return {"id": item_id, "state": "submitted"}
        signal.update(lifecycle="cancelled", closed=dict(closed_by, at=time.time()))
        _write_message(signal)
        _settle_published_wait(item_id)
        if entry:
            _store_selected_entry(envelope, dict(entry, state="cancelled", draft="", source_terminal=True,
                                                 transport_settled=True, result={"status": "cancelled"}))
    record_closed_question(item_id, "cancelled")
    _end_answer_deliveries(deliveries)
    _request_producer()
    return {"id": item_id, "state": "cancelled"}


def _answer_deliveries(binding):
    """``[(state root, record)]`` of the queued deliveries that carry exactly this answer."""
    if not message_binding_valid(binding):
        return []
    import dispatch_pending_delivery as pending
    import session_notice
    found = []
    root = session_notice._registry().expanduser().resolve().parent
    for path in sorted(pending.record_directory(root, binding["session_id"]).glob("delivery-*.json")):
        try:
            record = pending.read(root, binding["session_id"], path.stem)
        except (OSError, ValueError, RuntimeError):
            continue
        if ((record or {}).get("receipt") or {}).get("answer_binding") == binding:
            found.append((root, record))
    return found


def _take_back_queued_answer(root, session, delivery_id):
    """Take the answer out of its Codex thread's queue while it is still unread there; whether it is out. The item is
    found by its transfer ref, which both the whole body and the file pointer of a long one carry.
    A transfer that also carries another delivery stays: taking it would lose that one."""
    import codex_queue_delivery as queue
    from codex_queue_dispatch import resolve_queue_socket
    from dispatch_recipient_receipt import MARKER_RE
    from peer_obligations import ObligationStore, _delivery_peer_module
    peer, out = _delivery_peer_module(), False
    for duty in ObligationStore(root).list(kinds={"run-notice"}):
        ref = (duty.get("observation") or {}).get("transfer_ref")
        if duty["intent"].get("delivery_id") != delivery_id or not ref:
            continue
        row = peer._read_pending(ref, roots=[root], state_root=root)
        if not row:
            continue
        body = peer.read_peer_payload(ref)["body"] if row.get("body_ref") else row.get("text") or ""
        if not any(named != delivery_id for named, _ in MARKER_RE.findall(body)):
            out = bool(queue.take_back(resolve_queue_socket(), session, "ref=" + ref, keeps=lambda _text: False)) or out
    return out


def _end_answer_deliveries(deliveries):
    """Finish a withdrawn answer on the queue's own terms: take it out of a Codex thread's queue
    while it is still unread there, then expire its delivery (``expire_recovery``, the one end that
    also covers a delivery a queue may already hold). Best effort: every first write already refuses
    a question that is no longer open, and a delivery a courier holds right now is refused by it."""
    import dispatch_pending_delivery as pending
    import session_notice
    for root, record in deliveries:
        binding = record["receipt"]["answer_binding"]
        session, delivery_id = binding["session_id"], record["delivery_id"]
        harness, reader = session_notice.answer_taker(record) or (binding["harness"], session)
        if harness == "codex":
            try:
                _take_back_queued_answer(root, reader, delivery_id)
            except Exception:  # noqa: BLE001 - a queue that cannot be reached keeps its item
                pass
        try:
            if record.get("state") == "claimed" and not pending.claim_is_live(record):
                pending.reclaim(root, session, delivery_id, now_ns=time.monotonic_ns())
            pending.expire_recovery(root, session, delivery_id,
                expected={"receipt_digest": record["receipt_digest"]},
                actor="questions-close", reason="question closed after its asking session ended")
        except (OSError, ValueError, RuntimeError):
            pass


def _message_source(envelope, *, display_reads=None):
    native = envelope.get("native_ref") or {}
    if native.get("transport") != "hearting-message-answer" or not native.get("seat_key"):
        return None
    path = _signal_path({**envelope, "seat_key": native["seat_key"]}, display_reads=display_reads)
    signal = _read(path, display_reads=display_reads)
    if (not signal or signal.get("mode") != "message"
            or _message_ref(signal) != native
            or _selected_identity(_message_envelope(signal)) != _selected_identity(envelope)):
        return None
    return signal


def message_way(question, *, read_context=None):
    """The sessions this question has belonged to, the one that asked it first, or None while the lineage
    cannot be read (one torn ledger anywhere fails the common observation): not a proved end, it only defers.

    ``question`` is its record, or a binding or envelope of it. It belongs to a session id, not a process: a
    native resume, a restart or a compaction keeps it (11-14). It stays stored, and its answer addressed,
    under the session that asked; the seat's way on says who may take it over (``message_holder``)."""
    from dispatch_seat_handover import seat_way
    return seat_way(question["session_id"], question["harness"], read_context=read_context)


def settled_liveness(liveness=None):
    """``_session_liveness_probe`` where a session an open question's record names as ended (``_keep_ended``) stays
    ended until it is seen open again (12-30).

    The proof takes a whole census of its moment, and any Claude still starting up leaves that one short: a window
    closed for good was ``unknown`` again in 22 of 51 looks, and its question left every panel and took no answer.
    ``seen`` is each session as it was observed this time."""
    if liveness is None:
        from human_gate_observation import _session_liveness_probe
        liveness = _session_liveness_probe()
    kept = None

    def look(harness, session_id):
        nonlocal kept
        state = look.seen[harness, session_id] = liveness(harness, session_id)
        if state != "unknown":
            return state
        if kept is None:
            kept = {tuple(pair) for signal in read_signals() for pair in signal.get("ended_sessions") or ()}
        return "ended" if (harness, session_id) in kept else state
    look.seen = {}
    return look


def _keep_ended(seen, *, read_context=None):
    """Name on each open question's record which sessions it belonged to were proved ended (``seen``:
    ``settled_liveness``), and take off one seen open again. Written only when that changes; one that could not be
    written is by the next pass that proves it."""
    import session_tidy as tidy
    from peer_read_context import PeerReadContext
    context = read_context if read_context is not None else PeerReadContext()
    with context.pinned_lineage():      # one observation for every question
        for signal in read_signals(display_reads=context.question_reads):
            kept = {tuple(pair) for pair in signal.get("ended_sessions") or ()}
            if (signal.get("mode") != "message"
                    or not kept and seen.get((signal["harness"], signal["session_id"])) != "ended"):
                continue
            try:
                ended = {pair for pair in message_way(signal, read_context=context) or kept
                         if seen.get(pair) == "ended" or pair in kept and seen.get(pair) != "live"}
                if ended == kept:
                    continue
                with tidy.seat_lock(signal["seat_key"], wait=1.0):       # (the pass does not wait for a busy seat)
                    current = _read(_signal_path(signal))
                    if current and current.get("id") == signal["id"] and current.get("lifecycle") == "open":
                        _write_message({**current, "ended_sessions": sorted(map(list, ended))})
            except (OSError, ValueError, TypeError, RuntimeError):
                continue


def message_holder(question, *, read_context=None, liveness=None):
    """``(harness, session id)`` this question belongs to now, or None as ``message_way``: the session that asked it
    until that one is proved ended (``dispatch_seat_handover.session_successor``)."""
    from dispatch_seat_handover import session_successor
    liveness = liveness or settled_liveness()
    try:
        sid, harness = session_successor(question["session_id"], harness=question["harness"], after_end=True,
                                         read_context=read_context, liveness=liveness)
    except OSError:
        return None
    return (harness, sid) if sid else (question["harness"], question["session_id"])


def seen_from_no_window(envelope):
    """``envelope`` as a place that is no window shows it (Fleet, a plain shell). An answer to a closed window's
    question goes to the window that gave it (``open_to_every_window``), so one given where there is none would
    reach nobody: the question is not answerable there and stays open for the windows. Any other envelope, and one
    whose window is not proved closed, is returned as it is."""
    native = envelope.get("native_ref")
    if (envelope.get("state") != "open" or not isinstance(native, dict)
            or native.get("transport") != "hearting-message-answer"):
        return envelope
    liveness = settled_liveness()
    holder = message_holder(envelope, liveness=liveness)
    if holder is None or liveness(*holder) != "ended":
        return envelope
    return {**envelope, "support": {"supported": False, "reason": ASKER_CLOSED}, "reason": ASKER_CLOSED, "actions": []}


def answer_taker(question):
    """The window that took this question on by answering it after the asking window closed (``_entry_taker``), or
    None. ``question`` as in ``message_way``. OSError while the answer record cannot be read."""
    entry, known = _selected_lookup({"harness": question["harness"], "session_id": question["session_id"],
                                     "request_id": question.get("request_id") or question["id"],
                                     "question_id": "message-response", "turn_id": None})
    if not known:
        raise OSError("message-answer-storage-unreadable")
    return _entry_taker(entry)


def signals_with_holders(*, now=None, health=None, liveness=None, signals=None, read_context=None):
    """``(signal, holder)`` of each open S4 signal, over one lineage observation: ``message_holder`` of a
    registered question, the marking session itself of a body-display marker."""
    from peer_read_context import PeerReadContext
    context = read_context if read_context is not None else PeerReadContext()
    with context.pinned_lineage():
        if signals is None:
            signals = read_signals(now=now, health=health, display_reads=context.question_reads)
        return [(signal, message_holder(signal, read_context=context, liveness=liveness)
                 if signal.get("mode") == "message" else (signal.get("harness"), signal.get("session_id")))
                for signal in signals]


def _message_answer_error(text):
    if not isinstance(text, str) or not text.strip():
        return "message-answer-empty"
    if len(text.encode("utf-8")) > 16_384:
        return "message-answer-too-large-use-original-session"
    return None


def _message_picked(portable):
    """A several-choice answer's choice numbers (1-based, in choice order), or None for any other answer.

    ``_message_several`` writes them, with the line the asking session reads, beside the values."""
    picked = portable.get("picked") if isinstance(portable, dict) else None
    numbers = picked.get("numbers") if isinstance(picked, dict) else None
    if (isinstance(numbers, list) and numbers and numbers == sorted(set(numbers))
            and all(type(number) is int and 1 <= number <= 8 for number in numbers)
            and isinstance(picked.get("line"), str) and picked["line"].strip()):
        return numbers
    return None


def _message_answer_values(portable):
    """The answer's values: a choice or words, a choice and a note; a several-choice answer (12-11) its
    choices and at most one note."""
    answers = portable.get("answers") if isinstance(portable, dict) else None
    values = answers.get("message-response") if isinstance(answers, dict) else None
    picked = _message_picked(portable)
    least, most = (len(picked), len(picked) + 1) if picked else (1, 2)
    if not isinstance(values, list) or not least <= len(values) <= most or any(not isinstance(v, str) for v in values):
        return None
    return values


def _message_several(question, portable):
    """``(portable, None)`` as it is sent, or ``(None, reason)``.

    A question that takes one is answered as before. One where several may be chosen (``multi``) takes
    its choices in any order, each once, and at most one note (the words beside them): they are kept in
    choice order with ``picked`` (their numbers and the line the session reads, ``고른 것: 1. … · 3. …``,
    in the person's language at sending, kept so the answer's bytes never change after). Words alone
    are an answer in words, as before."""
    if not (isinstance(question, dict) and question.get("multi") is True and question.get("choices")):
        return portable, None
    choices = list(question["choices"])
    values = ((portable.get("answers") or {}).get("message-response")
              if isinstance(portable, dict) and isinstance(portable.get("answers"), dict) else None)
    if not isinstance(values, list) or not values or any(not isinstance(value, str) for value in values):
        return None, "message-answer-empty"
    picked = sorted({choices.index(value) for value in values if value in choices})
    words = [value for value in values if value not in choices]
    if len(words) > 1:
        return None, "message-answer-one-note"
    if not picked:
        return portable, None
    word = ui_translator()("questions.picked")
    line = word + ": " + " · ".join("%d. %s" % (at + 1, choices[at]) for at in picked)
    return {"answers": {"message-response": [choices[at] for at in picked] + words},
            "picked": {"numbers": [at + 1 for at in picked], "line": line}}, None


def _message_body(portable, *, bound_bytes=None):
    values = _message_answer_values(portable)
    if values is None:
        return None
    numbers = _message_picked(portable)
    if numbers:
        # The chosen ones on one line, then the note as it was written.
        return "\n".join([portable["picked"]["line"], *values[len(numbers):]])
    if len(values) == 1:
        value = values[0]
        # Older claims may bind the unwrapped bytes. The caller still verifies their digest.
        if not value.lstrip().startswith("[") or len(value.encode("utf-8")) == bound_bytes:
            return value
        try:
            if not isinstance(json.loads(value), list):
                return value
        except (ValueError, RecursionError):
            return value
    return json.dumps(values, ensure_ascii=False)


def message_binding_valid(binding):
    keys = {"request_id", "question_id", "action_id", "body_id", "body_sha256", "body_bytes",
            "harness", "session_id", "seat_key", "sequence"}
    return (isinstance(binding, dict) and set(binding) == keys
            and binding["harness"] in {"claude", "codex", "opencode"}
            and _safe_native_ref(binding["session_id"]) == binding["session_id"]
            and isinstance(binding["request_id"], str)
            and re.fullmatch(r"S4:[0-9a-f]{64}", binding["request_id"])
            and binding["question_id"] == "message-response"
            and isinstance(binding["seat_key"], str) and bool(binding["seat_key"])
            and type(binding["sequence"]) is int and binding["sequence"] >= 0
            and type(binding["body_bytes"]) is int and 0 < binding["body_bytes"] <= 16_384
            and isinstance(binding["action_id"], str) and bool(_SAFE.fullmatch(binding["action_id"]))
            and all(isinstance(binding[key], str) and re.fullmatch(r"[0-9a-f]{64}", binding[key])
                    for key in ("body_id", "body_sha256")))


def _signal_file_unreadable(path):
    """Whether ``path`` is there but cannot be read, as opposed to absent or ended."""
    if path is None:
        return True
    if getattr(path, "question_id", None) is not None:
        return _read_questions_file(Path(path)) is None
    return os.path.lexists(path) and _read_signal_file(path) is None


def message_answer_body(binding, *, current=False):
    """Resolve an action-bound private body; no caller-provided path is ever read.

    A store that is present but cannot be read raises OSError, never the ValueError a
    proved-absent or proved-changed body raises: one failed read is not an end."""
    if not message_binding_valid(binding):
        raise ValueError("message-answer-binding-invalid")
    projection = _read_cache_file()
    if projection is None:
        try:
            os.lstat(_cache_path())
        except FileNotFoundError:
            projection = {}
        except OSError:
            raise OSError("message-answer-storage-unreadable") from None
        else:
            raise OSError("message-answer-storage-unreadable")
    overlay = projection.get("selected_responses", {})
    if not _valid_selected_overlay(overlay):
        raise OSError("message-answer-storage-unreadable")
    entry = overlay.get(binding["body_id"]) or {}
    identity = entry.get("identity") or {}
    text = _message_body(entry.get("response"), bound_bytes=binding["body_bytes"])
    if (entry.get("message_binding") != binding or entry.get("action_id") != binding["action_id"]
            or any(identity.get(key) != binding[key]
                   for key in ("harness", "session_id", "request_id", "question_id"))
            or _message_answer_error(text)
            or hashlib.sha256(text.encode("utf-8")).hexdigest() != binding["body_sha256"]
            or len(text.encode("utf-8")) != binding["body_bytes"]):
        raise ValueError("message-answer-body-missing-or-changed")
    if current:
        signal_path = _signal_path(binding)
        signal = _read(signal_path)
        if not signal and _signal_file_unreadable(signal_path):
            raise OSError("message-answer-storage-unreadable")
        if (not signal or signal.get("id") != binding["request_id"]
                or signal.get("harness") != binding["harness"]
                or signal.get("session_id") != binding["session_id"]
                or signal.get("sequence") != binding["sequence"]
                or signal.get("lifecycle") != "open"):
            raise ValueError("message-question-no-longer-current")
        if message_way(signal) is None:
            # One failed lineage read only defers, exactly like the unreadable
            # signal file above: the pending answer is preserved, not refused.
            raise OSError("message-answer-storage-unreadable")
    return text


def _answer_attachment_current(attachment, envelope, taken_by=None):
    """True / False / None as ``session_shell.answer_attachment_current``: proved
    current, proved changed, or could not be read this once. ``taken_by``: the window
    now taking a closed window's question on, which that question never belonged to."""
    if attachment is None:
        return True  # Ordinary full-SID questions/queue keep their own contract.
    if not isinstance(attachment, dict):
        return False
    window = (attachment.get("harness"), attachment.get("sid"))
    asker = (envelope.get("harness"), envelope.get("session_id"))
    message = envelope.get("question_id") == "message-response"
    if window != asker and not (message and (window == taken_by or window in (message_way(envelope) or ()))):
        return False
    from session_shell import answer_attachment_current
    current = answer_attachment_current(attachment)
    if current is False and message and window == asker:
        # The asking window closed: an answer bound to it goes on with a seat that was handed on, once that
        # session's end is proved; until then it waits.
        way = message_way(envelope)
        if way is None or len(way) > 1:
            return message_holder(envelope) not in (None, asker) or None
    return current


def message_answer_submission_current(binding):
    """First-write permission only; exact consumption/ACK does not use this."""
    if not message_binding_valid(binding):
        return False
    envelope = {key: binding[key] for key in ("harness", "session_id", "request_id", "question_id")}
    envelope["turn_id"] = None
    entry = _selected_entry(envelope)
    return bool(entry and entry.get("message_binding") == binding
                and _answer_attachment_current(entry.get("answer_attachment"), envelope))


def answer_on_its_way(binding):
    """Whether this exact answer is still ``submitted``: sent, and neither received nor given back."""
    if not message_binding_valid(binding):
        return False
    entry = _selected_entry({**{key: binding[key] for key in ("harness", "session_id", "request_id", "question_id")},
                             "turn_id": None})
    return bool(entry and entry.get("state") == "submitted" and entry.get("message_binding") == binding)


def _missed_answer(entry):
    """The answer the person's last pick gave when it never reached its session (``NOT_RECEIVED``), else None."""
    reason = (entry.get("result") or {}).get("reason") if entry else None
    if not reason or entry.get("state") != "open" or entry.get("action_id"):
        return None
    from session_notice import NOT_RECEIVED
    return (entry.get("response") or {}) if reason == NOT_RECEIVED else None


def _settled_waits(value):
    """The waits a completion settled, as the shared cache records them (``id`` and ``at``)."""
    rows = value.get("settled_waits") if isinstance(value, dict) else None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
            and isinstance(row.get("at"), (int, float)) and not isinstance(row.get("at"), bool)
            and math.isfinite(row["at"])] if isinstance(rows, list) else []


def _settle_published_wait(wait_id):
    """Drop one answered wait from the published views at once (correction 3, 11-13).

    The collection leaves an answered message question out (``read_signals``); until it runs
    again the cache kept the wait, so the panel and Fleet still counted and showed it. Only
    that exact id goes; every other row and count stays as published. The id and the time
    are kept in the shared cache, so a collection read before this completion never
    publishes it again, even when its source cannot be read then (review 1597-r3). Best
    effort: a later collection writes the same result.
    """
    try:
        with _cache_write_lock():
            value = _projection_or_new()
            if value:
                settled = [row for row in _settled_waits(value) if row["id"] != wait_id]
                value["settled_waits"] = [*settled, {"id": wait_id, "at": time.time()}][-_SETTLED_WAITS_MAX:]
            if value and any(row.get("id") == wait_id for row in value.get("items", ()) if isinstance(row, dict)):
                value["items"] = [row for row in value["items"] if not isinstance(row, dict) or row.get("id") != wait_id]
                by_session = value.get("by_session") if isinstance(value.get("by_session"), dict) else {}
                value["by_session"] = {key: [ref for ref in refs if ref != wait_id]
                                       for key, refs in by_session.items()
                                       if isinstance(refs, list) and any(ref != wait_id for ref in refs)}
                counts = wait_counts(value["items"])
                value.update(total=counts["total"], older=counts["older"], stale_total=counts["older"],
                             ownerless=counts["ownerless"],
                             unattributed=[ref for ref in value.get("unattributed", ()) if ref != wait_id])
            if value:
                _write_cache_value(value)
            fleet = _read_fleet_file()
            if fleet and any(row.get("id") == wait_id for row in fleet["items"] if isinstance(row, dict)):
                fleet["items"] = [row for row in fleet["items"] if not isinstance(row, dict) or row.get("id") != wait_id]
                counts = wait_counts(fleet["items"])
                fleet.update(total=counts["total"], older=counts["older"], ownerless=counts["ownerless"],
                             unattributed=[ref for ref in fleet.get("unattributed", ()) if ref != wait_id])
                _write(_fleet_cache_path(), fleet)
    except (OSError, ValueError, TypeError):
        pass


def _publish_registered(signals):
    publish_registered_waits([
        {"id": signal["id"], "source": "S4", "kind": "message", "since": signal["since"],
         "attribution": "exact", "stale": False, "owner_state": "live", "window": signal.get("window"),
         "owner": {key: signal[key] for key in ("harness", "session_id", "seat_key")}}
        for signal in signals])


def _refresh_message_rows(rows, read, *, now, owner_liveness):
    """Keep reobserved messages and their original publication timestamps."""
    from human_gate_observation import reobserve_message_waits

    signals, published_at = [], {}
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != "S4" or row.get("kind") != "message":
            continue
        source_state, signal = _observe_wait_source(row, read)
        if source_state == "open":
            signals.append(signal)
            published_at[row["id"]] = row.get("published_at")
    try:
        current = reobserve_message_waits(signals, now=now, owner_liveness=owner_liveness)
    except Exception:  # noqa: BLE001 - publish the gate even when the old messages cannot be observed
        return []
    refreshed = []
    for item in current:
        row = _projection_row(item)
        timestamp = published_at[row["id"]]
        if timestamp is not None:
            row["published_at"] = timestamp
        refreshed.append(row)
    return refreshed


def publish_registered_waits(items, *, owner_liveness=None):
    """Add registered waits before the next whole collection, pairing with settlement.

    Recheck messages under the cache lock, reading each owner's file once per bundle.
    The caller holds the frame gate transition lock for its exact S2 row.
    ``published_at`` lets an already-started collection keep those rows."""
    if not items:
        return
    try:
        with _cache_write_lock():
            value, fleet = _projection_or_new(), _read_fleet_file()
            if not value or not isinstance(value.get("items"), list):
                return
            now = time.time()
            read = {}
            bootstrap = (any(item["source"] == "S2" for item in items)
                         and not 0 <= now - value["observed_at"] <= _DISPLAY_TTL)
            if bootstrap:
                # Observe the message sources and their current holders and age.
                # Keep their original publication timestamps for any in-progress
                # collection. The rest of the expired observation stays expired.
                current_messages = _refresh_message_rows(
                    value["items"], read, now=now, owner_liveness=owner_liveness)
                value = {key: value[key] for key in ("schema_version", "selected_responses",
                         "closed_questions", "settled_waits") if key in value}
                value.update(observed_at=now, complete=False, items=current_messages)
                fleet = {"schema_version": 1, "observed_at": now, "complete": False,
                         "items": [_fleet_row(row) for row in current_messages]}
            have = {row.get("id") for row in value["items"] if isinstance(row, dict)}
            settled = {row["id"] for row in _settled_waits(value)}
            rows = []
            for item in items:
                if item["id"] in have:
                    continue
                current = (item["id"] not in settled if item["source"] == "S2" else
                           _message_source_state(item, read) == "open")
                if current:
                    rows.append(dict(_projection_row(item), published_at=time.time()))
                    have.add(item["id"])
            if rows:
                value["items"] += rows
                sent = _answers_in_transit(value.get("selected_responses"), value.get("observed_at"))
                _mark_answers(value, sent)
                if _write_cache_value(value) and fleet:
                    fleet["items"] += [_fleet_row(row) for row in rows]
                    _mark_answers(fleet, sent, private=False)
                    _write(_fleet_cache_path(), fleet)
    except Exception:  # noqa: BLE001 - best effort (a damaged board too): the next collection publishes the same rows
        pass


def _complete_message_locked(signal, text, actor, *, sequence, action_id=None, verified=False, answer_values=(),
                             chosen=0):
    """Source seat lock held; completion is independent of the transport claim.

    ``chosen``: the first values are that many choices of a several-choice question (12-11); the
    record then keeps them all (``answers``; ``answer`` reads them joined) and a value after them as
    its ``note``."""
    if (not isinstance(text, str) or not text.strip() or signal.get("lifecycle") != "open"
            or sequence < signal["sequence"]
            or not verified and message_holder(signal) != (signal["harness"], signal["session_id"])):
        return False
    # A physical prompt bumps the sequence; a courier consumes the question's
    # exact recorded sequence. No late old prompt may complete a newer question.
    # Claims are made under this same seat lock, so this read, before the source
    # write, is the one that decides: a prompt never ends an answer already chosen.
    if action_id is None and _message_claim_open(signal):
        return False
    completion = {"actor": actor, "action_id": action_id, "at": time.time(),
                  "answer_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    if not signal["detail"]["questions"][0].get("is_secret"):
        if chosen and answer_values:
            completion["answers"] = list(answer_values[:chosen])
            completion["answer"] = " · ".join(completion["answers"])
            if len(answer_values) > chosen:
                completion["note"] = answer_values[chosen]
        else:
            completion["answer"] = answer_values[0] if answer_values else text
            if len(answer_values) == 2:
                completion["note"] = answer_values[1]
    signal.update(lifecycle="answered", completion=completion)
    _write_message(signal)
    _settle_published_wait(signal["id"])
    envelope = _message_envelope(signal)
    entry = _selected_entry(envelope) or {"draft": "", "state": "open"}
    entry["source_terminal"] = True
    if not entry.get("action_id") or entry.get("action_id") == action_id:
        entry.update(state="applied", draft="", transport_settled=True,
                     result={"status": "applied", "completion": actor, "progress": "unknown"})
    # Source completion is durable even if this projection write fails. The
    # same exact ACK (or source re-read) repairs the overlay without a resend.
    _store_selected_entry(envelope, entry)
    return True


def answer_reached_holder(binding, recipient):
    """Whether ``recipient`` is a session this answer's question belonged to, by its seat or by taking it on
    (``answer_taker``). An unread lineage is OSError: retried."""
    reached = (recipient.get("harness"), recipient.get("session_id"))
    if reached == (binding["harness"], binding["session_id"]):
        return True
    way = message_way(binding)
    if way is not None and reached not in way and (taker := answer_taker(binding)):
        way = message_way(dict(zip(("harness", "session_id"), taker)))
    if way is None:
        raise OSError("message-answer-storage-unreadable")
    return reached in way


def complete_message_answer(receipt, recipient):
    """Called ONLY after peer_obligations verified exact native consumption.

    The immutable receipt and selected claim agree on every binding field. An
    ACK for an old action records delivery, but cannot win a second completion.
    """
    binding = receipt.get("answer_binding")
    text = message_answer_body(binding)
    if not answer_reached_holder(binding, recipient):
        raise ValueError("message-answer-recipient-changed")
    import session_tidy as tidy
    with tidy.seat_lock(binding["seat_key"]):
        signal = _read(_signal_path(binding))
        exact = (signal and signal.get("id") == binding["request_id"]
                 and signal.get("harness") == binding["harness"]
                 and signal.get("session_id") == binding["session_id"]
                 and signal.get("sequence") == binding["sequence"])
        identity = {key: binding[key] for key in ("harness", "session_id", "request_id", "question_id")}
        envelope = {**identity, "turn_id": None}
        entry = _selected_entry(envelope)
        if entry is None or entry.get("message_binding") != binding:
            raise ValueError("message-answer-claim-lost")
        if exact and signal.get("lifecycle") == "open":
            import session_notice
            consumed = session_notice.receipt_digest(receipt)
            if (entry.get("result") or {}).get("question_receipt") != consumed:
                # Persist exact consumption before source application. A later
                # normal pass can finish this same accepted answer even after
                # its original process exits.
                entry.update(state="received", result={"transport": "received",
                             "status": "received", "question_receipt": consumed})
                if not _store_selected_entry(envelope, entry):
                    raise OSError("message-answer-receipt-storage-unavailable")
            _complete_message_locked(signal, text, "fleet", sequence=binding["sequence"],
                                     action_id=binding["action_id"], verified=True,
                                     answer_values=_message_answer_values(entry["response"]),
                                     chosen=len(_message_picked(entry["response"]) or ()))
            entry = _selected_entry(envelope) or entry
        won = bool(exact and (signal.get("completion") or {}).get("action_id") == binding["action_id"])
        status = "applied" if won else (
            "answered-elsewhere" if not exact or signal.get("lifecycle") != "open" else "received")
        entry.update(state="applied" if won else "received", draft="", transport_settled=True,
                     source_terminal=bool(not exact or signal.get("lifecycle") != "open"),
                     result={"transport": "received", "status": status,
                             "progress": "unknown"})
        if not _store_selected_entry(envelope, entry):
            raise OSError("message-answer-result-storage-unavailable")
    return won


def _queue_message_decision(signal):
    completion = signal.get("completion") or {}
    if (signal.get("mode") != "message" or not completion.get("answer")
            or completion.get("decision_queued")
            or signal["detail"]["questions"][0].get("is_secret")):
        return
    try:
        import tidy_decisions as decisions
        question = signal["detail"]["questions"][0]
        saved = decisions.save_pending(decisions.make_payload(
            question["question"], completion.get("answers") or [completion["answer"]], options=question["choices"],
            note=completion.get("note", ""), cwd=signal.get("cwd"),
            origin={"kind": "message-question", "harness": signal["harness"],
                                         "session_id": signal["session_id"], "request_id": signal["id"]}))
        if saved:
            _amend_message(signal, lambda row: row["completion"].update(decision_queued=True))
    except Exception:
        pass  # Memory never reverses the accepted answer; normal reads can retry.


# What a question about handed pages (`questions ask --about`) has yet to tell Cairn (`cairn_register.told`): how it
# stands, for a week from then, and what did not go no sooner than five minutes after it was last tried.
_CAIRN_STATES = {"open": "asked", "answered": "answered", "cancelled": "withdrawn"}
CAIRN_AGAIN_SECONDS = 300.0
CAIRN_GIVES_UP_SECONDS = 7 * 86400.0


def _owed_to_cairn(row):
    """``[(row, its state, page)]`` for each page it is about that Cairn has not heard this state of."""
    state = _CAIRN_STATES.get(row.get("lifecycle"))
    if not row.get("about") or not state or time.time() - stands_since(row) > CAIRN_GIVES_UP_SECONDS:
        return []
    return [(row, state, page) for page in row["about"] if page.get("told") not in (state, "unknown")]


def owed_to_cairn():
    """The same of every session's questions, whoever holds them now."""
    return [owed for path in _question_files() for row in (_read_questions_file(path) or {}).values()
            for owed in _owed_to_cairn(row)]


def note_told(row, page, state):
    """Cairn heard ``state`` of this question for this page (``unknown``: it has no such page, and is told no more)."""
    def change(current):
        for kept in current.get("about") or ():
            if kept["registration_id"] == page["registration_id"]:
                kept["told"] = state
    _amend_message(row, change)


def owed_key(owed):
    row, state, page = owed
    return " ".join((row["id"], page["registration_id"], state))


def _tell_cairn(owed):
    """Start the one process that tells Cairn, and wait for nothing of it.

    It holds ``cairn-told.lock`` as long as it runs, so there is one at a time. The file says when each thing owed
    was last tried: something new goes at once, the rest together once their time has come, whatever ended the last try."""
    try:
        fd = os.open(state_root() / "cairn-told.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                tried = dict(json.loads(os.pread(fd, _CACHE_MAX_BYTES, 0)))
            except (ValueError, TypeError):
                tried = {}
            now = time.time()

            def due(listed):
                return any(not 0 <= now - tried.get(owed_key(one), 0) < CAIRN_AGAIN_SECONDS for one in listed)
            # (read again under the lock: the process that just let go of it may have told this very thing)
            if not due(owed) or not due(owed := owed_to_cairn()):
                return
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps({owed_key(one): now for one in owed}).encode(), 0)
            end_with_test(subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().with_name("cairn_register.py")), "__told", str(fd)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=state_root(),
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, start_new_session=True, pass_fds=(fd,)))
        finally:
            os.close(fd)
    except (OSError, subprocess.SubprocessError):       # one is telling now, or it cannot start: a later pass looks again
        pass


def flush_message_decisions():
    """Normal receiver/hook boundary, after their seat and peer locks are released: answers go to memory, and how a
    question about a handed page stands goes to Cairn."""
    try:
        paths = tuple(state_root().glob("*.json"))
    except OSError:
        return
    owed = []
    for path in paths:
        if path.name.endswith(_QUESTIONS_SUFFIX):
            for signal in (_read_questions_file(path) or {}).values():
                if signal.get("completion"):
                    _queue_message_decision(signal)
                owed += _owed_to_cairn(signal)
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", path.stem):
            continue
        signal = _read(path)
        if signal and signal.get("completion"):
            _queue_message_decision(signal)
    if owed:
        _tell_cairn(owed)


def _submit_message(envelope, portable, action_id, *, answer_attachment=None, recorded_by=None, taken_by=None):
    import session_tidy as tidy
    import session_notice as notice
    questions = (envelope.get("detail") or {}).get("questions") if isinstance(envelope.get("detail"), dict) else None
    portable, error = _message_several(questions[0] if isinstance(questions, list) and questions else None, portable)
    if error:
        return _selected_invalid_response(envelope, error)
    text = _message_body(portable)
    error = _message_answer_error(text)
    if error:
        return _selected_invalid_response(envelope, error)
    if taken_by is not None:
        # Only a closed window's question is taken on; one opened again meanwhile has its question back.
        liveness = settled_liveness()
        holder = message_holder(envelope, liveness=liveness)
        observed = liveness(*holder) if holder else "unknown"
        if observed != "ended":
            return _selected_invalid_response(envelope, ASKER_OPEN if observed == "live" else ASKER_UNVERIFIED)
        portable = {**portable, "taker": dict(zip(("harness", "session_id"), taken_by))}
    native = envelope["native_ref"]
    with tidy.seat_lock(native["seat_key"]):
        signal = _message_source(envelope)
        if not signal or signal.get("lifecycle") != "open":
            return _selected_fallback(envelope, "message-question-no-longer-current")
        if message_way(signal) is None:
            return _selected_fallback(envelope, "message-question-incarnation-unreadable")
        options = {"answer_attachment": answer_attachment} if answer_attachment is not None else {}
        claimed, entry = _claim_selected_action(envelope, action_id, portable, **options)
        if not claimed:
            return read_selected_request(envelope)
        # The session that holds the question recorded this answer itself (the person answered there):
        # the question closes here and nothing is delivered back to it. A failed write falls through
        # to the delivery below, which completes the same claim on receipt.
        if recorded_by is not None and recorded_by == message_holder(signal):
            try:
                closed = _complete_message_locked(signal, text, "session", sequence=signal["sequence"],
                    action_id=action_id, verified=True, answer_values=_message_answer_values(portable),
                    chosen=len(_message_picked(portable) or ()))
            except (OSError, ValueError, TypeError, RuntimeError):
                closed = False
            if closed:
                return {**envelope, "state": "applied", "action_id": action_id, "draft": "", "actions": [],
                        "result": {"status": "applied", "completion": "session", "progress": "unknown"}}
    # No source/selected locks across carrier/pending writes or native calls.
    binding = entry["message_binding"]
    try:
        record = notice.notify(signal["harness"], signal["session_id"],
            key="question-answer:" + signal["id"], subject="Question answer", text=text,
            required_action="read-question-answer", exact_text=True, answer_binding=binding, taker=taken_by)
        if record is None and taken_by is not None and _release_unsubmitted_selected_action(
                envelope, action_id, {"status": "not-sent", "reason": ANSWER_NOT_MADE}):
            return _selected_invalid_response(envelope, ANSWER_NOT_MADE)    # (`notify` wrote nothing: it cannot go twice)
        state = "submitted" if record else "unknown"
        result = {"status": state, "transport": "queued" if record else "unknown",
                  "progress": "unknown"}
    except ValueError as exc:
        state, result = "unknown", {"reason": "message-answer-delivery-unconfirmed"}
        if str(exc) == "message-question-no-longer-current":
            # notify's exact-text check precedes every carrier write. A physical
            # answer that won here leaves no ambiguous transmission to retain.
            with tidy.seat_lock(native["seat_key"]):
                completed = _message_source(envelope)
                if completed and (completed.get("completion") or {}).get("actor") == "direct":
                    state = "cancelled"
                    result = {"status": "answered-elsewhere", "transport": "not-sent", "progress": "unknown"}
                    entry.update(source_terminal=True, transport_settled=True, draft="")
    except (OSError, RuntimeError):
        state, result = "unknown", {"reason": "message-answer-delivery-unconfirmed"}
    entry.update(state=state, result=result)
    if not _store_selected_entry(envelope, entry):
        state, result = "unknown", {"reason": "response-result-storage-unavailable"}
    # A synchronous receiver may already have settled this claim during notify.
    latest = _selected_entry(envelope) or entry
    return {**envelope, "state": latest.get("state", state), "action_id": action_id,
            "result": latest.get("result", result), "draft": latest.get("draft", ""), "actions": []}


def write_signal(value: dict) -> bool:
    """Write a previously validated signal without running notification work."""
    if not isinstance(value, dict) or not value.get("seat_key") or not value.get("id"):
        return False
    try:
        prior = _read(_signal_path(value))
        # An explicit question owns this prompt, including after its completion.
        # A later Stop marker is only an observation, never its replacement.
        if (prior and prior.get("mode") == "message" and value.get("mode") != "message"
                and prior.get("harness") == value.get("harness")
                and prior.get("session_id") == value.get("session_id")
                and (prior.get("lifecycle") == "open"
                     or prior.get("sequence", 0) >= value.get("sequence", 0))):
            return False
        if value.get("mode") != "message":
            rows, state = message_questions(value.get("harness"), value.get("session_id"))
            if state != "ok" or any(row.get("seat_key") == value["seat_key"] and (
                    row.get("lifecycle") == "open" or row.get("sequence", 0) >= value.get("sequence", 0))
                    for row in rows.values()):
                return False
        _write_signal_source(value)
        return True
    except (OSError, ValueError, TypeError):
        return False


def remove_signal_if_current(value: dict) -> bool:
    """Remove this exact observer's signal, preserving any replacement."""
    if not isinstance(value, dict) or not value.get("seat_key") or not value.get("id"):
        return False
    path = _signal_path(value)
    try:
        current = _read(path)
        if current is None or current.get("id") != value.get("id"):
            return False
        _remove_signal_source(current, path)
        return True
    except OSError:
        return False


def signal_is_current(value: dict) -> bool:
    """Return whether this exact S4 item is still open for its seat."""
    if not isinstance(value, dict) or not value.get("seat_key") or not value.get("id"):
        return False
    current = _read(_signal_path(value))
    return current is not None and current.get("id") == value.get("id")


def notify_signal(value: dict) -> None:
    """Run registration side effects after the caller has released seat locks."""
    _notify_item(value, boundary="registered")
    _request_producer()


def open_signal(harness: str, session_id: str, seat_key: str, text: str, *,
                sequence: int = 0, now: float | None = None) -> bool:
    """Unconditional convenience writer for callers without a sequence fence."""
    value = signal_value(harness, session_id, seat_key, text, sequence=sequence, now=now)
    if value is None or not write_signal(value):
        return False
    notify_signal(value)
    return True


_PROMPT_CHOICE_NUMBER = re.compile(r"([0-9]{1,2})\s*번?")
# Several choice numbers typed at once (12-11): `1,3`, `1 3`, `1, 3번`, `1번 3번`.
_PROMPT_CHOICE_NUMBERS = re.compile(r"[0-9]{1,2}\s*번?(?:\s*[,，、]\s*|\s+)[0-9]{1,2}\s*번?"
                                    r"(?:(?:\s*[,，、]\s*|\s+)[0-9]{1,2}\s*번?)*")


def _prompt_choice_key(text):
    return re.sub(r"[\s.。]+$", "", text.strip()).casefold()


def message_prompt_answer(signal, text):
    """The answer a physical prompt gives this message question, or None.

    Deterministic and closed when unsure: a question without choices takes the
    whole input; one with choices takes only one in-range choice number ("2",
    "2번", "2.") or a choice's own wording (edge spaces, case, final period).
    One where several may be chosen (12-11) also takes several in-range numbers
    ("1,3", "1 3", "1, 3번") and gives the list of those choices (one alone too).
    Anything else is an ordinary prompt and leaves the question open."""
    if not isinstance(text, str) or not text.strip():
        return None
    question = signal["detail"]["questions"][0]
    choices = question.get("choices") or []
    if not choices:
        return text
    key = _prompt_choice_key(text)
    several = question.get("multi") is True
    if several and _PROMPT_CHOICE_NUMBERS.fullmatch(key):
        numbers = {int(number) for number in re.findall(r"[0-9]{1,2}", key)}
        if all(1 <= number <= len(choices) for number in numbers):
            return [choices[number - 1] for number in sorted(numbers)]
        return None
    picked = {index for index, choice in enumerate(choices) if _prompt_choice_key(choice) == key}
    number = _PROMPT_CHOICE_NUMBER.fullmatch(key)
    if number and 1 <= int(number.group(1)) <= len(choices):
        picked.add(int(number.group(1)) - 1)
    if len(picked) != 1:
        return None
    return [choices[picked.pop()]] if several else choices[picked.pop()]


def message_answer_pending(signal):
    """A Fleet/CLI answer is claimed and not yet settled; it, not a later prompt, is the answer.

    An unreadable claim record is not "no claim": this prompt then registers no
    automatic answer, the question and any claim stay as they are, and the next
    readable prompt or the claim's own delivery decides."""
    return _message_claim_open(signal)


def _message_claim_open(signal):
    entry, known = _selected_lookup(_message_envelope(signal))
    if not known:
        return True
    entry = entry or {}
    return bool(entry.get("action_id")) and not entry.get("source_terminal")


def close_signal(seat_key: str, *, sequence: int | None = None,
                 harness: str | None = None, session_id: str | None = None,
                 answer: str | None = None) -> bool:
    """Close only this exact seat, and never let an older input clear a newer wait.

    A body-display marker at the seat is removed. A message question takes this input only
    when it is the one open question at this seat with no answer on its way; with two or more,
    a number, a choice's words or a sentence is an ordinary prompt.

    A question only a reply raised (``REPLY_ORIGIN``) counts there too, but takes only input that names
    one of its choices; otherwise it is withdrawn, for the person has spoken in the window."""
    value = {"seat_key": seat_key, "harness": harness, "session_id": session_id}
    path = _signal_path(value)
    if path is None and _seat_signal_paths(seat_key):
        return False
    try:
        current = _read(path) if path is not None else None
        if current is not None and current.get("mode") != "message":
            if ((harness is not None and current.get("harness") != harness)
                    or (session_id is not None and current.get("session_id") != session_id)):
                return False
            if sequence is not None and int(current.get("sequence", 0)) > int(sequence):
                return False
            _remove_signal_source(current, path)
            return True
        if harness is None or session_id is None or sequence is None:
            return current is None
        # The prompt hook already owns the source seat lock. Receipt callers
        # acquire it in complete_message_answer instead.
        opened = seat_open_messages(harness, session_id, seat_key)
        if not opened:
            return opened is not None
        unanswered = [row for row in opened if not message_answer_pending(row)]
        taker = unanswered[0] if len(unanswered) == 1 else None
        if taker and taker.get("origin") == REPLY_ORIGIN and not taker["detail"]["questions"][0].get("choices"):
            taker = None                    # any words would do: they are the person's next request, not its answer
        answer = message_prompt_answer(taker, answer) if taker else None
        for row in unanswered:
            if row.get("origin") == REPLY_ORIGIN and (row is not taker or answer is None):
                with suppress(OSError, ValueError, TypeError):
                    _withdraw_message(row["id"], row, {"actor": "direct"}, seat_locked=True)
        if isinstance(answer, list):        # the choices of a several-choice question, typed by number
            return _complete_message_locked(taker, " · ".join(answer), "direct", sequence=sequence,
                                            answer_values=answer, chosen=len(answer))
        return answer is not None and _complete_message_locked(taker, answer, "direct", sequence=sequence)
    except (OSError, ValueError, TypeError):
        return False


# memory-system D-55a (12-16): a prompt that answers this session's own registered question is
# searched with that question. The answer alone ("1", "최신 운영 사본으로 격리 복원 시험 진행") lacks
# the service and the operation the question named, so the lesson about them never came up.
RECALL_DIRECT_SECONDS = 120.0
_RECALL_QUESTION_CHARS = 1200
_RECALL_ANSWER_CHARS = 4000
_RECALL_SHORT_ANSWER = 200
RECALL_NOTICE_CHARS = 16000     # a longer text is no runtime notice (a real one is far shorter)


def question_line(question):
    """A question's words on one bounded line."""
    return " ".join(str(question or "").split())[:_RECALL_QUESTION_CHARS]


def _recall_text(question, answer):
    """The search text: the question, then the chosen answer, each on one bounded line.

    A long free answer is new words of its own: it goes first, so the probe's bounded term list
    keeps them, and the question follows."""
    asked = question_line(question)
    chosen = " ".join(str(answer or "").split())[:_RECALL_ANSWER_CHARS]
    if len(chosen) > _RECALL_SHORT_ANSWER:
        return (chosen + "\n" + asked).strip()
    return (asked + "\n" + chosen).strip()


def _first_question(signal):
    detail = signal.get("detail") if isinstance(signal, dict) else None
    questions = detail.get("questions") if isinstance(detail, dict) else None
    first = questions[0] if isinstance(questions, list) and questions else None
    return first if isinstance(first, dict) else None


def _own_words(question, values):
    """Whether any of an answer's values is words the person wrote: not one of the question's choices,
    the same split as ``_message_several`` (memory-system D-109). Only the record's values are compared;
    nothing is read from what the words say. False when the choices do not read."""
    choices = question.get("choices")
    if not isinstance(choices, list) or any(not isinstance(choice, str) for choice in choices):
        return False
    offered = {choice.strip() for choice in choices}
    return any(isinstance(value, str) and value.strip() and value.strip() not in offered
               for value in values or ())


def _verified_answer_recall(harness, session_id, binding, own_words=None):
    """``"secret"``, the search text, or None for one sealed answer binding of a verified notice.
    ``own_words`` (a list) gets one entry when that current answer holds words the person wrote
    (``_own_words``).

    The binding must be of a question this recipient held and name its exact record (id, asker, sequence),
    and its answer must still be the question's answer: the selected claim of an open question,
    or the completion with the same action of an answered one. Anything else is None."""
    if (not message_binding_valid(binding)
            or not answer_reached_holder(binding, {"harness": harness, "session_id": session_id})):
        return None
    signal = _read(_signal_path(binding))
    question = _first_question(signal)
    if (not question or signal.get("mode") != "message" or signal.get("id") != binding["request_id"]
            or signal.get("harness") != binding["harness"] or signal.get("session_id") != binding["session_id"]
            or signal.get("sequence") != binding["sequence"]):
        return None
    if question.get("is_secret"):
        return "secret"
    lifecycle = signal.get("lifecycle")
    completion = signal.get("completion") if isinstance(signal.get("completion"), dict) else {}
    if lifecycle == "answered":
        if completion.get("action_id") != binding["action_id"] or not isinstance(completion.get("answer"), str):
            return None
        answer = completion["answer"]
        chosen = completion.get("answers")
        values = [*(chosen if isinstance(chosen, list) else [answer]), completion.get("note")]
    elif lifecycle == "open":
        if not message_answer_submission_current(binding):
            return None
        try:
            answer = message_answer_body(binding)
        except (OSError, ValueError):
            return None
        # The body joins a choice and a note into one text; the claim keeps them apart.
        claim = _selected_entry(_message_envelope(signal)) if own_words is not None else None
        values = (_message_answer_values(claim.get("response"))
                  if claim and claim.get("message_binding") == binding else None)
    else:
        return None
    if own_words is not None and _own_words(question, values):
        own_words.append(True)
    return _recall_text(question.get("question") or signal.get("question"), answer)


def _joined_answer(answer):
    return " · ".join(answer) if isinstance(answer, list) else answer


def _direct_answer_recall(harness, session_id, prompt, now):
    """The question this physical prompt answers, under ``close_signal``'s own rule, whether the
    prompt hook already closed it or not (Claude runs the two hooks side by side).

    Open: the one unanswered question at its seat takes this prompt (``message_prompt_answer``).
    Closed: answered ``direct`` within ``RECALL_DIRECT_SECONDS`` with this prompt's answer
    (``answer_sha256``). Exactly one such question, or none. ``"secret"`` when any question that
    takes it is secret; an open secret question counts even beside another one, with an answer on
    its way, or when that state does not read. ``"unreadable"`` when the session's question file is
    there but cannot be read."""
    rows, state = message_questions(harness, session_id)
    if state != "ok":
        return "unreadable"     # it may hold a secret question this prompt answers
    if not rows:
        return None
    found, seats = [], {}
    for row in rows.values():
        if (not isinstance(row, dict) or row.get("harness") != harness
                or row.get("session_id") != session_id or not _first_question(row)):
            continue
        if row.get("lifecycle") == "open":
            seats.setdefault(row.get("seat_key"), []).append(row)
            continue
        completion = row.get("completion") if isinstance(row.get("completion"), dict) else {}
        at = completion.get("at")
        if (row.get("lifecycle") != "answered" or completion.get("actor") != "direct"
                or not isinstance(at, (int, float)) or isinstance(at, bool)
                or not 0 <= now - at <= RECALL_DIRECT_SECONDS):
            continue
        answer = message_prompt_answer(row, prompt)
        if (answer is not None and completion.get("answer_sha256")
                == hashlib.sha256(_joined_answer(answer).encode("utf-8")).hexdigest()):
            found.append((row, answer))
    for opened in seats.values():
        if any(_first_question(row).get("is_secret") and message_prompt_answer(row, prompt) is not None
               for row in opened):
            return "secret"
        unanswered = [row for row in opened if not message_answer_pending(row)]
        if len(unanswered) == 1:
            answer = message_prompt_answer(unanswered[0], prompt)
            if answer is not None:
                found.append((unanswered[0], answer))
    if any(_first_question(row).get("is_secret") for row, _answer in found):
        return "secret"
    return found[0] if len(found) == 1 else None


def may_answer_secret(harness, session_id, prompt) -> bool:
    """Whether this physical prompt answers a secret question of the session's own, open or just closed by it, or may
    (its question file does not read): no record says such words are the person's to show again."""
    return _direct_answer_recall(harness, session_id, prompt, time.time()) in ("secret", "unreadable")


def answer_recall_query(harness, session_id, prompt, *, origin=None, now=None, own_words=None):
    """What the prompt-time memory probe searches for ``prompt`` (memory-system D-55a).

    ``("search", text)``: the prompt answers this session's own registered question, and the
    text is that question and the chosen answer. ``("skip", "")``: a sealed runtime notice
    that is not an answer, or an answer to a secret question (nothing is searched, so no
    query digest is kept either). ``("undecided", "")``: a read failed, so the prompt may be the
    answer to a secret question; nothing is searched. ``(None, "")``: search the prompt. ``origin`` is
    ``peer-message.prompt_origin`` of the prompt when it carried a sealed transfer, else None.
    ``own_words`` (a list) gets an entry for each sealed current answer that holds words the person
    wrote rather than only the question's choices (``_own_words``, D-109).

    Read-only: no lock is taken and nothing is written, so delivery, ACK, question completion
    and permission stay with their own paths."""
    if (harness not in {"claude", "codex", "opencode"} or not isinstance(prompt, str)
            or not prompt.strip() or not isinstance(session_id, str)
            or _safe_native_ref(session_id) != session_id):
        return None, ""
    try:
        if isinstance(origin, dict):
            kind = origin.get("kind")
            if kind == "runtime-completion":
                return "skip", ""
            if kind != "human-answer":
                return None, ""
            texts = []
            for binding in origin.get("question_answers") or ():
                found = _verified_answer_recall(harness, session_id, binding, own_words)
                if found == "secret":
                    return "skip", ""
                if found:
                    texts.append(found)
            # A sealed notice is never the person's own words: with no current answer it is
            # skipped as every runtime notice was.
            return ("search", "\n".join(texts)) if texts else ("skip", "")
        found = _direct_answer_recall(harness, session_id, prompt, time.time() if now is None else now)
        if found is None:
            return None, ""
        import session_tidy     # only here: most prompts answer no question
        if len(prompt) <= RECALL_NOTICE_CHARS and session_tidy.runtime_turn_source(prompt):
            return None, ""     # runtime blocks alone are no answer from the person (as close_signal reads it)
        if found == "unreadable":
            return "undecided", ""
        if found == "secret":
            return "skip", ""
        row, answer = found
        question = _first_question(row)
        return "search", _recall_text(question.get("question") or row.get("question"), _joined_answer(answer))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "undecided", ""


def _read(path: Path, *, display_reads=None):
    if getattr(path, "question_id", None) is not None:
        row = (_display_read(_read_questions_file, path, display_reads) or {}).get(path.question_id)
        return dict(row) if row else None
    return _display_read(_read_signal_file, path, display_reads)


def _read_signal_file(path):
    try:
        meta = os.lstat(path)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) & 0o077):
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or value.get("schema_version") != 1
                or value.get("source") != "S4" or not isinstance(value.get("question"), str)
                or not value.get("seat_key") or not value.get("id")):
            return None
        return value
    except (OSError, ValueError, TypeError):
        return None


def read_signals(*, now: float | None = None, health: list | None = None, display_reads=None) -> list[dict]:
    """Read valid private signals. This function never creates or changes state.

    Every open message question of a session's file is one signal; a file that cannot be read
    is not "none": ``health`` (when given) receives an S4 ``unknown`` row for it."""
    root = state_root()
    try:
        entries = tuple(root.iterdir())
    except OSError:
        return []
    instant = time.time() if now is None else float(now)
    out = []
    for path in entries:
        if path.suffix != ".json" or path.is_symlink():
            continue
        if path.name.endswith(_QUESTIONS_SUFFIX):
            rows = _display_read(_read_questions_file, path, display_reads)
            if rows is None and health is not None:
                health.append({"source": "S4", "state": "unknown", "reason": "question-file-unreadable"})
            for value in (rows or {}).values():
                if value.get("lifecycle") == "open":
                    out.append(dict(value, stale=wait_fold(value["since"], instant) is not None))
            continue
        value = _read(path, display_reads=display_reads)
        if value is None or not isinstance(value.get("since"), (int, float)):
            continue
        if path != _signal_path(value, display_reads=display_reads):
            continue
        if value.get("mode") == "message" and value.get("lifecycle") != "open":
            continue
        out.append(dict(value, stale=wait_fold(value["since"], instant) is not None))
    return sorted(out, key=lambda item: (item.get("since", 0), item["id"]))


def _owner_projection(item: dict) -> dict:
    """Body-free owner facts a surface needs to place a wait: who answers it now, whether
    that session is observed live, why it is folded, and its route's directory."""
    row = {}
    state = item.get("owner_state")
    if state in OWNER_STATES:
        row["owner_state"] = state
    if item.get("fold") in ("older", "ownerless"):
        row["fold"] = item["fold"]
    registered = item.get("registered_owner")
    if (isinstance(registered, dict) and registered.get("harness") in {"claude", "codex", "opencode"}
            and _safe_native_ref(registered.get("session_id"))):
        row["registered_owner"] = {"harness": registered["harness"],
                                   "session_id": registered["session_id"]}
    cwd = item.get("cwd")
    if isinstance(cwd, str) and cwd.startswith("/") and len(cwd) <= 4096 and "\n" not in cwd:
        row["cwd"] = cwd
    return row


def _message_source_state(item: dict, read: dict | None = None) -> str:
    """What the exact S4 source a collection read says now: ``open`` (still that open
    question), ``ended`` (removed, replaced by its session's next one, or no longer open),
    ``unread`` (not read just now — not the same as ended; the collection's reading stands)
    or ``unchecked`` (no exact source to re-read; the next collection decides). A published
    message row names no seat: its session's file alone is read. ``read`` shares one reading
    per question file across the caller's items (12-08): a map it holds, keyed by
    ``(harness, session_id, seat_key)``, so a bundle's publication reads the file once — the
    file cannot change inside the publication's lock."""
    return _observe_wait_source(item, read)[0]


def _observe_wait_source(item, read=None):
    """Return the source state and the exact record while it is open."""
    # A question that went on with its seat stays in the file of the session that asked it.
    owner = {**(item.get("owner") or {}), **(item.get("registered_owner") or {})}
    if not owner.get("seat_key") and item.get("kind") != "message":
        return "unchecked", None
    try:
        if item.get("kind") == "message":
            key = (owner.get("harness"), owner.get("session_id"), owner.get("seat_key"))
            if read is not None and key in read:
                rows, state = read[key]
            else:
                rows, state = message_questions(owner.get("harness"), owner.get("session_id"),
                                                owner.get("seat_key"))
                if read is not None:
                    read[key] = (rows, state)
            if state != "ok":
                return "unread", None
            if item.get("id") in rows:
                signal = rows[item["id"]]
                return ("open", signal) if signal.get("lifecycle") == "open" else ("ended", None)
            if not owner.get("seat_key"):
                return "unchecked", None
        path = _slot_path({"harness": owner.get("harness"), "session_id": owner.get("session_id"),
                           "seat_key": owner["seat_key"], "id": item.get("id")})
    except (OSError, ValueError, TypeError):
        return "unread", None
    if path is None:
        return "unread", None  # No single exact source to re-read; the next collection decides.
    signal = _read(path)
    if signal is None:
        # `_read` folds a failed read into None; only a source that is gone has ended.
        try:
            os.lstat(path)
        except FileNotFoundError:
            return "ended", None
        except OSError:
            pass
        return "unread", None
    if signal.get("id") != item.get("id") or (
            signal.get("mode") == "message" and signal.get("lifecycle") != "open"):
        return "ended", None
    return "open", signal


def _valid_doers(value):
    """The bounded ``session_doers`` map, or {} (display detail never crowds question truth out)."""
    if not isinstance(value, dict) or len(value) > _SESSION_DOERS:
        return {}
    kept = {}
    for key, doer in value.items():
        if (isinstance(key, str) and "\0" in key and len(key) <= 300 and isinstance(doer, dict)
                and all(name in ("model", "effort", "repo") and isinstance(text, str) and len(text) <= 64
                        and text.isprintable() for name, text in doer.items())):
            kept[key] = dict(doer)
    return kept


def _valid_peers(value):
    """The bounded ``session_peers`` map (who supervises whom, by Fleet number and harness), or {}."""
    if not isinstance(value, dict) or len(value) > _SESSION_DOERS:
        return {}
    pair = lambda item: (isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) and len(x) <= 32 and x.isprintable() for x in item))
    kept = {}
    for key, entry in value.items():
        if (isinstance(key, str) and "\0" in key and len(key) <= 300 and isinstance(entry, dict)
                and isinstance(entry.get("tag"), str) and len(entry["tag"]) <= 32
                and all(isinstance(entry.get(name), list) and len(entry[name]) <= 16 and all(pair(i) for i in entry[name])
                        for name in ("supervisors", "targets"))):
            kept[key] = {"tag": entry["tag"], "supervisors": entry["supervisors"], "targets": entry["targets"]}
    return kept


def _valid_shells(value):
    """The bounded ``session_shells`` map (each displayed session's SHELL box rows), or {}. Past its share of the
    cache a session's rows are left out, not every session's."""
    if not isinstance(value, dict) or len(value) > _SESSION_DOERS:
        return {}
    text = lambda x: x is None or isinstance(x, str) and len(x) <= 320 and x.isprintable()
    number = lambda x: x is None or isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
    row_ok = lambda r: (isinstance(r, dict) and r.get("state") in ("running", "done", "unknown") and isinstance(r.get("failed"), bool)
                        and all(text(r.get(k)) for k in ("description", "command", "kind", "cell", "output"))
                        and all(number(r.get(k)) for k in ("exit", "started_at", "completed_at", "elapsed_s"))
                        and isinstance(r.get("tail"), list) and len(r["tail"]) <= 3 and all(isinstance(x, str) and text(x) for x in r["tail"]))
    kept, room = {}, _CACHE_MAX_BYTES // 8
    for key, rows in value.items():
        if (isinstance(key, str) and "\0" in key and len(key) <= 300 and isinstance(rows, list)
                and 0 < len(rows) <= 12 and all(map(row_ok, rows)) and len(json.dumps(rows)) <= room):
            kept[key], room = rows, room - len(json.dumps(rows))
    return kept


def _valid_scheduled(value):
    """The bounded ``session_scheduled`` map (each displayed session's SCHEDULED box rows), or {}."""
    if not isinstance(value, dict) or len(value) > _SESSION_DOERS:
        return {}
    text = lambda x: isinstance(x, str) and len(x) <= 320 and x.isprintable()
    number = lambda x: x is None or isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
    states = ("scheduled", "ran", "failed", "cancelled", "unknown")

    def row_ok(r):
        return (isinstance(r, dict) and r.get("state") in states and isinstance(r.get("failed"), bool)
                and all(text(r.get(k)) for k in ("id", "name", "source", "evidence"))
                and (r.get("tag") is None or text(r.get("tag")) and len(r["tag"]) <= 16)
                and number(r.get("at")))

    kept, room = {}, _CACHE_MAX_BYTES // 8
    for key, rows in value.items():
        if (isinstance(key, str) and "\0" in key and len(key) <= 300 and isinstance(rows, list)
                and 0 < len(rows) <= 12 and all(map(row_ok, rows)) and len(json.dumps(rows)) <= room):
            kept[key] = [{"id": r["id"], "name": r["name"], "state": r["state"], "at": r["at"],
                          "tag": r["tag"], "source": r["source"], "evidence": r["evidence"],
                          "failed": r["failed"]} for r in rows]
            room -= len(json.dumps(rows))
    return kept


_RESOURCE_HOSTS, _RESOURCE_GPUS = 8, 16
# 12-11 (the design's "GPU 값을 읽지 못한 호스트는 `?` 칸 대신 그 까닭 한 마디"): why a host's GPU values were not read: it could not be reached
# (`host`), its driver and library do not match (`driver`, the probe's `nvml-driver-mismatch`), or its GPUs were not observed otherwise (`gpu`).
_RESOURCE_UNREAD = ("host", "driver", "gpu")


def _valid_resources(value):
    """The bounded ``resources`` view (the compute hosts' CPU, memory and GPU use, with the session numbers that hold a GPU), or {}."""
    if not isinstance(value, dict) or not isinstance(value.get("hosts"), list) or len(value["hosts"]) > _RESOURCE_HOSTS:
        return {}
    number = lambda x, top=None: x is None or (isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and 0 <= x <= (top or 1e9))
    text = lambda x: isinstance(x, str) and 0 < len(x) <= 32 and x.isprintable()
    kept = []
    for host in value["hosts"]:
        if not (isinstance(host, dict) and text(host.get("name")) and isinstance(host.get("gpus"), list)
                and len(host["gpus"]) <= _RESOURCE_GPUS and number(host.get("cpu"), 100) and number(host.get("mem"), 100)):
            return {}
        gpus = []
        for gpu in host["gpus"]:
            if not (isinstance(gpu, dict) and isinstance(gpu.get("i"), int) and 0 <= gpu["i"] < 1000 and isinstance(gpu.get("busy"), bool)
                    and number(gpu.get("util"), 100) and number(gpu.get("used")) and number(gpu.get("total"))
                    and isinstance(gpu.get("users"), list) and len(gpu["users"]) <= 4 and all(text(u) for u in gpu["users"])):
                return {}
            gpus.append({name: gpu[name] for name in ("i", "busy", "util", "used", "total", "users")})
        # (12-11: a reason this release does not know, from a newer producer, is left out for that host alone: its values still draw.)
        unread = host.get("unread") if host.get("unread") in _RESOURCE_UNREAD else None
        kept.append({"name": host["name"], "self": host.get("self") is True, "cpu": host.get("cpu"), "mem": host.get("mem"), "gpus": gpus,
                     **({"unread": unread} if unread else {})})
    observed = value.get("observed_at")
    return {"observed_at": float(observed), "hosts": kept} if kept and isinstance(observed, (int, float)) and not isinstance(observed, bool) else {}


# The compute hosts' sample the producer shows the panels' RESOURCES from. It is Fleet's own host collector (`compute_hosts.collect`,
# the sample Fleet's RESOURCES view draws). Reading a host costs the servers an SSH probe, so it is taken only for a display that draws it:
#  * only while a side panel that draws RESOURCES has asked (`note_resources_wanted`; a status line alone, a bottom panel or no panel
#    asks nothing, and then no host is read);
#  * at most once in RESOURCE_SAMPLE_S, whatever the number of windows (one producer), by a pass that is already running, in one
#    short-lived thread the pass never waits for: the pass uses the last sample it has, so a panel's refresh is never held behind a slow host;
#  * not at all while Fleet is open: Fleet reads the hosts every ten seconds and leaves each sample for the producer
#    (`share_resource_sample`), which uses a sample younger than RESOURCE_SAMPLE_S, whoever took it, before it reads a host itself.
RESOURCE_SAMPLE_S = 60.0
RESOURCE_WANT_S, _RESOURCE_WANT_TOUCH_S = 90.0, 20.0
_RESOURCE_SHARED_MAX = 1 << 20
# `on` is set by the resident producer's own loop alone: a refresh anywhere else (a test, a one-shot) reads no host.
# `view` is the last `resources` view the loop published (12-11: a pass that publishes none carries it on).
_resources = {"started": 0.0, "at": 0.0, "snapshot": None, "thread": None, "on": False, "view": None}
# The last `session_peers` a pass of this process read whole (12-26, as `_resources["view"]`).
_last_peers = {}


def note_resources_wanted(now=None):
    """A side panel that draws RESOURCES asks for the host sample: the marker's time, touched at most every ``_RESOURCE_WANT_TOUCH_S``."""
    now = time.time() if now is None else now
    try:
        root = state_root()
        marker = root / ".resources-wanted"
        try:
            if 0 <= now - marker.lstat().st_mtime < _RESOURCE_WANT_TOUCH_S:
                return
        except OSError:
            pass
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(marker, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.utime(fd, (now, now))
        finally:
            os.close(fd)
    except OSError:
        pass


def _resources_wanted(now):
    """Whether a side panel asked for the host sample within ``RESOURCE_WANT_S``."""
    try:
        info = (state_root() / ".resources-wanted").lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and 0 <= now - info.st_mtime < RESOURCE_WANT_S


def _good_resource_sample(snapshot):
    """Whether a host sample holds hosts (a probe's error or a payload of another shape is no sample)."""
    return isinstance(snapshot, dict) and not snapshot.get("error") and isinstance(snapshot.get("hosts"), list)


def share_resource_sample(snapshot, at=None):
    """Leave a host sample Fleet took for the producer (it reads a sample younger than ``RESOURCE_SAMPLE_S`` instead of its own probe)."""
    if not _good_resource_sample(snapshot):
        return
    try:
        _write(state_root() / "resource-sample.json", {"at": time.time() if at is None else at, "snapshot": snapshot})
    except (OSError, TypeError, ValueError):
        pass


def _shared_resource_sample():
    """``(snapshot, at)`` of the sample Fleet left, or None."""
    try:
        path = state_root() / "resource-sample.json"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > _RESOURCE_SHARED_MAX:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        at, snapshot = value["at"], value["snapshot"]
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not isinstance(snapshot, dict):
            return None
        return snapshot, float(at)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _resource_sample(now):
    """``(snapshot, sampled_at)`` of the last compute-host sample, and a new one started in a thread when none is younger than
    ``RESOURCE_SAMPLE_S`` (the sample Fleet left counts)."""
    shared = _shared_resource_sample()
    if shared is not None and _resources["at"] < shared[1] <= now + 5:
        _resources.update(snapshot=shared[0], at=shared[1])
    thread = _resources["thread"]
    if (thread is None or not thread.is_alive()) and now - max(_resources["started"], _resources["at"]) >= RESOURCE_SAMPLE_S:
        _resources["started"] = now

        def run():
            # 12-11: the collector's own bound (`COLLECT_TIMEOUT`, which covers its parallel 20 s host probes; 20 s here cut a slow
            # round short), and only a sample that holds hosts replaces the last one: a late or failed round keeps the last good
            # sample (it ages out as before) instead of leaving the panel nothing. It is left beside the cache as Fleet's is, so a
            # producer that starts again (a new release) draws from it at once.
            try:
                from tools.fleet.collectors import compute_hosts
                snapshot = compute_hosts.collect(timeout=compute_hosts.COLLECT_TIMEOUT)
                if _good_resource_sample(snapshot):
                    at = time.time()
                    _resources.update(snapshot=snapshot, at=at)
                    share_resource_sample(snapshot, at)
            except Exception:
                pass
        _resources["thread"] = threading.Thread(target=run, name="resource-sample", daemon=True)
        _resources["thread"].start()
    return _resources["snapshot"], _resources["at"]


def _clipped(value, limit):
    """``value`` as text within ``limit`` characters, a longer one ending in ``…`` (never cut without the mark)."""
    value = str(value)
    return value if len(value) <= limit else value[:limit - 1] + "…"


def resources_view(snapshot, sampled_at, index):
    """The sample as the panels draw it, from the pass's own session records (``index``: the numbers of the sessions that hold a GPU)."""
    if not isinstance(snapshot, dict) or snapshot.get("error") or not isinstance(snapshot.get("hosts"), list):
        return {}
    from tools.fleet.explorer.live import _host_records
    _labels, compute = _host_records({"compute_hosts": snapshot}, index)
    # 12-11: why a host's GPU values were not read (`_RESOURCE_UNREAD`), from the host's own block (the records keep no reason).
    unread = {}
    for block in snapshot["hosts"]:
        if not isinstance(block, dict) or not isinstance(block.get("host"), str):
            continue
        status = block.get("gpu_status")
        if block.get("reachable") is False:
            unread[block["host"]] = "host"
        elif isinstance(status, dict):
            unread[block["host"]] = "driver" if status.get("code") == "nvml-driver-mismatch" else "gpu"
    hosts = []
    for name, base, cpu, mem, _swap, gpus in compute[:_RESOURCE_HOSTS]:
        hosts.append({"name": _clipped(name, 32), "self": bool(base),
                      "cpu": round(cpu[0] * 100 / cpu[1]) if cpu and cpu[1] else None,
                      "mem": round(mem[0] * 100 / mem[1]) if mem and mem[1] else None,
                      "gpus": [{"i": int(g[0]), "busy": g[1] == "working", "util": g[4], "used": g[5], "total": g[6],
                                "users": [_clipped(t, 32) for t in g[7][:4]]}
                               for g in gpus[:_RESOURCE_GPUS] if g[0] is not None],
                      **({"unread": unread[name]} if name in unread else {})})
    return _valid_resources({"observed_at": sampled_at, "hosts": hosts})


def _projection_row(item):
    """The private published row of one collected wait (``publish_cache``, ``_publish_registered``)."""
    owner = item.get("owner") or {}
    row = {key: item.get(key) for key in ("id", "source", "kind", "since", "route_id",
           "attempt_id", "gate_id", "attribution", "stale")}
    route_hash = item.get("route_hash")
    if isinstance(route_hash, str) and _SAFE_ROUTE_HASH.fullmatch(route_hash):
        row["route_hash"] = route_hash
    row["owner"] = {"harness": owner.get("harness"), "session_id": owner.get("session_id")}
    row.update(_owner_projection(item))
    if isinstance(item.get("window"), str) and re.fullmatch(r"[0-9a-f]{2}", item["window"]):
        row["window"] = item["window"]
    if item.get("source") == "S1":
        for key in ("request_id", "turn_id", "item_id"):
            ref = (_safe_request_id(item.get(key)) if key == "request_id"
                   else _safe_native_ref(item.get(key)))
            if ref is not None:
                row[key] = ref
    return row


def _fleet_row(item):
    """The question-free Fleet row of one private published row."""
    source = item.get("source")
    kind = item.get("kind")
    if source == "S1":
        source = "S1-approval" if kind in {"approval", "permission"} else "S1-question"
        kind = "approval" if source == "S1-approval" else "decision"
    elif source == "S2":
        kind = "human gate"
    elif source == "S3":
        kind = "blocked owner"
    elif source == "S4":
        kind = "message" if kind == "message" else "marker"
    owner = item.get("owner") or {}
    fleet_item = {
        "id": item.get("id"), "source": source, "kind": kind,
        "session_id": owner.get("session_id"), "harness": owner.get("harness"),
        "pane_id": None, "route_id": item.get("route_id"),
        "node": item.get("gate_id"), "attempt_id": item.get("attempt_id"),
        "since": item.get("since"),
        "stale": "older" if item.get("stale") else "current",
    }
    for key in ("owner_state", "fold", "cwd"):
        if item.get(key) is not None:
            fleet_item[key] = item[key]
    registered = item.get("registered_owner")
    if isinstance(registered, dict):
        fleet_item["registered_harness"] = registered.get("harness")
        fleet_item["registered_session_id"] = registered.get("session_id")
    if item.get("source") == "S1":
        for key in ("request_id", "turn_id", "item_id"):
            ref = (_safe_request_id(item.get(key)) if key == "request_id"
                   else _safe_native_ref(item.get(key)))
            if ref is not None:
                fleet_item[key] = ref
    return fleet_item


def publish_cache(result: dict) -> bool:
    """Publish private and question-free Fleet views atomically per projection."""
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        return False
    items = [_projection_row(item) for item in result["items"] if isinstance(item, dict)]
    counts = wait_counts(items)
    current_total, stale_total = counts["total"], counts["older"]
    observed_at = float(result.get("observed_at") or time.time())
    panels = result.get("route_panels", {})
    # Optional display detail must never crowd question truth out of this cache.
    # Missing detail is unknown; do not manufacture an empty-route observation.
    weight = lambda value: len(json.dumps(value, ensure_ascii=False).encode())
    if isinstance(panels, dict) and weight(panels) > _CACHE_MAX_BYTES // 4:
        # 11-27: the first screen's picture values go first, so the route details that fit before them still do
        # (without them a route's first screen is the panel's box, as it was).
        panels = {key: [{name: value for name, value in row.items() if name not in _PANEL_PICTURE_KEYS}
                        if isinstance(row, dict) else row for row in rows] if isinstance(rows, list) else rows
                  for key, rows in panels.items()}
    if not isinstance(panels, dict) or weight(panels) > _CACHE_MAX_BYTES // 4:
        panels = {}
    value = {"schema_version": 3, "observed_at": observed_at,
             "complete": bool(result.get("complete")), "total": current_total,
             "older": stale_total, "stale_total": stale_total, "ownerless": counts["ownerless"],
             "items": items, "by_session": {},  # indexed with the answer marks, below
             "route_status": result.get("route_status", {}),
             "route_panels": panels,
             "session_doers": _valid_doers(result.get("session_doers")),
             "session_peers": _valid_peers(result.get("session_peers")),
             "session_shells": _valid_shells(result.get("session_shells")),
             "session_scheduled": _valid_scheduled(result.get("session_scheduled")),
             "resources": _valid_resources(result.get("resources")),
             "route_sessions": result.get("route_sessions", []),
             "reconnect_aware": True,   # absent from an older release's cache (see `_replace_older_producer`)
             "unattributed": [item.get("id") for item in items
                              if item.get("attribution") == "unattributed" and not item.get("stale")],
             "health": [{"source": row.get("source"), "state": row.get("state")}
                        for row in result.get("health", ()) if isinstance(row, dict)]}
    try:
        fleet_items = [_fleet_row(item) for item in items]
        fleet_value = {"schema_version": 1, "observed_at": observed_at,
                       "complete": bool(result.get("complete")), "total": current_total,
                       "older": stale_total, "ownerless": counts["ownerless"], "items": fleet_items,
                       "unattributed": [item["id"] for item in fleet_items
                                        if not item["session_id"] or not item["harness"]],
                       "health": [{"source": row.get("source"), "state": row.get("state")}
                                  for row in result.get("health", ()) if isinstance(row, dict)]}
        with _cache_write_lock():
            previous = _read_cache_file()
            if previous and previous.get("closed_questions"):
                value["closed_questions"] = previous["closed_questions"]
            selected = previous.get("selected_responses", {}) if previous else {}
            if not _valid_selected_overlay(selected):
                return False
            removed = set()
            if selected:
                value["selected_responses"] = selected
                # A producer may briefly see an old native sidecar after its
                # exact selected request was answered. Suppress only that
                # observation, including its original timestamp-derived id;
                # a replacement request/incarnation keeps its own current row.
                settled = {entry.get("selected_id"): entry["identity"]
                           for entry in selected.values()
                           if entry.get("selected_id")
                           and entry.get("state") in {"applied", "cancelled", "expired"}}
                def answered(row):
                    identity = settled.get(row["id"])
                    owner = row["owner"]
                    return (row["source"] == "S1" and identity is not None
                            and identity["harness"] == owner["harness"]
                            and identity["session_id"] == owner["session_id"]
                            and _same_request_id(identity["request_id"], row.get("request_id"))
                            and all(identity.get(key) == row.get(key)
                                    for key in ("turn_id", "item_id")))
                removed = {row["id"] for row in items if answered(row)}
            # A registered question read by this pass may have been answered (or replaced by its
            # session's next one) before this write. Its exact source, read under this same lock
            # that its completion takes, decides (review 1597-1): open stays, even with its id in
            # the completions (the same id registered again, review 1597-r4), ended leaves. Only
            # a source that could not be read falls back on the completions (review 1597-r3): a
            # settled id stays out; any other keeps what the collection read, and the publication
            # says it is incomplete (review 1597-r2). A completion row leaves once a pass that
            # started after it is published: that pass read the source after it.
            settled_waits = _settled_waits(previous)
            settled_ids = {row["id"] for row in settled_waits}
            read_open = set()
            unread = False
            for item in result["items"]:
                if isinstance(item, dict) and item.get("source") == "S4" and item.get("id"):
                    source_state = _message_source_state(item)
                    if source_state == "ended":
                        removed.add(item["id"])
                    elif source_state == "open":
                        read_open.add(item["id"])
                    elif item["id"] in settled_ids:
                        removed.add(item["id"])
                    elif source_state == "unread":
                        unread = True
            removed |= {row["id"] for row in items
                        if row["id"] in settled_ids and row["id"] not in read_open}
            kept_settled = [row for row in settled_waits
                            if row["at"] >= observed_at and row["id"] not in read_open]
            if kept_settled:
                value["settled_waits"] = kept_settled[-_SETTLED_WAITS_MAX:]
            if unread:
                for projection in (value, fleet_value):
                    projection["complete"] = False
                    projection["health"] = [*projection["health"], {"source": "S4", "state": "unknown"}]
            # A question registered after this pass began is published already
            # (``publish_registered_waits``): while its source holds it open it stays (12-08). A
            # failure record (an empty publication whose `observed_at` is after its
            # `published_at`) drops it until the next whole pass, as an empty pass leaves
            # every question out.
            collected = {row["id"] for row in items}
            inherited = [row for row in (previous or {}).get("items") or () if isinstance(row, dict)
                         and row.get("id") not in collected
                         and type(row.get("published_at")) is float and row["published_at"] >= observed_at
                         and (row.get("source") == "S2" and row["id"] not in settled_ids
                              or row.get("source") == "S4" and _message_source_state(row) == "open")]
            items += inherited
            fleet_value["items"] += [_fleet_row(row) for row in inherited]
            if removed:
                value["items"] = [row for row in items if row["id"] not in removed]
                fleet_value["items"] = [row for row in fleet_value["items"]
                                        if row["id"] not in removed]
                for projection in (value, fleet_value):
                    projection["unattributed"] = [ref for ref in projection["unattributed"]
                                                   if ref not in removed]
            # An answer the person sent and that still travels (rule 5, 11-14): listed, uncounted.
            # The counts and each session's index come from the rows published here; a blocked
            # owner is its parent agent's to answer (``person_wait``): listed, in neither.
            sent = _answers_in_transit(selected, observed_at)
            _mark_answers(value, sent)
            _mark_answers(fleet_value, sent, private=False)
            if not _write_cache_value(value):
                return False
            _write(_fleet_cache_path(), fleet_value)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _read_cache(*, now=None, max_age=_DISPLAY_TTL, display_reads=None):
    value = _read_cache_file(display_reads=display_reads)
    current = time.time() if now is None else float(now)
    if (not isinstance(value, dict) or value.get("schema_version") != 3
            or not isinstance(value.get("observed_at"), (int, float))
            or isinstance(value.get("observed_at"), bool)
            or not math.isfinite(float(value["observed_at"]))
            or not isinstance(value.get("items"), list)
            or not isinstance(value.get("by_session"), dict)
            or not isinstance(value.get("total"), int) or isinstance(value.get("total"), bool)
            or not isinstance(value.get("older"), int) or isinstance(value.get("older"), bool)
            or current - float(value["observed_at"]) < 0
            or current - float(value["observed_at"]) > max_age):
        return None
    for item in value["items"]:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not isinstance(item.get("source"), str)
                or not isinstance(item.get("since"), (int, float))
                or isinstance(item.get("since"), bool) or not math.isfinite(float(item["since"]))
                or not isinstance(item.get("owner"), dict)):
            return None
        if ("route_hash" in item and
                (not isinstance(item["route_hash"], str)
                 or not _SAFE_ROUTE_HASH.fullmatch(item["route_hash"]))):
            return None
        if (("request_id" in item and _safe_request_id(item["request_id"]) != item["request_id"])
                or any(_safe_native_ref(item[key]) != item[key]
                       for key in ("turn_id", "item_id") if key in item)):
            return None
    for session, ids in value["by_session"].items():
        if not isinstance(session, str) or "\0" not in session or not isinstance(ids, list) \
                or any(not isinstance(item_id, str) for item_id in ids):
            return None
    return value


def cached_fleet_view(*, now=None, request=True):
    """Return the question-free Fleet projection and request its shared producer."""
    path = _fleet_cache_path()
    try:
        parent = os.lstat(path.parent)
        meta = os.lstat(path)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or stat.S_IMODE(parent.st_mode) & 0o077
                or not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) & 0o077 or meta.st_size > _CACHE_MAX_BYTES):
            raise OSError("invalid Fleet cache permissions or type")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        value = None
    current = time.time() if now is None else float(now)
    if (not isinstance(value, dict) or value.get("schema_version") != 1
            or not isinstance(value.get("observed_at"), (int, float))
            or isinstance(value.get("observed_at"), bool)
            or not math.isfinite(float(value["observed_at"]))
            or type(value.get("complete")) is not bool
            or type(value.get("total")) is not int or value["total"] < 0
            or type(value.get("older")) is not int or value["older"] < 0
            or not isinstance(value.get("items"), list)
            or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                   or row.get("stale") not in ("current", "older")
                   for row in value["items"])
            or current - float(value["observed_at"]) < 0
            or current - float(value["observed_at"]) > _DISPLAY_TTL):
        value = None
    if request and (value is None or current - float(value["observed_at"]) > _REQUEST_TTL):
        _request_producer()
    return value


def cached_view(*, now=None, request=True, max_age=_DISPLAY_TTL, display_reads=None):
    value = _read_cache(now=now, max_age=max_age, display_reads=display_reads)
    if request:
        observed = value.get("observed_at") if value else None
        if observed is None or (time.time() if now is None else float(now)) - float(observed) > _REQUEST_TTL:
            _request_producer()
    if value is None:
        return None
    indexed = {tuple(key.split("\0", 1)): ids for key, ids in value.get("by_session", {}).items()
               if isinstance(key, str) and "\0" in key and isinstance(ids, list)}
    return {"items": value["items"], "by_session": indexed, "total": value.get("total", 0),
            "stale_total": value.get("stale_total", 0), "unattributed": value.get("unattributed", []),
            "health": value.get("health", []), "complete": bool(value.get("complete")),
            "route_panels": value.get("route_panels", {}),
            "session_doers": _valid_doers(value.get("session_doers")),
            "session_peers": _valid_peers(value.get("session_peers")),
            "session_shells": _valid_shells(value.get("session_shells")),
            "session_scheduled": _valid_scheduled(value.get("session_scheduled")),
            "resources": _valid_resources(value.get("resources")),
            "observed_at": value["observed_at"]}


def _producer_running():
    """Whether a producer holds ``.projection.lock`` now (it holds it for its whole life).

    A non-blocking shared probe, released at once; a missing lock file is no producer."""
    try:
        fd = os.open(state_root() / ".projection.lock",
                     os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # a FIFO there would block a plain open
            return False
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def late_route_view(*, display_reads=None):
    """The panel's last route rows while a live producer's pass runs long, else None (12-01).

    A cache's age counts from when its pass began, so a pass longer than half of
    ``_DISPLAY_TTL`` lets ``cached_view`` expire before the next write and the panel's
    ROUTE box emptied every cycle. While the producer still holds its lock it is late, not
    gone: the panel keeps its display-only rows (only the route popup's first screen says as
    of when; the box shows no time, hence the age cap below).
    The question fields stay out, so counts, waits and answers read exactly what they did.
    A clock that went back (negative age) is still refused by ``_read_cache``; the lock is
    probed only for a published cache, never while there is none."""
    # 600 s is the producer's own idle cut (_producer_loop): an older cache is a resting producer's.
    value = _read_cache(max_age=600.0, display_reads=display_reads)
    if value is None or not _producer_running():
        return None
    return {"route_panels": value.get("route_panels", {}),
            "session_doers": _valid_doers(value.get("session_doers")),
            "session_peers": _valid_peers(value.get("session_peers")),
            "session_shells": _valid_shells(value.get("session_shells")),
            "session_scheduled": _valid_scheduled(value.get("session_scheduled")),
            "resources": _valid_resources(value.get("resources")),
            "observed_at": value["observed_at"]}


def _selected_identity(envelope):
    if not isinstance(envelope, dict):
        return None
    harness, session_id = envelope.get("harness"), envelope.get("session_id")
    request_id = _safe_request_id(envelope.get("request_id"))
    raw_turn_id = envelope.get("turn_id")
    turn_id = _safe_native_ref(raw_turn_id) if raw_turn_id is not None else None
    if (harness not in {"claude", "codex", "opencode"}
            or _safe_native_ref(session_id) != session_id or request_id is None
            or (raw_turn_id is not None and turn_id is None)):
        return None
    identity = {"harness": harness, "session_id": session_id,
                "request_id": request_id, "turn_id": turn_id}
    native = envelope.get("native_ref")
    native_request = native.get("request") if isinstance(native, dict) else None
    item_id = envelope.get("item_id")
    if item_id is None and isinstance(native_request, dict):
        item_id = native_request.get("item_id")
    if item_id is not None:
        item_id = _safe_native_ref(item_id)
        if item_id is None:
            return None
        identity["item_id"] = item_id
    for key in ("route_id", "question_id"):
        value = envelope.get(key)
        if value is not None:
            safe = _safe_native_ref(value)
            if safe is None:
                return None
            identity[key] = safe
    if (envelope.get("source") == "S2" or "gate_epoch" in envelope
            or isinstance(native, dict)
            and native.get("transport") == "hearting-human-gate"):
        gate_epoch = envelope.get("gate_epoch")
        if type(gate_epoch) is not int or gate_epoch < 1:
            return None
        identity["gate_epoch"] = gate_epoch
        artifact_sha256 = (native.get("artifact_sha256") if isinstance(native, dict)
                           else envelope.get("artifact_sha256"))
        if artifact_sha256 is not None:
            if not isinstance(artifact_sha256, str) or not _SAFE_ROUTE_HASH.fullmatch(artifact_sha256):
                return None
            identity["artifact_sha256"] = artifact_sha256
    return identity


def _selected_entry_key(identity):
    raw = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _valid_selected_overlay(value):
    if not isinstance(value, dict) or len(value) > _SELECTED_RESPONSE_MAX:
        return False
    for key, entry in value.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key)
                or not isinstance(entry, dict) or not set(entry).issubset(_SELECTED_ENTRY_KEYS)
                or not {"identity", "state", "updated_at"}.issubset(entry)
                or entry.get("state") not in _SELECTED_STATES
                or not isinstance(entry.get("updated_at"), (int, float))
                or isinstance(entry.get("updated_at"), bool)
                or not math.isfinite(float(entry["updated_at"]))):
            return False
        identity = _selected_identity(entry.get("identity"))
        if identity != entry.get("identity") or _selected_entry_key(identity) != key:
            return False
        attachment = entry.get("answer_attachment")
        if attachment is not None:
            from session_shell import answer_attachment_shape
            if (not answer_attachment_shape(attachment)
                    or attachment["harness"] != identity["harness"]
                    or attachment["sid"] != identity["session_id"]):
                return False
        draft = entry.get("draft", "")
        if not isinstance(draft, str) or len(draft.encode("utf-8")) > _SELECTED_DRAFT_MAX:
            return False
        if entry.get("action_id") is not None and not _SAFE.fullmatch(str(entry["action_id"])):
            return False
        if (entry.get("selected_id") is not None
                and (not isinstance(entry["selected_id"], str) or len(entry["selected_id"]) > 512)):
            return False
        response = entry.get("response")
        if response is not None:
            if not isinstance(response, dict):
                return False
            try:
                if len(json.dumps(response, ensure_ascii=False).encode("utf-8")) > 16_384:
                    return False
            except (TypeError, ValueError):
                return False
        if entry.get("result") is not None and not isinstance(entry["result"], dict):
            return False
        binding = entry.get("message_binding")
        if binding is not None and not (
                isinstance(binding, dict) and (set(binding) == {"seat_key", "sequence"}
                or message_binding_valid(binding) and binding.get("body_id") == key)):
            return False
    return True


_VALID_OVERLAY = {}      # the overlay a panel's last draw found valid (its loaded values are read-only)


def _drawn_overlay_valid(overlay):
    """``_valid_selected_overlay``, not gone through again for an overlay with the same contents."""
    held = _VALID_OVERLAY.get("held")
    if held is not None and (held is overlay or held == overlay):
        return True
    _VALID_OVERLAY.clear()
    if not _valid_selected_overlay(overlay):
        return False
    _VALID_OVERLAY["held"] = overlay
    return True


def _selected_lookup(envelope, *, display_reads=None):
    """(entry or None, known). ``known`` is False when a claim record may exist
    but could not be read; only an absent or readable record confirms "none"."""
    identity = _selected_identity(envelope)
    if identity is None:
        return None, True
    projection = _read_cache_file(display_reads=display_reads)
    if projection is None:
        try:
            os.lstat(_cache_path())
        except FileNotFoundError:
            return None, True
        except OSError:
            pass
        return None, False
    overlay = projection.get("selected_responses", {})
    if not (_valid_selected_overlay(overlay) if display_reads is None else _drawn_overlay_valid(overlay)):
        return None, False
    entry = overlay.get(_selected_entry_key(identity))
    if not entry or entry.get("identity") != identity:
        return None, True
    return dict(entry), True


def _selected_entry(envelope, *, display_reads=None):
    return _selected_lookup(envelope, display_reads=display_reads)[0]


def _projection_or_new():
    """Under the store lock: the projection, a new empty one when there is none yet (an answer
    record comes with the first draft or answer, not with the question), or None when one is
    there and cannot be read."""
    value = _read_cache_file()
    if value is None and not os.path.lexists(_cache_path()):
        return {"schema_version": 3, "observed_at": 0, "items": [], "by_session": {}, "complete": False}
    return value


def _store_selected_entry(envelope, entry):
    identity = _selected_identity(envelope)
    if identity is None:
        return False
    key = _selected_entry_key(identity)
    entry = dict(entry)
    entry["identity"] = identity
    if isinstance(envelope.get("selected_id"), str):
        entry["selected_id"] = envelope["selected_id"]
    entry["updated_at"] = time.time()
    if not _valid_selected_overlay({key: entry}):
        return False
    try:
        with _cache_write_lock():
            projection = _projection_or_new()
            if projection is None:
                return False
            overlay = projection.get("selected_responses", {})
            if not _valid_selected_overlay(overlay):
                return False
            previous = overlay.get(key)
            if previous and previous.get("identity") != identity:
                return False
            if previous is None and not _prune_selected(overlay):
                return False
            if previous:
                if previous.get("answer_attachment") is not None:
                    if entry.get("answer_attachment") not in (None, previous["answer_attachment"]):
                        return False
                    entry["answer_attachment"] = previous["answer_attachment"]
                for flag in ("source_terminal", "transport_settled"):
                    if previous.get(flag):
                        entry[flag] = True
                if previous.get("message_binding") is not None:
                    entry["message_binding"] = previous["message_binding"]
                previous_action = previous.get("action_id")
                next_action = entry.get("action_id")
                if previous_action and next_action != previous_action:
                    return False
                if previous_action:
                    if entry.get("response") not in (None, previous.get("response")):
                        return False
                    entry["action_id"] = previous_action
                    entry["response"] = previous.get("response")
                    entry["draft"] = previous.get("draft", "")
                    rank = {"open": 0, "submitted": 1, "unknown": 2,
                            "received": 3, "applied": 4, "cancelled": 4, "expired": 4}
                    old_state = previous.get("state", "unknown")
                    new_state = entry.get("state", "unknown")
                    if (rank.get(new_state, -1) < rank.get(old_state, -1)
                            or (rank.get(new_state) == rank.get(old_state) == 4
                                and new_state != old_state)):
                        entry["state"] = old_state
                        entry["result"] = previous.get("result")
                    if (entry.get("state") == "applied" or entry.get("source_terminal")
                            and entry.get("transport_settled")):
                        entry["draft"] = ""
                elif previous.get("state") in {"received", "applied", "cancelled", "expired"}:
                    old_state = previous["state"]
                    new_state = entry.get("state", "unknown")
                    if (new_state not in {"received", "applied", "cancelled", "expired"}
                            or (new_state != old_state and old_state in {"applied", "cancelled", "expired"})):
                        entry["state"] = old_state
                        entry["result"] = previous.get("result")
                        entry["draft"] = previous.get("draft", "")
                    elif entry.get("state") == "applied":
                        entry["draft"] = ""
            overlay[key] = entry
            projection["selected_responses"] = overlay
            return _write_cache_value(_republish_answer_marks(projection))
    except (OSError, ValueError, TypeError):
        return False


def _claim_selected_action(envelope, action_id, response, *, answer_attachment=None):
    """Atomically persist the one allowed action before its native transport call."""
    identity = _selected_identity(envelope)
    if identity is None:
        return False, None
    key = _selected_entry_key(identity)
    try:
        with _cache_write_lock():
            projection = _projection_or_new()
            if projection is None:
                return False, None
            overlay = projection.get("selected_responses", {})
            if not _valid_selected_overlay(overlay):
                return False, None
            previous = overlay.get(key)
            if previous and previous.get("identity") != identity:
                return False, None
            if previous and (previous.get("action_id")
                             or previous.get("state") in {
                                 "submitted", "received", "applied", "cancelled", "expired"}):
                return False, dict(previous)
            if previous is None and not _prune_selected(overlay):
                return False, None
            claimed = dict(previous or {})
            claimed.update({"identity": identity, "state": "submitted",
                            "action_id": action_id, "response": response,
                            "result": {"status": "submitted"},
                            "updated_at": time.time()})
            # Kept only for the asking window: one that took the question on is reached by its session id.
            if answer_attachment is not None and answer_attachment["sid"] == identity["session_id"]:
                claimed["answer_attachment"] = dict(answer_attachment)
            if isinstance(envelope.get("selected_id"), str):
                claimed["selected_id"] = envelope["selected_id"]
            claimed.setdefault("draft", envelope.get("draft", ""))
            native = envelope.get("native_ref") or {}
            if native.get("transport") == "hearting-message-answer":
                body = _message_body(response)
                if _message_answer_error(body):
                    return False, None
                claimed["message_binding"] = {
                    "request_id": identity["request_id"], "question_id": identity["question_id"],
                    "action_id": action_id, "body_id": key,
                    "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    "body_bytes": len(body.encode("utf-8")), "harness": identity["harness"],
                    "session_id": identity["session_id"], "seat_key": native["seat_key"],
                    "sequence": native["sequence"]}
            if not _valid_selected_overlay({key: claimed}):
                return False, None
            overlay[key] = claimed
            projection["selected_responses"] = overlay
            if not _write_cache_value(_republish_answer_marks(projection)):
                return False, None
            return True, dict(claimed)
    except (OSError, ValueError, TypeError):
        return False, None


def _release_unsubmitted_selected_action(envelope, action_id, result):
    """A refused local guard sent nothing; leave that exact question editable."""
    key = _selected_entry_key(_selected_identity(envelope))
    with _cache_write_lock():
        projection = _read_cache_file()
        overlay = (projection or {}).get("selected_responses", {})
        if not _valid_selected_overlay(overlay):
            return False
        entry = overlay.get(key)
        if (not entry or entry.get("action_id") != action_id or entry.get("state") != "submitted"
                or entry.get("source_terminal") or entry.get("transport_settled")):
            return False
        entry = dict(entry, state="open", result=result, updated_at=time.time())
        for name in ("action_id", "answer_attachment", "message_binding"):
            entry.pop(name, None)
        overlay[key] = entry
        projection["selected_responses"] = overlay
        return _write_cache_value(_republish_answer_marks(projection))


def _codex_action_unreceived(envelope, entry):
    """Whether the Codex gateway provably never applied this entry's action:
    its saved request is still `open` at the saved gateway epoch. Anything
    else (applied/submitted/retired, a replaced epoch, an unreachable gateway)
    may have arrived and keeps the claim."""
    native = envelope.get("native_ref") if isinstance(envelope.get("native_ref"), dict) else {}
    saved_ref = native.get("request") if isinstance(native.get("request"), dict) else None
    path = native.get("control_path") or native.get("path")
    epoch = native.get("epoch")
    if not saved_ref or not path or epoch is None:
        return False
    result = _codex_control_request(path, {
        "schema_version": 1, "op": "interaction-detail", "ref": saved_ref})
    request = result.get("request") if isinstance(result, dict) else None
    if (not isinstance(request, dict)
            or request.get("session_id") != saved_ref.get("session_id")
            or not _same_request_id(request.get("request_id"), saved_ref.get("request_id"))
            or request.get("turn_id") != saved_ref.get("turn_id")):
        return False
    # The gateway's open envelope carries no epoch keys at all: it answers
    # `open` only for the exact pending ref at its own current epoch (a stale
    # ref epoch gets the expired envelope), so the epoch to compare is the
    # one saved in the ref/native_ref at claim time. An epoch the response
    # does carry must still match — the older contract at the read path
    # above treats a present-but-different epoch as not current.
    if saved_ref.get("epoch") != epoch:
        return False
    request_epoch = request.get("connection_epoch", request.get("gateway_epoch", request.get("epoch")))
    if request_epoch is not None and request_epoch != epoch:
        return False
    return request.get("state") == "open"


def _pending_action_rejected(envelope, entry):
    """Whether this exact message answer's pending delivery ended undelivered
    (`rejected`: the courier refused it at its gate before any handover)."""
    binding = entry.get("message_binding")
    action_id = entry.get("action_id")
    if not isinstance(binding, dict) or not action_id:
        return False
    try:
        from dispatch_contract import resolve_agent_home, resolve_dispatch_state_root
        import dispatch_pending_delivery as pending
        root = resolve_dispatch_state_root(resolve_agent_home())
        directory = pending.record_directory(root, envelope["session_id"])
        for path in sorted(directory.glob("*.json")):
            record = pending.read(root, envelope["session_id"], path.name[:-len(".json")])
            receipt = record.get("receipt") if isinstance(record, dict) else None
            answer_binding = receipt.get("answer_binding") if isinstance(receipt, dict) else None
            if (isinstance(answer_binding, dict)
                    and answer_binding.get("action_id") == action_id
                    and answer_binding == binding):
                return record.get("state") == "rejected"
    except Exception:
        return False
    return False


def _release_proved_changed_claim(envelope):
    """Atomically release a still-`submitted` claim whose answer window has
    provably changed and whose delivery provably never arrived, so the
    question can be answered again. Unknown (one failed read), a received or
    applied answer, and any delivery that may still arrive keep the claim.

    The proof is read outside the cache lock; the release re-checks the exact
    action under it. On the Codex path an old in-flight reply can still land
    between proof and claim and win the gateway's single-consume race: the
    new reply is then refused (never applied twice) and the entry surfaces
    with that transport result instead of the old claim — the request itself
    is settled by the old reply, so nothing is left stuck answerable."""
    entry = _selected_entry(envelope)
    if not entry or entry.get("state") != "submitted":
        return False
    if _answer_attachment_current(entry.get("answer_attachment"), envelope) is not False:
        return False
    action_id = entry.get("action_id")
    if not action_id:
        return False
    native = envelope.get("native_ref") if isinstance(envelope.get("native_ref"), dict) else {}
    if native.get("transport") == "codex-managed-control":
        if not _codex_action_unreceived(envelope, entry):
            return False
    elif entry.get("message_binding"):
        if not _pending_action_rejected(envelope, entry):
            return False
    else:
        return False
    return _release_unsubmitted_selected_action(
        envelope, action_id,
        {"status": "window-changed", "reason": "answer-window-changed"})


def _macos_process(pid):
    """One process of this user on macOS (`process_row.row`), or None; Linux reads /proc below."""
    import process_row
    return process_row.row(pid)


def _proc_start_ticks(pid):
    if sys.platform == "darwin":
        process = _macos_process(pid)
        return None if process is None or process["state"] == "Z" else process["start"]
    try:
        raw = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        fields = raw[raw.rindex(") ") + 2:].split()
        return fields[19] if fields[19].isdigit() else None
    except (OSError, ValueError, IndexError):
        return None


def _proc_uid(pid):
    if sys.platform == "darwin":
        process = _macos_process(pid)
        return None if process is None else process["uid"]
    try:
        for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
            if line.startswith("Uid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _proc_argv(pid):
    try:
        if sys.platform == "darwin":
            import process_row
            raw = b"\0".join(process_row.argv(pid) or ())
        else:
            raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
        if len(raw) > 32768:
            return []
        return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    except OSError:
        return []


def _explicit_opencode_server(argv):
    found = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--server":
            if index + 1 >= len(argv) or found is not None:
                return None
            found = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--server="):
            if found is not None:
                return None
            found = arg.split("=", 1)[1]
        index += 1
    if not found:
        return None
    try:
        parsed = urllib.parse.urlsplit(found)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            return None
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            return None
        if parsed.scheme == "http":
            try:
                local = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                local = parsed.hostname.lower() == "localhost"
            if not local:
                return None
        host = parsed.hostname.lower()
        if ":" in host:
            host = "[" + host + "]"
        authority = host + ((":" + str(port)) if port else "")
        return parsed.scheme + "://" + authority
    except ValueError:
        return None


def _proc_listening_sockets(pid):
    """Return the exact loopback listener (port, socket inodes) owned by this PID."""
    fd_root = Path("/proc") / str(pid) / "fd"
    try:
        inodes = set()
        for fd in fd_root.iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            match = re.fullmatch(r"socket:\[(\d+)\]", target)
            if match:
                inodes.add(match.group(1))
    except OSError:
        return None
    listeners = {}
    for table, ipv6 in ((Path("/proc/net/tcp"), False), (Path("/proc/net/tcp6"), True)):
        try:
            lines = table.read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A" or fields[9] not in inodes:
                continue
            try:
                address_hex, port_hex = fields[1].split(":", 1)
                raw = bytes.fromhex(address_hex)
                if ipv6:
                    raw = b"".join(raw[pos:pos + 4][::-1] for pos in range(0, 16, 4))
                else:
                    raw = raw[::-1]
                address = ipaddress.ip_address(raw)
                port = int(port_hex, 16)
            except (ValueError, OverflowError):
                continue
            # Only the two literals a request is pinned to: another loopback
            # address (127.0.0.2) read as 127.0.0.1 would send the pinned,
            # authenticated request to a different listener (R3 review).
            if str(address) not in ("127.0.0.1", "::1") or not port:
                continue
            target = listeners.setdefault(port, {"hosts": set(), "inodes": set()})
            target["hosts"].add(str(address))
            target["inodes"].add(fields[9])
    if len(listeners) != 1:
        return None
    port, listener = next(iter(listeners.items()))
    host = "127.0.0.1" if "127.0.0.1" in listener["hosts"] else "::1"
    return port, host, tuple(sorted(listener["inodes"]))


def _proc_socket_inodes(pid):
    """The socket inodes this PID holds, or None when they cannot be read."""
    fd_root = Path("/proc") / str(pid) / "fd"
    try:
        inodes = set()
        for fd in fd_root.iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            match = re.fullmatch(r"socket:\[(\d+)\]", target)
            if match:
                inodes.add(match.group(1))
    except OSError:
        return None
    return inodes or None


def _tcp_endpoint(text, ipv6):
    address_hex, port_hex = text.split(":", 1)
    raw = bytes.fromhex(address_hex)
    if ipv6:
        raw = b"".join(raw[pos:pos + 4][::-1] for pos in range(0, 16, 4))
    else:
        raw = raw[::-1]
    return str(ipaddress.ip_address(raw)), int(port_hex, 16)


def _proc_connected_to_server(tui_pid, server_pid, host, port):
    """True only when a socket this TUI holds is the accepted peer of a socket
    the server PID itself owns: the TUI-side row (remote = host:port) must pair
    with a server-side row (local = host:port, remote = the TUI's local
    address) whose inode is among the server PID's fds. Any unreadable piece
    is False — a replaced listener at the same address is not this server."""
    tui_inodes = _proc_socket_inodes(tui_pid)
    server_inodes = _proc_socket_inodes(server_pid)
    if not tui_inodes or not server_inodes:
        return False
    tui_locals = set()
    server_rows = []
    for table, ipv6 in ((Path("/proc/net/tcp"), False), (Path("/proc/net/tcp6"), True)):
        try:
            lines = table.read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "01":
                continue
            try:
                local = _tcp_endpoint(fields[1], ipv6)
                remote = _tcp_endpoint(fields[2], ipv6)
            except (ValueError, OverflowError):
                continue
            if fields[9] in tui_inodes and remote == (host, port):
                tui_locals.add(local)
            if fields[9] in server_inodes and local == (host, port):
                server_rows.append(remote)
    return any(remote in tui_locals for remote in server_rows)


def _service_record():
    """(record, read_generation, generation) from `opencode_runtime`, else Nones."""
    try:
        import opencode_runtime
    except ImportError:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        try:
            import opencode_runtime
        except Exception:
            return None, None, None
    try:
        return opencode_runtime.read_service_record()
    except Exception:
        return None, None, None


def _opencode_service_password(endpoint):
    """The service password, only when the fresh record still is this endpoint's
    server: its url resolves to the endpoint's literal address and port, same
    pid, same service-file generation it was bound to."""
    record, read_generation, _generation = _service_record()
    if not isinstance(record, dict) or read_generation is None:
        return None
    record_url = _opencode_loopback_url(record.get("url"))
    endpoint_url = _opencode_loopback_url(endpoint.get("url"))
    if record_url is None or endpoint_url is None:
        return None
    (record_hosts, record_port), (endpoint_hosts, endpoint_port) = record_url, endpoint_url
    if (record_port != endpoint_port or not endpoint_hosts.issubset(record_hosts)
            or record.get("pid") != endpoint.get("server_pid")
            or [str(part) for part in read_generation]
            != [str(part) for part in (endpoint.get("service_file_generation") or ())]):
        return None
    password = record.get("password")
    return password if isinstance(password, str) and password else None


def _opencode_loopback_url(value):
    """Parse an HTTP loopback URL without resolving names or following proxies."""
    if not isinstance(value, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
        if (parsed.scheme != "http" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            return None
        hostname = parsed.hostname.lower()
        if hostname == "localhost":
            hosts = {"127.0.0.1", "::1"}
        else:
            if "%" in hostname:
                return None
            address = ipaddress.ip_address(hostname)
            if not address.is_loopback:
                return None
            hosts = {str(address)}
        port = parsed.port or 80
        if not 1 <= port <= 65535:
            return None
        return hosts, port
    except ValueError:
        return None


def _opencode_info_matches_listener(url, advertised_urls, listener_port, listener_host):
    requested = _opencode_loopback_url(url)
    if requested is None:
        return []
    requested_hosts, requested_port = requested
    if requested_port != listener_port or listener_host not in requested_hosts:
        return []
    matching = []
    for advertised in advertised_urls:
        parsed = _opencode_loopback_url(advertised)
        if parsed is None:
            continue
        hosts, port = parsed
        if (port == listener_port and listener_host in hosts
                and requested_hosts.intersection(hosts)):
            matching.append(advertised)
    return sorted(set(matching))


def _opencode_info_listener(base_url, *, service=False, service_pid=None,
                            service_file_generation=None):
    """Bind `base_url` to its V2 server PID and physical loopback listener.

    Returns the server pid/start, matching advertised urls and listener socket
    inodes, or None when any check fails. With `service`, the request carries
    the shared-service Basic auth, bound to the record the caller just read
    (pid + file generation); `_opencode_http` re-reads it per call.
    """
    if _opencode_loopback_url(base_url) is None:
        return None
    probe = {"url": base_url}
    if service:
        probe["service"] = True
        probe["server_pid"] = service_pid
        probe["service_file_generation"] = service_file_generation
    info_result = _opencode_http(probe, "GET", "/api/info")
    info = info_result.get("body") if isinstance(info_result, dict) else None
    if (not isinstance(info_result, dict) or info_result.get("status") != 200
            or not isinstance(info, dict)
            or not isinstance(info.get("version"), str) or not info["version"]
            or not isinstance(info.get("pid"), int) or isinstance(info.get("pid"), bool)
            or info["pid"] <= 0
            or not isinstance(info.get("urls"), list) or not info["urls"]
            or any(not isinstance(value, str) for value in info["urls"])
            or not isinstance(info.get("paths"), dict)
            or not isinstance(info["paths"].get("tmp"), str)):
        return None

    server_pid = info["pid"]
    if _proc_uid(server_pid) != os.getuid():
        return None
    server_start = _proc_start_ticks(server_pid)
    if not server_start or not str(server_start).isdigit():
        return None
    listener = _proc_listening_sockets(server_pid)
    if (not isinstance(listener, tuple) or len(listener) != 3
            or not isinstance(listener[0], int) or isinstance(listener[0], bool)
            or listener[1] not in {"127.0.0.1", "::1"}
            or not isinstance(listener[2], (tuple, list)) or not listener[2]
            or any(not isinstance(inode, str) or not inode.isdigit()
                   for inode in listener[2])):
        return None
    server_urls = _opencode_info_matches_listener(
        base_url, info["urls"], listener[0], listener[1])
    if (not server_urls or _proc_start_ticks(server_pid) != server_start
            or _proc_uid(server_pid) != os.getuid()):
        return None
    return {"server_pid": server_pid, "server_start": server_start,
            "server_urls": server_urls,
            "socket_ids": sorted(set(listener[2]))}


def _opencode_server_endpoint(base_url, session_id, frontend_pid, frontend_start,
                              opencode_collector):
    """Bind a selected TUI to the V2 server PID and its physical loopback socket."""
    facts = _opencode_info_listener(base_url)
    if facts is None:
        return None
    server_pid = facts["server_pid"]
    server_start = facts["server_start"]
    server_urls = facts["server_urls"]
    if (_proc_uid(frontend_pid) != os.getuid()
            or str(_proc_start_ticks(frontend_pid)) != str(frontend_start)):
        return None
    try:
        selected, source = opencode_collector.session_of_process(frontend_pid)
    except Exception:
        return None
    if (selected != session_id or source != "opencode-tui-selection"
            or str(_proc_start_ticks(frontend_pid)) != str(frontend_start)
            or _proc_start_ticks(server_pid) != server_start):
        return None

    socket_ids = facts["socket_ids"]
    identity_parts = [str(frontend_pid), str(frontend_start), str(server_pid),
                      str(server_start), base_url, *server_urls, *socket_ids]
    generation = hashlib.sha256("\0".join(identity_parts).encode("utf-8")).hexdigest()
    return {"url": base_url, "generation": generation,
            "pid": server_pid, "proc_start": str(server_start),
            "socket_inodes": socket_ids, "server_pid": server_pid,
            "server_proc_start": str(server_start), "server_urls": server_urls,
            "frontend_pid": frontend_pid,
            "frontend_proc_start": str(frontend_start)}


def _opencode_tui_processes():
    """Same-uid OpenCode TUI processes as (pid, start_ticks, argv), plus the collector."""
    try:
        project_root = str(Path(__file__).resolve().parents[1])
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
        from tools.fleet.collectors import opencode as opencode_collector
        pids = sorted(int(path.name) for path in Path("/proc").iterdir()
                      if path.name.isdigit())
    except (OSError, ImportError, ValueError):
        return None, None
    tuis = []
    for pid in pids:
        if _proc_uid(pid) != os.getuid():
            continue
        start = _proc_start_ticks(pid)
        argv = _proc_argv(pid)
        if not start or not argv or os.path.basename(argv[0]) != "opencode":
            continue
        tuis.append((pid, start, argv))
    return tuis, opencode_collector


def _opencode_endpoint(session_id):
    """Resolve one current OpenCode TUI selection to its V2 server instance."""
    if not sys.platform.startswith("linux") or not _safe_native_ref(session_id):
        return None
    tuis, opencode_collector = _opencode_tui_processes()
    if tuis is None:
        return None
    found = []
    for pid, start, argv in tuis:
        try:
            observed, source = opencode_collector.session_of_process(pid)
        except Exception:
            continue
        if observed != session_id or source != "opencode-tui-selection":
            continue
        if _proc_start_ticks(pid) != start:
            continue
        explicit = _explicit_opencode_server(argv)
        if explicit:
            base_url = explicit
        else:
            listener = _proc_listening_sockets(pid)
            if listener is None:
                continue
            port, host, _socket_ids = listener
            formatted_host = "[" + host + "]" if ":" in host else host
            base_url = "http://" + formatted_host + ":" + str(port)
        endpoint = _opencode_server_endpoint(
            base_url, session_id, pid, start, opencode_collector)
        if endpoint is not None:
            found.append(endpoint)
    if len(found) == 1:
        return found[0]
    if found:
        return None
    return _opencode_service_session_endpoint(session_id, tuis, opencode_collector)


def _opencode_service_candidate():
    """The checked shared `opencode serve --service` server from service.json, or None."""
    record, before, generation = _service_record()
    if not isinstance(record, dict) or generation is None or before is None:
        return None
    url = record.get("url")
    server_pid = record.get("pid")
    service_id = record.get("id")
    password = record.get("password")
    parsed = _opencode_loopback_url(url)
    if (parsed is None or not isinstance(server_pid, int) or isinstance(server_pid, bool)
            or server_pid <= 0 or not isinstance(service_id, str) or not service_id
            or not isinstance(password, str) or not password):
        return None
    hosts, port = parsed
    if _proc_uid(server_pid) != os.getuid():
        return None
    server_start = _proc_start_ticks(server_pid)
    if not server_start:
        return None
    argv = _proc_argv(server_pid)
    if (len(argv) < 3 or os.path.basename(argv[0]) != "opencode"
            or argv[1] != "serve" or argv[2] != "--service"):
        return None
    # The url's exact host:port must be this pid's listener address *before*
    # /api/info is called, so the password is only ever sent to the checked
    # listener behind the checked url.
    listener = _proc_listening_sockets(server_pid)
    if (not isinstance(listener, tuple) or len(listener) != 3
            or listener[0] != port or listener[1] not in hosts):
        return None
    # Pin the connection to the listener's IP literal: a service.json url of
    # "localhost" must never be re-resolved at HTTP time to a different
    # loopback address than the one just checked.
    formatted_host = "[" + listener[1] + "]" if ":" in listener[1] else listener[1]
    url = f"http://{formatted_host}:{port}"
    facts = _opencode_info_listener(
        url, service=True, service_pid=server_pid,
        service_file_generation=[str(part) for part in before])
    if (facts is None or facts["server_pid"] != server_pid
            or facts["server_start"] != server_start
            or _proc_start_ticks(server_pid) != server_start
            or _proc_uid(server_pid) != os.getuid()):
        return None
    try:
        if generation() != before:
            return None
    except Exception:
        return None
    return {"url": url, "port": port, "pid": server_pid,
            "server_start": server_start, "service_id": service_id,
            "listener_host": listener[1], "file_generation": before,
            "server_urls": facts["server_urls"], "socket_ids": facts["socket_ids"]}


def _opencode_service_endpoint(candidate, frontend_pid, frontend_start,
                               opencode_collector, selected_sid):
    """Bind one connected TUI to the checked shared-service server."""
    server_pid = candidate["pid"]
    if (_proc_uid(frontend_pid) != os.getuid()
            or str(_proc_start_ticks(frontend_pid)) != str(frontend_start)
            or _proc_start_ticks(server_pid) != candidate["server_start"]
            or not _proc_connected_to_server(
                frontend_pid, server_pid, candidate["listener_host"], candidate["port"])):
        return None
    # Re-read the TUI selection at the last moment, as the own-listener path
    # does: a switch since the first read must not hand back the old binding.
    try:
        selected, source = opencode_collector.session_of_process(frontend_pid)
    except Exception:
        return None
    if (selected != selected_sid or source != "opencode-tui-selection"
            or str(_proc_start_ticks(frontend_pid)) != str(frontend_start)
            or _proc_start_ticks(server_pid) != candidate["server_start"]):
        return None
    file_generation = [str(part) for part in candidate["file_generation"]]
    identity_parts = [str(frontend_pid), str(frontend_start), str(server_pid),
                      str(candidate["server_start"]), candidate["url"],
                      *candidate["server_urls"], *candidate["socket_ids"],
                      "service\0" + candidate["service_id"],
                      "service-file\0" + "\0".join(file_generation)]
    generation = hashlib.sha256("\0".join(identity_parts).encode("utf-8")).hexdigest()
    return {"url": candidate["url"], "generation": generation,
            "pid": server_pid, "proc_start": str(candidate["server_start"]),
            "socket_inodes": candidate["socket_ids"], "server_pid": server_pid,
            "server_proc_start": str(candidate["server_start"]),
            "server_urls": candidate["server_urls"],
            "frontend_pid": frontend_pid,
            "frontend_proc_start": str(frontend_start), "service": True,
            "service_file_generation": file_generation}


def _opencode_service_session_endpoint(session_id, tuis, opencode_collector):
    """Shared-service fallback: a TUI connected to the service server, selected
    for this session or for an ancestor reached by following `parentID` (8 hops)."""
    candidate = _opencode_service_candidate()
    if candidate is None:
        return None
    bound = {}
    for pid, start, _argv in tuis:
        if _proc_start_ticks(pid) != start:
            continue
        if not _proc_connected_to_server(
                pid, candidate["pid"], candidate["listener_host"], candidate["port"]):
            continue
        try:
            selected, source = opencode_collector.session_of_process(pid)
        except Exception:
            continue
        if (source != "opencode-tui-selection" or not isinstance(selected, str)
                or not selected or _proc_start_ticks(pid) != start):
            continue
        bound.setdefault(selected, []).append((pid, start))
    if not bound:
        return None
    probe = {"url": candidate["url"], "service": True,
             "server_pid": candidate["pid"],
             "service_file_generation": [str(part) for part in candidate["file_generation"]]}
    target = session_id
    for hop in range(9):
        if target in bound:
            built = []
            for pid, start in bound[target]:
                endpoint = _opencode_service_endpoint(
                    candidate, pid, start, opencode_collector, target)
                if endpoint is not None:
                    built.append(endpoint)
            return built[0] if len(built) == 1 else None
        if hop == 8:
            break
        result = _opencode_http(
            probe, "GET", f"/api/session/{urllib.parse.quote(target, safe='')}")
        if not isinstance(result, dict) or result.get("status") != 200:
            return None
        data = _opencode_data(result)
        if not isinstance(data, dict) or data.get("id") != target:
            return None
        parent = data.get("parentID")
        if not isinstance(parent, str) or not parent or parent == target:
            return None
        target = parent
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _opencode_http(endpoint, method, path, payload=None):
    """Call a checked OpenCode endpoint directly; never follow proxies or redirects."""
    if (not isinstance(endpoint, dict) or not isinstance(endpoint.get("url"), str)
            or not path.startswith("/api/")):
        return {"status": 0, "reason": "endpoint-invalid"}
    url = endpoint["url"].rstrip("/") + path
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if endpoint.get("service"):
        # The shared-service password is read fresh on every call — and the
        # request is only sent at all when the fresh record still is this
        # endpoint's checked server (same address, pid and file generation).
        # It is never stored on the endpoint, a native_ref, a cache or a log.
        password = _opencode_service_password(endpoint)
        if not password:
            return {"status": 0, "reason": "opencode-server-replaced"}
        headers["Authorization"] = "Basic " + base64.b64encode(
            ("opencode:" + password).encode("utf-8")).decode("ascii")
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=3.0) as response:
            status = int(response.status)
            raw = response.read(_CACHE_MAX_BYTES + 1)
            if len(raw) > _CACHE_MAX_BYTES:
                return {"status": status, "reason": "response-oversized"}
            if status == 204 or not raw:
                return {"status": status, "body": None}
            try:
                return {"status": status, "body": json.loads(raw.decode("utf-8"))}
            except (ValueError, UnicodeDecodeError):
                return {"status": status, "reason": "response-invalid"}
    except urllib.error.HTTPError as exc:
        return {"status": int(exc.code), "reason": "http-error"}
    except (OSError, urllib.error.URLError, TimeoutError, ValueError):
        return {"status": 0, "reason": "transport-unavailable"}


def _opencode_data(result):
    body = result.get("body") if isinstance(result, dict) else None
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return None


def _opencode_identity_matches(endpoint, session_id):
    current = _opencode_endpoint(session_id)
    return (current if current and endpoint
            and current.get("generation") == endpoint.get("generation") else None)


def _opencode_form_decimal(value, *, allow_infinity=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if allow_infinity and value in ("Infinity", "-Infinity"):
        return Decimal(value)
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if result.is_nan() or (result.is_infinite() and not allow_infinity):
        return None
    return result


def _opencode_form_option_rows(value):
    if not isinstance(value, list):
        return None
    rows, seen = [], set()
    for option in value:
        if (not isinstance(option, dict) or not isinstance(option.get("value"), str)
                or not option["value"] or not isinstance(option.get("label"), str)
                or not option["label"] or option["value"] in seen):
            return None
        seen.add(option["value"])
        rows.append({"value": option["value"], "label": option["label"],
                     "description": option.get("description")
                     if isinstance(option.get("description"), str) else ""})
    return rows


def _opencode_form_question(field, form_title):
    """Normalize one documented V2 field without losing its native key or value."""
    if not isinstance(field, dict):
        return None, "opencode-form-field-invalid"
    field_type = field.get("type")
    key = _safe_native_ref(field.get("key"))
    if (not key or not isinstance(field_type, str)
            or field_type not in {"string", "number", "integer", "boolean",
                                  "multiselect", "external"}):
        return None, "opencode-form-field-unsupported"
    base_keys = {"key", "type", "title", "description", "required", "hidden", "when"}
    type_keys = {
        "string": {"format", "minLength", "maxLength", "pattern", "placeholder",
                   "default", "options", "custom"},
        "number": {"minimum", "maximum", "default"},
        "integer": {"minimum", "maximum", "default"},
        "boolean": {"default"},
        "multiselect": {"options", "minItems", "maxItems", "custom", "default"},
        "external": {"url"},
    }
    if set(field).difference(base_keys | type_keys[field_type]):
        return None, "opencode-form-field-property-unsupported"
    common = {"id": key,
              "header": field.get("title") if isinstance(field.get("title"), str) else "",
              "question": field.get("title") if isinstance(field.get("title"), str)
              and field["title"] else form_title,
              "description": field.get("description")
              if isinstance(field.get("description"), str) else "",
              "field_type": field_type,
              "required": field.get("required", False),
              "hidden": field.get("hidden", False),
              "when": field.get("when", [])}
    if type(common["required"]) is not bool or type(common["hidden"]) is not bool:
        return None, "opencode-form-field-flags-invalid"
    if not isinstance(common["when"], list):
        return None, "opencode-form-condition-invalid"
    if field_type == "external":
        if not isinstance(field.get("url"), str):
            return None, "opencode-form-external-field-invalid"
        common["url"] = field["url"]
        return common, "opencode-form-external-field-unsupported"

    custom = field.get("custom", False)
    if type(custom) is not bool:
        return None, "opencode-form-custom-flag-invalid"

    if field_type in {"number", "integer"}:
        for name in ("minimum", "maximum"):
            if name in field and _opencode_form_decimal(field[name], allow_infinity=True) is None:
                return None, "opencode-form-numeric-bound-invalid"
            if name in field:
                common[name] = field[name]
        minimum = _opencode_form_decimal(field.get("minimum"), allow_infinity=True)
        maximum = _opencode_form_decimal(field.get("maximum"), allow_infinity=True)
        if minimum is not None and maximum is not None and minimum > maximum:
            return None, "opencode-form-numeric-bounds-invalid"

    if field_type == "string":
        for name in ("minLength", "maxLength"):
            value = field.get(name)
            if value is not None and (type(value) is not int or value < 0):
                return None, "opencode-form-string-bounds-invalid"
            if value is not None:
                common["min_length" if name == "minLength" else "max_length"] = value
        minimum, maximum = common.get("min_length"), common.get("max_length")
        if minimum is not None and maximum is not None and minimum > maximum:
            return None, "opencode-form-string-bounds-invalid"
        # Python and JavaScript do not share regex, URL, and date parsing semantics.
        if any(name in field for name in ("format", "pattern")):
            return common, "opencode-form-string-constraint-unsupported"

    options = field.get("options")
    common["options_present"] = options is not None
    if field_type == "multiselect" or options is not None:
        option_rows = _opencode_form_option_rows(options)
        if option_rows is None or (field_type == "multiselect" and not option_rows):
            return None, "opencode-form-options-invalid"
        if field_type == "string" and not option_rows and not custom:
            return common, "opencode-form-options-empty"
        common["choices"] = option_rows
        common["option_values"] = [row["value"] for row in option_rows]
    else:
        common["choices"] = None
        common["option_values"] = []

    common["custom"] = custom

    if field_type == "multiselect":
        for name in ("minItems", "maxItems"):
            value = field.get(name)
            if value is not None and (type(value) is not int or value < 0):
                return None, "opencode-form-multiselect-bounds-invalid"
            common["min_items" if name == "minItems" else "max_items"] = value
        minimum, maximum = common.get("min_items"), common.get("max_items")
        if minimum is not None and maximum is not None and minimum > maximum:
            return None, "opencode-form-multiselect-bounds-invalid"

    # A hidden required value has no user-visible input and no documented server defaulting.
    if common["hidden"] and common["required"]:
        return common, "opencode-form-hidden-required-field-unsupported"
    return common, None


def _opencode_form_conditions_supported(questions):
    earlier = {}
    for question in questions:
        for condition in question.get("when", []):
            if (not isinstance(condition, dict) or condition.get("op") not in {"eq", "neq"}
                    or not isinstance(condition.get("key"), str)
                    or condition["key"] not in earlier or "value" not in condition):
                return False
            target = earlier[condition["key"]]
            value = condition["value"]
            target_type = target["field_type"]
            if target_type == "boolean":
                valid = type(value) is bool
            elif target_type in {"number", "integer"}:
                valid = _opencode_form_decimal(value) is not None
            else:
                valid = isinstance(value, str)
                values = target.get("option_values", [])
                if valid and target.get("options_present") and not target.get("custom"):
                    valid = value in values
            if not valid:
                return False
        earlier[question["id"]] = question
    return True


def _opencode_form_schema_binding(title, fields):
    try:
        raw = json.dumps({"title": title, "fields": fields}, sort_keys=True,
                         separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _opencode_current_selected(base, *, requested_id=None):
    session_id = base["session_id"]
    endpoint = _opencode_endpoint(session_id)
    if endpoint is None:
        return {"state": "unknown", "reason": "opencode-server-identity-unavailable"}
    kind = "approval" if base["kind"] in {"approval", "permission"} else "question"
    if kind == "approval":
        collection = "permission"
    else:
        collection = "form"
    sid_path = urllib.parse.quote(session_id, safe="")
    list_result = _opencode_http(endpoint, "GET", f"/api/session/{sid_path}/{collection}")
    requests = _opencode_data(list_result)
    if list_result.get("status") != 200 or not isinstance(requests, list):
        return {"state": "unknown", "reason": "opencode-request-list-unavailable"}
    candidates = [row for row in requests if isinstance(row, dict)
                  and row.get("sessionID") == session_id
                  and _safe_native_ref(row.get("id")) is not None]
    wanted = requested_id or base.get("request_id") or base.get("item_id")
    if wanted is not None:
        matches = [row for row in candidates if row.get("id") == wanted]
    else:
        matches = candidates
    if len(matches) != 1:
        return {"state": "unknown", "reason": "opencode-request-missing-or-ambiguous"}
    request = matches[0]
    request_id = request["id"]
    id_path = urllib.parse.quote(request_id, safe="")
    detail_result = _opencode_http(
        endpoint, "GET", f"/api/session/{sid_path}/{collection}/{id_path}")
    detail = _opencode_data(detail_result)
    if (detail_result.get("status") != 200 or not isinstance(detail, dict)
            or detail.get("sessionID") != session_id or detail.get("id") != request_id):
        return {"state": "unknown", "reason": "opencode-request-detail-unavailable"}
    if not _opencode_identity_matches(endpoint, session_id):
        return {"state": "unknown", "reason": "opencode-server-replaced"}
    native_ref = {"transport": "opencode-http-v2", "generation": endpoint["generation"],
                  "request_id": request_id, "url": endpoint["url"],
                  "server_pid": endpoint["server_pid"],
                  "server_proc_start": endpoint["server_proc_start"],
                  "proc_start": endpoint["server_proc_start"],
                  "frontend_pid": endpoint["frontend_pid"],
                  "frontend_proc_start": endpoint["frontend_proc_start"],
                  "server_urls": endpoint["server_urls"],
                  "socket_inodes": endpoint["socket_inodes"]}
    if kind == "approval":
        turn_id = _safe_native_ref(detail.get("messageID"))
        if detail.get("state") not in (None, "pending"):
            return {"state": "unknown", "reason": "opencode-permission-not-pending"}
        request_detail = {
            "title": detail.get("title") if isinstance(detail.get("title"), str) else "",
            "operation": detail.get("type") if isinstance(detail.get("type"), str) else "",
            "metadata": detail.get("metadata") if isinstance(detail.get("metadata"), dict) else {},
            "pattern": detail.get("pattern"),
            "message_id": turn_id,
        }
        supported = bool(turn_id and (request_detail["title"] or request_detail["operation"]
                                      or request_detail["metadata"] or request_detail["pattern"]))
        return {"state": "open" if supported else "unknown",
                "reason": None if supported else "opencode-permission-binding-or-detail-incomplete",
                "kind": kind, "request_id": request_id, "turn_id": turn_id,
                "question_id": None, "detail": request_detail, "choices": None,
                "support": supported, "native_ref": native_ref}

    form_state = detail.get("state")
    form_status = form_state.get("status") if isinstance(form_state, dict) else None
    if form_status not in {"pending", "answered", "cancelled"}:
        return {"state": "unknown",
                "reason": "opencode-form-not-pending", "kind": kind,
                "request_id": request_id, "native_ref": native_ref}
    fields = detail.get("fields")
    if not isinstance(fields, list) or not fields:
        return {"state": "unknown", "reason": "opencode-form-needs-native-ui",
                "kind": kind, "request_id": request_id, "native_ref": native_ref}
    questions, field_keys, schema_error = [], [], None
    for field in fields:
        question, error = _opencode_form_question(
            field, detail.get("title") if isinstance(detail.get("title"), str) else "")
        if question is None:
            return {"state": "unknown", "reason": error,
                    "kind": kind, "request_id": request_id, "native_ref": native_ref}
        if question["id"] in field_keys:
            return {"state": "unknown", "reason": "opencode-form-field-keys-ambiguous",
                    "kind": kind, "request_id": request_id, "native_ref": native_ref}
        field_keys.append(question["id"])
        questions.append(question)
        schema_error = schema_error or error
    if not _opencode_form_conditions_supported(questions):
        schema_error = schema_error or "opencode-form-condition-unsupported"
    question_id = field_keys[0] if len(field_keys) == 1 else None
    metadata = detail.get("metadata") if isinstance(detail.get("metadata"), dict) else {}
    supplied_turns = [metadata[key] for key in ("turnID", "messageID")
                      if key in metadata and metadata[key] is not None]
    turn_refs = [_safe_native_ref(value) for value in supplied_turns]
    if any(value is None for value in turn_refs) or len(set(turn_refs)) > 1:
        schema_error = schema_error or "opencode-form-native-turn-invalid"
    turn_id = turn_refs[0] if turn_refs and all(turn_refs) else None
    title = detail.get("title") if isinstance(detail.get("title"), str) else ""
    schema_binding = _opencode_form_schema_binding(title, fields)
    if schema_binding is None:
        schema_error = schema_error or "opencode-form-schema-unbindable"
    native_ref.update({"session_id": session_id, "field_keys": field_keys,
                       "schema_binding": schema_binding})
    if len(questions) == 1:
        question = questions[0]
        native_ref.update({"field_type": question["field_type"],
                           "option_values": question.get("option_values", []),
                           "custom": question.get("custom", False),
                           "min_items": question.get("min_items"),
                           "max_items": question.get("max_items")})
    detail_value = {"title": title, "questions": questions}
    if len(questions) == 1:
        question = questions[0]
        detail_value.update({"question": question["question"],
                             "description": question["description"],
                             "field_type": question["field_type"]})
    choices = questions[0].get("choices") if len(questions) == 1 else None
    supported = schema_error is None and schema_binding is not None
    terminal = {"answered": "applied", "cancelled": "cancelled"}.get(form_status)
    return {"state": terminal if supported and terminal else "open" if supported else "unknown",
            "reason": "opencode-form-not-pending" if terminal else None if supported else
            (schema_error or "opencode-form-schema-unsupported"),
            "kind": kind, "request_id": request_id, "turn_id": turn_id,
            "question_id": question_id, "detail": detail_value,
            "choices": choices, "support": supported and terminal is None, "native_ref": native_ref,
            **({"result": {"source": "opencode-http-v2", "runtime": form_status,
                           "progress": "unknown"}} if supported and terminal else {})}


def _codex_control_path(argv):
    result = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--control":
            if result is not None or index + 1 >= len(argv):
                return None
            result = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--control="):
            if result is not None:
                return None
            result = arg.split("=", 1)[1]
        index += 1
    return result


def _codex_control_request(path, payload):
    try:
        path = Path(path)
        meta = os.lstat(path)
        if (not stat.S_ISSOCK(meta.st_mode) or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) & 0o077):
            return None
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(encoded) > 256 * 1024:
            return None
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(2.5)
        try:
            connection.connect(str(path))
            connection.sendall(encoded)
            response = bytearray()
            while b"\n" not in response:
                chunk = connection.recv(8192)
                if not chunk:
                    break
                response.extend(chunk)
                if len(response) > _CACHE_MAX_BYTES:
                    return None
        finally:
            connection.close()
        line, separator, remainder = bytes(response).partition(b"\n")
        if not separator or remainder.strip():
            return None
        value = json.loads(line.decode("utf-8"))
        return value if isinstance(value, dict) and value.get("schema_version") == 1 else None
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return None


def _codex_control(session_id):
    """Discover the one same-user managed gateway bound to this exact thread."""
    if not sys.platform.startswith(("linux", "darwin")) or not _safe_native_ref(session_id):
        return None
    matches = []
    try:
        if sys.platform == "darwin":
            import process_row
            pids = sorted(process_row.own_pids() or ())
        else:
            pids = sorted(int(path.name) for path in Path("/proc").iterdir()
                          if path.name.isdigit())
    except (OSError, ValueError):
        return None
    for pid in pids:
        if _proc_uid(pid) != os.getuid():
            continue
        start = _proc_start_ticks(pid)
        argv = _proc_argv(pid)
        if not start or not any(os.path.basename(arg) == "codex-managed-gateway.py" for arg in argv):
            continue
        control_path = _codex_control_path(argv)
        if not control_path or _proc_start_ticks(pid) != start:
            continue
        status = _codex_control_request(control_path, {"schema_version": 1, "op": "status"})
        if (not status or status.get("status") != "ready"
                or status.get("binding_blocked") is not False
                or status.get("thread_id") != session_id
                or status.get("upstream_clients") != 1
                or not isinstance(status.get("epoch"), int)
                or isinstance(status.get("epoch"), bool)):
            continue
        if _proc_start_ticks(pid) != start:
            continue
        matches.append({"path": control_path, "pid": pid, "proc_start": str(start),
                        "epoch": status["epoch"], "status": status})
    return matches[0] if len(matches) == 1 else None


def _codex_safe_ref(ref):
    if not isinstance(ref, dict):
        return False
    forbidden = {"detail", "question", "choices", "prompt", "draft", "response",
                 "command", "arguments", "output", "text", "payload"}
    if forbidden.intersection(ref):
        return False
    no_turn_elicitation = (ref.get("kind") == "elicitation"
                           and ref.get("method") == "mcpServer/elicitation/request"
                           and ref.get("turn_id") is None)
    return (ref.get("harness") == "codex"
            and isinstance(ref.get("session_id"), str)
            and _safe_request_id(ref.get("request_id")) is not None
            and (_safe_native_ref(ref.get("turn_id")) is not None or no_turn_elicitation))


def _codex_exact_binding(value):
    no_turn_elicitation = (isinstance(value, dict) and value.get("kind") == "elicitation"
                           and value.get("turn_id") is None)
    return (isinstance(value, dict) and value.get("harness") == "codex"
            and isinstance(value.get("session_id"), str)
            and _safe_request_id(value.get("request_id")) is not None
            and (_safe_native_ref(value.get("turn_id")) is not None or no_turn_elicitation))


def _codex_operation_available(value):
    status = value.get("status") if isinstance(value, dict) else None
    return (isinstance(status, str) and bool(status)
            and status.lower() not in {"unsupported", "unknown", "error", "rejected",
                                       "disconnected", "stale", "unavailable"})


def _codex_questions(detail):
    questions = detail.get("questions") if isinstance(detail, dict) else None
    if not isinstance(questions, list) or not questions:
        return None, "codex-question-list-unavailable"
    normalized = []
    seen = set()
    for question in questions:
        if not isinstance(question, dict):
            return None, "codex-question-schema-invalid"
        question_id = _safe_native_ref(question.get("id"))
        prompt = question.get("question")
        options = question.get("options")
        if (not question_id or question_id in seen or not isinstance(prompt, str) or not prompt
                or (options is not None and not isinstance(options, list))):
            return None, "codex-question-schema-invalid"
        seen.add(question_id)
        choices = None
        if isinstance(options, list):
            choices = []
            for option in options:
                if not isinstance(option, dict) or not isinstance(option.get("label"), str) \
                        or not option["label"]:
                    return None, "codex-question-options-invalid"
                choices.append({"value": option["label"], "label": option["label"],
                                "description": option.get("description")
                                if isinstance(option.get("description"), str) else ""})
        normalized.append({"id": question_id,
                           "header": question.get("header")
                           if isinstance(question.get("header"), str) else "",
                           "question": prompt, "choices": choices,
                           "is_other": bool(question.get("isOther")),
                           "is_secret": bool(question.get("isSecret"))})
    result = {"questions": normalized}
    if len(normalized) == 1:
        result["question"] = normalized[0]["question"]
        result["header"] = normalized[0]["header"]
    return {"detail": result,
            "question_id": normalized[0]["id"] if len(normalized) == 1 else None,
            "choices": normalized[0]["choices"] if len(normalized) == 1 else None}, None


def _codex_request_ref_matches(base, ref):
    if (not _codex_safe_ref(ref) or ref.get("session_id") != base.get("session_id")):
        return False
    wanted_id = base.get("request_id")
    if wanted_id is not None and not _same_request_id(wanted_id, ref.get("request_id")):
        return False
    for key in ("turn_id", "item_id"):
        wanted = base.get(key)
        if wanted is not None and ref.get(key) != wanted:
            return False
    return True


def _codex_retired_selected(base, control, saved_ref):
    saved_gateway = base.get("native_ref")
    if (not isinstance(saved_gateway, dict)
            or saved_gateway.get("transport") != "codex-managed-control"
            or saved_gateway.get("pid") != control.get("pid")
            or saved_gateway.get("proc_start") != control.get("proc_start")
            or saved_gateway.get("control_path") != control.get("path")
            or not _codex_request_ref_matches(base, saved_ref)):
        return None
    result = _codex_control_request(control["path"], {
        "schema_version": 1, "op": "interaction-detail", "ref": saved_ref})
    request = result.get("request") if isinstance(result, dict) else None
    if (not isinstance(request, dict) or not _codex_exact_binding(request)
            or request.get("session_id") != base.get("session_id")
            or not _same_request_id(request.get("request_id"), saved_ref.get("request_id"))
            or request.get("turn_id") != saved_ref.get("turn_id")):
        return None
    state = request.get("state")
    status = result.get("status")
    if state not in _SELECTED_STATES or status != state:
        return None
    return {"state": state, "kind": request.get("kind"),
            "request_id": request["request_id"], "turn_id": request.get("turn_id"),
            "detail": request.get("detail"), "support": False,
            "reason": "codex-native-request-" + state,
            "native_ref": saved_gateway, "gateway": control}


def _codex_current_selected(base, *, requested_id=None):
    session_id = base["session_id"]
    control = _codex_control(session_id)
    if control is None:
        return {"state": "unknown", "reason": "codex-managed-control-unavailable"}
    listing = _codex_control_request(control["path"], {
        "schema_version": 1, "op": "interaction-list", "session_id": session_id})
    requests = listing.get("requests") if isinstance(listing, dict) else None
    if not _codex_operation_available(listing) or not isinstance(requests, list):
        return {"state": "unknown", "reason": "codex-native-request-list-unavailable"}
    candidates = [ref for ref in requests if _codex_safe_ref(ref)
                  and ref.get("session_id") == session_id]
    wanted_id = requested_id if requested_id is not None else base.get("request_id")
    wanted_item = base.get("item_id")
    if wanted_id is not None:
        candidates = [ref for ref in candidates
                      if _same_request_id(ref.get("request_id"), wanted_id)]
    if wanted_item is not None:
        candidates = [ref for ref in candidates if ref.get("item_id") == wanted_item]
    saved = base.get("native_ref")
    saved_ref = saved.get("request") if isinstance(saved, dict) else None
    if isinstance(saved_ref, dict):
        exact = [ref for ref in candidates if ref == saved_ref]
        if exact:
            candidates = exact
        else:
            retired = _codex_retired_selected(base, control, saved_ref)
            if retired is not None:
                return retired
            if candidates:
                return {"state": "unknown", "reason": "codex-native-request-binding-changed"}
    if not candidates:
        return {"state": "unknown", "reason": "codex-native-request-missing-or-ambiguous"}
    if len(candidates) != 1:
        return {"state": "unknown", "reason": "codex-native-request-missing-or-ambiguous"}
    safe_ref = candidates[0]
    ref_epoch = safe_ref.get("connection_epoch", safe_ref.get("gateway_epoch", safe_ref.get("epoch")))
    if ref_epoch != control["epoch"]:
        retired = _codex_retired_selected(base, control, safe_ref)
        if retired is not None:
            return retired
        return {"state": "unknown", "reason": "codex-native-connection-replaced"}
    detail_result = _codex_control_request(control["path"], {
        "schema_version": 1, "op": "interaction-detail", "ref": safe_ref})
    request = detail_result.get("request") if isinstance(detail_result, dict) else None
    if (not _codex_operation_available(detail_result)
            or not _codex_exact_binding(request)
            or request.get("session_id") != session_id
            or not _same_request_id(request.get("request_id"), safe_ref.get("request_id"))
            or request.get("turn_id") != safe_ref.get("turn_id")):
        return {"state": "unknown", "reason": "codex-native-request-detail-unavailable"}
    request_epoch = request.get("connection_epoch", request.get("gateway_epoch", request.get("epoch")))
    if request_epoch is not None and request_epoch != control["epoch"]:
        return {"state": "unknown", "reason": "codex-native-request-not-current"}
    kind = request.get("kind")
    if request.get("state") != "open":
        return _codex_retired_selected(base, control, safe_ref) or {
            "state": "unknown", "reason": "codex-native-request-not-current"}
    if kind not in {"question", "approval", "elicitation"}:
        return {"state": "unknown", "kind": kind,
                "request_id": request.get("request_id"), "turn_id": request.get("turn_id"),
                "detail": request.get("detail"), "support": False,
                "reason": "codex-native-request-kind-unsupported",
                "native_ref": {"transport": "codex-managed-control",
                               "pid": control["pid"], "proc_start": control["proc_start"],
                               "control_path": control["path"], "epoch": control["epoch"],
                               "request": safe_ref}, "gateway": control}
    if not isinstance(request.get("detail"), (str, dict)):
        return {"state": "unknown", "reason": "codex-native-request-detail-invalid"}
    detail = request["detail"]
    question_id = request.get("question_id")
    choices = request.get("choices")
    reason = None
    if kind == "question":
        normalized, reason = _codex_questions(detail)
        if normalized is None:
            return {"state": "open", "kind": kind, "request_id": request["request_id"],
                    "turn_id": request["turn_id"], "detail": detail, "support": False,
                    "reason": reason, "native_ref": {"transport": "codex-managed-control",
                    "pid": control["pid"], "proc_start": control["proc_start"],
                    "control_path": control["path"], "epoch": control["epoch"],
                    "request": safe_ref}, "gateway": control}
        detail, question_id, choices = (normalized["detail"], normalized["question_id"],
                                        normalized["choices"])
    native_ref = {"transport": "codex-managed-control",
                  "pid": control["pid"], "proc_start": control["proc_start"],
                  "control_path": control["path"], "epoch": control["epoch"],
                  "request": safe_ref}
    support = kind in {"question", "approval"}
    reason = None
    native_support = request.get("support")
    if isinstance(native_support, dict) and native_support.get("approve_supported") is False:
        reason = native_support.get("reason")
    if kind == "elicitation":
        support = False
        reason = ("codex-native-turn-binding-unavailable" if request.get("turn_id") is None
                  else "codex-native-elicitation-requires-native-ui")
    return {"state": "open", "kind": kind, "request_id": request["request_id"],
            "turn_id": request["turn_id"], "route_id": request.get("route_id"),
            "question_id": question_id, "item_id": request.get("item_id"),
            "detail": detail, "choices": choices, "support": support, "reason": reason,
            "native_ref": native_ref,
            "gateway": control}


_OWNER_INPUT_BINDING_KEYS = ("attempt_id", "harness", "owner_route_id", "owner_route_hash",
                             "route_id", "route_hash", "parent_sid", "supervisor_lease_nonce",
                             "parent_harness", "owner_route_file", "route_file")


def _workflow_registry_paths():
    try:
        project_root = str(Path(__file__).resolve().parents[1])
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
        from tools.fleet.collectors import dispatch
        return tuple(Path(path).expanduser().resolve(strict=True)
                     for path in dispatch.human_gate_registry_paths())
    except (OSError, ValueError, TypeError, ImportError):
        return ()


def _workflow_current_item(item_id, source):
    """Re-read the exact S2/S3 wait from its registry source before showing detail."""
    try:
        import human_gate_observation
    except ImportError:
        return None, "workflow-wait-observer-unavailable"
    paths = _workflow_registry_paths()
    if not paths:
        return None, "workflow-registry-unavailable"
    matches = []
    for path in paths:
        try:
            result = human_gate_observation.read_answer_waits(
                jobs_paths=(path,), only_id=item_id)
        except Exception:
            return None, "workflow-wait-source-unknown"
        # Only the registry/route sources bind an S2/S3 answer; an unobserved native
        # S1/S4 source elsewhere on the board does not make this wait uncertain.
        if any(isinstance(row, dict) and row.get("state") == "unknown"
               and row.get("source") not in ("S1", "S4")
               for row in result.get("health", ())):
            return None, "workflow-wait-source-incomplete"
        matches.extend((path, item) for item in result.get("items", ())
                       if isinstance(item, dict) and item.get("id") == item_id
                       and item.get("source") == source)
    if len(matches) != 1:
        return None, ("workflow-wait-source-ambiguous" if matches else
                      "workflow-wait-no-longer-current")
    return matches[0], None


def _workflow_item_matches(base, item):
    for key in ("id", "source", "route_id", "attempt_id", "gate_id"):
        if base.get(key) != item.get(key):
            return False
    try:
        if abs(float(base.get("since")) - float(item.get("since"))) >= 0.001:
            return False
    except (TypeError, ValueError, OverflowError):
        return False
    old_hash = base.get("route_hash")
    if old_hash is not None and old_hash != item.get("route_hash"):
        return False
    old_owner, owner = base.get("owner") or {}, item.get("owner") or {}
    return (old_owner.get("harness") == owner.get("harness")
            and old_owner.get("session_id") == owner.get("session_id"))


def _owner_binding(metadata):
    return {key: str(metadata.get(key) or "") for key in _OWNER_INPUT_BINDING_KEYS}


def _workflow_owner_person_context(base, metadata, jobs):
    """Require the selected route's current effective native parent to answer."""
    env = os.environ
    if (env.get("AGENT_DISPATCH_REGISTERED_WORKER") == "1"
            or env.get("AGENT_DISPATCH_CHILD") == "1"
            or env.get("AGENT_DISPATCH_ATTEMPT_ID")):
        return False
    depth = env.get("AGENT_DISPATCH_DEPTH")
    if depth not in (None, "", "0"):
        return False
    try:
        import route_authority
        harness, session_id = route_authority.caller_identity()
    except Exception:
        return False
    owner = base.get("owner") if isinstance(base.get("owner"), dict) else {}
    parent_harness = metadata.get("parent_harness")
    parent_session = metadata.get("parent_sid")
    if not (harness and session_id and parent_harness and parent_session):
        return False
    try:
        import dispatch_seat_handover
        from peer_read_context import PeerReadContext

        read_context = PeerReadContext()
        effective_session = dispatch_seat_handover.effective_parent(
            metadata, jobs, read_context=read_context)
        effective_harness = dispatch_seat_handover.effective_parent_harness(
            metadata, jobs, read_context=read_context)
        owns = route_authority.owns(metadata, session_id, jobs, read_context=read_context)
    except Exception:
        return None  # the lineage could not be read: unknown, not another parent
    if owns is None:
        return None
    return bool(owns and harness == effective_harness == owner.get("harness")
                and session_id == effective_session == owner.get("session_id"))


def _workflow_owner_lineage(jobs, native_ref):
    """Return exact same-route owner attempts after validating the full replacement chain."""
    if not isinstance(native_ref, dict):
        return None
    selected = native_ref.get("attempt_id")
    expected = native_ref.get("owner_binding")
    if not _safe_native_ref(selected) or not isinstance(expected, dict):
        return None
    try:
        import dispatch_completion_join
        import dispatch_replacement

        effective, _mapping = dispatch_replacement.effective_attempts(jobs, {selected})
        if len(effective) != 1:
            return None
        effective_attempt = next(iter(effective))
        chain = []
        seen = set()
        current = selected
        for _ in range(64):
            if current in seen:
                return None
            seen.add(current)
            row = dispatch_completion_join.exact_attempt_row(jobs, current)
            metadata = row.metadata
            if (metadata.get("attempt_id") != current
                    or metadata.get("worker_type") != "owner"
                    or str(metadata.get("dispatch_depth")) != "1"):
                return None
            actual = _owner_binding(metadata)
            if current == selected:
                if actual != expected:
                    return None
            elif any(actual.get(key) != expected.get(key)
                     for key in _OWNER_INPUT_BINDING_KEYS
                     if key not in {"attempt_id", "supervisor_lease_nonce"}):
                return None
            chain.append(current)
            source = dispatch_replacement.source_binding(jobs, metadata)
            replacement = source[1] if source else None
            if not replacement:
                break
            try:
                dispatch_completion_join.exact_attempt_row(jobs, replacement)
            except Exception:
                # A durable reservation without a launched registry row cannot take delivery.
                break
            current = replacement
        else:
            return None
        if effective_attempt not in chain:
            return None
        return {"attempts": chain, "effective_attempt": effective_attempt}
    except Exception:
        return None


def _workflow_owner_snapshot(base, *, expected_native_ref=None):
    """Resolve a current S3 owner row and its existing public input surface."""
    match, error = _workflow_current_item(base.get("id"), "S3")
    if match is None:
        return None, error
    jobs, item = match
    if not _workflow_item_matches(base, item):
        return None, "workflow-owner-request-binding-changed"
    try:
        import dispatch_completion_join
        import dispatch_owner_input
        import route_authority
        row = dispatch_completion_join.exact_attempt_row(jobs, item["attempt_id"])
        metadata = row.metadata
        route_id = metadata.get("owner_route_id") or metadata.get("route_id")
        route_hash = metadata.get("owner_route_hash") or metadata.get("route_hash")
        if (metadata.get("worker_type") != "owner"
                or str(metadata.get("dispatch_depth")) != "1"
                or row.status != "done"
                or route_authority.answerable_owner_end(row.status, metadata) not in {"BLOCKED", "FAIL"}
                or route_id != item.get("route_id") or route_hash != item.get("route_hash")):
            return None, "workflow-owner-target-not-answerable"
        binding = _owner_binding(metadata)
        native_ref = {"transport": "hearting-owner-input", "jobs_path": str(jobs),
                      "source_id": item["id"], "attempt_id": item["attempt_id"],
                      "route_id": route_id, "route_hash": route_hash,
                      "owner_binding": binding}
        if expected_native_ref is not None and expected_native_ref != native_ref:
            return None, "workflow-owner-binding-changed"
        person = _workflow_owner_person_context(base, metadata, jobs)
        if not person:
            # Unknown (None) is the lineage that cannot be read now, not another parent.
            return {"jobs": jobs, "item": item, "native_ref": native_ref,
                    "observed": None, "support": False,
                    "reason": ("owner-correction-lineage-unverified" if person is None
                               else "owner-correction-native-parent-context-required")}, None
        lineage = _workflow_owner_lineage(jobs, native_ref)
        if not lineage:
            return {"jobs": jobs, "item": item, "native_ref": native_ref,
                    "observed": None, "support": False,
                    "reason": "owner-correction-lineage-unverified"}, None
        current_attempt = lineage["effective_attempt"]
        try:
            observed = dispatch_owner_input.inspect(jobs, current_attempt)
        except Exception as exc:
            return {"jobs": jobs, "item": item, "native_ref": native_ref,
                    "current_attempt_id": current_attempt,
                    "observed": None, "support": False,
                    "reason": "owner-correction-surface-unavailable:" + type(exc).__name__}, None
        unsettled = {"retained", "queued", "undelivered", "sending", "delivery-unknown"}
        if any((request.get("state") in unsettled
                or request.get("delivery_observation") in unsettled)
               for request in observed.get("requests", ()) if isinstance(request, dict)):
            return {"jobs": jobs, "item": item, "native_ref": native_ref,
                    "current_attempt_id": current_attempt,
                    "observed": observed, "support": False,
                    "reason": "owner-correction-already-pending"}, None
        return {"jobs": jobs, "item": item, "native_ref": native_ref,
                "current_attempt_id": current_attempt,
                "observed": observed, "support": True}, None
    except Exception as exc:
        return None, "owner-correction-target-unavailable:" + type(exc).__name__


def _workflow_owner_receipt(base, entry):
    """Read an already-claimed S3 correction receipt; never retry its delivery."""
    native_ref = base.get("native_ref")
    if (not isinstance(native_ref, dict)
            or native_ref.get("transport") != "hearting-owner-input"
            or not isinstance(entry, dict) or not entry.get("action_id")):
        return {"state": "unknown", "reason": "owner-correction-receipt-binding-missing"}
    try:
        paths = _workflow_registry_paths()
        jobs = Path(native_ref["jobs_path"]).resolve(strict=True)
        if jobs not in paths:
            return {"state": "unknown", "reason": "owner-correction-registry-changed"}
        import dispatch_owner_input
        lineage = _workflow_owner_lineage(jobs, native_ref)
        if not lineage:
            return {"state": "unknown", "reason": "owner-correction-target-replaced"}
        prior_result = entry.get("result") if isinstance(entry.get("result"), dict) else {}
        target = prior_result.get("target_attempt_id")
        lineage_attempts = lineage["attempts"]
        targets = [target] if target is not None else lineage_attempts
        if any(attempt not in lineage_attempts for attempt in targets):
            return {"state": "unknown", "reason": "owner-correction-target-outside-lineage"}
        matches = []
        for attempt in targets:
            try:
                observed = dispatch_owner_input.inspect(jobs, attempt)
            except Exception:
                continue
            matches.extend((attempt, request) for request in observed.get("requests", ())
                           if isinstance(request, dict)
                           and request.get("id") == entry.get("action_id"))
        if len(matches) != 1:
            return {"state": "unknown", "reason": "owner-correction-receipt-unavailable"}
        target, request = matches[0]
        request_state = request.get("state")
        if request_state == "turn-completed":
            state = "applied"
        elif request_state in {"retained", "queued", "accepted"}:
            state = "received"
        else:
            state = "unknown"
        result = {"status": request_state, "request_id": entry.get("action_id"),
                  "target_attempt_id": target}
        if request.get("delivery_observation"):
            result["delivery_observation"] = request["delivery_observation"]
        continuation = prior_result.get("continuation")
        if isinstance(continuation, dict):
            result["continuation"] = continuation
        return {"state": state, "result": result}
    except Exception as exc:
        return {"state": "unknown", "reason": "owner-correction-receipt-unavailable:" +
                type(exc).__name__}


def _stored_workflow_action(ref, *, display_reads=None):
    """Recover a selected workflow receipt after its source wait leaves the projection."""
    if not isinstance(ref, dict):
        return None
    native_ref = ref.get("native_ref")
    if (not isinstance(native_ref, dict)
            or native_ref.get("transport") not in {"hearting-owner-input", "hearting-human-gate"}):
        return None
    entry = _selected_entry(ref, display_reads=display_reads)
    if not entry or not entry.get("action_id"):
        return None
    identity = _selected_identity(ref)
    if identity is None:
        return None
    source = "S2" if native_ref.get("transport") == "hearting-human-gate" else "S3"
    return {**identity, "id": ref.get("selected_id") or ref.get("id"),
            "selected_id": ref.get("selected_id") or ref.get("id"),
            "item_id": identity.get("item_id"), "source": source,
            "attempt_id": native_ref.get("attempt_id"), "since": ref.get("since"),
            "detail": ref.get("detail"),
            "native_ref": native_ref}


def _selected_hints_match(values, base):
    for key in ("request_id", "turn_id", "item_id", "question_id", "gate_epoch"):
        supplied = values.get(key)
        actual = base.get(key)
        if supplied is None:
            continue
        if key == "gate_epoch":
            if type(supplied) is not int or supplied != actual:
                return False
            continue
        safe = _safe_request_id(supplied) if key == "request_id" else _safe_native_ref(supplied)
        if safe is None or (not _same_request_id(safe, actual) if key == "request_id"
                            else safe != actual):
            return False
    for key in ("source", "attempt_id", "gate_id"):
        if values.get(key) is not None and values.get(key) != base.get(key):
            return False
    return True


def _workflow_route_source(jobs, item):
    """Resolve the unique sealed route named by this current registry source."""
    try:
        from dispatch_registry_cache import registry_snapshot
        from tools.fleet import route as route_module

        snapshot = registry_snapshot(jobs)
        if not snapshot.complete:
            return None, None, "workflow-route-registry-incomplete"
        matches = set()
        for row in snapshot.view.route_alias_candidates():
            meta = row.completion_metadata()
            route_id = meta.get("owner_route_id") or meta.get("route_id")
            route_hash = meta.get("owner_route_hash") or meta.get("route_hash")
            route_file = meta.get("owner_route_file") or meta.get("route_file")
            if route_id == item.get("route_id") and route_hash == item.get("route_hash") and route_file:
                matches.add(str(route_file))
        if len(matches) != 1:
            return None, None, ("workflow-route-source-ambiguous" if matches else
                                "workflow-route-source-unavailable")
        path = Path(next(iter(matches))).expanduser().resolve(strict=True)
        route = route_module.load(str(path), item.get("route_hash"), item.get("route_id"))
        if (not isinstance(route, dict) or route.get("route_id") != item.get("route_id")
                or route.get("route_hash") != item.get("route_hash")):
            return None, None, "workflow-route-binding-changed"
        return path, route, None
    except Exception as exc:
        return None, None, "workflow-route-source-unavailable:" + type(exc).__name__


def _workflow_gate_source(jobs, item, *, allow_missing_artifact=False):
    """Bind a selected S2 row to the journal's current raise and sealed route."""
    route_path, route, error = _workflow_route_source(jobs, item)
    if route is None:
        return None, error
    try:
        import workflow_state as WS

        ledger_root, _ = WS.ledger_root_for(jobs)
        ledger = WS.WorkflowLedger(item["route_id"], item["route_hash"], root=ledger_root)
        journal = [row for row in ledger.journal()
                   if row.get("route_id") == item["route_id"]
                   and row.get("route_hash") == item["route_hash"]]
        resolution = WS.human_gate_resolution(journal, item.get("gate_id"))
        epoch = resolution.get("epoch")
        if (resolution.get("status") != "blocked" or type(epoch) is not int or epoch < 1
                or not resolution.get("raised_at")):
            return None, "workflow-gate-no-longer-current"
        try:
            raised_at = float(datetime.fromisoformat(
                str(resolution["raised_at"]).replace("Z", "+00:00")).timestamp())
            item_since = float(item.get("since"))
        except (TypeError, ValueError, OverflowError):
            return None, "workflow-gate-raise-time-invalid"
        if not math.isfinite(raised_at) or abs(raised_at - item_since) >= 0.001:
            return None, "workflow-gate-raise-changed"
        artifact = resolution.get("artifact")
        artifact_root = route.get("artifact_root")
        if not isinstance(artifact, str) or not isinstance(artifact_root, str):
            if allow_missing_artifact:
                return {"route_path": str(route_path), "route": route,
                        "resolution": resolution, "gate_epoch": epoch,
                        "artifact_sha256": None,
                        "response_error": "workflow-gate-artifact-unavailable"}, None
            return None, "workflow-gate-artifact-unavailable"
        artifact_path = Path(artifact).expanduser().resolve(strict=True)
        root_path = Path(artifact_root).expanduser().resolve(strict=True)
        if (not artifact_path.is_file()
                or root_path not in artifact_path.parents):
            return None, "workflow-gate-artifact-outside-root"
        artifact_sha256 = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
        recorded_digest = resolution.get("artifact_sha256")
        if recorded_digest is not None and recorded_digest != artifact_sha256:
            return None, "workflow-gate-artifact-changed"
        binding = {"route_path": str(route_path), "route": route,
                   "resolution": resolution, "gate_epoch": epoch,
                   "artifact_sha256": "sha256:" + artifact_sha256}
        return binding, None
    except Exception as exc:
        return None, "workflow-gate-journal-unavailable:" + type(exc).__name__


def _workflow_gate_interview(binding, item):
    """Load only the exact interview sealed on this gate raise, using its validator."""
    resolution = binding["resolution"]
    artifact = resolution.get("artifact")
    digest = binding.get("artifact_sha256")
    route = binding["route"]
    if not artifact or not digest or not isinstance(route.get("artifact_root"), str):
        return None, None
    try:
        import frame_interview as FI
        import human_gate_observation as HGO

        path = Path(artifact).expanduser().resolve(strict=True)
        if path.suffix.lower() != ".json":
            return None, None
        if not HGO._inside(path, route["artifact_root"]):
            return None, "workflow-interview-outside-artifact-root"
        if "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            return None, "workflow-interview-artifact-changed"
        interview = FI.load_json_file(path, kind="interview")
        if not FI.is_interview(interview):
            return None, None
        if (interview.get("route_id") != item.get("route_id") or FI.validate(interview)):
            return None, "workflow-interview-invalid"
        return interview, None
    except Exception as exc:
        return None, "workflow-interview-unavailable:" + type(exc).__name__


def _frame_gate_choice(interview, question, option):
    """One frame interview option as the board's choice (label as value; `means` with the scope line as ever; its
    own `description`; the scope line as `scope_note`, drawn once by `choice_descriptions`)."""
    import frame_interview as FI
    choice = {"value": option["label"], "label": option["label"]}
    note = FI.route_scope_note(interview, question.get("id"), option["label"])
    means = " ".join(part for part in (
        option["means"] if isinstance(option.get("means"), str) else "", note) if part)
    if means or isinstance(option.get("means"), str):
        choice["means"] = means
    if isinstance(option.get("description"), str) and option["description"].strip():
        choice["description"] = option["description"].strip()
    if note:
        choice["scope_note"] = note
    return choice


def _workflow_gate_detail(binding, item):
    """Build selected-only questions from the current gate or its sealed interview."""
    route = binding["route"]
    gate = item.get("gate_id")
    if binding.get("response_error"):
        # A current legacy raise can still keep its selected private draft.
        # Missing release input never becomes permission to release the gate.
        return {"detail": {"gate": gate, "question": item.get("question"),
                           "choices": item.get("choices") or []},
                "choices": [], "interview": None}, binding["response_error"]
    interview, error = _workflow_gate_interview(binding, item)
    if error:
        return None, error
    bindings = [row for row in route.get("human_gate_bindings", ())
                if isinstance(row, dict) and row.get("gate") == gate]
    if len(bindings) != 1:
        return None, "workflow-gate-route-binding-ambiguous"
    target_node = bindings[0].get("node")
    node = next((row for row in route.get("nodes", ())
                 if isinstance(row, dict) and row.get("id") == target_node), None)
    target = {"route_id": route.get("route_id"), "gate": gate, "node": target_node}
    if node:
        for key in ("title", "task", "description"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                target[key] = value.strip()[:240]
                break
    if interview is None:
        if binding["resolution"].get("interview"):
            return None, "workflow-interview-unavailable"
        detail = {"gate": gate, "target": target, "response_mode": "gate-decision",
                  "decision": "explicit", "questions": [{
                      "id": "gate-decision", "question": "Choose what to do with this human gate.",
                      "choices": [{"value": decision, "label": decision}
                                  for decision in ("proceed", "revise", "stop")],
                      "is_other": False,
                  }]}
        return {"detail": detail, "choices": ["proceed", "revise", "stop"],
                "interview": None}, None
    import frame_interview as FI
    words = ui_translator()
    questions = [{"id": FI.UNDERSTANDING_SLOT,
                  "question": interview["understanding"],
                  # A draft and a sent answer carry the value; the label is in the person's language.
                  "choices": [{"value": "I understand the restatement",
                               "label": words("frame.understood"),
                               "description": words("frame.understood_hint")}],
                  "recommended": 0, "is_other": True}]
    for question in interview.get("questions", ()):
        if not isinstance(question, dict):
            continue
        options = question.get("options") if isinstance(question.get("options"), list) else []
        choices = []
        for option in options:
            if not (isinstance(option, dict) and isinstance(option.get("label"), str)):
                continue
            choices.append(_frame_gate_choice(interview, question, option))
        entry = {"id": question["id"], "question": question["question"], "choices": choices,
                 # The existing frame answer validator accepts off-menu notes.
                 "is_other": True}
        # Every sealed interview question names its recommended option; relaying
        # surfaces show it, the person still chooses.
        recommended = question.get("recommended")
        if (type(recommended) is int and 0 <= recommended < len(choices)
                and len(choices) == len(options)):
            entry["recommended"] = recommended
        questions.append(entry)
    detail = {"gate": gate, "target": target, "response_mode": "frame-interview",
              "decision": "proceed", "questions": questions}
    return {"detail": detail, "choices": [], "interview": interview}, None


def _workflow_gate_receipt(base, entry):
    """Confirm one selected gate action from the release receipt and journal transition."""
    native = base.get("native_ref") if isinstance(base, dict) else None
    if (not isinstance(native, dict) or native.get("transport") != "hearting-human-gate"
            or not isinstance(entry, dict) or not entry.get("action_id")):
        return {"state": "unknown", "reason": "workflow-release-receipt-binding-missing"}
    jobs = native.get("jobs_path")
    route_path = native.get("route_path")
    route_id, route_hash, gate = native.get("route_id"), native.get("route_hash"), native.get("gate_id")
    epoch, request_id = native.get("gate_epoch"), entry.get("action_id")
    if (not isinstance(jobs, str) or not isinstance(route_path, str)
            or type(epoch) is not int or epoch < 1 or not isinstance(request_id, str)):
        return {"state": "unknown", "reason": "workflow-release-receipt-binding-invalid"}
    public_receipt = entry.get("result")
    if (not isinstance(public_receipt, dict) or public_receipt.get("route_id") != route_id
            or public_receipt.get("route_hash") != route_hash
            or public_receipt.get("gate") != gate or public_receipt.get("gate_epoch") != epoch
            or public_receipt.get("request_id") != request_id
            or public_receipt.get("decision") not in {"proceed", "revise", "stop"}
            or public_receipt.get("actor_kind") != "user"):
        return {"state": "unknown", "reason": "workflow-release-receipt-unconfirmed"}
    try:
        import workflow_state as WS

        ledger_root, _ = WS.ledger_root_for(jobs)
        ledger = WS.WorkflowLedger(route_id, route_hash, root=ledger_root)
        journal = [row for row in ledger.journal()
                   if row.get("route_id") == route_id and row.get("route_hash") == route_hash]
        releases = [(row, row.get("evidence")) for row in journal
                    if isinstance(row.get("evidence"), dict)
                    and row["evidence"].get("selected_request_id") == request_id]
        if any(evidence.get("released_gate") != gate
               or evidence.get("gate_epoch") != epoch
               or evidence.get("route_hash") != route_hash
               or evidence.get("decision") != public_receipt["decision"]
               for _row, evidence in releases):
            return {"state": "unknown", "reason": "workflow-release-request-binding-changed"}
        release = next((row for row, evidence in reversed(releases)
                        if evidence.get("released_gate") == gate
                        and evidence.get("gate_epoch") == epoch), None)
        person_release = any(evidence.get("actor_kind") == "user"
                             and evidence.get("released_gate") == gate
                             and evidence.get("decision") == public_receipt["decision"]
                             for _row, evidence in releases)
        sidecar = Path(route_path).with_name(Path(route_path).stem + ".gate-release.json")
        try:
            value = json.loads(sidecar.read_text(encoding="utf-8"))
        except FileNotFoundError:
            value = None
        rows = value.get("gate_releases") if isinstance(value, dict) else None
        sidecar_row = (next((row for row in reversed(rows or ())
                            if isinstance(row, dict) and row.get("request_id") == request_id
                            and row.get("gate") == gate and row.get("route_hash") == route_hash
                            and row.get("gate_epoch") == epoch), None)
                       if isinstance(value, dict) and value.get("route_id") == route_id else None)
        if (release is None
                or release.get("workflow_state") not in {
                    "RUNNING", "NEXT_REGISTERED", "FAILED_RETRYABLE", "CANCELLED"}
                or not person_release):
            return {"state": "unknown", "reason": "workflow-release-receipt-unconfirmed"}
        if sidecar_row is not None:
            recorded = sidecar_row.get("receipt")
            if (not isinstance(recorded, dict)
                    or any(recorded.get(key) != public_receipt.get(key) for key in
                           ("route_id", "route_hash", "gate", "gate_epoch", "request_id",
                            "decision", "actor_kind"))):
                return {"state": "unknown", "reason": "workflow-release-sidecar-mismatch"}
        return {"state": "applied", "result": {
            "action_id": request_id, "route_id": route_id, "route_hash": route_hash,
            "gate": gate, "gate_epoch": epoch, "decision": public_receipt["decision"],
            "workflow_state": public_receipt.get("workflow_state") or release.get("workflow_state"),
            "actor_kind": "user"}}
    except Exception as exc:
        return {"state": "unknown", "reason": "workflow-release-receipt-unavailable:" +
                type(exc).__name__}


def _selected_base(ref, *, display_reads=None):
    cache = _read_cache(display_reads=display_reads)
    if isinstance(ref, str):
        values = {"id": ref}
    elif isinstance(ref, dict):
        values = ref.get("selected_ref") if isinstance(ref.get("selected_ref"), dict) else ref
        if isinstance(ref.get("ref"), dict):
            values = ref["ref"]
    else:
        return None, "selected-wait-reference-invalid"
    item_id = values.get("id") or values.get("selected_id")
    if not isinstance(item_id, str):
        return None, "selected-wait-reference-invalid"
    # Message authority is its durable private source, not display-cache TTL.
    # The producer and collector remain read-only observers of that source.
    signal = _find_message(item_id, values.get("harness"), values.get("session_id"), display_reads=display_reads) \
        if item_id.startswith("S4:") else None
    if signal:
        base = _message_envelope(signal)
        named = tuple(values.get(key) or base[key] for key in ("harness", "session_id"))
        if named != (base["harness"], base["session_id"]):   # the board names the session that holds it now
            way = message_way(signal, read_context=display_reads.lineage if display_reads else None)
            if way is not None and named not in way:
                return None, "selected-item-identity-changed"
        if not _selected_hints_match(values, base):
            return None, "selected-message-reference-changed"
        supplied = values.get("native_ref")
        if supplied is not None and supplied != base["native_ref"]:
            return None, "selected-message-binding-changed"
        return base, None
    if cache is None:
        stored = _stored_workflow_action(ref, display_reads=display_reads)
        if stored is not None:
            return stored, None
        _request_producer()
        return None, "selected-wait-cache-unknown"
    item = next((row for row in cache["items"] if row.get("id") == item_id), None)
    if not isinstance(item, dict):
        stored = _stored_workflow_action(ref, display_reads=display_reads)
        if stored is not None:
            return stored, None
        return None, "selected-item-not-current"
    owner = item.get("owner") or {}
    harness, session_id = owner.get("harness"), owner.get("session_id")
    if harness not in {"claude", "codex", "opencode"} or not _safe_native_ref(session_id):
        return None, "selected-item-identity-unknown"
    for key, actual in (("harness", harness), ("session_id", session_id)):
        supplied = values.get(key)
        if supplied is not None and supplied != actual:
            return None, "selected-item-identity-changed"
    route_id = item.get("route_id")
    supplied_route = values.get("route_id")
    if route_id is not None and supplied_route not in (None, route_id):
        return None, "selected-route-changed"
    source = item.get("source")
    if source == "S1":
        hints = {}
        for key in ("request_id", "turn_id", "item_id", "question_id"):
            safe_ref = _safe_request_id if key == "request_id" else _safe_native_ref
            actual = safe_ref(item.get(key))
            supplied = safe_ref(values.get(key))
            if item.get(key) is not None and actual is None:
                return None, "selected-native-reference-invalid"
            if (actual is not None and supplied is not None
                    and (not _same_request_id(actual, supplied) if key == "request_id"
                         else actual != supplied)):
                return None, "selected-native-reference-changed"
            hints[key] = actual if actual is not None else supplied
        raw_kind = item.get("kind")
        if raw_kind not in {"decision", "approval", "permission", "elicitation"}:
            return None, "selected-kind-unsupported"
        return {"id": item_id, "source": source, "harness": harness,
                "session_id": session_id, "route_id": route_id, "kind": raw_kind,
                "since": item.get("since"), **hints,
                "native_ref": ref.get("native_ref") if isinstance(ref, dict) else None}, None

    if source == "S4":
        signal = next((value for value in read_signals(display_reads=display_reads)
                       if value.get("id") == item_id), None)
        if (signal is None or signal.get("harness") != harness
                or signal.get("session_id") != session_id):
            return None, "selected-marker-no-longer-current"
        native_ref = {"transport": "hearting-answer-marker", "signal_id": item_id,
                      "seat_key": signal["seat_key"], "sequence": signal.get("sequence")}
        supplied = ref.get("native_ref") if isinstance(ref, dict) else None
        if supplied is not None and supplied != native_ref:
            return None, "selected-marker-binding-changed"
        base = {"id": item_id, "source": source, "harness": harness,
                "session_id": session_id, "route_id": None, "kind": "decision",
                "request_id": item_id, "turn_id": None, "question_id": "marker-response",
                "since": item.get("since"), "question": signal.get("question"),
                "native_ref": native_ref}
        if not _selected_hints_match(values, base):
            return None, "selected-marker-reference-changed"
        return base, None

    if source not in {"S2", "S3"}:
        return None, "selected-item-source-unsupported"
    base = {"id": item_id, "source": source, "harness": harness,
            "session_id": session_id, "route_id": route_id, "route_hash": item.get("route_hash"),
            "attempt_id": item.get("attempt_id"), "gate_id": item.get("gate_id"),
            "kind": "decision", "since": item.get("since"), "owner": owner,
            "question": item.get("question"), "choices": item.get("choices") or []}
    if source == "S2":
        base.update({"request_id": item_id,
                     "turn_id": None,
                     "question_id": item.get("gate_id"),
                     "item_id": item.get("attempt_id")
                     if _safe_native_ref(item.get("attempt_id")) else None})
        match, error = _workflow_current_item(item_id, source)
        if match is None:
            stored = _stored_workflow_action(ref, display_reads=display_reads)
            if stored is not None:
                return stored, None
            return None, error
        jobs, current = match
        if not _workflow_item_matches(base, current):
            return None, "workflow-gate-binding-changed"
        binding, error = _workflow_gate_source(jobs, current, allow_missing_artifact=True)
        if binding is None:
            return None, error
        base["gate_epoch"] = binding["gate_epoch"]
        base["route_path"] = binding["route_path"]
        native_ref = {"transport": "hearting-human-gate", "jobs_path": str(jobs),
                      "source_id": item_id, "route_id": current.get("route_id"),
                      "route_hash": current.get("route_hash"), "gate_id": current.get("gate_id"),
                      "attempt_id": current.get("attempt_id"),
                      "route_path": binding["route_path"],
                      "artifact_sha256": binding["artifact_sha256"],
                      "gate_epoch": binding["gate_epoch"],
                      "raised_at": float(current.get("since"))}
    else:
        attempt_id = item.get("attempt_id")
        if not _safe_native_ref(attempt_id):
            return None, "workflow-owner-attempt-unknown"
        base.update({"request_id": item_id, "turn_id": None,
                     "question_id": "owner-correction", "item_id": attempt_id})
        snapshot, error = _workflow_owner_snapshot(base)
        if snapshot is None:
            stored = _stored_workflow_action(ref, display_reads=display_reads)
            if stored is not None:
                return stored, None
            return None, error
        native_ref = snapshot["native_ref"]
    if not _selected_hints_match(values, base):
        return None, "selected-workflow-reference-changed"
    supplied = ref.get("native_ref") if isinstance(ref, dict) else None
    if supplied is not None and supplied != native_ref:
        return None, "workflow-selected-binding-changed"
    base["native_ref"] = native_ref
    return base, None


def _selected_fallback(base, reason, *, state="unknown", display_reads=None):
    if base is None:
        base = {"harness": "unknown", "session_id": "", "kind": "question"}
    kind = "approval" if base.get("kind") in {"approval", "permission"} else "question"
    value = {"v": 1, "harness": base.get("harness"),
             "session_id": base.get("session_id"),
             "request_id": base.get("request_id"), "turn_id": base.get("turn_id"),
             "kind": kind, "detail": None, "state": state,
             "support": {"supported": False, "reason": reason},
             "actions": [], "result": {"reason": reason}}
    for key in ("route_id", "question_id", "item_id", "gate_epoch"):
        if base.get(key) is not None:
            value[key] = base[key]
    identity = _selected_identity(base)
    if identity is not None:
        value.update(identity)
    if base.get("id") or base.get("selected_id"):
        value["selected_id"] = base.get("id") or base["selected_id"]
    entry = _selected_entry(value, display_reads=display_reads)
    if entry:
        value["draft"] = entry.get("draft", "")
        if entry.get("action_id"):
            value["result"] = entry.get("result") or value["result"]
        if (value["state"] == "unknown"
                and entry.get("state") in {"submitted", "received", "applied", "cancelled", "expired"}):
                value["state"] = entry["state"]
    return value


def _selected_actions(kind, detail, native_ref):
    if kind != "approval":
        return ["reply"]
    request = native_ref.get("request") if isinstance(native_ref, dict) else None
    if (isinstance(request, dict)
            and request.get("method") == "item/fileChange/requestApproval"):
        changes = detail.get("changes") if isinstance(detail, dict) else None
        if (not isinstance(detail, dict) or detail.get("grantRoot") is not None
                or not isinstance(changes, list) or not changes
                or any(not isinstance(change, dict) or not isinstance(change.get("path"), str)
                       or not change["path"] for change in changes)):
            return ["reject", "defer"]
    if (isinstance(request, dict)
            and request.get("method") == "item/commandExecution/requestApproval"):
        available = detail.get("availableDecisions") if isinstance(detail, dict) else None
        if available is None:
            return ["approve", "reject", "defer"]  # legacy native one-request decisions
        if not isinstance(available, list):
            return ["defer"]
        actions = []
        if "accept" in available:
            actions.append("approve")
        if "decline" in available:
            actions.append("reject")
        actions.append("defer")
        return actions
    return ["approve", "reject", "defer"]


def _selected_envelope(base, resolved, *, display_reads=None):
    if not isinstance(resolved, dict):
        return _selected_fallback(base, "native-request-unavailable", display_reads=display_reads)
    request_id = _safe_request_id(resolved.get("request_id"))
    if request_id is None:
        request_id = base.get("request_id")
    turn_id = _safe_native_ref(resolved.get("turn_id")) or base.get("turn_id")
    route_id = base.get("route_id")
    native_route = _safe_native_ref(resolved.get("route_id"))
    if route_id is not None and native_route is not None and route_id != native_route:
        return _selected_fallback(base, "native-route-binding-changed", display_reads=display_reads)
    kind = resolved.get("kind") if resolved.get("kind") in {"question", "approval"} else (
        "approval" if base.get("kind") in {"approval", "permission"} else "question")
    envelope = {"v": 1, "harness": base["harness"], "session_id": base["session_id"],
                "request_id": request_id, "turn_id": turn_id, "kind": kind,
                "detail": resolved.get("detail"),
                "state": resolved.get("state") if resolved.get("state") in _SELECTED_STATES else "unknown"}
    if route_id is not None:
        envelope["route_id"] = route_id
    if base.get("source") in {"S2", "S3", "S4"}:
        envelope["source"] = base["source"]
    if type(base.get("gate_epoch")) is int and base["gate_epoch"] > 0:
        envelope["gate_epoch"] = base["gate_epoch"]
    question_id = _safe_native_ref(resolved.get("question_id")) or base.get("question_id")
    if question_id is not None:
        envelope["question_id"] = question_id
    item_id = _safe_native_ref(resolved.get("item_id")) or base.get("item_id")
    if item_id is not None:
        envelope["item_id"] = item_id
    choices = resolved.get("choices")
    if isinstance(choices, list):
        envelope["choices"] = choices
    if base.get("id"):
        envelope["selected_id"] = base["id"]
    native_ref = resolved.get("native_ref")
    if isinstance(native_ref, dict):
        envelope["native_ref"] = native_ref
    if isinstance(resolved.get("result"), dict):
        envelope["result"] = resolved["result"]
    support = bool(resolved.get("support"))
    reason = resolved.get("reason")
    envelope["support"] = {"supported": support}
    if isinstance(reason, str):
        envelope["support"]["reason"] = reason
        envelope["reason"] = reason
    entry = _selected_entry(envelope, display_reads=display_reads)
    if entry:
        envelope["draft"] = entry.get("draft", "")
        if entry.get("result") is not None and "result" not in envelope:
            envelope["result"] = entry["result"]
        if entry.get("state") in {"submitted", "received", "applied", "cancelled", "expired", "unknown"}:
            if envelope["state"] == "open":
                envelope["state"] = entry["state"]
            if entry.get("action_id"):
                envelope["action_id"] = entry["action_id"]
        if taker := _entry_taker(entry):
            envelope["taker"] = dict(zip(("harness", "session_id"), taker))
        # What the person sent, for their own panel's one line while it travels (rule 5).
        if envelope["state"] in _ANSWER_IN_TRANSIT and isinstance(entry.get("response"), dict):
            envelope["sent"] = entry["response"]
    if envelope["state"] == "open" and support:
        envelope["actions"] = _selected_actions(kind, envelope.get("detail"), native_ref)
    else:
        envelope["actions"] = []
    return envelope


def _selected_transport(base, requested_id=None, *, display_reads=None):
    try:
        if base.get("source") in {"S2", "S3", "S4"}:
            return _workflow_selected_transport(base, display_reads=display_reads)
        if base["harness"] == "codex":
            return _codex_current_selected(base, requested_id=requested_id)
        if base["harness"] == "opencode":
            return _opencode_current_selected(base, requested_id=requested_id)
        return {"state": "unknown", "reason": "claude-native-response-surface-unavailable"}
    except Exception:
        return {"state": "unknown", "reason": "native-request-observation-failed"}


def _workflow_selected_transport(base, *, display_reads=None):
    source = base.get("source")
    if (base.get("native_ref") or {}).get("transport") == "hearting-message-answer":
        signal = _message_source(base, display_reads=display_reads)
        if signal is None:
            return {"state": "unknown", "reason": "message-question-no-longer-current"}
        current = message_way(signal, read_context=display_reads.lineage if display_reads else None) is not None
        state = {"open": "open", "cancelled": "cancelled"}.get(signal.get("lifecycle"), "applied")
        entry = _selected_entry(base, display_reads=display_reads)
        if signal.get("completion") and entry and entry.get("action_id"):
            state = entry["state"]
        detail = signal["detail"]
        if state == "open" and _missed_answer(entry) is not None:
            # Over the question's own words, so the panel, Fleet and `questions list` all show why it is back.
            question = detail["questions"][0]
            detail = {**detail, "questions": [{**question, "question": ui_translator()(
                "questions.answer_not_received") + "\n\n" + str(question.get("question") or "")},
                *detail["questions"][1:]]}
        return {"state": state if current or state != "open" else "unknown", "kind": "question",
                "request_id": signal["id"], "turn_id": None, "question_id": "message-response",
                "detail": detail, "support": current and signal.get("lifecycle") == "open",
                "result": entry.get("result") if entry else None,
                "reason": None if current else "message-session-incarnation-unreadable",
                "native_ref": _message_ref(signal)}
    if source == "S4":
        signal = next((value for value in read_signals(display_reads=display_reads)
                       if value.get("id") == base.get("id")), None)
        if (signal is None or signal.get("harness") != base.get("harness")
                or signal.get("session_id") != base.get("session_id")):
            return {"state": "unknown", "reason": "selected-marker-no-longer-current"}
        native_ref = {"transport": "hearting-answer-marker", "signal_id": signal["id"],
                      "seat_key": signal["seat_key"], "sequence": signal.get("sequence")}
        if base.get("native_ref") != native_ref:
            return {"state": "unknown", "reason": "selected-marker-binding-changed"}
        return {"state": "open", "kind": "question", "request_id": base["request_id"],
                "turn_id": None, "question_id": base["question_id"],
                "detail": {"question": signal.get("question"), "choices": []},
                "choices": [], "support": False,
                "reason": "marker-has-no-bound-native-response-surface",
                "native_ref": native_ref}

    entry = _selected_entry(base, display_reads=display_reads)
    if source == "S3" and entry and entry.get("action_id"):
        receipt = _workflow_owner_receipt(base, entry)
        return {"state": receipt["state"], "kind": "question",
                "request_id": base["request_id"], "turn_id": base["turn_id"],
                "route_id": base.get("route_id"), "question_id": base.get("question_id"),
                "item_id": base.get("item_id"),
                "detail": base.get("detail") or {"question": base.get("question"), "choices": []},
                "choices": [], "support": True, "reason": receipt.get("reason"),
                "result": receipt.get("result"), "native_ref": base.get("native_ref")}

    if source == "S2" and entry and entry.get("action_id"):
        receipt = _workflow_gate_receipt(base, entry)
        return {"state": receipt["state"], "kind": "question",
                "request_id": base.get("request_id"), "turn_id": None,
                "route_id": base.get("route_id"), "question_id": base.get("question_id"),
                "gate_epoch": base.get("gate_epoch"), "detail": base.get("detail"),
                "choices": [], "support": True, "reason": receipt.get("reason"),
                "result": receipt.get("result"), "native_ref": base.get("native_ref")}

    match, error = _workflow_current_item(base.get("id"), source)
    if match is None:
        return {"state": "unknown", "reason": error}
    jobs, item = match
    if not _workflow_item_matches(base, item):
        return {"state": "unknown", "reason": "workflow-selected-binding-changed"}
    if source == "S2":
        binding, error = _workflow_gate_source(jobs, item, allow_missing_artifact=True)
        if binding is None:
            return {"state": "unknown", "reason": error}
        native_ref = {"transport": "hearting-human-gate", "jobs_path": str(jobs),
                      "source_id": item["id"], "route_id": item.get("route_id"),
                      "route_hash": item.get("route_hash"), "gate_id": item.get("gate_id"),
                      "attempt_id": item.get("attempt_id"), "route_path": binding["route_path"],
                      "artifact_sha256": binding["artifact_sha256"],
                      "gate_epoch": binding["gate_epoch"],
                      "raised_at": float(item.get("since"))}
        if base.get("native_ref") != native_ref:
            return {"state": "unknown", "reason": "workflow-gate-binding-changed"}
        detail, detail_error = _workflow_gate_detail(binding, item)
        return {"state": "open", "kind": "question", "request_id": base["request_id"],
                "turn_id": None, "route_id": item.get("route_id"),
                "question_id": item.get("gate_id"), "gate_epoch": binding["gate_epoch"],
                "detail": detail.get("detail") if detail else None,
                "choices": detail.get("choices", []) if detail else [],
                "support": bool(detail) and not detail_error, "reason": detail_error,
                "native_ref": native_ref}

    snapshot, error = _workflow_owner_snapshot(base, expected_native_ref=base.get("native_ref"))
    if snapshot is None:
        return {"state": "unknown", "reason": error}
    support = bool(snapshot.get("support"))
    return {"state": "open", "kind": "question", "request_id": base["request_id"],
            "turn_id": base["turn_id"], "route_id": item.get("route_id"),
            "question_id": "owner-correction", "item_id": item.get("attempt_id"),
            "detail": {"question": item.get("question"), "choices": []}, "choices": [],
            "support": support,
            "reason": snapshot.get("reason") or (None if support else "owner-correction-surface-unavailable"),
            "native_ref": snapshot["native_ref"]}


def read_selected_request(ref, *, display_reads=None):
    """Read one selected current native request; details never enter shared projections."""
    base, reason = _selected_base(ref, display_reads=display_reads)
    if base is None:
        # An expired/temporarily missing projection cannot authorize a reply,
        # but the caller's exact selected identity can still recover its draft.
        return _selected_fallback(ref if _selected_identity(ref) is not None else None, reason, display_reads=display_reads)
    requested_id = base.get("request_id")
    resolved = _selected_transport(base, requested_id=requested_id, display_reads=display_reads)
    if not isinstance(resolved, dict):
        return _selected_fallback(base, "native-request-unavailable", display_reads=display_reads)
    resolved_id = _safe_request_id(resolved.get("request_id"))
    resolved_turn = _safe_native_ref(resolved.get("turn_id"))
    resolved_base = dict(base)
    if resolved_id is not None:
        resolved_base["request_id"] = resolved_id
    if resolved_turn:
        resolved_base["turn_id"] = resolved_turn
    if (base.get("request_id") is not None and resolved_id is not None
            and base["request_id"] != resolved_id):
        return _selected_fallback(resolved_base, "native-request-binding-changed", display_reads=display_reads)
    if (base.get("turn_id") is not None and resolved_turn is not None
            and base["turn_id"] != resolved_turn):
        return _selected_fallback(resolved_base, "native-turn-binding-changed", display_reads=display_reads)
    old_native_ref = base.get("native_ref")
    new_native_ref = resolved.get("native_ref")
    if old_native_ref is not None and old_native_ref != new_native_ref:
        return _selected_fallback(resolved_base, "native-transport-incarnation-changed", display_reads=display_reads)
    if (base.get("route_id") is not None and resolved.get("route_id") is not None
            and base["route_id"] != resolved.get("route_id")):
        return _selected_fallback(resolved_base, "native-route-binding-changed", display_reads=display_reads)
    envelope = _selected_envelope(resolved_base, resolved, display_reads=display_reads)
    if envelope["state"] in {"submitted", "received", "applied", "cancelled", "expired"}:
        identity = _selected_identity(envelope)
        previous = _selected_entry(envelope, display_reads=display_reads) if identity is not None else None
        if previous is None and (envelope.get("native_ref") or {}).get("transport") == "hearting-message-answer":
            identity = None   # a message question's end is its source's: reading it makes no answer slot
        if identity is not None:
            previous = previous or {"draft": "", "state": "open"}
            if previous.get("state") != envelope["state"]:
                if display_reads is not None:
                    # Receipt reconciliation rechecks the current source and overlay before any write.
                    return read_selected_request(ref)
                previous["state"] = envelope["state"]
                if envelope["state"] == "applied":
                    previous["draft"] = ""
                receipt = resolved.get("result")
                source = ({"S3": "hearting-owner-input", "S2": "hearting-human-gate"}
                          .get(base.get("source")) or
                          ("opencode-http-v2" if base.get("harness") == "opencode"
                           else "codex-managed-gateway"))
                previous["result"] = {"source": source, **receipt} if isinstance(receipt, dict) else {
                    "source": source, "status": envelope["state"]}
                if _store_selected_entry(envelope, previous):
                    stored = _selected_entry(envelope)
                    if stored:
                        envelope["state"] = stored.get("state", envelope["state"])
                        envelope["result"] = stored.get("result", envelope.get("result"))
                        envelope["draft"] = stored.get("draft", envelope.get("draft", ""))
    return envelope


def write_selected_draft(ref, draft):
    """Persist only a selected request's private draft in the owner-only cache overlay."""
    base, reason = _selected_base(ref)
    if base is None:
        return _selected_fallback(ref if _selected_identity(ref) is not None else None, reason)
    if isinstance(ref, dict) and ref.get("state") in {"applied", "cancelled", "expired"}:
        return dict(ref)
    identity = _selected_identity(ref) if isinstance(ref, dict) else None
    if (identity is None or identity.get("harness") != base["harness"]
            or identity.get("session_id") != base["session_id"]
            or identity.get("route_id") != base.get("route_id")):
        return _selected_fallback(base, "exact-selected-request-binding-required")
    if not isinstance(draft, str) or len(draft.encode("utf-8")) > _SELECTED_DRAFT_MAX:
        return _selected_fallback(base, "selected-draft-invalid")
    envelope = dict(ref)
    envelope["selected_id"] = base["id"]
    if (base.get("native_ref") or {}).get("transport") == "hearting-message-answer":
        # A draft from a screen opened before its question ended makes no answer record of it again.
        # No lock: a close landing between this read and the store below is not excluded.
        lifecycle = (_message_source(base) or {}).get("lifecycle")
        if lifecycle != "open":
            return _selected_fallback(base, "message-question-no-longer-current", state={
                "answered": "applied", "cancelled": "cancelled"}.get(lifecycle, "unknown"))
    previous = _selected_entry(envelope)
    if previous and (previous.get("state") in {"submitted", "received", "applied",
                                                "cancelled", "expired"}
                     or (previous.get("state") == "unknown" and previous.get("action_id"))):
        return _selected_fallback(base, "selected-response-already-settled-or-ambiguous",
                                  state=previous["state"])
    entry = previous or {"draft": "", "state": "open"}
    draft_state = "unknown" if ref.get("state") == "unknown" else "open"
    entry["draft"] = draft
    entry["state"] = draft_state
    if not _store_selected_entry(envelope, entry):
        return _selected_fallback(base, "selected-draft-storage-unavailable")
    updated = dict(ref)
    updated.update({"selected_id": base["id"], "draft": draft, "state": draft_state})
    return updated


def _opencode_form_active(question, native_answers):
    for condition in question.get("when", []):
        value = native_answers.get(condition["key"])
        if value is None:
            return False
        hit = (any(item == condition["value"] for item in value)
               if isinstance(value, list) else value == condition["value"])
        if (condition["op"] == "eq" and not hit) or (condition["op"] == "neq" and hit):
            return False
    return True


def _opencode_form_answers(envelope, answers):
    """Validate portable field answers and return the exact native typed answer map."""
    detail = envelope.get("detail") if isinstance(envelope, dict) else None
    native_ref = envelope.get("native_ref") if isinstance(envelope, dict) else None
    questions = detail.get("questions") if isinstance(detail, dict) else None
    if (not isinstance(native_ref, dict) or native_ref.get("transport") != "opencode-http-v2"
            or not isinstance(questions, list) or not questions
            or not isinstance(answers, dict)):
        return None, "opencode-form-schema-unavailable"
    field_keys = [question.get("id") for question in questions
                  if isinstance(question, dict)]
    if (len(field_keys) != len(questions) or not field_keys
            or len(set(field_keys)) != len(field_keys)
            or native_ref.get("field_keys") != field_keys
            or not set(answers).issubset(set(field_keys))):
        return None, "opencode-form-answer-keys-invalid"

    result, native_answers = {}, {}
    for question in questions:
        key = question["id"]
        active = _opencode_form_active(question, native_answers)
        supplied = key in answers
        if not active:
            if supplied:
                return None, "opencode-form-inactive-field-answer"
            continue
        if question.get("hidden") is True:
            if supplied:
                return None, "opencode-form-hidden-field-answer"
            if question.get("required") is True:
                return None, "opencode-form-hidden-required-field-unsupported"
            continue
        if not supplied:
            if question.get("required") is True:
                return None, "opencode-form-required-answer-missing"
            continue
        values = answers[key]
        if not isinstance(values, list):
            return None, "opencode-form-answer-shape-invalid"
        field_type = question.get("field_type")
        required = question.get("required") is True
        option_values = question.get("option_values", [])
        custom = question.get("custom") is True

        if field_type == "string":
            if len(values) != 1:
                return None, "opencode-string-answer-count-invalid"
            if not isinstance(values[0], str):
                return None, "opencode-form-string-answer-invalid"
            value = values[0]
            if not value and not required:
                continue
            if not value:
                return None, "opencode-form-required-answer-empty"
            try:
                length = len(value.encode("utf-16-le")) // 2
            except UnicodeEncodeError:
                return None, "opencode-form-string-answer-invalid"
            minimum, maximum = question.get("min_length"), question.get("max_length")
            if ((minimum is not None and length < minimum)
                    or (maximum is not None and length > maximum)):
                return None, "opencode-form-string-answer-length-invalid"
            if question.get("options_present") and not custom and value not in option_values:
                return None, "opencode-answer-not-in-current-options"
            native_value = value

        elif field_type in {"number", "integer"}:
            if len(values) != 1:
                return None, "opencode-form-numeric-answer-invalid"
            raw = values[0]
            if isinstance(raw, str) and not raw.strip() and not required:
                continue
            numeric = _opencode_form_decimal(raw)
            if numeric is None:
                return None, "opencode-form-numeric-answer-invalid"
            minimum = _opencode_form_decimal(question.get("minimum"), allow_infinity=True)
            maximum = _opencode_form_decimal(question.get("maximum"), allow_infinity=True)
            if ((question.get("minimum") is not None and minimum is None)
                    or (question.get("maximum") is not None and maximum is None)):
                return None, "opencode-form-numeric-bound-invalid"
            if ((minimum is not None and numeric < minimum)
                    or (maximum is not None and numeric > maximum)):
                return None, "opencode-form-numeric-answer-out-of-bounds"
            if field_type == "integer":
                if numeric != numeric.to_integral_value():
                    return None, "opencode-form-integer-answer-invalid"
                if not -9007199254740991 <= numeric <= 9007199254740991:
                    return None, "opencode-form-integer-answer-unsafe"
                native_value = int(numeric)
            else:
                native_value = float(numeric)
                if (not math.isfinite(native_value)
                        or Decimal(str(native_value)) != numeric):
                    return None, "opencode-form-number-answer-unsafe"

        elif field_type == "boolean":
            if len(values) != 1 or type(values[0]) is not bool:
                return None, "opencode-form-boolean-answer-explicit-required"
            native_value = values[0]

        elif field_type == "multiselect":
            if any(not isinstance(value, str) for value in values):
                return None, "opencode-form-multiselect-answer-invalid"
            if not values and not required and question.get("min_items") in (None, 0):
                continue
            minimum, maximum = question.get("min_items"), question.get("max_items")
            if ((minimum is not None and len(values) < minimum)
                    or (maximum is not None and len(values) > maximum)):
                return None, "opencode-answer-count-invalid"
            if len(set(values)) != len(values):
                return None, "opencode-answer-duplicate-option"
            if not custom and any(value not in option_values for value in values):
                return None, "opencode-answer-not-in-current-options"
            native_value = list(values)

        else:
            return None, "opencode-form-type-unsupported"
        result[key] = native_value
        native_answers[key] = native_value

    return result, None


def _opencode_turnless_form_binding(envelope):
    if (not isinstance(envelope, dict) or envelope.get("harness") != "opencode"
            or envelope.get("kind") != "question" or envelope.get("turn_id") is not None):
        return False
    native_ref = envelope.get("native_ref")
    detail = envelope.get("detail")
    questions = detail.get("questions") if isinstance(detail, dict) else None
    if (not isinstance(native_ref, dict) or native_ref.get("transport") != "opencode-http-v2"
            or native_ref.get("session_id") != envelope.get("session_id")
            or native_ref.get("request_id") != envelope.get("request_id")
            or not isinstance(native_ref.get("generation"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", native_ref["generation"])
            or not isinstance(native_ref.get("schema_binding"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", native_ref["schema_binding"])
            or type(native_ref.get("server_pid")) is not int or native_ref["server_pid"] < 1
            or not _safe_native_ref(native_ref.get("proc_start"))
            or not isinstance(native_ref.get("field_keys"), list)
            or not isinstance(questions, list) or not questions):
        return False
    keys = [question.get("id") for question in questions if isinstance(question, dict)]
    return (len(keys) == len(questions) and len(set(keys)) == len(keys)
            and keys == native_ref["field_keys"]
            and _safe_request_id(envelope.get("request_id")) is not None
            and _safe_native_ref(envelope.get("session_id")) is not None)


def _portable_response(envelope, response):
    if not isinstance(response, dict):
        return None, "response-shape-invalid"
    if envelope.get("kind") == "approval":
        if set(response) != {"decision"} or response.get("decision") not in {"approve", "reject", "defer"}:
            return None, "approval-decision-required"
        return {"decision": response["decision"]}, None
    if envelope.get("kind") != "question" or set(response) != {"answers"}:
        return None, "question-answer-required"
    answers = response.get("answers")
    detail = envelope.get("detail")
    questions = detail.get("questions") if isinstance(detail, dict) else None
    native_ref = envelope.get("native_ref")
    if (envelope.get("harness") == "opencode" and isinstance(native_ref, dict)
            and native_ref.get("transport") == "opencode-http-v2"):
        if not isinstance(questions, list) or not questions:
            return None, "opencode-form-schema-unavailable"
        question_by_id = {question.get("id"): question for question in questions
                          if isinstance(question, dict)}
        if (len(question_by_id) != len(questions) or not isinstance(answers, dict)
                or not set(answers).issubset(set(question_by_id))):
            return None, "opencode-form-answer-keys-invalid"
        normalized = {}
        for question_id, values in answers.items():
            question = question_by_id[question_id]
            if not isinstance(values, list):
                return None, "opencode-form-answer-shape-invalid"
            field_type = question.get("field_type")
            if field_type in {"string", "multiselect"}:
                valid = all(isinstance(value, str)
                            and len(value.encode("utf-8")) <= _SELECTED_DRAFT_MAX
                            for value in values)
            elif field_type in {"number", "integer"}:
                valid = all(not isinstance(value, bool)
                            and isinstance(value, (int, float, str))
                            and (not isinstance(value, float) or math.isfinite(value))
                            and (not isinstance(value, str)
                                 or len(value.encode("utf-8")) <= _SELECTED_DRAFT_MAX)
                            for value in values)
            elif field_type == "boolean":
                if not all(type(value) is bool for value in values):
                    return None, "opencode-form-boolean-answer-explicit-required"
                valid = True
            else:
                valid = False
            if not valid:
                return None, "opencode-form-answer-value-invalid"
            normalized[question_id] = list(values)
        try:
            if len(json.dumps(normalized, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 16_384:
                return None, "opencode-form-answer-too-large"
        except (TypeError, ValueError):
            return None, "opencode-form-answer-value-invalid"
        return {"answers": normalized}, None
    if isinstance(questions, list) and questions:
        question_ids = [_safe_native_ref(question.get("id"))
                        if isinstance(question, dict) else None for question in questions]
        if any(question_id is None for question_id in question_ids) \
                or len(set(question_ids)) != len(question_ids):
            return None, "native-question-identities-invalid"
    else:
        question_id = _safe_native_ref(envelope.get("question_id"))
        question_ids = [question_id] if question_id is not None else []
    if not isinstance(answers, dict) or not question_ids or set(answers) != set(question_ids):
        return None, "nonempty-exact-question-answer-required"
    normalized = {}
    for question_id in question_ids:
        values = answers.get(question_id)
        if (not isinstance(values, list) or not values
                or any(not isinstance(value, str) or not value.strip()
                       or len(value.encode("utf-8")) > _SELECTED_DRAFT_MAX for value in values)):
            return None, "nonempty-exact-question-answer-required"
        normalized[question_id] = list(values)
    return {"answers": normalized}, None


def _native_response_error(envelope, portable):
    """Check a portable response against the exact selected native request shape."""
    native_ref = envelope.get("native_ref")
    detail = envelope.get("detail")
    if (envelope.get("harness") == "opencode" and envelope.get("kind") == "question"
            and isinstance(native_ref, dict)
            and native_ref.get("transport") == "opencode-http-v2"):
        return _opencode_form_answers(envelope, portable.get("answers"))[1]
    if isinstance(native_ref, dict) and native_ref.get("transport") == "hearting-owner-input":
        return None
    if isinstance(native_ref, dict) and native_ref.get("transport") == "hearting-human-gate":
        if (envelope.get("source") != "S2" or type(envelope.get("gate_epoch")) is not int
                or envelope.get("gate_epoch") != native_ref.get("gate_epoch")
                or not isinstance(detail, dict)):
            return "workflow-gate-binding-invalid"
        questions = detail.get("questions")
        if not isinstance(questions, list) or not questions:
            return "workflow-gate-questions-unavailable"
        answers = portable.get("answers") if isinstance(portable, dict) else None
        if not isinstance(answers, dict) or set(answers) != {row.get("id") for row in questions}:
            return "workflow-gate-answer-set-incomplete"
        for question in questions:
            if not isinstance(question, dict):
                return "workflow-gate-question-invalid"
            values = answers.get(question.get("id"))
            mixed = detail.get("response_mode") == "frame-interview" and question.get("is_other") is True
            if not isinstance(values, list) or len(values) not in ({1, 2} if mixed else {1}):
                return "workflow-gate-answer-count-invalid"
            choices = question.get("choices")
            allowed = {choice.get("value", choice.get("label")) for choice in choices
                       if isinstance(choice, dict)} if isinstance(choices, list) else set()
            if len(values) == 2 and values[0] not in allowed:
                return "workflow-gate-answer-not-current-option"
            if values[0] not in allowed and question.get("is_other") is not True:
                return "workflow-gate-answer-not-current-option"
        return None
    if isinstance(native_ref, dict) and native_ref.get("transport") == "hearting-answer-marker":
        return "workflow-response-surface-unavailable"
    if envelope.get("kind") == "approval":
        decision = portable.get("decision")
        if decision == "defer":
            return None
        request_ref = native_ref.get("request") if isinstance(native_ref, dict) else None
        if (isinstance(request_ref, dict)
                and request_ref.get("method") == "item/commandExecution/requestApproval"):
            available = detail.get("availableDecisions") if isinstance(detail, dict) else None
            native_decision = "accept" if decision == "approve" else "decline"
            if available is not None and (
                    not isinstance(available, list) or native_decision not in available):
                return "codex-command-decision-not-available"
        if decision not in _selected_actions("approval", detail, native_ref):
            return "native-approval-decision-not-available"
        return None

    answers = portable["answers"]
    harness = envelope.get("harness")
    if harness == "codex" and isinstance(detail, dict):
        questions = detail.get("questions")
        if not isinstance(questions, list):
            question_id = envelope.get("question_id")
            questions = [{"id": question_id, "choices": envelope.get("choices")
                          if isinstance(envelope.get("choices"), list) else None,
                          "is_other": False}]
        for question in questions:
            if not isinstance(question, dict):
                return "codex-question-schema-invalid"
            question_id = question.get("id")
            values = answers.get(question_id, [])
            choices = question.get("choices", question.get("options"))
            if (isinstance(choices, list) and not question.get("is_other")
                    and any(value not in {
                        option.get("value", option.get("label"))
                        for option in choices if isinstance(option, dict)
                    } for value in values)):
                return "codex-answer-not-in-current-options"
    return None


def _frame_interview_answers(detail, interview, answers):
    """Keep the selected value and its note in the frame's existing answer fields."""
    import frame_interview as FI
    asked = []
    for question in detail.get("questions", ()):
        values = answers.get(question.get("id"))
        if not isinstance(values, list) or len(values) not in {1, 2}:
            return None
        options = [choice.get("value", choice.get("label"))   # what `values` holds
                   for choice in question.get("choices", ()) if isinstance(choice, dict)]
        asked.append({"question": question.get("question"), "options": options,
                      "answer": values[0], **({"note": values[1]} if len(values) == 2 else {})})
    return FI.answers_from_native(interview, asked)


def _workflow_gate_submit(envelope, portable, action_id):
    """Submit a current person's explicit S2 decision through the normal release CLI."""
    base, error = _selected_base(envelope)
    if base is None:
        return "unknown", {"reason": error}
    match, error = _workflow_current_item(base.get("id"), "S2")
    if match is None:
        return "unknown", {"reason": error}
    jobs, item = match
    if not _workflow_item_matches(base, item):
        return "unknown", {"reason": "workflow-gate-binding-changed"}
    binding, error = _workflow_gate_source(jobs, item)
    if binding is None:
        return "unknown", {"reason": error}
    current, error = _workflow_gate_detail(binding, item)
    native = envelope.get("native_ref")
    expected_native = {"transport": "hearting-human-gate", "jobs_path": str(jobs),
                       "source_id": item["id"], "route_id": item.get("route_id"),
                       "route_hash": item.get("route_hash"), "gate_id": item.get("gate_id"),
                       "attempt_id": item.get("attempt_id"), "route_path": binding["route_path"],
                       "artifact_sha256": binding["artifact_sha256"],
                       "gate_epoch": binding["gate_epoch"],
                       "raised_at": float(item.get("since"))}
    if (current is None or error or native != expected_native
            or envelope.get("gate_epoch") != binding["gate_epoch"]
            or current.get("detail") != envelope.get("detail")):
        return "unknown", {"reason": error or "workflow-gate-detail-changed"}
    answers = portable.get("answers") if isinstance(portable, dict) else None
    mode = current["detail"].get("response_mode")
    answer_file = None
    temp_dir = None
    if mode == "gate-decision":
        decision = answers.get("gate-decision", [None])[0]
        if decision not in {"proceed", "revise", "stop"}:
            return "unknown", {"reason": "workflow-gate-decision-invalid"}
    elif mode == "frame-interview":
        import frame_interview as FI

        answers_file_value = _frame_interview_answers(current["detail"], current["interview"], answers)
        if (not isinstance(answers_file_value, dict)
                or FI.validate_answers(current["interview"], answers_file_value)):
            return "unknown", {"reason": "workflow-interview-answer-invalid"}
        decision = "proceed"
        try:
            temp_dir = tempfile.TemporaryDirectory(prefix="hearting-s2-", dir="/tmp")
            answer_file = Path(temp_dir.name) / "answers.json"
            fd = os.open(answer_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(answers_file_value, handle, ensure_ascii=False,
                              separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        except Exception as exc:
            if temp_dir is not None:
                temp_dir.cleanup()
            return "unknown", {"reason": "workflow-answer-file-unavailable:" + type(exc).__name__}
    else:
        return "unknown", {"reason": "workflow-gate-response-mode-unsupported"}

    command = [sys.executable, str(Path(__file__).resolve().parent / "workflow-supervisor.py"),
               "release", "--route", binding["route_path"], "--gate", str(item["gate_id"]),
               "--decision", decision, "--jobs", str(jobs),
               "--expected-route-hash", str(item["route_hash"]),
               "--expected-gate-epoch", str(binding["gate_epoch"]),
               "--request-id", action_id]
    if answer_file is not None:
        command.extend(("--answers", str(answer_file)))
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=120, check=False)
        if completed.returncode != 0:
            return "unknown", {"reason": "workflow-release-command-refused",
                                "returncode": completed.returncode}
        try:
            receipt = json.loads(completed.stdout)
        except (TypeError, ValueError):
            return "unknown", {"reason": "workflow-release-receipt-invalid"}
        required = {"route_id": item["route_id"], "route_hash": item["route_hash"],
                    "gate": item["gate_id"], "gate_epoch": binding["gate_epoch"],
                    "request_id": action_id, "decision": decision, "actor_kind": "user"}
        if not isinstance(receipt, dict) or any(receipt.get(key) != value
                                                for key, value in required.items()):
            return "unknown", {"reason": "workflow-release-receipt-mismatch"}
        verified = _workflow_gate_receipt(
            {**base, "native_ref": expected_native},
            {"action_id": action_id, "result": receipt})
        if verified["state"] != "applied":
            return "unknown", {"reason": verified.get("reason") or
                                "workflow-release-source-transition-unconfirmed"}
        if mode == "frame-interview":
            _frame_answer_notice(item, binding["route_path"], jobs, receipt)
        return "applied", receipt
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unknown", {"reason": "workflow-release-command-ambiguous:" + type(exc).__name__}
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _frame_answer_notice(item, route_path, jobs, receipt):
    """The board answered a frame interview and release started no owner: tell the session that opened the route.

    That session ended its turn at the question; the answer arrives on the board, not in
    its conversation. It gets one ordinary notice (the path a question's answer takes)
    carrying `resume_command`, which renders the intent and starts the owner. Nothing is sent
    when release already continued an owner. Best effort: the gate is already released."""
    try:
        continued = receipt.get("owner_continuation")
        if isinstance(continued, dict) and continued.get("state") != "not-started":
            return None
        owner = item.get("owner") or {}
        harness, session_id = owner.get("harness"), owner.get("session_id")
        if not harness or not session_id:
            return None
        import session_notice
        from parent_next_directive import resume_command
        resume = resume_command(route_path, jobs, agent_home=Path(__file__).resolve().parents[1])
        return session_notice.notify(
            harness, session_id, key="frame-answer:" + item["id"], subject="Frame question answered",
            text=f"The person answered the frame question on the board. Run this to continue; "
                 f"it renders the intent and starts the owner: {resume}",
            required_action="run-resume-command", jobs=jobs)
    except Exception:  # noqa: BLE001 -- the release stands; the person can still tell the session
        return None


def _workflow_owner_submit(envelope, portable, action_id):
    """Use the public exact-owner correction command once and read its durable receipt."""
    base, error = _selected_base(envelope)
    if base is None:
        return "unknown", {"reason": error}
    snapshot, error = _workflow_owner_snapshot(
        base, expected_native_ref=envelope.get("native_ref"))
    if snapshot is None:
        return "unknown", {"reason": error}
    if not snapshot.get("support"):
        return "unknown", {"reason": snapshot.get("reason") or "owner-correction-unavailable"}
    answers = portable.get("answers") if isinstance(portable, dict) else None
    values = answers.get("owner-correction") if isinstance(answers, dict) else None
    if not isinstance(values, list) or len(values) != 1:
        return "unknown", {"reason": "owner-correction-answer-shape-invalid"}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", action_id):
        return "unknown", {"reason": "owner-correction-action-id-invalid"}
    attempt_id = envelope["native_ref"]["attempt_id"]
    lineage = _workflow_owner_lineage(snapshot["jobs"], envelope.get("native_ref"))
    if (not lineage or snapshot.get("current_attempt_id") != lineage["effective_attempt"]):
        return "unknown", {"reason": "owner-correction-lineage-changed"}
    temp_dir = None
    try:
        temp_dir = tempfile.TemporaryDirectory(prefix="hearting-owner-correction-")
        fd, message_path = tempfile.mkstemp(prefix="answer-", suffix=".txt", dir=temp_dir.name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(values[0])
            handle.flush()
            os.fsync(handle.fileno())
        command = [sys.executable, str(Path(__file__).resolve().with_name("capability-route.py")),
                   "correct", "--attempt-id", attempt_id, "--jobs", str(snapshot["jobs"]),
                   "--message-file", message_path, "--request-id", action_id]
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=30, check=False)
        if completed.returncode != 0:
            return "unknown", {"reason": "owner-correction-command-unconfirmed",
                                "returncode": completed.returncode}
        receipts = []
        for line in (completed.stdout or "").splitlines():
            try:
                value = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                receipts.append(value)
        if len(receipts) != 1:
            return "unknown", {"reason": "owner-correction-command-receipt-ambiguous"}
        public_receipt = receipts[0]
        correction = public_receipt.get("correction", public_receipt)
        if not isinstance(correction, dict):
            return "unknown", {"reason": "owner-correction-request-receipt-missing"}
        redirected_from = correction.get("redirected_from", public_receipt.get("redirected_from"))
        if redirected_from is not None and redirected_from != attempt_id:
            return "unknown", {"reason": "owner-correction-selection-redirected"}
        if (correction.get("request_id") != action_id
                or not isinstance(correction.get("attempt_id"), str)):
            return "unknown", {"reason": "owner-correction-request-binding-missing"}
        request = next((row for row in correction.get("requests", ())
                        if isinstance(row, dict) and row.get("id") == action_id), None)
        if request is None:
            return "unknown", {"reason": "owner-correction-request-receipt-missing"}
        target_attempt = correction["attempt_id"]
        lineage = _workflow_owner_lineage(snapshot["jobs"], envelope.get("native_ref"))
        if not lineage or target_attempt not in lineage["attempts"]:
            return "unknown", {"reason": "owner-correction-target-outside-lineage"}
        import dispatch_owner_input
        try:
            observed = dispatch_owner_input.inspect(snapshot["jobs"], target_attempt)
        except Exception as exc:
            return "unknown", {"reason": "owner-correction-receipt-unavailable:" +
                                type(exc).__name__}
        request = next((row for row in observed.get("requests", ())
                        if isinstance(row, dict) and row.get("id") == action_id), None)
        if request is None:
            return "unknown", {"reason": "owner-correction-receipt-missing"}
        request_state = request.get("state")
        if request_state == "turn-completed":
            state = "applied"
        elif request_state in {"retained", "queued", "accepted"}:
            state = "received"
        else:
            state = "unknown"
        result = {"status": request_state, "request_id": action_id,
                  "target_attempt_id": target_attempt,
                  "duplicate": bool(correction.get("duplicate"))}
        continuation = {key: public_receipt[key] for key in
                        ("state", "reason", "required_action", "owner_attempt_id", "parent_next")
                        if isinstance(public_receipt.get(key), (str, int, float, bool))}
        if continuation:
            result["continuation"] = continuation
        if request.get("delivery_observation"):
            result["delivery_observation"] = request["delivery_observation"]
        return state, result
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        return "unknown", {"reason": "owner-correction-command-ambiguous:" + type(exc).__name__}
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _selected_invalid_response(envelope, reason):
    """Keep a known local validation failure editable without claiming the action."""
    value = dict(envelope)
    value.update({"state": "open", "reason": reason,
                  "result": {"status": "invalid-local-response", "reason": reason}})
    value.setdefault("draft", "")
    value["actions"] = list(envelope.get("actions", ()))
    return value


def _opencode_submit(envelope, portable):
    base, error = _selected_base(envelope)
    if base is None:
        return "unknown", {"reason": error}
    native_ref = envelope.get("native_ref")
    if not isinstance(native_ref, dict) or native_ref.get("transport") != "opencode-http-v2":
        return "unknown", {"reason": "opencode-native-reference-required"}
    current = _opencode_current_selected(base, requested_id=envelope.get("request_id"))
    if (current.get("state") != "open" or not current.get("support")
            or current.get("native_ref") != native_ref
            or current.get("request_id") != envelope.get("request_id")
            or current.get("turn_id") != envelope.get("turn_id")):
        return "unknown", {"reason": current.get("reason") or "opencode-request-binding-changed"}
    endpoint = _opencode_endpoint(base["session_id"])
    if endpoint is None or endpoint.get("generation") != native_ref.get("generation"):
        return "unknown", {"reason": "opencode-server-replaced"}
    session_path = urllib.parse.quote(base["session_id"], safe="")
    request_path = urllib.parse.quote(envelope["request_id"], safe="")
    if envelope["kind"] == "approval":
        decision = "once" if portable["decision"] == "approve" else "reject"
        reply_path = f"/api/session/{session_path}/permission/{request_path}/reply"
        result = _opencode_http(endpoint, "POST", reply_path, {"decision": decision})
        if result.get("status") != 204:
            return "unknown", {"reason": "opencode-permission-response-ambiguous"}
        if not _opencode_identity_matches(endpoint, base["session_id"]):
            return "unknown", {"reason": "opencode-server-replaced-after-response"}
        # HTTP success acknowledges receipt, not permission consumption or
        # subsequent execution. Preserve the draft until application is known.
        return "received", {"transport": "received", "runtime": "unknown", "http_status": 204}
    answer_value, validation_error = _opencode_form_answers(
        envelope, portable.get("answers") if isinstance(portable, dict) else None)
    if validation_error:
        return "unknown", {"reason": validation_error}
    reply_path = f"/api/session/{session_path}/form/{request_path}/reply"
    result = _opencode_http(endpoint, "POST", reply_path,
                            {"answer": answer_value})
    if result.get("status") != 204:
        return "unknown", {"reason": "opencode-form-response-ambiguous"}
    confirmation = _opencode_http(endpoint, "GET",
                                  f"/api/session/{session_path}/form/{request_path}")
    detail = _opencode_data(confirmation)
    if not _opencode_identity_matches(endpoint, base["session_id"]):
        return "unknown", {"reason": "opencode-server-replaced-after-response"}
    if (confirmation.get("status") == 200 and isinstance(detail, dict)
            and detail.get("id") == envelope["request_id"]
            and detail.get("sessionID") == base["session_id"]
            and isinstance(detail.get("state"), dict)
            and detail["state"].get("status") == "answered"):
        return "applied", {"transport": "received", "runtime": "answered", "progress": "unknown",
                           "http_status": 204}
    if (confirmation.get("status") == 200 and isinstance(detail, dict)
            and detail.get("id") == envelope["request_id"]
            and detail.get("sessionID") == base["session_id"]
            and isinstance(detail.get("state"), dict)
            and detail["state"].get("status") == "cancelled"):
        return "cancelled", {"reason": "opencode-form-cancelled"}
    return "received", {"transport": "received", "http_status": 204}


def _codex_submit(envelope, portable, action_id, *, answer_attachment=None):
    base, error = _selected_base(envelope)
    if base is None:
        return "unknown", {"reason": error}
    native_ref = envelope.get("native_ref")
    if (not isinstance(native_ref, dict) or native_ref.get("transport") != "codex-managed-control"
            or not isinstance(native_ref.get("request"), dict)):
        return "unknown", {"reason": "codex-native-reference-required"}
    current = _codex_current_selected(base, requested_id=envelope.get("request_id"))
    if (current.get("state") != "open" or not current.get("support")
            or current.get("native_ref") != native_ref
            or current.get("request_id") != envelope.get("request_id")
            or current.get("turn_id") != envelope.get("turn_id")):
        return "unknown", {"reason": current.get("reason") or "codex-request-binding-changed"}
    gateway = current.get("gateway")
    if (not isinstance(gateway, dict) or gateway.get("pid") != native_ref.get("pid")
            or gateway.get("proc_start") != native_ref.get("proc_start")
            or gateway.get("path") != native_ref.get("control_path")
            or gateway.get("epoch") != native_ref.get("epoch")):
        return "unknown", {"reason": "codex-gateway-incarnation-changed"}
    if not _answer_attachment_current(answer_attachment, envelope):
        return "open", {"status": "not-sent", "reason": "current-session-unverified"}
    result = _codex_control_request(gateway["path"], {
        "schema_version": 1, "op": "interaction-reply",
        "ref": native_ref["request"], "response": portable, "action_id": action_id})
    if (not result or result.get("action_id") != action_id
            or result.get("request") != native_ref["request"]):
        return "unknown", {"reason": "codex-response-result-ambiguous"}
    state = result.get("status")
    if state not in _SELECTED_STATES:
        return "unknown", {"reason": "codex-response-status-unknown"}
    response_result = {"action_id": action_id, "transport": state}
    if isinstance(result.get("reason"), str):
        response_result["reason"] = result["reason"]
    return state, response_result


def submit_selected_response(ref, response, *, action_id=None, answer_attachment=None, recorded_by=None,
                             taken_by=None):
    """Submit one explicit response to the exact live request; ambiguous delivery never retries.

    ``recorded_by`` is the ``(harness, session_id)`` whose own command records this answer, or None
    when unknown or a person picked it (Fleet, the panel). A message question recorded by the session
    that holds it is not delivered back to that session. ``taken_by`` is the ``(harness, session_id)`` of the
    window whose panel answers a closed window's question (``open_to_every_window``): that window gets the answer."""
    base, reason = _selected_base(ref)
    if base is None:
        return _selected_fallback(ref if _selected_identity(ref) is not None else None, reason)
    if isinstance(ref, dict) and ref.get("state") in {"applied", "cancelled", "expired"}:
        return dict(ref)
    identity = _selected_identity(ref) if isinstance(ref, dict) else None
    if (identity is None or identity.get("harness") != base["harness"]
            or identity.get("session_id") != base["session_id"]
            or identity.get("route_id") != base.get("route_id")):
        return _selected_fallback(base, "exact-request-turn-binding-required")
    current = read_selected_request(ref)
    if current.get("state") == "submitted" and _release_proved_changed_claim(current):
        current = read_selected_request(ref)
    current_identity = _selected_identity(current)
    if (current.get("state") != "open" or current.get("support", {}).get("supported") is not True
            or current_identity != identity
            or current.get("native_ref") != ref.get("native_ref")):
        return current
    if not _answer_attachment_current(answer_attachment, current, taken_by):
        return _selected_invalid_response(current, "current-session-unverified")
    native_ref = current.get("native_ref")
    workflow_owner_request = (
        isinstance(native_ref, dict)
        and native_ref.get("transport") == "hearting-owner-input"
        and identity.get("turn_id") is None
        and identity.get("item_id") == native_ref.get("attempt_id")
        and identity.get("route_id") == native_ref.get("route_id"))
    workflow_gate_request = (
        isinstance(native_ref, dict)
        and native_ref.get("transport") == "hearting-human-gate"
        and identity.get("turn_id") is None
        and identity.get("gate_epoch") == native_ref.get("gate_epoch")
        and identity.get("route_id") == native_ref.get("route_id"))
    opencode_turnless_form = (identity.get("turn_id") is None
                              and _opencode_turnless_form_binding(current))
    message_request = (isinstance(native_ref, dict)
                       and native_ref.get("transport") == "hearting-message-answer"
                       and current.get("source") == "S4" and _message_source(current) is not None)
    if (identity.get("turn_id") is None and not workflow_owner_request
            and not workflow_gate_request and not opencode_turnless_form and not message_request):
        return _selected_fallback(base, "exact-request-turn-binding-required")
    portable, response_error = _portable_response(current, response)
    if portable is None:
        return _selected_invalid_response(current, response_error)
    if current["kind"] == "approval" and portable["decision"] == "defer":
        prior = _selected_entry(current)
        entry = prior or {"draft": current.get("draft", ""), "state": "open"}
        entry["response"] = {"decision": "defer"}
        entry["result"] = {"decision": "defer", "status": "no-response-sent"}
        entry["state"] = "open"
        if not _store_selected_entry(current, entry):
            return _selected_fallback(base, "selected-response-storage-unavailable")
        returned = dict(current)
        returned["state"] = "open"
        returned["result"] = entry["result"]
        return returned
    if action_id is None:
        action_id = uuid.uuid4().hex
    if not isinstance(action_id, str) or not _SAFE.fullmatch(action_id):
        return _selected_invalid_response(current, "action-id-invalid")
    native_ref = current.get("native_ref")
    if (isinstance(native_ref, dict)
            and native_ref.get("transport") == "hearting-owner-input"
            and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", action_id)):
        return _selected_invalid_response(current, "owner-correction-action-id-invalid")
    response_error = _native_response_error(current, portable)
    if response_error:
        return _selected_invalid_response(current, response_error)
    if message_request:
        options = {"answer_attachment": answer_attachment} if answer_attachment is not None else {}
        if recorded_by is not None:
            options["recorded_by"] = recorded_by
        if taken_by is not None:
            options["taken_by"] = taken_by
        return _submit_message(current, portable, action_id, **options)
    options = {"answer_attachment": answer_attachment} if answer_attachment is not None else {}
    claimed, entry = _claim_selected_action(current, action_id, portable, **options)
    if not claimed:
        return read_selected_request(current)
    if (isinstance(native_ref, dict)
            and native_ref.get("transport") == "hearting-owner-input"):
        state, result = _workflow_owner_submit(current, portable, action_id)
    elif (isinstance(native_ref, dict)
          and native_ref.get("transport") == "hearting-human-gate"):
        state, result = _workflow_gate_submit(current, portable, action_id)
    elif current["harness"] == "opencode":
        state, result = _opencode_submit(current, portable)
    elif current["harness"] == "codex":
        state, result = _codex_submit(current, portable, action_id, **options)
    else:
        state, result = "unknown", {"reason": "claude-native-response-surface-unavailable"}
    if answer_attachment is not None and state == "open" and result.get("status") == "not-sent":
        if _release_unsubmitted_selected_action(current, action_id, result):
            return _selected_invalid_response(current, result["reason"])
        return _selected_fallback(current, "selected-response-storage-unavailable")
    entry["state"] = state
    entry["result"] = result
    if state == "applied":
        entry["draft"] = ""
    if not _store_selected_entry(current, entry):
        state, result = "unknown", {"reason": "response-result-storage-unavailable"}
    returned = dict(current)
    returned.update({"state": state, "action_id": action_id, "result": result,
                     "actions": [] if state != "open" else current.get("actions", [])})
    if state == "applied":
        returned["draft"] = ""
    return returned


def cached_count(harness: str, session_id: str, *, now: float | None = None,
                 max_age: float = _DISPLAY_TTL) -> tuple[int, int] | None:
    """Return (global current total, exact session count) from a display-valid cache."""
    value = _read_cache(now=now, max_age=max_age)
    if value is None:
        if max_age == _DISPLAY_TTL:
            _request_producer()
        return None
    current = time.time() if now is None else float(now)
    if max_age == _DISPLAY_TTL and current - float(value["observed_at"]) > _REQUEST_TTL:
        _request_producer()
    key = str(harness) + "\0" + str(session_id)
    counts = value.get("by_session") if isinstance(value.get("by_session"), dict) else {}
    key = str(harness) + "\0" + str(session_id)
    total = int(value.get("total", 0)) if value.get("complete") else -1
    return total, len(counts.get(key, ()))


_SIGNAL_NAME = re.compile(r"[0-9a-f]{64}\.json")


def _own_open_signal(harness, session_id, *, display_reads=None):
    """Whether this exact session has a question source of its own in the private store that
    the producer would count: ``read_signals`` lists it (a message question only while open)
    and it is not older than ``OLDER_AFTER`` (``wait_fold``), as a complete observation says.
    Read only while the observation is incomplete and lists none of this session's waits: one
    directory listing, and only the recent signal files are opened, never the projection."""
    try:
        entries = list(os.scandir(state_root()))
    except OSError:
        return False
    now = time.time()
    path = _questions_path(harness, session_id)
    if any(row.get("lifecycle") == "open" and wait_fold(row["since"], now) is None for row in
           (_display_read(_read_questions_file, path, display_reads) or {}).values()):
        return True
    needle = json.dumps(session_id, ensure_ascii=False).encode("utf-8")   # as `_write` stores it
    for entry in entries:
        try:
            if not _SIGNAL_NAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                continue
            # A source is written when its question is asked and its ``since`` never moves, so a
            # file last written longer ago than ``OLDER_AFTER`` holds an older wait: not opened.
            if now - entry.stat(follow_symlinks=False).st_mtime >= OLDER_AFTER:
                continue
            fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                if needle not in handle.read(65536):
                    continue
        except OSError:
            continue
        path = Path(entry.path)
        value = _read(path, display_reads=display_reads)
        if (value is None or value.get("harness") != harness or value.get("session_id") != session_id
                or value.get("mode") == "message" and value.get("lifecycle") != "open"
                or not isinstance(value.get("since"), (int, float))
                or wait_fold(value["since"], now) is not None):
            continue
        if path == _signal_path(value, display_reads=display_reads):
            return True
    return False


def cached_statusline(harness, session_id, *, display_reads=None):
    """One cache read for both badges; never imports the collection pipeline.

    The count is this session's listed waits, or one when an incomplete observation lists none
    and the session's own open question source is there (``_own_open_signal``)."""
    value = _read_cache(display_reads=display_reads)
    key = str(harness) + "\0" + str(session_id)
    sessions = value.get("route_sessions", {}) if value else {}
    if isinstance(sessions, dict):
        demanded_at = sessions.get(key, 0)
    else:
        # Older derived snapshots may contain only the requested key list.
        demanded_at = value["observed_at"] if value and isinstance(sessions, list) and key in sessions else 0
    if (not isinstance(demanded_at, (int, float))
            or time.time() - demanded_at >= _REQUEST_TTL):
        _request_producer(harness, session_id, **({"display_reads": display_reads} if display_reads is not None else {}))
    if value is None:
        return None, ""
    total = int(value.get("total", 0)) if value.get("complete") else -1
    count = len(value["by_session"].get(key, ()))
    if total < 0 and not count and _own_open_signal(harness, session_id, display_reads=display_reads):
        # An incomplete observation may have missed this session's own open question: it still
        # may wait (one, unknown in all: `?`). A session with none keeps no badge.
        count = 1
    routes = value.get("route_status", {})
    label = routes.get(key, "") if isinstance(routes, dict) else ""
    if not isinstance(label, str) or len(label) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in label):
        label = ""
    # An earlier release wrote ``⏳ route N``; it reads as ``route N`` until rewritten.
    if label.startswith("⏳ route "):
        label = label[2:]
    return (total, count), label


def statusline_tidy_notice(harness, session_id):
    """The session-tidy result line still waiting for this session, display only;
    while no result waits, the in-progress stage line stands in the same place."""
    try:
        import session_tidy
        try:
            from session_shell import reservation_pane_seat
            seat = reservation_pane_seat(harness, session_id, pid=os.getpid())
        except Exception:
            seat = None
        if seat is None:
            seat = session_tidy.resolve_seat(harness, env={}, sid=session_id)
        text, _paths = session_tidy.waiting_notice_display(seat, harness, session_id)
        if not text:
            text, _paths = session_tidy.stage_notice_display(seat, harness, session_id)
    except Exception:
        return ""
    return " ".join(str(text or "").split())[:300]


def _route_demands(now=None):
    """Display interest only, in the existing demand marker, never route truth."""
    now = time.time() if now is None else now
    try:
        marker = state_root() / ".demand"
        info = marker.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_size > _ROUTE_DEMAND_MAX_BYTES):
            return {}
        value = json.loads(marker.read_text())
        valid = {key: ts for key, ts in value.items()
                if isinstance(key, str) and key.count("\0") == 1
                and key.split("\0")[0] in ("claude", "codex", "opencode")
                and 0 < len(key.split("\0")[1]) <= 256
                and not any(ord(c) < 32 or ord(c) == 127 for c in key.replace("\0", ""))
                and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                and 0 <= now - ts < _ROUTE_DEMAND_TTL}
        return dict(sorted(valid.items(), key=lambda item: item[1], reverse=True)[:_ROUTE_DEMAND_LIMIT])
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _request_producer(harness=None, session_id=None, *, display_reads=None):
    root = state_root()
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_meta = os.lstat(root)
        if not stat.S_ISDIR(root_meta.st_mode) or root_meta.st_uid != os.getuid():
            return
        _chmod_private(root, 0o700, root_meta)
        marker = root / ".demand"
        demand_lock = os.open(root / ".demand.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(demand_lock, 0o600)
            try:
                fcntl.flock(demand_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            try:
                age = time.time() - marker.stat().st_mtime
            except OSError:
                age = _REQUEST_TTL
            recorded = False
            demands = _route_demands() if harness and session_id else None
            key = str(harness) + "\0" + str(session_id)
            changed = demands is not None and time.time() - demands.get(key, 0) >= _REQUEST_TTL
            if changed and harness in ("claude", "codex", "opencode") and _safe_native_ref(session_id):
                demands[key] = time.time()
                demands = dict(sorted(demands.items(), key=lambda item: item[1], reverse=True)[:_ROUTE_DEMAND_LIMIT])
                _write(marker, demands)
                recorded = True
            elif age >= _REQUEST_TTL:
                marker.touch(exist_ok=True)
                marker.chmod(0o600)
        finally:
            os.close(demand_lock)
        now = time.time()
        cache = _read_cache(now=now, display_reads=display_reads)
        fresh = cache is not None and now - float(cache["observed_at"]) <= _REQUEST_TTL
        if (not fresh or changed) and not _ensure_producer() and fresh and recorded:
            _replace_older_producer(cache)
    except OSError:
        return


def _replace_older_producer(cache):
    """Ask the install-time handoff, detached (a render never waits), to replace an older release's producer.

    Its proof is unchanged: it signals only the one same-user, same-state, same-install producer that
    holds the lock and is not already the installed release.
    """
    if cache.get("reconnect_aware") is True:   # an older release builds the cache afresh, without this key
        return
    try:
        import peer_obligations
        root = Path(__file__).resolve().parents[1]
        if peer_obligations.installed_release(root=root) != root:   # only a window of the installed release asks
            return
        end_with_test(subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--reconnect-cache"],
                         env={**os.environ, "AGENT_HOME": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, start_new_session=True))
    except (OSError, subprocess.SubprocessError, ImportError):
        return


def _ensure_producer():
    root = state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root_meta = os.lstat(root)
    if not stat.S_ISDIR(root_meta.st_mode) or root_meta.st_uid != os.getuid():
        return False
    _chmod_private(root, 0o700, root_meta)
    fd = os.open(root / ".projection.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.fchmod(fd, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return False
    try:
        end_with_test(subprocess.Popen(
                         [sys.executable, str(Path(__file__).resolve()), "--refresh-cache", "--lock-fd", str(fd)],
                         cwd=str(root),   # not the asking window's folder, which it would keep in use
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, pass_fds=(fd,),
                         start_new_session=True))
    except (OSError, subprocess.SubprocessError):
        os.close(fd)
        return False
    os.close(fd)
    return True


def _cache_release_committed(code_root, observers):
    """Use the existing current pointer and distribution receipt, not a new store."""
    try:
        if observers.installed_release(root=code_root) != code_root:
            return False
        distribution = observers._distribution_module(code_root)
        receipt = distribution._load_state() if distribution else None
        return bool(receipt and Path(receipt["release_root"]).resolve(strict=True) == code_root
                    and receipt["version"] == (code_root / "RELEASE_VERSION").read_text().strip())
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return False


def reconnect_cache_producer(*, wait_for_commit=False):
    """Handoff through the existing managed observer lifecycle.

    The installer calls it after an install, and a window's request calls it
    (`_replace_older_producer`); both run it in a detached child, so a render
    never waits here. No new process ownership record is needed: the existing
    private state root and actual flock identify duty.
    """
    import peer_obligations as observers
    code_root = Path(__file__).resolve().parents[1]
    binding = observers.managed_service_binding(code_root)
    if not binding:
        return False
    if wait_for_commit:
        # Older installers only know the activation callback. It runs before
        # their outer current/state commit, so wait briefly in this detached
        # child. A failed/rolled-back install never authorizes a signal.
        deadline = time.monotonic() + 5.0
        while not _cache_release_committed(code_root, observers):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    if not _cache_release_committed(code_root, observers):
        return False
    root = state_root()
    lock = root / ".projection.lock"
    try:
        for path, directory in ((root, True), (lock, False)):
            info = path.lstat()
            if (info.st_uid != os.getuid() or stat.S_ISLNK(info.st_mode)
                    or (not stat.S_ISDIR(info.st_mode) if directory else not stat.S_ISREG(info.st_mode))):
                return False
        root = root.resolve(strict=True)
    except OSError:
        return False

    # Serialize handoffs with the existing display-demand lock. Two update
    # callbacks must never send two signals to the same old producer. Render
    # requests already use nonblocking acquisition, so they never wait here.
    fd = None
    try:
        fd = os.open(root / ".demand.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if os.fstat(fd).st_uid != os.getuid():
            return False
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _reconnect_locked_cache_producer(root, lock, binding, code_root, observers)
    except OSError:
        return False
    finally:
        if fd is not None:
            os.close(fd)


def _reconnect_locked_cache_producer(root, lock, binding, code_root, observers):
    def candidate(pid):
        if pid <= 1:
            return None
        try:
            proc = Path("/proc") / str(pid)
            if proc.stat().st_uid != os.getuid():
                return None
            start = observers._proc_start_identity(pid)
            argv = proc.joinpath("cmdline").read_bytes().decode().rstrip("\0").split("\0")
            if (not start or len(argv) not in (3, 5)
                    or Path(argv[1]).name != "human_wait_state.py" or argv[2] != "--refresh-cache"
                    or len(argv) == 5 and (argv[3] != "--lock-fd" or not argv[4].isdecimal())):
                return None
            env = dict(item.split("=", 1) for item in
                       proc.joinpath("environ").read_bytes().decode().split("\0") if "=" in item)
            xdg = env.get("XDG_STATE_HOME")
            if not xdg:
                if not env.get("HOME"):
                    return None
                xdg = str(Path(env["HOME"]) / ".local/state")
            if not Path(xdg).is_absolute() or (Path(xdg) / "hearting/human-waits").resolve() != root:
                return None
            fd = observers._find_held_lock_fd(pid, lock)
            if (fd is None or len(argv) == 5 and argv[4] != fd
                    or observers._proc_start_identity(pid) != start):
                return None
            return start, tuple(argv), fd
        except (OSError, ValueError, IndexError, UnicodeError):
            return None

    found = []
    try:
        for proc in Path("/proc").iterdir():
            if proc.name.isdecimal() and (proof := candidate(int(proc.name))) is not None:
                found.append((int(proc.name), proof))
    except OSError:
        return False
    if len(found) != 1:
        return False
    pid, proof = found[0]
    # Revalidate the helper-specific UID/state/command/lock proof inside each
    # common pidfd-bound inspection, immediately before its one SIGTERM.
    result = observers.replace_managed_observer(
        pid, proof[0], lock, "utilities/human_wait_state.py", ("--refresh-cache",),
        binding, lock_fd_option="--lock-fd", root=code_root, exact_arguments=True,
        process_check=lambda current_pid: (candidate(current_pid) == proof
            and _cache_release_committed(code_root, observers)))
    if result != "replaced" or not _cache_release_committed(code_root, observers):
        return False
    # _ensure_producer acquires the actual same flock before spawning. If a
    # descriptor still holds it, leave it alone; never unlink the lock or KILL.
    return _ensure_producer()


_SESSION_DOERS = 64


def session_doers(snapshot):
    """``{"<harness>\\0<session id>": {"model", "effort"}}`` (and, merged in after, ``"repo"``) for the sessions a refresh pass already
    interpreted (each id the session answers to), bounded; a value it does not know is left out."""
    doers = {}
    for session in getattr(snapshot, "sessions", None) or ():
        harness = getattr(session, "harness", None)
        if harness not in {"claude", "codex", "opencode"}:
            continue
        value = {}
        for name, limit in (("model", 64), ("effort", 16)):
            found = getattr(session, name, None)
            if isinstance(found, str) and 0 < len(found) <= limit and found.isprintable():
                value[name] = found
        if not value:
            continue
        for sid in (getattr(session, "session_id", None), *(getattr(session, "session_aliases", None) or ())):
            if isinstance(sid, str) and _safe_native_ref(sid) == sid and len(doers) < _SESSION_DOERS:
                doers[harness + "\0" + sid] = value
    return doers


def session_shells(snapshot, keys):
    """``{"<harness>\\0<session id>": [row, ...]}``: the SHELL box rows of each displayed session that has any."""
    from tools.fleet.collectors.shell_jobs import panel_shell_rows
    shells = {}
    for session in getattr(snapshot, "sessions", None) or ():
        displayed = [key for key in (str(getattr(session, "harness", "")) + "\0" + str(sid)
                                     for sid in (getattr(session, "session_id", None),
                                                 *(getattr(session, "session_aliases", None) or ())))
                     if key in keys]
        if not displayed:
            continue    # not on screen: its rows are never built (12-08, review of #2211)
        rows = panel_shell_rows(getattr(session, "shell_jobs", None))
        if rows and len(shells) < _SESSION_DOERS:
            for key in displayed:
                shells[key] = rows
                if len(shells) >= _SESSION_DOERS:
                    break
    return shells


def session_scheduled(snapshot, keys):
    """``{"<harness>\\0<session id>": [row, ...]}``: the SCHEDULED box rows of each displayed
    session (12-14). A systemd row is tied to its session by the ``[tag]`` marker in
    its description, resolved against the displayed sessions' assigned tags, or by a
    transcript-confirmed ``systemd-run`` creation carrying the owner's identity.
    Anything else stays off every panel (it belongs to Fleet's unattributed list)."""
    from tools.fleet.collectors import scheduled as scheduled_collector
    from tools.fleet.session_tags import assigned_tags
    try:
        rows = scheduled_collector.collect()
    except Exception:
        return {}
    tag_of = assigned_tags()
    by_owner, by_tag = {}, {}
    for session in getattr(snapshot, "sessions", None) or ():
        harness = str(getattr(session, "harness", "") or "")
        sids = [sid for sid in (getattr(session, "session_id", None),
                                *(getattr(session, "session_aliases", None) or ())) if sid]
        displayed = [harness + "\0" + str(sid) for sid in sids
                     if harness + "\0" + str(sid) in keys]
        if not displayed:
            continue
        for sid in sids:
            by_owner[(harness, str(sid))] = displayed
            tag = tag_of(harness, str(sid))
            if tag:
                by_tag.setdefault(tag, []).extend(displayed)
    out = {}
    for row in rows:
        targets = by_owner.get(row.get("owner")) if row.get("owner") else by_tag.get(row.get("tag") or "")
        for key in dict.fromkeys(targets or ()):
            if len(out.get(key, ())) < 12 and (key in out or len(out) < _SESSION_DOERS):
                out.setdefault(key, []).append(row)
    return out


def _bounded(value):
    """At most as many keys as the cache keeps (`_valid_doers`, `_valid_peers`): a longer map would leave every panel with none."""
    return dict(list(value.items())[:_SESSION_DOERS]) if isinstance(value, dict) else {}


def _answer_waits(jobs_paths):
    """One answer-wait observation for the panel refresh.

    A lineage generation that changed mid-observation (another session's ledger
    landed during the read) fails the whole pass with
    `lineage-observation-changed`; observe once more, in place, so registered
    questions do not vanish for a pass. A second such failure, and every other
    failure, propagates exactly as before.

    The sessions it proved ended are named on their open questions before the board is published (``_keep_ended``):
    a question it puts on every open window's panel can then be answered there."""
    import human_gate_observation
    from peer_read_context import PeerReadContext
    liveness = settled_liveness()

    def observe():      # every source of the pass, by one look at the lineage
        context = PeerReadContext(one_lineage_look=True)
        context.question_reads = PanelQuestionReads(context)
        return context, human_gate_observation.read_answer_waits(
            jobs_paths=jobs_paths, owner_liveness=liveness, read_context=context)
    try:
        context, result = observe()
    except OSError as exc:
        if str(exc) != "lineage-observation-changed":
            raise
        context, result = observe()
    _keep_ended(liveness.seen, read_context=context)
    return result


def _refresh_cache() -> bool:
    """Run one observational refresh. Caller owns the single-flight lock."""
    try:
        project_root = str(Path(__file__).resolve().parents[1])
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
        from tools.fleet.collectors import dispatch
        import session_tidy
        # One changed ledger rebuilds the seat lineage from all of them: the others are not parsed again.
        with session_tidy.seat_ledger_parse_scope(dispatch.ledger_parse_cache()):
            result = _answer_waits(dispatch.human_gate_registry_paths())
        demands = _route_demands()
        result["route_sessions"] = demands
        result["route_status"] = {}
        result["route_panels"] = {}
        wake_snapshot = None
        if demands:
            try:
                # Share registry generations with the answer-wait pass, and interpret
                # only the native sessions the displays actually requested.
                from tools.fleet.collectors import collect_all
                # The shared line helper adds each route row's job values from this
                # same snapshot and counts their states in the label.
                from tools.fleet.session_line import session_route_status
                requested = [tuple(key.split("\0", 1)) for key in demands]
                snapshot = collect_all(harness_filter={h for h, _ in requested},
                                       route_sessions=requested, include_report_verification=False)
                wake_snapshot = snapshot
                if snapshot.observations.get("basic", {}).get("all_new") is True:
                    records = []
                    labels, panels = session_route_status(snapshot, include_details=True, records_out=records)
                    result["route_status"] = {key: label for key, label in labels.items() if key in demands}
                    result["route_panels"] = {key: panel for key, panel in panels.items() if key in demands}
                    # The displayed sessions' own model and effort from this same pass: a panel names
                    # the other session of a peer request with them (no second read or collection).
                    result["session_doers"] = session_doers(snapshot)
                    if records:
                        # Each session's repository name as Fleet writes it (a request line names the other session's).
                        from tools.fleet.explorer.live import session_repos
                        for key, repo in session_repos(records[0]).items():
                            if (key in result["session_doers"] or len(result["session_doers"]) < _SESSION_DOERS) and 0 < len(repo) <= 64 and repo.isprintable():
                                result["session_doers"][key] = {**result["session_doers"].get(key, {}), "repo": repo}
                    # Who supervises whom (the steward records this pass already holds): the panel's PEERS line.
                    # (The session records the pass worked out for the route rows are used again, not worked out twice.)
                    from tools.fleet.explorer.live import session_peers
                    result["session_peers"] = _bounded(session_peers(snapshot, records=records[0] if records else None))
                    # The displayed sessions' own shell and background commands (the SHELL box), from this same pass.
                    result["session_shells"] = session_shells(snapshot, demands)
                    # The displayed sessions' own scheduled work (the SCHEDULED box), from this same pass.
                    result["session_scheduled"] = session_scheduled(snapshot, demands)
                    # The compute hosts' last sample (the resident producer's loop only, and only while a side panel that draws RESOURCES
                    # asks for it; a one-shot refresh has none): CPU, memory and each GPU's use.
                    if _resources["on"] and records and _resources_wanted(time.time()):
                        sample, sampled_at = _resource_sample(time.time())
                        result["resources"] = resources_view(sample, sampled_at, records[0][1])
            except Exception:
                pass  # route observation failure must not discard answer waits
            # (12-26: so with who supervises whom, the PEERS line: a pass that did not read it says what the last one that did said.)
            if "session_peers" in result:
                _last_peers["value"] = result["session_peers"]
            elif _last_peers:
                result["session_peers"] = _last_peers["value"]
            # 12-11 (the person: "resources도 떴다가 사라졌다가 그러네 애초에"): a pass that could not read the displayed sessions whole
            # (`all_new` false) or failed on the way publishes the last RESOURCES view as it was, instead of none: the section does not drop
            # out for that pass. Its sample keeps its own time, so the panel's age bound still ends a view no pass renews.
            if _resources["on"] and _resources_wanted(time.time()):
                if result.get("resources"):
                    _resources["view"] = result["resources"]
                elif _resources.get("view"):
                    result["resources"] = _resources["view"]
        if not publish_cache(result):
            failure = {"items": [], "complete": False, "observed_at": time.time(),
                       "health": [{"source": "producer", "state": "unknown"}]}
            publish_cache(failure)
            return False
        _notify_result(result)
        if _producer_root is not None:
            _remember_wake_sources(wake_snapshot)
        return True
    except Exception:
        publish_cache({"items": [], "complete": False, "observed_at": time.time(),
                       "health": [{"source": "producer", "state": "unknown"}]})
        return False
    finally:
        if _producer_root is not None:
            _settle_heap()
            _release_memory()


# Passes between two looks through the whole heap (about ten minutes).
_WHOLE_HEAP_PASSES = 20
_heap_passes = 0


def _settle_heap():
    """Look for unreachable cycles once a pass, and only among what that pass left behind.

    The parse caches hold half a million long-lived objects, and the collector walked all of them
    once or more in every pass (and dozens of times in the first). ``_producer_loop`` turns its own
    turns off; what a pass left is looked through here and set aside, and every
    ``_WHOLE_HEAP_PASSES``th pass looks through everything, so a cycle set aside does not stay.
    """
    global _heap_passes
    import gc
    if _heap_passes % _WHOLE_HEAP_PASSES == 0:
        gc.unfreeze()
    _heap_passes += 1
    gc.collect()
    gc.freeze()


def _release_memory():
    """Hand the pass's freed heap back to the OS; the parse caches stay warm.

    A pass frees hundreds of MiB of transient parse objects that glibc otherwise
    keeps mapped for the producer's lifetime (measured: ~35 MiB per pass, 3 ms).
    """
    try:
        import ctypes
        ctypes.CDLL(None).malloc_trim(0)
    except (OSError, AttributeError, ImportError, TypeError):
        pass


def _claim_notification(item_id: str, boundary: str):
    digest = hashlib.sha256((item_id + "\0" + boundary).encode()).hexdigest()
    root = state_root() / "notifications"
    _make_private_dir(root)
    os.chmod(root, 0o700)
    path = root / (digest + ".sent")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        return None
    return path, fd


def _desktop_notifier():
    """``notify-send`` when this process sits in a graphical session with its bus.

    A bare SSH or CI login has neither a display nor a session bus, and there
    notify-send would only fail or wait, so it is not tried at all.
    """
    executable = shutil.which("notify-send")
    if not executable or not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        return None
    if not (os.environ.get("DBUS_SESSION_BUS_ADDRESS")
            or Path("/run/user/%d/bus" % os.getuid()).exists()):
        return None
    return executable


def _tmux_server() -> str | None:
    """The tmux server this process runs inside (``$TMUX``), while its socket is there.

    An installed tmux nobody runs Hearting in is no notifier: the detached producer
    would otherwise stay up to the 6 h reminder with nobody to show it to.
    """
    socket = str(os.environ.get("TMUX") or "").split(",", 1)[0].strip()
    if not socket or not shutil.which("tmux"):
        return None
    try:
        return socket if stat.S_ISSOCK(os.stat(socket).st_mode) else None
    except OSError:
        return None


def _notification_available() -> bool:
    return bool(shutil.which("herdr") or _tmux_server() or _desktop_notifier())


def _quiet_run(argv, timeout=5) -> bool:
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _tmux_notify(text: str) -> bool:
    """Every client of the tmux server this process runs inside (``$TMUX``)."""
    socket = _tmux_server()
    if not socket:
        return False
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        from terminal_surface import TmuxSurface

        def bounded(argv):
            return subprocess.run(argv, capture_output=True, text=True, timeout=3,
                                  stdin=subprocess.DEVNULL, check=False)
        return TmuxSurface(runner=bounded, socket=socket).notify(text)
    except Exception:
        return False


def _show_elsewhere(title: str, body: str) -> bool:
    """tmux clients and the desktop: display only, bounded, never a typed input."""
    shown = _tmux_notify(title + ": " + body)
    desktop = _desktop_notifier()
    if desktop:
        shown = _quiet_run([desktop, "-a", "Hearting", "--", title, body]) or shown
    return shown


def _show_once_elsewhere(item_id: str, boundary: str, title: str, body: str) -> None:
    """After a failed Herdr call: the same reminder on tmux and the desktop, once.

    Its own marker keeps that display single while Herdr itself is retried on every
    refresh, exactly as before; nothing shown leaves no marker, so it can show later.
    """
    claim = _claim_notification(item_id, boundary + "\0elsewhere")
    if claim is None:
        return
    marker, fd = claim
    try:
        os.write(fd, (boundary + "\n").encode())
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    if not _show_elsewhere(title, body):
        marker.unlink(missing_ok=True)


def _notify_item(item: dict, *, boundary: str, sound: bool = False) -> bool:
    """Herdr's notification; without Herdr, tmux clients and the desktop.

    The producer that calls this runs detached, so no session or hook waits on it.
    When Herdr's call fails, its marker is released so the next refresh tries Herdr
    again, and the same reminder is shown once on tmux and the desktop meanwhile.
    """
    if not _notification_available():
        return False
    claim = None
    try:
        item_id = str(item.get("id") or "")
        claim = _claim_notification(item_id, boundary)
        if claim is None:
            return True
        marker, fd = claim
        os.write(fd, (boundary + "\n").encode())
        os.fchmod(fd, 0o600)
        os.close(fd)
        claim = (marker, None)
        t = ui_translator()
        question = _clean(item.get("question") or t("wait.no_question"))
        age = max(0, int((time.time() - float(item.get("since") or time.time())) // 3600))
        title = t("wait.title") + (" · %dh" % age if boundary in {"1h", "6h"} else "")
        body = question or t("wait.no_question")
        herdr = shutil.which("herdr")
        if herdr:
            command = [herdr, "notification", "show", title, "--body", body]
            if sound:
                command.extend(("--sound", "request"))
            if _quiet_run(command):
                return True
            _show_once_elsewhere(item_id, boundary, title, body)
        elif _show_elsewhere(title, body):
            return True
        marker.unlink(missing_ok=True)
        return False
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        if claim is not None:
            try:
                if claim[1] is not None:
                    os.close(claim[1])
            except OSError:
                pass
            claim[0].unlink(missing_ok=True)
        return False


def _notify_result(result: dict) -> None:
    now = float(result.get("observed_at") or time.time())
    for item in result.get("items", ()):
        # Only current waits notify; the shared fold rule is the same for S1-S4.
        if (not isinstance(item, dict) or item.get("stale")
                or wait_fold(item.get("since") or now, now,
                             owner_state=item.get("owner_state")) is not None):
            continue
        _notify_item(item, boundary="registered")
        age = now - float(item.get("since") or now)
        if age >= 6 * 3600:
            _notify_item(item, boundary="1h")  # skipped boundary prevents a delayed replay
            _notify_item(item, boundary="6h", sound=True)
        elif age >= 3600:
            _notify_item(item, boundary="1h", sound=True)


def _notification_delay(items, now, *, enabled):
    """Seconds to the next 1h/6h boundary, or None when no producer is needed."""
    if not enabled:
        return None
    deadlines = []
    for item in items:
        if not isinstance(item, dict) or item.get("stale"):
            continue
        try:
            since = float(item["since"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if now - since < 0 or wait_fold(since, now,
                                        owner_state=item.get("owner_state")) is not None:
            continue
        for boundary in (3600, 6 * 3600):
            remaining = since + boundary - now
            if remaining > 0:
                deadlines.append(remaining)
    return min(deadlines) if deadlines else None


def _registry_paths():
    try:
        project_root = str(Path(__file__).resolve().parents[1])
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
        from tools.fleet.collectors import dispatch
        return tuple(dispatch.human_gate_registry_paths())
    except Exception:
        return None


def _stat_row(path):
    try:
        info = os.stat(path)
        return (str(path), info.st_ino, info.st_size, info.st_mtime_ns)
    except OSError:
        return (str(path), None)


def _registry_generation():
    """The dispatch registries' (inode, size, mtime): a route start, stage or close writes them."""
    paths = _registry_paths()
    if paths is None:
        return None
    return tuple(_stat_row(path) for path in paths)


# Wake sources (the producer process only). _NEXT_WAKE is what the last pass learned to watch;
# _WATCH_STAT is the part of it a stat beat must cover (network files, and local ones while the
# kernel notification is unavailable). _WAKE_EVENTS is one NativeDisplayEvents for the producer's
# life; it has no timer, only descriptors.
_WAKE_EVENTS = None
_WAKE_FAILED = False
_NEXT_WAKE = None
_WATCH_STAT = ()
_LAST_WAKE_REASON = None
_S4_PREFIXES = tuple("0123456789abcde") + tuple("f" + c for c in "0123456789abcdef")
_JOB_ENDED = frozenset(("done", "failed", "cancelled", "canceled", "error", "closed"))
_WAKE_PROCESS_LIMIT = 256


def _wake_events():
    """The producer's one kernel-notification listener, or None when it cannot be had."""
    global _WAKE_EVENTS, _WAKE_FAILED
    if _WAKE_EVENTS is None and not _WAKE_FAILED:
        try:
            project_root = str(Path(__file__).resolve().parents[1])
            if project_root not in sys.path:
                sys.path.insert(0, project_root)
            from tools.fleet.native_events import NativeDisplayEvents
            _WAKE_EVENTS = NativeDisplayEvents()
        except Exception:
            _WAKE_FAILED = True
    return _WAKE_EVENTS


def _stop_wake_events():
    global _WAKE_EVENTS, _NEXT_WAKE, _WATCH_STAT
    events, _WAKE_EVENTS, _NEXT_WAKE, _WATCH_STAT = _WAKE_EVENTS, None, None, ()
    if events is not None:
        try:
            events.stop()
        except Exception:
            pass


def _existing_directory(path):
    directory = os.path.dirname(os.path.abspath(str(path)))
    while directory and not os.path.isdir(directory):
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return directory


def _wake_sources(snapshot=None, *, registry_paths=None, route_paths=None):
    """What the next pass should wake on, from what this pass read.

    Returns ``(local_paths, local_patterns, processes, remote_paths, streams)``: sorted tuples that are a
    pure function of the inputs (no time, order or counter), so an idle producer computes the
    same value every pass and the listener is never rebuilt. A path that does not exist yet stays
    in the list (the listener watches its nearest existing parent); only a process that is no
    longer the one recorded is left out. ``remote_paths`` are files on a network mount, which are
    stat'ed instead of watched; ``streams`` are the paths, of either kind, that a working worker keeps
    writing. Without a snapshot only the registry, the S4 signal directory
    and the S1 state directories are named.
    """
    from claude_process_identity import is_local_path, read_mount_table
    paths = set(registry_paths if registry_paths is not None else (_registry_paths() or ()))
    if route_paths is None:
        try:
            import human_gate_observation
            route_paths = human_gate_observation.last_pass_route_paths()
        except Exception:
            route_paths = ()
    paths.update(route_paths)
    patterns = {(str(state_root()), prefix) for prefix in _S4_PREFIXES}
    try:
        project_root = str(Path(__file__).resolve().parents[1])
        if project_root not in sys.path:
            sys.path.insert(0, project_root)
        from tools.fleet import interaction
        root = interaction.state_root()
        patterns.update((os.path.join(root, harness), "") for harness in ("claude", "codex", "opencode"))
    except Exception:
        pass
    processes, streams = set(), set()
    if snapshot is not None:
        from tools.fleet.collectors.procscan import read_proc_start
        opencode = False
        for job in tuple(getattr(snapshot, "jobs", ()) or ()):
            if str(getattr(job, "status", "") or "").lower() in _JOB_ENDED:
                continue
            stream = getattr(job, "_transcript_path", None)
            if stream:
                streams.add(os.path.abspath(str(stream)))
            opencode = opencode or getattr(job, "harness", None) == "opencode"
        if opencode:
            try:
                from tools.fleet.collectors import opencode as opencode_collector
                database = opencode_collector._db()
                streams.update((str(database), str(database) + "-wal"))
            except Exception:
                pass
        for item in (*tuple(getattr(snapshot, "jobs", ()) or ()),
                     *tuple(getattr(snapshot, "sessions", ()) or ())):
            pid, start = getattr(item, "pid", None), getattr(item, "proc_start", None)
            if isinstance(pid, int) and pid > 0 and start and read_proc_start(pid) == str(start):
                processes.add((pid, str(start)))
        processes = set(sorted(processes)[:_WAKE_PROCESS_LIMIT])
    streams -= {str(path) for path in paths}
    paths.update(streams)
    local, local_patterns, remote = set(), set(), set()
    kinds = {}
    # One read of the mount table serves every directory of this call (a pass names about a
    # thousand): re-reading and re-matching it per directory was most of a pass. It is read
    # again on the next call, so a mount change is seen as before.
    table = read_mount_table()

    def is_local(directory):
        if directory not in kinds:
            try:
                kinds[directory] = bool(is_local_path(directory, mount_table=table))
            except Exception:
                kinds[directory] = False
        return kinds[directory]

    for path in paths:
        text = str(path)
        (local if is_local(_existing_directory(text)) else remote).add(text)
    for directory, prefix in patterns:
        if is_local(_existing_directory(os.path.join(directory, "x"))):
            local_patterns.add((directory, prefix))
        else:
            remote.add(directory)
    return (tuple(sorted(local)), tuple(sorted(local_patterns)),
            tuple(sorted(processes)), tuple(sorted(remote)), tuple(sorted(streams)))


def _remember_wake_sources(snapshot=None):
    """Keep what the pass just read as the next pass's wake sources (never raises)."""
    global _NEXT_WAKE, _WATCH_STAT
    try:
        _NEXT_WAKE = _wake_sources(snapshot)
        events = _WAKE_EVENTS
        stat_paths = set(_NEXT_WAKE[3])
        if events is not None and not events.available:
            stat_paths.update(_NEXT_WAKE[0])
            stat_paths.update(directory for directory, _prefix in _NEXT_WAKE[1])
        _WATCH_STAT = tuple(sorted(stat_paths))
    except Exception:
        pass


def _arm_wake_events():
    """Install the wake sources the last pass chose, before the next pass reads anything.

    The listener's setup raises one post-registration "changed" for a write that landed
    between the last read and the watch. This pass reads after the setup, so that write is read
    anyway; the flag is cleared here so the setup itself never starts another pass (an idle
    producer would otherwise run one every gap). The same sources need no setup at all.
    """
    global _LAST_WAKE_REASON
    events = _wake_events()
    if events is None:
        return
    try:
        local_paths, local_patterns, processes, _remote, streams = _NEXT_WAKE or _wake_sources(None)
        events.configure(local_paths, local_patterns, processes, streams)
        if events.ready.wait(1.0):
            events.take_changed()
        else:
            _LAST_WAKE_REASON = "rebuild-late"
    except Exception:
        pass


def _source_generation():
    """Registry generation plus the stat'ed wake files (network, or all while unwatched)."""
    registry = _registry_generation()
    return tuple(registry or ()) + tuple(_stat_row(path) for path in _WATCH_STAT)


def _sleep_until_registry_change(delay, generation, ready_at, stream_at=0.0):
    """Sleep `delay` seconds, or less once a watched source changed.

    A route's start, stage change and close, a worker's tool call, an answer-wait
    signal and an owner's exit all end the sleep: local sources by kernel notification
    (no timer), the registry and network files by a stat every second compared with
    `generation`. The pass that follows still reads everything; the 30 second cadence
    stays as the fallback. A change is honoured no earlier than `ready_at`, so a source
    that keeps changing gets at most one pass per pass duration. While only workers'
    streams have changed, the sleep goes on until `stream_at`.
    """
    global _LAST_WAKE_REASON
    events = _wake_events()
    if events is None and (not generation or all(len(row) == 2 for row in generation)):
        time.sleep(delay)   # nothing to watch yet: the cadence alone
        _LAST_WAKE_REASON = "cadence"
        return
    began = time.monotonic()
    deadline, beat, ended_by = began + delay, began + _REGISTRY_WAKE_SECONDS, "cadence"
    while True:
        now = time.monotonic()
        if now >= deadline:
            _LAST_WAKE_REASON = ended_by
            return
        step = max(0.0, min(beat, deadline) - now)
        changed, streams_only = None, False
        if events is None:
            time.sleep(step)
        elif events.wait_changed(step):
            changed, streams_only = "event", events.only_streams()
        # (A stream's lines come faster than the beat: they do not put off the look at the registry.)
        if (changed is None or streams_only) and time.monotonic() >= beat:
            beat = time.monotonic() + _REGISTRY_WAKE_SECONDS
            moved = {row[0] for row in set(_source_generation()) ^ set(generation)} if generation else ()
            if moved:
                changed, streams_only = "stat", moved <= set((_NEXT_WAKE or ((),) * 5)[4])
        if changed is None:
            continue
        if streams_only and time.monotonic() < stream_at:
            deadline, ended_by = min(deadline, stream_at), changed
            continue
        _LAST_WAKE_REASON = changed
        remaining = ready_at - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining, max(0.0, deadline - time.monotonic())))
        return


def _timed_refresh():
    """Run one pass; return the source generation it read and its duration."""
    _arm_wake_events()
    previous = _WATCH_STAT
    registry = _registry_generation()
    before = {row[0]: row for row in map(_stat_row, previous)}
    began = time.monotonic()
    _refresh_cache()
    duration = time.monotonic() - began
    # A file the pass newly learned of is stamped now; every other keeps the stamp taken before
    # the pass read it, so a write during the pass is still a change.
    rows = tuple(before.get(path) or _stat_row(path) for path in _WATCH_STAT)
    generation = tuple(registry or ()) + rows
    return (generation or None), duration


def _follow_installed_release(fd: int) -> None:
    """Hand the shared producer to the installed release in place (OPERATIONS §5.9a).

    The producer keeps the code of the window that started it. Where nothing is
    half done, it becomes the same script of the installed release under the
    same PID, so the held single-flight lock stays held. A steady release only
    reads the pointer; anything undecidable keeps this code.
    """
    try:
        from parent_next_directive import release_moved
        if not release_moved(Path(__file__).resolve().parents[1]):
            return
        import peer_obligations
        os.set_inheritable(fd, True)  # the flock descriptor survives exec under the same number
        peer_obligations.follow_installed_release(__file__, ["--refresh-cache", "--lock-fd", str(fd)])
    except Exception:  # noqa: BLE001 -- a failed move keeps refreshing with this code
        pass


def _trust_unchanged_ledgers() -> None:
    """Let this process reuse the bytes of a seat ledger whose file did not change, as the
    obligation runner and every window do: it passes over the same ledgers all day."""
    try:
        import dispatch_seat_handover
        dispatch_seat_handover.trust_unchanged_ledgers()
    except ImportError:
        pass


def _producer_loop(fd: int) -> None:
    global _producer_root
    import gc
    root = state_root()
    _producer_root = root
    _resources["on"] = True
    gc.disable()        # (``_settle_heap`` takes its place, once a pass)
    try:
        if not root.is_dir():
            return
        _follow_installed_release(fd)
        _trust_unchanged_ledgers()
        generation, duration = _timed_refresh()
        while True:
            _follow_installed_release(fd)
            now = time.time()
            try:
                demand = (root / ".demand").stat().st_mtime
            except OSError:
                demand = 0
            cached = _read_cache(now=now, max_age=float("inf")) or {}
            boundary = _notification_delay(cached.get("items", ()), now,
                                           enabled=_notification_available())
            idle = now - demand
            if idle >= 600 and boundary is None:
                try:
                    latest_demand = (root / ".demand").stat().st_mtime
                except OSError:
                    latest_demand = 0
                if latest_demand <= demand and time.time() - latest_demand >= 600:
                    return
                continue
            if idle >= 600 and boundary is not None:
                # With no live display demand, a notification is the only
                # reason to retain the producer, so it refreshes at that
                # boundary, not on the 30 second cadence. It still wakes every
                # 30 seconds to notice a display coming back: this process holds
                # the single-flight lock, so an hours-long sleep would leave that
                # display with a stale board and no producer.
                time.sleep(min(30.0, max(1.0, boundary)))
                if not root.is_dir():
                    return
                try:
                    returned = (root / ".demand").stat().st_mtime > demand
                except OSError:
                    returned = False
                if returned or boundary <= 30.0:
                    _refresh_cache()
                continue
            delay = min(30.0, max(1.0, 600.0 - idle))
            if boundary is not None:
                delay = min(delay, max(1.0, boundary))
            ended = time.monotonic()
            _sleep_until_registry_change(delay, generation, ended + max(_REGISTRY_MIN_GAP, duration),
                                         ended + max(duration, min(_STREAM_GAP, _STREAM_REST * duration)))
            if not root.is_dir():
                return
            generation, duration = _timed_refresh()
    except Exception:
        return
    finally:
        gc.enable()
        _producer_root = None
        _resources["on"] = False
        _stop_wake_events()
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        except OSError:
            pass


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--reconnect-cache", action="store_true")
    parser.add_argument("--lock-fd", type=int)
    parser.add_argument("--count", nargs=2, metavar=("HARNESS", "SESSION"))
    parser.add_argument("--statusline", nargs=2, metavar=("HARNESS", "SESSION"))
    parser.add_argument("--with-tidy-notice", action="store_true",
                        help="--statusline: add a third line, the session-tidy result "
                             "still waiting for this session (the one Claude's status line shows)")
    args = parser.parse_args(argv)
    if args.reconnect_cache:
        reconnect_cache_producer(wait_for_commit=True)
        return 0
    if args.refresh_cache:
        if args.lock_fd is not None:
            _producer_loop(args.lock_fd)
        else:
            # Direct internal invocation participates in the same single flight.
            try:
                root = state_root()
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(root / ".projection.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _producer_loop(fd)
            except (OSError, BlockingIOError):
                pass
        return 0
    if args.statusline:
        counts, label = cached_statusline(*args.statusline)
        print(("?" if counts[0] < 0 else str(counts[0])) + " " + str(counts[1]) if counts else "")
        print(label)
        if args.with_tidy_notice:
            print(statusline_tidy_notice(*args.statusline))
    elif args.count:
        value = cached_count(*args.count)
        if value is not None:
            print(("?" if value[0] < 0 else str(value[0])) + " " + str(value[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
