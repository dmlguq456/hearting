"""What another app on this machine may show of a project's memory (`mem view`, memory-system D-98).

``hearting-memory-view/v1`` is a promise: a field of an answer keeps its meaning and stays, a new one may
be added, and a changed meaning is a ``v2``.  The tables behind it may change; the answer may not
(``tests/test_mem_view.py`` holds the shape).

    projects [--folder DIR]...   how many records each project shows, and the project of each given folder
    list --project KEY           one project's records without their bodies, and its parts
    record --project KEY --id ID one record with its body

Which records show follows the rules Hearting already reads by: the current-read fence
(``duplicate_candidates.exclusion_case``), minus the types tidy may not touch
(``tidy_apply.FORBIDDEN_TYPES``), and only records whose scope is this one project.  Of the records of every
project only the count leaves (``global_total``).  Parts come from ``structure``.  A value that looks like a
secret is masked on the way out; the store keeps its text.

The answer goes to stdout and nowhere else.  Nothing is written: no access date, event, cache or notice.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import re
import sqlite3
import sys

import duplicate_candidates
import structure

SCHEMA = "hearting-memory-view/v1"
# `record`: this project shows no such record. Which reason it was is not said.
NOT_SHOWN = 4
# The caller stops waiting at five seconds; a folder git has not answered for by then has no key.
FOLDER_SECONDS = 4.0

# A type is free text, so its last word decides (`design_decision`, `routing lesson`); any other is "other".
_GROUPS = {
    "decided": "decision correction preference convention feedback contract policy directive 결정 컨벤션",
    "todo": "obligation thread todo task backlog",
    "learned": "lesson fact fix bug bugfix diagnosis diagnostic pattern cause 교훈 사실",
    "where": "pointer reference repository",
}
_GROUP_OF = {word: group for group, words in _GROUPS.items() for word in words.split()}

_MASK = "[redacted]"
_QUOTED = r""""[^"\n]*"|'[^'\n]*'"""
# What ``work_intent.redact_secrets`` leaves: it wants six characters, stops at a space, a comma or a
# semicolon, knows no plain ``…KEY``, and needs ``=`` or ``:`` between a name and its value.
_MORE_SECRETS = (
    re.compile(rf"((?<![A-Za-z0-9_])[A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD)[\"'`]?\s*=\s*)"
               rf"(?:{_QUOTED}|`[^`\n]*`|\S+)"),
    re.compile(rf"((?i:token|secret|password|passwd|api[_-]?key)[\"']?\s*[=:]\s*)(?:{_QUOTED})"),
    # Beside its name, in whatever way it is written there: a run that looks random.
    re.compile(r"((?:(?i:token|secret|password|passwd|api[_-]?key|access[_-]?key)|KEY|토큰|비밀번호|패스워드)"
               r"[^A-Za-z0-9\n]{1,12})"
               r"(?:(?=[\w+/=-]*[0-9])(?=[\w+/=-]*[A-Z])(?=[\w+/=-]*[a-z])[A-Za-z0-9_+/=-]{16,}"
               r"|(?=[a-z]*[0-9])(?=[0-9]*[a-z])[a-z0-9]{20,})"),
    # No name at all: long, with upper and lower case and three digits.
    re.compile(r"()(?<![A-Za-z0-9])(?=[a-z0-9]*[A-Z])(?=[A-Z0-9]*[a-z])(?=(?:[A-Za-z]*[0-9]){3})[A-Za-z0-9]{32,}"),
)


def group_of(rtype) -> str:
    """``decided`` · ``todo`` · ``learned`` · ``where`` · ``other``."""
    words = re.split(r"[\W_]+", str(rtype or "").casefold().strip())
    return _GROUP_OF.get(words[-1], "other")


def masked(text) -> tuple:
    """``(text to show, whether a value in it was masked)``; text with nothing to mask stays as it is."""
    from work_intent import redact_secrets
    text = text or ""
    safe = text
    for pattern in _MORE_SECRETS:
        safe = pattern.sub(lambda found: found.group(1) + _MASK, safe)
    safe = redact_secrets(safe)
    return (safe, True) if safe.count(_MASK) > text.count(_MASK) else (text, False)


def _masked_title(mem, headline, body) -> tuple:
    """A title nobody wrote is the body's first line cut at a fixed length: a secret the cut went through
    is recognised with its last word whole."""
    title = headline or mem._default_headline(body)
    line = re.sub(r"[\x00-\x1f\x7f]", " ", mem._first_line(body)).strip()
    whole = title
    if line.startswith(title):
        whole += re.match(r"\S*", line[len(title):]).group()
    safe, hidden = masked(whole)
    return (safe, True) if hidden else (title, False)


def _shown_sql(mem, con) -> tuple:
    """``(condition over records r, its values)`` of the records this view may count."""
    import tidy_apply
    types = tidy_apply.FORBIDDEN_TYPES
    return (f"COALESCE(r.type,'') NOT IN ({','.join('?' * len(types))}) "
            f"AND ({duplicate_candidates.exclusion_case(mem, con)})=''", [*types, mem.today()])


def _records(mem, con, project, rid=None) -> tuple:
    """``(records, parts)`` of one project as the answer holds them, newest first; each with its ``body``."""
    shown, values = _shown_sql(mem, con)
    if rid is not None:
        shown, values = shown + " AND r.id=?", [*values, rid]
    rows = con.execute("SELECT r.id, r.headline, r.type, r.tier, r.created, r.updated, r.body FROM records r "
                       f"WHERE r.scope='project' AND r.cwd_origin=? AND {shown} "
                       "ORDER BY r.updated DESC, r.created DESC, r.id", [project, *values]).fetchall()
    members = structure.part_members(mem, con, project, visible={row[0] for row in rows})
    parts_of = {}
    for name, ids in members.items():
        for member in ids:
            parts_of.setdefault(member, []).append(name)
    records = []
    for own, headline, rtype, tier, created, updated, body in rows:
        title, hidden = _masked_title(mem, headline, body or "")
        records.append({"id": own, "title": title, "short_title": None, "type": rtype, "group": group_of(rtype),
                        "tier": tier, "created": created, "updated": updated, "parts": parts_of.get(own, []),
                        **({"masked": True} if hidden else {}), "body": body or ""})
    parts = [{"name": entry["part"], "about": masked(entry["about"])[0], "count": len(members[entry["part"]])}
             for entry in structure.part_list(mem, con, project)]
    return records, parts


def list_answer(mem, con, project) -> dict:
    records, parts = _records(mem, con, project)
    for record in records:
        del record["body"]
    return {"project_key": project, "total": len(records), "parts": parts, "records": records}


def record_answer(mem, con, project, rid):
    """The answer of one record, or None when this project shows no such record."""
    records, _parts = _records(mem, con, project, rid)
    if not records:
        return None
    record = records[0]
    record["body"], hidden = masked(record["body"])
    if hidden:
        record["masked"] = True
    return {"project_key": project, "record": record}


def projects_answer(mem, con) -> dict:
    shown, values = _shown_sql(mem, con)
    everywhere, projects = 0, []
    for scope, key, count in con.execute(f"SELECT r.scope, CASE r.scope WHEN 'project' THEN r.cwd_origin END, "
                                         f"COUNT(*) FROM records r WHERE {shown} GROUP BY 1, 2", values):
        if scope == "global":
            everywhere = count
        elif scope == "project" and key:
            projects.append({"project_key": key, "total": count})
    projects.sort(key=lambda entry: (-entry["total"], entry["project_key"]))
    return {"global_total": everywhere, "projects": projects}


def folder_keys(mem, folders) -> list:
    """Each folder with its project by Hearting's own rule; None for no such folder, or no answer from git in
    time (never another key in its place)."""
    deadline = mem._PROCESS_STARTED + FOLDER_SECONDS
    return [{"folder": folder,
             "project_key": mem._bounded_project_key(folder, deadline)
             if os.path.isabs(folder) and os.path.isdir(folder) else None} for folder in folders]


def _read(mem, read):
    """``read(con)`` over one moment of the store, without holding up a writer or leaving a file behind."""
    path = mem.DB.resolve()
    if not all(os.path.exists(f"{path}-{part}") for part in ("wal", "shm")):
        # Nobody has the store open, and opening it the usual way would leave these two files behind.
        return mem._one_committed_state(read)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        return read(con)


def run(mem, args) -> int:
    if not mem.DB.is_file():
        sys.stderr.write("[view] no memory store here\n")
        return 1
    if args.view_cmd == "projects":
        answer = _read(mem, lambda con: projects_answer(mem, con))
        answer["folders"] = folder_keys(mem, args.folder)
    elif args.view_cmd == "list":
        answer = _read(mem, lambda con: list_answer(mem, con, args.project))
    else:
        answer = _read(mem, lambda con: record_answer(mem, con, args.project, args.id))
        if answer is None:
            sys.stderr.write("[view] no such record to show\n")
            return NOT_SHOWN
    line = json.dumps({"schema": SCHEMA, **answer}, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8", "replace"))
    sys.stdout.buffer.flush()
    return 0
