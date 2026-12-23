"""Which memories reach a reader without being asked for (memory-system D-97).

One order for the three places that show memory by themselves; a place differs only in how much it
takes, and this file is the one home of the order and of the fence every place shares:

  order                                      session start      prompt candidates  worker's first text
  1 always: ``audience:`` labels             9 lines            -                  ``all`` only, 3 bodies
  2 labels of this work (unit, field, repo)  -                  -                  bodies, 4 with 1
  3 the user's latest rules                  2 shared, 2 here   -                  shared preferences, 4 titles
  4 words that match                         -                  3 lines            -
  open work of this project                  the other lines    -                  -

``mem inject`` (session start) and ``mem bootstrap-context`` (a worker's first text) read it.
``mem candidates`` still chooses by its own rules.

Read-only: nothing here writes, and an inferred topic never chooses a record (D-89, D-92). Functions
take the ``mem`` module and an open connection, as ``structure`` does, and return ``(meta, body)`` rows.
"""

from __future__ import annotations

import datetime
import hashlib

# A record a person or a finished matter put aside: found by recall and show, never shown by itself.
# The tag's rest says why (``reach:search-only:<reason>``).
SEARCH_ONLY_TAG = "reach:search-only:"
AUDIENCE_EVERYONE = "audience:all"
AUDIENCE_MAIN = "audience:main"          # a person's own window, never a worker
RULE_TYPES = ("preference", "user-correction")
PROMISE_TYPE = "unresolved-obligation"   # something a session promised or left open

# How much a session start takes. MEM_INJECT_MAX_BULLETS, _WORKING and _DURABLE override the last three.
START_ALWAYS = 9
START_RULES = 2                          # from each of the two scopes
START_LINES = 21                         # every line together: a full first part takes no line from the rest
START_WORK = 8
START_DURABLE = 2 * START_RULES          # rules, and other durable records where no rule is
START_PARTS = ("always", "work", "shared", "local", "other")

# How much a worker's first text takes; ``mem bootstrap-context --limit`` (4) bounds its bodies together.
WORKER_ALWAYS = 3                        # bodies
WORKER_LATEST = 4                        # titles
WORKER_LATEST_TYPES = ("preference",)    # a correction often held only where it was said


def fence_sql(mem, con):
    """The predicate every place shares; bind ``(project, today)``. A retired, expired, flagged, disputed,
    conflicted or search-only record, and any record of another project, never passes."""
    conflicts = ("AND id NOT IN (SELECT record_id FROM sync_conflicts WHERE resolved_by IS NULL) "
                 if mem.has_sync_conflicts(con) else "")
    return ("status='active' AND (injection_flag=0 OR injection_flag IS NULL) "
            "AND (scope='global' OR cwd_origin=?) "
            f"AND {mem._unexpired_sql('')} "
            f"AND type<>'profile' AND {mem._recovery_fence_sql('')} "
            f"AND {mem.settled_preference_sql(con, 'id')} {conflicts}"
            f"AND instr(COALESCE(tags,''), '\"{SEARCH_ONLY_TAG}')=0")


def _rows(mem, con, project, where, params=()):
    """Fenced records in stored order, without those whose ``repo:`` label names another project."""
    known = {"repo": mem._bootstrap_known((), project)["repo"]}
    found = mem.db_iter_records(con, f"{fence_sql(mem, con)} AND ({where}) ORDER BY rowid",
                                (project, mem.today(), *params))
    return [(meta, body) for meta, body in found
            if mem._bootstrap_matched(mem._bootstrap_stated(meta.get("topics")), known) is not None]


def said_key(mem, meta):
    """``(day, moment)`` the user said a rule: its ``preference-said:`` time on this machine's
    calendar, else the day the record was made."""
    said = mem._said_of(meta.get("tags"))
    if not said:
        return (meta.get("created") or "", "")
    moment = datetime.datetime.fromisoformat(said.replace("Z", "+00:00")).astimezone()
    return (moment.date().isoformat(), said)


def _latest_said(mem, rows):
    """Latest said first; inside one unknown moment, the record stored last."""
    order = sorted(enumerate(rows), key=lambda item: (said_key(mem, item[1][0]), item[0]), reverse=True)
    return [row for _at, row in order]


def always(mem, con, project, audiences):
    """The records labelled to be shown every time to one of ``audiences``: this project's own, then the
    shared ones, each latest said first."""
    marks = ",".join("?" for _ in audiences)
    rows = _latest_said(mem, _rows(
        mem, con, project, f"id IN (SELECT record_id FROM record_topics WHERE topic IN ({marks}))", audiences))
    return sorted(rows, key=lambda row: row[0].get("scope") == "global")


def rules(mem, con, project, scope, types=RULE_TYPES):
    """The user's durable rules of one ``scope`` (``global`` or this ``project``), latest said first."""
    marks = ",".join("?" for _ in types)
    return _latest_said(mem, _rows(
        mem, con, project, f"tier='durable' AND scope=? AND type IN ({marks})", (scope, *types)))


def _by_strength(rows):
    return sorted(rows, key=lambda row: (row[0].get("strength") or 1, row[0].get("updated") or ""), reverse=True)


def _latest_updated(rows):
    return [row for _at, row in sorted(enumerate(rows), reverse=True,
                                       key=lambda item: (item[1][0].get("updated") or "", item[0]))]


def open_work(mem, con, project):
    """This project's open work: what waits for an answer, latest first, then the rest by strength and
    update, then the promises kept for longer than a working record lives, latest first.

    A promise waits at whichever tier it is kept until it is received (``consumed``). One made durable long
    ago takes only a line nothing newer needs, so old promises never fill the summary of a busy project; a
    delivery nobody took for as long no longer goes first either."""
    rows = _rows(mem, con, project,
                 "cwd_origin=? AND (tier='working' OR (scope='project' AND (delivery_state='pending' "
                 "OR (type=? AND COALESCE(delivery_state,'')<>'consumed'))))", (project, PROMISE_TYPE))
    fresh = (datetime.date.fromisoformat(mem.today())
             - datetime.timedelta(days=mem.WORKING_TTL_DAYS)).isoformat()
    waiting, rest, kept = [], [], []
    for row in rows:
        meta = row[0]
        recent = (meta.get("updated") or "") >= fresh
        promise = meta.get("type") == PROMISE_TYPE and meta.get("delivery_state") != "consumed"
        if promise and meta.get("tier") == "durable" and not recent:
            kept.append(row)
        elif promise or (meta.get("delivery_state") == "pending" and recent):
            waiting.append(row)
        else:
            rest.append(row)
    return _latest_updated(waiting) + _by_strength(rest) + _latest_updated(kept)


def start(mem, con, project, *, lines, work, durable):
    """What a session start shows: ``always``, ``work``, ``shared`` and ``local`` rules, and ``other``
    durable records (``START_PARTS``), each a list of rows, with the counts of this project's records left
    out and ``always_more``, the labelled records past the limit, which the reader is told about.

    ``lines`` bounds them all; ``work`` and ``durable`` bound open work and the durable lines after
    ``always``. Open work takes its lines before any rule does, and a record is shown once. ``other`` keeps
    a project that has little to show readable: only when open work left lines free, this project's
    strongest durable records take the durable lines no rule took.
    """
    chosen, shown = {}, set()

    def take(part, rows, limit):
        rows = [row for row in rows if row[0]["id"] not in shown]
        chosen[part] = rows[:max(0, min(limit, lines - len(shown)))]
        shown.update(meta["id"] for meta, _body in chosen[part])

    labelled = always(mem, con, project, (AUDIENCE_EVERYONE, AUDIENCE_MAIN))
    take("always", labelled, START_ALWAYS)
    unfinished = open_work(mem, con, project)
    take("work", unfinished, work)
    take("shared", rules(mem, con, project, "global"), min(START_RULES, durable))
    durable -= len(chosen["shared"])
    take("local", rules(mem, con, project, "project"), min(START_RULES, durable))
    durable -= len(chosen["local"])
    durables = _rows(mem, con, project, "tier='durable' AND scope='project'")
    take("other", _by_strength(durables), durable if len(chosen["work"]) < work else 0)
    chosen["always_more"] = sum(meta["id"] not in shown for meta, _body in labelled)
    chosen["left_out"] = {
        "working": sum(meta["tier"] == "working" and meta["id"] not in shown for meta, _body in unfinished),
        "durable": sum(meta["id"] not in shown for meta, _body in durables)}
    return chosen


def _answered(mem, con, rows, known):
    """``(meta, body, matched)`` of the rows a worker may be handed: a type that instructs, and no stated
    condition the worker answers otherwise. ``matched`` names the conditions that held."""
    ids = [meta["id"] for meta, _body in rows]
    marks = ",".join("?" for _ in ids)
    instructs = {rid for rid, in con.execute(
        f"SELECT r.id FROM records r WHERE r.id IN ({marks}) AND {mem.BOOTSTRAP_TYPE_FENCE}", ids)}
    found = [(meta, body, mem._bootstrap_matched(mem._bootstrap_stated(meta.get("topics")), known))
             for meta, body in rows if meta["id"] in instructs]
    return [row for row in found if row[2] is not None]


def worker(mem, con, project, labels, *, bodies, turn=""):
    """What a worker's first text chooses from: ``(chosen, latest)``, each a list of
    ``(meta, body, matched)`` in the order it is shown.

    ``chosen``: up to ``WORKER_ALWAYS`` records for everyone, then those labelled for this work until
    ``bodies`` are filled; what is left of both follows for the titles. ``latest``: the user's latest
    shared preferences that hold for this worker and are not chosen; the text shows ``WORKER_LATEST``.

    Labelled records go direct words first, then no stated origin, then observed; inside that the unit's
    before the field's, then strength and update. When more match than the text holds, that order would
    leave the same ones out every time. So ``turn`` (one piece of work: its route) shuffles where the first
    two are equal, and shares the titles out evenly whatever their origin: every worker of that work gets
    the same order, another piece of work another one, and nothing records what was handed over.

    A record for everyone, or the latest, must have every condition it states answered; a labelled one was
    asked for by a label, so a kind this worker has no label for does not rule it out.
    """
    known = mem._bootstrap_known(labels, project)

    def whole(rows):
        return [row for row in _answered(mem, con, rows, known)
                if mem._bootstrap_stated(row[0].get("topics")).keys() <= known.keys()]

    everyone = whole(always(mem, con, project, (AUDIENCE_EVERYONE,)))
    taken = {meta["id"] for meta, _body, _matched in everyone}
    labelled = []
    if labels:
        marks = ",".join("?" for _ in labels)
        rows = _answered(mem, con, _by_strength(_rows(
            mem, con, project, f"id IN (SELECT record_id FROM record_topics WHERE topic IN ({marks}))",
            tuple(labels))), known)
        labelled = [row for row in rows if row[0]["id"] not in taken]

    def share(row):
        shuffled = hashlib.sha256(f"{turn}\0{row[0]['id']}".encode()).hexdigest() if turn else ""
        return not any(label.startswith("unit:") for label in row[2]), shuffled

    labelled.sort(key=lambda row: (
        mem._BOOTSTRAP_ORIGIN_RANK.get(mem._bootstrap_origin(row[0].get("tags")), 1), *share(row)))
    first = everyone[:WORKER_ALWAYS]
    fill = max(0, bodies - len(first))
    titles = sorted(labelled[fill:], key=share) if turn else labelled[fill:]
    chosen = first + labelled[:fill] + everyone[WORKER_ALWAYS:] + titles
    taken.update(meta["id"] for meta, _body, _matched in labelled)
    latest = [row for row in whole(rules(mem, con, project, "global", WORKER_LATEST_TYPES))
              if row[0]["id"] not in taken]
    return chosen, latest
