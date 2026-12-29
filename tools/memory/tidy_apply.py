#!/usr/bin/env python3
"""Closed apply for the session-tidy worker: ``mem tidy-apply`` and ``mem tidy-undo``.

The tidy worker only proposes ``actions_v1.json``; this module is the one writer.
It never deletes: the closed set is ``add`` · ``supersede`` · ``reinforce`` · ``classify``
and anything else is skipped with a reason.  It calls the existing public functions of
``mem`` (``write_record`` / ``supersede`` / ``reinforce`` / ``activate``) one after
another under one global lock, writing each step into the batch's undo journal
*before* it acts.

    mem tidy-apply <actions.json> [--input <input_v1.json>] [--cwd DIR]
    mem tidy-undo  <batch-id> [--classification-only]

``tidy-apply`` prints one last line (summary + how to undo) and writes the machine
result to ``<state>/session-tidy/runs/<batch>/result.json`` next to ``undo.json``.

actions_v1.json::

    {"schema_version": 1, "batch_id": "...", "input_digest": "<sha256 of input file>",
     "actions": [
       {"kind": "add", "type": "lesson", "tier": "durable", "body": "...",
        "source_key": "...", "new_ref": "r1", "evidence": "...",
        "topics": ["memory-structure"], "related": ["<id>"], "candidates": ["<id>"],
        "artifact_refs": ["plans/x/plan.md"], "short_title": "<one plain line>"},
       {"kind": "supersede", "old_id": "<id>", "body": "..." | "new_ref": "r1", "topics": [...]},
       {"kind": "reinforce", "target_id": "<id>"},
       {"kind": "classify", "record_id": "<id>", "topics": ["..."], "candidates": ["<id>"],
        "parts": ["<name on the project's list>"], "short_title": "<one plain line>"}],
     "unclassified": [{"record_id": "<id>", "reason": "..."}],
     "conflicts": [{"ids": ["<a>", "<b>"], "note": "..."}]}

Structure (memory-system D-89/D-90): ``topics`` and ``candidates`` the worker gives are its
inferred classification and go to the local ``structure_inferred`` table under this batch, never
into the record row; ``related`` (records the conversation itself connects) becomes ``related:<id>``
links.  ``parts`` (at most two, names on the project's own list of parts; any other name is dropped)
go to ``structure_part`` the same way; with the input's ``"fill": "parts"`` a classify gives nothing else.
A record of every project gets one, from the user's list for them, only when the runner's input is such a batch
for those records (``"project_key": "global"``, D-103) or a conversation's that names the record in
``common_unfiled`` (D-104); no batch gives it a topic.
A user-requested ``personal-example`` add instead requires a cited typed user request,
a headline and authored ``field:``/``unit:`` topics. It stays project-scoped unless a
separately cited user scope request is given for global. The model judges meaning; apply
checks its source and keeps the ordinary batch budget and undo.

``short_title`` (D-99) is the line a person reads in a list, at most ``structure.MAX_TITLE`` characters; a
longer one is dropped, not cut.  It goes to ``structure_title``, bound to the record's text like the rest, and
the headline stays as written.  With ``"fill": "titles"`` a classify gives it alone, on any record of this
project tidy may touch, a preference included.  On a supersede by ``new_ref`` it is the new record's, whose
``add`` takes it when it gives none.  A record of every project gets one the same way (D-101), when this batch
writes it or when the runner's input is a batch of short titles for those records (``"project_key": "global"``).
A supersede carries the old record's authored topics (routing labels first), artifact refs
and explicit links.  ``classify`` adds inferred rows only (a ``related`` there counts as a
candidate).  Duplicate signals are never consolidated automatically: a ``duplicate_group`` action
and a representative whose text equals a member's are ``duplicate-consolidation-retired``; a
correction superseding several members through one ``new_ref`` needs members of exactly the same
text and writes one representative per routing-label set.  The input's ``mode`` (``structure``:
classify only, choices untouched) comes from the runner.

A rule for every project (memory-system D-89): ``"scope": "global"`` on an add, or on a supersede of
an id in the input's ``common_rules``, is kept only for a durable ``preference`` the user said directly,
in words that stand in a line surely their own (the input's ``own`` offsets), and whose text comes from
that line: at least a quarter of its words stand there and none stands only in a text that may be someone
else's (``_from_line``).  Such a rule changes only by its id, and keeps the labels that say whom it
reaches.  Anything short of that is written for this project as before, with the reason in
``common_declined``; nothing is lost and no rule of every project changes.  Its undo is the same undo.
``"search_only": "done"`` on the record of a finished matter becomes the tag ``reach:search-only:done``:
found when searched, not shown by itself.

A list the user chose from (memory-system D-89, D-97) is the other way a rule reaches every project::

    {"schema_version": 1, "mode": "user-list", "batch_id": "...",
     "answer": {"question": "<id of the question>", "date": "YYYY-MM-DD"},
     "actions": [
       {"kind": "add", "body": "<the text the user saw>", "origin": "direct" | "observed", "said": "<ISO time>",
        "topics": ["audience:main"], "search_only": "<reason>", "short_title": "<one plain line>"},
       {"kind": "reach", "record_id": "<id>", "basis": "<structure.record_basis when listed>",
        "topics": ["field:lab"], "type": "preference", "search_only": "<reason>"},
       {"kind": "place", "record_id": "<id>", "basis": "<structure.record_basis when listed>",
        "old_place": "<path as the record writes it>", "new_place": "<path>"}]}

``add`` writes one shared preference whose ground is that answer, said when the user first said it.  ``reach``
changes only where a kept record, of any project, reaches: labels it gains, the search-only tag, or a lesson turned
into a preference (a lesson never reaches a worker).  ``place`` rewrites one path a kept record names, where the
report or folder it points at moved: the path alone, in its text, title and ``artifact_refs`` (and the words drawn
from them), only while every mention of it stands as a whole path.  Only the user's own session applies such a
list, without an input file; the runner always gives the tidy worker's actions an input and their own mode, so that
worker cannot.  The same undo takes back what the batch wrote and leaves what someone wrote since: a mark comes off
a record that changed, a rule or a text that changed stays.

Order of work: the user's own choices (``input.user_choices`` plus the waiting
folder ``decisions/pending``) first, each as one ``decision`` record unless its
source exists; then the model's actions, which share what is left of the ten new
records per batch.  A batch of choices alone may exceed ten: all are written and
the summary says so.  Undo of a new record takes it out of use by superseding it
with one ``tidy-undo`` marker record (the existing public functions cannot make a
record inactive without a successor); undo of a supersede does that and then
``activate``s the old record; undo of a reinforce restores strength and
last-access.  If anything touched the records after the batch, undo refuses and
says which.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Optional

HERE = Path(__file__).resolve().parent
UTILITIES = HERE.parents[1] / "utilities"
if str(UTILITIES) not in sys.path:
    sys.path.insert(0, str(UTILITIES))

import session_tidy as st  # noqa: E402
import tidy_decisions as td  # noqa: E402

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import structure  # noqa: E402
from mem_base import _KO_PARTICLES  # noqa: E402

SCHEMA = 1
ACTOR = td.DECISION_ACTOR
EDIT_LISTS = ("tags", "topics", "links", "entities", "artifact_refs")
EDIT_COLUMNS = ("tier", "scope", "type", "source", "cwd_origin", "updated", "body", "headline", *EDIT_LISTS)
MAX_NEW = 10
MAX_GROUPS = 5
MODEL_BODY_MAX = 1500
SOURCE_MAX = 200
ALLOWED_KINDS = ("add", "supersede", "reinforce", "classify")
MAX_CLASSIFY = 40
# What a dropped value was, never the value.
VALUE_KINDS = {"topics": "topic", "candidates": "id", "parts": "part", "short_title": "title"}
CAPSULE_TOPICS_MAX = 24
FORBIDDEN_KINDS = ("delete", "prune", "merge", "graduate", "reattribute", "restore", "activate", "force")
FORBIDDEN_TYPES = structure.PROTECTED_TYPES
TYPE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ROW_RE = re.compile(r"^\[([a-z-]+)\] ", re.M)
SPEAKER_RE = re.compile(r"^\[(user|peer|assistant)\] ", re.M)  # the reader's own marks; a pasted "[info] " is none
QUOTE_MIN, QUOTE_MAX = 4, 500
LINE_SHARE = 4  # one word in this many of a common rule stands in the line the user typed
WORD_START_RE = re.compile(r"(?<!\w)[가-힣]{2}|[^\W가-힣]{2,}")
AUDIENCE_RE = re.compile(r"^(?:field:(?:plan|design|code|lab|research|docs|admin|other)"
                         r"|unit:[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_.-]*|audience:(?:all|main))$")
BATCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
APPLY_LOCK_WAIT_SEC = 1800.0
GLOBAL = "global"
# The readers that leave such a record out own this tag's meaning (memory-system D-97).
SEARCH_ONLY_TAG = "reach:search-only:"
SEARCH_ONLY_REASONS = ("done",)
# A rule or an open promise is never put out of sight.
SEARCH_ONLY_NEVER = ("preference", "user-correction", "unresolved-obligation")
LESSON_TYPES = ("lesson", "교훈")
# A list the user chose from; its answer is the ground (memory-system D-89).
LIST_MODE = "user-list"
LIST_FIELDS = {"add": {"kind", "body", "origin", "said", "topics", "search_only", "short_title"},
               "reach": {"kind", "record_id", "basis", "topics", "type", "search_only"},
               "place": {"kind", "record_id", "basis", "old_place", "new_place"},
               "refile": {"kind", "record_id", "basis", "parts"}}
# One path that names something, never a sentence: a list moves a place, it does not edit a text.
PLACE_RE = re.compile(r"(?=\S*/)\S*[^\s/.~]\S*")
# What makes the name before it a longer one, and a particle (``에``, ``에서는``) that only follows a path.
RUNS_ON = r"[\w+@~=%-]|\.\w"
PARTICLE = rf"(?:{'|'.join((*_KO_PARTICLES, '이며', '이다'))}){{1,2}}(?!{RUNS_ON}|\S*/)"
REASON_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
QUESTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{3,127}$")
REPO_RE = re.compile(r"^repo:\S.*$")


class ApplyError(Exception):
    """A usage or state problem reported on one stderr line (exit 2)."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _quiet(fn, *args, **kwargs):
    """Call a public ``mem`` function that prints; return (result, printed text)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        value = fn(*args, **kwargs)
    return value, out.getvalue().strip()


def run_dir(batch_id: str) -> Path:
    return st.state_root() / "runs" / batch_id


def _read_actions(path: Path) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApplyError(f"actions file unreadable: {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ApplyError("actions file must be a JSON object")
    return doc


def _digest_of_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Database facts (read only)
# ---------------------------------------------------------------------------

def _counts(mem) -> dict:
    con = mem.get_con()
    try:
        records = con.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        try:
            tomb = con.execute("SELECT COUNT(*) FROM sync_transactional_graveyard").fetchone()[0]
        except Exception:  # noqa: BLE001 - table absent on an old schema
            tomb = 0
    finally:
        con.close()
    lines = 0
    with contextlib.suppress(OSError):
        with open(mem.GRAVEYARD, "rb") as handle:
            lines = sum(1 for _ in handle)
    return {"records": records, "graveyard": lines + tomb}


def _row(con, rid: str):
    return con.execute(
        "SELECT id, tier, scope, type, cwd_origin, status, delivery_state, injection_flag, "
        "expires, strength, last_accessed, superseded_by, canonical_id, body "
        "FROM records WHERE id=?", (rid,)).fetchone()


def _target_problem(mem, con, rid: str, pkey: str) -> str:
    """Why ``rid`` may not be superseded/reinforced by tidy, else ''.

    Same fence as the records a tidy worker is given (``session_tidy_runner.existing_records``):
    active durable or working records under this folder's own project name, not under its label
    (memory-system D-96), that are not pending, not flagged and not expired; profile, global and
    other-project records never qualify.  Where only short titles or parts are asked for records of every
    project (``pkey`` is ``GLOBAL``, D-101, D-103, D-104) those are the only ones that do.
    """
    row = _row(con, rid) if isinstance(rid, str) and rid else None
    if row is None:
        return "nonexistent"
    (_id, tier, scope, rtype, cwd_origin, status, delivery, flagged, expires,
     _strength, _last, _sup, _canon, _body) = row
    if status != "active":
        return "inactive"
    if rtype == "profile":
        return "profile-protected"
    if rtype == "personal-example":
        return "personal-example-protected"
    if delivery == "pending":
        return "pending-protected"
    if scope == GLOBAL and pkey != GLOBAL:
        return "global-protected"
    if scope != GLOBAL and (pkey == GLOBAL or cwd_origin != pkey):
        return "other-project"
    if flagged:
        return "flagged"
    if tier == "working" and expires and expires < mem.today():
        return "expired"
    if rtype == structure.PARTS_TYPE and con.execute(
            "SELECT 1 FROM records WHERE id=? AND source=?", (rid, structure.PARTS_SOURCE)).fetchone():
        return "parts-list-protected"  # the user's own list; tidy only reads it
    return ""


def _digest(con, rid: str) -> Optional[dict]:
    row = _row(con, rid)
    if row is None:
        return None
    return {"id": rid, "status": row[5], "strength": row[9] or 1, "superseded_by": row[11],
            "body_sha": _sha(row[13] or "")}


def _state(con, rid: str) -> Optional[dict]:
    """A keyed preference's own words and grounds: what an undo of its update puts back."""
    row = con.execute("SELECT body, tags, links, headline, entities, status, superseded_by, strength, "
                      "delivery_state FROM records WHERE id=?", (rid,)).fetchone() if rid else None
    if row is None:
        return None
    return {"body": row[0], "tags": json.loads(row[1] or "[]"), "links": json.loads(row[2] or "[]"),
            "headline": row[3], "entities": json.loads(row[4] or "[]"), "status": row[5], "superseded_by": row[6],
            "strength": row[7] or 1, "delivery_state": row[8] or "ordinary"}


def _rule(state: Optional[dict]) -> Optional[dict]:
    """The words, grounds, strength and delivery a batch wrote, lists compared as sets (an exchange may
    reorder them)."""
    if state is None:
        return None
    return {"body": state["body"], "tags": sorted(set(state["tags"])), "links": sorted(set(state["links"])),
            "status": state.get("status", "active"), "strength": state.get("strength", 1),
            "delivery_state": state.get("delivery_state", "ordinary")}


def _matches_journal_write(mem, con, op: dict, chain=()) -> bool:
    """Compare the live row with the evidence saved by this journal's writer."""
    rid = op["id"]
    after = op.get("after") or {}
    if "write_op" in op or str(op.get("source") or "").startswith("pref:"):
        if not _journal_head_matches(mem, con, op, chain):
            return False
    if "write_op" in op:
        state = mem._record_state(con, rid)
        return state is not None and op.get("applied_sha", {}).get(rid) == _undo_state_sha(state)
    if "written" in op:
        written = op["written"]
        if not written:
            return False
        # The first written snapshots kept strength in after and omitted delivery.
        # Only an ordinary row is safe to restore without evidence of delivery.
        expected = {"strength": after.get("strength"), "delivery_state": "ordinary", **written}
        return _rule(_state(con, rid)) == expected
    if _digest(con, rid) != after:
        return False
    if "record_state" not in op:
        return True  # an ordinary add uses only after
    state = _state(con, rid)
    if state is None or state["delivery_state"] != "ordinary":
        return False
    # Reproduce the original hash input, including the order of tags and links.
    fields = ("body", "tags", "links", "headline", "entities", "status", "superseded_by")
    snapshot = {name: state[name] for name in fields}
    return _sha(json.dumps(snapshot, sort_keys=True, ensure_ascii=False)) == op["record_state"]


def _edit(mem, rid: str, change, reason: str, guard, before_commit=None, same_matter: bool = False) -> str:
    """Write the columns ``change(record)`` returns to one record under the write lock; '' or why nothing was
    written (``change`` may answer with the reason). Nothing else of the record moves: not its dates, its
    strength or its status. A replaced text stays in ``mem history``. ``same_matter``: the record is still
    about the same thing, so its local classification follows it."""
    con = mem.get_con()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT 1 FROM records WHERE id=?", (rid,)).fetchone()
        why = "nonexistent" if row is None else guard(con)
        if not why:
            held = dict(zip(EDIT_COLUMNS, con.execute(
                f"SELECT {', '.join(EDIT_COLUMNS)} FROM records WHERE id=?", (rid,)).fetchone()))
            held.update({name: json.loads(held[name] or "[]") for name in EDIT_LISTS})
            wanted = change(held)
            why = wanted if isinstance(wanted, str) else ""
        if why:
            con.rollback()
            return why
        basis = structure.record_basis(con, rid)
        con.execute(f"UPDATE records SET {', '.join(name + '=?' for name in wanted)} WHERE id=?",
                    (*(json.dumps(value, ensure_ascii=False) if name in EDIT_LISTS else value
                       for name, value in wanted.items()), rid))
        if "body" in wanted:
            mem._sync_body_row(con, rid, wanted["body"])
        mem._sync_capsule_row(con, rid)
        if same_matter:
            structure.carry_basis(mem, con, rid, basis)
        operation = mem._capture_v2_operation(con, "put", post_ids=[rid], reason=reason)
        if before_commit:
            before_commit(operation["op_id"])
        con.commit()
        if "body" in wanted:
            mem._source_history_append({
                "v": 1, "id": rid, **{name: held[name] for name in ("tier", "scope", "type", "source", "cwd_origin")},
                **{"prev_" + name: held[name] for name in ("headline", "body", "updated", "tags", "links")},
                "replaced_at": datetime.datetime.now().isoformat(timespec="seconds"), "actor": ACTOR,
                "write_replica": operation["payload"]["replica_id"],
                "write_counter": int(operation["payload"]["counter"])})
        mem._append_write_event(reason, rid, tier=held["tier"], scope=held["scope"],
                                rtype=wanted.get("type", held["type"]), actor=ACTOR)
        return ""
    finally:
        con.close()


def _set_reach(mem, rid: str, change, reason: str, guard, before_commit=None) -> str:
    """Write ``change(tags, topics, type)`` to one record; '' or why nothing was written (``_edit``)."""
    def columns(record):
        held = record["tags"], record["topics"], record["type"]
        tags, topics, rtype = wanted = change(*held)
        return ("unchanged" if wanted == held else
                "labels-overflow" if len(mem._normalize_capsule_list(topics)) < len(topics) else
                {"tags": tags, "topics": topics, "type": rtype})
    return _edit(mem, rid, columns, reason, guard, before_commit)


def _whole_place(place: str):
    """Where ``place`` stands as a whole path: no longer one runs on from it on either side. A Korean
    particle written on to a Latin name is no part of it; a path that ends in ``/`` names what is below too."""
    after = "" if place.endswith("/") else (
        rf"(?:(?!{RUNS_ON})|(?={PARTICLE}))" if place[-1].isascii() else rf"(?!{RUNS_ON})")
    return re.compile(r"(?<![\w/.~@-])" + re.escape(place) + after)


def _moved(mem, record: dict, old: str, new: str):
    """The columns of ``record`` that name the place ``old``, naming ``new``; or why it is left alone."""
    whole = _whole_place(old)

    def put(text):
        return whole.sub(lambda _found: new, text)
    title = record["headline"] or ""
    drawn = title == mem._default_headline(record["body"])  # the title is the text's own first line
    texts = [record["body"], *record["artifact_refs"], *([] if drawn else [title])]
    named = sum(text.count(old) for text in texts)
    if not named:
        return "old-place-missing"
    if named != sum(len(whole.findall(text)) for text in texts):
        return "old-place-unclear"  # part of a longer path somewhere: never half a record
    body = put(record["body"])
    fields = {"body": body, "headline": mem._normalize_headline("" if drawn else put(title), body)}
    for name in ("artifact_refs", "entities"):
        items = [put(item) for item in record[name]]
        if items != record[name]:
            fields[name] = mem._normalize_capsule_list(items)
            if name == "artifact_refs" and any(item not in fields[name] for item in items):
                return "new-place-too-long"  # it would be stored cut short
    return {name: value for name, value in fields.items() if value != record[name]}


def _op_scope(op: dict) -> str:
    """Where a journal step's record lives; a step without the field is this project's."""
    return GLOBAL if op.get("scope") == GLOBAL else "project"


def _origin(scope: str, pkey: str) -> str:
    return GLOBAL if scope == GLOBAL else pkey


def _source_of(mem, rid: str) -> Optional[str]:
    con = mem.get_con()
    try:
        row = con.execute("SELECT source FROM records WHERE id=?", (rid,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# Undo journal
# ---------------------------------------------------------------------------

class Journal:
    """``runs/<batch>/undo.json``: every step is written before it is taken."""

    def __init__(self, directory: Path, batch_id: str, pkey: str, cwd: str):
        self.path = directory / "undo.json"
        self.doc = {"schema_version": SCHEMA, "batch_id": batch_id, "project_key": pkey,
                    "cwd": cwd, "created": _now_iso(), "ops": [], "undone": None}

    @classmethod
    def load(cls, directory: Path) -> Optional["Journal"]:
        doc = st.read_json(directory / "undo.json")
        if not isinstance(doc, dict) or not isinstance(doc.get("ops"), list):
            return None
        journal = cls(directory, str(doc.get("batch_id")), str(doc.get("project_key")), str(doc.get("cwd")))
        journal.doc = doc
        return journal

    def flush(self) -> None:
        st.atomic_write_json(self.path, self.doc)

    def intent(self, **op) -> dict:
        op["seq"] = len(self.doc["ops"])
        op["state"] = "intent"
        self.doc["ops"].append(op)
        self.flush()
        return op

    def done(self, op: dict, **fields) -> None:
        op.update(fields)
        op["state"] = "done"
        self.flush()

    def drop(self, op: dict) -> None:
        op["state"] = "dropped"
        self.flush()


# ---------------------------------------------------------------------------
# tidy-apply
# ---------------------------------------------------------------------------

def _choice_payloads(input_doc: Optional[dict], cwd: str) -> list:
    out = []
    for entry in (input_doc or {}).get("user_choices") or []:
        if not isinstance(entry, dict):
            continue
        question, answers = entry.get("question"), entry.get("answers")
        if not td._text(question) or not answers:
            continue
        origin = {"kind": "transcript", "harness": entry.get("harness") or "",
                  "session": entry.get("session") or entry.get("sid") or entry.get("call_id") or ""}
        out.append(td.make_payload(question, answers, options=entry.get("options"),
                                   note=entry.get("note") or "", origin=origin, cwd=cwd,
                                   asked_at=td._text(entry.get("asked_at"))))
    return out


def _validate_static(index: int, action, seen_sources: set, groups: list,
                     mode: str = "conversation") -> Optional[str]:
    """Reason to reject an action before touching the store, else None."""
    if not isinstance(action, dict):
        return "not-an-object"
    kind = action.get("kind")
    if action.get("type") == "personal-example" and kind != "add":
        return "example-add-durable-only"
    if kind in FORBIDDEN_KINDS:
        return f"forbidden-kind:{kind}"
    if kind not in ALLOWED_KINDS:
        return f"unknown-kind:{kind}"
    if mode == "structure" and kind != "classify":
        return "structure-mode-classify-only"
    if kind == "classify":
        if not isinstance(action.get("record_id"), str) or not action["record_id"]:
            return "record-id-missing"
        return None
    if kind in ("add", "supersede") and action.get("duplicate_group") not in (None, ""):
        # Duplicate signals are candidates, not a merge order (memory-system D-90).
        return "duplicate-consolidation-retired"
    group = action.get("duplicate_group")
    if group not in (None, ""):
        group = str(group)[:64]
        if group not in groups:
            if len(groups) >= MAX_GROUPS:
                return "duplicate-group-limit"
            groups.append(group)
    source = action.get("source_key")
    if source not in (None, ""):
        if not isinstance(source, str) or len(source) > SOURCE_MAX:
            return "source-invalid"
        if source.startswith(td.KEY_PREFIX) or source == structure.PARTS_SOURCE:
            return "source-reserved"
        if action.get("type") == "preference":
            pass  # a rule named twice in a batch: each write is ordered against the one before it
        elif source in seen_sources:
            return "duplicate-source"
        else:
            seen_sources.add(source)
    body = action.get("body")
    if kind in ("add", "supersede") and body not in (None, ""):
        if not isinstance(body, str) or not body.strip():
            return "body-invalid"
        if len(body) > MODEL_BODY_MAX:
            return "body-too-large"
    if kind == "add":
        if not isinstance(body, str) or not body.strip():
            return "body-missing"
        if action.get("scope", "project") not in ("project", GLOBAL):
            return "scope-invalid"
        if action.get("tier", "working") not in ("working", "durable"):
            return "tier-invalid"
        rtype = action.get("type", "lesson")
        if not isinstance(rtype, str) or not TYPE_RE.match(rtype) or rtype in FORBIDDEN_TYPES:
            return "type-invalid"
    elif kind == "supersede":
        if not isinstance(action.get("old_id"), str) or not action["old_id"]:
            return "old-id-missing"
        has_body = isinstance(body, str) and bool(body.strip())
        has_ref = isinstance(action.get("new_ref"), str) and bool(action["new_ref"])
        if has_body == has_ref:
            return "supersede-needs-body-xor-new-ref"
        if action.get("scope", "project") not in ("project", GLOBAL):
            return "scope-invalid"
        rtype = action.get("type")
        if rtype is not None and (not isinstance(rtype, str) or not TYPE_RE.match(rtype)
                                  or rtype in FORBIDDEN_TYPES):
            return "type-invalid"
        if action.get("tier") not in (None, "working", "durable"):
            return "tier-invalid"
    elif kind == "reinforce":
        if not isinstance(action.get("target_id"), str) or not action["target_id"]:
            return "target-id-missing"
    return None


def _list_item_problem(mem, action) -> str:
    """Why one entry of a list the user chose is not usable, else ''."""
    kind = action.get("kind") if isinstance(action, dict) else None
    if kind not in LIST_FIELDS:
        return "unknown kind"
    if set(action) - LIST_FIELDS[kind]:
        return "unknown field"
    topics, why = action.get("topics", []), action.get("search_only")
    if not isinstance(topics, list) or not all(
            isinstance(t, str) and (AUDIENCE_RE.match(t) or REPO_RE.match(t)) for t in topics):
        return "topics must be labels"
    if why is not None and not (isinstance(why, str) and REASON_RE.match(why)):
        return "search_only must be a short reason"
    if kind == "add":
        body = action.get("body")
        if not isinstance(body, str) or len(body) > MODEL_BODY_MAX or not mem.quality_ok(body)[0]:
            return "body missing, too short or too long"
        if mem.sanitize(body)[0] != body:
            return "body would not be stored as the user saw it"
        if action.get("origin") not in ("direct", "observed"):
            return "origin must be direct or observed"
        # Without a time, words the user says later could not be known to come after it, and would never change it.
        return "" if isinstance(action.get("said"), str) and mem.said_time(action["said"]) else (
            "said must be a time with its zone")
    if not all(isinstance(action.get(name), str) and action[name] for name in ("record_id", "basis")):
        return "record_id and basis are needed"
    if kind == "refile":
        parts = action.get("parts")
        return "" if isinstance(parts, list) and 1 <= len(parts) <= structure.MAX_PARTS and all(
            isinstance(part, str) and part.strip() for part in parts) else "parts must name one or two parts"
    if kind == "place":
        old, new = action.get("old_place"), action.get("new_place")
        if old == new or not all(isinstance(place, str) and place.isprintable() and PLACE_RE.fullmatch(place)
                                 for place in (old, new)):
            return "old_place and new_place must be two paths"
        if old.endswith("/") != new.endswith("/"):
            return "old_place and new_place must both end in / or neither"
        if _whole_place(old).search(new):  # a record that names the new place already would name it one deeper
            return "new_place must not lie below old_place"
        return "" if mem.sanitize(new) == (new, []) else "new_place would not be stored as the user saw it"
    if action.get("type") not in (None, "preference"):
        return "type may only become preference"
    return "" if topics or why or action.get("type") else "nothing to change"


def _list_problem(mem, doc: dict, input_doc) -> str:
    """Why a list the user chose is not applied at all, else ''. All of it is read before anything is written."""
    if st.is_worker():
        return "only the user's own session applies a list the user chose"
    if input_doc is not None:
        return "a user-list takes no input file"
    answer, actions = doc.get("answer"), doc.get("actions")
    try:
        datetime.date.fromisoformat(answer["date"])
        grounded = bool(QUESTION_RE.match(answer["question"]))
    except (KeyError, TypeError, ValueError):
        grounded = False
    if not grounded:
        return "a user-list names the answer it rests on: question and date"
    if not isinstance(actions, list) or not actions:
        return "a user-list needs actions"
    seen = set()
    for index, action in enumerate(actions):
        why = _list_item_problem(mem, action)
        name = "" if why else action.get("record_id") or " ".join(action["body"].split()).casefold()
        if why or name in seen:
            return f"action {index}: {why or 'named twice'}"
        seen.add(name)
    return ""


def _user_said(input_doc: dict, ref, own: bool = False) -> tuple:
    """``("<harness>:<sid>#<hash>", times)`` when ``ref`` (``{"session", "quote"}``) quotes the user's own
    words in this batch's input: a ``[user]`` row of that session (never ``[peer]`` or an agent's row) or
    an answer the user chose there; ``times`` contains every matching occurrence's timestamp from the
    session's ``said`` offsets or the answer's ``answered_at`` (None if the input has none). Else ``("", [])``.
    ``own``: only the lines the reader marked as surely typed by the person (``own`` offsets) count, and no
    answer, whose words the agent wrote; an input without the marks confirms nothing."""
    if not isinstance(ref, dict) or not isinstance(ref.get("session"), str) or not isinstance(ref.get("quote"), str):
        return "", []
    quote = " ".join(ref["quote"].split()).casefold()
    if not QUOTE_MIN <= len(quote) <= QUOTE_MAX:
        return "", []
    for entry in input_doc.get("sessions") or []:
        if not isinstance(entry, dict) or entry.get("sid") != ref["session"]:
            continue
        text = str(entry.get("text") or "")
        marks = list(ROW_RE.finditer(text))
        times = {item[0]: item[1] for item in entry.get("said") or []
                 if isinstance(item, list) and len(item) == 2 and isinstance(item[0], int)}
        # A quoted transcript can contain literal "[user]" lines. Only the
        # reader's own marks count when the input carries its position list.
        said = [(text[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)], times.get(m.start()))
                for i, m in enumerate(marks)
                if m.group(1) == "user" and ("said" not in entry or m.start() in times)
                and (not own or m.start() in (entry.get("own") or ()))]
        said += [] if own else [(" ".join(map(str, c.get("answers") or [])) + " " + str(c.get("note") or ""), c.get("answered_at"))
                 for c in input_doc.get("user_choices") or [] if isinstance(c, dict) and c.get("session") == ref["session"]]
        found = [when for row, when in said if quote in " ".join(row.split()).casefold()]
        if found:
            return f"{entry.get('harness')}:{ref['session']}#{_sha(quote)[:12]}", found
    return "", []



# Keep original offsets while distinguishing quoted, code and introduced-document text.
def _example_unquoted(text: str) -> str:
    pairs = {"\"": "\"", "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』",
             "〈": "〉", "《": "》", "＂": "＂", "＇": "＇", "｀": "｀", "〝": "〞",
             "❛": "❜", "❝": "❞", "⟨": "⟩", "≪": "≫", "«": "»", "‹": "›",
             "｢": "｣", "【": "】", "〔": "〕"}
    masked = [False] * len(text)
    close, i = "", 0
    while i < len(text):
        if close:
            ch = text[i]
            if close[0] in "`~" and ch == close[0]:
                run = len(text[i:]) - len(text[i:].lstrip(ch))
                for at in range(i, i + run):
                    masked[at] = True
                i += run
                if run == len(close):
                    close = ""
            elif not close[0] in "`~" and text.startswith(close, i) and (i == 0 or text[i - 1] != "\\"):
                for at in range(i, i + len(close)):
                    masked[at] = True
                i += len(close)
                close = ""
            else:
                masked[i] = True
                i += 1
            continue
        ch = text[i]
        apostrophe = ch in ("'", "’") and i > 0 and text[i - 1].isalpha()
        if ch in "`~":
            run = len(text[i:]) - len(text[i:].lstrip(ch))
            if ch == "`" or run >= 3:
                close = ch * run
                for at in range(i, i + run):
                    masked[at] = True
                i += run
                continue
        if ch in pairs and not apostrophe:
            close = pairs[ch]
            masked[i] = True
        i += 1
    # An explicitly introduced following document/sample paragraph is context,
    # not an instruction. A separate paragraph after that block remains available.
    intro = re.compile(r"(?:manual|document|article|guide|reference|excerpt|quoted|문서|발췌|인용)"
                       r"[^\n]{0,120}(?:following|below|sample|prompt|다음|아래|예문)", re.I)
    for match in intro.finditer(text):
        line_end = text.find("\n", match.end())
        if line_end < 0:
            continue
        line_start = text.rfind("\n", 0, match.start()) + 1
        for at in range(line_start, line_end):
            masked[at] = True
        start = line_end + 1
        while start < len(text) and text[start] in "\r\n":
            start += 1
        if start >= len(text):
            continue
        end_match = re.search(r"\n\s*\n", text[start:])
        end = start + end_match.start() if end_match else len(text)
        for at in range(start, end):
            masked[at] = True
    return "".join(" " if masked[at] and ch != "\n" else ch for at, ch in enumerate(text))


def _example_fold(text: str):
    """Whitespace/casefold text and retain the source character for every folded character."""
    chars, positions = [], []
    pending = None
    for i, ch in enumerate(text):
        if ch.isspace():
            if chars and pending is None:
                pending = i
            continue
        if pending is not None:
            chars.append(" ")
            positions.append(pending)
            pending = None
        for folded in ch.casefold():
            chars.append(folded)
            positions.append(i)
    return "".join(chars), positions


class _ExampleSpan:
    def __init__(self, start: int, end: int):
        self._start, self._end = start, end

    def start(self):
        return self._start

    def end(self):
        return self._end


def _example_matches(row: str, quote: str):
    """Match the original citation with symmetric casefold and preserve source offsets."""
    import tidy_transcripts as tt
    visible = _example_unquoted(row)
    folded, positions = _example_fold(row)
    needle, _ = _example_fold(quote)
    if not needle:
        return visible, []
    found, at = [], 0
    while True:
        at = folded.find(needle, at)
        if at < 0:
            break
        start, end = positions[at], positions[at + len(needle) - 1] + 1
        at += 1
        # A quotation or code alone is never a person's request. Inline code may
        # be a target of the unquoted request around it.
        if not any(ch.isalnum() for ch in visible[start:end]):
            continue
        # Quoting an entire description around a code/quotation must not make
        # an instruction that appears only inside the hidden span the user's.
        hidden = "".join(row[i] if row[i] != visible[i] else " " for i in range(start, end))
        directive = re.compile(r"(?:\b(?:keep|save|store|record|retain|use|preserve|remember)\b[^.!?\n]{0,120}"
                               r"\b(?:example|case)\b|(?:사례|예시)[^.!?\n]{0,60}(?:남겨|저장|기록|보관))", re.I)
        if directive.search(hidden) and not directive.search(visible[start:end]):
            continue
        line_start = visible.rfind("\n", 0, start) + 1
        line_end = visible.find("\n", end)
        cited = visible[line_start:len(visible) if line_end < 0 else line_end]
        if any(tt._OWN_DOUBT.search(line.strip()) for line in cited.splitlines() if line.strip()):
            continue
        found.append(_ExampleSpan(start, end))
    return visible, found


def _example_sentences(row: str, quote: str) -> list:
    """The user sentences intersecting the cited span, with other people's text masked."""
    visible, matches = _example_matches(row, quote)
    sentences = list(re.finditer(r"[^.!?。！？;\n\0]+[.!?。！？;]?", visible))
    return [segment.group().strip() for match in matches for segment in sentences
            if segment.start() < match.end() and segment.end() > match.start() and segment.group().strip()]


def _example_refused(row: str, quote: str) -> bool:
    """Judge cited case-saving clauses, including omitted words immediately before them."""
    visible, matches = _example_matches(row, quote)
    separators = list(re.finditer(r"[.!?。！？;,\n\0—]|\bbut\b|하지만|그러나", visible, re.I))
    boundaries = [(0, 0), *((m.start(), m.end()) for m in separators), (len(visible), len(visible))]
    positive = negative = False
    verb = re.compile(r"\b(?:save|keep|retain|store|record)\b|저장|기록|남기|남겨", re.I)
    denied = re.compile(r"(?:\b(?:do not|don't|never|not)\s+(?:save|keep|retain|store|record)\b|"
                        r"(?:저장|기록|남기)(?:하지|지)\s*(?:마|말|않))", re.I)
    example = re.compile(r"\b(?:example|case)\b|사례|예시", re.I)
    for match in matches:
        for left, right in zip(boundaries, boundaries[1:]):
            start, end = left[1], right[0]
            if start >= match.end() or end <= match.start():
                continue
            clause = visible[start:end].replace("’", "'")
            denial = denied.search(clause)
            if denial:
                negative = True
            # A positive action on unrelated tests or credentials does not negate
            # a refusal of the example. A later positive case request can do so.
            after = denial.end() if denial else 0
            if example.search(clause) and verb.search(clause, after):
                positive = True
    return negative and not positive


def _example_scope_authorized(action: dict, evidence_rows: list, scope_rows: list) -> bool:
    """One scope decision: direct restriction, broad choice and same-case connection."""
    scope_ref = action["scope_evidence"]
    broad = re.compile(r"\b(?:all|every|each|any)\s+(?:(?:my|our|future|other|new)\s+){0,3}(?:projects?|workspaces?|contexts?|tasks?|sessions?|work)\b|"
                       r"\b(?:global(?:ly)?|universal(?:ly)?|worldwide|everywhere|anywhere|wherever|cross[- ]project)\b|"
                       r"\bacross\s+(?:all\s+)?(?:projects?|workspaces?)\b|"
                       r"\bregardless\s+of\s+(?:the\s+)?project\b|"
                       r"전역|모든|전체|어디서나|어디든|어느\s*프로젝트|전\s*프로젝트|상관없이|무관하게", re.I)

    def refused(rows, quote):
        for row, _when in rows:
            for sentence in _example_sentences(row, quote):
                for clause in re.split(r"[;,—]|\bbut\b|\binstead\b|하지만|그러나", sentence.casefold()):
                    # "all projects and not just this project" is positive broadening.
                    clause = re.sub(r"\bnot\s+(?:only|just)\s+(?:in\s+)?(?:this|the current)\s+project\b", "", clause)
                    neg = bool(re.search(r"\b(?:not|never|no|don't|don’t|do not)\b|(?:하지|쓰지|사용하지|금지|않)", clause))
                    local = bool(re.search(r"\b(?:only|just)\s+(?:(?:in|for|within)\s+)?(?:this|the current)\s+project\b|"
                                           r"\b(?:this|the current)\s+project\s+only\b|"
                                           r"(?:이|이번|현재|해당)\s*프로젝트(?:에|에서|로)?만", clause))
                    all_projects = bool(re.search(r"\b(?:all|every|each)\s+projects?\b|\bglobally\b|"
                                                  r"(?:모든|전체|다른)\s*프로젝트|전역", clause))
                    if (local and not neg) or (all_projects and neg):
                        return True
        return False

    if refused(evidence_rows, action["evidence"]["quote"]) or refused(scope_rows, scope_ref["quote"]):
        return False
    scope_sentences = [sentence for row, _ in scope_rows for sentence in _example_sentences(row, scope_ref["quote"])
                       if broad.search(sentence)]
    if not scope_sentences:
        return False
    stop = {"all", "every", "each", "any", "project", "projects", "workspace", "workspaces", "this",
            "that", "the", "it", "in", "for", "to", "as", "an", "a", "example", "case", "keep",
            "save", "make", "available", "use", "later", "just", "not", "only", "and", "globally",
            "everywhere", "anywhere", "across", "future", "work", "this", "other", "scope", "global", "universal",
            "universally", "worldwide", "wherever", "regardless", "task", "tasks", "session", "sessions", "accessible",
            "easily", "usable", "reusable", "access", "open", "retrieve", "find", "apply", "share", "refer",
            "reference", "should", "have", "can", "could", "always", "anyone", "able", "include", "same", "personal"}
    def words(text):
        found = set()
        generic_ko = ("프로젝트", "사례", "예시", "모든", "전체", "전역", "활용", "사용", "참고",
                      "남겨", "남기", "저장", "기록", "해줘", "해주", "이것", "이걸", "다른", "어디",
                      "보관", "불러", "공유", "기억", "적용", "찾아", "편하", "언제", "읽어", "열어")
        for token in re.findall(r"[a-z0-9]{3,}|[가-힣]{2,}", text.casefold()):
            if re.fullmatch(r"[가-힣]+", token):
                for particle in _KO_PARTICLES:
                    if token.endswith(particle) and len(token) - len(particle) >= 2:
                        token = token[:-len(particle)]
                        break
                if token.startswith(generic_ko):
                    continue
            if token not in stop:
                found.add(token)
        return found
    # A generated headline is not user evidence. Any named subject in the
    # scope statement must connect to the cited user request itself.
    case_words = words(action["evidence"]["quote"])
    for sentence in scope_sentences:
        subject = words(sentence)
        if subject and not (subject & case_words):
            return False
    return True


def _example_said(input_doc: dict, ref) -> tuple:
    """The cited unquoted span in a harness-marked typed user row, else no ground."""
    if not isinstance(ref, dict) or not isinstance(ref.get("session"), str) or not isinstance(ref.get("quote"), str):
        return "", []
    quote = " ".join(ref["quote"].split())
    if not QUOTE_MIN <= len(quote) <= QUOTE_MAX:
        return "", []
    for entry in input_doc.get("sessions") or []:
        if not isinstance(entry, dict) or entry.get("sid") != ref["session"]:
            continue
        text = str(entry.get("text") or "")
        marks = list(ROW_RE.finditer(text))
        times = {x[0]: x[1] for x in entry.get("said") or [] if isinstance(x, list) and len(x) == 2}
        own = set(entry.get("example_own") or entry.get("own") or ())
        found = []
        for i, mark in enumerate(marks):
            if mark.group(1) != "user" or mark.start() not in own:
                continue
            row = text[mark.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)]
            _visible, spans = _example_matches(row, quote)
            if spans:
                found.append((row, times.get(mark.start())))
        if found:
            return str(entry.get("harness") or "") + ":" + ref["session"], found
    return "", []



_EXAMPLE_GENERIC = {"keep", "save", "store", "record", "this", "that", "it", "as", "an", "a", "the",
                    "example", "case", "for", "later", "please", "remember", "from", "now", "on",
                    "이걸", "이것", "이번", "사례로", "사례", "남겨줘", "남겨", "저장해줘", "나중에"}


def _example_request_segments(row: str, quote: str) -> list:
    """Request spans intersecting a citation; independent commands keep separate offsets."""
    visible, matches = _example_matches(row, quote)
    split = re.compile(r"[.!?。！？;,\n—]|\band\s+(?=(?:please\s+)?(?:keep|save|store|record)\b)|"
                       r"그리고\s*(?=(?:남겨|저장|기록))", re.I)
    separators = list(split.finditer(visible))
    bounds = [(0, 0), *((m.start(), m.end()) for m in separators), (len(visible), len(visible))]
    segments = []
    for match in matches:
        overlapping = [(left[1], right[0]) for left, right in zip(bounds, bounds[1:])
                       if left[1] < match.end() and right[0] > match.start() and visible[left[1]:right[0]].strip()]
        verb = r"\b(?:save|keep|retain|store|record)\b|저장|기록|남기|남겨"
        requests = [(start, end) for start, end in overlapping if re.search(verb, visible[start:end], re.I)
                    and re.search(r"\b(?:example|case)\b|사례|예시", visible[start:end], re.I)]
        if len(requests) == 1:
            overlapping = requests
        for start, end in overlapping:
            segment = " ".join(visible[start:end].split()).casefold().strip(" .!?;。！？")
            if segment and (start, end, segment) not in segments:
                segments.append((start, end, segment))
    return segments


def _example_case_parts(input_doc: dict, ref, headline: str) -> tuple:
    """Stable source spans, with named request links for repeated separate sessions."""
    event, matches = _example_said(input_doc, ref)
    sources, links, generic_request = [], [], False
    for row, when in matches:
        segments = _example_request_segments(row, ref["quote"])
        if len(segments) > 1:
            # When a model quotes a whole multi-case sentence, use the title only
            # to select its cited case, never as the stable identity of that case.
            title_words = _example_body_words(headline) - _EXAMPLE_GENERIC
            scores = [len(title_words & _example_body_words(clause)) for _start, _end, clause in segments]
            best = max(scores, default=0)
            if best and scores.count(best) == 1:
                segments = [segments[scores.index(best)]]
            else:
                # With no unique target, retain distinct proposals rather than
                # silently claiming that two cases are the same.
                context = event + "#" + str(when) + "#" + _sha(row)
                source = "tidy-example:v4:" + _sha(context + "#" + " ".join(headline.split()).casefold())[:24]
                if source not in sources:
                    sources.append(source)
                generic_request = True
                continue
        for start, end, clause in segments:
            words = {w for w in re.findall(r"[a-z0-9]+|[가-힣]{2,}", clause) if w not in _EXAMPLE_GENERIC}
            named = len(words) >= 2
            generic_request |= not named
            # Exact same input and request span has one identity regardless of the
            # worker's title or body. Generic phrases in another turn stay separate.
            event_key = event + "#" + str(when) + "#" + _sha(row) + f"#{start}:{end}"
            if not named and (not when or len(matches) > 1):
                # Identical generic turns without a unique time cannot identify a case.
                # Their already-required case title keeps distinct proposals separate.
                event_key += "#" + " ".join(headline.split()).casefold()
            source = "tidy-example:v4:" + _sha(event_key)[:24]
            link_key = clause if named else event_key
            link = "example-case:" + _sha(link_key)[:24]
            if source not in sources:
                sources.append(source)
            if link not in links:
                links.append(link)
    return sources, links, generic_request


def _example_prior_links(input_doc: dict, session: str) -> list:
    """Private links for specific request segments in this session's tidy input."""
    links = []
    for entry in input_doc.get("sessions") or []:
        if not isinstance(entry, dict) or entry.get("sid") != session:
            continue
        text = str(entry.get("text") or "")
        marks = list(ROW_RE.finditer(text))
        own = set(entry.get("example_own") or entry.get("own") or ())
        for i, mark in enumerate(marks):
            if mark.group(1) != "user" or mark.start() not in own:
                continue
            row = text[mark.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)]
            visible = _example_unquoted(row)
            for sentence in re.findall(r"[^.!?。！？;\n\0]+[.!?。！？;]?", visible):
                quote = sentence.strip()
                if not QUOTE_MIN <= len(quote) <= QUOTE_MAX:
                    continue
                for _start, _end, clause in _example_request_segments(row, quote):
                    words = {w for w in re.findall(r"[a-z0-9]+|[가-힣]{2,}", clause) if w not in _EXAMPLE_GENERIC}
                    if len(words) >= 2:
                        link = "example-case:" + _sha(clause)[:24]
                        if link not in links:
                            links.append(link)
    return links


def _example_body_words(text: str) -> set:
    stop = {"the", "for", "was", "before", "after", "that", "and", "with", "this", "from"}
    result = set()
    for word in re.findall(r"[a-z0-9]+|[가-힣]{2,}", str(text).casefold()):
        if word in stop:
            continue
        if word.isascii() and len(word) > 5:
            for suffix in ("ing", "ed", "s"):
                if word.endswith(suffix):
                    word = word[:-len(suffix)]
                    break
            if word.endswith("e"):
                word = word[:-1]
        result.add(word)
    return result


def _same_example(title: str, body: str, old_title: str, old_body: str) -> bool:
    if body.split() == old_body.split():
        return True
    old_title = old_title or ""
    # A specific identical request and identical case title identify the same
    # case across sessions even when the model rewrites its description.
    if " ".join(title.split()).casefold() == " ".join(old_title.split()).casefold():
        return True
    # Distinct numbered or ordinal cases must not be merged because titles overlap.
    markers = lambda text: set(re.findall(r"\b(?:\d+|first|second|third|fourth)\b|첫째|둘째|셋째", text.casefold()))
    if markers(title) != markers(old_title):
        return False
    title_words, old_words = _example_body_words(title), _example_body_words(old_title)
    if " ".join(title.split()).casefold() != " ".join(old_title.split()).casefold() and len(title_words & old_words) < 2:
        return False
    left = _example_body_words(body) - (title_words & old_words)
    right = _example_body_words(old_body) - (title_words & old_words)
    shared = len(left & right)
    return shared >= 2 and 2 * shared >= min(len(left), len(right))

def _words(mem, text) -> set:
    """The words two texts are compared by; Hangul by pairs of syllables, since a particle changes a whole word."""
    return set(re.findall(r"\w{2,}", mem._cjk_shadow_text(str(text).casefold())))


def _typed_and_others(input_doc: dict, ref: dict) -> tuple:
    """``(lines, others)`` of this batch's input: the lines surely typed by the person that hold the words
    ``ref`` quotes, and every other ``[user]`` or ``[peer]`` row, where someone else's words may stand."""
    quote = " ".join(ref["quote"].split()).casefold()
    lines, others = [], []
    for entry in input_doc.get("sessions") or []:
        if not isinstance(entry, dict):
            continue
        text, own = str(entry.get("text") or ""), set(entry.get("own") or ())
        marks = list(SPEAKER_RE.finditer(text))
        for mark, after in zip(marks, [*marks[1:], None]):
            row = text[mark.end():after.start() if after else len(text)]
            if mark.start() in own:  # one line; what follows it without a mark is not the person's
                line, _, row = row.partition("\n")
                if entry.get("sid") == ref["session"] and quote in " ".join(line.split()).casefold():
                    lines.append(line)
            if row.strip() and mark.group(1) != "assistant":
                others.append(row)
    return lines, others


def _word_starts(text) -> set:
    """How each word begins (Hangul: its first two syllables), so an ending two texts share by chance is no match."""
    return set(WORD_START_RE.findall(str(text).casefold()))


def _from_line(mem, rule: str, line: str, others: list, kept: str = "") -> bool:
    """Whether a rule for every project comes from the ``line`` the user typed: one in ``LINE_SHARE`` of its
    words stands there, and no word of it stands only in ``others``, the texts that may be someone else's.
    Words of the rule it changes (``kept``) are not new and do not count."""
    said, old = _words(mem, line), _words(mem, kept)
    new = _words(mem, rule) - (old - said)
    if len(new & said) * LINE_SHARE < max(1, len(new)):
        return False
    return not (_word_starts(rule) - said - old) & _word_starts("\n".join(others))


class Batch:
    """One apply run: state, counters and the result document."""

    def __init__(self, mem, batch_id: str, cwd: str, pkey: str, directory: Path):
        self.mem, self.batch_id, self.cwd, self.pkey, self.dir = mem, batch_id, cwd, pkey, directory
        self.input_doc: dict = {}
        self.journal = Journal(directory, batch_id, pkey, cwd)
        self.result = {
            "schema_version": SCHEMA, "batch_id": batch_id, "cwd": cwd, "project_key": pkey,
            "status": "applied", "started": _now_iso(), "finished": None,
            "added": [], "superseded": [], "reinforced": [], "choice_added": [], "preference_updated": [],
            "skipped": [], "rejected": [], "discarded_over_budget": 0,
            "choice_over_cap": 0, "before": {}, "after": {}, "failure": None,
            "classified": [], "candidate_links": 0, "unclassified": [], "conflict_suspected": [],
            "dropped": [], "split_groups": 0, "common": [], "common_declined": [], "parts": 0, "titles": 0,
            "reached": [], "placed": [],
        }
        self.mode = "conversation"
        self.reapply = False
        self.old_used: set = set()
        self.inherited: set = set()
        self.review: dict = {}
        self.part_review: dict = {}
        self.parts_offered: Optional[list] = None  # the names of the list in the input; None: no list
        self.common_unfiled: set = set()  # records of every project a conversation's input asks a part for (D-104)
        self.common_parts_offered: list = []
        self.title_review: dict = {}
        self.fill = ""  # what a structure batch asks for alone: "parts", "titles"
        self.over_cap: set = set()
        self.classify_ok: set = set()
        self.related_ok: set = set()
        self.common_ok: set = set()
        self.bases: dict = {}
        self.review_targets_set: set = set()

    def load_structure_input(self) -> None:
        """Which ids this batch's input offered (classify targets; related/candidate targets) and their
        fingerprints; the mode is the runner's (memory-system D-89)."""
        doc = self.input_doc

        def ids(key):
            return {row.get("id") for row in doc.get(key) or [] if isinstance(row, dict)
                    and isinstance(row.get("id"), str)}

        def listed(key):
            return [row["part"] for row in doc.get(key) or [] if isinstance(row, dict)
                    and isinstance(row.get("part"), str)]

        self.mode = "structure" if doc.get("mode") == "structure" else "conversation"
        self.fill = doc["fill"] if self.mode == "structure" and doc.get("fill") in ("parts", "titles") else ""
        if self.fill and doc.get("project_key") == GLOBAL:  # short titles or parts, never a topic (D-101, D-103)
            self.pkey = self.journal.doc["project_key"] = self.result["project_key"] = GLOBAL
        if isinstance(doc.get("project_parts"), list):
            self.parts_offered = listed("project_parts")
        self.common_unfiled, self.common_parts_offered = ids("common_unfiled"), listed("common_parts")
        self.classify_ok = ids("existing_records") | ids("recent_unclassified") | ids("records")
        groups = {rid for group in doc.get("mechanical_groups") or [] if isinstance(group, dict)
                  for rid in group.get("ids") or [] if isinstance(rid, str)}
        self.related_ok = self.classify_ok | groups | ids("linked_context")
        self.common_ok = ids("common_rules")
        bases = doc.get("bases")
        self.bases = {k: v for k, v in bases.items() if isinstance(k, str) and isinstance(v, str)} \
            if isinstance(bases, dict) else {}

    def review_targets(self) -> list:
        key = "records" if self.mode == "structure" else "recent_unclassified"
        return [row.get("id") for row in self.input_doc.get(key) or []
                if isinstance(row, dict) and isinstance(row.get("id"), str)]

    def _drop(self, index, field: str, value_kind: str, reason: str) -> None:
        self.result["dropped"].append({"index": index, "field": field, "value_kind": value_kind, "reason": reason})

    def _link_problem(self, con, target, own: set) -> str:
        if not isinstance(target, str) or not target:
            return "not-text"
        if target in own:
            return "self"
        if target not in self.related_ok:
            return "not-in-input"
        if target not in self.bases:
            return "no-basis"
        return (_target_problem(self.mem, con, target, self.pkey)
                or structure.exclusion_reason(self.mem, con, target, self.pkey))

    def _structure_fields(self, index, action: dict, rtype: str, own=(), pkey: str = "") -> dict:
        """The worker's structure fields after the mechanical shape and fence checks; a bad item is
        dropped alone and noted without its value.  ``pkey``: whose list of parts counts (this project's)."""
        out = {"topics": [], "related": [], "candidates": [], "artifact_refs": [], "tags": [], "parts": [],
               "short_title": self._short_title(index, action)}
        own = set(own)
        parts = action.get("parts")
        if parts is not None and not isinstance(parts, list):
            self._drop(index, "parts", "list", "not-a-list")
            parts = []
        if parts:
            con = self.mem.get_con()
            try:
                names = structure.part_names(structure.part_list(self.mem, con, pkey or self.pkey))
            finally:
                con.close()
            for given in parts:
                name = names.get(structure.part_key(given))
                if name in out["parts"]:
                    continue
                if name and len(out["parts"]) < structure.MAX_PARTS:
                    out["parts"].append(name)
                else:
                    self._drop(index, "parts", "part", "per-action-cap" if name else "not-in-list")
        why = action.get("search_only")
        if why in SEARCH_ONLY_REASONS and rtype not in SEARCH_ONLY_NEVER:
            out["tags"].append(SEARCH_ONLY_TAG + why)
        elif why not in (None, "", False):
            self._drop(index, "search_only", "reason", "type" if why in SEARCH_ONLY_REASONS else "invalid")
        raw = action.get("topics")
        if raw is not None and not isinstance(raw, list):
            self._drop(index, "topics", "list", "not-a-list")
            raw = []
        keys = set()
        for topic in raw or []:
            why = structure.topic_problem(topic, rtype=rtype, project_key=self.pkey)
            if not why and len(out["topics"]) >= structure.MAX_TOPICS_PER_ACTION:
                why = "per-action-cap"
            if why:
                self._drop(index, "topics", "topic", why)
                continue
            clean = " ".join(topic.split())
            if clean.casefold() not in keys:
                keys.add(clean.casefold())
                out["topics"].append(clean)
        wanted = [(field, action.get(field), cap) for field, cap in
                  (("related", structure.MAX_RELATED), ("candidates", structure.MAX_CANDIDATES))]
        if any(value is not None for _f, value, _c in wanted):
            con = self.mem.get_con()
            try:
                for field, value, cap in wanted:
                    if value is not None and not isinstance(value, list):
                        self._drop(index, field, "list", "not-a-list")
                        continue
                    for target in value or []:
                        why = self._link_problem(con, target, own)
                        if not why and target in out[field]:
                            continue
                        if not why and len(out[field]) >= cap:
                            why = "per-action-cap"
                        if why:
                            self._drop(index, field, "id", why)
                            continue
                        out[field].append(target)
            finally:
                con.close()
        refs = action.get("artifact_refs")
        if refs is not None and not isinstance(refs, list):
            self._drop(index, "artifact_refs", "list", "not-a-list")
            refs = []
        for ref in refs or []:
            if not isinstance(ref, str) or not ref.strip() or len(ref) > 200:
                self._drop(index, "artifact_refs", "ref", "invalid")
            elif len(out["artifact_refs"]) >= structure.MAX_ARTIFACT_REFS:
                self._drop(index, "artifact_refs", "ref", "per-action-cap")
            elif ref not in out["artifact_refs"]:
                out["artifact_refs"].append(ref)
        return out

    def _short_title(self, index, action: dict) -> str:
        """The short title given for this record, "" for none or one that is not kept (noted)."""
        given = action.get("short_title")
        why = "" if given in (None, "") else structure.title_problem(self.mem, given)
        if why:
            self._drop(index, "short_title", "title", why)
        return "" if why or not given else given

    def _titles_to_new_ref(self, actions: list) -> list:
        """``actions`` with the short title of a ``supersede`` by ``new_ref`` on the ``add`` that makes the new
        record, when that gives none it can keep; the first one counts, and one not taken is noted."""
        out = list(actions)
        makers = {str(a["new_ref"]): at for at, a in enumerate(actions)
                  if isinstance(a, dict) and a.get("kind") == "add" and a.get("new_ref")}
        for index, action in enumerate(actions):
            if not isinstance(action, dict) or action.get("kind") != "supersede" or action.get("body"):
                continue
            at = makers.get(str(action.get("new_ref")))
            title = self._short_title(index, action) if at is not None else ""  # without its add it is refused whole
            if not title:
                continue
            held = self._short_title(at, out[at])
            if not held:
                out[at] = {**out[at], "short_title": title}
            elif held.split() != title.split():
                self._drop(index, "short_title", "title", "new-ref-has-one")
        return out

    def _inherit(self, old_ids, routing=None):
        """What a replacement carries from the records it replaces (memory-system D-90): routing labels
        first (the one record's own, or the label set ``routing`` of a split group), then their authored
        subject topics, artifact refs and explicit links.  Only records that pass the target check and
        the current-read fence are read.  ``None`` when the routing labels alone overflow the capsule."""
        mem = self.mem
        labels, subjects, refs, links = list(routing or []), [], [], []
        con = mem.get_con()
        try:
            for old in old_ids:
                if _target_problem(mem, con, old, self.pkey) or structure.exclusion_reason(mem, con, old, self.pkey):
                    continue
                row = con.execute("SELECT topics, artifact_refs, links FROM records WHERE id=?", (old,)).fetchone()
                if row is None:
                    continue
                if routing is None:
                    labels += [x for x in structure.routing_labels(row[0]) if x not in labels]
                subjects += [x for x in structure.subject_topics(row[0])
                             if x.casefold() not in {s.casefold() for s in subjects}]
                refs += [x for x in mem._normalize_capsule_list(row[1]) if x not in refs]
                parts = structure.split_links(row[2])
                links += [structure.RELATED + x for x in parts["related"] if structure.RELATED + x not in links]
                links += [x for x in parts["bare"] if x not in links]
        finally:
            con.close()
        if len(labels) > CAPSULE_TOPICS_MAX:
            return None
        topics = labels + subjects[:CAPSULE_TOPICS_MAX - len(labels)]
        return {"topics": topics, "refs": refs, "links": links}

    # -- choice records --------------------------------------------------

    def _name_project(self, body: str) -> None:
        """The project's name for a write that nothing refuses any more: a new folder gets its label here (D-96)."""
        self.pkey = td.project_origin(self.mem, self.cwd, seed=self.mem.quality_ok(body)[0])
        self.journal.doc["project_key"] = self.result["project_key"] = self.pkey

    def write_choice(self, payload: dict, pending_path: Optional[Path]) -> None:
        mem = self.mem
        found = td.existing_decision(mem, payload, self.pkey)
        if found:
            self.result["skipped"].append({"kind": "choice", "reason": "source-exists", "id": found})
            if pending_path:
                td.discard_pending(pending_path)
            return
        self._name_project(td.decision_body(payload))
        op = self.journal.intent(op="add", source=payload["source"], tier=td.DECISION_TIER,
                                 type=td.DECISION_TYPE, via="choice")
        status, rid = td.write_decision(mem, payload, self.pkey)
        if status != "written":
            self.journal.drop(op)
            self.result["skipped"].append({"kind": "choice", "reason": "duplicate" if status == "skipped"
                                           else "quality", "id": rid})
        else:
            con = mem.get_con()
            try:
                self.journal.done(op, id=rid, after=_digest(con, rid))
            finally:
                con.close()
            self.result["choice_added"].append(rid)
        if pending_path:
            td.discard_pending(pending_path)

    # -- model actions ----------------------------------------------------

    def _common_problem(self, action: dict) -> str:
        """Why this action may not write or change a rule of every project, else ''.  One key for a new
        rule and a change (memory-system D-89): a durable preference, said by the user directly, in a
        line surely their own that its text comes from; a change also names a rule the input offered that
        nobody has touched since."""
        mem, old_id = self.mem, action.get("old_id") if action["kind"] == "supersede" else None
        con = mem.get_con()
        try:
            old = _row(con, old_id) if old_id else None
            tier = action.get("tier") or (old[1] if old else "working")
            rtype = action.get("type") or (old[3] if old else "lesson")
            if not action.get("body"):
                return "body-missing"
            if (tier, rtype) != ("durable", "preference"):
                return "not-a-preference"
            if action.get("origin") != "direct":
                return "not-direct"
            if not _user_said(self.input_doc, action.get("evidence"), own=True)[0]:
                return "not-surely-own-words"
            lines, others = _typed_and_others(self.input_doc, action["evidence"])
            rule = f"{action.get('headline') or ''} {action['body']}"
            kept = old[13] if old and old_id in self.common_ok else ""
            if not any(_from_line(mem, rule, line, others, kept) for line in lines):
                return "body-not-from-that-line"
            if not old_id:
                return ""
            if old_id not in self.common_ok:
                return "target-not-in-input"
            if structure.common_exclusion(mem, con, old_id):
                return "target-not-current"  # gone, retired, or in an exchange conflict since the input was read
            # A keyed rule changes by the time its words were said; any other only as the worker read it.
            keyed = old[3] == "preference" and str(_source_of(mem, old_id) or "").startswith("pref:")
            return "" if keyed or structure.record_basis(con, old_id) == self.bases.get(old_id) else "target-changed"
        finally:
            con.close()

    def _scoped(self, index: int, action: dict) -> tuple:
        """``(action, scope)``.  An action for every project that ``_common_problem`` refuses, or one that
        names a common rule without asking for every project, becomes this project's own write; the common
        rule stays as it is."""
        asked = action.get("scope") == GLOBAL
        if not asked and not (action["kind"] == "supersede" and action["old_id"] in self.common_ok):
            return action, "project"
        why = self._common_problem(action) if asked else "scope-not-global"
        if not why:
            # Two projects may pick one name for two rules, so a name never finds a common rule: its id does.
            left_out = ("source_key",) if action["kind"] == "add" else ("source_key", "topics")
            return {name: value for name, value in action.items() if name not in left_out}, GLOBAL
        self.result["common_declined"].append({"index": index, "reason": why})
        action = {name: value for name, value in action.items() if name != "scope"}
        if action["kind"] == "supersede" and action.get("body"):
            con = self.mem.get_con()
            try:
                old = _row(con, action["old_id"])
            finally:
                con.close()
            if action["old_id"] in self.common_ok or old and old[2] == GLOBAL:
                tier, rtype = (old[1], old[3]) if old else ("durable", "user-correction")
                action = {"tier": tier, "type": rtype, **action, "kind": "add"}
        return action, "project"

    def _example_problem(self, action: dict) -> str:
        """Check the proposed example's direct user ground and retrieval fields.

        The model judges meaning, including refusals and quotations. The transcript reader
        establishes which lines are marked as the user's own; apply requires one of those lines.
        """
        if action.get("kind") != "add" or action.get("tier") != "durable" or action.get("new_ref"):
            return "example-add-durable-only"
        evidence = action.get("evidence")
        _event, matches = _example_said(self.input_doc, evidence)
        if not matches:
            return "example-evidence-unconfirmed"
        if any(_example_refused(row, evidence["quote"]) for row, _when in matches):
            return "example-refused"
        title = action.get("headline")
        if not isinstance(title, str) or not title.strip() or structure.title_problem(self.mem, title):
            return "example-headline-invalid"
        topics = action.get("topics")
        if not isinstance(topics, list) or not 1 <= len(topics) <= 3:
            return "example-topics-invalid"
        for topic in topics:
            if not isinstance(topic, str) or not AUDIENCE_RE.fullmatch(topic) or topic.startswith("audience:"):
                return "example-topics-invalid"
            if topic.startswith("unit:") and not (HERE.parents[1] / "roles" / "units" / (topic[5:] + ".md")).is_file():
                return "example-topics-invalid"
        if action.get("scope", "project") == GLOBAL:
            scope_evidence = action.get("scope_evidence")
            _scope_event, scopes = _example_said(self.input_doc, scope_evidence)
            if (not scopes or scope_evidence.get("session") != evidence.get("session") or
                    not _example_scope_authorized(action, matches, scopes)):
                return "example-global-unconfirmed"
        return ""

    def _topics_of(self, rid: str) -> list:
        con = self.mem.get_con()
        try:
            return self.mem._normalize_capsule_list(
                con.execute("SELECT topics FROM records WHERE id=?", (rid,)).fetchone()[0])
        finally:
            con.close()

    def _older_words(self, old_id: str, said: Optional[str]) -> str:
        """Why words said at ``said`` may not replace a common rule without a key, else ''."""
        con = self.mem.get_con()
        try:
            tags, created = con.execute("SELECT tags, created FROM records WHERE id=?", (old_id,)).fetchone()
        finally:
            con.close()
        if not said:
            return "preference-order-unknown"
        kept = self.mem._said_of(json.loads(tags or "[]"))
        day = datetime.datetime.fromisoformat(said.replace("Z", "+00:00")).astimezone().date().isoformat()
        return "preference-stale" if (said <= kept if kept else day < (created or "")) else ""

    def _preference(self, action: dict, scope: str = "project"):
        """A durable preference's fields for ``mem.write_preference``, its origin confirmed in this
        batch's input: ``(fields, "")``, else ``(None, reason)``."""
        origin = action.get("origin")
        if origin not in ("direct", "observed"):
            return None, "preference-origin-missing"
        links, times = [], {}
        for name in ("evidence", "approval"):
            if action.get(name) is not None:
                where, times[name] = _user_said(self.input_doc, action[name],
                                                own=scope == GLOBAL and name == "evidence")
                if not where:
                    return None, f"preference-{name}-unconfirmed"
                links.append(f"{name}:{where}")
        need = "evidence" if origin == "direct" else "approval"  # the same ground mem.write_preference keeps
        if not any(item.startswith(need + ":") for item in links):
            return None, f"preference-{need}-unconfirmed"
        # A citation names the quote, so all matching occurrences must agree on its time.
        said = {self.mem.said_time(at) if isinstance(at, str) and at else None for at in times[need]}
        topics = action.get("topics") or []
        if not isinstance(topics, list) or len(topics) > 8 or not all(
                isinstance(t, str) and AUDIENCE_RE.match(t) for t in topics):
            return None, "topics-invalid"
        subject = action.get("source_key") or action["body"]
        return {"tags": ["preference-origin:" + origin], "links": links, "topics": topics, "subject": subject,
                "said": said.pop() if len(said) == 1 else None, "scope": scope,
                "source": self.mem.preference_source(scope, _origin(scope, self.pkey), topics, subject)}, ""

    def _kept_key(self, action: dict, pref: dict):
        """For a body ``supersede`` of a kept rule: ``(old_id, "")`` when it names that rule, the parts it
        leaves out (subject, audience) taken from ``old_id``; ``(None, "")`` when it names another rule
        (``pref`` then holds that rule's key); ``(None, reason)`` when the key cannot be known. A rule's
        subject is kept only in its hashed source, so an omitted subject is known only as the old one."""
        mem, old_id = self.mem, action["old_id"]
        where = pref["scope"], _origin(pref["scope"], self.pkey)
        con = mem.get_con()
        try:
            source, topics = con.execute("SELECT source, topics FROM records WHERE id=?", (old_id,)).fetchone()
        finally:
            con.close()
        old_topics = json.loads(topics or "[]")
        given = action.get("topics") or old_topics
        audience = mem.preference_source(*where, given, "") == mem.preference_source(*where, old_topics, "")
        if action.get("source_key"):
            named = mem.preference_source(*where, given, action["source_key"])
            if named != source and not action.get("topics"):
                # A manual write may have stored a field and/or unit from the session
                # for delivery. Only the exact original key proves the subject matches.
                for implicit in (("field:",), ("unit:",), ("field:", "unit:")):
                    stated = [t for t in old_topics if not t.strip().casefold().startswith(implicit)]
                    if mem.preference_source(*where, stated, action["source_key"]) == source:
                        return old_id, ""
        elif audience:
            named = source
        else:
            return None, "preference-key-unknown"  # another audience, and the subject only the old hash knows
        if named == source:
            return old_id, ""
        pref.update(source=named, topics=given, subject=action["source_key"])
        return None, ""

    def _write_preference(self, action: dict, pref: dict, label: str, target: Optional[str] = None,
                          room: int = 1):
        """The one keyed preference write: a new rule (journal ``add``; only with ``room`` left among the
        batch's new records) or the kept rule — found by its key, or ``target`` named by a ``supersede`` —
        when these direct words were said after it (journal ``update`` with what it replaces). The
        journal holds the exact state the write will store before it runs; the write checks inside its
        transaction that the rule is still what was read here, and links ``tidy-batch:<id>`` →
        ``((rid, op, "added"|"updated"), "")``, else ``(None, reason)``."""
        mem, scope = self.mem, pref["scope"]
        origin = _origin(scope, self.pkey)
        con = mem.get_con()
        try:
            found = target or mem.find_by_source("durable", scope, "preference", pref["source"], origin, con)
            same = None if found or scope != GLOBAL else mem.find_dup(
                "durable", scope, mem.sanitize(action["body"])[0], origin, con=con, rtype="preference")
            before = _state(con, found) if found else None
            source = (con.execute("SELECT source FROM records WHERE id=?", (found,)).fetchone() or [None])[0] \
                if found else pref["source"]
        finally:
            con.close()
        if same and same != action.get("old_id"):
            return None, "duplicate"  # another project's session already keeps these very words for all
        if not found and room <= 0:
            return None, "over-budget"
        if scope != GLOBAL:  # a rule of every project names no folder
            self._name_project(action["body"])
            origin = self.pkey
        links = pref["links"] + ["tidy-batch:" + self.batch_id]
        place = {"scope": scope} if scope == GLOBAL else {}
        if found:
            op = self.journal.intent(op="update", id=found, source=source, before=before,
                                     body_sha=_sha(mem.sanitize(action["body"])[0]), planned=None, **place)
        else:
            source = mem.preference_source(scope, origin, pref["topics"], pref["subject"])  # holds the name
            op = self.journal.intent(op="add", source=source, tier="durable", type="preference", via=label,
                                     planned=None, **place)  # filled just before the write; still None: never written
        keep = {"strength": before["strength"], "delivery_state": before["delivery_state"]} if found else {}

        def plan(planned):
            op["planned"] = _rule({**planned, "status": "active", **keep})
            self.journal.flush()

        def journal_write(con, operation_id):
            # Capture the actual address, including an older store's chosen ID,
            # while no other writer can replace this operation.
            rid = found or mem.find_by_source("durable", scope, "preference", source, origin, con)
            if not rid:
                raise ApplyError("preference address missing during write")
            op.update(id=rid, after=_digest(con, rid), write_op=operation_id,
                      applied_sha={rid: _undo_state_sha(mem._record_state(con, rid))})
            self.journal.flush()
            self._title_written(con, rid, pref.get("short_title") or "", scope)

        rid, outcome = mem.write_preference(
            scope, action["body"], cwd_origin=origin, tags=pref["tags"], links=links,
            topics=None if found else pref["topics"], subject=pref["subject"], said=pref["said"], ordered=True,
            prior=[before["body"], before["tags"], before["links"]] if found else False,
            key=(source, found) if found else None, on_plan=plan, before_commit=journal_write, quiet=True,
            journal_action="tidy-" + label, journal_insert_only=not found, journal_actor=ACTOR, journal_cwd=self.cwd,
            headline=action.get("headline") if isinstance(action.get("headline"), str) else None)
        if not rid or outcome not in (("updated", "refreshed") if found else ("written",)):
            self.journal.drop(op)
            return None, {"written": "source-exists", "unchanged": "source-exists", "quality": "quality",
                          "pending-protected": "pending-protected", "flagged": "flagged"}.get(
                outcome, "preference-" + outcome)
        self.journal.done(op, written=op["planned"])
        if scope == GLOBAL and rid not in self.result["common"]:
            self.result["common"].append(rid)
        return (rid, op, "updated" if found else "added"), ""

    def _same_body_others(self, con, tier: str, body: str, allowed: set, labels=None,
                          rtype: str = "", scope: str = "project", headline: str = "", case_links=(),
                          exact_case_title: bool = False) -> bool:
        """Another active record of this project and tier holds the same text (siblings ``allowed``).
        For one representative of a split correction (``labels`` given) only a record of the same
        routing-label set counts: the same text in another scope is that scope's own record."""
        words = body.split()
        wanted = None if labels is None else {x.casefold() for x in labels}
        for meta, held in self.mem.db_iter_records(con, "tier=? AND scope=? AND status='active' AND cwd_origin=?",
                                                   [tier, scope, _origin(scope, self.pkey)]):
            if (meta["type"] == "personal-example") != (rtype == "personal-example"):
                continue
            if meta["id"] in allowed:
                continue
            if rtype == "personal-example" and any(link in meta.get("links", []) for link in case_links):
                old_title = meta.get("headline") or ""
                title_matches = " ".join(headline.split()).casefold() == " ".join(old_title.split()).casefold()
                if (not exact_case_title or title_matches) and _same_example(headline, body, old_title, held):
                    return True
            if held.split() == words:
                if wanted is None or {x.casefold() for x in structure.routing_labels(meta.get("topics"))} == wanted:
                    return True
        return False

    def _new_record(self, action: dict, tier: str, rtype: str, source: str, label: str, inherit=(),
                    fields: Optional[dict] = None, routing=None, record_id: Optional[str] = None,
                    siblings: Optional[set] = None, index=None, split_scope: bool = False,
                    scope: str = "project", source_candidates=(), case_link: str = "", case_links=(),
                    exact_case_title: bool = False):
        mem = self.mem
        body = action["body"]
        origin = _origin(scope, self.pkey)
        fields = fields or {"topics": [], "related": [], "candidates": [], "artifact_refs": [], "tags": [], "parts": [],
                            "short_title": ""}
        op = None
        reason = "quality"
        carried = {"topics": list(routing or []), "refs": [], "links": []}
        if inherit:
            carried = self._inherit(inherit, routing)
            if carried is None:
                return None, "routing-labels-overflow"
        elif routing and len(routing) > CAPSULE_TOPICS_MAX:
            return None, "routing-labels-overflow"
        links = [structure.RELATED + rid for rid in fields["related"]]
        links += [x for x in carried["links"] if x not in links]
        if case_link:
            links.append(case_link)
        refs = list(fields["artifact_refs"]) + [x for x in carried["refs"] if x not in fields["artifact_refs"]]
        topics = carried["topics"]
        stale: list = []
        inferred: dict = {}
        sources = [old for old in inherit]

        def guard(con):
            nonlocal reason
            # The records it replaces are checked again under the writer lock (D-90).
            for old in sources:
                if _target_problem(mem, con, old, self.pkey) or structure.exclusion_reason(mem, con, old, self.pkey):
                    reason = "inherit-source-changed"
                    return True
            # A competing write may already own this source or body. Decide
            # under the writer lock before an upsert or reinforcement can run.
            if any(mem.find_by_source(tier, scope, rtype, candidate, origin, con)
                   for candidate in (source, *source_candidates)):
                reason = "source-exists"
                return True
            if self._same_body_others(con, tier, mem.sanitize(body)[0], siblings or set(),
                                      labels=routing if siblings is not None and split_scope else None,
                                      rtype=rtype, scope=scope, headline=action.get("headline") or "",
                                      case_links=case_links, exact_case_title=exact_case_title):
                reason = "duplicate"
                return True
            # An explicit link whose target changed after the worker read it is dropped alone.
            for item in list(links):
                if item.startswith(structure.RELATED) and item not in carried["links"]:
                    target = item[len(structure.RELATED):]
                    if structure.record_basis(con, target) != self.bases.get(target):
                        links.remove(item)
                        stale.append(target)
            return False

        def journal_write(con, operation_id):
            nonlocal op
            # Only an actual insertion has an operation for recovery to adopt.
            rid = mem.find_by_source(tier, scope, rtype, source, origin, con)
            if not rid:
                raise ApplyError("tidy add address missing during write")
            op = self.journal.intent(op="add", source=source, tier=tier, type=rtype, via=label, scope=scope,
                                     id=rid, after=_digest(con, rid), write_op=operation_id,
                                     applied_sha={rid: _undo_state_sha(mem._record_state(con, rid))})
            if fields["topics"] or fields["candidates"]:
                # The worker's inferred classification: the local table, same transaction (D-89).
                structure.ensure_tables(con)
                inferred.update(structure.add_inferred(
                    con, rid, self.batch_id, project_key=self.pkey, mode=self.mode,
                    basis=structure.record_basis(con, rid), topics=fields["topics"],
                    candidates=fields["candidates"], target_bases=self.bases,
                    authored=structure.subject_topics(topics)))
            if fields["parts"]:
                filed = structure.add_parts(mem, con, rid, self.batch_id, project_key=self.pkey, mode=self.mode,
                                            basis=structure.record_basis(con, rid), parts=fields["parts"])
                why = [("parts", filed["error"])] if filed["error"] else filed["dropped"]
                inferred.update(parts=filed["parts"], dropped=(inferred.get("dropped") or []) + why)
            why = self._title_written(con, rid, fields["short_title"])
            inferred["dropped"] = [*(inferred.get("dropped") or ()), *why]

        report: dict = {}
        if scope == "project":
            self._name_project(body)
        # Naming a new project can change its key. Closures above use this final origin.
        origin = _origin(scope, self.pkey)
        rid = mem.write_record(tier, scope, rtype, body, cwd_origin=origin, source=source, quiet=True,
                               journal_action="tidy-" + label, journal_insert_only=True, journal_actor=ACTOR,
                               maker=self._maker(inherit),
                               journal_cwd=self.cwd, guard=guard, before_commit=journal_write,
                               dedup_body=False, topics=topics or None, links=links or None,
                               artifact_refs=refs or None, record_id=record_id, tags=fields["tags"] or None,
                               retry_guard=not self.reapply, report=report,
                               headline=action.get("headline") if isinstance(action.get("headline"), str) else None)
        if report.get("status") in ("historical-retry", "stale-retry"):
            return None, "historical-retry"
        if not rid or op is None:
            return None, reason
        self.journal.done(op)
        for target in stale:
            self._drop(index, "related", "id", "stale-target")
        for _field, why in inferred.get("dropped") or ():
            if why != "already-present":
                self._drop(index, _field, VALUE_KINDS[_field], why)
        self.result["candidate_links"] += len(inferred.get("candidates") or ())
        self.result["parts"] += len(inferred.get("parts") or ())
        if sources:
            self.inherited.update(sources)
        return (rid, op), ""

    def _title_written(self, con, rid: str, title: str, scope: str = "project") -> list:
        """The short title of a record this batch just wrote, in the same transaction (its shape is checked)
        → ``[(field, why)]`` when it is not kept."""
        if not title:
            return []
        named = structure.add_title(
            self.mem, con, rid, self.batch_id, project_key=_origin(scope, self.pkey), mode=self.mode,
            basis=structure.record_basis(con, rid), title=title)
        self.result["titles"] += bool(named["title"])
        return named["dropped"]

    def _maker(self, replaced=()) -> str:
        """The writer of an obligation this batch writes: for a replacement the one the replaced records
        name, for a new record the tidied window. "" when it cannot be told (replaced records naming none
        or several, several windows read at a seat that windows share, the identity module unreadable)."""
        try:
            import session_identity
            if replaced:
                con = self.mem.get_con()
                try:
                    marks = ",".join("?" * len(replaced))
                    rows = con.execute(f"SELECT entities FROM records WHERE id IN ({marks})",
                                       list(replaced)).fetchall()
                finally:
                    con.close()
                held = {session_identity.maker_of(json.loads(row[0] or "[]")) for row in rows} - {None}
                return session_identity.maker_entity(*held.pop()) if len(held) == 1 else ""
            doc = self.input_doc or {}
            window = doc.get("caller")
            if (doc.get("seat") or {}).get("kind") not in ("pane", "native"):
                read = [entry for entry in doc.get("sessions") or [] if isinstance(entry, dict)]
                if read:
                    window = read[0] if len(read) == 1 else None
            if not isinstance(window, dict):
                return ""
            return session_identity.maker_entity(str(window.get("harness") or ""), str(window.get("sid") or ""))
        except Exception:  # the writer is optional; the record is written without it
            return ""

    def _classify(self, index: int, action: dict) -> None:
        """Inferred topics, candidates, parts and the short title of one offered record: the local tables only
        (D-89, D-91, D-99).  A record of every project the input asks a part for gets that alone (D-104)."""
        mem = self.mem
        rid = action["record_id"]
        pkey, fill = (GLOBAL, "parts") if rid in self.common_unfiled else (self.pkey, self.fill)
        if fill:  # these records keep what they have of the rest
            for name, value_kind in (("topics", "list"), ("candidates", "list"), ("related", "list"),
                                     ("parts", "list"), ("short_title", "title")):
                if name != {"parts": "parts", "titles": "short_title"}[fill]:
                    if action.get(name):
                        self._drop(index, name, value_kind, f"{fill}-only-batch")
                    action = {**action, name: None}

        def reject(reason, outcome="rejected"):
            self.result["rejected"].append({"index": index, "kind": "classify", "reason": reason})
            if outcome and rid in self.review_targets_set:
                self.review.setdefault(rid, outcome)

        if not self.input_doc:
            return reject("input-missing", None)
        if rid not in self.classify_ok | self.common_unfiled:
            return reject("not-in-input", None)
        if rid in self.old_used or rid in self.inherited:
            return reject("target-used-in-batch", None)
        basis = self.bases.get(rid)
        if not basis:
            return reject("no-basis")

        def guard(con):
            return _target_problem(mem, con, rid, pkey) or (
                self._listed_problem(con, {"record_id": rid, "basis": basis}) if fill == "titles"
                else structure.part_problem(mem, con, rid, pkey) if fill == "parts"
                else structure.classify_problem(mem, con, rid, pkey))

        con = mem.get_con()
        try:
            problem = guard(con)
            row = con.execute("SELECT type FROM records WHERE id=?", (rid,)).fetchone()
        finally:
            con.close()
        if problem:
            return reject(problem)
        self.old_used.add(rid)
        candidates = []
        for name in ("candidates", "related"):  # classify makes no explicit link: related counts as a candidate
            value = action.get(name)
            if isinstance(value, list):
                candidates += [x for x in value if x not in candidates]
        fields = self._structure_fields(index, {"topics": action.get("topics"), "candidates": candidates,
                                                "parts": action.get("parts"), "short_title": action.get("short_title")},
                                        row[0] if row else "", own={rid}, pkey=pkey)
        if not action.get("parts"):
            self.part_review[rid] = "unclassified"  # looked at, and none of the parts named
        if not any(fields[name] for name in ("topics", "candidates", "parts", "short_title")):
            return reject("nothing-valid")
        res = mem.structure_write(self.batch_id, rid, project_key=pkey, mode=self.mode, basis=basis,
                                  topics=fields["topics"], candidates=fields["candidates"],
                                  target_bases=self.bases, guard=guard, parts=fields["parts"],
                                  short_title=fields["short_title"])
        if res.get("error"):
            return reject(res["error"])
        for field, why in res.get("dropped") or ():
            if why != "already-present":
                self._drop(index, field, VALUE_KINDS[field], why)
        if rid in self.review_targets_set:
            self.review[rid] = "classified" if fields["topics"] or fields["candidates"] else "unclassified"
        if fields["parts"]:
            self.part_review[rid] = "classified"
        self.result["parts"] += len(res["parts"])
        if res["title"]:
            self.result["titles"] += 1
            self.title_review[rid] = "classified"
        if not res["topics"] and not res["candidates"] and not res["parts"]:
            if not res["title"]:
                self.result["skipped"].append({"kind": "classify", "reason": "unchanged", "index": index})
            return None
        self.result["classified"].append(rid)
        self.result["candidate_links"] += len(res["candidates"])
        return None

    def _duplicate_plans(self, actions: list) -> dict:
        """``new_ref`` → how an ``add`` that several supersedes point at is handled (D-90): a pure
        consolidation (text equal to a member's) or members of different text are refused; otherwise
        the members passing the fence are split by routing-label set."""
        mem = self.mem
        members: dict = {}
        for action in actions:
            if (isinstance(action, dict) and action.get("kind") == "supersede" and isinstance(action.get("new_ref"), str)
                    and action["new_ref"] and isinstance(action.get("old_id"), str)):
                members.setdefault(action["new_ref"], []).append(action["old_id"])
        plans: dict = {}
        con = mem.get_con()
        try:
            for action in actions:
                if not (isinstance(action, dict) and action.get("kind") == "add" and action.get("new_ref")
                        and action.get("duplicate_group") in (None, "") and isinstance(action.get("body"), str)):
                    continue
                ref = str(action["new_ref"])
                if ref not in members or (action.get("tier"), action.get("type")) == ("durable", "preference"):
                    continue
                ok, bodies, labels = [], {}, {}
                for old in dict.fromkeys(members[ref]):
                    if _target_problem(mem, con, old, self.pkey) or structure.exclusion_reason(mem, con, old, self.pkey):
                        continue
                    row = con.execute("SELECT body, topics, type FROM records WHERE id=?", (old,)).fetchone()
                    if row is None or row[2] == "preference":
                        continue
                    ok.append(old)
                    bodies[old] = mem._retry_text(row[0])
                    labels[old] = tuple(structure.routing_labels(row[1]))
                if not ok:
                    continue  # no member can be replaced: the add stands alone, the supersedes are refused
                text = mem._retry_text(mem.sanitize(action["body"])[0])
                if any(value == text for value in bodies.values()):
                    plans[ref] = {"refuse": "duplicate-consolidation-retired"}
                elif len(set(bodies.values())) > 1:
                    plans[ref] = {"refuse": "duplicate-bodies-differ"}
                else:
                    sets: dict = {}
                    for old in ok:
                        key = tuple(sorted({x.casefold(): x for x in labels[old]}.values(), key=str.casefold))
                        sets.setdefault(key, []).append(old)
                    plans[ref] = {"sets": sorted(sets.items(), key=lambda kv: [x.casefold() for x in kv[0]]),
                                  "body_sha": {old: _sha(bodies[old]) for old in ok}, "members": set(ok),
                                  "rep": {}}
        finally:
            con.close()
        return plans

    def _write_representatives(self, index: int, action: dict, plan: dict, tier: str, rtype: str, source: str,
                               fields: dict, remaining: int) -> int:
        """One representative per routing-label set of a correction (D-90); returns how many were written."""
        mem = self.mem
        sets = plan["sets"]
        if remaining < len(sets):
            self.result["discarded_over_budget"] += len(sets)
            plan["refuse"] = "deferred-over-budget"
            return 0
        split = len(sets) > 1
        written, siblings, first_id = 0, set(), None
        body = mem.sanitize(action["body"])[0]
        for k, (labels, olds) in enumerate(sets, start=1):
            part_source = f"{source}:part-{k}" if split else source
            record_id = None
            if split:
                con = mem.get_con()
                try:
                    held = con.execute("SELECT id FROM records WHERE source=? AND tier=? AND scope='project' AND type=? "
                                       "AND cwd_origin=? ORDER BY rowid DESC LIMIT 1",
                                       (part_source, tier, rtype, self.pkey)).fetchone()
                finally:
                    con.close()
                if first_id is None:
                    first_id = mem.default_record_id(tier, "project", rtype, body, self.pkey)
                record_id = held[0] if held else first_id
            made, why = self._new_record(action, tier, rtype, part_source, "add", inherit=olds, fields=fields,
                                         routing=list(labels), record_id=record_id, siblings=siblings, index=index,
                                         split_scope=split)
            if made is None:
                self.result["skipped"].append({"kind": "add", "reason": why, "index": index, "set": k})
                for old in olds:
                    plan["rep"][old] = (None, why)
                continue
            rid = made[0]
            siblings.add(rid)
            written += 1
            self.result["added"].append(rid)
            for old in olds:
                plan["rep"][old] = (rid, "")
        if split and written:
            self.result["split_groups"] += 1
        return written

    def apply_actions(self, actions: list, budget: int, block_reason: Optional[str]) -> None:
        mem = self.mem
        seen_sources: set = set()
        groups: list = []
        refs: dict = {}
        remaining = budget
        old_used = self.old_used
        self.review_targets_set = set(self.review_targets())
        retired = {str(a["new_ref"]) for a in actions if isinstance(a, dict) and a.get("kind") == "add"
                   and a.get("duplicate_group") not in (None, "") and a.get("new_ref")}
        if self.mode == "conversation" and not block_reason:
            actions = self._titles_to_new_ref(actions)
        plans = self._duplicate_plans(actions)
        classify_seen = 0
        for index, action in enumerate(actions):
            kind = action.get("kind") if isinstance(action, dict) else None
            reason = block_reason or _validate_static(index, action, seen_sources, groups, self.mode)
            if not reason and kind == "supersede" and action.get("new_ref") in retired:
                reason = "duplicate-consolidation-retired"
            if not reason and kind == "classify":
                classify_seen += 1
                if classify_seen > MAX_CLASSIFY:
                    reason = "classify-limit"
                    self.over_cap.add(action["record_id"])
            if reason:
                self.result["rejected"].append({"index": index, "kind": kind, "reason": reason})
                continue
            if kind == "classify":
                self._classify(index, action)
                continue
            if kind == "supersede":
                con = mem.get_con()
                try:
                    target = _row(con, action["old_id"])
                finally:
                    con.close()
                if target and target[3] == "personal-example":
                    self.result["rejected"].append({"index": index, "kind": kind,
                                                    "reason": "personal-example-protected"})
                    continue
            scope = "project"
            is_example = kind == "add" and action.get("type") == "personal-example"
            if is_example:
                why = self._example_problem(action)
                if why:
                    self.result["rejected"].append({"index": index, "kind": kind, "reason": why})
                    continue
                scope = action.get("scope", "project")
            elif kind in ("add", "supersede"):
                action, scope = self._scoped(index, action)
                kind = action["kind"]
            plan = plans.get(str(action.get("new_ref"))) if action.get("new_ref") else None
            if plan and plan.get("refuse") and kind in ("add", "supersede"):
                self.result["rejected"].append({"index": index, "kind": kind, "reason": plan["refuse"]})
                continue
            con = mem.get_con()
            try:
                old_row = _row(con, action["old_id"]) if kind == "supersede" else None
                # A supersede of a kept preference with its own body is that rule's ordered update in place,
                # so the same rule may be named again later in the batch.
                keyed = bool(old_row) and old_row[3] == "preference" and str((con.execute(
                    "SELECT source FROM records WHERE id=?", (action["old_id"],)).fetchone() or [""])[0]
                    ).startswith("pref:")
                problem = ""
                if kind == "supersede":
                    problem = ("old-used-in-batch" if action["old_id"] in old_used and not (
                        keyed and not action.get("new_ref")) else "" if scope == GLOBAL
                        else _target_problem(mem, con, action["old_id"], self.pkey))
                    if not problem and not keyed and scope != GLOBAL:
                        # A record a replacement reads from must pass the current-read fence (D-90).
                        problem = structure.exclusion_reason(mem, con, action["old_id"], self.pkey)
                elif kind == "reinforce":
                    problem = ("target-used-in-batch" if action["target_id"] in old_used | self.inherited
                               else _target_problem(mem, con, action["target_id"], self.pkey))
                if problem:
                    self.result["rejected"].append({"index": index, "kind": kind, "reason": problem})
                    continue
            finally:
                con.close()
            if kind == "reinforce":
                self._reinforce(index, action["target_id"])
                old_used.add(action["target_id"])
                continue
            if keyed and action.get("new_ref"):
                # A kept rule changes only through its own id, by words said later (a supersede with a body).
                self.result["rejected"].append({"index": index, "kind": kind, "reason": "preference-keyed"})
                continue
            if kind == "supersede" and action.get("new_ref"):
                if plan:
                    rep, why = plan["rep"].get(action["old_id"], (None, "inherit-source-excluded"))
                    if action["old_id"] not in plan["members"]:
                        why = "inherit-source-excluded"
                    if not rep:
                        self.result["rejected"].append({"index": index, "kind": kind,
                                                        "reason": why or "new-ref-not-created"})
                        continue
                    self._supersede(index, action["old_id"], rep, expect_sha=plan["body_sha"].get(action["old_id"]))
                    old_used.add(action["old_id"])
                    continue
                new_id = refs.get(action["new_ref"])
                if not new_id:
                    self.result["rejected"].append({"index": index, "kind": kind,
                                                    "reason": "new-ref-not-created"})
                    continue
                self._supersede(index, action["old_id"], new_id)
                old_used.add(action["old_id"])
                continue
            if kind == "add":
                tier, rtype = action.get("tier", "working"), action.get("type", "lesson")
            else:
                tier = action.get("tier") or old_row[1]
                rtype = action.get("type") or old_row[3]
                if rtype in FORBIDDEN_TYPES or (keyed and (tier, rtype) != ("durable", "preference")):
                    self.result["rejected"].append({"index": index, "kind": kind, "reason": "type-invalid"})
                    continue
            pref, target = None, None
            if tier == "durable" and rtype == "preference":
                pref, why = self._preference(action, scope)
                if pref is not None and scope == GLOBAL and kind == "supersede" and not keyed:
                    late = self._older_words(action["old_id"], pref["said"])
                    if late:
                        self.result["skipped"].append({"kind": kind, "reason": late, "index": index})
                        continue
                    pref["topics"] = self._topics_of(action["old_id"])  # it reaches whom the old one reached
                    pref["source"] = mem.preference_source(GLOBAL, GLOBAL, pref["topics"], pref["subject"])
                if pref is None:
                    self.result["rejected"].append({"index": index, "kind": kind, "reason": why})
                    continue
                if keyed:
                    target, why = self._kept_key(action, pref)
                    if why:
                        self.result["rejected"].append({"index": index, "kind": kind, "reason": why})
                        continue
                for name, value_kind in (("related", "list"), ("candidates", "list"), ("parts", "list"),
                                         ("search_only", "reason")):
                    if action.get(name):
                        self._drop(index, name, value_kind, "preference")
                pref["short_title"] = self._short_title(index, action)
            if pref is None and remaining <= 0:
                self.result["discarded_over_budget"] += 1
                continue
            # Old keys folded case. Reusing their prefix would still collide
            # when a lowercase variant follows an older mixed-case record.
            source_candidates, case_links, case_link, generic = [], [], "", False
            if is_example:
                source_candidates, case_links, generic = _example_case_parts(
                    self.input_doc, action["evidence"], action["headline"])
                if not source_candidates:
                    self.result["rejected"].append({"index": index, "kind": kind, "reason": "example-evidence-unconfirmed"})
                    continue
                source = source_candidates[0]
                if len(case_links) == 1:
                    case_link = case_links[0]
                if generic:
                    case_links = list(dict.fromkeys(case_links + _example_prior_links(
                        self.input_doc, action["evidence"]["session"])))
            else:
                source = action.get("source_key") or "tidy-add:v2:" + _sha(" ".join(action["body"].split()))[:24]
            fields = None
            if pref is None:
                own = {action["old_id"]} if kind == "supersede" else set()
                fields = self._structure_fields(index, {} if is_example else action, rtype, own=own)
            if pref is None and kind == "add" and plan:
                written = self._write_representatives(index, action, plan, tier, rtype, source, fields, remaining)
                remaining -= written
                continue
            if pref:
                made, why = self._write_preference(action, pref, kind, target, remaining)
            else:
                inherit = [action["old_id"]] if kind == "supersede" else []
                made, why = self._new_record(action, tier, rtype, source, kind, inherit=inherit, fields=fields,
                                             routing=action["topics"] if is_example else None,
                                             scope=scope if is_example else "project", source_candidates=source_candidates,
                                             case_link=case_link, case_links=case_links,
                                             exact_case_title=generic, index=index)
            if made is None and why == "over-budget":
                self.result["discarded_over_budget"] += 1  # a kept rule's change needs no new record
                continue
            if made is None:
                self.result["skipped"].append({"kind": kind, "reason": why, "index": index})
                continue
            rid = made[0]
            if made[2:] == ("updated",):  # the same rule said later: no new record
                self.result["preference_updated"].append(rid)
                continue
            remaining = max(0, remaining - 1)
            if kind == "add" or (pref and keyed and target is None):
                self.result["added"].append(rid)
                if action.get("new_ref"):
                    refs[str(action["new_ref"])] = rid
            else:
                self._supersede(index, action["old_id"], rid, created=True, expect_sha=(
                    _sha(mem._retry_text(old_row[13])) if scope == GLOBAL else None))
                old_used.add(action["old_id"])

    def finish_structure(self, doc: dict) -> None:
        """Results that change nothing (unclassified, suspected conflicts) and the local review rows (D-91)."""
        mem = self.mem
        if not self.input_doc:
            return
        targets = self.review_targets()
        offered = {*targets, *self.common_unfiled}
        for entry in doc.get("unclassified") or []:
            rid = entry.get("record_id") if isinstance(entry, dict) else entry
            if isinstance(rid, str) and rid in offered and rid not in self.result["unclassified"]:
                self.result["unclassified"].append(rid)
                self.review.setdefault(rid, "unclassified")
                self.part_review.setdefault(rid, "unclassified")
                self.title_review.setdefault(rid, "unclassified")
        if self.mode == "structure":
            con = mem.get_con()
            try:
                for entry in doc.get("conflicts") or []:
                    ids = entry.get("ids") if isinstance(entry, dict) else None
                    if (isinstance(ids, list) and len(ids) == 2 and all(isinstance(x, str) for x in ids)
                            and not any(_target_problem(mem, con, x, self.pkey) for x in ids)):
                        self.result["conflict_suspected"].append({"ids": ids})
            finally:
                con.close()
        def rows(review, targets=targets, pkey=self.pkey):
            return [(rid, self.batch_id, pkey, self.mode, self.bases[rid], review.get(rid, "skipped"))
                    for rid in targets if rid not in self.over_cap and self.bases.get(rid)]

        if self.common_unfiled:
            mem.structure_review_write(rows(self.part_review, sorted(self.common_unfiled), GLOBAL),
                                       parts=self.common_parts_offered)
        if self.fill == "titles":
            mem.structure_review_write(rows(self.title_review), titles=True)
            return
        if not self.fill:
            mem.structure_review_write(rows(self.review))
        if self.parts_offered is not None:
            mem.structure_review_write(rows(self.part_review), parts=self.parts_offered)

    def _supersede(self, index: int, old_id: str, new_id: str, created: bool = False,
                   expect_sha: Optional[str] = None) -> None:
        mem = self.mem
        chain = self.journal.doc["ops"]
        target_write = next((step for step in reversed(chain)
                             if step.get("id") == new_id and step["state"] == "done"), None)
        op = None
        changed = False
        member_changed = False

        def guard(con):
            # Linking advances the target's head. Check the original write
            # before the link can obscure another writer's intervening update.
            nonlocal changed, member_changed
            if expect_sha is not None:
                row = con.execute("SELECT body FROM records WHERE id=?", (old_id,)).fetchone()
                if row is None or _sha(mem._retry_text(row[0])) != expect_sha:
                    member_changed = True
                    return True
            changed = target_write is None or not _matches_journal_write(mem, con, target_write, chain)
            return changed

        def journal_write(con, operation_id):
            nonlocal op
            old = _digest(con, old_id)
            retired = mem._record_state(con, old_id)
            op = self.journal.intent(
                op="supersede", old_id=old_id, new_id=new_id, write_op=operation_id,
                **({"scope": GLOBAL} if _op_scope(target_write) == GLOBAL else {}),
                before={**old, "status": "active", "superseded_by": None},
                after={"old": old, "new": _digest(con, new_id)},
                applied_sha={old_id: _undo_state_sha(retired), new_id: _undo_state_sha(mem._record_state(con, new_id))},
                restored_sha=_undo_state_sha({**retired, "status": "active", "superseded_by": None, "canonical_id": old_id}))

        ok, text = _quiet(mem.supersede, old_id, new_id, guard=guard, before_commit=journal_write)
        if not ok and member_changed:
            self.result["rejected"].append({"index": index, "kind": "supersede", "reason": "duplicate-member-changed"})
            return
        if not ok:
            self.result["skipped"].append({"kind": "supersede", "reason": "supersede-refused: " + text[:120],
                                           "index": index})
            if created and target_write and not changed:
                # Cleanup also checks ownership under its own write lock.
                marker = _marker(mem, self.batch_id, self.pkey, self.cwd, _op_scope(target_write))
                if marker:
                    _takedown(mem, new_id, marker, target_write, chain)
            return
        self.journal.done(op)
        if created and new_id in self.result["added"]:
            self.result["added"].remove(new_id)
        self.result["superseded"].append({"old": old_id, "new": new_id})

    # -- a list the user chose ----------------------------------------------

    def apply_list(self, doc: dict) -> None:
        """Every entry of a checked list (``_list_problem``); one that no longer holds is skipped with its reason."""
        answer = doc["answer"]
        self.journal.doc.update(mode=LIST_MODE, answer=answer)
        self._settle_open_steps()
        for index, action in enumerate(doc["actions"]):
            why = (self._list_rule(index, action, f"question:{answer['question']}@{answer['date']}")
                   if action["kind"] == "add" else
                   self._list_place(action) if action["kind"] == "place" else
                   self._list_refile(action) if action["kind"] == "refile" else self._list_reach(action))
            if why:
                self.result["skipped"].append({"kind": action["kind"], "reason": why, "index": index})

    def _settle_open_steps(self) -> None:
        """Decide the steps an earlier run left open before this one writes: an undo would otherwise take what
        this run writes for theirs, and call both changed since. A step that never got its operation's id landed
        only if its record is in use: a batch applied again after its undo finds its own retired records under
        the same link. One that cannot be decided stays open, and the undo says so."""
        con = self.mem.get_con()
        try:
            for op in self.journal.doc["ops"]:
                if op.get("state") != "intent":
                    continue
                landed = _adopt(self.mem, con, op, self.pkey, self.batch_id)
                if op.pop("unsettled", None):
                    continue
                if landed and "write_op" not in op:
                    landed = (_digest(con, op["id"]) or {}).get("status") == "active"
                op["state"] = "done" if landed else "dropped"
        finally:
            con.close()

    def _list_rule(self, index: int, action: dict, ref: str) -> str:
        mem, body, origin = self.mem, action["body"], action["origin"]
        labels = mem.canonical_repo_topics(action.get("topics") or [])
        source = mem.preference_source(GLOBAL, GLOBAL, labels, body)
        con = mem.get_con()
        try:
            if mem.find_by_source("durable", GLOBAL, "preference", source, GLOBAL, con):
                return "source-exists"
        finally:
            con.close()
        tags = [SEARCH_ONLY_TAG + action["search_only"]] if action.get("search_only") else []
        made, why = self._write_preference({"body": body}, {
            "tags": tags + ["preference-origin:" + origin], "topics": labels, "subject": body, "scope": GLOBAL,
            "links": [("evidence:" if origin == "direct" else "approval:") + ref], "said": action.get("said"),
            "source": source, "short_title": self._short_title(index, action)}, "add")
        if made:
            self.result["added"].append(made[0])
        return why

    @staticmethod
    def _listed_problem(con, action: dict) -> str:
        """Why a kept record a list names is not touched any more, else ''."""
        rid = action["record_id"]
        row = _row(con, rid)
        return ("inactive" if row[5] != "active" else "pending-protected" if row[6] == "pending" else
                "type-protected" if row[3] in FORBIDDEN_TYPES else "conflict" if _in_v2_conflict(con, rid) else
                "target-changed" if structure.record_basis(con, rid) != action["basis"] else "")

    def _list_reach(self, action: dict) -> str:
        mem, rid = self.mem, action["record_id"]
        labels = mem.canonical_repo_topics(action.get("topics") or [])
        mark = [SEARCH_ONLY_TAG + action["search_only"]] if action.get("search_only") else []
        gained: dict = {}
        op = None

        def guard(con):
            rtype = _row(con, rid)[3]
            return self._listed_problem(con, action) or (
                "not-a-lesson" if action.get("type") not in (None, rtype) and rtype not in LESSON_TYPES else "")

        def change(tags, topics, rtype):
            held = {t.casefold() for t in topics}
            gained.update(tags=[t for t in mark if t not in tags],
                          topics=[t for t in labels if t.casefold() not in held],
                          type=[rtype, action.get("type") or rtype])
            return tags + gained["tags"], topics + gained["topics"], gained["type"][1]

        def journal_write(operation_id):
            nonlocal op
            op = self.journal.intent(op="reach", id=rid, write_op=operation_id, **gained)

        why = _set_reach(mem, rid, change, "tidy-reach", guard, journal_write)
        if not why:
            self.journal.done(op)
            self.result["reached"].append(rid)
        return why

    def _list_refile(self, action: dict) -> str:
        mem, rid = self.mem, action["record_id"]
        self.journal.flush()  # classification-only actions need an undo record even after interruption
        con = mem.get_con()
        try:
            con.execute("BEGIN IMMEDIATE")
            changes_before = con.total_changes
            row = _row(con, rid)
            owner = GLOBAL if row and row[2] == GLOBAL else self.pkey
            why = _target_problem(mem, con, rid, owner)
            if not why:
                why = self._listed_problem(con, action)
            if not why:
                why = structure.replace_parts(mem, con, rid, self.batch_id, project_key=owner,
                                              basis=action["basis"], parts=action["parts"])
            if why:
                con.rollback()
                return why
            con.commit()
            if con.total_changes != changes_before:
                mem._exchange_mark_dirty(filing=True)
            self.result["parts"] += len(action["parts"])
            return ""
        finally:
            con.close()

    def _list_place(self, action: dict) -> str:
        rid, op, step = action["record_id"], None, {}
        if any(done["op"] == "place" and done["id"] == rid and done["state"] == "done"
               for done in self.journal.doc["ops"]):
            return "unchanged"  # written before this list stopped: its new text is no one else's

        def change(record):
            fields = _moved(self.mem, record, action["old_place"], action["new_place"])
            if not isinstance(fields, str):
                step.update(before={name: record[name] for name in fields}, after=fields)
            return fields

        def journal_write(operation_id):
            nonlocal op
            op = self.journal.intent(op="place", id=rid, write_op=operation_id, **step)

        why = _edit(self.mem, rid, change, "tidy-place", lambda con: self._listed_problem(con, action),
                    journal_write, same_matter=True)
        if not why:
            self.journal.done(op)
            self.result["placed"].append(rid)
        return why

    def _reinforce(self, index: int, rid: str) -> None:
        mem = self.mem
        op = None

        def journal_write(con, before, operation_id):
            nonlocal op
            op = self.journal.intent(op="reinforce", id=rid, before=before, after=_digest(con, rid),
                                     write_op=operation_id, applied_sha={rid: _undo_state_sha(mem._record_state(con, rid))})

        ok, text = _quiet(mem.reinforce, rid, before_commit=journal_write)
        if not ok:
            self.result["skipped"].append({"kind": "reinforce", "reason": "reinforce-refused: " + text[:120],
                                           "index": index})
            return
        self.journal.done(op)
        self.result["reinforced"].append(rid)


def _tidy_line(t, batch: str, text: str) -> str:
    """``[tidy] batch <id>: …``; the session-tidy runner finds the apply summary by ``[tidy]``."""
    return "[tidy] " + t("tidy.apply.batch", batch=batch, text=text)


def summary_line(result: dict) -> str:
    t = st._ui_translator()
    batch = result["batch_id"]
    undo = t("tidy.apply.undo_hint", batch=batch)
    added = len(result["added"]) + len(result["choice_added"])
    updated = len(result["superseded"]) + len(result.get("preference_updated") or [])
    parts = []
    if result["status"] in ("partial", "integrity-violation"):
        done = added + updated + len(result["reinforced"])
        parts.append(t("tidy.apply.partial", count=done) if result["status"] == "partial"
                     else t("tidy.apply.integrity"))
        if result.get("failure"):
            parts.append(str(result["failure"])[:100])
        return _tidy_line(t, batch, " · ".join(parts) + f" — {undo}")
    parts = [t("tidy.apply.added", count=added), t("tidy.apply.updated", count=updated),
             t("tidy.apply.reinforced", count=len(result["reinforced"])),
             t("tidy.apply.skipped", count=len(result["skipped"]))]
    if result["rejected"]:
        parts.append(t("tidy.apply.rejected", count=len(result["rejected"])))
    if result["discarded_over_budget"]:
        parts.append(t("tidy.apply.over_budget", count=result["discarded_over_budget"]))
    if result["choice_over_cap"]:
        parts.append(t("tidy.apply.choice_over_cap", limit=MAX_NEW, count=result["choice_over_cap"]))
    for key, value in (("common", len(result.get("common") or ())), ("reached", len(result.get("reached") or ())),
                       ("placed", len(result.get("placed") or ())),
                       ("classified", len(result.get("classified") or ())), ("parts", result.get("parts") or 0),
                       ("titles", result.get("titles") or 0),
                       ("candidates", result.get("candidate_links") or 0),
                       ("unclassified", len(result.get("unclassified") or ())),
                       ("conflicts", len(result.get("conflict_suspected") or ())),
                       ("dropped", len(result.get("dropped") or ()))):
        if value:
            parts.append(t("tidy.apply." + key, count=value))
    return _tidy_line(t, batch, " · ".join(parts) + f" — {undo}")


def apply_batch(mem, doc: dict, input_doc: Optional[dict], cwd: str, input_digest: Optional[str] = None) -> dict:
    """Apply one batch under the caller's apply lock; return the result document."""
    batch_id = str(doc.get("batch_id") or "")
    if not batch_id:
        batch_id = "b-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()
    if not BATCH_RE.match(batch_id):
        raise ApplyError(f"invalid batch_id: {batch_id!r}")
    listed = doc.get("mode") == LIST_MODE
    problem = _list_problem(mem, doc, input_doc) if listed else ""
    if problem:
        raise ApplyError(problem)
    directory = st.ensure_dir(run_dir(batch_id))
    prior_journal = Journal.load(directory)
    if listed and prior_journal is not None and prior_journal.doc.get("mode") != LIST_MODE:
        raise ApplyError(f"batch {batch_id} is another tidy's; give this list its own batch_id")
    was_undone = prior_journal is not None and bool(prior_journal.doc.get("undone"))
    prior = st.read_json(directory / "result.json")
    reapplying = isinstance(prior, dict) and prior.get("batch_id") == batch_id and prior.get("status") == "applying"
    # A fully applied batch that was undone applies again under the same name:
    # its records are out of use, so the fresh run is a real apply and its
    # journal replaces the old one, so a second undo undoes this run. A batch
    # that stopped halfway is still never replayed (a reinforce must not run
    # twice); every other prior result keeps the already-applied return. A list the
    # user chose holds no such step, so one that stopped halfway goes on where it was:
    # what it already wrote is skipped, and its journal keeps both runs for one undo.
    halfway = isinstance(prior, dict) and prior.get("batch_id") == batch_id and prior.get("status") not in (
        None, "applied", "applying")
    reapply = was_undone and (listed or not halfway)
    if (isinstance(prior, dict) and prior.get("batch_id") == batch_id and not reapply and not reapplying
            and not (listed and halfway)):
        prior["already_applied"] = True
        return prior
    interrupted = None if reapply else prior_journal
    if interrupted is not None and interrupted.doc.get("ops") and not listed:
        result = {"schema_version": SCHEMA, "batch_id": batch_id, "status": "partial",
                  "failure": st._ui_translator()("tidy.apply.interrupted"), "added": [], "choice_added": [],
                  "superseded": [], "reinforced": [], "skipped": [], "rejected": [], "preference_updated": [],
                  "discarded_over_budget": 0, "choice_over_cap": 0, "already_applied": True}
        ops = [op for op in interrupted.doc["ops"] if op.get("state") == "done"]
        result["added"] = [op["id"] for op in ops if op["op"] == "add"]
        result["superseded"] = [{"old": op["old_id"], "new": op["new_id"]} for op in ops if op["op"] == "supersede"]
        result["reinforced"] = [op["id"] for op in ops if op["op"] == "reinforce"]
        result["preference_updated"] = [op["id"] for op in ops if op["op"] == "update"]
        if reapplying:
            result["summary"] = summary_line(result)
            st.atomic_write_json(directory / "result.json", result)
        return result

    pkey = td.project_origin(mem, cwd)
    batch = Batch(mem, batch_id, cwd, pkey, directory)
    batch.input_doc = input_doc if isinstance(input_doc, dict) else {}
    batch.reapply = reapply
    batch.load_structure_input()
    if listed:
        batch.mode, batch.journal = LIST_MODE, interrupted or batch.journal
    batch.result["before"] = _counts(mem)
    block_reason = None
    declared = doc.get("input_digest")
    if declared and input_digest and declared != input_digest:
        block_reason = "input-digest-mismatch"
    actions = doc.get("actions")
    if actions is None:
        actions = []
    if not isinstance(actions, list):
        raise ApplyError("actions must be a list")
    if reapply:
        # Retire the old success before any write can replace its undo journal.
        # Until the first intent, the old undone journal still permits a clean retry.
        st.atomic_write_json(directory / "result.json", {**batch.result, "status": "applying"})
    try:
        # 1. the user's own choices first: from the input, then the waiting folder. A structure
        # batch and a user's list leave the waiting answers to the conversation tidy (D-91).
        pending = [] if batch.mode != "conversation" else [
            (path, payload) for path, payload in td.list_pending()
            if td.project_origin(mem, payload.get("cwd") or cwd) == pkey]
        queue = ([] if batch.mode != "conversation" else
                 [(None, payload) for payload in _choice_payloads(input_doc, cwd)]) + pending
        seen = set()
        for path, payload in queue:
            if payload["source"] in seen:
                if path:
                    td.discard_pending(path)
                continue
            seen.add(payload["source"])
            batch.write_choice(payload, path)
        written = len(batch.result["choice_added"])
        batch.result["choice_over_cap"] = max(0, written - MAX_NEW)
        # 2. the model's actions, with what is left of the ten new records; or the user's list, whole.
        if listed:
            batch.apply_list(doc)
        else:
            batch.apply_actions(actions, max(0, MAX_NEW - written), block_reason)
        # 3. what changes nothing: unclassified, suspected conflicts, and the local review rows.
        if not block_reason:
            batch.finish_structure(doc)
    except ApplyError:
        raise
    except BaseException as exc:  # noqa: BLE001 - stop and report a partial batch
        if isinstance(exc, KeyboardInterrupt):
            raise
        batch.result["status"] = "partial"
        batch.result["failure"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    batch.result["after"] = _counts(mem)
    before, after = batch.result["before"], batch.result["after"]
    if batch.result["status"] == "applied" and (
            after["records"] < before["records"] or after["graveyard"] != before["graveyard"]):
        batch.result["status"] = "integrity-violation"
        batch.result["failure"] = (f"records {before['records']}→{after['records']}, "
                                   f"graveyard {before['graveyard']}→{after['graveyard']}")
    batch.result["finished"] = _now_iso()
    batch.result["summary"] = summary_line(batch.result)
    batch.journal.flush()
    st.atomic_write_json(directory / "result.json", batch.result)
    return batch.result


def apply_command(mem, args) -> int:
    """``mem tidy-apply``: prints one last summary line."""
    previous_cwd = os.getcwd()
    try:
        actions_path = Path(args.actions)
        doc = _read_actions(actions_path)
        input_path = Path(args.input) if args.input else None
        if input_path is None and (actions_path.parent / "input_v1.json").is_file():
            input_path = actions_path.parent / "input_v1.json"
        input_doc, input_digest = None, None
        if input_path is not None:
            try:
                input_doc = json.loads(input_path.read_text(encoding="utf-8"))
                input_digest = _digest_of_file(input_path)
            except (OSError, ValueError) as exc:
                raise ApplyError(f"input file unreadable: {input_path}: {exc}") from exc
            if not isinstance(input_doc, dict):
                raise ApplyError("input file must be a JSON object")
        cwd = str(Path(args.cwd or (input_doc or {}).get("cwd") or os.getcwd()).resolve())
        if not Path(cwd).is_dir():
            raise ApplyError(f"project folder not found: {cwd}")
        os.chdir(cwd)
        os.environ["MEM_ACTOR"] = ACTOR
        try:
            with td.apply_lock(timeout=APPLY_LOCK_WAIT_SEC):
                result = apply_batch(mem, doc, input_doc, cwd, input_digest)
        except td.LockBusy:
            raise ApplyError("another tidy is applying; try again shortly") from None
        except st.StateError as exc:
            raise ApplyError(str(exc)) from exc
    except ApplyError as exc:
        sys.stderr.write(f"[tidy] {exc}\n")
        return 2
    finally:
        with contextlib.suppress(OSError):
            os.chdir(previous_cwd)
    print(result.get("summary") or summary_line(result))
    return 0 if result["status"] == "applied" else 1


# ---------------------------------------------------------------------------
# tidy-undo
# ---------------------------------------------------------------------------

def _marker(mem, batch_id: str, pkey: str, cwd: str, scope: str = "project") -> Optional[str]:
    """The one record of each scope that stands in as the successor of what undo takes out of use there."""
    source, origin = f"tidy-undo:{batch_id}", _origin(scope, pkey)
    con = mem.get_con()
    try:
        found = mem.find_by_source("working", scope, "tidy-undo", source, origin, con)
    finally:
        con.close()
    if found:
        return found
    # A stored memory record, not screen text: it stays as earlier releases wrote it.
    body = (f"정리 되돌림 표식: 묶음 {batch_id}의 새 기록을 사용에서 내렸습니다. "
            "이 기록에는 따로 기억할 내용이 없습니다.")
    return mem.write_record("working", scope, "tidy-undo", body, cwd_origin=origin, source=source,
                            tags=[SEARCH_ONLY_TAG + "undo"] if scope == GLOBAL else None,  # not every project's news
                            quiet=True, journal_action="tidy-undo", journal_insert_only=True,
                            journal_actor=ACTOR, journal_cwd=cwd, headline=f"정리 되돌림 {batch_id}")


def _adopt(mem, con, op: dict, pkey: str, batch_id: str) -> bool:
    """An op that only reached ``intent``: decide from the store whether it landed. A keyed preference
    landed when its record carries this batch's ``tidy-batch:<id>`` link (only this batch's write adds
    it; a later write keeps it); what it wrote is the ``planned`` state its journal held before the
    write, so a later edit is never taken for this batch's (None: the journal cannot say)."""
    if "write_op" in op:
        try:
            committed = con.execute("SELECT 1 FROM sync_objects WHERE op_id=?", (op["write_op"],)).fetchone()
            if committed and op["op"] in ("add", "update") and "planned" in op:
                op["written"] = op.get("planned")
            return committed is not None
        except sqlite3.Error:
            op["unsettled"] = "unknown"
            return False
    keyed = str(op.get("source") or "").startswith("pref:")
    if op["op"] in ("add", "update") and keyed:
        scope = _op_scope(op)
        rid, conflicted = mem._preference_address(con, scope, _origin(scope, pkey), op.get("source"), op.get("id"))
        rid = op.get("id") or rid
        now = _state(con, rid)
        if conflicted or _in_v2_conflict(con, rid):
            op["unsettled"] = "conflict"  # the write may sit among sync variants: nothing here can tell
            return False
        link = "tidy-batch:" + batch_id
        written = (now and link in now["links"] and rid) or _written_by(mem, con, op.get("source"), link)
        if written:
            # Committed: judged by the state it planned, so a later edit or restore is never taken for it.
            op["id"], op["after"], op["written"] = written, _digest(con, written), op.get("planned")
            return True
        if written is None and op.get("planned") is not None:
            op["unsettled"] = "unknown"  # planned, and neither the store's log nor its history can say
            return False
        if "planned" not in op and (now is not None if op["op"] == "add" else _rule(now) != _rule(op["before"])):
            # An earlier build's entry carries no link: a record that is no longer what the batch read
            # may hold its committed write. Keep the journal open rather than call it undone.
            op["unsettled"] = "unknown"
        return False
    if op["op"] == "add":
        found = mem.find_by_source(op.get("tier"), "project", op.get("type"), op.get("source"),
                                   pkey, con)
        if found:
            op["id"], op["after"] = found, _digest(con, found)
            return True
        return False
    if op["op"] == "supersede":
        now = _digest(con, op["old_id"])
        if now and now["status"] == "superseded" and now["superseded_by"] == op["new_id"]:
            op["after"] = {"old": now, "new": _digest(con, op["new_id"])}
            return True
        return False
    if op["op"] == "reinforce":
        now = _digest(con, op["id"])
        before = op["before"]["strength"]
        # All batches share an actor. A matching ledger entry can rule out a clean skip,
        # but an intent without its operation ID cannot claim another batch's write.
        if not now or now["strength"] != before or _possible_legacy_reinforcement(mem, con, op["id"], before + 1):
            op["unsettled"] = "unknown"
        return False
    return False


def _written_by(mem, con, source: Optional[str], link: str):
    """The record a write carrying ``link`` (one batch's own) committed to, for a key ``source``: found
    in the store's operation log, written in the same transaction as every record write and never
    rewritten; a later write only keeps the link. ``False`` when the log has none, so nothing was
    written. When the log cannot be read, the kept previous bodies (``mem history``, rotated files
    included) can still show it; ``None`` when neither can say."""
    try:
        rows = con.execute("SELECT payload_bytes FROM sync_objects WHERE instr(CAST(payload_bytes AS TEXT), ?) > 0",
                           (link,)).fetchall()
    except Exception:  # noqa: BLE001 - no operation log in this store
        rows = None
    for (raw,) in rows or ():
        try:
            payload = json.loads(bytes(raw))
        except ValueError:
            continue
        for mutation in payload.get("mutations") or ():
            post = mutation.get("post_state") or {}
            if link in (post.get("links") or ()) and post.get("source") == source:
                return mutation.get("record_id")
    if rows is not None:
        return False
    try:
        for path in mem._source_history_files():
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    entry = json.loads(line) if line.strip() else {}
                    if entry.get("source") == source and link in (entry.get("prev_links") or ()):
                        return entry.get("id")
    except (OSError, ValueError):
        return None
    return None


def _in_v2_conflict(con, rid: Optional[str]) -> bool:
    try:
        return bool(rid) and con.execute("SELECT 1 FROM sync_conflicts WHERE record_id=? AND resolved_by IS NULL",
                                         (rid,)).fetchone() is not None
    except Exception:  # noqa: BLE001 - an old schema has no sync tables
        return False


def _preflight(mem, journal: Journal, markers: set, pkey: str) -> Optional[str]:
    """Reason undo must refuse (something changed the records after the batch), else None. ``markers``:
    the undo markers an earlier run of this undo already wrote."""
    t = st._ui_translator()
    con = mem.get_con()
    try:
        for op in journal.doc["ops"]:
            if op.get("state") == "intent" and _adopt(mem, con, op, pkey, journal.doc.get("batch_id")):
                op["state"] = "done"
            unsettled = op.pop("unsettled", None)
            if unsettled:  # the journal stays open for a later undo
                return t("tidy.undo.conflict" if unsettled == "conflict" else "tidy.undo.unknown_state",
                         record=op.get("id") or op.get("source"))
        if journal.doc.get("mode") == LIST_MODE:
            return None  # each step is checked as it is undone: what changed since stays, the rest goes back
        done = [op for op in journal.doc["ops"] if op.get("state") == "done"]
        for op in done:
            if op["op"] in ("add", "update") and _in_v2_conflict(con, op.get("id")):
                return t("tidy.undo.conflict", record=op["id"])
        # Only a record's last op in this batch must still hold; undoing that one brings the earlier back.
        last = {rid: op["seq"] for op in done for rid in (op.get("id"), op.get("old_id"), op.get("new_id")) if rid}
        # Referencing the new rule advances its operation ID without writing its
        # contents. Validate the original choice before creating any undo marker.
        last_write = {rid: op["seq"] for op in done for rid in (op.get("id"), op.get("old_id")) if rid}
        for op in done:
            if _undone_here(mem, con, op):
                continue  # an earlier run of this undo finished it and stopped before its journal said so
            writes = last_write if str(op.get("source") or "").startswith("pref:") else last
            if op["op"] in ("add", "update", "reinforce") and writes.get(op.get("id")) != op["seq"]:
                continue
            if op["op"] in ("add", "update") and "written" in op and op["written"] is None or (
                    op["op"] == "update" and "written" not in op):
                return t("tidy.undo.unknown_state", record=op["id"])  # an interrupted or earlier-build entry
            if op["op"] == "add":
                now = _digest(con, op["id"])
                if now is None:
                    return t("tidy.undo.gone", record=op["id"])
                if now["status"] == "superseded" and now["superseded_by"] in markers:
                    continue
                if not _matches_journal_write(mem, con, op, journal.doc["ops"]):
                    return t("tidy.undo.changed", record=op["id"])
            elif op["op"] == "update":
                # Only the state this batch wrote is put back; a later edit (manual or another batch) stays.
                current = _state(con, op["id"])
                if current is None:
                    return t("tidy.undo.gone", record=op["id"])
                if not _as_before(current, op["before"]) and not _matches_journal_write(mem, con, op, journal.doc["ops"]):
                    return t("tidy.undo.changed", record=op["id"])
            elif op["op"] == "supersede":
                old, new = _digest(con, op["old_id"]), _digest(con, op["new_id"])
                after = op.get("after") or {}
                if old is None or new is None:
                    return t("tidy.undo.either_gone", old=op["old_id"], new=op["new_id"])
                if (last.get(op["old_id"]) == op["seq"]
                        and not _matches_action(mem, con, op, op["old_id"], after.get("old"), journal.doc["ops"])):
                    return t("tidy.undo.changed", record=op["old_id"])
                if (last.get(op["new_id"]) == op["seq"]
                        and not (new["status"] == "superseded" and new["superseded_by"] in markers)
                        and not _matches_action(mem, con, op, op["new_id"], after.get("new"), journal.doc["ops"])):
                    return t("tidy.undo.changed", record=op["new_id"])
            elif op["op"] == "reinforce":
                if not _matches_action(mem, con, op, op["id"], op.get("after"), journal.doc["ops"]):
                    return t("tidy.undo.changed", record=op["id"])
    finally:
        con.close()
    return None


def _undo_state_sha(state: dict) -> str:
    # A later action in the same batch can restore the words on a different day.
    # last_accessed is a user-visible field that this undo writes, so keep it.
    fields = {k: v for k, v in state.items() if k != "updated"}
    return _sha(json.dumps(fields, sort_keys=True, ensure_ascii=False))


def _heads(con, rid: str) -> Optional[list]:
    try:
        return sorted(row[0] for row in con.execute("SELECT op_id FROM sync_frontier WHERE record_id=?", (rid,)))
    except sqlite3.Error:
        return None


def _head_operation(mem, con, rid: str):
    """``(op_id, provenance, mutation)`` of the record's single current head, else None."""
    try:
        rows = con.execute("SELECT f.op_id, o.payload_bytes FROM sync_frontier f JOIN sync_objects o USING(op_id) "
                           "WHERE f.record_id=?", (rid,)).fetchall()
        if len(rows) != 1:
            return None
        payload = mem.protocol_v2.canonical_loads(bytes(rows[0][1]))
    except (sqlite3.Error, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    mutation = next((m for m in payload.get("mutations") or () if m.get("record_id") == rid), None)
    return rows[0][0], payload.get("provenance") or {}, mutation


def _expected_head(chain, op: dict, rid: str) -> Optional[str]:
    """The operation that must be the record's head when ``op`` is undone: its own write, or — when a
    later step of the batch touched the same record — the restore this undo wrote for that step
    (None: that step's restore left no operation id, so only the state can be compared)."""
    later = sorted((o for o in chain if o.get("seq", -1) > op.get("seq", -1)
                    and o.get("state") in ("done", "undone")
                    and rid in (o.get("id"), o.get("old_id"), o.get("new_id"))), key=lambda o: o["seq"])
    head = op.get("write_op")
    for step in later:
        if step.get("new_id") != rid:
            return step.get("restore_op")
        # Several old records can point to a single addition. Their
        # reactivation waits until after that addition is retired.
        head = step.get("write_op")
    return head


def _journal_head_matches(mem, con, op, chain):
    """Trace through this batch's references and fully reversed changes to the original write."""
    rid, expected = op["id"], op.get("write_op")
    heads = _heads(con, rid)
    if not heads or len(heads) != 1:
        return False
    # A reference names a record. Its intervening writes must be this
    # batch's own operations, in order, all the way back to its insertion.
    writes = [step for step in chain if step.get("id") == rid
              and step["seq"] <= op["seq"] and step.get("state") == "done"]
    first, updates = op, []
    if expected and writes and writes[0]["op"] == "add":
        first = writes[0]
        expected = first.get("write_op")
        if not expected:
            return False
        updates = [step.get("write_op") for step in writes[1:]]
    linked = {step["old_id"]: step.get("write_op") for step in chain if step.get("op") == "supersede"
              and step.get("new_id") == rid and step.get("state") in ("done", "undone")
              and step["seq"] > first["seq"]}
    legacy_reason = "record-write" if op["op"] == "add" else "source-upsert"
    current, pending, seen = heads[0], [], set()
    reversed_writes = {"tidy-undo-update": "source-upsert", "tidy-undo-reinforce": "reinforce"}
    while current != expected:
        if current in seen:
            return False
        seen.add(current)
        row = con.execute("SELECT payload_bytes FROM sync_objects WHERE op_id=?", (current,)).fetchone()
        if not row:
            return False
        try:
            payload = mem.protocol_v2.canonical_loads(bytes(row[0]))
            origin = payload["provenance"]
            parents = next((f["heads"] for f in payload["frontiers"] if f["record_id"] == rid), [])
        except (ValueError, TypeError, KeyError):
            return False
        if not isinstance(origin, dict) or origin.get("actor") != ACTOR:
            return False
        kind = payload.get("kind")
        reason = origin.get("reason")
        if not expected and not pending and kind == "put" and reason == legacy_reason:
            # Older journals identify the write by its kind and saved result.
            return True
        if not isinstance(parents, list) or len(parents) != 1 or not isinstance(parents[0], str):
            return False
        if kind == "supersede":
            # A link also advances its target's head. Its parent can still be a
            # person's decision made between the original write and the link.
            old = next((m["record_id"] for m in payload["mutations"]
                        if m.get("edge", {}).get("target") == rid), None)
            if old not in linked or linked.pop(old) not in (None, current):
                return False
        elif kind != "put":
            return False
        elif updates and current == updates[-1] and not pending:
            updates.pop()
        elif reason in reversed_writes:
            pending.append(reversed_writes[reason])
        elif pending and reason == pending[-1]:
            pending.pop()
        else:
            return False
        current = parents[0]
    return not pending and not updates


def _matches_action(mem, con, op: dict, rid: str, expected: dict, chain=()) -> bool:
    """The record still holds what the batch's step wrote: the state its applying transaction recorded
    and, as its current head, that very operation — a later write that recreates the same state
    (a same-day ``mem reinforce``) is someone else's."""
    state = mem._record_state(con, rid)
    if not state:
        return False
    current = _undo_state_sha(state)
    if "applied_sha" in op:
        if op["applied_sha"].get(rid) != current:
            return False
        head = _expected_head(chain, op, rid)
        return head is None or _heads(con, rid) == [head]
    # Older journals kept only a digest. The sole current operation can supply
    # the missing evidence when its recorded state also agrees with the local access date.
    if _digest(con, rid) != expected:
        return False
    try:
        heads = con.execute("SELECT o.payload_bytes FROM sync_frontier f JOIN sync_objects o USING(op_id) "
                            "WHERE f.record_id=?", (rid,)).fetchall()
        if len(heads) != 1:
            return False
        payload = mem.protocol_v2.canonical_loads(bytes(heads[0][0]))
    except (sqlite3.Error, ValueError, TypeError):
        return False
    provenance = (payload.get("provenance") or {}) if isinstance(payload, dict) else {}
    if provenance.get("reason") != op["op"] or provenance.get("actor") != ACTOR:
        return False  # the batch's writer, not a person's same-named command
    return any(m["record_id"] == rid and _undo_state_sha(m["post_state"]) == current
               for m in payload["mutations"] if "post_state" in m)


def _restored_here(mem, con, op: dict, rid: str) -> bool:
    """The record's head is the restore this undo wrote for ``op`` (an older journal without its id:
    a head written by the tidy writer as such a restore, holding the current state)."""
    if "restore_op" in op:
        return _heads(con, rid) == [op["restore_op"]]
    head = _head_operation(mem, con, rid)
    if head is None:
        return False
    _op_id, provenance, mutation = head
    state = mem._record_state(con, rid)
    return (provenance.get("actor") == ACTOR and provenance.get("reason") in ("tidy-undo-reinforce", "activate")
            and bool(mutation) and "post_state" in mutation and state is not None
            and _undo_state_sha(mutation["post_state"]) == _undo_state_sha(state))


def _journal_restore(journal, op: dict):
    """A ``before_commit`` hook: keep the restore operation's id with its step before it commits."""
    def hook(_con, operation_id):
        op["restore_op"] = operation_id
        journal.flush()
    return hook


def _possible_legacy_reinforcement(mem, con, rid: str, strength: int) -> bool:
    """False only if the readable ledger excludes a matching tidy reinforcement."""
    try:
        rows = con.execute("SELECT payload_bytes FROM sync_objects WHERE instr(CAST(payload_bytes AS TEXT), ?) > 0",
                           (rid,)).fetchall()
    except sqlite3.Error:
        return True
    for (raw,) in rows:
        try:
            payload = mem.protocol_v2.canonical_loads(bytes(raw))
        except (ValueError, TypeError):
            return True
        provenance = payload.get("provenance") or {}
        if provenance.get("actor") != ACTOR or provenance.get("reason") != "reinforce":
            continue
        if any(m.get("record_id") == rid and (m.get("post_state") or {}).get("strength") == strength
               for m in payload.get("mutations") or ()):
            return True
    return False


def _restore_strength(mem, journal, op: dict) -> bool:
    """Verify the applied record and save the expected result under the same write lock."""
    rid, before = op["id"], op["before"]
    con = mem.get_con()
    try:
        con.execute("BEGIN IMMEDIATE")
        if not _matches_action(mem, con, op, rid, op.get("after"), journal.doc["ops"]):
            con.rollback()
            return False
        state = mem._record_state(con, rid)
        op["restored_sha"] = _undo_state_sha({**state, **before})
        journal.flush()
        con.execute("UPDATE records SET strength=?, last_accessed=? WHERE id=?",
                    (before["strength"], before["last_accessed"], rid))
        operation = mem._capture_v2_operation(con, "put", post_ids=[rid], reason="tidy-undo-reinforce")
        _journal_restore(journal, op)(con, operation["op_id"])
        con.commit()
        mem._append_write_event("tidy-undo-reinforce", rid, tier=state["tier"], scope=state["scope"],
                                rtype=state["type"], actor=ACTOR)
        return True
    finally:
        con.close()


def _restore_update(mem, op: dict, pkey: str, cwd: str, journal=None) -> bool:
    """Put back the words, grounds and title a batch's update replaced (the batch's own words go to
    ``mem history``), only if the rule still holds what the batch wrote when the restoring write runs;
    idempotent."""
    before, scope = op["before"], _op_scope(op)
    origin = _origin(scope, pkey)
    con = mem.get_con()
    try:
        if _as_before(_state(con, op["id"]), before):
            return True
    finally:
        con.close()
    rid = mem.write_record(
        "durable", scope, "preference", before["body"], cwd_origin=origin, source=op["source"],
        tags=before["tags"], links=before["links"], headline=before["headline"], entities=before["entities"],
        guard=lambda con: mem.find_by_source("durable", scope, "preference", op["source"], origin, con) != op["id"]
        or not _matches_journal_write(mem, con, op, journal.doc["ops"] if journal else ()),
        upsert=lambda *_: (before["body"], before["tags"], before["links"]), dedup_body=False, quiet=True,
        journal_action="tidy-undo", journal_actor=ACTOR, journal_cwd=cwd,
        before_commit=_journal_restore(journal, op) if journal is not None else None)
    return rid == op["id"]


def _full(con, rid: str) -> Optional[dict]:
    """Everything an undo step may write or a later write may change on one record, lists as sets."""
    row = con.execute("SELECT body, headline, tags, links, status, superseded_by, strength, delivery_state, "
                      "last_accessed FROM records WHERE id=?", (rid,)).fetchone() if rid else None
    if row is None:
        return None
    return {"body": row[0], "headline": row[1], "tags": sorted(set(json.loads(row[2] or "[]"))),
            "links": sorted(set(json.loads(row[3] or "[]"))), "status": row[4], "superseded_by": row[5],
            "strength": row[6] or 1, "delivery_state": row[7] or "ordinary", "last_accessed": row[8]}


def _undone_here(mem, con, op: dict) -> bool:
    """This undo already finished the step: every record holds exactly the ``undo_to`` state the step
    recorded just before it wrote (a supersede's successor also out of use). Anything else — the
    batch's own state still there, or a later write, title, ground, pending state or read since — is
    not done by it."""
    if op["op"] == "reinforce" and "restored_sha" in op:
        state = mem._record_state(con, op["id"])
        return (state is not None and _undo_state_sha(state) == op["restored_sha"]
                and _restored_here(mem, con, op, op["id"]))
    target = op.get("undo_to") or {}
    if not target:
        return False
    if op["op"] == "supersede":
        new = _digest(con, op["new_id"])
        if new is None or new["status"] == "active":
            return False
        if "restored_sha" in op:
            state = mem._record_state(con, op["old_id"])
            return (state is not None and _undo_state_sha(state) == op["restored_sha"]
                    and _restored_here(mem, con, op, op["old_id"]))
    if "restore_op" in op and any(_heads(con, rid) != [op["restore_op"]] for rid in target):
        return False
    return all(_full(con, rid) == state for rid, state in target.items())


def _settled(mem, op: dict) -> bool:
    con = mem.get_con()
    try:
        return _undone_here(mem, con, op)
    finally:
        con.close()


def _record_undo_to(mem, journal, op: dict, changes: dict) -> None:
    """Write into the journal, before the step writes, the full state each record will hold after it."""
    if op.get("undo_to"):
        return
    con = mem.get_con()
    try:
        op["undo_to"] = {rid: {**(_full(con, rid) or {}), **fields} for rid, fields in changes.items()}
    finally:
        con.close()
    journal.flush()


def _reactivate(mem, journal, op: dict) -> tuple:
    """Check the retired record (state and head) under the lock that will activate it, and keep the
    activation's operation id with the step before it commits."""
    rid = op["old_id"]
    return _quiet(mem.activate, rid, guard=lambda con: not _matches_action(mem, con, op, rid, op["after"]["old"],
                                                                           journal.doc["ops"]),
                  before_commit=_journal_restore(journal, op))


def _as_before(state: Optional[dict], before: dict) -> bool:
    """An updated rule is back as it was before the batch: words, grounds, strength, delivery and title."""
    return state is not None and _rule(state) == _rule(before) and state.get("headline") == before.get("headline")


def _out_of_use(mem, rid: str) -> bool:
    con = mem.get_con()
    try:
        now = _digest(con, rid)
    finally:
        con.close()
    return bool(now) and now["status"] != "active"


def _retired_into(mem, rid: str, added: set) -> bool:
    """``rid`` is out of use because a record this same batch added replaced it."""
    con = mem.get_con()
    try:
        now = _digest(con, rid)
    finally:
        con.close()
    return bool(now) and now["status"] == "superseded" and now["superseded_by"] in added


def _takedown(mem, rid: str, marker: str, op: dict, chain=()) -> tuple:
    """Retire a row once, checking the recorded state inside the write."""
    con = mem.get_con()
    try:
        now = _digest(con, rid)
    finally:
        con.close()
    if now and now["status"] == "superseded" and now["superseded_by"] == marker:
        return True, ""
    guard = ((lambda c: not _matches_journal_write(mem, c, op, chain)) if op["op"] == "add"
             else (lambda c: not _matches_action(mem, c, op, rid, op["after"]["new"], chain)))
    return _quiet(mem.supersede, rid, marker, guard=guard, allow_origin_downgrade=True)


def _undo_reach(mem, op: dict) -> bool:
    """Take off what this step put on the record, whatever was written on it since; safe to run again."""
    labels = {t.casefold() for t in op["topics"]}
    before, after = op["type"]
    return _set_reach(mem, op["id"], lambda tags, topics, rtype: (
        [t for t in tags if t not in op["tags"]], [t for t in topics if t.casefold() not in labels],
        before if rtype == after else rtype), "tidy-undo-reach",
        lambda con: "conflict" if _in_v2_conflict(con, op["id"]) else "") != "conflict"


def _undo_place(mem, op: dict) -> bool:
    """Put back the text that named the old place, while what this step wrote still stands (False: written
    again since, and that later text stays); safe to run again."""
    def holds(record, fields):
        return all(sorted(record[name]) == sorted(value) if name in EDIT_LISTS else record[name] == value
                   for name, value in fields.items())  # an exchange may reorder a list
    return _edit(mem, op["id"], lambda record: "unchanged" if holds(record, op["before"]) else
                 op["before"] if holds(record, op["after"]) else "changed", "tidy-undo-place",
                 lambda con: "conflict" if _in_v2_conflict(con, op["id"]) else "",
                 same_matter=True) not in ("changed", "conflict")


def _in_conflict(mem, rid: str) -> bool:
    con = mem.get_con()
    try:
        return _in_v2_conflict(con, rid)
    finally:
        con.close()


def _classification_rows(mem, batch_id: str, pkey: str) -> tuple:
    """``(projects holding the batch's rows, modes of this project's rows)``, read only (no store: none)."""
    if not mem.DB.exists():
        return set(), set()
    return mem._one_committed_state(lambda con: (structure.batch_projects(con, batch_id),
                                                 structure.batch_modes(con, batch_id, pkey)))


def _answers_here(projects: set, pkey: str) -> bool:
    """Whether a batch with rows of ``projects`` is this project's to undo: it holds some of its own, or only
    rows of every project's records, which are every project's to undo (D-101)."""
    return pkey in projects or projects == {GLOBAL}


def _received_batch(mem, batch_id):
    return mem.DB.exists() and mem._one_committed_state(lambda con: structure.received_batch(con, batch_id))


def undo_classification(mem, batch_id: str, pkey: str) -> tuple:
    """Remove one batch's inferred classification and review rows of this project (records unchanged)."""
    t = st._ui_translator()
    projects, _modes = _classification_rows(mem, batch_id, pkey)
    if not _answers_here(projects, pkey):
        if projects:
            return 1, _tidy_line(t, batch_id, t("tidy.undo.classification_other_project"))
        if _received_batch(mem, batch_id) and Journal.load(run_dir(batch_id)) is None:
            return 1, _tidy_line(t, batch_id, t("tidy.undo.classification_other_device"))
        return 0, _tidy_line(t, batch_id, t("tidy.undo.classification_none"))
    gone = mem.structure_delete_batch(batch_id, pkey)
    text = t("tidy.undo.classification_done", topics=gone["topics"], candidates=gone["candidates"],
             reviews=gone["reviews"])
    for name in ("parts", "titles"):
        if gone[name]:
            text += " · " + t("tidy.apply." + name, count=gone[name])
    return 0, _tidy_line(t, batch_id, text)


def undo_batch(mem, batch_id: str, classification_only: bool = False) -> tuple:
    """Undo one batch under the caller's apply lock → (exit code, one line)."""
    if not BATCH_RE.match(batch_id or ""):
        raise ApplyError(f"invalid batch id: {batch_id!r}")
    t = st._ui_translator()
    if classification_only:
        return undo_classification(mem, batch_id, td.project_origin(mem, os.getcwd()))
    directory = run_dir(batch_id)
    journal = Journal.load(directory)
    if journal is None:
        # A structure batch holds classification only: its rows are the whole batch (D-91).
        pkey = td.project_origin(mem, os.getcwd())
        projects, modes = _classification_rows(mem, batch_id, pkey)
        if _answers_here(projects, pkey) and modes and modes <= {"structure"}:
            return undo_classification(mem, batch_id, pkey)
        if _answers_here(projects, pkey):
            raise ApplyError(f"no undo record for batch {batch_id}; "
                             + t("tidy.undo.classification_hint", batch=batch_id))
        if not projects and _received_batch(mem, batch_id):
            return 1, _tidy_line(t, batch_id, t("tidy.undo.classification_other_device"))
        raise ApplyError(f"no undo record for batch {batch_id}")
    if journal.doc.get("undone"):
        pkey = journal.doc.get("project_key") or td.project_origin(mem, os.getcwd())
        if _answers_here(_classification_rows(mem, batch_id, pkey)[0], pkey):
            mem.structure_delete_batch(batch_id, pkey)
        return 0, _tidy_line(t, batch_id, t("tidy.undo.already"))
    cwd = journal.doc.get("cwd") or os.getcwd()
    if not Path(cwd).is_dir():
        raise ApplyError(f"project folder not found: {cwd}")
    os.chdir(cwd)
    pkey = journal.doc.get("project_key") or td.project_origin(mem, cwd)
    con = mem.get_con()
    try:
        written = {mem.find_by_source("working", scope, "tidy-undo", f"tidy-undo:{batch_id}",
                                      _origin(scope, pkey), con) for scope in ("project", GLOBAL)} - {None}
    finally:
        con.close()
    problem = _preflight(mem, journal, written, pkey)
    if problem:
        return 1, _tidy_line(t, batch_id, t("tidy.undo.refused", problem=problem))
    ops = [op for op in journal.doc["ops"] if op.get("state") == "done"]
    marker = {scope: _marker(mem, batch_id, pkey, cwd, scope)
              for scope in dict.fromkeys(_op_scope(op) for op in ops if op["op"] in ("add", "supersede"))}
    if not all(marker.values()):
        return 1, _tidy_line(t, batch_id, t("tidy.undo.no_marker"))
    restored, deferred, found_back = 0, [], []
    listed, kept, unsettled = journal.doc.get("mode") == LIST_MODE, 0, None
    # Every record this batch added, its add already undone on an earlier run included.
    added_here = {op["id"] for op in journal.doc["ops"] if op["op"] == "add" and op.get("state") in ("done", "undone")}
    for op in reversed(ops):
        if listed and _in_conflict(mem, op["id"]):
            unsettled = op["id"]  # writing now would pick one of the variants; the rest still goes back
            continue
        if op["op"] in ("reinforce", "update", "supersede") and _settled(mem, op):
            found_back.append(op.get("old_id") or op["id"])  # finished by an earlier run: nothing written now
            op["state"] = "undone"
            restored += 1
            journal.flush()
            continue
        if op["op"] == "supersede" and op["new_id"] in added_here:
            if op["old_id"] in added_here:  # both made here: each leaves with its own add's undo
                op["state"] = "undone"
                restored += 1
                journal.flush()
            else:
                deferred.append(op)  # its successor leaves with its own add's undo; the old comes back after
            continue
        if op["op"] == "reinforce":
            ok = _restore_strength(mem, journal, op)
            fail = "" if ok else t("tidy.undo.changed", record=op["id"])
        elif op["op"] == "update":
            con = mem.get_con()
            try:
                if _as_before(_state(con, op["id"]), op["before"]):
                    found_back.append(op["id"])  # a later change (a history restore) already put it back
            finally:
                con.close()
            before = op["before"]
            _record_undo_to(mem, journal, op, {op["id"]: {
                "body": before["body"], "tags": sorted(set(before["tags"])), "links": sorted(set(before["links"])),
                "headline": before["headline"]}})
            ok = _restore_update(mem, op, pkey, cwd, journal)
            fail = "" if ok else t("tidy.undo.changed", record=op["id"])
        elif op["op"] == "supersede":
            _record_undo_to(mem, journal, op, {op["old_id"]: {"status": "active", "superseded_by": None}})
            ok, text = _takedown(mem, op["new_id"], marker[_op_scope(op)], op, journal.doc["ops"])
            if ok:
                ok, text = _reactivate(mem, journal, op)
            fail = "" if ok else t("tidy.undo.restore_failed", record=op["old_id"], error=text[:100])
        elif op["op"] == "reach":
            ok, fail = _undo_reach(mem, op), ""
        elif op["op"] == "place":
            ok, fail = _undo_place(mem, op), ""
        elif _retired_into(mem, op["id"], added_here):
            ok, fail = True, ""  # this batch's own chain already took it out of use (one it added replaced it)
        else:
            ok, text = _takedown(mem, op["id"], marker[_op_scope(op)], op, journal.doc["ops"])
            fail = "" if ok else t("tidy.undo.takedown_failed", record=op["id"], error=text[:100])
        if not ok and listed:  # written again since the batch: that later word stays
            op["state"] = "kept"
            kept += 1
            journal.flush()
            continue
        if not ok:
            journal.flush()
            return 1, _tidy_line(t, batch_id, t("tidy.undo.stopped", count=restored, failure=fail, batch=batch_id))
        op["state"] = "undone"
        restored += 1
        journal.flush()
    for op in deferred:
        # Its successor came from this batch and its own undo took it out of use: the old one comes back
        # only while that still holds (a record written again since is a later edit and stays).
        ok, text = _out_of_use(mem, op["new_id"]), ""
        if ok and _settled(mem, op):  # an interrupted run of this undo already brought it back
            found_back.append(op["old_id"])
        elif ok:
            _record_undo_to(mem, journal, op, {op["old_id"]: {"status": "active", "superseded_by": None}})
            ok, text = _reactivate(mem, journal, op)
        if not ok:
            journal.flush()
            fail = (t("tidy.undo.restore_failed", record=op["old_id"], error=text[:100]) if text
                    else t("tidy.undo.changed", record=op["new_id"]))
            return 1, _tidy_line(t, batch_id, t("tidy.undo.stopped", count=restored, failure=fail, batch=batch_id))
        op["state"] = "undone"
        restored += 1
        journal.flush()
    if unsettled:
        return 1, _tidy_line(t, batch_id, t("tidy.undo.stopped", count=restored, batch=batch_id,
                                            failure=t("tidy.undo.conflict", record=unsettled)))
    journal.doc["undone"] = _now_iso()
    journal.flush()
    # The batch's classification goes with it (the local rows; the records are already back).
    gone = mem.structure_delete_batch(batch_id, pkey)
    note = (" · " + t("tidy.undo.already_back", records=", ".join(dict.fromkeys(found_back)))) if found_back else ""
    if kept:
        note += " · " + t("tidy.undo.kept", count=kept)
    if gone["topics"] or gone["candidates"]:
        note += " · " + t("tidy.apply.classified", count=gone["topics"] + gone["candidates"])
    for name in ("parts", "titles"):
        if gone[name]:
            note += " · " + t("tidy.apply." + name, count=gone[name])
    return 0, _tidy_line(t, batch_id, t("tidy.undo.done", count=restored) + note)


def undo_command(mem, args) -> int:
    previous_cwd = os.getcwd()
    try:
        os.environ["MEM_ACTOR"] = ACTOR
        try:
            with td.apply_lock(timeout=APPLY_LOCK_WAIT_SEC):
                code, line = undo_batch(mem, args.batch,
                                        classification_only=bool(getattr(args, "classification_only", False)))
        except td.LockBusy:
            raise ApplyError("another tidy is applying; try again shortly") from None
        except st.StateError as exc:
            raise ApplyError(str(exc)) from exc
    except ApplyError as exc:
        sys.stderr.write(f"[tidy] {exc}\n")
        return 2
    finally:
        with contextlib.suppress(OSError):
            os.chdir(previous_cwd)
    print(line)
    return code
