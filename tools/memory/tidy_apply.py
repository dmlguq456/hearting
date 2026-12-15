#!/usr/bin/env python3
"""Closed apply for the session-tidy worker: ``mem tidy-apply`` and ``mem tidy-undo``.

The tidy worker only proposes ``actions_v1.json``; this module is the one writer.
It never deletes: the closed set is ``add`` · ``supersede`` · ``reinforce`` and
anything else is skipped with a reason.  It calls the existing public functions of
``mem`` (``write_record`` / ``supersede`` / ``reinforce`` / ``activate``) one after
another under one global lock, writing each step into the batch's undo journal
*before* it acts.

    mem tidy-apply <actions.json> [--input <input_v1.json>] [--cwd DIR]
    mem tidy-undo  <batch-id>

``tidy-apply`` prints one last line (summary + how to undo) and writes the machine
result to ``<state>/session-tidy/runs/<batch>/result.json`` next to ``undo.json``.

actions_v1.json::

    {"schema_version": 1, "batch_id": "...", "input_digest": "<sha256 of input file>",
     "actions": [
       {"kind": "add", "type": "lesson", "tier": "durable", "body": "...",
        "source_key": "...", "new_ref": "r1", "duplicate_group": "g1", "evidence": "..."},
       {"kind": "supersede", "old_id": "<id>", "body": "..." | "new_ref": "r1"},
       {"kind": "reinforce", "target_id": "<id>"}]}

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

SCHEMA = 1
ACTOR = td.DECISION_ACTOR
MAX_NEW = 10
MAX_GROUPS = 5
MODEL_BODY_MAX = 1500
SOURCE_MAX = 200
ALLOWED_KINDS = ("add", "supersede", "reinforce")
FORBIDDEN_KINDS = ("delete", "prune", "merge", "graduate", "reattribute", "restore", "activate", "force")
FORBIDDEN_TYPES = ("profile", "handoff")
TYPE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ROW_RE = re.compile(r"^\[([a-z-]+)\] ", re.M)
QUOTE_MIN, QUOTE_MAX = 4, 500
AUDIENCE_RE = re.compile(r"^(?:field:(?:plan|design|code|lab|research|docs|admin|other)"
                         r"|unit:[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_.-]*|audience:(?:all|main))$")
BATCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
APPLY_LOCK_WAIT_SEC = 1800.0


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

    Same fence as ``curate-snapshot``'s allowlist: this project's active durable or
    working records that are not pending, not flagged and not expired; profile,
    global and other-project records never qualify.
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
    if delivery == "pending":
        return "pending-protected"
    if scope == "global":
        return "global-protected"
    if cwd_origin != pkey:
        return "other-project"
    if flagged:
        return "flagged"
    if tier == "working" and expires and expires < mem.today():
        return "expired"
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
    preference = str(op.get("source") or "").startswith("pref:")
    if preference and not _preference_head_matches(mem, con, op, chain):
        return False
    if "write_op" in op:
        if not preference:
            return "applied_sha" in op and _matches_action(mem, con, op, rid, after, chain)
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


def _validate_static(index: int, action, seen_sources: set, groups: list) -> Optional[str]:
    """Reason to reject an action before touching the store, else None."""
    if not isinstance(action, dict):
        return "not-an-object"
    kind = action.get("kind")
    if kind in FORBIDDEN_KINDS:
        return f"forbidden-kind:{kind}"
    if kind not in ALLOWED_KINDS:
        return f"unknown-kind:{kind}"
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
        if source.startswith(td.KEY_PREFIX):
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
        if action.get("scope", "project") != "project":
            return "scope-not-project"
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
        if action.get("scope", "project") != "project":
            return "scope-not-project"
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


def _user_said(input_doc: dict, ref) -> tuple:
    """``("<harness>:<sid>#<hash>", times)`` when ``ref`` (``{"session", "quote"}``) quotes the user's own
    words in this batch's input: a ``[user]`` row of that session (never ``[peer]`` or an agent's row) or
    an answer the user chose there; ``times`` contains every matching occurrence's timestamp from the
    session's ``said`` offsets or the answer's ``answered_at`` (None if the input has none). Else ``("", [])``."""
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
                if m.group(1) == "user" and ("said" not in entry or m.start() in times)]
        said += [(" ".join(map(str, c.get("answers") or [])) + " " + str(c.get("note") or ""), c.get("answered_at"))
                 for c in input_doc.get("user_choices") or [] if isinstance(c, dict) and c.get("session") == ref["session"]]
        found = [when for row, when in said if quote in " ".join(row.split()).casefold()]
        if found:
            return f"{entry.get('harness')}:{ref['session']}#{_sha(quote)[:12]}", found
    return "", []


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
        }

    # -- choice records --------------------------------------------------

    def write_choice(self, payload: dict, pending_path: Optional[Path]) -> None:
        mem = self.mem
        found = td.existing_decision(mem, payload, self.pkey)
        if found:
            self.result["skipped"].append({"kind": "choice", "reason": "source-exists", "id": found})
            if pending_path:
                td.discard_pending(pending_path)
            return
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

    def _preference(self, action: dict):
        """A durable preference's fields for ``mem.write_preference``, its origin confirmed in this
        batch's input: ``(fields, "")``, else ``(None, reason)``."""
        origin = action.get("origin")
        if origin not in ("direct", "observed"):
            return None, "preference-origin-missing"
        links, times = [], {}
        for name in ("evidence", "approval"):
            if action.get(name) is not None:
                where, times[name] = _user_said(self.input_doc, action[name])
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
                "said": said.pop() if len(said) == 1 else None,
                "source": self.mem.preference_source("project", self.pkey, topics, subject)}, ""

    def _kept_key(self, action: dict, pref: dict):
        """For a body ``supersede`` of a kept rule: ``(old_id, "")`` when it names that rule, the parts it
        leaves out (subject, audience) taken from ``old_id``; ``(None, "")`` when it names another rule
        (``pref`` then holds that rule's key); ``(None, reason)`` when the key cannot be known. A rule's
        subject is kept only in its hashed source, so an omitted subject is known only as the old one."""
        mem, old_id = self.mem, action["old_id"]
        con = mem.get_con()
        try:
            source, topics = con.execute("SELECT source, topics FROM records WHERE id=?", (old_id,)).fetchone()
        finally:
            con.close()
        old_topics = json.loads(topics or "[]")
        given = action.get("topics") or old_topics
        audience = mem.preference_source("project", self.pkey, given, "") == \
            mem.preference_source("project", self.pkey, old_topics, "")
        if action.get("source_key"):
            named = mem.preference_source("project", self.pkey, given, action["source_key"])
            if named != source and not action.get("topics"):
                # A manual write may have stored a field and/or unit from the session
                # for delivery. Only the exact original key proves the subject matches.
                for implicit in (("field:",), ("unit:",), ("field:", "unit:")):
                    stated = [t for t in old_topics if not t.strip().casefold().startswith(implicit)]
                    if mem.preference_source("project", self.pkey, stated, action["source_key"]) == source:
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
        mem = self.mem
        con = mem.get_con()
        try:
            found = target or mem.find_by_source("durable", "project", "preference", pref["source"], self.pkey, con)
            before = _state(con, found) if found else None
            source = (con.execute("SELECT source FROM records WHERE id=?", (found,)).fetchone() or [None])[0] \
                if found else pref["source"]
        finally:
            con.close()
        if not found and room <= 0:
            return None, "over-budget"
        links = pref["links"] + ["tidy-batch:" + self.batch_id]
        if found:
            op = self.journal.intent(op="update", id=found, source=source, before=before,
                                     body_sha=_sha(mem.sanitize(action["body"])[0]), planned=None)
        else:
            op = self.journal.intent(op="add", source=source, tier="durable", type="preference", via=label,
                                     planned=None)  # filled just before the write; still None: never written
        keep = {"strength": before["strength"], "delivery_state": before["delivery_state"]} if found else {}

        def plan(planned):
            op["planned"] = _rule({**planned, "status": "active", **keep})
            self.journal.flush()

        def journal_write(con, operation_id):
            # Capture the actual address, including an older store's chosen ID,
            # while no other writer can replace this operation.
            rid = found or mem.find_by_source("durable", "project", "preference", source, self.pkey, con)
            if not rid:
                raise ApplyError("preference address missing during write")
            op.update(id=rid, after=_digest(con, rid), write_op=operation_id,
                      applied_sha={rid: _undo_state_sha(mem._record_state(con, rid))})
            self.journal.flush()

        rid, outcome = mem.write_preference(
            "project", action["body"], cwd_origin=self.pkey, tags=pref["tags"], links=links,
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
        return (rid, op, "updated" if found else "added"), ""

    def _new_record(self, action: dict, tier: str, rtype: str, source: str, label: str):
        mem = self.mem
        body = action["body"]
        op = None
        reason = "quality"

        def guard(con):
            nonlocal reason
            # A competing write may already own this source or body. Decide
            # under the writer lock before an upsert or reinforcement can run.
            if mem.find_by_source(tier, "project", rtype, source, self.pkey, con):
                reason = "source-exists"
                return True
            if mem.find_dup(tier, "project", mem.sanitize(body)[0], self.pkey, con=con):
                reason = "duplicate"
                return True
            return False

        def journal_write(con, operation_id):
            nonlocal op
            # Only an actual insertion has an operation for recovery to adopt.
            rid = mem.find_by_source(tier, "project", rtype, source, self.pkey, con)
            if not rid:
                raise ApplyError("tidy add address missing during write")
            op = self.journal.intent(op="add", source=source, tier=tier, type=rtype, via=label,
                                     id=rid, after=_digest(con, rid), write_op=operation_id,
                                     applied_sha={rid: _undo_state_sha(mem._record_state(con, rid))})

        rid = mem.write_record(tier, "project", rtype, body, cwd_origin=self.pkey, source=source, quiet=True,
                               journal_action="tidy-" + label, journal_insert_only=True, journal_actor=ACTOR,
                               journal_cwd=self.cwd, guard=guard, before_commit=journal_write,
                               dedup_body=False,
                               headline=action.get("headline") if isinstance(action.get("headline"), str) else None)
        if not rid:
            return None, reason
        self.journal.done(op)
        return (rid, op), ""

    def apply_actions(self, actions: list, budget: int, block_reason: Optional[str]) -> None:
        mem = self.mem
        seen_sources: set = set()
        groups: list = []
        refs: dict = {}
        remaining = budget
        old_used: set = set()
        for index, action in enumerate(actions):
            kind = action.get("kind") if isinstance(action, dict) else None
            reason = block_reason or _validate_static(index, action, seen_sources, groups)
            if reason:
                self.result["rejected"].append({"index": index, "kind": kind, "reason": reason})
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
                        keyed and not action.get("new_ref")) else _target_problem(mem, con, action["old_id"], self.pkey))
                elif kind == "reinforce":
                    problem = ("target-used-in-batch" if action["target_id"] in old_used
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
                target_write = refs.get(action["new_ref"])
                if not target_write:
                    self.result["rejected"].append({"index": index, "kind": kind,
                                                    "reason": "new-ref-not-created"})
                    continue
                self._supersede(index, action["old_id"], target_write)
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
                pref, why = self._preference(action)
                if pref is None:
                    self.result["rejected"].append({"index": index, "kind": kind, "reason": why})
                    continue
                if keyed:
                    target, why = self._kept_key(action, pref)
                    if why:
                        self.result["rejected"].append({"index": index, "kind": kind, "reason": why})
                        continue
            if pref is None and remaining <= 0:
                self.result["discarded_over_budget"] += 1
                continue
            # Old keys folded case. Reusing their prefix would still collide
            # when a lowercase variant follows an older mixed-case record.
            source = action.get("source_key") or "tidy-add:v2:" + _sha(" ".join(action["body"].split()))[:24]
            made, why = (self._write_preference(action, pref, kind, target, remaining) if pref
                         else self._new_record(action, tier, rtype, source, kind))
            if made is None and why == "over-budget":
                self.result["discarded_over_budget"] += 1  # a kept rule's change needs no new record
                continue
            if made is None:
                self.result["skipped"].append({"kind": kind, "reason": why, "index": index})
                continue
            rid, target_write = made[:2]
            if made[2:] == ("updated",):  # the same rule said later: no new record
                self.result["preference_updated"].append(rid)
                # A reference follows this batch's own update of the same rule.
                for name, prior in refs.items():
                    if prior["id"] == rid:
                        refs[name] = target_write
                continue
            remaining -= 1
            if kind == "add" or (pref and keyed and target is None):
                self.result["added"].append(rid)
                if action.get("new_ref"):
                    refs[str(action["new_ref"])] = target_write
            else:
                self._supersede(index, action["old_id"], target_write, created=True)
                old_used.add(action["old_id"])

    def _supersede(self, index: int, old_id: str, target_write: dict, created: bool = False) -> None:
        mem = self.mem
        new_id = target_write["id"]
        op = None
        changed = False

        def guard(con):
            # Linking advances the target's head. Check the original write
            # before the link can obscure another writer's intervening update.
            nonlocal changed
            changed = not _matches_journal_write(mem, con, target_write, self.journal.doc["ops"])
            return changed

        def journal_write(con, operation_id):
            nonlocal op
            old = _digest(con, old_id)
            retired = mem._record_state(con, old_id)
            op = self.journal.intent(
                op="supersede", old_id=old_id, new_id=new_id, write_op=operation_id,
                before={**old, "status": "active", "superseded_by": None},
                after={"old": old, "new": _digest(con, new_id)},
                applied_sha={old_id: _undo_state_sha(retired), new_id: _undo_state_sha(mem._record_state(con, new_id))},
                restored_sha=_undo_state_sha({**retired, "status": "active", "superseded_by": None, "canonical_id": old_id}))

        ok, text = _quiet(mem.supersede, old_id, new_id, guard=guard, before_commit=journal_write)
        if not ok:
            self.result["skipped"].append({"kind": "supersede", "reason": "supersede-refused: " + text[:120],
                                           "index": index})
            if created and not changed:
                # Cleanup also checks ownership under its own write lock.
                marker = _marker(mem, self.batch_id, self.pkey, self.cwd)
                if marker:
                    _takedown(mem, new_id, marker, target_write, self.journal.doc["ops"])
            return
        self.journal.done(op)
        if created and new_id in self.result["added"]:
            self.result["added"].remove(new_id)
        self.result["superseded"].append({"old": old_id, "new": new_id})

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
    return _tidy_line(t, batch, " · ".join(parts) + f" — {undo}")


def apply_batch(mem, doc: dict, input_doc: Optional[dict], cwd: str, input_digest: Optional[str] = None) -> dict:
    """Apply one batch under the caller's apply lock; return the result document."""
    batch_id = str(doc.get("batch_id") or "")
    if not batch_id:
        batch_id = "b-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()
    if not BATCH_RE.match(batch_id):
        raise ApplyError(f"invalid batch_id: {batch_id!r}")
    directory = st.ensure_dir(run_dir(batch_id))
    prior_journal = Journal.load(directory)
    was_undone = prior_journal is not None and bool(prior_journal.doc.get("undone"))
    prior = st.read_json(directory / "result.json")
    reapplying = isinstance(prior, dict) and prior.get("batch_id") == batch_id and prior.get("status") == "applying"
    # A fully applied batch that was undone applies again under the same name:
    # its records are out of use, so the fresh run is a real apply and its
    # journal replaces the old one, so a second undo undoes this run. A batch
    # that stopped halfway is still never replayed (a reinforce must not run
    # twice); every other prior result keeps the already-applied return.
    reapply = was_undone and not (isinstance(prior, dict) and prior.get("batch_id") == batch_id
                                  and prior.get("status") not in (None, "applied", "applying"))
    if isinstance(prior, dict) and prior.get("batch_id") == batch_id and not reapply and not reapplying:
        prior["already_applied"] = True
        return prior
    interrupted = None if reapply else prior_journal
    if interrupted is not None and interrupted.doc.get("ops"):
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
        # 1. the user's own choices first: from the input, then the waiting folder.
        pending = [(path, payload) for path, payload in td.list_pending()
                   if td.project_origin(mem, payload.get("cwd") or cwd) == pkey]
        queue = [(None, payload) for payload in _choice_payloads(input_doc, cwd)] + pending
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
        # 2. the model's actions, with what is left of the ten new records.
        batch.apply_actions(actions, max(0, MAX_NEW - written), block_reason)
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

def _marker(mem, batch_id: str, pkey: str, cwd: str) -> Optional[str]:
    """The one record that stands in as the successor of everything undo takes out of use."""
    source = f"tidy-undo:{batch_id}"
    con = mem.get_con()
    try:
        found = mem.find_by_source("working", "project", "tidy-undo", source, pkey, con)
    finally:
        con.close()
    if found:
        return found
    # A stored memory record, not screen text: it stays as earlier releases wrote it.
    body = (f"정리 되돌림 표식: 묶음 {batch_id}의 새 기록을 사용에서 내렸습니다. "
            "이 기록에는 따로 기억할 내용이 없습니다.")
    return mem.write_record("working", "project", "tidy-undo", body, cwd_origin=pkey, source=source,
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
        rid, conflicted = mem._preference_address(con, "project", pkey, op.get("source"), op.get("id"))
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


def _preflight(mem, journal: Journal, marker_hint: Optional[str], pkey: str) -> Optional[str]:
    """Reason undo must refuse (something changed the records after the batch), else None."""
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
                if now["status"] == "superseded" and marker_hint and now["superseded_by"] == marker_hint:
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
                        and not (marker_hint and new["status"] == "superseded" and new["superseded_by"] == marker_hint)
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


def _preference_head_matches(mem, con, op, chain):
    """Trace through this batch's references and fully reversed changes to the original write."""
    rid, expected = op["id"], op.get("write_op")
    heads = _heads(con, rid)
    if not heads or len(heads) != 1:
        return False
    # A later update in this batch can be the current version of a
    # reference. Trace its parents all the way to the original addition.
    first, updates = op, []
    if expected and op["op"] == "update":
        prior = [step for step in chain if step.get("id") == rid and step["seq"] < op["seq"]
                 and step["op"] in ("add", "update") and step.get("state") == "done"]
        if prior and prior[0]["op"] == "add":
            first = prior[0]
            expected = first.get("write_op")
            if not expected:
                return False
            updates = [step.get("write_op") for step in prior[1:]] + [op["write_op"]]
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
        elif updates and current == updates[-1] and reason == "source-upsert" and not pending:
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
    before = op["before"]
    con = mem.get_con()
    try:
        if _as_before(_state(con, op["id"]), before):
            return True
    finally:
        con.close()
    rid = mem.write_record(
        "durable", "project", "preference", before["body"], cwd_origin=pkey, source=op["source"],
        tags=before["tags"], links=before["links"], headline=before["headline"], entities=before["entities"],
        guard=lambda con: mem.find_by_source("durable", "project", "preference", op["source"], pkey, con) != op["id"]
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


def undo_batch(mem, batch_id: str) -> tuple:
    """Undo one batch under the caller's apply lock → (exit code, one line)."""
    if not BATCH_RE.match(batch_id or ""):
        raise ApplyError(f"invalid batch id: {batch_id!r}")
    directory = run_dir(batch_id)
    journal = Journal.load(directory)
    if journal is None:
        raise ApplyError(f"no undo record for batch {batch_id}")
    t = st._ui_translator()
    if journal.doc.get("undone"):
        return 0, _tidy_line(t, batch_id, t("tidy.undo.already"))
    cwd = journal.doc.get("cwd") or os.getcwd()
    if not Path(cwd).is_dir():
        raise ApplyError(f"project folder not found: {cwd}")
    os.chdir(cwd)
    pkey = journal.doc.get("project_key") or td.project_origin(mem, cwd)
    con = mem.get_con()
    try:
        marker = mem.find_by_source("working", "project", "tidy-undo", f"tidy-undo:{batch_id}", pkey, con)
    finally:
        con.close()
    problem = _preflight(mem, journal, marker, pkey)
    if problem:
        return 1, _tidy_line(t, batch_id, t("tidy.undo.refused", problem=problem))
    ops = [op for op in journal.doc["ops"] if op.get("state") == "done"]
    needs_marker = any(op["op"] in ("add", "supersede") for op in ops)
    marker = _marker(mem, batch_id, pkey, cwd) if needs_marker else None
    if needs_marker and not marker:
        return 1, _tidy_line(t, batch_id, t("tidy.undo.no_marker"))
    restored, deferred, found_back = 0, [], []
    # Every record this batch added, its add already undone on an earlier run included.
    added_here = {op["id"] for op in journal.doc["ops"] if op["op"] == "add" and op.get("state") in ("done", "undone")}
    for op in reversed(ops):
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
            ok, text = _takedown(mem, op["new_id"], marker, op, journal.doc["ops"])
            if ok:
                ok, text = _reactivate(mem, journal, op)
            fail = "" if ok else t("tidy.undo.restore_failed", record=op["old_id"], error=text[:100])
        elif _retired_into(mem, op["id"], added_here):
            ok, fail = True, ""  # this batch's own chain already took it out of use (one it added replaced it)
        else:
            ok, text = _takedown(mem, op["id"], marker, op, journal.doc["ops"])
            fail = "" if ok else t("tidy.undo.takedown_failed", record=op["id"], error=text[:100])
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
    journal.doc["undone"] = _now_iso()
    journal.flush()
    note = (" · " + t("tidy.undo.already_back", records=", ".join(dict.fromkeys(found_back)))) if found_back else ""
    return 0, _tidy_line(t, batch_id, t("tidy.undo.done", count=restored) + note)


def undo_command(mem, args) -> int:
    previous_cwd = os.getcwd()
    try:
        os.environ["MEM_ACTOR"] = ACTOR
        try:
            with td.apply_lock(timeout=APPLY_LOCK_WAIT_SEC):
                code, line = undo_batch(mem, args.batch)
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
