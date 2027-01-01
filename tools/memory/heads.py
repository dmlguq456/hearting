"""The memory index: which heads there are, how many records each has, and the records of one (memory-system D-105).

No head is made here; each is a name already in use:

    field   ``field:<name>`` on a record, the field of a route; under it the ``unit:`` labels its records carry
    part    a name on the user's list, for the records of every project or for this project's (``structure.part_list``)
    group   a ``## `` line of that list, over the parts that belong to no field (``structure.part_places``)

A field has the records that carry its label and those of the parts the list puts under it; nothing labels them.
Which records count, and what is masked, is what ``mem view`` answers with, for this project under each name it is
read by (``mem.project_names``, D-96) and for every project.

    mem topics --heads [HEAD] [--json]    every head, or one head's records, newest first
    mem recall "…" --head HEAD            ``under``, the records a search stays among (D-107)
    mem inject                            ``start_lines``, the same heads in at most four lines
    mem bootstrap-context                 ``linked``, what a field has by a part alone (D-108)
    mem add | note … --head HEAD          ``to_write``, where a name puts the record being written (D-106)

Read-only: ``mem.py`` writes what ``to_write`` answers.
"""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import re
import sys

import structure
import view

FIELD, UNIT = "field:", "unit:"
FIELD_PAGES = Path(__file__).resolve().parents[2] / "roles" / "fields"
COMMAND = 'mem topics --heads "<head>"'
# When a session is to read a head, and the command that finds in it what is close to the work (D-107).
START_TITLE = ("## Memory index — before you start work in a field or part below, read its records closest to that work: "
               '`mem recall "<the work>" --head "<field or part>"`')
# One line of a session start; what does not fit is counted at its end.
START_LINE_CHARS = 240
# How many heads a write may give one record.
MAX_HEADS = 2


def _by_size(members) -> list:
    return sorted(members.items(), key=lambda item: (-len(item[1]), item[0]))


def _key(asked) -> str:
    """What ``asked`` is looked up by in ``names``; a blank after ``field:`` or ``unit:`` counts for nothing."""
    return re.sub(r"^(field|unit): ", r"\1:", structure.part_key(asked))


def _routing_fields() -> set:
    return {page.stem for page in FIELD_PAGES.glob("*.md") if page.stem.isalpha() and page.stem.islower()}


def _owners(project) -> list:
    """``[(scope, owner)]`` of the lists that place parts: that of every project, then this project's, each under all
    the names it reads."""
    return [("every", structure.EVERY_PROJECT)] + (
        [("project", project)] if structure.plain(project) != structure.EVERY_PROJECT else [])


def read(mem, con, project) -> dict:
    """``fields``: ``[{"name", "ids", "units": [(name, ids)], "parts": [part]}]``, largest first; ``every`` and
    ``project``: ``[(group or "", [part])]`` in the list's order, those of no group first, a part being
    ``(name, ids)``; ``total``: the ids counted, by those two; ``unread``: field names on a list that name no
    field; ``names``: what each name a reader may ask for stands for, ``{key: {head: ids}}``."""
    owners = _owners(project)
    total = {"every": set(), "project": set()}
    for scope, owner in owners:
        total[scope] |= view.shown_ids(mem, con, None if scope == "every" else owner)
    visible = total["every"] | total["project"]
    fields, units = defaultdict(set), defaultdict(set)
    for rid, label in con.execute("SELECT record_id, topic FROM record_topics WHERE topic LIKE 'field:_%' "
                                  "OR topic LIKE 'unit:_%'"):
        if rid in visible:
            kind, _, name = label.partition(":")
            (fields if kind == "field" else units)[name.strip()].add(rid)
    labelled = {name: set(ids) for name, ids in fields.items()}
    known = {*fields, *_routing_fields()}
    names, unread = defaultdict(lambda: defaultdict(set)), []
    index = {"total": total, "unread": unread, "names": names}
    under, groups = defaultdict(dict), {"every": {}, "project": {}}
    for scope, owner in owners:
        members = {part: set(ids) for part, ids in
                   structure.part_members(mem, con, owner, visible=total[scope]).items()}
        listed = structure.part_names(structure.part_list(mem, con, owner))
        for key, part in listed.items():
            names[key][part] |= members[part]
        for place in structure.part_places(mem, con, owner):
            part, ids, group = place["part"], members[place["part"]], place["group"]
            unread += [name for name in place["fields"] if name not in known and name not in unread]
            its = [name for name in place["fields"] if name in known]
            for name in its:
                fields[name] |= ids
                under[name][part] = under[name].get(part, set()) | ids
            if not its:
                held = groups[scope].setdefault(group, {})
                held[part] = held.get(part, set()) | ids
                if group:
                    names[structure.part_key(group)][group] |= ids
    for scope, held in groups.items():          # the parts of no group first
        index[scope] = sorted(((group, [*parts.items()]) for group, parts in held.items()), key=lambda entry: bool(entry[0]))
    index["fields"] = [
        {"name": name, "ids": ids, "parts": [*under[name].items()],
         "units": _by_size({unit: held & labelled.get(name, set()) for unit, held in units.items()
                            if held & labelled.get(name, set())})}
        for name, ids in _by_size(fields)]
    for prefix, held in ((FIELD, fields), (UNIT, units)):
        for name, ids in held.items():
            for key in (prefix + name, name):
                names[structure.part_key(key)][prefix + name] |= ids
    return index


def _shown(name) -> str:
    return view.masked(name)[0]


def _no_head(index, scope) -> int:
    """How many records of ``scope`` stand under no head."""
    under = [field["ids"] for field in index["fields"]] + [
        ids for _group, parts in index[scope] for _name, ids in parts]
    return len(index["total"][scope].difference(*under))


def heads_answer(index, project) -> dict:
    def part(entry):
        return {"head": _shown(entry[0]), "count": len(entry[1])}

    return {"project_key": project, "fields": [
        {"head": _shown(FIELD + field["name"]), "count": len(field["ids"]),
         "units": [{"head": _shown(UNIT + name), "count": len(ids)} for name, ids in field["units"]],
         "parts": [part(entry) for entry in field["parts"]]} for field in index["fields"]],
        **{key: {"count": len(index["total"][scope]), "no_head": _no_head(index, scope),
                   "groups": [{"group": _shown(group) or None, "parts": [part(entry) for entry in parts]}
                              for group, parts in index[scope]]}
           for key, scope in (("every_project", "every"), ("this_project", "project"))},
        "unread": [_shown(name) for name in index["unread"]]}


def _named(names, asked):
    """The heads ``asked`` stands for, or None. A piece of a name does for it while only one head holds that piece."""
    key = _key(asked)
    holding = {tuple(sorted(its)): its for name, its in names.items() if key and key in name}
    return names.get(key) or (next(iter(holding.values())) if len(holding) == 1 else None)


def head_answer(mem, con, index, asked, limit):
    """One head's records as ``mem view`` shows them, the newest ``limit``; None when ``asked`` names no head."""
    heads = _named(index["names"], asked)
    if heads is None:
        return None
    ids = set().union(*heads.values())
    rows = [row for chunk in structure._chunks(ids) for row in con.execute(
        "SELECT id, scope, tier, type, updated, created, headline, body FROM records "
        f"WHERE id IN ({','.join('?' * len(chunk))})", chunk)]
    rows.sort(key=lambda row: row[0])
    rows.sort(key=lambda row: (row[4] or "", row[5] or ""), reverse=True)
    rows = rows[:limit]
    short = structure.short_titles(con, [row[0] for row in rows])
    return {"heads": [_shown(name) for name in heads], "count": len(ids), "records": [
        {"id": rid, "title": view.masked_title(mem, headline, body or "")[0],
         "short_title": _shown(short[rid][0]) if rid in short else None,
         "scope": scope, "tier": tier, "type": _shown(rtype), "updated": updated}
        for rid, scope, tier, rtype, updated, _created, headline, body in rows]}


def under(mem, con, asked):
    """``([head], ids)``: the heads ``asked`` stands for in this folder and the records under them, those
    ``head_answer`` counts; None when it names no head."""
    heads = _named(read(mem, con, mem.project_key(Path.cwd()))["names"], asked)
    return None if heads is None else ([_shown(name) for name in heads], set().union(*heads.values()))


def linked(mem, con, project, fields) -> dict:
    """``{id: [field]}``: the records filed under a part that a list puts under one of ``fields``, which ``read``
    counts in that field whatever their labels (D-108). Only the lists, those parts and the labels of shown records
    are read, and no record is fenced: what a reader is handed is for its caller to say. A name on a list links a
    part only where ``read`` counts it as a field (one a shown record carries, or a routing field), as there."""
    found = defaultdict(set)
    if not fields:
        return {}
    placed = [(owner, structure.part_places(mem, con, owner)) for _scope, owner in _owners(project)]
    if not any(fields.intersection(place["fields"]) for _owner, places in placed for place in places):
        return {}
    visible = set()
    for scope, owner in _owners(project):
        visible |= view.shown_ids(mem, con, None if scope == "every" else owner)
    labelled = set()
    for rid, label in con.execute("SELECT record_id, topic FROM record_topics WHERE topic LIKE 'field:_%'"):
        kind, _sep, name = label.partition(":")
        if rid in visible and kind == "field":
            labelled.add(name.strip())
    wanted = fields & (labelled | _routing_fields())
    for owner, places in placed:
        under = {place["part"]: its for place in places if (its := wanted.intersection(place["fields"]))}
        if under:
            members = structure.part_members(mem, con, owner, only=under)    # a record may stand in another too
            for part, its in under.items():
                for rid in members[part]:
                    found[rid] |= its
    return {rid: sorted(its) for rid, its in found.items()}


def takes_none(rtype, source) -> bool:
    """Whether such a record is put under no head: a type tidy never touches, the user's list of parts itself, or a
    list the runtime keeps for itself."""
    from mem_base import own_list
    return (structure.plain(rtype) in structure.PROTECTED_TYPES or own_list(rtype, source)
            or (rtype, source) == (structure.PARTS_TYPE, structure.PARTS_SOURCE))


def _routing_labels(key) -> list:
    """The label of the field or unit of the routing ``key`` names, one no record carries yet included."""
    field, unit = key.removeprefix(FIELD), key.removeprefix(UNIT)
    if field in _routing_fields():
        return [FIELD + field]
    page = FIELD_PAGES.parent / "units" / f"{unit}.md"
    return [UNIT + unit] if re.fullmatch(r"[a-z][a-z0-9-]*/[a-z][a-z0-9-]*", unit) and page.is_file() else []


def to_write(mem, con, project, owner, asked) -> tuple:
    """``([label], [part], [(name, why)])``: what puts a record of ``owner`` under the heads ``asked`` names, and the
    names left out (``no-head``, ``too-many``).

    A name stands for the field, unit or part it does in ``read``. A part counts only on ``owner``'s own list
    (``structure.EVERY_PROJECT``: that of every project), and a group, which holds parts, takes no record."""
    names = read(mem, con, project)["names"]
    listed = structure.part_names(structure.part_list(mem, con, owner))
    labels, parts, left = [], [], []
    for name in asked:
        key = _key(name)
        held = [head for head in names.get(key, ()) if head.startswith((FIELD, UNIT))] or _routing_labels(key)
        found = [(labels, head) for head in held] + ([(parts, listed[key])] if key in listed else [])
        if not found:
            left.append((name, "no-head"))
        for place, head in found:
            if head in place:
                continue
            if len(labels) + len(parts) == MAX_HEADS:
                left.append((name, "too-many"))
                break
            place.append(head)
    return labels, parts, left


def _heads_text(answer) -> list:
    def part_lines(parts, indent):
        return [f"{indent}{part['head']}: {part['count']}" for part in parts]

    lines = [f"# memory index — one head: {COMMAND}"]
    if answer["fields"]:
        lines.append("## fields")
    for field in answer["fields"]:
        lines += [f"  {field['head']}: {field['count']}", *part_lines(field["parts"], "    ")]
        if field["units"]:
            lines.append("    units: " + ", ".join(
                f"{unit['head'].removeprefix(UNIT)} {unit['count']}" for unit in field["units"]))
    for key in ("every_project", "this_project"):
        held = answer[key]
        if not held["count"]:
            continue
        lines.append(f"## {key.replace('_', ' ')} ({held['count']} records)")
        for group in held["groups"]:
            lines += [f"  {group['group']}"] if group["group"] else []
            lines += part_lines(group["parts"], "    " if group["group"] else "  ")
        lines.append(f"  (no head): {held['no_head']}")
    if answer["unread"]:
        lines.append(f"(the list names no such field: {', '.join(answer['unread'])})")
    return lines


def _head_text(answer) -> list:
    shown, count = len(answer["records"]), answer["count"]
    more = f"{shown} of {count}, newest first" if shown < count else f"{count}, newest first"
    return [f"# {' · '.join(answer['heads'])} ({more})", *(
        f"  [{row['tier']}/{row['scope']}/{row['type']}] {row['id']}: {structure._plain(row['short_title'] or row['title'])}"
        for row in answer["records"])]


def run(mem, args) -> int:
    if not mem.DB.is_file():
        sys.stderr.write("[topics] no memory store here\n")
        return 1
    project = mem.project_key(Path.cwd())

    def answer_of(con):
        index = read(mem, con, project)
        if args.query is None:
            return heads_answer(index, str(project))
        return head_answer(mem, con, index, args.query, args.limit)

    answer = view._read(mem, answer_of)
    if answer is None:
        sys.stderr.write("[topics] no such head; `mem topics --heads` lists them\n")
        return 1
    text = json.dumps(answer, ensure_ascii=False) if args.json else "\n".join(
        (_heads_text if args.query is None else _head_text)(answer))
    sys.stdout.buffer.write((text + "\n").encode("utf-8", "replace"))
    return 0


def _line(title, groups) -> str:
    """``title: group (name n, name n) | …``, cut after the last head that fits."""
    text, left = f"  {title}: ", sum(len(parts) for _group, parts in groups)
    for group, parts in groups:
        for at, (name, ids) in enumerate(parts):
            opening = f"{_shown(group)} (" if group and not at else ""
            step = ("" if text.endswith(": ") else " | " if not at else ", ") + f"{opening}{_shown(name)} {len(ids)}"
            if len(text) + len(step) > START_LINE_CHARS:
                return text + (")" if group and at else "") + f", +{left} more"
            text, left = text + step, left - 1
        text += ")" if group else ""
    return text


def start_lines(mem, con, project) -> list:
    """The index in a session start: ``START_TITLE``, then the fields, the other parts of every project
    and this project's, each on a line; ``[]`` where no record stands under a head.  An empty head is left out."""
    index = read(mem, con, project)
    lines = []
    for title, groups in (("fields", [("", [(field["name"], field["ids"]) for field in index["fields"]])]),
                          ("every project", index["every"]), ("this project", index["project"])):
        held = [(group, [part for part in parts if part[1]]) for group, parts in groups]
        if held := [(group, parts) for group, parts in held if parts]:
            lines.append(_line(title, held))
    return [START_TITLE, *lines] if lines else []
