"""Memory structure: topics, history, links and the local inferred classification.

memory-system D-89 to D-93.  Authored structure (topics, explicit links, supersede
history) lives in the record row and travels with sync and dump as before.  The
classification the tidy worker infers (topics and candidate links) is written to
two local tables of the same ``memory.db``:

* ``structure_inferred`` — one row per (record, kind, value, batch), bound to the
  record's content fingerprint (``basis``) and project; a row whose record no longer
  has that fingerprint is not shown.
* ``structure_review`` — one row per (record, batch): what the batch decided.

A project whose user set a list of its parts (``part_list``) has two more: ``structure_part`` (record →
part, at most two a record) and ``structure_part_review``.  They are tables of their own because a
release that does not know them would read a new kind in ``structure_inferred`` as a candidate link.
For the same reason a record's short title (D-99), one plain line a person reads in a list, has
``structure_title`` and ``structure_title_review``; its headline, which search reads, stays as written.
Those four also hold the records of every project (D-101, D-103): their rows carry ``EVERY_PROJECT`` as their
project, whichever project's batch wrote them, and their list of parts is a record of every project.  The first
two never do: no topic is inferred for such a record.
User-list part rows record an explicit replacement; earlier rows remain for batch undo.

Parts, short titles and inferred topics also travel in each device's filing snapshot.
Received rows are kept separately from the batches that this device can undo. No such
table is part of ``RECORD_COLS``, v2 operations, export, dump or rebuild, and
``PRAGMA user_version`` is not raised. Nothing here imports ``mem``.

memory-system D-94 adds reading notes: lines the automatic outputs already chose get their
inferred topics and confirmed replacement count, and a text ``recall`` gets a separate related
section.  Nothing here selects, ranks, adds or removes a record of those outputs.  D-95 adds
``graph``: an anonymous relation file for a viewing app (file-local numbers and fixed words only).
"""
from __future__ import annotations

from collections import Counter, defaultdict
import datetime
import errno
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
from typing import NamedTuple
import unicodedata

import duplicate_candidates

ROUTING_KINDS = ("field", "unit", "repo", "audience")
# Entities no two records share as evidence: labels, and the session that wrote one (session_identity.MAKER_PREFIX).
UNSHARED_KINDS = ROUTING_KINDS + ("maker-session",)
INFERRED_TABLE = "structure_inferred"
REVIEW_TABLE = "structure_review"
PART_TABLE = "structure_part"
PART_REVIEW_TABLE = "structure_part_review"
TITLE_TABLE = "structure_title"
TITLE_REVIEW_TABLE = "structure_title_review"
FILING_TABLE = "structure_received_filing"
FILING_PEERS = "structure_filing_peers"
FILING_VERSION = 1
FILING_READER_VERSION = 2
FILING_MAX_BYTES = 16 * 1024 * 1024
FILING_MAX_ROWS = 50_000
_FILING_MAX_LINE = 16 * 1024
_FILING_HEADER = re.compile(rb"hearting-memory-filing ([1-9][0-9]{0,8})")
_FILING_BATCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_FILING_BASIS = re.compile(r"[0-9a-f]{64}")
_FILING_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
_FILING_MODES = {"conversation", "structure", "user-list"}
# A v1 reader rejects nonempty snapshots with no recognized rows. This part is
# bound to no record, so that reader can still replace a peer's old parts/titles.
_FILING_EMPTY_PART = ("part", "filing-empty", "-", "filing-empty", "filing-empty",
                      "structure", "0" * 64, "1970-01-01T00:00:00.000000Z")
KIND_TOPIC = "topic"
KIND_CANDIDATE = "candidate"
RELATED = "related:"
MAX_TOPICS_PER_ACTION = 3
MAX_INFERRED_TOPICS = 12
MAX_RELATED = 5
MAX_CANDIDATES = 5
MAX_ARTIFACT_REFS = 4
MAX_PARTS = 2
MAX_TITLE = 60
EVERY_PROJECT = "global"  # in place of a project's key: the records whose scope is every project
TITLE_TEXT_CHARS = 1200  # of a record's text on the card a batch of short titles alone gets
# A project's list of parts is one record, and so is that of every project: the user's own, edited in one place
# (``part_list``).
PARTS_TYPE = "convention"
PARTS_SOURCE = "project-parts"
PARTS_TAG = "reach:search-only:parts-list"
_FORMER_RE = re.compile(r"[(（]\s*(?:이전|was)\s*[:：]((?:[^()（）]|\([^()]*\))*)[)）]", re.IGNORECASE)
_ABOUT_RE = re.compile(r":(?:\s+|$)|：")
# `## field: docs, lab` over the lines of a list: the parts that follow belong to those fields of the routing.
_FIELDS_RE = re.compile(r"^(?:fields?|분야)\s*[:：]\s*(.*)$", re.IGNORECASE)
# `## <group> (audience:main)`: that group is for a person's own window (``reach.AUDIENCE_MAIN``).
_MAIN_RE = re.compile(r"[(（]\s*audience\s*[:：]\s*main\s*[)）]", re.IGNORECASE)
MAX_LINK_CARDS = 5
MAX_LINKED_CONTEXT = 20
MAX_SKIPS = 2
SHARED_MIN, SHARED_MAX = 2, 8
VOCABULARY_BYTES = 12 * 1024
COMMON_TYPES = ("preference", "user-correction")
COMMON_MAX = 10
INFERRED_SAMPLE = 60
REVIEW_OUTCOMES = ("classified", "unclassified", "skipped", "rejected", "failed")
SETTLED_OUTCOMES = ("classified", "unclassified", "rejected", "failed")
PROTECTED_TYPES = ("profile", "handoff", "herdr-recovery-record")  # tidy never touches these
NOT_CLASSIFIED_TYPES = ("preference", "tidy-undo", *PROTECTED_TYPES)


def plain(value) -> str:
    """Free text as `mem view` compares it: a type that differs from another in case or outer blanks is that type."""
    return str(value or "").strip().casefold()


TYPE_WORDS = ("decision", "user-correction", "unresolved-obligation", "artifact-pointer", "lesson",
              "preference", "profile", "handoff", "tidy-undo", "working", "durable", "project", "global")
RESERVED_PREFIXES = ("field:", "unit:", "repo:", "audience:", "preference-", "structure-", "tidy-")
DATE_RES = tuple(re.compile(p) for p in (
    r"^\d{4}([-./]\d{1,2}){0,2}$", r"^\d{1,2}[-./]\d{1,2}$", r"^\d{4}년", r"^\d{1,2}월(\s?\d{1,2}일)?$",
    r"^(19|20)\d{6}$"))
TYPE_ORDER = ("decision", "user-correction", "preference", "unresolved-obligation", "artifact-pointer")
# Reading notes and related records (D-94).
NOTE_TOPICS = 2
RELATED_LIMIT = 3
RELATED_TOPICS = 3
RELATED_SCAN = 64
TOPIC_DISPLAY_MAX = 60
HISTORY_TYPE_WORDS = ("decision", "user-correction", "unresolved-obligation", "artifact-pointer", "lesson",
                      "feedback", "convention", "thread", "handoff")
_HANDLE_RE = re.compile(r"_([0-9a-f]{6})$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# What a reader does not see but a screen obeys: zero-width characters and overrides of the writing direction.
_HIDDEN_RE = re.compile(r"[\u200b-\u200d\u202a-\u202e\u2066-\u2069\ufeff]")
_ID_CHUNK = 500
# Relation file for a viewing app (D-95).
GRAPH_VERSION = 1
GRAPH_STATES = ("active", "superseded")
GRAPH_KINDS = ("replaced_by", "related", "topic")
GRAPH_BASES = ("confirmed", "inferred")
_GRAPH_RECORD_RE = re.compile(r"^R[1-9][0-9]*$")
_GRAPH_TOPIC_RE = re.compile(r"^T[1-9][0-9]*$")
_NO_HARD_LINK = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS}

_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS {INFERRED_TABLE} (
        record_id TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, value_key TEXT NOT NULL,
        batch TEXT NOT NULL, project_key TEXT NOT NULL, mode TEXT NOT NULL, basis TEXT NOT NULL,
        target_basis TEXT, created TEXT NOT NULL,
        PRIMARY KEY (record_id, kind, value_key, batch))""",
    f"CREATE INDEX IF NOT EXISTS {INFERRED_TABLE}_value ON {INFERRED_TABLE}(kind, value_key)",
    f"CREATE INDEX IF NOT EXISTS {INFERRED_TABLE}_batch ON {INFERRED_TABLE}(project_key, batch)",
    f"""CREATE TABLE IF NOT EXISTS {REVIEW_TABLE} (
        record_id TEXT NOT NULL, batch TEXT NOT NULL, project_key TEXT NOT NULL, mode TEXT NOT NULL,
        basis TEXT NOT NULL, outcome TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY (record_id, batch))""",
    f"CREATE INDEX IF NOT EXISTS {REVIEW_TABLE}_batch ON {REVIEW_TABLE}(project_key, batch)",
)
_PART_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS {PART_TABLE} (
        record_id TEXT NOT NULL, part TEXT NOT NULL, part_key TEXT NOT NULL, batch TEXT NOT NULL,
        project_key TEXT NOT NULL, mode TEXT NOT NULL, basis TEXT NOT NULL, created TEXT NOT NULL,
        PRIMARY KEY (record_id, part_key, batch))""",
    f"CREATE INDEX IF NOT EXISTS {PART_TABLE}_batch ON {PART_TABLE}(project_key, batch)",
    f"""CREATE TABLE IF NOT EXISTS {PART_REVIEW_TABLE} (
        record_id TEXT NOT NULL, batch TEXT NOT NULL, project_key TEXT NOT NULL, mode TEXT NOT NULL,
        basis TEXT NOT NULL, outcome TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY (record_id, batch))""",
    f"CREATE INDEX IF NOT EXISTS {PART_REVIEW_TABLE}_batch ON {PART_REVIEW_TABLE}(project_key, batch)",
)
_TITLE_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS {TITLE_TABLE} (
        record_id TEXT NOT NULL, title TEXT NOT NULL, batch TEXT NOT NULL, project_key TEXT NOT NULL,
        mode TEXT NOT NULL, basis TEXT NOT NULL, created TEXT NOT NULL,
        PRIMARY KEY (record_id, batch))""",
    f"CREATE INDEX IF NOT EXISTS {TITLE_TABLE}_batch ON {TITLE_TABLE}(project_key, batch)",
    f"""CREATE TABLE IF NOT EXISTS {TITLE_REVIEW_TABLE} (
        record_id TEXT NOT NULL, batch TEXT NOT NULL, project_key TEXT NOT NULL, mode TEXT NOT NULL,
        basis TEXT NOT NULL, outcome TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY (record_id, batch))""",
    f"CREATE INDEX IF NOT EXISTS {TITLE_REVIEW_TABLE}_batch ON {TITLE_REVIEW_TABLE}(project_key, batch)",
)
_FILING_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS {FILING_PEERS} (
        replica TEXT PRIMARY KEY, tip TEXT NOT NULL, reader_version INTEGER NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS {FILING_TABLE} (
        replica TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL, value TEXT NOT NULL,
        value_key TEXT NOT NULL, batch TEXT NOT NULL, project_key TEXT NOT NULL, mode TEXT NOT NULL,
        basis TEXT NOT NULL, created TEXT NOT NULL,
        PRIMARY KEY (replica, kind, record_id, value_key, batch))""",
    f"CREATE INDEX IF NOT EXISTS {FILING_TABLE}_record ON {FILING_TABLE}(kind, record_id)",
    f"CREATE INDEX IF NOT EXISTS {FILING_TABLE}_part ON {FILING_TABLE}(kind, project_key, value_key)",
    f"CREATE INDEX IF NOT EXISTS {FILING_TABLE}_batch ON {FILING_TABLE}(batch)",
)
_FILING_LOCAL = {
    "part": (PART_TABLE, "part", "part_key"),
    "title": (TITLE_TABLE, "title", None),
    KIND_TOPIC: (INFERRED_TABLE, "value", "value_key"),
}


class FilingError(ValueError):
    """A filing snapshot has invalid framing or is too large."""


class _FilingRow(NamedTuple):
    value: str
    key: str
    batch: str
    project: str
    mode: str
    created: str
    replica: str | None  # None for a batch written in this store


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _list(value) -> list:
    if isinstance(value, list):
        return value
    try:
        loaded = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return loaded if isinstance(loaded, list) else []


# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------

def _kind(topic) -> str:
    text = str(topic).strip().casefold()
    head, sep, _rest = text.partition(":")
    return head if sep else ""


def subject_topics(topics) -> list:
    """Topics that name a work or subject (routing labels ``field:``/``unit:``/``repo:``/``audience:`` removed)."""
    return [t for t in _list(topics) if isinstance(t, str) and _kind(t) not in ROUTING_KINDS]


def routing_labels(topics) -> list:
    return [t for t in _list(topics) if isinstance(t, str) and _kind(t) in ROUTING_KINDS]


def topic_problem(topic, *, rtype: str = "", project_key: str = "") -> str:
    """Why ``topic`` is not a usable subject topic (a mechanical shape check, not a judgment), else ''."""
    if not isinstance(topic, str):
        return "not-text"
    text = topic.strip()
    if not 2 <= len(text) <= TOPIC_DISPLAY_MAX:
        return "length"
    if "|" in text or _CONTROL_RE.search(topic) or _HIDDEN_RE.search(topic):
        return "character"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "character"
    folded = text.casefold()
    if folded.startswith(RESERVED_PREFIXES):
        return "reserved-prefix"
    if any(rx.match(text) for rx in DATE_RES):
        return "date"
    if re.fullmatch(r"[\d\s.,:/-]+", text):
        return "number"
    if folded in TYPE_WORDS or (rtype and folded == str(rtype).casefold()):
        return "type-word"
    if project_key:
        key = project_key.rstrip("/").casefold()
        names = {key, re.split(r"[/:]", key)[-1]}
        if key.startswith("-"):  # an encoded folder path: its last folder name
            names.add(key.rsplit("-", 1)[-1])
        if folded in names:
            return "project-name"
    from mem_base import sanitize
    from view import masked

    clean = " ".join(text.split())
    return "secret-masked" if masked(clean)[1] or "secret-masked" in sanitize(clean)[1] else ""


# ---------------------------------------------------------------------------
# Local classification tables
# ---------------------------------------------------------------------------

BASIS_COLUMNS = "cwd_origin, scope, type, headline, body, artifact_refs"


def basis_of_values(cwd_origin, scope, rtype, headline, body, artifact_refs) -> str:
    """The content fingerprint a classification is bound to (artifact refs as a sorted set: an
    exchange may reorder a list)."""
    refs = sorted({str(x) for x in _list(artifact_refs) if isinstance(x, str)})
    raw = json.dumps([cwd_origin or "", scope or "", rtype or "", headline or "", body or "", refs],
                     ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _own_project(con, rid, project_key):
    """The project a row about ``rid`` is written for: the record's own name, which a project that was called
    something else before still reads. A peer takes a row only for that name."""
    row = con.execute("SELECT scope, cwd_origin FROM records WHERE id=?", (rid,)).fetchone()
    return row[1] if row and row[0] == "project" and row[1] else project_key


def record_basis(con, rid):
    row = con.execute(f"SELECT {BASIS_COLUMNS} FROM records WHERE id=?", (rid,)).fetchone()
    return basis_of_values(*row) if row else None


def carry_basis(mem, con, rid, before) -> None:
    """Keep a moved record's classification. A received answer becomes a local filing at the new basis."""
    now = record_basis(con, rid)
    if before == now or now is None:
        return
    for kind, (table, _value, _key) in _FILING_LOCAL.items():
        _carry_filing(mem, con, kind, table, rid, before, now)
    for table in _held(con, REVIEW_TABLE, TITLE_REVIEW_TABLE):
        con.execute(f"UPDATE {table} SET basis=? WHERE record_id=? AND basis=?", (now, rid, before))
    if _held(con, INFERRED_TABLE):
        con.execute(f"UPDATE {INFERRED_TABLE} SET basis=? WHERE record_id=? AND kind=? AND basis=?",
                    (now, rid, KIND_CANDIDATE, before))
        con.execute(f"UPDATE {INFERRED_TABLE} SET target_basis=? WHERE kind=? AND value=? AND target_basis=?",
                    (now, KIND_CANDIDATE, rid, before))


def bases_of(con, ids) -> dict:
    out = {}
    for rid in dict.fromkeys(ids):
        value = record_basis(con, rid)
        if value:
            out[rid] = value
    return out


def _held(con, *names) -> list:
    """The ``names`` that are tables of this store."""
    try:
        found = {name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                 f"AND name IN ({','.join('?' * len(names))})", names)}
    except sqlite3.Error:
        return []
    return [name for name in names if name in found]


def tables_exist(con) -> bool:
    return len(_held(con, INFERRED_TABLE, REVIEW_TABLE)) == 2


def ensure_tables(con) -> None:
    """Create the two local tables when missing; ``user_version`` is left as it is."""
    for statement in _SCHEMA:
        con.execute(statement)


def _ensure_part_tables(con) -> None:
    """Likewise for the two part tables, on a project's first part or part review."""
    for statement in _PART_SCHEMA:
        con.execute(statement)


def _ensure_title_tables(con) -> None:
    """Likewise for the two tables of short titles, on a project's first one or first look."""
    for statement in _TITLE_SCHEMA:
        con.execute(statement)


def filing_snapshot(con) -> bytes:
    """Export only locally authored rows, in a stable order that preserves batch order."""
    data = bytearray(f"hearting-memory-filing {FILING_VERSION}\n".encode("ascii"))
    count = 0
    held = _held(con, PART_TABLE, TITLE_TABLE, INFERRED_TABLE)
    for kind, (table, value, _key) in _FILING_LOCAL.items():
        if table not in held:
            continue
        topics = kind == KIND_TOPIC
        where, params = ("WHERE kind=?", (KIND_TOPIC,)) if topics else ("", ())
        for row in con.execute(f"SELECT record_id, {value}, batch, project_key, mode, basis, created "
                               f"FROM {table} {where} ORDER BY record_id, created, rowid", params):
            if topics:
                if topic_problem(row[1], project_key=row[3]):
                    continue
                if not count:
                    data.extend(json.dumps(_FILING_EMPTY_PART, separators=(",", ":")).encode("ascii") + b"\n")
                    count += 1
            line = json.dumps((kind, *row), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            count += 1
            if count > FILING_MAX_ROWS or len(line) > _FILING_MAX_LINE or len(data) + len(line) + 1 > FILING_MAX_BYTES:
                raise FilingError("local filing exceeds snapshot limits")
            data.extend(line + b"\n")
    return bytes(data)


def filing_version(data: bytes) -> int:
    end = data.find(b"\n", 0, 64)
    version = _FILING_HEADER.fullmatch(data, 0, end) if end >= 0 else None
    if not version:
        raise FilingError("invalid filing header")
    return int(version[1])


def _filing_word(value, max_bytes):
    """A single identifier or display value safe to store and read as text."""
    if not value or value != value.strip() or _CONTROL_RE.search(value) or _HIDDEN_RE.search(value):
        return False
    try:
        return len(value.encode("utf-8")) <= max_bytes
    except UnicodeEncodeError:
        return False


def _decode_filing_row(mem, line):
    if len(line) > _FILING_MAX_LINE:
        return None
    try:
        fields = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(fields, list) or len(fields) != 8 or not all(isinstance(field, str) for field in fields):
        return None
    kind, rid, value, batch, project, mode, basis, created = fields
    if (tuple(fields) == _FILING_EMPTY_PART or kind not in _FILING_LOCAL
            or not _filing_word(rid, 1024) or not _filing_word(project, 1024)
            or not _FILING_BATCH.fullmatch(batch) or mode not in _FILING_MODES
            or not _FILING_BASIS.fullmatch(basis) or not _FILING_DATE.fullmatch(created)):
        return None
    try:
        datetime.datetime.fromisoformat(created[:-1] + "+00:00")
    except ValueError:
        return None
    if kind == "title":
        if not _filing_word(" ".join(value.split()), MAX_TITLE * 4) or title_problem(mem, value):
            return None
        return kind, rid, " ".join(value.split()), "", batch, project, mode, basis, created
    if (len(value) > TOPIC_DISPLAY_MAX or value != " ".join(value.split())
            or not _filing_word(value, TOPIC_DISPLAY_MAX * 4)):
        return None
    if kind == KIND_TOPIC:
        if mode == "user-list" or topic_problem(value, project_key=project):
            return None
        return kind, rid, value, _value_key(kind, value), batch, project, mode, basis, created
    return kind, rid, value, part_key(value), batch, project, mode, basis, created


def filing_tips(con) -> dict:
    """Tips already processed with this reader's set of supported filing kinds."""
    if not _held(con, FILING_PEERS):
        return {}
    return dict(con.execute(f"SELECT replica, tip FROM {FILING_PEERS} WHERE reader_version=?",
                            (FILING_READER_VERSION,)))


def receive_filing(mem, con, replica, tip, data: bytes) -> None:
    version = filing_version(data)
    rows = None
    if version == FILING_VERSION:
        if len(data) > FILING_MAX_BYTES or not data.endswith(b"\n") or data.count(b"\n") > FILING_MAX_ROWS + 1:
            raise FilingError("filing exceeds snapshot limits or is truncated")
        lines = data.split(b"\n")[1:-1]
        rows = [row for line in lines if (row := _decode_filing_row(mem, line)) is not None]
        if lines and not rows:
            raise FilingError("filing contains no valid rows")
    elif version < FILING_VERSION:
        raise FilingError("unsupported older filing version")
    with con:
        con.execute("BEGIN IMMEDIATE")
        for statement in _FILING_SCHEMA:
            con.execute(statement)
        if rows is not None:  # A newer writer may still have a readable earlier snapshot here.
            con.execute(f"DELETE FROM {FILING_TABLE} WHERE replica=?", (replica,))
            con.executemany(f"INSERT OR IGNORE INTO {FILING_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)",
                            ((replica, *row) for row in rows))
        con.execute(f"INSERT OR REPLACE INTO {FILING_PEERS} VALUES (?,?,?)", (replica, tip, FILING_READER_VERSION))


def forget_filing(con, live_replicas) -> None:
    if not _held(con, FILING_PEERS):
        return
    gone = [(replica,) for (replica,) in con.execute(f"SELECT replica FROM {FILING_PEERS}")
            if replica not in live_replicas]
    if gone:
        with con:
            con.executemany(f"DELETE FROM {FILING_TABLE} WHERE replica=?", gone)
            con.executemany(f"DELETE FROM {FILING_PEERS} WHERE replica=?", gone)


def received_batch(con, batch) -> bool:
    return bool(_held(con, FILING_TABLE) and con.execute(
        f"SELECT 1 FROM {FILING_TABLE} WHERE batch=? LIMIT 1", (batch,)).fetchone())


def _filings(con, kind, ids=None, *, previous_basis=None, names=None):
    """The rows bound to each record's text, in each writer's original order; ``names``: only those written for one
    of these project names."""
    table, value, key = _FILING_LOCAL[kind]
    held = _held(con, table, FILING_TABLE)
    grouped, bases = defaultdict(list), {}
    local_replica = ""
    if FILING_TABLE in held:
        local = con.execute("SELECT replica_id FROM sync_replica WHERE active=1").fetchone()
        local_replica = local[0] if local else ""
    columns = ", ".join("r." + name for name in BASIS_COLUMNS.split(", "))
    wanted = list(_chunks(dict.fromkeys(ids))) if ids is not None else [None]
    for source in held:
        peer = source == FILING_TABLE
        # For a peer lookup by ID let SQLite use (kind, record_id) instead of scanning the project.
        project_column = "+t.project_key" if peer and ids is not None else "t.project_key"
        fields = "t.value, t.value_key" if peer else (f"t.{value}, " + (f"t.{key}" if key else "''"))
        filters, params = (["t.kind=?"], [kind]) if peer or kind == KIND_TOPIC else ([], [])
        if peer and kind == KIND_TOPIC:
            excluded = ", ".join("?" for _ in NOT_CLASSIFIED_TYPES)
            filters.append(f"r.scope='project' AND {project_column}=r.cwd_origin AND r.type NOT IN ({excluded}) "
                           "AND NOT (r.type=? AND r.source IS ?) AND t.value_key <> lower(trim(r.type))")
            params.extend((*NOT_CLASSIFIED_TYPES, PARTS_TYPE, PARTS_SOURCE))
        elif peer:
            filters.append(f"{project_column}=CASE WHEN r.scope='global' THEN 'global' ELSE r.cwd_origin END")
        if names is not None:
            filters.append(f"{project_column} IN ({_marks(names)})")
            params.extend(names)
        replica = "t.replica" if peer else "NULL"
        where = " AND ".join(filters) or "1"
        query = (f"SELECT t.record_id, t.basis, {fields}, t.batch, t.project_key, t.mode, t.created, "
                 f"{replica}, {columns} FROM {source} t JOIN records r ON r.id=t.record_id WHERE {where}")
        for chunk in wanted:
            restrict = "" if chunk is None else f" AND t.record_id IN ({','.join('?' * len(chunk))})"
            for rid, basis, *row in con.execute(query + restrict + " ORDER BY t.created, t.rowid",
                                               (*params, *(chunk or ()))):
                if rid not in bases:
                    bases[rid] = previous_basis if previous_basis is not None else basis_of_values(*row[7:])
                if bases[rid] == basis:
                    grouped[rid].append(_FilingRow(*row[:7]))
    return grouped, local_replica


def _carry_filing(mem, con, kind, table, rid, before, now):
    grouped, local_replica = _filings(con, kind, [rid], previous_basis=before)
    rows = grouped.get(rid, [])
    if kind == "part":
        names = part_names(part_list(mem, con, rows[0].project)) if rows else {}
        answer = _effective_parts(rows, local_replica, names)
    elif kind == KIND_TOPIC:
        answer = _effective_topics(rows, local_replica)
    else:
        answer = _effective_title(rows, local_replica)
    held = _held(con, table)
    filter_kind, params = (" AND kind=?", (KIND_TOPIC,)) if kind == KIND_TOPIC else ("", ())
    returning = held and con.execute(f"SELECT 1 FROM {table} WHERE record_id=? AND basis=?{filter_kind} LIMIT 1",
                                     (rid, now, *params)).fetchone()
    user_choice = kind == "part" and bool(answer) and answer[0].mode == "user-list"
    if user_choice:
        destination, _ = _filings(con, kind, [rid], previous_basis=now)
        chosen_at = max(row.created for row in answer)
        if any(row.mode == "user-list" and row.created >= chosen_at for row in destination.get(rid, [])):
            return  # An existing choice can still be undone on the device that made it.
    if returning and not user_choice:
        return  # Keep the destination's own filing rather than merging two automatic answers.
    if answer and answer[0].replica is not None:
        # Leave the previous local answer on its old fingerprint. Carrying both
        # would combine two devices' answers into one.
        prefix = "h-" if kind == "part" and any(row.batch.startswith("h-") for row in answer) else "c-"
        batch = prefix + secrets.token_hex(12)
        if kind == "part":
            _ensure_part_tables(con)
            parts = {}
            for row in answer:
                parts.setdefault(row.key, row)
            con.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)",
                            ((rid, row.value, row.key, batch, row.project, row.mode, now, row.created)
                             for row in parts.values()))
        elif kind == KIND_TOPIC:
            ensure_tables(con)
            con.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?)",
                            ((rid, KIND_TOPIC, row.value, row.key, batch, row.project, "structure", now, None, row.created)
                             for row in answer))
        else:
            _ensure_title_tables(con)
            row = answer[0]
            con.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?)",
                        (rid, row.value, batch, row.project, "structure", now, row.created))
    elif held:
        # Keep local batch IDs so the user's original tidy-undo still takes the choice back.
        which = " AND mode='user-list'" if returning else ""
        con.execute(f"UPDATE {table} SET basis=? WHERE record_id=? AND basis=?{which}{filter_kind}",
                    (now, rid, before, *params))


def _value_key(kind: str, value: str) -> str:
    return " ".join(value.split()).casefold() if kind == KIND_TOPIC else value


def _effective_topics(rows, local_replica):
    """Keep the earliest writer's answer as a whole, in its original order within each batch."""
    writers = defaultdict(list)
    for row in rows:
        writers[row.replica].append(row)
    if not writers:
        return []

    def priority(answer):
        return min((row.created, row.batch) for row in answer), answer[0].replica or local_replica

    winner = min(writers.values(), key=priority)
    unique = {}
    for row in sorted(winner, key=lambda row: (row.created, row.batch)):
        unique.setdefault(row.key, row)
        if len(unique) == MAX_INFERRED_TOPICS:
            break
    return list(unique.values())


def _topic_rows(con, ids=None, *, names=None):
    grouped, local_replica = _filings(con, KIND_TOPIC, ids, names=names)
    return {rid: _effective_topics(rows, local_replica) for rid, rows in grouped.items()}


def _valid_rows(con, rid, kind=None, names=None):
    """Current topics and local candidates whose source and target fingerprints still match."""
    out = []
    if kind in (None, KIND_TOPIC):
        out.extend((KIND_TOPIC, row.value, row.key, row.batch)
                   for row in _topic_rows(con, [rid], names=names).get(rid, ()))
    if kind not in (None, KIND_CANDIDATE) or not tables_exist(con):
        return out
    current = record_basis(con, rid)
    if current is None:
        return out
    sql = (f"SELECT value, value_key, batch, target_basis FROM {INFERRED_TABLE} "
           "WHERE record_id=? AND basis=? AND kind=?")
    params = [rid, current, KIND_CANDIDATE]
    if names is not None:
        sql += f" AND project_key IN ({_marks(names)})"
        params.extend(names)
    for value, key, batch, target_basis in con.execute(sql + " ORDER BY created, batch", params):
        if record_basis(con, value) == target_basis:
            out.append((KIND_CANDIDATE, value, key, batch))
    return out


def add_inferred(con, rid, batch, *, project_key, mode, basis, topics=(), candidates=(), target_bases=None,
                 authored=()) -> dict:
    """Add inferred topic/candidate rows for one record inside the caller's transaction.

    ``basis`` is the fingerprint the worker saw; a different current one refuses the whole
    record (``stale-input``).  A candidate whose current fingerprint differs from
    ``target_bases[id]`` is dropped alone (``stale-target``).  Rows that already exist as valid
    rows (any batch), topics equal to an authored topic, and topics beyond the per-record cap are
    skipped with a reason.  Returns ``{"error", "topics", "candidates", "dropped"}``.
    """
    result = {"error": "", "topics": [], "candidates": [], "dropped": []}
    current = record_basis(con, rid)
    if current is None:
        result["error"] = "nonexistent"
        return result
    if basis != current:
        result["error"] = "stale-input"
        return result
    ensure_tables(con)
    project_key, now = _own_project(con, rid, project_key), _now()
    if topics:
        local_topics = {key for (key,) in con.execute(
            f"SELECT value_key FROM {INFERRED_TABLE} WHERE record_id=? AND kind=? AND basis=?", (rid, KIND_TOPIC, basis))}
        effective_topics = {row.key for row in _topic_rows(con, [rid]).get(rid, ())}
        authored_keys = {_value_key(KIND_TOPIC, t) for t in authored if isinstance(t, str)}
        for topic in topics:
            key = _value_key(KIND_TOPIC, topic)
            if key in authored_keys or key in local_topics or key in effective_topics:
                result["dropped"].append(("topics", "already-present"))
                continue
            if len(local_topics) >= MAX_INFERRED_TOPICS:
                result["dropped"].append(("topics", "record-topic-cap"))
                continue
            con.execute(f"INSERT OR IGNORE INTO {INFERRED_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (rid, KIND_TOPIC, " ".join(topic.split()), key, batch, project_key, mode, basis, None, now))
            local_topics.add(key)
            result["topics"].append(topic)
    have = {value for _kind, value, _key, _batch in _valid_rows(con, rid, KIND_CANDIDATE)} if candidates else set()
    for target in candidates:
        if target in have:
            result["dropped"].append(("candidates", "already-present"))
            continue
        expected = (target_bases or {}).get(target)
        now_basis = record_basis(con, target)
        if not expected or now_basis != expected:
            result["dropped"].append(("candidates", "stale-target"))
            continue
        con.execute(f"INSERT OR IGNORE INTO {INFERRED_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (rid, KIND_CANDIDATE, target, target, batch, project_key, mode, basis, now_basis, now))
        have.add(target)
        result["candidates"].append(target)
    return result


def inferred_of(con, rid) -> dict:
    """``{"topics": [(topic, batch)], "candidates": [(id, batch)]}`` of the valid rows of ``rid``."""
    out = {"topics": [], "candidates": []}
    seen = set()
    for kind, value, key, batch in _valid_rows(con, rid):
        if (kind, key) in seen:
            continue
        seen.add((kind, key))
        out["topics" if kind == KIND_TOPIC else "candidates"].append((value, batch))
    return out


def inferred_members(mem, con, project, topic=None, *, visible=None) -> dict:
    """``{topic: [ids]}`` of valid inferred topic rows whose records pass the structure fence."""
    rows = _topic_rows(con, names=mem.project_names(project, con))
    if not rows:
        return {}
    visible = fence_ids(mem, con, project) if visible is None else visible
    wanted = None if topic is None else _value_key(KIND_TOPIC, topic)
    names, members = {}, defaultdict(list)
    ordered = sorted((row.created, row.batch, rid, row.key, row.value)
                     for rid, answer in rows.items() if rid in visible
                     for row in answer if wanted is None or row.key == wanted)
    for _created, _batch, rid, key, value in ordered:
        names.setdefault(key, value)
        members[key].append(rid)
    return {names[key]: ids for key, ids in members.items()}


def _review_state(con, table, rid, basis) -> tuple:
    rows = con.execute(f"SELECT outcome FROM {table} WHERE record_id=? AND basis=? ORDER BY at, rowid",
                       (rid, basis)).fetchall()
    if not rows:
        return "", 0
    return rows[-1][0], sum(1 for (outcome,) in rows if outcome == "skipped")


def review_state(con, rid) -> tuple:
    """``(latest outcome, skipped count)`` of the living review rows bound to the current fingerprint."""
    if not tables_exist(con):
        return "", 0
    return _review_state(con, REVIEW_TABLE, rid, record_basis(con, rid))


def _review_write(con, table, rows) -> int:
    now = _now()
    count = 0
    for rid, batch, project_key, mode, basis, outcome in rows:
        if outcome not in REVIEW_OUTCOMES or not basis:
            continue
        cur = con.execute(f"INSERT OR IGNORE INTO {table} VALUES (?,?,?,?,?,?,?)",
                          (rid, batch, project_key, mode, basis, outcome, now))
        count += cur.rowcount or 0
    return count


def review_write(con, rows) -> int:
    """Insert ``(record_id, batch, project_key, mode, basis, outcome)`` rows; an existing (record,
    batch) row keeps its first outcome."""
    ensure_tables(con)
    return _review_write(con, REVIEW_TABLE, rows)


def part_review_write(con, rows, names) -> int:
    """Likewise for the parts, apart from the topics' review.  ``names`` are the parts the worker chose
    from: a record none of them fitted is offered again once the list names another one."""
    _ensure_part_tables(con)
    return _review_write(con, PART_REVIEW_TABLE, [
        (rid, batch, project_key, mode, _part_basis(basis, names), outcome)
        for rid, batch, project_key, mode, basis, outcome in rows if basis])


def title_review_write(con, rows) -> int:
    """Likewise for a batch that asked for short titles alone."""
    _ensure_title_tables(con)
    return _review_write(con, TITLE_REVIEW_TABLE, rows)


_BATCH_TABLES = (INFERRED_TABLE, REVIEW_TABLE, PART_TABLE, PART_REVIEW_TABLE, TITLE_TABLE, TITLE_REVIEW_TABLE)


def batch_projects(con, batch) -> set:
    return {row[0] for table in _held(con, *_BATCH_TABLES)
            for row in con.execute(f"SELECT DISTINCT project_key FROM {table} WHERE batch=?", (batch,))}


def _marks(names) -> str:
    return ",".join("?" * len(names))


def batch_modes(con, batch, names) -> set:
    names = [*names, EVERY_PROJECT]
    return {row[0] for table in _held(con, *_BATCH_TABLES)
            for row in con.execute(f"SELECT DISTINCT mode FROM {table} WHERE batch=? AND project_key IN ({_marks(names)})",
                                   (batch, *names))}


def delete_batch(con, batch, names) -> dict:
    """Delete one batch's rows of one project (its ``names``), and those it gave records of every project → how many ``topics``,
    ``candidates``, ``parts``, ``titles`` and ``reviews`` (records looked at) went.  Another batch's rows stay,
    those of the same record included."""
    held, names = _held(con, *_BATCH_TABLES), [*names, EVERY_PROJECT]

    def gone(table, extra="", *params):
        return con.execute(f"DELETE FROM {table} WHERE batch=? AND project_key IN ({_marks(names)}){extra}",
                           (batch, *names, *params)).rowcount if table in held else 0

    return {"topics": gone(INFERRED_TABLE, " AND kind=?", KIND_TOPIC),
            "candidates": gone(INFERRED_TABLE, " AND kind=?", KIND_CANDIDATE), "parts": gone(PART_TABLE),
            "titles": gone(TITLE_TABLE),
            "reviews": max(gone(REVIEW_TABLE), gone(PART_REVIEW_TABLE), gone(TITLE_REVIEW_TABLE))}


def batches(con, names) -> list:
    """The batches with rows of this project (its ``names``), oldest first: ``{"batch", "mode", "topics", "candidates", "parts",
    "titles", "reviews", "first"}``."""
    info = {}

    def add(field, sql):
        for batch, mode, n, first in con.execute(sql, names):
            entry = info.setdefault(batch, {"batch": batch, "mode": "structure", "topics": 0, "candidates": 0,
                                            "parts": 0, "titles": 0, "reviews": 0, "first": first})
            if mode == "conversation":
                entry["mode"] = mode
            # A batch reviews one set of records, for their topics and parts or for one thing alone.
            entry[field] = max(entry[field], n) if field == "reviews" else entry[field] + n
            entry["first"] = min(entry["first"], first)

    held = _held(con, *_BATCH_TABLES)
    for field, table, kind, at in (("topics", INFERRED_TABLE, KIND_TOPIC, "created"),
                                   ("candidates", INFERRED_TABLE, KIND_CANDIDATE, "created"),
                                   ("parts", PART_TABLE, "", "created"), ("titles", TITLE_TABLE, "", "created"),
                                   ("reviews", REVIEW_TABLE, "", "at"), ("reviews", PART_REVIEW_TABLE, "", "at"),
                                   ("reviews", TITLE_REVIEW_TABLE, "", "at")):
        if table in held:
            only = f" AND kind='{kind}'" if kind else ""
            add(field, f"SELECT batch, mode, COUNT(*), MIN({at}) FROM {table} "
                       f"WHERE project_key IN ({_marks(names)}){only} GROUP BY batch, mode")
    return sorted(info.values(), key=lambda entry: (entry["first"], entry["batch"]))


# ---------------------------------------------------------------------------
# Parts of a project (D-89), or of the records of every project (``EVERY_PROJECT``, D-103): the user's list, and
# the parts tidy gave the records
# ---------------------------------------------------------------------------

def _names(mem, con, project) -> list:
    """The names rows are written for: every name ``project`` reads (``EVERY_PROJECT``: that word alone)."""
    return [EVERY_PROJECT] if project == EVERY_PROJECT else mem.project_names(project, con)


def _whose(mem, con, project) -> tuple:
    """``(condition over records r, its values)``: the records of ``project`` under every name it reads
    (``EVERY_PROJECT``: of every project)."""
    return ("r.scope='global'", []) if project == EVERY_PROJECT else (
        f"r.scope='project' AND r.{mem._NAMES_SQL}", [mem._names_json(project, con)])


def part_key(name) -> str:
    return " ".join(unicodedata.normalize("NFC", name).split()).casefold() if isinstance(name, str) else ""


def _listed(mem, con, project) -> list:
    """``[(part, heading it stands under)]`` of this project's list, then of those kept under its former names, whose
    records it reads as well; a part that several name stands where it comes first, ``[]`` without any list."""
    out = {}
    for name in _names(mem, con, project):
        for entry, heading in _listed_under(mem, con, name):
            out.setdefault(part_key(entry["part"]), (entry, heading))
    return list(out.values())


def _listed_under(mem, con, name) -> list:
    case = duplicate_candidates.exclusion_case(mem, con)
    whose, named = ("r.scope='global'", []) if name == EVERY_PROJECT else ("r.scope='project' AND r.cwd_origin=?", [name])
    row = con.execute(f"SELECT r.body FROM records r WHERE {whose} AND r.type=? "
                      f"AND r.source=? AND r.tier='durable' AND instr(COALESCE(r.tags,''), ?)>0 AND ({case})='' "
                      "ORDER BY r.updated DESC, r.id DESC LIMIT 1",
                      (*named, PARTS_TYPE, PARTS_SOURCE, f'"{PARTS_TAG}"', mem.today())).fetchone()
    out, seen, heading = [], set(), ""
    for line in str(row[0] or "").splitlines() if row else ():
        if line.startswith("## "):
            heading = " ".join(unicodedata.normalize("NFC", line).strip("#*` \t").split())
        if line[:2] not in ("- ", "* "):
            continue
        former = [old.strip() for found in _FORMER_RE.findall(line) for old in found.split(";") if old.strip()]
        name, about = [*_ABOUT_RE.split(_FORMER_RE.sub(" ", line[2:]), maxsplit=1), ""][:2]
        name = " ".join(name.strip("*` \t").split())
        if not 0 < len(name) <= TOPIC_DISPLAY_MAX or _CONTROL_RE.search(name) or part_key(name) in seen:
            continue
        seen.add(part_key(name))
        out.append(({"part": name, "about": " ".join(about.split()), "former": former}, heading))
    return out


def part_list(mem, con, project) -> list:
    """This project's parts as its user set them: ``[{"part", "about", "former"}]``, ``[]`` without a list.

    The list is one durable record of the project (``EVERY_PROJECT``: one whose scope is every project;
    ``PARTS_TYPE``, ``PARTS_SOURCE``, ``PARTS_TAG``) and each
    of its lines ``- name: what belongs there`` that starts at the margin is a part; the rest is prose.
    ``(was: old; older)`` on the line keeps what was filed under a former name.  Another project's list, a
    record a current read may not serve (superseded, flagged, in conflict) and one without the tag, which
    no tidy of any release can give it, are no list.  The lists of the project's former names follow its own."""
    return [entry for entry, _heading in _listed(mem, con, project)]


def part_places(mem, con, project) -> list:
    """``[{"part", "group", "fields", "main"}]`` in the list's order: where the user put each part in the memory
    index (D-105), read from the ``## `` line above it.

    ``## field: docs, design`` (or ``## 분야: …``) puts the parts below it under those fields, as written here;
    whether there is such a field is the reader's to check.  Any other text is the name of a group.  A part above
    the first such line, or below one with no usable name, has neither.  ``(audience:main)`` on the line of a
    group says its parts are for a person's own window (``main``, D-110); the group's name is the line without it.
    To a release that does not know these lines they are prose, so the parts it reads are the same."""
    out = []
    for entry, heading in _listed(mem, con, project):
        named = _FIELDS_RE.match(heading)
        fields = [re.sub(r"^field:", "", word) for word in re.split(r"[\s,;·/、]+", named.group(1).casefold())
                  ] if named else []
        group, marked = ("", 0) if named else _MAIN_RE.subn(" ", heading)
        if marked:
            group = " ".join(group.split()).strip("#*` \t")
        out.append({"part": entry["part"], "fields": [*dict.fromkeys(filter(None, fields))], "main": bool(marked),
                    "group": "" if len(group) > TOPIC_DISPLAY_MAX or _CONTROL_RE.search(group)
                    or _HIDDEN_RE.search(group) else group})
    return out


def part_list_problem(mem, con, project) -> str:
    """What to say when a record of this project looks like its list and none is read from it, else ``""``."""
    whose, named = _whose(mem, con, project)
    if part_list(mem, con, project) or not con.execute(
            f"SELECT 1 FROM records r WHERE {whose} AND r.type=? AND r.source=? AND r.status='active'",
            (*named, PARTS_TYPE, PARTS_SOURCE)).fetchone():
        return ""
    return f"no part read from the list ({PARTS_SOURCE}): it needs tier durable, the tag {PARTS_TAG} and lines `- name: …`"


def offered_parts(parts) -> list:
    """The list as the tidy worker gets it: each name with what belongs there."""
    return [{"part": entry["part"], **({"about": entry["about"]} if entry["about"] else {})} for entry in parts]


def part_names(parts) -> dict:
    """``{key: name on the list}`` for every name that stands for one part now: the listed ones, and a
    former name exactly one part gives."""
    names = {part_key(entry["part"]): entry["part"] for entry in parts}
    former = defaultdict(set)
    for entry in parts:
        for old in entry["former"]:
            former[part_key(old)].add(entry["part"])
    for key, owners in former.items():
        if key not in names and len(owners) == 1:
            names[key] = next(iter(owners))
    return names


def _part_basis(basis, names) -> str:
    raw = json.dumps([basis, sorted({part_key(name) for name in names})], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _effective_parts(rows, local_replica, names):
    """Keep a user choice as a whole. Rank automatic answers by their currently listed names."""
    selected = [row for row in rows if row.mode == "user-list"]
    if selected:
        latest = max(row.created for row in selected)
        chosen = min((row for row in selected if row.created == latest),
                     key=lambda row: (row.batch, row.replica or local_replica))
        return [row for row in selected if (row.batch, row.replica) == (chosen.batch, chosen.replica)]
    writers = defaultdict(list)
    for row in rows:
        if row.key in names:
            writers[row.replica].append(row)
    if len(writers) <= 1:
        return next(iter(writers.values()), [])

    def priority(answer):
        first = min((row.created, row.batch) for row in answer)
        return not any(row.batch.startswith("h-") for row in answer), first, answer[0].replica or local_replica

    return min(writers.values(), key=priority)


def _named_parts(rows, names):
    out = {}
    for row in rows:
        if row.key in names:
            out.setdefault(names[row.key], row.batch)
            if len(out) == MAX_PARTS:
                break
    return list(out.items())


def parts_of(con, rid, names) -> list:
    """``[(part, batch)]`` of ``rid``: rows bound to its current fingerprint whose name is still one of
    ``names`` (``part_names`` of its project's list), shown as the list spells it now."""
    if not names:
        return []
    rows, local_replica = _filings(con, "part", [rid])
    return _named_parts(_effective_parts(rows.get(rid, []), local_replica, names), names)


def add_parts(mem, con, rid, batch, *, project_key, mode, basis, parts) -> dict:
    """File one record under ``parts`` inside the caller's transaction → ``{"error", "parts", "dropped"}``.

    The ordinary additive writer.  The record must be one this project may file (``part_problem``) and hold the
    fingerprint the worker saw; a name that is not on this project's list, read here, is dropped, and so is
    what goes past ``MAX_PARTS`` a record.  The row holds the list's spelling, never the worker's."""
    result = {"error": part_problem(mem, con, rid, project_key), "parts": [], "dropped": []}
    if not result["error"] and basis != record_basis(con, rid):
        result["error"] = "stale-input"
    if result["error"]:
        return result
    names = part_names(part_list(mem, con, project_key))
    rows, local_replica = _filings(con, "part", [rid])
    rows = rows.get(rid, [])
    # An explicit head can take precedence over an automatic answer received from a peer.
    if batch.startswith("h-"):
        rows = [row for row in rows if row.replica is None or row.mode == "user-list"]
    answer = _effective_parts(rows, local_replica, names)
    if answer and answer[0].mode == "user-list":
        result["dropped"] = [("parts", "user-selected") for _ in parts]
        return result
    have = {part for part, _batch in _named_parts(answer, names)}
    project_key, now = _own_project(con, rid, project_key), _now()
    for given in parts:
        name = names.get(part_key(given))
        why = ("not-in-list" if not name else "already-present" if name in have
               else "record-part-cap" if len(have) >= MAX_PARTS else "")
        if why:
            result["dropped"].append(("parts", why))
            continue
        _ensure_part_tables(con)
        con.execute(f"INSERT OR IGNORE INTO {PART_TABLE} VALUES (?,?,?,?,?,?,?,?)",
                    (rid, name, part_key(name), batch, project_key, mode, basis, now))
        have.add(name)
        result["parts"].append(name)
    return result


def replace_parts(mem, con, rid, batch, *, project_key, basis, parts) -> str:
    """Replace a record's parts as a user choice, atomically in the caller's transaction."""
    names = {part_key(entry["part"]): entry["part"] for entry in part_list(mem, con, project_key)}
    keys = [part_key(part) for part in parts]
    if any(key not in names for key in keys):
        return "not-in-list"
    if len(set(keys)) != len(keys):
        return "duplicate-part"
    _ensure_part_tables(con)
    previous = {row[0] for row in con.execute(
        f"SELECT part_key FROM {PART_TABLE} WHERE record_id=? AND batch=? AND mode='user-list'", (rid, batch))}
    if previous and previous != set(keys):
        return "batch-target-changed"
    project_key, now = _own_project(con, rid, project_key), _now()
    for key in keys:
        con.execute(f"INSERT OR IGNORE INTO {PART_TABLE} VALUES (?,?,?,?,?,?,?,?)",
                    (rid, names[key], key, batch, project_key, "user-list", basis, now))
    return ""


def part_members(mem, con, project, *, visible=None, only=None) -> dict:
    """``{part: [ids]}`` of the visible records of ``project``, every listed part in the list's order.

    ``only``: read what is filed under these parts alone. ``visible`` is not asked then, so the caller fences."""
    parts = part_list(mem, con, project)
    names = part_names(parts)
    members = {entry["part"]: [] for entry in parts}
    if not members:
        return members
    keys = [key for key, part in names.items() if part in only] if only is not None else None
    if keys == []:
        return members
    held = set()
    for table in _held(con, PART_TABLE, FILING_TABLE):
        values = _names(mem, con, project)
        query = f"SELECT DISTINCT record_id FROM {table} WHERE project_key IN ({_marks(values)})"
        key = "part_key"
        if table == FILING_TABLE:
            query += " AND kind='part'"
            key = "value_key"
        if keys is not None:
            query += f" AND {key} IN ({','.join('?' * len(keys))})"
            values.extend(keys)
        held.update(rid for (rid,) in con.execute(query, values))
    if held and only is None:
        held &= set(fence_ids(mem, con, project) if visible is None else visible)
    rows, local_replica = _filings(con, "part", sorted(held))
    for rid, entries in rows.items():
        for part, _batch in _named_parts(_effective_parts(entries, local_replica, names), names):
            members[part].append(rid)
    return {part: sorted(ids) for part, ids in members.items()}


def part_records(mem, con, project, name) -> list:
    """Ids of the visible records of the part ``name`` stands for, ``[]`` when it names none."""
    part = part_names(part_list(mem, con, project)).get(part_key(name))
    return part_members(mem, con, project)[part] if part else []


def without_part(mem, con, project, *, exclude=()):
    """``(id, why it is not offered)`` of this project's visible records tidy may file (``part_problem``) that have no
    part, oldest first, topic or not; nothing without a list.  The reason is ``""`` for a record to offer,
    else what the batches that looked at it with this list left: ``unclassified`` (no part fits),
    ``failed``, or ``skipped`` (left unanswered ``MAX_SKIPS`` times)."""
    parts = part_list(mem, con, project)
    names = part_names(parts)
    listed = [entry["part"] for entry in parts]
    reviewed = _held(con, PART_REVIEW_TABLE)
    rows = _fence_rows(mem, con, project) if parts else {}
    filed, local_replica = _filings(con, "part", rows)
    for rid in sorted(rows, key=lambda rid: (rows[rid]["created"] or "", rid)):
        answer = _effective_parts(filed.get(rid, []), local_replica, names)
        if (rid in exclude or _named_parts(answer, names) or any(row.mode == "user-list" for row in answer)
                or part_problem(mem, con, rid, project)):
            continue
        outcome, skipped = _review_state(
            con, PART_REVIEW_TABLE, rid, _part_basis(record_basis(con, rid), listed)) if reviewed else ("", 0)
        # "classified" without a part now: the batch that wrote the part was undone.
        yield rid, (outcome if outcome in ("unclassified", "failed") else "skipped" if skipped >= MAX_SKIPS else "")


def select_without_part(mem, con, project, *, limit=None, include_reviewed=False, exclude=()) -> list:
    """The ids of ``without_part`` to offer; ``include_reviewed`` offers those already looked at too."""
    found = (rid for rid, why in without_part(mem, con, project, exclude=exclude) if include_reviewed or not why)
    return list(itertools.islice(found, limit))


def part_counts(mem, con, project) -> dict:
    """``{"parts", "withPart", "largestPart", "withoutPart": {why: n}}`` of the records that may have a part."""
    members = part_members(mem, con, project)
    return {"parts": len(members), "withPart": len(set().union(*members.values())),
            "largestPart": max(map(len, members.values()), default=0),
            "withoutPart": dict(Counter(why or "toOffer" for _rid, why in without_part(mem, con, project)))}


# ---------------------------------------------------------------------------
# Short titles (D-99): one plain line for a person, beside the headline
# ---------------------------------------------------------------------------

def title_problem(mem, title) -> str:
    """Why ``title`` is not kept (a mechanical check; the worker's rules are in its unit), else ''.

    A tab counts as a space.  A secret is what `mem view` would mask on the way out (which covers the masker of
    the worker's cards) or a write would mask in a text: one hit drops the whole title, so none is kept that an
    answer would have to mask."""
    if not isinstance(title, str):
        return "not-text"
    text = title.replace("\t", " ").strip()
    if not text:
        return "empty"
    if _CONTROL_RE.search(text) or _HIDDEN_RE.search(text):
        return "character"
    text = " ".join(text.split())
    if len(text) > MAX_TITLE:
        return "too-long"
    from view import masked
    return "secret-masked" if masked(text)[1] else (mem.sanitize(text)[1] or [""])[0]


def short_titles(con, ids=None) -> dict:
    """``{id: (short title, batch)}`` of the records whose short title is still that of their text.

    The one reader: a record without a valid short title is not in the answer.  ``ids`` limits it to those
    records; which records may be shown is the caller's to decide."""
    rows, local_replica = _filings(con, "title", ids)
    return {rid: (row.value, row.batch) for rid, entries in rows.items()
            for row in _effective_title(entries, local_replica)}


def _effective_title(rows, local_replica):
    return [min(rows, key=lambda row: (row.created, row.batch, row.replica or local_replica))] if rows else []


def add_title(mem, con, rid, batch, *, project_key, mode, basis, title) -> dict:
    """Give one record its short title inside the caller's transaction → ``{"error", "title", "dropped"}``.

    The one place a short title is written; whether the record may have one is the caller's guard, but for a
    type tidy never touches, which has none however it is spelled.  A record that holds a valid one keeps it:
    another comes only after ``mem tidy-undo`` of the batch that gave it."""
    result = {"error": "", "title": "", "dropped": []}
    current = record_basis(con, rid)
    if current is None or basis != current:
        result["error"] = "stale-input" if current else "nonexistent"
        return result
    rtype, = con.execute("SELECT type FROM records WHERE id=?", (rid,)).fetchone()
    why = title_problem(mem, title) or ("type-protected" if plain(rtype) in PROTECTED_TYPES else
                                        "already-present" if short_titles(con, [rid]) else "")
    if why:
        result["dropped"].append(("short_title", why))
        return result
    _ensure_title_tables(con)
    result["title"] = " ".join(title.split())
    con.execute(f"INSERT OR IGNORE INTO {TITLE_TABLE} VALUES (?,?,?,?,?,?,?)",
                (rid, result["title"], batch, _own_project(con, rid, project_key), mode, basis, _now()))
    return result


def _title_rows(mem, con, project) -> dict:
    """The visible records of this project (``EVERY_PROJECT``: of every project) that may have a short title, a
    preference included; the user's list of parts and the types tidy never touches, compared as `mem view`
    does, have none."""
    lists = {rid for (rid,) in con.execute("SELECT id FROM records WHERE type=? AND source=?",
                                           (PARTS_TYPE, PARTS_SOURCE))}
    return {rid: row for rid, row in _fence_rows(mem, con, project).items()
            if rid not in lists and plain(row["type"]) not in PROTECTED_TYPES}


def title_counts(mem, con, project) -> dict:
    """``{"count", "withShortTitle", "withoutShortTitle": {why: n}}`` of the records that may have one."""
    rows = _title_rows(mem, con, project)
    return {"count": len(rows), "withShortTitle": len(short_titles(con, rows)),
            "withoutShortTitle": dict(Counter(why or "toOffer" for _rid, why in without_title(mem, con, project)))}


def without_title(mem, con, project, *, exclude=()):
    """``(id, why it is not offered)`` of the records of ``_title_rows`` that have no short title, oldest
    first.  The reason is ``""`` for a record to offer, else as in ``without_part``."""
    rows = _title_rows(mem, con, project)
    held, reviewed = short_titles(con, rows), _held(con, TITLE_REVIEW_TABLE)
    for rid in sorted(rows, key=lambda rid: (rows[rid]["created"] or "", rid)):
        if rid in exclude or rid in held:
            continue
        outcome, skipped = _review_state(con, TITLE_REVIEW_TABLE, rid, record_basis(con, rid)) if reviewed else ("", 0)
        yield rid, (outcome if outcome in ("unclassified", "failed") else "skipped" if skipped >= MAX_SKIPS else "")


def select_without_title(mem, con, project, *, limit=None, include_reviewed=False, exclude=()) -> list:
    """The ids of ``without_title`` to offer; ``include_reviewed`` offers those already looked at too."""
    found = (rid for rid, why in without_title(mem, con, project, exclude=exclude) if include_reviewed or not why)
    return list(itertools.islice(found, limit))


def title_card(mem, con, rid) -> dict:
    """What the tidy worker sees of a record it only names, or files as one of every project: the text itself,
    without what `mem view` would mask, not its links and labels."""
    from view import masked, masked_title
    from work_intent import redact_secrets
    row = con.execute("SELECT type, headline, body FROM records WHERE id=?", (rid,)).fetchone()
    if row is None:
        return {}
    rtype, headline, body = row
    # `mem view` gives a text with nothing to mask as it is; redact_secrets takes out its control characters too.
    shown = {"type": masked(rtype)[0], "headline": masked_title(mem, headline, body or "")[0], "text": masked(body)[0]}
    shown = {name: redact_secrets(text) for name, text in shown.items()}
    return {"id": rid, **shown, "text": " ".join(shown["text"].split())[:TITLE_TEXT_CHARS],
            "basis": record_basis(con, rid)}


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------

def split_links(links) -> dict:
    out = {"related": [], "bare": [], "evidence": [], "batch": [], "route": [], "other": []}
    for item in _list(links):
        if not isinstance(item, str) or not item:
            continue
        if item.startswith(RELATED):
            out["related"].append(item[len(RELATED):])
        elif item.startswith(("evidence:", "approval:")):
            out["evidence"].append(item)
        elif item.startswith("tidy-batch:"):
            out["batch"].append(item)
        elif item.startswith(("route:", "rt-")):
            out["route"].append(item)
        elif ":" not in item and "/" not in item and " " not in item:
            out["bare"].append(item)
        else:
            out["other"].append(item)
    return out


# ---------------------------------------------------------------------------
# Fence (#2517's current-read fence, shared)
# ---------------------------------------------------------------------------

def _fence_rows(mem, con, project, *, allow_superseded=False) -> dict:
    case = duplicate_candidates.exclusion_case(mem, con, allow_superseded=allow_superseded)
    whose, named = _whose(mem, con, project)
    rows = {}
    for rid, tier, rtype, status, created, topics in con.execute(
            f"SELECT r.id, r.tier, r.type, r.status, r.created, r.topics FROM records r "
            f"WHERE {whose} AND ({case})=''", (*named, mem.today())):
        rows[rid] = {"tier": tier, "type": rtype, "status": status, "created": created, "topics": topics}
    return rows


def fence_ids(mem, con, project) -> set:
    """This project's records a current read may serve (active, working/durable, not pending,
    flagged, expired, disputed or in an unresolved sync conflict)."""
    return set(_fence_rows(mem, con, project))


def history_visible_ids(mem, con, project) -> set:
    """The same fence with a superseded row admitted (history lines)."""
    return set(_fence_rows(mem, con, project, allow_superseded=True))


def exclusion_reason(mem, con, rid, project) -> str:
    row = con.execute("SELECT scope, cwd_origin FROM records WHERE id=?", (rid,)).fetchone()
    if row is None:
        return "nonexistent"
    if row[0] == "global":
        return "global-protected"
    if row[1] not in mem.project_names(project, con):
        return "other-project"
    return _fence_reason(mem, con, rid)


def _fence_reason(mem, con, rid) -> str:
    case = duplicate_candidates.exclusion_case(mem, con)
    found = con.execute(f"SELECT ({case}) FROM records r WHERE r.id=?", (mem.today(), rid)).fetchone()
    return (found[0] or "") if found else "nonexistent"


_KEPT_OUT = {"superseded": "inactive", "pending": "pending-protected"}


def classify_problem(mem, con, rid, project) -> str:
    """Why ``rid`` may not be classified, else ''.  A record of every project never may: it gets no topic."""
    reason = exclusion_reason(mem, con, rid, project)
    if reason:
        return _KEPT_OUT.get(reason, reason)
    rtype, source = con.execute("SELECT type, source FROM records WHERE id=?", (rid,)).fetchone()
    if rtype in NOT_CLASSIFIED_TYPES:
        return f"{rtype}-excluded"
    if (rtype, source) == (PARTS_TYPE, PARTS_SOURCE):
        return "parts-list-excluded"
    return ""


def part_problem(mem, con, rid, project) -> str:
    """Why ``rid`` may not be filed under a part of ``project``, else ''.  A project files what it may classify.  Of
    the records of every project (``EVERY_PROJECT``, D-103) those that may have a short title are filed, a
    preference included: most of them are preferences."""
    if project != EVERY_PROJECT:
        return classify_problem(mem, con, rid, project)
    row = con.execute("SELECT scope, type, source FROM records WHERE id=?", (rid,)).fetchone()
    if row is None:
        return "nonexistent"
    scope, rtype, source = row
    if scope != "global":
        return "other-project"
    # What the record is comes first: every tidy asks this of the few it never files, and the fence costs more.
    if plain(rtype) in PROTECTED_TYPES:
        return "type-protected"
    if (rtype, source) == (PARTS_TYPE, PARTS_SOURCE):
        return "parts-list-excluded"
    reason = _fence_reason(mem, con, rid)
    return _KEPT_OUT.get(reason, reason)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def shared_items(mem, con, project, visible) -> dict:
    """``{item: [ids]}`` of every entity/artifact ref the visible records of ``project`` hold (one pass)."""
    holders: dict = defaultdict(list)
    for rid, entities, refs in con.execute("SELECT id, entities, artifact_refs FROM records WHERE scope='project' "
                                           f"AND {mem._NAMES_SQL} ORDER BY id", (mem._names_json(project, con),)):
        if rid not in visible:
            continue
        for item in dict.fromkeys([*mem._normalize_capsule_list(entities), *mem._normalize_capsule_list(refs)]):
            if not item.startswith("apid:") and _kind(item) not in UNSHARED_KINDS:
                holders[item].append(rid)
    return holders


def mechanical_candidates(mem, con, rid, project, *, visible=None, index=None) -> list:
    """``[(item, [ids])]``: entities/artifact refs of ``rid`` shared by 2..8 visible active records."""
    visible = fence_ids(mem, con, project) if visible is None else visible
    if index is not None:
        row = con.execute("SELECT entities, artifact_refs FROM records WHERE id=?", (rid,)).fetchone()
        if row is None:
            return []
        items = []
        for item in dict.fromkeys([*mem._normalize_capsule_list(row[0]), *mem._normalize_capsule_list(row[1])]):
            holders = index.get(item) or []
            if SHARED_MIN <= len(holders) <= SHARED_MAX and rid in holders:
                items.append((item, [h for h in holders if h != rid][:5]))
        items.sort(key=lambda pair: (len(pair[1]), pair[0]))
        return items[:5]
    row = con.execute("SELECT entities, artifact_refs FROM records WHERE id=?", (rid,)).fetchone()
    if row is None:
        return []
    items = []
    for column, raw in (("entities", row[0]), ("artifact_refs", row[1])):
        for item in mem._normalize_capsule_list(raw):
            if item.startswith("apid:") or _kind(item) in UNSHARED_KINDS:
                continue
            holders = [other for (other,) in con.execute(
                f"SELECT r.id FROM records r, json_each(r.{column}) j WHERE j.value=? AND r.scope='project' "
                f"AND r.{mem._NAMES_SQL} ORDER BY r.id", (item, mem._names_json(project, con))) if other in visible]
            holders = list(dict.fromkeys(holders))
            if SHARED_MIN <= len(holders) <= SHARED_MAX and rid in holders:
                items.append((item, [h for h in holders if h != rid][:5]))
    items.sort(key=lambda pair: (len(pair[1]), pair[0]))
    return items[:5]


def history(mem, con, rid, *, light=False) -> dict:
    """Replacement history of ``rid``; ``light`` skips the source-history files and the merge trail
    (worker cards need only what replaces what)."""
    row = con.execute("SELECT superseded_by FROM records WHERE id=?", (rid,)).fetchone()
    replaced_by = row[0] if row and row[0] and row[0] != rid else None
    replaces, frontier = [], [rid]
    for _depth in range(3):
        nxt = []
        for current in frontier:
            for (older,) in con.execute("SELECT id FROM records WHERE superseded_by=? AND id!=? ORDER BY updated",
                                        (current, current)):
                if older not in replaces:
                    replaces.append(older)
                    nxt.append(older)
        frontier = nxt
    sources, trail = 0, False
    if not light:
        try:
            sources = len(mem._source_history_entries(rid))
        except Exception:  # noqa: BLE001 - history files are a nicety here
            sources = 0
        try:
            trail = bool(mem.merge_trail(con, rid, project="", all_projects=True))
        except Exception:  # noqa: BLE001
            trail = False
    return {"replaces": replaces, "replaced_by": replaced_by, "source_history": sources, "merge_trail": trail}


def _type_rank(rtype) -> tuple:
    return (TYPE_ORDER.index(rtype), "") if rtype in TYPE_ORDER else (len(TYPE_ORDER), str(rtype))


def topic_group(mem, con, rows, project, *, inferred_ids=(), superseded_ids=()) -> dict:
    """Group the rows ``mem topics <t>`` already selected: current by type, past, other.

    ``rows``: ``(id, tier, scope, type, headline, status)`` in the order selected.  Active rows outside
    the current-read fence go to ``other``.  ``inferred_ids`` (fenced already) join their type group;
    ``superseded_ids`` are the superseded records holding the topic (counted as past).
    """
    visible = fence_ids(mem, con, project)
    current, other, past_rows = defaultdict(list), [], []
    chosen = set()
    for row in rows:
        rid, status = row[0], row[5]
        chosen.add(rid)
        if status != "active":
            past_rows.append(row)
        elif rid in visible:
            current[row[3]].append((tuple(row), False))
        else:
            other.append(tuple(row))
    for rid in inferred_ids:
        if rid in chosen:
            continue
        found = con.execute("SELECT id, tier, scope, type, headline, status FROM records WHERE id=?", (rid,)).fetchone()
        if found:
            current[found[3]].append((tuple(found), True))
    past = set(superseded_ids) | {row[0] for row in past_rows}
    for rid in [r[0] for group in current.values() for r, _ in group]:
        frontier = [rid]
        for _depth in range(3):
            older = [o for node in frontier for (o,) in con.execute(
                "SELECT id FROM records WHERE superseded_by=? AND id!=?", (node, node))]
            if not older:
                break
            past.update(older)
            frontier = older
    order = sorted(current, key=lambda t: (_type_rank(t)[0], -len(current[t]), str(t)))
    return {"current": [(t, current[t]) for t in order], "past_rows": past_rows, "past": len(past),
            "other": other, "multiple_active": {t: len(current[t]) for t in order if len(current[t]) > 1}}


def select_unclassified(mem, con, project, *, limit, order="oldest", created_since=None,
                        include_reviewed=False, exclude=()) -> list:
    """Ids of this project's visible active records with no subject topic and no valid inferred topic,
    not yet settled by review (``skipped`` fewer than ``MAX_SKIPS`` times), oldest first by default."""
    rows = _fence_rows(mem, con, project)
    classified = _topic_rows(con, names=mem.project_names(project, con))
    out = []
    keyed = sorted(rows.items(), key=lambda kv: (kv[1]["created"] or "", kv[0]), reverse=(order == "newest"))
    for rid, row in keyed:
        if len(out) >= limit:
            break
        if rid in exclude or row["type"] in NOT_CLASSIFIED_TYPES:
            continue
        if created_since and (row["created"] or "") < created_since:
            continue
        if subject_topics(row["topics"]):
            continue
        if rid in classified:
            continue
        if not include_reviewed:
            outcome, skipped = review_state(con, rid)
            if outcome in SETTLED_OUTCOMES or skipped >= MAX_SKIPS:
                continue
        if classify_problem(mem, con, rid, project):
            continue
        out.append(rid)
    return out


def _link_summary(mem, con, rid, visible, hist_visible) -> list:
    row = con.execute("SELECT links FROM records WHERE id=?", (rid,)).fetchone()
    parts = split_links(row[0] if row else "[]")
    out = []
    for target in dict.fromkeys(parts["related"] + parts["bare"]):
        if target == rid or (target not in visible and target not in hist_visible):
            continue
        found = con.execute("SELECT status, topics FROM records WHERE id=?", (target,)).fetchone()
        if not found:
            continue
        out.append({"id": target, "status": "current" if found[0] == "active" else "superseded",
                    "topics": subject_topics(found[1]),
                    "inferred": [t for t, _b in inferred_of(con, target)["topics"]]})
        if len(out) >= MAX_LINK_CARDS:
            break
    return out


def record_card(mem, con, rid, *, visible, hist_visible, parts=None) -> dict:
    """What the tidy worker sees of one record; ``parts``: ``part_names`` of its project's list."""
    row = con.execute("SELECT id, tier, type, created, headline, body, tags, entities, artifact_refs, source, "
                      "topics, links FROM records WHERE id=?", (rid,)).fetchone()
    if row is None:
        return {}
    (_id, tier, rtype, created, headline, body, tags, entities, refs, source, topics, links) = row
    hist = history(mem, con, rid, light=True)
    inferred = inferred_of(con, rid)
    card = {"id": rid, "tier": tier, "type": rtype, "created": created, "headline": headline or "",
            "excerpt": " ".join(str(body or "").split())[:400],
            "tags": mem._normalize_capsule_list(tags)[:8],
            "entities": [e for e in mem._normalize_capsule_list(entities) if _kind(e) != "maker-session"][:8],
            "artifact_refs": mem._normalize_capsule_list(refs)[:MAX_ARTIFACT_REFS],
            "source": str(source or "")[:120], "topics": subject_topics(topics),
            "basis": record_basis(con, rid),
            "history": {"replaces": [r for r in hist["replaces"] if r in hist_visible][:3],
                        "replaced_by": hist["replaced_by"] if hist["replaced_by"] in hist_visible else None},
            "links": _link_summary(mem, con, rid, visible, hist_visible),
            "evidence": len(split_links(links)["evidence"])}
    if inferred["topics"] or inferred["candidates"]:
        card["inferred"] = {"topics": [t for t, _b in inferred["topics"]],
                            "candidates": [c for c, _b in inferred["candidates"] if c in visible]}
    held = [part for part, _b in parts_of(con, rid, parts)]
    if held:
        card.setdefault("inferred", {"topics": [], "candidates": []})["parts"] = held
    return card


_NEAR_TEXT = "COALESCE(headline,'') || ' ' || SUBSTR(COALESCE(body,''), 1, 400)"


def _topic_places(mem, con, by_topic, ids) -> dict:
    """``{topic key: (place, -score)}``: how near a topic comes to one of ``ids``.

    ``place`` is the topic's best rank among the topics of any single record, so every record's nearest
    topic comes before any record's second.  The score is the words the record's title and excerpt share
    with the topic's name and its records' titles and excerpts, rare words counting more.  It only
    orders the list; the worker judges."""
    words = {key: set(mem._tokenize_query(" ".join([members[0][0], *(m[3] for m in members)]).casefold()))
             for key, members in by_topic.items()}
    held = Counter(word for found in words.values() for word in found)
    places: dict = {}
    for rid in dict.fromkeys(ids):
        row = con.execute(f"SELECT {_NEAR_TEXT} FROM records WHERE id=?", (rid,)).fetchone()
        if row is None:
            continue
        wanted = set(mem._tokenize_query(row[0].casefold()))
        scores = {key: sum(math.log(len(words) / held[word]) for word in wanted & found) / math.sqrt(len(found) or 1)
                  for key, found in words.items()}
        near = sorted((key for key, score in scores.items() if score > 0), key=lambda key: (-scores[key], key))
        for place, key in enumerate(near):
            places[key] = min(places.get(key, (place, 0)), (place, -scores[key]))
    return places


def topic_vocabulary(mem, con, project, limit=80, *, visible=None, ids=()) -> list:
    """The project's topic names for the tidy worker, at most ``limit`` entries and ``VOCABULARY_BYTES``.

    A name no record states, only an earlier tidy inferred, is a candidate name: its entry says
    ``inferred`` and shows one short title.  Once there are such names the list no longer holds every
    topic, so the topics nearest to ``ids`` (the records of the batch) come first, then the largest;
    a project without them keeps the plain order by count."""
    visible = fence_ids(mem, con, project) if visible is None else visible
    by_topic = defaultdict(list)
    rows = {}
    for rid, rtype, headline, topics, text in con.execute(
            f"SELECT id, type, headline, topics, {_NEAR_TEXT} FROM records WHERE scope='project' AND {mem._NAMES_SQL} "
            "ORDER BY updated DESC, id", (mem._names_json(project, con),)):
        if rid not in visible:
            continue
        rows[rid] = (rtype, headline, text)
        for topic in subject_topics(topics):
            by_topic[_value_key(KIND_TOPIC, topic)].append((topic, *rows[rid]))
    inferred = {}
    for topic, members in inferred_members(mem, con, project, visible=visible).items():
        key = _value_key(KIND_TOPIC, topic)
        if key not in by_topic:
            inside = set(members)
            inferred[key] = [(topic, *row) for rid, row in rows.items() if rid in inside]
    by_topic.update(inferred)
    places = _topic_places(mem, con, by_topic, ids) if inferred else {}
    last = (len(by_topic), 0)
    ranked = sorted(by_topic.items(), key=lambda kv: (places.get(kv[0], last), -len(kv[1]), kv[0]))[:limit]
    out, size = [], 2
    for key, members in ranked:
        entry = {"topic": members[0][0], "count": len(members)}
        if key in inferred:
            entry.update(inferred=True, samples=[str(members[0][2] or "")[:INFERRED_SAMPLE]])
        else:
            entry.update(types=dict(Counter(m[1] for m in members)), samples=[str(m[2] or "")[:120] for m in members[:2]])
        # Two bytes for the ", " between entries; a list without inferred names keeps its earlier count of one.
        size += len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) + (2 if inferred else 1)
        if size > VOCABULARY_BYTES:
            break
        out.append(entry)
    return out


def _common_rows(mem, con) -> dict:
    """The user's rules of every project a current read may serve: ``{id: (type, created, topics, text)}``."""
    case = duplicate_candidates.exclusion_case(mem, con)
    marks = ",".join("?" for _ in COMMON_TYPES)
    return {row[0]: row[1:] for row in con.execute(
        f"SELECT r.id, r.type, r.created, r.topics, r.tags, r.headline, r.body FROM records r WHERE "
        f"r.scope='global' AND r.tier='durable' AND r.type IN ({marks}) AND ({case})='' ORDER BY r.updated DESC, r.id",
        (*COMMON_TYPES, mem.today()))}


def common_exclusion(mem, con, rid) -> str:
    """Why ``rid`` is not a current rule of every project, else ''."""
    return "" if rid in _common_rows(mem, con) else "not-current-common-rule"


def common_rules(mem, con, lines, limit=COMMON_MAX) -> list:
    """Cards of the rules kept for every project that come nearest to what the user said (``lines``),
    so the tidy worker does not write one again and changes the one that no longer holds.

    Every line's nearest rule comes before any line's second. Nearness is the words both share, rare ones
    counting more, over the size of both; Hangul compares by pairs of syllables, since a particle changes
    a whole word."""
    import reach

    def words(text):
        return set(re.findall(r"\w{2,}", mem._cjk_shadow_text(str(text).casefold())))

    rows = _common_rows(mem, con)
    held = {rid: words(f"{row[4] or ''} {str(row[5] or '')[:400]}") for rid, row in rows.items()}
    seen = Counter(word for found in held.values() for word in found)
    weight = {word: math.log(1 + len(held) / count) for word, count in seen.items()}
    places: dict = {}
    for line in dict.fromkeys(" ".join(str(text).split()) for text in lines):
        wanted = words(line)
        near = {rid: sum(weight[word] for word in wanted & found) / math.sqrt(len(wanted) * len(found))
                for rid, found in held.items() if wanted & found}
        for place, rid in enumerate(sorted(near, key=lambda rid: -near[rid])[:limit]):
            places[rid] = min(places.get(rid, (place, 0)), (place, -near[rid]))
    out = []
    for rid in sorted(places, key=places.get)[:limit]:
        rtype, created, topics, tags, _headline, body = rows[rid]
        day = reach.said_key(mem, {"tags": _list(tags), "created": created})[0]  # this machine's day, not UTC's
        out.append({"id": rid, "type": rtype, "created": day[:10],
                    "excerpt": " ".join(str(body or "").split())[:400], "topics": routing_labels(topics)})
    return out


def mechanical_groups(mem, con, ids, project, *, visible=None) -> list:
    visible = fence_ids(mem, con, project) if visible is None else visible
    index = shared_items(mem, con, project, visible)
    groups = {}
    for rid in ids:
        for item, others in mechanical_candidates(mem, con, rid, project, visible=visible, index=index):
            entry = groups.setdefault(item, set())
            entry.add(rid)
            entry.update(others)
    out = [{"item_kind": "path" if "/" in item else "identifier", "ids": sorted(members)}
           for item, members in sorted(groups.items(), key=lambda kv: (len(kv[1]), kv[0]))]
    return out[:20]


def linked_context(mem, con, ids, project, limit=MAX_LINKED_CONTEXT, *, visible=None, hist_visible=None) -> list:
    """Short cards of records outside ``ids`` that ``ids`` link to (bare id, ``related:``) or that
    replace/are replaced by them; targets for ``related``/``candidates`` only."""
    visible = fence_ids(mem, con, project) if visible is None else visible
    hist_visible = history_visible_ids(mem, con, project) if hist_visible is None else hist_visible
    inside = set(ids)
    wanted = []
    for rid in ids:
        row = con.execute("SELECT links, superseded_by FROM records WHERE id=?", (rid,)).fetchone()
        if not row:
            continue
        parts = split_links(row[0])
        hist = history(mem, con, rid, light=True)
        for target in [*parts["related"], *parts["bare"], hist["replaced_by"], *hist["replaces"]]:
            if target and target not in inside and target not in wanted and (target in visible or target in hist_visible):
                wanted.append(target)
    out = []
    for target in wanted[:limit]:
        found = con.execute("SELECT id, status, type, headline, topics FROM records WHERE id=?", (target,)).fetchone()
        if found:
            out.append({"id": found[0], "status": "current" if found[1] == "active" else "superseded",
                        "type": found[2], "headline": found[3] or "", "topics": subject_topics(found[4]),
                        "inferred": [t for t, _b in inferred_of(con, target)["topics"]]})
    return out


# ---------------------------------------------------------------------------
# Report (integers only)
# ---------------------------------------------------------------------------

def _legacy(mem, con, project, split, recent):
    """``research/2026-12-17_memory-structure/inputs/measure-project.py`` for one project, unchanged."""
    cols = 'id,tier,type,created,updated,links,status,canonical_id,superseded_by,entities,tags,capsule_version,artifact_refs'
    conflict = (" and not exists (select 1 from sync_conflicts c where c.record_id=r.id and c.resolved_by is null)"
                if mem.has_sync_conflicts(con) else "")
    names = mem._names_json(project, con)
    condition = (f"r.scope='project' and r.{mem._NAMES_SQL} and r.tier in ('working','durable') and "
                 f"coalesce(r.injection_flag,0)=0 and coalesce(r.delivery_state,'ordinary') IN ('ordinary','consumed') "
                 f"and {mem._unexpired_sql('r')} and {mem.settled_preference_sql(con, 'r.id')}{conflict}")
    rows = {r[0]: dict(zip(cols.split(','), r)) for r in con.execute(
        'select ' + cols + ' from records r where ' + condition, (names, mem.today()))}
    topics = defaultdict(set)
    for rid, t in con.execute("select t.record_id,t.topic from record_topics t join records r on r.id=t.record_id "
                              f"where r.scope='project' and r.{mem._NAMES_SQL}", (names,)):
        if rid in rows:
            topics[rid].add(t)
    for k, r in rows.items():
        r['links'] = json.loads(r['links'] or '[]')
        r['entity'] = any(_kind(e) != "maker-session" for e in mem._normalize_capsule_list(r['entities']))
        r['artifact'] = bool(mem._normalize_capsule_list(r['artifact_refs']))
        r['classes'] = {t for t in topics[k] if not t.startswith(('unit:', 'field:', 'repo:'))}
    active = {k for k, r in rows.items() if r['status'] == 'active'}
    old = {k for k in active if rows[k]['created'] < split}
    hist = {k for k, r in rows.items() if r['status'] == 'superseded'}
    links, related, canon = set(), set(), set()
    edges = mem._browse_graph(list(rows.values()))['edges']
    for edge in edges:
        a, b = edge['a'], edge['b']
        if {a, b} <= active:
            links.update([a, b])
        if edge['t'] == 'canon':
            canon.update([a, b])
        related.update([a, b])
    all_topics = Counter(t for k in active for t in rows[k]['classes'])

    def pack(group):
        no_topic = {k for k in group if not topics[k]}
        no_class = {k for k in group if not rows[k]['classes']}
        not_shared = {k for k in group if not any(all_topics[t] > 1 for t in rows[k]['classes'])}
        return dict(
            count=len(group), durable=sum(rows[k]['tier'] == 'durable' for k in group),
            withTopics=len(group - no_topic), onlyRouting=len(no_class - no_topic),
            withOtherTopics=len(group - no_class), atLeastOneSharedOther=len(group - not_shared),
            withEntity=sum(rows[k]['entity'] for k in group), withArtifact=sum(rows[k]['artifact'] for k in group),
            withLinks=len(group & links), withHistoryOrLinks=len(group & related), withCanon=len(group & canon),
            noTopicOrActiveLink=len(no_topic - links), noNonRoutingTopicOrActiveLink=len(no_class - links),
            noNonRoutingTopicAndNoRelation=len(no_class - related),
            noSharedSubjectOrRelation=len(not_shared - related),
            hasTags=sum(bool(mem._normalize_capsule_list(rows[k]['tags'])) for k in group),
            hasTagsButNoTopic=sum(bool(mem._normalize_capsule_list(rows[k]['tags'])) for k in no_topic),
            noTopicAndNoRelation=len(no_topic - related),
            noTopicAndNoRelationWithMetadata=sum(bool(mem._normalize_capsule_list(rows[k]['tags'])) or rows[k]['entity']
                                                 or rows[k]['artifact'] for k in no_topic - related),
            numTypes=len(set(rows[k]['type'] for k in group)),
            version=dict(Counter(rows[k]['capsule_version'] for k in group)))

    return rows, active, old, edges, dict(
        asof=mem.today(), projectActive=pack(active), preDec10Active=pack(old),
        preDec10DurableActive=pack({k for k in old if rows[k]['tier'] == 'durable'}),
        sinceDec10Active=pack(active - old),
        sinceDec15Active=pack({k for k in active if rows[k]["created"] >= recent}),
        historyCount=len(hist), historicalCreatedPre=sum(rows[k]['created'] < split for k in hist),
        historicalUpdatedSince=sum(rows[k]['created'] < split and rows[k]['updated'] >= split for k in hist),
        activeEdges=dict(Counter(e['t'] for e in edges if {e['a'], e['b']} <= active)),
        distinctNonRoutingTopics=len(all_topics), sharedNonRoutingTopics=sum(n > 1 for n in all_topics.values()))


def report(mem, con, project, *, split="2026-12-10", recent="2026-12-15") -> dict:
    """``{"legacy": …, "structure": …}`` — counts and key names only (no ids, titles, bodies or topic names)."""
    rows, active, old, edges, legacy = _legacy(mem, con, project, split, recent)
    visible = fence_ids(mem, con, project)
    authored = {}
    names = mem.project_names(project, con)
    for rid, topics in con.execute(f"SELECT id, topics FROM records WHERE scope='project' AND {mem._NAMES_SQL}",
                                   (json.dumps(names),)):
        authored[rid] = [_value_key(KIND_TOPIC, t) for t in subject_topics(topics)]
    topic_answers = _topic_rows(con, names=names)
    inferred_topics = {rid: {row.key for row in answer} for rid, answer in topic_answers.items() if rid in visible}
    reported_batches = {(None, entry["batch"]) for entry in batches(con, names)}
    reported_batches.update((row.replica, row.batch) for rid in inferred_topics for row in topic_answers[rid])
    inferred_candidates = set()
    if tables_exist(con):
        for (rid,) in con.execute(f"SELECT DISTINCT record_id FROM {INFERRED_TABLE} WHERE kind=? "
                                  f"AND project_key IN ({_marks(names)})", (KIND_CANDIDATE, *names)):
            if rid in visible and inferred_of(con, rid)["candidates"]:
                inferred_candidates.add(rid)
    canon, explicit = set(), set()
    for edge in edges:
        if edge['t'] == 'canon':
            canon.update([edge['a'], edge['b']])
        else:
            explicit.update([edge['a'], edge['b']])
    for rid in active:
        parts = split_links(rows[rid]['links'])
        if any(t in rows for t in parts['related'] + parts['bare']):
            explicit.add(rid)
    index = shared_items(mem, con, project, visible)
    mechanical = {rid for rid in active if mechanical_candidates(mem, con, rid, project, visible=visible, index=index)}
    preferences = sum(1 for rid in active if rows[rid]['type'] == 'preference')
    lists = {rid for (rid,) in con.execute("SELECT id FROM records WHERE type=? AND source=?", (PARTS_TYPE, PARTS_SOURCE))}
    by_part = part_members(mem, con, project, visible=visible)
    with_part = set().union(*by_part.values())
    with_title = set(short_titles(con, visible))
    review = {}
    for rid in active:
        review[rid] = review_state(con, rid)

    def cohort(group):
        group = set(group)
        with_authored = {k for k in group if authored.get(k)}
        with_inferred = {k for k in group if inferred_topics.get(k)}
        subject = with_authored | with_inferred
        # Unclassified = what the structure command would offer: no subject topic, authored or inferred
        # (history, links and candidates do not classify a record).
        unclassified = {k for k in group if k not in subject and rows[k]['type'] not in NOT_CLASSIFIED_TYPES} - lists
        reviewed = {k for k in unclassified if review[k][0] in ("unclassified", "rejected", "classified")}
        failed = {k for k in unclassified if review[k][0] == "failed"}
        skipped = {k for k in unclassified - reviewed - failed if review[k][1]}
        return dict(
            count=len(group), withSubjectTopic=len(subject), withAuthoredSubjectTopic=len(with_authored),
            withInferredTopicOnly=len(with_inferred - with_authored),
            withVerifiedHistory=len(group & canon), withExplicitLink=len(group & explicit),
            withCandidateOnly=len({k for k in group & (mechanical | inferred_candidates)
                                   if k not in subject and k not in canon and k not in explicit}),
            unclassifiedReviewed=len(reviewed), unclassifiedFailed=len(failed), unclassifiedSkipped=len(skipped),
            unclassifiedUnreviewed=len(unclassified - reviewed - failed - skipped),
            preferencesExcluded=sum(1 for k in group if rows[k]['type'] == 'preference'),
            withPart=len(group & with_part), withShortTitle=len(group & with_title))

    groups = defaultdict(set)
    for rid in active:
        for key in set(authored.get(rid, ())) | inferred_topics.get(rid, set()):
            groups[key].add(rid)
    with_past = 0
    for key, members in groups.items():
        if any(con.execute("SELECT 1 FROM records WHERE superseded_by=? LIMIT 1", (m,)).fetchone() for m in members):
            with_past += 1
    structure = dict(
        projectActive=cohort(active), preDec10Active=cohort(old), sinceDec10Active=cohort(active - old),
        sinceDecRecentActive=cohort({k for k in active if rows[k]['created'] >= recent}),
        inferredBatches=len(reported_batches), preferencesExcluded=preferences,
        subjectTopicGroups=len(groups), groupsWithTwoPlus=sum(len(m) > 1 for m in groups.values()),
        groupsMultiType=sum(len({rows[k]['type'] for k in m}) > 1 for m in groups.values()),
        groupsWithPast=with_past, parts=len(by_part), largestPart=max(map(len, by_part.values()), default=0),
        withoutPart=dict(Counter(why or "toOffer" for _rid, why in without_part(mem, con, project))),
        withoutShortTitle=dict(Counter(why or "toOffer" for _rid, why in without_title(mem, con, project))))
    return {"legacy": legacy, "structure": structure}


# ---------------------------------------------------------------------------
# Reading notes and related records (D-94)
# ---------------------------------------------------------------------------

def _chunks(ids):
    ids = list(ids)
    for start in range(0, len(ids), _ID_CHUNK):
        yield ids[start:start + _ID_CHUNK]


def fenced(mem, con, project, ids, *, allow_superseded=False) -> set:
    """The ``ids`` that pass this project's structure fence, read by id (never a project scan).

    ``allow_superseded`` admits a superseded row (history lines), as in ``history_visible_ids``."""
    ids = [rid for rid in dict.fromkeys(ids) if isinstance(rid, str) and rid]
    if not ids or not project:
        return set()
    case = duplicate_candidates.exclusion_case(mem, con, allow_superseded=allow_superseded)
    out = set()
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        out.update(rid for (rid,) in con.execute(
            f"SELECT r.id FROM records r WHERE r.id IN ({marks}) AND r.scope='project' "
            f"AND r.{mem._NAMES_SQL} AND ({case})=''", (*chunk, mem._names_json(project, con), mem.today())))
    return out


def topic_key(name) -> str:
    """The one key topics are compared by (authored, inferred and the relation file): whitespace
    folded and casefolded, as the inferred table stores ``value_key``."""
    return _value_key(KIND_TOPIC, name) if isinstance(name, str) else ""


def display_topic(name) -> str:
    """A topic name as a note shows it: control characters blanked, whitespace folded, never cut.
    A name longer than ``TOPIC_DISPLAY_MAX`` is not shown at all (``""``)."""
    if not isinstance(name, str):
        return ""
    text = " ".join(_CONTROL_RE.sub(" ", name).split())
    return text if 0 < len(text) <= TOPIC_DISPLAY_MAX else ""


def _note_topics(con, rid, names) -> list:
    """``[(key, display)]`` of the valid inferred topics of ``rid`` written for one of ``names``, first
    recorded first, omitting authored topics and names that cannot be shown."""
    rows = _valid_rows(con, rid, KIND_TOPIC, names=names)
    if not rows:
        return []
    # Adding an authored topic later leaves the classification fingerprint intact.
    record = con.execute("SELECT topics FROM records WHERE id=?", (rid,)).fetchone()
    if record is None:
        return []
    seen = {topic_key(name) for name in subject_topics(record[0])}
    out = []
    for _kind, value, _key, _batch in rows:
        key, shown = topic_key(value), display_topic(value)
        if not key or not shown or key in seen:
            continue
        seen.add(key)
        out.append((key, shown))
    return out


def notes(mem, con, project, ids, *, history=True) -> dict:
    """``{id: {"topics": [(key, display)], "replaces": (n, word)}}`` for the ``ids`` inside this
    project's structure fence (an id outside gets no entry).

    ``replaces`` counts the superseded records that name the id as their direct successor, when
    both ends pass the fence (the earlier one as history); ``word`` is their shared type when it is
    one of ``HISTORY_TYPE_WORDS``, else ``record``."""
    ids = [rid for rid in dict.fromkeys(ids) if isinstance(rid, str) and rid]
    passed = fenced(mem, con, project, ids)
    inside = [rid for rid in ids if rid in passed]
    names = mem.project_names(project, con) if inside else []
    out = {rid: {"topics": _note_topics(con, rid, names), "replaces": (0, "")} for rid in inside}
    if history and inside:
        case = duplicate_candidates.exclusion_case(mem, con, allow_superseded=True)
        marks = ",".join("?" * len(inside))
        earlier = defaultdict(list)
        for newer, rtype in con.execute(
                f"SELECT r.superseded_by, r.type FROM records r WHERE r.superseded_by IN ({marks}) "
                f"AND r.id NOT IN ({marks}) AND r.status='superseded' AND r.scope='project' "
                f"AND r.{mem._NAMES_SQL} AND ({case})=''", (*inside, *inside, json.dumps(names), mem.today())):
            earlier[newer].append(rtype)
        for rid, types in earlier.items():
            word = types[0] if len(set(types)) == 1 and types[0] in HISTORY_TYPE_WORDS else "record"
            out[rid]["replaces"] = (len(types), word)
    return out


def shared_topics(notes_by_id, ids, limit=NOTE_TOPICS) -> list:
    """``[(display, count)]``: topics two or more of ``ids`` share, most shared first, then the
    first line that holds one, then the key; at most ``limit``."""
    counts, first, shown = Counter(), {}, {}
    for position, rid in enumerate(dict.fromkeys(ids)):
        for key, display in (notes_by_id.get(rid) or {}).get("topics", ()):
            counts[key] += 1
            if key not in first:
                first[key], shown[key] = position, display
    keys = sorted((k for k, n in counts.items() if n >= 2), key=lambda k: (-counts[k], first[k], k))
    return [(shown[k], counts[k]) for k in keys[:max(0, limit)]]


def short_handle(rid) -> str:
    """``…_<six hex>`` from the end of an id (a hash, never body words), else ``""``."""
    found = _HANDLE_RE.search(rid) if isinstance(rid, str) else None
    return "…_" + found.group(1) if found else ""


def _plain(value) -> str:
    text = " ".join(_CONTROL_RE.sub(" ", str(value or "")).split())
    return text[:-1].rstrip() if text.endswith("…") else text


def authored_title(mem, headline, body) -> str:
    """The headline when someone wrote it, else ``""``.

    A headline that is empty, equal to the one a write derives from the body, or a piece of the
    body (a cut first line, a restored older headline) counts as taken from the body and is not
    shown."""
    head = _plain(headline)
    if not head:
        return ""
    if head == _plain(mem._default_headline(body or "")) or head in _plain(body):
        return ""
    return _CONTROL_RE.sub(" ", str(headline)).strip()[:80]


def related(mem, con, project, seeds, *, exclude=(), tier=None, limit=RELATED_LIMIT) -> dict:
    """Active current-project records sharing an inferred topic with the fenced ``seeds``.

    Returns ``{"rows": [{"tier", "scope", "type", "handle", "topic", "title"}], "more": n,
    "saturated": bool}``.  Topics: the seeds' valid inferred topics, seed order, at most
    ``RELATED_TOPICS``.  Per topic, inspect the newest ``RELATED_SCAN`` active records of this project
    with an inferred row and the same window for authored rows. A full window sets ``saturated``.
    Membership follows the effective inferred topics or the authored topics. ``exclude`` and the seeds
    are left out, and the rest must pass the fence (and ``tier``). The first ``limit`` members with a
    short handle become rows; the others count in ``more``. A row's title: the chosen answer of an answered
    decision, else the authored title, else the short title (read for the rows alone), else ``""``."""
    empty = {"rows": [], "more": 0, "saturated": False}
    seeds = [rid for rid in dict.fromkeys(seeds) if isinstance(rid, str) and rid]
    if not project or not seeds:
        return empty
    passed, names = fenced(mem, con, project, seeds), mem.project_names(project, con)
    keys, shown = [], {}
    for rid in seeds:
        if rid not in passed:
            continue
        for key, display in _note_topics(con, rid, names):
            if key not in shown and len(keys) < RELATED_TOPICS:
                keys.append(key)
                shown[key] = display
    if not keys:
        return empty
    originals = defaultdict(set)
    for chunk in _chunks([rid for rid in seeds if rid in passed]):
        marks = ",".join("?" * len(chunk))
        for (topics,) in con.execute(f"SELECT topics FROM records WHERE id IN ({marks})", chunk):
            for raw in subject_topics(topics):
                if topic_key(raw) in shown:
                    originals[topic_key(raw)].add(raw.casefold())
            for item in mem._normalize_capsule_list(topics):
                if topic_key(item) in shown:
                    originals[topic_key(item)].add(item.casefold())
    tables = _held(con, INFERRED_TABLE, FILING_TABLE)
    topic_lookup = " UNION ALL ".join(
        f"SELECT record_id FROM {table} WHERE kind=? AND project_key IN ({_marks(names)}) AND value_key=?" for table in tables)
    found = defaultdict(list)   # id -> [(topic index, how)]
    inferred_candidates = set()
    saturated = False
    for index, key in enumerate(keys):
        topic_params = (KIND_TOPIC, *names, key) * len(tables)
        inferred_rows = con.execute(
            f"SELECT DISTINCT r.id, r.updated FROM ({topic_lookup}) t JOIN records r ON r.id=t.record_id "
            f"WHERE r.status='active' AND r.scope='project' AND r.{mem._NAMES_SQL} ORDER BY r.updated DESC, r.id LIMIT ?",
            (*topic_params, json.dumps(names), RELATED_SCAN)).fetchall()
        spellings = sorted({key, *originals.get(key, ())})
        marks = ",".join("?" * len(spellings))
        authored_rows = con.execute(
            f"SELECT DISTINCT rt.record_id, r.updated FROM record_topics rt JOIN records r ON r.id=rt.record_id "
            f"WHERE rt.topic IN ({marks}) AND r.status='active' AND r.scope='project' AND r.{mem._NAMES_SQL} "
            "ORDER BY r.updated DESC, rt.record_id LIMIT ?", (*spellings, json.dumps(names), RELATED_SCAN)).fetchall()
        if len(inferred_rows) >= RELATED_SCAN or len(authored_rows) >= RELATED_SCAN:
            saturated = True
        for rid, _updated in inferred_rows:
            inferred_candidates.add(rid)
            found[rid].append((index, "inferred"))
        for rid, _updated in authored_rows:
            found[rid].append((index, "authored"))
    left_out = set(exclude) | set(seeds)
    wanted = [rid for rid in found if rid not in left_out]
    passed_members = fenced(mem, con, project, wanted)
    topic_answers = _topic_rows(con, inferred_candidates & passed_members, names=names)
    members = []
    for chunk in _chunks([rid for rid in wanted if rid in passed_members]):
        marks = ",".join("?" * len(chunk))
        for (rid, rtier, rscope, rtype, headline, body, updated, topics) in con.execute(
                "SELECT id, tier, scope, type, headline, body, updated, topics "
                f"FROM records WHERE id IN ({marks})", chunk):
            if tier and rtier != tier:
                continue
            inferred_keys = {row.key for row in topic_answers.get(rid, ())}
            authored_keys = {topic_key(t) for t in subject_topics(topics)}
            places = [index for index, how in found[rid]
                      if keys[index] in (inferred_keys if how == "inferred" else authored_keys)]
            if not places:
                continue
            index = min(places)
            members.append({"id": rid, "index": index, "updated": updated or "", "tier": rtier, "scope": rscope,
                            "type": rtype, "handle": short_handle(rid), "topic": shown[keys[index]],
                            "headline": headline, "body": body})
    members.sort(key=lambda m: m["id"])
    members.sort(key=lambda m: m["updated"], reverse=True)
    members.sort(key=lambda m: m["index"])
    rows = [member for member in members if member["handle"]][:limit]
    for row in rows:
        row["title"] = (mem._decision_line(row["body"], question_chars=40)
                        or authored_title(mem, row["headline"], row["body"]))
    untitled = [row["id"] for row in rows if not row["title"]]
    short = short_titles(con, untitled) if untitled else {}
    for row in rows:
        if row["id"] in short:
            row["title"] = f"{short[row['id']][0]} (inferred title)"
    return {"rows": [{k: row[k] for k in ("tier", "scope", "type", "handle", "topic", "title")} for row in rows],
            "more": len(members) - len(rows), "saturated": saturated}


# ---------------------------------------------------------------------------
# Relation file for a viewing app (D-95)
# ---------------------------------------------------------------------------

def graph(mem, con, project, *, rng=None) -> tuple:
    """``(doc, private)``: this project's relations with file-local numbers only.

    Records: the current ones (structure fence) and the past ones their replacement chains reach
    (history fence at both ends).  Edges: confirmed replacement (older → newer), explicit links
    (``related:``/bare id, both ends included, confirmed), inferred candidates (valid rows, both ends
    current, left out when an explicit link joins the pair), topic membership of current records
    (authored confirmed, inferred inferred; one topic per key).  Numbers are a fresh random
    permutation (``secrets.SystemRandom`` unless ``rng`` is given); lists follow the numbers.
    ``private`` maps the real ids and topic keys to their numbers and never leaves the process."""
    rng = rng or secrets.SystemRandom()
    active = fence_ids(mem, con, project)
    hist = history_visible_ids(mem, con, project)
    older_of, names = defaultdict(list), mem.project_names(project, con)
    for rid, newer in con.execute("SELECT id, superseded_by FROM records WHERE status='superseded' "
                                  f"AND scope='project' AND {mem._NAMES_SQL}", (json.dumps(names),)):
        if rid in hist and newer and newer != rid:
            older_of[newer].append(rid)
    included, frontier = set(active), list(active)
    replaced = set()
    while frontier:
        nxt = []
        for newer in frontier:
            for older in older_of.get(newer, ()):
                replaced.add((older, newer))
                if older not in included:
                    included.add(older)
                    nxt.append(older)
        frontier = nxt
    edges = {(old, new, "replaced_by", "confirmed") for old, new in replaced}
    explicit = set()
    authored = defaultdict(set)
    for chunk in _chunks(sorted(included)):
        marks = ",".join("?" * len(chunk))
        for rid, links, topics in con.execute(f"SELECT id, links, topics FROM records WHERE id IN ({marks})", chunk):
            parts = split_links(links)
            for target in dict.fromkeys(parts["related"] + parts["bare"]):
                if target != rid and target in included:
                    edges.add((rid, target, "related", "confirmed"))
                    explicit.add(frozenset((rid, target)))
            if rid in active:
                for name in subject_topics(topics):
                    key = topic_key(name)
                    if key:
                        authored[rid].add(key)
    members = defaultdict(set)
    for rid, keys in authored.items():
        for key in keys:
            members[key].add((rid, "confirmed"))
    for name, ids in inferred_members(mem, con, project, visible=active).items():
        key = topic_key(name)
        for rid in ids:
            if key and key not in authored.get(rid, ()):
                members[key].add((rid, "inferred"))
    if tables_exist(con):
        basis_cache = {}

        def basis(rid):
            if rid not in basis_cache:
                basis_cache[rid] = record_basis(con, rid)
            return basis_cache[rid]

        seen_pairs = set()
        for rid, target, row_basis, target_basis in con.execute(
                f"SELECT record_id, value, basis, target_basis FROM {INFERRED_TABLE} WHERE kind=? "
                f"AND project_key IN ({_marks(names)}) ORDER BY created, batch, record_id, value", (KIND_CANDIDATE, *names)):
            pair = frozenset((rid, target))
            if (rid == target or rid not in active or target not in active or pair in explicit
                    or pair in seen_pairs or basis(rid) != row_basis or basis(target) != target_basis):
                continue
            seen_pairs.add(pair)
            edges.add((rid, target, "related", "inferred"))
    order = sorted(included)
    rng.shuffle(order)
    rnum = {rid: f"R{index}" for index, rid in enumerate(order, 1)}
    keys = sorted(members)
    rng.shuffle(keys)
    tnum = {key: f"T{index}" for index, key in enumerate(keys, 1)}
    for key, held in members.items():
        for rid, basis_word in held:
            edges.add((rid, key, "topic", basis_word))
    out_edges = []
    for source, target, kind, basis_word in edges:
        out_edges.append({"source": rnum[source], "target": tnum[target] if kind == "topic" else rnum[target],
                          "kind": kind, "basis": basis_word})
    out_edges.sort(key=lambda e: (GRAPH_KINDS.index(e["kind"]), int(e["source"][1:]), e["target"][0],
                                  int(e["target"][1:]), e["basis"]))
    doc = {"version": GRAPH_VERSION,
           "topics": [{"id": f"T{index}"} for index in range(1, len(keys) + 1)],
           "records": [{"id": f"R{index}", "state": "active" if rid in active else "superseded"}
                       for index, rid in enumerate(order, 1)],
           "edges": out_edges}
    return doc, {"records": rnum, "topics": tnum}


def graph_problems(doc) -> list:
    """What makes ``doc`` other than the version-1 relation file (empty when it is one)."""
    if not isinstance(doc, dict) or set(doc) != {"version", "topics", "records", "edges"}:
        return ["top-level keys"]
    problems = []
    if type(doc["version"]) is not int or doc["version"] != GRAPH_VERSION:
        problems.append("version")
    known = {}
    states = {}
    for name, pattern, fields in (("topics", _GRAPH_TOPIC_RE, {"id"}), ("records", _GRAPH_RECORD_RE, {"id", "state"})):
        items = doc[name]
        if not isinstance(items, list):
            problems.append(f"{name} not a list")
            known[name] = set()
            continue
        numbers = []
        for item in items:
            if (not isinstance(item, dict) or set(item) != fields or not isinstance(item.get("id"), str)
                    or not pattern.match(item["id"])):
                problems.append(f"{name} item")
                continue
            if name == "records":
                if item["state"] not in GRAPH_STATES:
                    problems.append("record state")
                states[item["id"]] = item["state"]
            numbers.append(int(item["id"][1:]))
        if numbers != list(range(1, len(numbers) + 1)):
            problems.append(f"{name} numbering")
        known[name] = {item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)}
    edges = doc["edges"]
    if not isinstance(edges, list):
        return problems + ["edges not a list"]
    seen = set()
    for edge in edges:
        if (not isinstance(edge, dict) or set(edge) != {"source", "target", "kind", "basis"}
                or not all(isinstance(value, str) for value in edge.values())):
            problems.append("edge item")
            continue
        if edge["kind"] not in GRAPH_KINDS or edge["basis"] not in GRAPH_BASES:
            problems.append("edge vocabulary")
            continue
        if edge["source"] not in known.get("records", ()):
            problems.append("edge source")
        targets = known.get("topics", ()) if edge["kind"] == "topic" else known.get("records", ())
        if edge["target"] not in targets:
            problems.append("edge target")
        if edge["kind"] != "topic" and edge["source"] == edge["target"]:
            problems.append("edge loop")
        if edge["kind"] == "replaced_by" and (edge["basis"] != "confirmed" or states.get(edge["source"]) != "superseded"):
            problems.append("replacement edge")
        if edge["kind"] == "topic" and states.get(edge["source"]) != "active":
            problems.append("topic edge on a past record")
        key = (edge["source"], edge["target"], edge["kind"], edge["basis"])
        if key in seen:
            problems.append("edge duplicate")
        seen.add(key)
    return problems


def _write_new(path, data, flags):
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise


def write_new_private(path, data: bytes) -> Path:
    """Write ``data`` to a new 0600 file at ``path``; an existing path (file, link or folder) is never
    replaced and a failed write leaves no partial file.  Written to a private temp file first and
    linked into place; where the file system has no hard links, ``path`` is created exclusively and
    removed again when its write fails."""
    path = Path(path).expanduser()
    if os.path.lexists(path):
        raise FileExistsError(errno.EEXIST, "already exists", str(path))
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except FileExistsError:  # a file stands where the folder should be: not "the target exists"
        raise NotADirectoryError(errno.ENOTDIR, "the parent is not a folder", str(path.parent)) from None
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        _write_new(tmp, data, flags)
        try:
            os.link(tmp, path, follow_symlinks=False)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINK:
                raise
            try:
                _write_new(path, data, flags)
            except FileExistsError:
                raise
            except BaseException:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                raise
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return path
