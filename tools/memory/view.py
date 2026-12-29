"""What another app on this machine may show of the memory (`mem view`, memory-system D-98, D-101).

``hearting-memory-view/v1`` is a promise: a field of an answer keeps its meaning and stays, a new one may
be added, and a changed meaning is a ``v2``.  The tables behind it may change; the answer may not
(``tests/test_mem_view.py`` holds the shape).

    projects [--folder DIR]...   how many records each project shows, and the project of each given folder
    list --project KEY           one project's records without their bodies, and its parts
    record --project KEY --id ID one record with its body
    list --global                the records of every project, asked for by ``--global`` in place of a key;
    record --global --id ID      ``project_key`` is null, ``parts`` those the user listed for them (D-103)

Which records show follows the rules Hearting already reads by: the current-read fence
(``duplicate_candidates.exclusion_case``), minus the types tidy may not touch
(``structure.PROTECTED_TYPES``), and only records whose scope is what was asked for: this one project, or
every project, whose own list of parts is no record of the answer: it stands in every project, and shows only
when searched for.  Neither answer holds a record of the other; ``projects`` counts those of every project as
``global_total``.  Parts and short titles come from ``structure``.  A value that looks like a secret is masked
on the way out; the store keeps its text.  The mask goes by shape and misses some values (see the README).

The answer goes to stdout and nowhere else.  No record, access date, event, cache or notice is written.  While
Hearting has the store open, SQLite itself updates its shared index file (``memory.db-shm``) for any reader.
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
# `record`: what was asked for shows no such record. Which reason it was is not said.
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
_HELD = "\ufdd0"          # stands for a "[redacted]" the text already had while its values are looked for
_QUOTED = r""""[^"\n]+"|'[^'\n]+'"""
_NAME = r"(?i:token|secret|password|passwd|(?:api|access|secret|account|private)[_-]?key)"
# What ``work_intent.redact_secrets`` leaves: it wants a separator before the name and six characters after,
# stops at a space, a comma or a semicolon, knows no plain ``…KEY``, and needs ``=`` or ``:`` before a value.
_MORE_SECRETS = (
    # An environment-style name: whatever stands right after "=", and after a space what is no plain word.
    re.compile(r"((?<![A-Za-z0-9_])[A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD)[\"'`]?\s*="
               r"(?:\s*(?=[\"'`])|\s+(?=[!-~]*[0-9]|[!-~]{6})|))"
               rf"(?:{_QUOTED}|`[!-_a-~][^`\n]*`|[\"']?[^\s\"'`]\S*)"),
    # Any name that ends so, joined or not (dbpassword=, apiToken:).
    re.compile(rf"({_NAME}[\"'`]?\s*[=:]\s*)(?:{_QUOTED}|[!-~][^\s,;]{{5,}})"),
    re.compile(r"((?i:\bauthorization[\"']?\s*[=:]\s*[\"']?basic\s+))[^\s\"',;]+"),
    # Beside its name, in whatever way it is written there: a run that looks random.
    re.compile(rf"((?:{_NAME}|KEY|토큰|비밀번호|패스워드)[^A-Za-z0-9\n]{{1,12}})"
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
    safe = text.replace(_MASK, _HELD)
    for pattern in _MORE_SECRETS:
        safe = pattern.sub(lambda found: found.group(1) + _MASK, safe)
    safe = redact_secrets(safe)
    if _MASK not in safe:       # it may still have blanked a control character
        return text, False
    safe = safe.replace(_HELD, _MASK)
    return safe, safe != text


def masked_title(mem, headline, body) -> tuple:
    """A title nobody wrote is the body's first line cut at a fixed length: a secret the cut went through
    is recognised with its last word whole."""
    title = headline or mem._default_headline(body)
    line = re.sub(r"[\x00-\x1f\x7f]", " ", mem._first_line(body)).strip()
    whole = title
    if line.startswith(title):
        whole += re.match(r"\S*", line[len(title):]).group()
    safe, hidden = masked(whole)
    return (safe, True) if hidden else (title, False)


# A record of a project: one whose key is missing or says "global" belongs to none.
_OF_A_PROJECT = "r.scope='project' AND plain(r.cwd_origin) NOT IN ('','global')"
_OF_EVERY_PROJECT = ("r.scope='global' AND NOT "
                     f"(r.type IS '{structure.PARTS_TYPE}' AND r.source IS '{structure.PARTS_SOURCE}')")


def _shown_sql(mem, con) -> tuple:
    """``(condition over records r, its values)`` of the records this view may count.

    A type is free text: one that differs from a forbidden type in case or outer blanks is that type here."""
    con.create_function("plain", 1, structure.plain)
    types = structure.PROTECTED_TYPES
    return (f"plain(r.type) <> 'personal-example' AND plain(r.type) NOT IN ({','.join('?' * len(types))}) "
            f"AND ({duplicate_candidates.exclusion_case(mem, con)})=''", [*types, mem.today()])


def _of(mem, con, project) -> tuple:
    """``_shown_sql`` of one project's records (None: those of every project)."""
    shown, values = _shown_sql(mem, con)
    if project is None:
        return f"{_OF_EVERY_PROJECT} AND {shown}", values
    return f"{_OF_A_PROJECT} AND r.{mem._NAMES_SQL} AND {shown}", [mem._names_json(project, con), *values]


def shown_ids(mem, con, project) -> set:
    """The ids ``list`` answers with for this project (None: for every project)."""
    shown, values = _of(mem, con, project)
    return {rid for rid, in con.execute(f"SELECT r.id FROM records r WHERE {shown}", values)}


def _records(mem, con, project, rid=None) -> tuple:
    """``(records, parts)`` of one project (None: of every project) as the answer holds them, newest first;
    each with its ``body``."""
    shown, values = _of(mem, con, project)
    owner = structure.EVERY_PROJECT if project is None else project
    if rid is not None:
        shown, values = shown + " AND r.id=?", [*values, rid]
    rows = con.execute("SELECT r.id, r.headline, r.type, r.tier, r.created, r.updated, r.body FROM records r "
                       f"WHERE {shown} ORDER BY r.updated DESC, r.created DESC, r.id", values).fetchall()
    members = structure.part_members(mem, con, owner, visible={row[0] for row in rows})
    names = {name: masked(name) for name in members}
    types = {rtype: masked(rtype) for rtype in {row[2] for row in rows}}
    short_titles = {own: masked(title) for own, (title, _batch) in
                    structure.short_titles(con, [row[0] for row in rows]).items()}
    parts_of = {}
    for name, ids in members.items():
        for member in ids:
            parts_of.setdefault(member, []).append(names[name])
    records = []
    for own, headline, rtype, tier, created, updated, body in rows:
        title, hidden = masked_title(mem, headline, body or "")
        its, short = parts_of.get(own, []), short_titles.get(own, (None, False))
        hidden = hidden or short[1] or types[rtype][1] or any(name[1] for name in its)
        records.append({"id": own, "title": title, "short_title": short[0], "type": types[rtype][0],
                        "group": group_of(rtype), "tier": tier, "created": created, "updated": updated,
                        "parts": [name[0] for name in its], **({"masked": True} if hidden else {}), "body": body or ""})
    # A key that says "global" names no project, so it has no list either.
    listed = [] if project == structure.EVERY_PROJECT else structure.part_list(mem, con, owner)
    parts = [{"name": names[entry["part"]][0], "about": masked(entry["about"])[0],
              "count": len(members[entry["part"]])} for entry in listed]
    return records, parts


def list_answer(mem, con, project) -> dict:
    records, parts = _records(mem, con, project)
    for record in records:
        del record["body"]
    return {"project_key": project, "total": len(records), "parts": parts, "records": records}


def record_answer(mem, con, project, rid):
    """The answer of one record, or None when ``project`` (None: every project) shows no such record."""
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
    everywhere, held, projects = 0, {}, []
    for scope, key, count in con.execute(
            f"SELECT r.scope, CASE r.scope WHEN 'project' THEN r.cwd_origin END, COUNT(*) FROM records r "
            f"WHERE ({_OF_EVERY_PROJECT} OR {_OF_A_PROJECT}) AND {shown} GROUP BY 1, 2", values):
        if scope == "global":
            everywhere = count
        else:
            held[key] = count
    # A project that had other names before counts what is stored under them too, as ``list`` answers for it, and a
    # name another project reads is no entry of its own. Of names that read each other the latest to be linked is.
    links = mem.former_names(con)
    latest = {key: at for at, key in enumerate(links)}
    names = {key: mem.project_names(key, con) for key in {*held, *links}}
    for key, its in names.items():
        total = sum(held.get(name, 0) for name in its)
        if total and not any(key in names[other] and (other not in its or latest[other] > latest[key])
                             for other in links if other != key):
            projects.append({"project_key": key, "total": total})
    projects.sort(key=lambda entry: (-entry["total"], entry["project_key"]))
    return {"global_total": everywhere, "projects": projects}


def folder_keys(mem, folders) -> list:
    """Each folder with its project by Hearting's own rule; None for no such folder, or no answer from git in
    time (never another key in its place).  The folder alone decides: a GIT_DIR this process was started with
    would name its own repository for every folder."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        del os.environ[name]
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
